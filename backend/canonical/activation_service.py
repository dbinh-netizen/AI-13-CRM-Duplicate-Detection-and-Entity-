"""Canonical Entity & Membership Activation Service for Milestone P2.5.

Sub-milestone: P2.5 - CANONICAL MEMBERSHIP & TEMPORAL INTEGRITY
Module: backend.canonical.activation_service

Key Responsibilities:
1. Enforce Maker-Checker approval before activating candidate duplicates.
2. Group confirmed duplicate records into a unified CanonicalEntity.
3. Manage temporal CanonicalMembership records (SCD Type 2: valid_from, valid_to, status).
4. Enforce strict single-active membership constraint per source record.
5. Auto-activate distinct/singleton records into distinct 1-to-1 Canonical Entities.
6. Pool segregation: ACCOUNT vs CONTACT isolation enforced at database FK level.
7. Log immutable AuditEvents for every creation, merge, and supersession.
"""

from __future__ import annotations

import hashlib
import json
import logging
import uuid
from datetime import datetime, timezone
from itertools import combinations
from typing import Any, Dict, List, Optional, Set, Tuple, Union
from uuid import UUID

from pydantic import BaseModel, Field
from sqlalchemy import select, and_, or_, desc
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from backend.canonical.constants import CanonicalStatus, MembershipStatus
from backend.canonical.snapshot_transactions import reserve_sqlite_writer
from backend.models.canonical import CanonicalEntity, CanonicalMembership
from backend.models.governance import AuditEvent
from backend.models.intake import SourceRecord, SourceRecordVersion, SourceSystem
from backend.models.matching import CandidatePair, CandidatePairEvidence
from backend.models.review import (
    CandidateCluster,
    ReviewDecision,
    ReviewTask,
)
from backend.review.evidence_snapshot import build_cluster_evidence_snapshot
from backend.review.pair_protection import HOLD_LOST_BLOCKER, PAIR_LOST_BLOCKER, PAIR_ON_HOLD, protected_pairs
from backend.review.snapshots import approved_snapshot, capture_review_snapshot

logger = logging.getLogger(__name__)


class ActivationResult(BaseModel):
    canonical_entity_id: str
    canonical_code: str
    entity_type: str
    action_taken: str  # CREATED, REUSED, SUPERSEDED
    member_record_ids: List[str]
    membership_ids: List[str]
    audit_event_id: Optional[str] = None


class SingletonActivationSummary(BaseModel):
    entity_type: str
    total_singletons_activated: int
    canonical_entities_created: int
    memberships_created: int


class CanonicalActivationService:
    """Service governing Canonical Entity lifecycles and temporal memberships."""

    @staticmethod
    def _generate_canonical_code(entity_type: str, seed: Optional[str] = None) -> str:
        """Generate unique canonical identifier (CAN-ACC-... or CAN-CON-...)."""
        prefix = "CAN-ACC" if entity_type.upper() == "ACCOUNT" else "CAN-CON"
        random_hex = uuid.uuid4().hex[:8].upper()
        return f"{prefix}-{random_hex}"

    def _supersede_existing_memberships(
        self,
        session: Session,
        source_record_id: Union[UUID, str],
        entity_type: str,
        now_dt: datetime,
    ) -> List[CanonicalMembership]:
        """Supersede any currently active membership for this source record."""
        rec_uuid = UUID(str(source_record_id))
        active_memberships = session.execute(
            select(CanonicalMembership).where(
                and_(
                    CanonicalMembership.source_record_id == rec_uuid,
                    CanonicalMembership.entity_type == entity_type,
                    CanonicalMembership.status == MembershipStatus.USABLE.value,
                    CanonicalMembership.valid_to.is_(None),
                )
            )
        ).scalars().all()

        superseded = []
        for m in active_memberships:
            m.status = MembershipStatus.SUPERSEDED.value
            m.valid_to = now_dt
            superseded.append(m)
        return superseded

    def _current_versions(self, session: Session, record_ids) -> Dict[UUID, UUID]:
        current = {}
        for record_id, version_id in session.execute(
            select(SourceRecordVersion.source_record_id, SourceRecordVersion.id)
            .where(SourceRecordVersion.source_record_id.in_(record_ids), SourceRecordVersion.is_current.is_(True))
        ):
            if record_id in current:
                raise ValueError("Source record has multiple current versions; review snapshot integrity first.")
            current[record_id] = version_id
        return current

    def _validate_reviewed_versions(self, session: Session, versions: Dict[UUID, UUID], entity_type: str) -> None:
        # Both intake writers lock SourceRecord before advancing its version.
        # Intake follows CSV order, so fail fast on a busy row to avoid a lock cycle.
        records = self._lock_source_records(session, select(SourceRecord.id).where(
            SourceRecord.id.in_(versions), SourceRecord.entity_type == entity_type,
        ))
        if set(records) != versions.keys():
            raise ValueError("Reviewed source record is missing or in the wrong entity pool.")
        owners = dict(session.execute(select(SourceRecordVersion.id, SourceRecordVersion.source_record_id)
                                      .where(SourceRecordVersion.id.in_(versions.values()))).all())
        if any(owners.get(version) != record for record, version in versions.items()):
            raise ValueError("Reviewed source version is missing or belongs to another record.")
        if self._current_versions(session, records) != versions:
            raise ValueError("Reviewed snapshot is no longer current; review the source records again.")

    @staticmethod
    def _lock_source_records(session: Session, statement):
        try:
            return session.scalars(statement.order_by(SourceRecord.id).with_for_update(nowait=True)).all()
        except OperationalError as exc:
            if getattr(exc.orig, "pgcode", None) == "55P03":
                raise ValueError("Source snapshot is busy; retry activation after the current write finishes.") from exc
            raise

    @staticmethod
    def _enforce_no_merge_blockers(
        session: Session,
        record_ids: List[UUID],
        candidate_pair: Optional[CandidatePair] = None,
    ) -> None:
        """Enforce W07 distinctness (MUST_NOT_MERGE) and conflicting identifier guards before merging."""
        unique_ids = sorted(set(record_ids))
        if len(unique_ids) < 2:
            return

        if protected_pairs(session, set(combinations(unique_ids, 2))):
            raise ValueError(PAIR_ON_HOLD)

        # 2. Blocking conflict on CandidatePair or CandidatePairEvidence
        pairs_to_check: List[CandidatePair] = []
        if candidate_pair is not None:
            if candidate_pair.proposed_category == HOLD_LOST_BLOCKER:
                raise ValueError(PAIR_LOST_BLOCKER)
            pairs_to_check.append(candidate_pair)
        else:
            pairs_to_check = list(
                session.execute(
                    select(CandidatePair).where(
                        and_(
                            CandidatePair.left_source_record_id.in_(unique_ids),
                            CandidatePair.right_source_record_id.in_(unique_ids),
                        )
                    ).execution_options(populate_existing=True)
                ).scalars().all()
            )

        for cp in pairs_to_check:
            if cp.same_entity_blocked:
                raise ValueError(
                    "Cannot activate DUPLICATE/MERGE: candidate pair has unresolved conflicting identifiers (same_entity_blocked=True)."
                )
            blocking_ev = session.execute(
                select(CandidatePairEvidence.id).where(
                    and_(
                        CandidatePairEvidence.candidate_pair_id == cp.id,
                        CandidatePairEvidence.blocks_same_entity.is_(True),
                    )
                ).limit(1)
            ).scalar_one_or_none()
            if blocking_ev is not None:
                raise ValueError(
                    "Cannot activate DUPLICATE/MERGE: blocking identifier conflict evidence (blocks_same_entity=True) exists."
                )

    def _find_active_membership(
        self,
        session: Session,
        source_record_id: Union[UUID, str],
        entity_type: str,
    ) -> Optional[CanonicalMembership]:
        """Find the active USABLE membership for a source record."""
        rec_uuid = UUID(str(source_record_id))
        return session.execute(
            select(CanonicalMembership).where(
                and_(
                    CanonicalMembership.source_record_id == rec_uuid,
                    CanonicalMembership.entity_type == entity_type,
                    CanonicalMembership.status == MembershipStatus.USABLE.value,
                    CanonicalMembership.valid_to.is_(None),
                )
            )
        ).scalar_one_or_none()

    def activate_from_decision(
        self,
        session: Session,
        decision_id: Union[UUID, str],
        actor_username: str = "system_canonical_activator",
    ) -> List[ActivationResult]:
        """
        Activate Canonical Entities & Memberships for an APPROVED ReviewDecision.

        Dual-control invariant: proposed_by != approved_by and status == 'APPROVED'.
        """
        reserve_sqlite_writer(session)
        with session.begin_nested():
            return self._activate_from_decision(session, decision_id, actor_username)

    def _activate_from_decision(
        self, session: Session, decision_id: Union[UUID, str], actor_username: str,
    ) -> List[ActivationResult]:
        dec_uuid = UUID(str(decision_id))
        decision = session.execute(
            select(ReviewDecision).where(ReviewDecision.id == dec_uuid)
        ).scalar_one_or_none()

        if not decision:
            raise ValueError(f"ReviewDecision '{decision_id}' not found.")

        if decision.status != "APPROVED":
            raise ValueError(
                f"ReviewDecision '{decision_id}' cannot be activated: status is '{decision.status}', must be 'APPROVED'."
            )

        if decision.approved_by is None or decision.proposed_by == decision.approved_by:
            raise ValueError(
                f"Maker-Checker dual control violation: proposed_by ({decision.proposed_by}) equals approved_by ({decision.approved_by})."
            )

        task = session.execute(
            select(ReviewTask).where(ReviewTask.id == decision.review_task_id)
        ).scalar_one_or_none()
        if not task:
            raise ValueError(f"ReviewTask '{decision.review_task_id}' not found for decision.")

        snapshot = approved_snapshot(session, decision.id)
        if snapshot is None:
            raise ValueError("Approved decision is missing trustworthy snapshot lineage; review again.")

        # Case 1: ReviewTask is bound to a CandidatePair
        if task.candidate_pair_id:
            pair = session.get(CandidatePair, task.candidate_pair_id, populate_existing=True)
            if not pair:
                raise ValueError(f"CandidatePair '{task.candidate_pair_id}' not found.")
            if decision.decision_type not in ("DUPLICATE", "MERGE", "DISTINCT"):
                raise ValueError("This decision type does not activate canonical memberships.")
            expected = {
                pair.left_source_record_id: pair.left_source_record_version_id,
                pair.right_source_record_id: pair.right_source_record_version_id,
            }
            if snapshot.target != "pair" or snapshot.target_id != pair.id or snapshot.versions != expected:
                raise ValueError("CandidatePair no longer matches the approved snapshot; review again.")
            self._validate_reviewed_versions(session, snapshot.versions, pair.entity_type)
            if decision.decision_type in ("DUPLICATE", "MERGE"):
                self._enforce_no_merge_blockers(
                    session,
                    [pair.left_source_record_id, pair.right_source_record_id],
                    candidate_pair=pair,
                )
            if session.scalar(select(CanonicalMembership.id).where(
                CanonicalMembership.review_decision_id == decision.id,
                CanonicalMembership.status == MembershipStatus.SUPERSEDED.value,
            ).limit(1)):
                raise ValueError("Approved pair was already activated and its memberships have changed; review again.")
            results = self._activate_pair_records(
                session=session,
                record_id_a=pair.left_source_record_id,
                record_id_b=pair.right_source_record_id,
                entity_type=pair.entity_type,
                decision=decision,
                versions=snapshot.versions,
                now_dt=datetime.now(timezone.utc),
                actor_username=actor_username,
            )

        # Case 2: ReviewTask is bound to a CandidateCluster
        elif task.candidate_cluster_id:
            cluster = session.scalar(select(CandidateCluster).where(CandidateCluster.id == task.candidate_cluster_id)
                                     .with_for_update().execution_options(populate_existing=True))
            if not cluster:
                raise ValueError(f"CandidateCluster '{task.candidate_cluster_id}' not found.")
            if cluster.status != "APPROVED" or decision.decision_type not in ("DUPLICATE", "MERGE"):
                raise ValueError("Only an approved duplicate cluster can activate canonical memberships.")

            if snapshot.target != "cluster" or snapshot.target_id != cluster.id or not snapshot.cluster_evidence_fingerprint:
                raise ValueError("Approved cluster is missing trustworthy snapshot lineage; review again.")
            self._validate_reviewed_versions(session, snapshot.versions, cluster.entity_pool)
            cluster_snapshot = build_cluster_evidence_snapshot(session, cluster.id, lock=True)
            record_ids = [UUID(member["source_record_id"]) for member in cluster_snapshot["members"]]
            if len(record_ids) < 2 or snapshot.versions.keys() != set(record_ids):
                raise ValueError("Cluster members are missing approved snapshot lineage or have changed; review again.")
            self._enforce_no_merge_blockers(session, record_ids)
            if capture_review_snapshot(session, task, cluster_snapshot=cluster_snapshot) != snapshot:
                raise ValueError("Approved cluster evidence has changed or is unverifiable; review again.")
            results = self._activate_cluster_records(
                session=session,
                record_ids=record_ids,
                entity_type=cluster.entity_pool,
                decision=decision,
                versions=snapshot.versions,
                now_dt=datetime.now(timezone.utc),
                actor_username=actor_username,
            )
        else:
            raise ValueError("Review decision lacks a candidate target; review again.")

        session.flush()
        return results

    def _activate_pair_records(
        self,
        session: Session,
        record_id_a: UUID,
        record_id_b: UUID,
        entity_type: str,
        decision: ReviewDecision,
        versions: Dict[UUID, UUID],
        now_dt: datetime,
        actor_username: str,
    ) -> List[ActivationResult]:
        """Activate pair under DUPLICATE or DISTINCT decision."""
        is_duplicate = decision.decision_type in ("DUPLICATE", "MERGE")

        if is_duplicate:
            # Consolidate into single CanonicalEntity
            # Check if either record already has an active canonical entity
            mem_a = self._find_active_membership(session, record_id_a, entity_type)
            mem_b = self._find_active_membership(session, record_id_b, entity_type)

            canonical_id = None
            canonical_code = None
            action = "CREATED"

            if mem_a:
                canonical_id = mem_a.canonical_entity_id
                action = "REUSED"
            elif mem_b:
                canonical_id = mem_b.canonical_entity_id
                action = "REUSED"

            if not canonical_id:
                canonical_id = uuid.uuid4()
                canonical_code = self._generate_canonical_code(entity_type)
                canon_entity = CanonicalEntity(
                    id=canonical_id,
                    canonical_code=canonical_code,
                    entity_type=entity_type,
                    status=CanonicalStatus.ACTIVE.value,
                    created_at=now_dt,
                    updated_at=now_dt,
                )
                session.add(canon_entity)
                session.flush()
            else:
                canon_entity = session.execute(
                    select(CanonicalEntity).where(CanonicalEntity.id == canonical_id).with_for_update()
                ).scalar_one()
                canonical_code = canon_entity.canonical_code
                member_ids = set(session.scalars(select(CanonicalMembership.source_record_id).where(
                    CanonicalMembership.canonical_entity_id == canonical_id,
                    CanonicalMembership.status == MembershipStatus.USABLE.value,
                    CanonicalMembership.valid_to.is_(None),
                )))
                member_ids.update((record_id_a, record_id_b))
                if protected_pairs(session, set(combinations(sorted(member_ids), 2))):
                    raise ValueError(PAIR_ON_HOLD)

            membership_ids = []
            added = False
            for rec_id in [record_id_a, record_id_b]:
                # If already member of this canonical entity and USABLE, skip duplicate membership
                existing = self._find_active_membership(session, rec_id, entity_type)
                if (existing and existing.canonical_entity_id == canonical_id
                        and existing.source_record_version_id == versions[rec_id]
                        and existing.review_decision_id == decision.id):
                    membership_ids.append(str(existing.id))
                    continue

                # Supersede prior membership if with different canonical
                self._supersede_existing_memberships(session, rec_id, entity_type, now_dt)

                mem_id = uuid.uuid4()
                mem = CanonicalMembership(
                    id=mem_id,
                    canonical_entity_id=canonical_id,
                    source_record_id=rec_id,
                    source_record_version_id=versions[rec_id],
                    entity_type=entity_type,
                    valid_from=now_dt,
                    valid_to=None,
                    status=MembershipStatus.USABLE.value,
                    review_decision_id=decision.id,
                    created_at=now_dt,
                )
                session.add(mem)
                added = True
                membership_ids.append(str(mem_id))

            # Audit event
            audit_id = self._log_audit_event(
                session=session,
                action="APPROVE",
                entity_type=entity_type,
                target_id=str(canonical_id),
                actor_username=actor_username,
                payload={
                    "decision_id": str(decision.id),
                    "decision_type": decision.decision_type,
                    "records_merged": [str(record_id_a), str(record_id_b)],
                    "canonical_code": canonical_code,
                    "source_versions": {str(record): str(version) for record, version in versions.items()},
                },
            ) if added else None

            return [
                ActivationResult(
                    canonical_entity_id=str(canonical_id),
                    canonical_code=canonical_code,
                    entity_type=entity_type,
                    action_taken=action,
                    member_record_ids=[str(record_id_a), str(record_id_b)],
                    membership_ids=membership_ids,
                    audit_event_id=audit_id,
                )
            ]

        else:
            # DISTINCT: ensure both records have separate Canonical Entities
            res_list = []
            for rec_id in [record_id_a, record_id_b]:
                mem = self._find_active_membership(session, rec_id, entity_type)
                if mem and mem.source_record_version_id == versions[rec_id] and mem.review_decision_id == decision.id:
                    continue
                if mem:
                    canon_entity = session.get(CanonicalEntity, mem.canonical_entity_id)
                    self._supersede_existing_memberships(session, rec_id, entity_type, now_dt)
                else:
                    canon_entity = CanonicalEntity(
                        id=uuid.uuid4(), canonical_code=self._generate_canonical_code(entity_type),
                        entity_type=entity_type, status=CanonicalStatus.ACTIVE.value,
                        created_at=now_dt, updated_at=now_dt,
                    )
                    session.add(canon_entity)
                    session.flush()
                canon_id, canon_code = canon_entity.id, canon_entity.canonical_code

                mem_id = uuid.uuid4()
                new_mem = CanonicalMembership(
                    id=mem_id, canonical_entity_id=canon_id, source_record_id=rec_id,
                    source_record_version_id=versions[rec_id], entity_type=entity_type,
                    valid_from=now_dt, status=MembershipStatus.USABLE.value,
                    review_decision_id=decision.id, created_at=now_dt,
                )
                session.add(new_mem)

                audit_id = self._log_audit_event(
                    session=session, action="UPDATE" if mem else "CREATE", entity_type=entity_type,
                    target_id=str(canon_id), actor_username=actor_username,
                    payload={
                        "decision_id": str(decision.id), "reason": "DISTINCT_DECISION_ACTIVATION",
                        "record_id": str(rec_id), "source_record_version_id": str(versions[rec_id]),
                    },
                )
                res_list.append(ActivationResult(
                    canonical_entity_id=str(canon_id), canonical_code=canon_code, entity_type=entity_type,
                    action_taken="REUSED" if mem else "CREATED", member_record_ids=[str(rec_id)],
                    membership_ids=[str(mem_id)], audit_event_id=audit_id,
                ))
            return res_list

    def _activate_cluster_records(
        self,
        session: Session,
        record_ids: List[UUID],
        entity_type: str,
        decision: ReviewDecision,
        versions: Dict[UUID, UUID],
        now_dt: datetime,
        actor_username: str,
    ) -> List[ActivationResult]:
        """Activate records of an approved cluster."""
        previous = session.scalars(select(CanonicalMembership).where(
            CanonicalMembership.review_decision_id == decision.id,
        )).all()
        if previous:
            active = {m.source_record_id: m for m in previous
                      if m.status == MembershipStatus.USABLE.value and m.valid_to is None}
            canonical_ids = {m.canonical_entity_id for m in active.values()}
            if (active.keys() != versions.keys() or len(canonical_ids) != 1
                    or any(active[record].source_record_version_id != version for record, version in versions.items())):
                raise ValueError("Approved cluster was already activated and its memberships have changed; review again.")
            canon = session.get(CanonicalEntity, canonical_ids.pop())
            return [ActivationResult(
                canonical_entity_id=str(canon.id), canonical_code=canon.canonical_code, entity_type=entity_type,
                action_taken="REUSED", member_record_ids=[str(record) for record in record_ids],
                membership_ids=[str(active[record].id) for record in record_ids],
            )]

        canon_id = uuid.uuid4()
        canon_code = self._generate_canonical_code(entity_type)
        canon_entity = CanonicalEntity(
            id=canon_id,
            canonical_code=canon_code,
            entity_type=entity_type,
            status=CanonicalStatus.ACTIVE.value,
            created_at=now_dt,
            updated_at=now_dt,
        )
        session.add(canon_entity)
        session.flush()

        membership_ids = []
        for rec_id in record_ids:
            self._supersede_existing_memberships(session, rec_id, entity_type, now_dt)
            mem_id = uuid.uuid4()
            mem = CanonicalMembership(
                id=mem_id,
                canonical_entity_id=canon_id,
                source_record_id=rec_id,
                source_record_version_id=versions[rec_id],
                entity_type=entity_type,
                valid_from=now_dt,
                valid_to=None,
                status=MembershipStatus.USABLE.value,
                review_decision_id=decision.id,
                created_at=now_dt,
            )
            session.add(mem)
            membership_ids.append(str(mem_id))

        audit_id = self._log_audit_event(
            session=session,
            action="APPROVE",
            entity_type=entity_type,
            target_id=str(canon_id),
            actor_username=actor_username,
            payload={
                "decision_id": str(decision.id),
                "decision_type": decision.decision_type,
                "cluster_records_count": len(record_ids),
                "canonical_code": canon_code,
                "source_versions": {str(record): str(version) for record, version in versions.items()},
            },
        )

        return [
            ActivationResult(
                canonical_entity_id=str(canon_id),
                canonical_code=canon_code,
                entity_type=entity_type,
                action_taken="CREATED",
                member_record_ids=[str(r) for r in record_ids],
                membership_ids=membership_ids,
                audit_event_id=audit_id,
            )
        ]

    def activate_singletons(
        self,
        session: Session,
        entity_type: str,
        source_system_codes: Optional[List[str]] = None,
        actor_username: str = "system_canonical_activator",
    ) -> SingletonActivationSummary:
        """
        Identify active source records without any active membership,
        and assign them into unique 1-to-1 Canonical Entities.
        """
        reserve_sqlite_writer(session)
        with session.begin_nested():
            return self._activate_singletons(session, entity_type, source_system_codes)

    def _activate_singletons(
        self, session: Session, entity_type: str, source_system_codes: Optional[List[str]],
    ) -> SingletonActivationSummary:
        stmt = (
            select(SourceRecord)
            .where(
                and_(
                    SourceRecord.entity_type == entity_type,
                    SourceRecord.status == "ACTIVE",
                )
            )
        )

        if source_system_codes:
            sys_subquery = select(SourceSystem.id).where(SourceSystem.source_code.in_(source_system_codes))
            stmt = stmt.where(SourceRecord.source_system_id.in_(sys_subquery))

        all_records = self._lock_source_records(session, stmt)
        now_dt = datetime.now(timezone.utc)

        # Query all records with active memberships upfront to eliminate N+1 roundtrips
        active_rec_ids = set(
            session.execute(
                select(CanonicalMembership.source_record_id).where(
                    and_(
                        CanonicalMembership.entity_type == entity_type,
                        CanonicalMembership.status == MembershipStatus.USABLE.value,
                        CanonicalMembership.valid_to.is_(None),
                    )
                )
            ).scalars().all()
        )

        # Singleton snapshots come from this transaction, with no review decision.
        current_versions = self._current_versions(session, [r.id for r in all_records if r.id not in active_rec_ids])

        activated_count = 0
        canon_count = 0
        mem_count = 0

        for rec in all_records:
            if rec.id in active_rec_ids:
                continue

            # Create new canonical entity
            canon_id = uuid.uuid4()
            canon_code = self._generate_canonical_code(entity_type)
            canon = CanonicalEntity(
                id=canon_id,
                canonical_code=canon_code,
                entity_type=entity_type,
                status=CanonicalStatus.ACTIVE.value,
                created_at=now_dt,
                updated_at=now_dt,
            )
            session.add(canon)

            mem_id = uuid.uuid4()
            mem = CanonicalMembership(
                id=mem_id,
                canonical_entity_id=canon_id,
                source_record_id=rec.id,
                source_record_version_id=current_versions.get(rec.id),
                entity_type=entity_type,
                valid_from=now_dt,
                valid_to=None,
                status=MembershipStatus.USABLE.value,
                review_decision_id=None,
                created_at=now_dt,
            )
            session.add(mem)
            active_rec_ids.add(rec.id)

            activated_count += 1
            canon_count += 1
            mem_count += 1

        session.flush()
        return SingletonActivationSummary(
            entity_type=entity_type,
            total_singletons_activated=activated_count,
            canonical_entities_created=canon_count,
            memberships_created=mem_count,
        )

    def _log_audit_event(
        self,
        session: Session,
        action: str,
        entity_type: str,
        target_id: str,
        actor_username: str,
        payload: Dict[str, Any],
    ) -> str:
        """Create auditable hash-chained AuditEvent."""
        now_dt = datetime.now(timezone.utc)
        payload_str = json.dumps(payload, sort_keys=True, default=str)
        evt_hash = hashlib.sha256(
            f"{action}:{entity_type}:{target_id}:{now_dt.isoformat()}:{payload_str}".encode("utf-8")
        ).hexdigest()

        evt = AuditEvent(
            id=uuid.uuid4(),
            event_type="CANONICAL_ACTIVATION",
            actor_username=actor_username,
            target_entity_type=entity_type,
            target_entity_id=target_id,
            action=action,
            details_payload=payload,
            event_hash=evt_hash,
            created_at=now_dt,
        )
        session.add(evt)
        session.flush()
        return str(evt.id)
