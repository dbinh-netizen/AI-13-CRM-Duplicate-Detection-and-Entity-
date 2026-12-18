"""W08 Temporal Reversal & Canonical Lifecycle Persistence Interface.

Module: backend.canonical.reversal_persistence

Provides the database-layer persistence contract for Backend Reversible Resolution
(Split, Unlink, Hold, Supersede, Canonical Redirect/Retirement, and Historical Queries)
without duplicating Backend HTTP/API orchestration logic.

Key Guarantees:
1. Never physically deletes CanonicalMembership or CanonicalEntity history.
2. Enforces half-open temporal intervals [valid_from, valid_to) with zero overlap.
3. Enforces Maker-Checker APPROVED ReviewDecision + stale mapping & version checks.
4. Idempotent on duplicate activation/correction for the same (source_record, decision, change_type).
5. Atomic savepoint rollback on any mid-transaction failure (zero orphan rows).
6. Concurrency safety via PostgreSQL advisory/row locks and SQLite BEGIN IMMEDIATE.
7. Never auto-selects surviving Canonical IDs without explicit caller approval input.
8. Preserves append-only hash-chained AuditEvents and marks dependent ExportJobs SUPERSEDED.
"""
from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence, Union
from uuid import UUID

from sqlalchemy import and_, desc, or_, select, text
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from backend.canonical.constants import CanonicalStatus, MembershipStatus
from backend.canonical.snapshot_transactions import reserve_sqlite_writer
from backend.models.canonical import CanonicalEntity, CanonicalField, CanonicalMembership
from backend.models.governance import (
    AuditEvent,
    ChangedMappingManifest,
    ExportJob,
    ExportManifestItem,
)
from backend.models.intake import SourceRecord, SourceRecordVersion
from backend.models.review import ReviewDecision


# ---------------------------------------------------------------------------
# Typed Persistence Exceptions (mapped cleanly by Backend API layer)
# ---------------------------------------------------------------------------

class ReversalPersistenceError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class ReversalNotFoundError(ReversalPersistenceError):
    pass


class ReversalValidationError(ReversalPersistenceError):
    pass


class ReversalStaleMappingError(ReversalPersistenceError):
    pass


class ReversalConflictError(ReversalPersistenceError):
    pass


# ---------------------------------------------------------------------------
# Persistence Data Contracts
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class TemporalCorrectionCommand:
    """Explicit persistence command for a single source record reversal/correction."""

    source_record_id: Union[UUID, str]
    review_decision_id: Union[UUID, str]
    expected_active_membership_id: Union[UUID, str]
    change_type: str  # SPLIT, UNLINK, HOLD, SUPERSEDE
    reason: str
    actor_user_id: Union[UUID, str]
    actor_username: str
    effective_at: Optional[datetime] = None
    expected_source_record_version_id: Optional[Union[UUID, str]] = None
    # Explicit surviving/target Canonical ID policy — persistence layer never guesses:
    target_canonical_entity_id: Optional[Union[UUID, str]] = None
    create_new_canonical_code: Optional[str] = None


@dataclass(frozen=True)
class TemporalCorrectionResult:
    source_record_id: str
    change_type: str
    old_canonical_entity_id: str
    new_canonical_entity_id: Optional[str]
    old_membership_id: str
    new_membership_id: Optional[str]
    manifest_ids: List[str] = field(default_factory=list)
    superseded_export_job_ids: List[str] = field(default_factory=list)
    audit_event_id: Optional[str] = None
    idempotent_replay: bool = False


@dataclass(frozen=True)
class CanonicalRedirectResult:
    source_canonical_entity_id: str
    target_canonical_entity_id: str
    status: str
    audit_event_id: str


@dataclass(frozen=True)
class HistoricalSnapshot:
    source_record_id: str
    as_of: datetime
    membership_id: Optional[str]
    canonical_entity_id: Optional[str]
    canonical_code: Optional[str]
    status: Optional[str]
    source_record_version_id: Optional[str]
    review_decision_id: Optional[str]
    valid_from: Optional[datetime]
    valid_to: Optional[datetime]


# ---------------------------------------------------------------------------
# Persistence Service
# ---------------------------------------------------------------------------

class TemporalReversalPersistence:
    """Database persistence interface for W08 Reversible Resolution."""

    VALID_CHANGE_TYPES = {"SPLIT", "UNLINK", "HOLD", "SUPERSEDE"}
    _ACTION_MAP = {
        "SPLIT": "SPLIT",
        "UNLINK": "UNLINK",
        "HOLD": "HOLD",
        "SUPERSEDE": "SUPERSEDE",
    }

    @staticmethod
    def _to_uuid(val: Union[UUID, str]) -> UUID:
        return val if isinstance(val, UUID) else UUID(str(val))

    @staticmethod
    def _ensure_utc(dt: Optional[datetime]) -> datetime:
        if dt is None:
            return datetime.now(timezone.utc)
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)

    @staticmethod
    def _lock_key(identifier: UUID) -> int:
        """Deterministic signed 64-bit key for pg_advisory_xact_lock."""
        digest = hashlib.sha256(str(identifier).encode("utf-8")).digest()
        val = int.from_bytes(digest[:8], "big", signed=False)
        return val - (1 << 64) if val >= (1 << 63) else val

    def _acquire_locks(self, session: Session, record_ids: Sequence[UUID]) -> None:
        dialect = session.get_bind().dialect.name
        if dialect == "sqlite":
            reserve_sqlite_writer(session)
            return
        if dialect == "postgresql":
            for rid in sorted(set(record_ids)):
                session.execute(
                    text("SELECT pg_advisory_xact_lock(:key)"),
                    {"key": self._lock_key(rid)},
                )
            session.execute(
                select(SourceRecord.id)
                .where(SourceRecord.id.in_(sorted(set(record_ids))))
                .order_by(SourceRecord.id)
                .with_for_update()
            ).all()

    def _append_audit_event(
        self,
        session: Session,
        *,
        event_type: str,
        actor_id: UUID,
        actor_username: str,
        target_entity_type: str,
        target_entity_id: str,
        action: str,
        details_payload: Dict[str, Any],
    ) -> AuditEvent:
        latest = session.execute(
            select(AuditEvent.event_hash)
            .order_by(desc(AuditEvent.created_at), desc(AuditEvent.id))
            .limit(1)
        ).scalar_one_or_none()
        created_at = datetime.now(timezone.utc)
        canonical_json = json.dumps(
            {
                "event_type": event_type,
                "actor_id": str(actor_id),
                "target_entity_type": target_entity_type,
                "target_entity_id": target_entity_id,
                "action": action,
                "details_payload": details_payload,
                "previous_event_hash": latest,
                "created_at": created_at.isoformat(),
            },
            sort_keys=True,
            default=str,
        )
        event_hash = hashlib.sha256(canonical_json.encode("utf-8")).hexdigest()
        audit = AuditEvent(
            event_type=event_type,
            actor_id=actor_id,
            actor_username=actor_username,
            target_entity_type=target_entity_type,
            target_entity_id=target_entity_id,
            action=action,
            details_payload=details_payload,
            previous_event_hash=latest,
            event_hash=event_hash,
            created_at=created_at,
        )
        session.add(audit)
        session.flush()
        return audit

    def _validate_approved_decision(self, session: Session, decision_id: UUID) -> ReviewDecision:
        decision = session.get(ReviewDecision, decision_id)
        if decision is None:
            raise ReversalNotFoundError("DECISION_NOT_FOUND", f"ReviewDecision '{decision_id}' not found.")
        if decision.status != "APPROVED":
            raise ReversalValidationError(
                "DECISION_NOT_APPROVED",
                f"ReviewDecision '{decision_id}' status is '{decision.status}'; must be 'APPROVED'.",
            )
        if decision.approved_by is None or decision.approved_at is None:
            raise ReversalValidationError(
                "MISSING_APPROVER",
                f"ReviewDecision '{decision_id}' is missing independent approver metadata.",
            )
        if decision.proposed_by == decision.approved_by:
            raise ReversalValidationError(
                "SELF_APPROVAL_BLOCKED",
                "Maker-Checker violation: proposer and approver cannot be the same user.",
            )
        return decision

    def apply_temporal_correction(
        self,
        session: Session,
        cmd: TemporalCorrectionCommand,
    ) -> TemporalCorrectionResult:
        """Atomically close an active membership and optionally create its corrected replacement.

        Caller owns the outer commit/rollback; this method wraps mutations in a nested
        SAVEPOINT so any mid-operation failure leaves zero partial state.
        """
        change_type = cmd.change_type.upper()
        if change_type not in self.VALID_CHANGE_TYPES:
            raise ReversalValidationError(
                "INVALID_CHANGE_TYPE",
                f"Unsupported change_type '{cmd.change_type}'. Allowed: {sorted(self.VALID_CHANGE_TYPES)}.",
            )
        if not cmd.reason or not cmd.reason.strip():
            raise ReversalValidationError("REASON_REQUIRED", "Correction reason is mandatory.")

        needs_target = change_type in {"SPLIT", "SUPERSEDE"}
        if needs_target and not (cmd.target_canonical_entity_id or cmd.create_new_canonical_code):
            raise ReversalValidationError(
                "EXPLICIT_CANONICAL_TARGET_REQUIRED",
                "Persistence layer never auto-selects surviving Canonical IDs; "
                "provide explicit target_canonical_entity_id or create_new_canonical_code.",
            )
        if cmd.target_canonical_entity_id and cmd.create_new_canonical_code:
            raise ReversalValidationError(
                "AMBIGUOUS_CANONICAL_TARGET",
                "Provide either target_canonical_entity_id OR create_new_canonical_code, not both.",
            )

        rec_id = self._to_uuid(cmd.source_record_id)
        dec_id = self._to_uuid(cmd.review_decision_id)
        expected_mem_id = self._to_uuid(cmd.expected_active_membership_id)
        actor_id = self._to_uuid(cmd.actor_user_id)
        effective_at = self._ensure_utc(cmd.effective_at)

        try:
            with session.begin_nested():
                self._acquire_locks(session, [rec_id])

                decision = self._validate_approved_decision(session, dec_id)
                source_rec = session.get(SourceRecord, rec_id)
                if source_rec is None:
                    raise ReversalNotFoundError("SOURCE_RECORD_NOT_FOUND", f"SourceRecord '{rec_id}' not found.")

                # 1. Idempotency / duplicate activation guard
                existing_manifests = session.execute(
                    select(ChangedMappingManifest).where(
                        and_(
                            ChangedMappingManifest.source_record_id == rec_id,
                            ChangedMappingManifest.review_decision_id == dec_id,
                            ChangedMappingManifest.change_type == change_type,
                        )
                    )
                ).scalars().all()
                if existing_manifests:
                    first = existing_manifests[0]
                    return TemporalCorrectionResult(
                        source_record_id=str(rec_id),
                        change_type=change_type,
                        old_canonical_entity_id=str(first.old_canonical_entity_id),
                        new_canonical_entity_id=str(first.new_canonical_entity_id) if first.new_canonical_entity_id else None,
                        old_membership_id=str(first.old_membership_id),
                        new_membership_id=str(first.new_membership_id) if first.new_membership_id else None,
                        manifest_ids=[str(m.id) for m in existing_manifests],
                        superseded_export_job_ids=[
                            str(m.affected_export_job_id) for m in existing_manifests if m.affected_export_job_id
                        ],
                        audit_event_id=None,
                        idempotent_replay=True,
                    )

                # 2. Verify current active membership matches caller's expected version (stale mapping guard)
                active_memberships = session.execute(
                    select(CanonicalMembership).where(
                        and_(
                            CanonicalMembership.source_record_id == rec_id,
                            CanonicalMembership.status == MembershipStatus.USABLE.value,
                            CanonicalMembership.valid_to.is_(None),
                        )
                    )
                ).scalars().all()
                if len(active_memberships) != 1 or active_memberships[0].id != expected_mem_id:
                    raise ReversalStaleMappingError(
                        "STALE_ACTIVE_MEMBERSHIP",
                        f"Expected active membership '{expected_mem_id}' does not match current active state "
                        f"({[str(m.id) for m in active_memberships]}).",
                    )
                old_mem = active_memberships[0]

                # 3. Verify SourceRecordVersion freshness if expected version supplied
                current_version = session.execute(
                    select(SourceRecordVersion).where(
                        and_(
                            SourceRecordVersion.source_record_id == rec_id,
                            SourceRecordVersion.is_current.is_(True),
                        )
                    )
                ).scalar_one_or_none()
                if cmd.expected_source_record_version_id is not None:
                    expected_ver_id = self._to_uuid(cmd.expected_source_record_version_id)
                    if current_version is None or current_version.id != expected_ver_id:
                        raise ReversalStaleMappingError(
                            "STALE_SOURCE_VERSION",
                            f"Expected current SourceRecordVersion '{expected_ver_id}' is stale "
                            f"(actual: '{current_version.id if current_version else None}').",
                        )
                pinned_version_id = (
                    current_version.id if current_version is not None else old_mem.source_record_version_id
                )

                # 4. Validate half-open temporal boundary: effective_at > old_mem.valid_from
                old_valid_from = self._ensure_utc(old_mem.valid_from)
                if effective_at <= old_valid_from:
                    raise ReversalValidationError(
                        "INVALID_TEMPORAL_BOUNDARY",
                        f"effective_at ({effective_at.isoformat()}) must be strictly after "
                        f"current valid_from ({old_valid_from.isoformat()}).",
                    )

                # 5. Close old membership without deleting history
                old_mem.valid_to = effective_at
                old_mem.status = (
                    MembershipStatus.HELD.value
                    if change_type == "HOLD"
                    else MembershipStatus.SUPERSEDED.value
                )
                session.flush()

                # 6. Optionally create corrected replacement membership
                new_canonical_id: Optional[UUID] = None
                new_mem: Optional[CanonicalMembership] = None
                if needs_target:
                    if cmd.target_canonical_entity_id:
                        target_uuid = self._to_uuid(cmd.target_canonical_entity_id)
                        target_entity = session.get(CanonicalEntity, target_uuid)
                        if target_entity is None:
                            raise ReversalNotFoundError(
                                "TARGET_CANONICAL_NOT_FOUND",
                                f"Target CanonicalEntity '{target_uuid}' not found.",
                            )
                        if target_entity.entity_type != source_rec.entity_type:
                            raise ReversalValidationError(
                                "ENTITY_POOL_MISMATCH",
                                f"Target entity pool '{target_entity.entity_type}' != source pool '{source_rec.entity_type}'.",
                            )
                        if target_entity.status != CanonicalStatus.ACTIVE.value:
                            raise ReversalConflictError(
                                "TARGET_CANONICAL_NOT_ACTIVE",
                                f"Target CanonicalEntity '{target_uuid}' status is '{target_entity.status}'; cannot reuse retired/non-active ID.",
                            )
                        new_canonical_id = target_entity.id
                    else:
                        new_entity = CanonicalEntity(
                            canonical_code=cmd.create_new_canonical_code.strip(),
                            entity_type=source_rec.entity_type,
                            status=CanonicalStatus.ACTIVE.value,
                            created_by=actor_id,
                        )
                        session.add(new_entity)
                        session.flush()
                        new_canonical_id = new_entity.id

                    new_mem = CanonicalMembership(
                        canonical_entity_id=new_canonical_id,
                        source_record_id=rec_id,
                        source_record_version_id=pinned_version_id,
                        entity_type=source_rec.entity_type,
                        valid_from=effective_at,
                        valid_to=None,
                        status=MembershipStatus.USABLE.value,
                        review_decision_id=dec_id,
                    )
                    session.add(new_mem)
                    session.flush()

                # 7. Supersede dependent exports & write ChangedMappingManifest rows (REV 07)
                export_items = session.execute(
                    select(ExportManifestItem).where(
                        ExportManifestItem.canonical_membership_id == old_mem.id
                    )
                ).scalars().all()

                superseded_job_ids: List[UUID] = []
                for item in export_items:
                    item.is_superseded = True
                    job = session.get(ExportJob, item.export_job_id)
                    if job is not None and job.status != "SUPERSEDED":
                        job.status = "SUPERSEDED"
                        superseded_job_ids.append(job.id)
                session.flush()

                manifest_rows: List[ChangedMappingManifest] = []
                affected_targets: List[Optional[UUID]] = list(dict.fromkeys(superseded_job_ids)) or [None]
                for job_id in affected_targets:
                    manifest = ChangedMappingManifest(
                        source_record_id=rec_id,
                        old_canonical_entity_id=old_mem.canonical_entity_id,
                        new_canonical_entity_id=new_canonical_id,
                        old_membership_id=old_mem.id,
                        new_membership_id=new_mem.id if new_mem else None,
                        review_decision_id=dec_id,
                        affected_export_job_id=job_id,
                        change_type=change_type,
                        reason=cmd.reason.strip(),
                    )
                    session.add(manifest)
                    manifest_rows.append(manifest)
                session.flush()

                # 8. Append immutable AuditEvent linking proposal, approval & rationale
                audit = self._append_audit_event(
                    session,
                    event_type=f"TEMPORAL_REVERSAL_{change_type}",
                    actor_id=actor_id,
                    actor_username=cmd.actor_username,
                    target_entity_type="CanonicalMembership",
                    target_entity_id=str(old_mem.id),
                    action=self._ACTION_MAP[change_type],
                    details_payload={
                        "source_record_id": str(rec_id),
                        "source_record_version_id": str(pinned_version_id) if pinned_version_id else None,
                        "old_canonical_entity_id": str(old_mem.canonical_entity_id),
                        "new_canonical_entity_id": str(new_canonical_id) if new_canonical_id else None,
                        "old_membership_id": str(old_mem.id),
                        "new_membership_id": str(new_mem.id) if new_mem else None,
                        "review_decision_id": str(dec_id),
                        "review_task_id": str(decision.review_task_id),
                        "proposed_by": str(decision.proposed_by),
                        "approved_by": str(decision.approved_by),
                        "decision_rationale": decision.decision_rationale,
                        "correction_reason": cmd.reason.strip(),
                        "effective_at": effective_at.isoformat(),
                        "superseded_export_job_ids": [str(jid) for jid in superseded_job_ids],
                    },
                )

                return TemporalCorrectionResult(
                    source_record_id=str(rec_id),
                    change_type=change_type,
                    old_canonical_entity_id=str(old_mem.canonical_entity_id),
                    new_canonical_entity_id=str(new_canonical_id) if new_canonical_id else None,
                    old_membership_id=str(old_mem.id),
                    new_membership_id=str(new_mem.id) if new_mem else None,
                    manifest_ids=[str(m.id) for m in manifest_rows],
                    superseded_export_job_ids=[str(jid) for jid in superseded_job_ids],
                    audit_event_id=str(audit.id),
                    idempotent_replay=False,
                )
        except ReversalPersistenceError:
            raise
        except (IntegrityError, OperationalError) as exc:
            raise ReversalConflictError("DB_INTEGRITY_OR_LOCK_CONFLICT", str(exc)) from exc

    def set_canonical_redirect(
        self,
        session: Session,
        *,
        source_canonical_entity_id: Union[UUID, str],
        target_canonical_entity_id: Union[UUID, str],
        retirement_reason: str,
        actor_user_id: Union[UUID, str],
        actor_username: str,
        retire_status: str = CanonicalStatus.RETIRED.value,
    ) -> CanonicalRedirectResult:
        """Retire/redirect a CanonicalEntity to an explicitly approved target with cycle protection."""
        src_id = self._to_uuid(source_canonical_entity_id)
        tgt_id = self._to_uuid(target_canonical_entity_id)
        actor_id = self._to_uuid(actor_user_id)

        if src_id == tgt_id:
            raise ReversalConflictError("SELF_REDIRECT_BLOCKED", "CanonicalEntity cannot redirect to itself.")
        if retire_status not in {CanonicalStatus.RETIRED.value, CanonicalStatus.MERGED.value, CanonicalStatus.SPLIT.value}:
            raise ReversalValidationError("INVALID_RETIRE_STATUS", f"Invalid retire_status '{retire_status}'.")

        try:
            with session.begin_nested():
                src = session.get(CanonicalEntity, src_id)
                tgt = session.get(CanonicalEntity, tgt_id)
                if src is None:
                    raise ReversalNotFoundError("SOURCE_CANONICAL_NOT_FOUND", f"CanonicalEntity '{src_id}' not found.")
                if tgt is None:
                    raise ReversalNotFoundError("TARGET_CANONICAL_NOT_FOUND", f"CanonicalEntity '{tgt_id}' not found.")
                if src.entity_type != tgt.entity_type:
                    raise ReversalValidationError("ENTITY_POOL_MISMATCH", "Cannot redirect across ACCOUNT/CONTACT pools.")

                # Traverse redirect chain to prevent multi-hop cycles (also enforced by 0016 DB trigger)
                visited = {src_id}
                curr: Optional[CanonicalEntity] = tgt
                depth = 0
                while curr is not None and depth < 32:
                    if curr.id in visited:
                        raise ReversalConflictError(
                            "CANONICAL_REDIRECT_CYCLE",
                            f"Redirect {src_id} -> {tgt_id} creates a cycle.",
                        )
                    visited.add(curr.id)
                    if curr.redirect_to_canonical_id is None:
                        break
                    curr = session.get(CanonicalEntity, curr.redirect_to_canonical_id)
                    depth += 1

                now = datetime.now(timezone.utc)
                src.status = retire_status
                src.redirect_to_canonical_id = tgt_id
                src.retired_at = now
                src.retirement_reason = retirement_reason.strip()
                session.flush()

                audit = self._append_audit_event(
                    session,
                    event_type="CANONICAL_ENTITY_REDIRECTED",
                    actor_id=actor_id,
                    actor_username=actor_username,
                    target_entity_type="CanonicalEntity",
                    target_entity_id=str(src_id),
                    action="SUPERSEDE",
                    details_payload={
                        "source_canonical_entity_id": str(src_id),
                        "target_canonical_entity_id": str(tgt_id),
                        "new_status": retire_status,
                        "retirement_reason": retirement_reason.strip(),
                    },
                )
                return CanonicalRedirectResult(
                    source_canonical_entity_id=str(src_id),
                    target_canonical_entity_id=str(tgt_id),
                    status=retire_status,
                    audit_event_id=str(audit.id),
                )
        except ReversalPersistenceError:
            raise
        except IntegrityError as exc:
            raise ReversalConflictError("DB_REDIRECT_CONSTRAINT_VIOLATION", str(exc)) from exc

    def query_membership_as_of(
        self,
        session: Session,
        source_record_id: Union[UUID, str],
        as_of: datetime,
    ) -> HistoricalSnapshot:
        """Point-in-time historical query returning the membership active at `as_of`."""
        rec_id = self._to_uuid(source_record_id)
        as_of_utc = self._ensure_utc(as_of)

        row = session.execute(
            select(CanonicalMembership, CanonicalEntity.canonical_code)
            .join(CanonicalEntity, CanonicalEntity.id == CanonicalMembership.canonical_entity_id)
            .where(
                and_(
                    CanonicalMembership.source_record_id == rec_id,
                    CanonicalMembership.valid_from <= as_of_utc,
                    or_(
                        CanonicalMembership.valid_to.is_(None),
                        CanonicalMembership.valid_to > as_of_utc,
                    ),
                )
            )
            .order_by(desc(CanonicalMembership.valid_from))
            .limit(1)
        ).first()

        if row is None:
            return HistoricalSnapshot(
                source_record_id=str(rec_id),
                as_of=as_of_utc,
                membership_id=None,
                canonical_entity_id=None,
                canonical_code=None,
                status=None,
                source_record_version_id=None,
                review_decision_id=None,
                valid_from=None,
                valid_to=None,
            )

        mem, code = row
        return HistoricalSnapshot(
            source_record_id=str(rec_id),
            as_of=as_of_utc,
            membership_id=str(mem.id),
            canonical_entity_id=str(mem.canonical_entity_id),
            canonical_code=code,
            status=mem.status,
            source_record_version_id=str(mem.source_record_version_id) if mem.source_record_version_id else None,
            review_decision_id=str(mem.review_decision_id) if mem.review_decision_id else None,
            valid_from=mem.valid_from,
            valid_to=mem.valid_to,
        )

    def query_entity_history(
        self,
        session: Session,
        canonical_entity_id: Union[UUID, str],
    ) -> Dict[str, Any]:
        """Retrieve complete membership, canonical field, manifest, and audit history for Backend/QA."""
        ent_id = self._to_uuid(canonical_entity_id)
        entity = session.get(CanonicalEntity, ent_id)
        if entity is None:
            raise ReversalNotFoundError("CANONICAL_NOT_FOUND", f"CanonicalEntity '{ent_id}' not found.")

        memberships = session.execute(
            select(CanonicalMembership)
            .where(CanonicalMembership.canonical_entity_id == ent_id)
            .order_by(CanonicalMembership.valid_from, CanonicalMembership.created_at)
        ).scalars().all()

        fields = session.execute(
            select(CanonicalField)
            .where(CanonicalField.canonical_entity_id == ent_id)
            .order_by(CanonicalField.field_name, CanonicalField.valid_from)
        ).scalars().all()

        manifests = session.execute(
            select(ChangedMappingManifest)
            .where(
                or_(
                    ChangedMappingManifest.old_canonical_entity_id == ent_id,
                    ChangedMappingManifest.new_canonical_entity_id == ent_id,
                )
            )
            .order_by(ChangedMappingManifest.created_at)
        ).scalars().all()

        mem_ids = {str(m.id) for m in memberships}
        target_ids = mem_ids | {str(ent_id)}
        audits = session.execute(
            select(AuditEvent)
            .where(AuditEvent.target_entity_id.in_(target_ids))
            .order_by(AuditEvent.created_at)
        ).scalars().all()

        return {
            "canonical_entity": {
                "id": str(entity.id),
                "canonical_code": entity.canonical_code,
                "entity_type": entity.entity_type,
                "status": entity.status,
                "redirect_to_canonical_id": str(entity.redirect_to_canonical_id) if entity.redirect_to_canonical_id else None,
                "retired_at": entity.retired_at.isoformat() if entity.retired_at else None,
                "retirement_reason": entity.retirement_reason,
            },
            "memberships": [
                {
                    "id": str(m.id),
                    "source_record_id": str(m.source_record_id),
                    "source_record_version_id": str(m.source_record_version_id) if m.source_record_version_id else None,
                    "status": m.status,
                    "valid_from": m.valid_from.isoformat(),
                    "valid_to": m.valid_to.isoformat() if m.valid_to else None,
                    "review_decision_id": str(m.review_decision_id) if m.review_decision_id else None,
                }
                for m in memberships
            ],
            "canonical_fields": [
                {
                    "id": str(f.id),
                    "field_name": f.field_name,
                    "field_value": f.field_value,
                    "precedence_rule": f.precedence_rule,
                    "is_current": f.is_current,
                    "valid_from": f.valid_from.isoformat(),
                    "valid_to": f.valid_to.isoformat() if f.valid_to else None,
                }
                for f in fields
            ],
            "changed_mapping_manifests": [
                {
                    "id": str(cm.id),
                    "change_type": cm.change_type,
                    "source_record_id": str(cm.source_record_id),
                    "old_canonical_entity_id": str(cm.old_canonical_entity_id),
                    "new_canonical_entity_id": str(cm.new_canonical_entity_id) if cm.new_canonical_entity_id else None,
                    "review_decision_id": str(cm.review_decision_id),
                    "affected_export_job_id": str(cm.affected_export_job_id) if cm.affected_export_job_id else None,
                    "reason": cm.reason,
                }
                for cm in manifests
            ],
            "audit_events": [
                {
                    "id": str(a.id),
                    "event_type": a.event_type,
                    "action": a.action,
                    "actor_username": a.actor_username,
                    "target_entity_type": a.target_entity_type,
                    "target_entity_id": a.target_entity_id,
                    "event_hash": a.event_hash,
                    "created_at": a.created_at.isoformat(),
                }
                for a in audits
            ],
        }
