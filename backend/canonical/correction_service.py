"""W08 Reversible Resolution & Batch Split Orchestration Service.

Implements Maker-Checker correction lifecycle, W08 Batch SPLIT/UNLINK orchestration,
strict security & UserAccessScope enforcement before state disclosure or replay,
and PII-safe History v1 projection.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple, Union
from uuid import UUID

from sqlalchemy import and_, desc, select
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from backend.api.canonical_schemas import (
    CanonicalAuditTrailItem,
    CanonicalDecisionRef,
    CanonicalEntityDetailResponse,
    CanonicalMembershipLinkView,
    CanonicalMembershipSummary,
    CanonicalRedirectInfo,
    CanonicalVersionRef,
    W08CorrectionActivationRequest,
    W08CorrectionActivationResponse,
    W08CorrectionAdjudicateRequest,
    W08CorrectionAdjudicateResponse,
    W08CorrectionCreateRequest,
    W08CorrectionItemView,
    W08CorrectionProposalView,
    W08CorrectionQueueResponse,
    W08EntityHistoryResponse,
    W08EntityRefSummary,
    W08HistoryFieldMetadataItem,
    W08HistoryManifestItem,
    W08HistoryMembershipItem,
)
from backend.canonical.constants import CanonicalStatus, MembershipStatus
from backend.canonical.reversal_persistence import (
    BatchCorrectionItem,
    BatchTemporalCorrectionCommand,
    ReversalAuthorizationError,
    ReversalConflictError,
    ReversalNotFoundError,
    ReversalStaleMappingError,
    ReversalValidationError,
    TemporalReversalPersistence,
)
from backend.canonical.snapshot_transactions import reserve_sqlite_writer
from backend.models.access_control import User
from backend.models.canonical import CanonicalEntity, CanonicalMembership
from backend.models.correction import CorrectionProposal, CorrectionProposalItem
from backend.models.governance import AuditEvent, ChangedMappingManifest
from backend.models.intake import SourceRecord, SourceRecordVersion, SourceSystem
from backend.models.review import ReviewDecision, ReviewTask
from backend.review.evidence_snapshot import (
    ActorRevokedError,
    verify_active_db_user_with_security_state,
    verify_entity_full_access_scope,
)
from backend.review.security import verify_independent_approver


TERMINAL_PROPOSAL_STATUSES = {"REJECTED", "REQUEST_MORE_EVIDENCE", "EXECUTED"}
OPEN_PROPOSAL_STATUSES = {"PENDING_APPROVAL", "DEFERRED", "APPROVED"}


class CorrectionRevokedError(ActorRevokedError):
    """401 HTTP exception marker for inactive or revoked users."""


class CorrectionAuthError(PermissionError):
    """403 HTTP exception marker for RBAC, self-approval, or scope failures."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class CorrectionNotFoundError(LookupError):
    """404 HTTP exception marker."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class CorrectionConflictError(RuntimeError):
    """409 HTTP exception marker for stale state, replay mismatch, or concurrency."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class CorrectionValidationError(ValueError):
    """422 HTTP exception marker for invalid W08 payloads or BA invariants."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _sha256_json(payload: Dict[str, Any]) -> str:
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _resolve_reason_fields(
    decision_reason: Optional[str],
    adjudication_notes: Optional[str],
) -> Optional[str]:
    clean_reason = decision_reason.strip() if decision_reason and decision_reason.strip() else None
    clean_notes = adjudication_notes.strip() if adjudication_notes and adjudication_notes.strip() else None
    if clean_reason and clean_notes and clean_reason != clean_notes:
        raise CorrectionValidationError(
            "CONFLICTING_REASON_FIELDS",
            "decision_reason and adjudication_notes must match when both are provided.",
        )
    return clean_reason or clean_notes


class W08CorrectionService:
    """Orchestrates W08 Reversible Resolution Proposals, Adjudication, Activation, and History."""

    def __init__(self, reversal_persistence: Optional[TemporalReversalPersistence] = None):
        self.reversal_persistence = reversal_persistence or TemporalReversalPersistence()

    @staticmethod
    def _auth_w08_user(
        session: Session,
        user_id: Union[str, UUID],
        *,
        required_roles: Set[str],
        required_permissions: Set[str],
        forbid_admin: bool = True,
    ) -> Tuple[User, Set[str], Set[str]]:
        try:
            return verify_active_db_user_with_security_state(
                session=session,
                user_id=user_id,
                required_roles=required_roles,
                required_permissions=required_permissions,
                forbid_admin=forbid_admin,
            )
        except ActorRevokedError as exc:
            raise CorrectionRevokedError(exc.message, code=exc.code) from exc
        except PermissionError as exc:
            raise CorrectionAuthError("FORBIDDEN", str(exc)) from exc

    @staticmethod
    def _append_audit_event(
        session: Session,
        *,
        event_type: str,
        actor: User,
        target_type: str,
        target_id: str,
        action: str,
        details: Dict[str, Any],
    ) -> AuditEvent:
        latest = session.execute(
            select(AuditEvent.event_hash)
            .order_by(desc(AuditEvent.created_at), desc(AuditEvent.id))
            .limit(1)
        ).scalar_one_or_none()
        now_dt = datetime.now(timezone.utc)
        ev_hash = _sha256_json(
            {
                "event_type": event_type,
                "actor_id": str(actor.id),
                "target_entity_type": target_type,
                "target_entity_id": target_id,
                "action": action,
                "details_payload": details,
                "previous_event_hash": latest,
                "created_at": now_dt.isoformat(),
            }
        )
        audit = AuditEvent(
            event_type=event_type,
            actor_id=actor.id,
            actor_username=actor.username,
            target_entity_type=target_type,
            target_entity_id=target_id,
            action=action,
            details_payload=details,
            previous_event_hash=latest,
            event_hash=ev_hash,
            created_at=now_dt,
        )
        session.add(audit)
        session.flush()
        return audit

    @staticmethod
    def _lock_proposal_nowait(session: Session, proposal_id: UUID) -> Optional[CorrectionProposal]:
        try:
            return session.execute(
                select(CorrectionProposal)
                .where(CorrectionProposal.id == proposal_id)
                .with_for_update(nowait=True)
            ).scalar_one_or_none()
        except OperationalError as exc:
            if getattr(exc.orig, "pgcode", None) in ("55P03", "40P01", "40001"):
                raise CorrectionConflictError(
                    "CONCURRENT_ADJUDICATION_BUSY",
                    "CorrectionProposal is locked by another concurrent adjudication.",
                ) from exc
            raise

    @staticmethod
    def _compute_snapshot_fingerprint(
        *,
        canonical_entity_id: UUID,
        entity_status: str,
        change_type: str,
        target_mode: str,
        total_usable_count: int,
        pinned_items: Sequence[Dict[str, Any]],
    ) -> str:
        ordered = sorted(pinned_items, key=lambda x: str(x["source_record_id"]))
        return _sha256_json(
            {
                "canonical_entity_id": str(canonical_entity_id),
                "entity_status": entity_status,
                "change_type": change_type,
                "target_mode": target_mode,
                "persist_must_not_merge": True,
                "effective_at": None,
                "total_usable_count": total_usable_count,
                "items": [
                    {
                        "source_record_id": str(i["source_record_id"]),
                        "membership_id": str(i["membership_id"]),
                        "version_id": str(i["version_id"]),
                        "version_number": int(i["version_number"]),
                        "source_status": str(i["source_status"]),
                    }
                    for i in ordered
                ],
            }
        )

    @staticmethod
    def _compute_adjudication_fingerprint(
        *,
        proposal: CorrectionProposal,
        checker_id: UUID,
        action: str,
        resolved_reason: Optional[str],
        rejection_reason: Optional[str],
        expected_snapshot_fingerprint: Optional[str],
        expected_active_membership_ids: Optional[Sequence[UUID]],
        expected_source_record_version_ids: Optional[Sequence[UUID]],
    ) -> str:
        return _sha256_json(
            {
                "proposal_id": str(proposal.id),
                "checker_id": str(checker_id),
                "action": action,
                "decision_reason": resolved_reason,
                "rejection_reason": rejection_reason,
                "proposal_snapshot_fingerprint": proposal.snapshot_fingerprint,
                "expected_snapshot_fingerprint_present": expected_snapshot_fingerprint is not None,
                "expected_snapshot_fingerprint": expected_snapshot_fingerprint,
                "expected_active_membership_ids_present": expected_active_membership_ids is not None,
                "expected_active_membership_ids": (
                    sorted(str(x) for x in expected_active_membership_ids)
                    if expected_active_membership_ids is not None
                    else None
                ),
                "expected_source_record_version_ids_present": expected_source_record_version_ids is not None,
                "expected_source_record_version_ids": (
                    sorted(str(x) for x in expected_source_record_version_ids)
                    if expected_source_record_version_ids is not None
                    else None
                ),
            }
        )

    def _evaluate_live_staleness(
        self,
        session: Session,
        proposal: CorrectionProposal,
        items: Sequence[CorrectionProposalItem],
    ) -> Tuple[bool, bool, List[str]]:
        stale_reasons: List[str] = []
        is_mem_stale = False
        is_ev_stale = False

        entity = session.get(CanonicalEntity, proposal.canonical_entity_id)
        if entity is None or entity.status != CanonicalStatus.ACTIVE.value:
            is_mem_stale = True
            stale_reasons.append(
                f"Source CanonicalEntity status is '{entity.status if entity else 'MISSING'}', expected ACTIVE."
            )

        all_usable = session.execute(
            select(CanonicalMembership).where(
                CanonicalMembership.canonical_entity_id == proposal.canonical_entity_id,
                CanonicalMembership.status == MembershipStatus.USABLE.value,
                CanonicalMembership.valid_to.is_(None),
            )
        ).scalars().all()
        usable_by_rec = {m.source_record_id: m for m in all_usable}

        live_pinned: List[Dict[str, Any]] = []
        for item in items:
            rec = session.get(SourceRecord, item.source_record_id)
            live_mem = usable_by_rec.get(item.source_record_id)
            if live_mem is None or live_mem.id != item.expected_active_membership_id:
                is_mem_stale = True
                stale_reasons.append(
                    f"Active membership changed for source_record '{item.source_record_id}'."
                )
            cur_ver = session.execute(
                select(SourceRecordVersion).where(
                    SourceRecordVersion.source_record_id == item.source_record_id,
                    SourceRecordVersion.is_current.is_(True),
                )
            ).scalar_one_or_none()
            if cur_ver is None or cur_ver.id != item.expected_source_record_version_id:
                is_ev_stale = True
                stale_reasons.append(
                    f"Current SourceRecordVersion changed for source_record '{item.source_record_id}'."
                )
            if rec is None or rec.status != "ACTIVE":
                is_ev_stale = True
                stale_reasons.append(
                    f"SourceRecord '{item.source_record_id}' status is '{rec.status if rec else 'MISSING'}'."
                )
            if rec is not None and live_mem is not None and cur_ver is not None:
                live_pinned.append(
                    {
                        "source_record_id": rec.id,
                        "membership_id": live_mem.id,
                        "version_id": cur_ver.id,
                        "version_number": cur_ver.version_number,
                        "source_status": rec.status,
                    }
                )

        if proposal.change_type == "SPLIT":
            n_open = len(all_usable)
            k_move = len(items)
            if n_open < 2 or not (1 <= k_move < n_open):
                is_mem_stale = True
                stale_reasons.append(
                    f"Partial SPLIT requires n >= 2 and 1 <= k < n (current k={k_move}, n={n_open})."
                )

        if not is_mem_stale and not is_ev_stale and entity is not None and len(live_pinned) == len(items):
            live_fp = self._compute_snapshot_fingerprint(
                canonical_entity_id=entity.id,
                entity_status=entity.status,
                change_type=proposal.change_type,
                target_mode=proposal.target_mode,
                total_usable_count=len(all_usable),
                pinned_items=live_pinned,
            )
            if live_fp != proposal.snapshot_fingerprint:
                is_mem_stale = True
                stale_reasons.append("Canonical cluster composition changed since proposal creation.")

        return is_ev_stale, is_mem_stale, stale_reasons

    def _serialize_proposal(
        self,
        session: Session,
        proposal: CorrectionProposal,
        items: Sequence[CorrectionProposalItem],
        task: Optional[ReviewTask],
        *,
        caller_id: UUID,
        caller_roles: Set[str],
        caller_perms: Set[str],
    ) -> W08CorrectionProposalView:
        is_terminal = proposal.status in TERMINAL_PROPOSAL_STATUSES
        if proposal.status in ("PENDING_APPROVAL", "DEFERRED"):
            is_ev_stale, is_mem_stale, stale_reasons = self._evaluate_live_staleness(
                session, proposal, items
            )
        else:
            is_ev_stale, is_mem_stale, stale_reasons = False, False, []

        dynamic_status = (
            "STALE_REVIEW_REQUIRED"
            if (proposal.status in ("PENDING_APPROVAL", "DEFERRED") and (is_ev_stale or is_mem_stale))
            else proposal.status
        )
        can_approve = (
            proposal.status in ("PENDING_APPROVAL", "DEFERRED")
            and not is_ev_stale
            and not is_mem_stale
            and verify_independent_approver(proposal.proposed_by, caller_id)
            and ("APPROVER" in caller_roles)
            and ("DECISION_APPROVE" in caller_perms)
        )
        target_code = (
            "PENDING_ASSIGNMENT"
            if (proposal.change_type == "SPLIT" and proposal.status != "EXECUTED")
            else None
        )
        return W08CorrectionProposalView(
            proposal_id=str(proposal.id),
            proposal_code=proposal.proposal_code,
            task_id=str(task.id) if task else "",
            task_code=task.task_code if task else "",
            canonical_entity_id=str(proposal.canonical_entity_id),
            entity_pool=proposal.entity_type,
            change_type=proposal.change_type,
            target_mode=proposal.target_mode,
            target_canonical_code=target_code,
            stored_status=proposal.status,
            proposal_status=dynamic_status,
            is_terminal=is_terminal,
            can_approve=can_approve,
            is_active=False,
            membership_mutated=(proposal.status == "EXECUTED"),
            is_evidence_stale=is_ev_stale,
            is_membership_stale=is_mem_stale,
            stale_reasons=stale_reasons,
            snapshot_fingerprint=proposal.snapshot_fingerprint,
            decision_rationale=proposal.decision_rationale,
            evidence_summary=proposal.evidence_summary,
            decision_reason=proposal.decision_reason,
            rejection_reason=proposal.rejection_reason,
            proposed_by=str(proposal.proposed_by),
            proposed_at=proposal.proposed_at,
            review_decision_id=str(proposal.review_decision_id) if proposal.review_decision_id else None,
            items=[
                W08CorrectionItemView(
                    source_record_id=str(i.source_record_id),
                    expected_active_membership_id=str(i.expected_active_membership_id),
                    expected_source_record_version_id=str(i.expected_source_record_version_id),
                    source_system_code=i.source_system_code,
                    source_key=i.source_key,
                    version_number=i.version_number,
                )
                for i in items
            ],
            before_state=proposal.before_state_json,
            after_preview=proposal.after_preview_json,
        )

    def create_proposal(
        self,
        session: Session,
        *,
        request: W08CorrectionCreateRequest,
        proposer_user_id: Union[str, UUID],
    ) -> W08CorrectionProposalView:
        """Create a Maker-Checker W08 SPLIT or UNLINK CorrectionProposal + linked ReviewTask."""
        proposer, roles, perms = self._auth_w08_user(
            session,
            proposer_user_id,
            required_roles={"DATA_STEWARD"},
            required_permissions={"DECISION_PROPOSE"},
            forbid_admin=True,
        )

        clean_type = request.change_type.strip().upper()
        if clean_type not in {"SPLIT", "UNLINK"}:
            raise CorrectionValidationError(
                "UNSUPPORTED_CHANGE_TYPE_V1",
                f"W08 API v1 only accepts SPLIT or UNLINK (got '{request.change_type}').",
            )
        if not request.persist_must_not_merge:
            raise CorrectionValidationError(
                "INVALID_PERSIST_MUST_NOT_MERGE",
                "BA-DEC-06 mandates persist_must_not_merge=true (fail-closed) in W08 v1.",
            )
        rationale = request.decision_rationale.strip()
        if len(rationale) < 5:
            raise CorrectionValidationError(
                "RATIONALE_TOO_SHORT",
                "decision_rationale must contain at least 5 non-whitespace characters.",
            )

        rec_ids = list(request.source_record_ids)
        if len(set(rec_ids)) != len(rec_ids):
            raise CorrectionValidationError(
                "DUPLICATE_SOURCE_RECORD_IN_BATCH",
                "source_record_ids must not contain duplicates.",
            )

        reserve_sqlite_writer(session)
        entity = session.get(CanonicalEntity, request.canonical_entity_id)
        if entity is None:
            raise CorrectionNotFoundError(
                "CANONICAL_NOT_FOUND",
                f"CanonicalEntity '{request.canonical_entity_id}' was not found.",
            )

        # Enforce UserAccessScope BEFORE disclosing entity status or record membership states
        try:
            verify_entity_full_access_scope(
                session,
                proposer.id,
                entity.id,
                include_historical=False,
                include_provenance=False,
                extra_record_ids=rec_ids,
            )
        except PermissionError as exc:
            raise CorrectionAuthError("RESTRICTED_ACCESS_LABEL", str(exc)) from exc

        if entity.status != CanonicalStatus.ACTIVE.value:
            raise CorrectionConflictError(
                "INACTIVE_CANONICAL_ENTITY",
                f"CanonicalEntity '{entity.id}' is '{entity.status}', must be ACTIVE.",
            )

        all_usable = session.execute(
            select(CanonicalMembership).where(
                CanonicalMembership.canonical_entity_id == entity.id,
                CanonicalMembership.status == MembershipStatus.USABLE.value,
                CanonicalMembership.valid_to.is_(None),
            )
        ).scalars().all()
        usable_by_rec = {m.source_record_id: m for m in all_usable}

        pinned_items: List[Dict[str, Any]] = []
        moving_set_ids: Set[UUID] = set(rec_ids)
        for rid in sorted(rec_ids, key=str):
            row = session.execute(
                select(SourceRecord, SourceSystem)
                .join(SourceSystem, SourceRecord.source_system_id == SourceSystem.id)
                .where(SourceRecord.id == rid)
            ).first()
            if row is None:
                raise CorrectionNotFoundError(
                    "SOURCE_RECORD_NOT_FOUND",
                    f"SourceRecord '{rid}' was not found.",
                )
            rec, src_sys = row
            if rec.status != "ACTIVE":
                raise CorrectionValidationError(
                    "INACTIVE_SOURCE_RECORD",
                    f"SourceRecord '{rid}' has status '{rec.status}'; must be ACTIVE.",
                )
            live_mem = usable_by_rec.get(rid)
            if live_mem is None:
                raise CorrectionConflictError(
                    "MISSING_ACTIVE_MEMBERSHIP",
                    f"SourceRecord '{rid}' does not hold an active USABLE membership on CanonicalEntity '{entity.id}'.",
                )
            cur_ver = session.execute(
                select(SourceRecordVersion).where(
                    SourceRecordVersion.source_record_id == rid,
                    SourceRecordVersion.is_current.is_(True),
                )
            ).scalar_one_or_none()
            if cur_ver is None:
                raise CorrectionConflictError(
                    "MISSING_CURRENT_SOURCE_VERSION",
                    f"SourceRecord '{rid}' lacks a current SourceRecordVersion.",
                )
            pinned_items.append(
                {
                    "source_record_id": rec.id,
                    "membership_id": live_mem.id,
                    "version_id": cur_ver.id,
                    "version_number": cur_ver.version_number,
                    "source_system_code": src_sys.source_code,
                    "source_key": rec.source_key,
                    "source_status": rec.status,
                }
            )

        n_open = len(all_usable)
        k_move = len(pinned_items)
        if clean_type == "SPLIT" and (n_open < 2 or not (1 <= k_move < n_open)):
            raise CorrectionValidationError(
                "PARTIAL_SPLIT_MUST_RETAIN_MEMBER",
                f"BA-DEC-01: Partial SPLIT requires n >= 2 and 1 <= k < n (got k={k_move}, n={n_open}).",
            )

        # Prevent overlapping open correction proposals on same active memberships
        mem_ids = [i["membership_id"] for i in pinned_items]
        overlap = session.execute(
            select(CorrectionProposal.id)
            .join(CorrectionProposalItem, CorrectionProposalItem.correction_proposal_id == CorrectionProposal.id)
            .where(
                CorrectionProposalItem.expected_active_membership_id.in_(mem_ids),
                CorrectionProposal.status.in_(list(OPEN_PROPOSAL_STATUSES)),
            )
            .limit(1)
        ).scalar_one_or_none()
        if overlap is not None:
            raise CorrectionConflictError(
                "OVERLAPPING_CORRECTION_PROPOSAL",
                "An open correction proposal already targets one or more selected memberships.",
            )

        target_mode = "CREATE_NEW" if clean_type == "SPLIT" else "NONE"
        fingerprint = self._compute_snapshot_fingerprint(
            canonical_entity_id=entity.id,
            entity_status=entity.status,
            change_type=clean_type,
            target_mode=target_mode,
            total_usable_count=n_open,
            pinned_items=pinned_items,
        )

        # Sanitized PII-free before/after preview (metadata only)
        staying_mems = [m for m in all_usable if m.source_record_id not in moving_set_ids]
        staying_labels: List[str] = []
        for sm in staying_mems:
            s_row = session.execute(
                select(SourceRecord.source_key, SourceSystem.source_code)
                .join(SourceSystem, SourceRecord.source_system_id == SourceSystem.id)
                .where(SourceRecord.id == sm.source_record_id)
            ).first()
            if s_row:
                staying_labels.append(f"{s_row[1]}:{s_row[0]}")

        moving_labels = [f"{i['source_system_code']}:{i['source_key']} (v{i['version_number']})" for i in pinned_items]
        before_state = {
            "canonical_entity_id": str(entity.id),
            "canonical_code": entity.canonical_code,
            "entity_type": entity.entity_type,
            "status": entity.status,
            "active_member_count": n_open,
            "moving_members": [f"{i['source_system_code']}:{i['source_key']}" for i in pinned_items],
            "staying_members": staying_labels,
        }
        after_preview = {
            "retained_canonical": {
                "canonical_entity_id": str(entity.id),
                "canonical_code": entity.canonical_code,
                "expected_status": "ACTIVE" if staying_mems else "RETIRED",
                "members": staying_labels,
            },
            "target_canonical": (
                {
                    "target_mode": "CREATE_NEW",
                    "canonical_code": "PENDING_ASSIGNMENT",
                    "expected_status": "ACTIVE",
                    "members": moving_labels,
                }
                if clean_type == "SPLIT"
                else {
                    "target_mode": "NONE",
                    "expected_mapping_status": "HISTORICAL_ONLY",
                    "members": moving_labels,
                }
            ),
            "persist_must_not_merge": True,
            "must_not_merge_pair_count": len(pinned_items) * len(staying_mems),
        }

        now_dt = datetime.now(timezone.utc)
        prop_id = uuid.uuid4()
        prop_code = f"COR-{clean_type}-{now_dt.strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:6].upper()}"
        proposal = CorrectionProposal(
            id=prop_id,
            proposal_code=prop_code,
            canonical_entity_id=entity.id,
            entity_type=entity.entity_type,
            change_type=clean_type,
            target_mode=target_mode,
            status="PENDING_APPROVAL",
            snapshot_fingerprint=fingerprint,
            decision_rationale=rationale,
            evidence_summary=request.evidence_summary.strip() if request.evidence_summary else None,
            before_state_json=before_state,
            after_preview_json=after_preview,
            persist_must_not_merge=True,
            proposed_by=proposer.id,
            proposed_at=now_dt,
            created_at=now_dt,
            updated_at=now_dt,
        )
        session.add(proposal)
        session.flush()

        orm_items: List[CorrectionProposalItem] = []
        for p in pinned_items:
            orm_item = CorrectionProposalItem(
                id=uuid.uuid4(),
                correction_proposal_id=prop_id,
                source_record_id=p["source_record_id"],
                expected_active_membership_id=p["membership_id"],
                expected_source_record_version_id=p["version_id"],
                source_system_code=p["source_system_code"],
                source_key=p["source_key"],
                version_number=p["version_number"],
                created_at=now_dt,
            )
            session.add(orm_item)
            orm_items.append(orm_item)

        task_id = uuid.uuid4()
        task_code = f"TSK-COR-{now_dt.strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:6].upper()}"
        session.execute(
            ReviewTask.__table__.insert().values(
                id=task_id,
                task_code=task_code,
                task_type="CORRECTION_REVIEW",
                candidate_pair_id=None,
                candidate_cluster_id=None,
                correction_proposal_id=prop_id,
                assigned_to=None,
                status="OPEN",
                priority="MEDIUM",
                created_at=now_dt,
                updated_at=now_dt,
            )
        )
        session.flush()
        task = session.get(ReviewTask, task_id)

        self._append_audit_event(
            session,
            event_type="CORRECTION_PROPOSAL_CREATED",
            actor=proposer,
            target_type="correction_proposals",
            target_id=str(prop_id),
            action="PROPOSE",
            details={
                "proposal_code": prop_code,
                "change_type": clean_type,
                "canonical_entity_id": str(entity.id),
                "source_record_ids": [str(p["source_record_id"]) for p in pinned_items],
                "snapshot_fingerprint": fingerprint,
                "task_id": str(task.id),
            },
        )
        session.commit()

        return self._serialize_proposal(
            session,
            proposal,
            orm_items,
            task,
            caller_id=proposer.id,
            caller_roles=roles,
            caller_perms=perms,
        )

    def list_pending_corrections(
        self,
        session: Session,
        *,
        caller_user_id: Union[str, UUID],
        change_type: Optional[str] = None,
        status_filter: Optional[str] = None,
        entity_pool: Optional[str] = None,
        include_terminal: bool = False,
        exclude_own_proposals: bool = False,
        page: int = 1,
        limit: int = 20,
    ) -> W08CorrectionQueueResponse:
        caller, roles, perms = self._auth_w08_user(
            session,
            caller_user_id,
            required_roles={"DATA_STEWARD", "APPROVER", "AUDITOR"},
            required_permissions={"TASK_REVIEW", "AUDIT_VIEW"},
            forbid_admin=True,
        )

        stmt = select(CorrectionProposal)
        if change_type:
            clean_ct = change_type.strip().upper()
            if clean_ct not in {"SPLIT", "UNLINK"}:
                raise CorrectionValidationError(
                    "INVALID_CHANGE_TYPE_FILTER",
                    "change_type filter must be SPLIT or UNLINK.",
                )
            stmt = stmt.where(CorrectionProposal.change_type == clean_ct)
        if entity_pool:
            clean_pool = entity_pool.strip().upper()
            if clean_pool not in {"ACCOUNT", "CONTACT"}:
                raise CorrectionValidationError(
                    "INVALID_ENTITY_POOL_FILTER",
                    "entity_pool filter must be ACCOUNT or CONTACT.",
                )
            stmt = stmt.where(CorrectionProposal.entity_type == clean_pool)
        if status_filter:
            clean_st = status_filter.strip().upper()
            stmt = stmt.where(CorrectionProposal.status == clean_st)
        elif not include_terminal:
            stmt = stmt.where(CorrectionProposal.status.in_(list(OPEN_PROPOSAL_STATUSES)))
        if exclude_own_proposals:
            stmt = stmt.where(CorrectionProposal.proposed_by != caller.id)

        all_props = session.execute(
            stmt.order_by(CorrectionProposal.created_at.desc(), CorrectionProposal.id.asc())
        ).scalars().all()

        accessible_views: List[W08CorrectionProposalView] = []
        for prop in all_props:
            items = session.execute(
                select(CorrectionProposalItem)
                .where(CorrectionProposalItem.correction_proposal_id == prop.id)
                .order_by(CorrectionProposalItem.source_record_id)
            ).scalars().all()
            try:
                verify_entity_full_access_scope(
                    session,
                    caller.id,
                    prop.canonical_entity_id,
                    include_historical=True,
                    include_provenance=False,
                    extra_record_ids=[i.source_record_id for i in items],
                )
            except PermissionError:
                continue

            task_id_row = session.execute(
                select(ReviewTask.__table__.c.id).where(
                    ReviewTask.__table__.c.correction_proposal_id == prop.id
                )
            ).scalar_one_or_none()
            task = session.get(ReviewTask, task_id_row) if task_id_row is not None else None
            accessible_views.append(
                self._serialize_proposal(
                    session,
                    prop,
                    items,
                    task,
                    caller_id=caller.id,
                    caller_roles=roles,
                    caller_perms=perms,
                )
            )

        total = len(accessible_views)
        offset = (page - 1) * limit
        paged = accessible_views[offset : offset + limit]
        return W08CorrectionQueueResponse(
            total=total,
            page=page,
            limit=limit,
            proposals=paged,
        )

    def adjudicate_proposal(
        self,
        session: Session,
        *,
        proposal_id: UUID,
        request: W08CorrectionAdjudicateRequest,
        checker_user_id: Union[str, UUID],
    ) -> W08CorrectionAdjudicateResponse:
        """Adjudicate a W08 CorrectionProposal with strict Maker-Checker, scope, and idempotency."""
        checker, _, _ = self._auth_w08_user(
            session,
            checker_user_id,
            required_roles={"APPROVER"},
            required_permissions={"DECISION_APPROVE"},
            forbid_admin=True,
        )
        resolved_reason = _resolve_reason_fields(request.decision_reason, request.adjudication_notes)
        clean_rejection = (
            request.rejection_reason.strip()
            if request.rejection_reason and request.rejection_reason.strip()
            else None
        )

        try:
            reserve_sqlite_writer(session)
            proposal = self._lock_proposal_nowait(session, proposal_id)
            if proposal is None:
                raise CorrectionNotFoundError(
                    "CORRECTION_PROPOSAL_NOT_FOUND",
                    f"CorrectionProposal '{proposal_id}' was not found.",
                )

            items = session.execute(
                select(CorrectionProposalItem)
                .where(CorrectionProposalItem.correction_proposal_id == proposal.id)
                .order_by(CorrectionProposalItem.source_record_id)
            ).scalars().all()
            task_id_row = session.execute(
                select(ReviewTask.__table__.c.id).where(
                    ReviewTask.__table__.c.correction_proposal_id == proposal.id
                )
            ).scalar_one_or_none()
            task = (
                session.execute(
                    select(ReviewTask).where(ReviewTask.id == task_id_row).with_for_update()
                ).scalar_one_or_none()
                if task_id_row is not None
                else None
            )

            # Enforce UserAccessScope BEFORE Maker-Checker, replay, or proposal status disclosure
            try:
                verify_entity_full_access_scope(
                    session,
                    checker.id,
                    proposal.canonical_entity_id,
                    include_historical=True,
                    include_provenance=True,
                    extra_record_ids=[i.source_record_id for i in items],
                )
            except PermissionError as exc:
                raise CorrectionAuthError("RESTRICTED_ACCESS_LABEL", str(exc)) from exc

            if not verify_independent_approver(proposal.proposed_by, checker.id):
                raise CorrectionAuthError(
                    "SELF_APPROVAL_BLOCKED",
                    "Maker-Checker violation: proposal creator cannot adjudicate their own correction.",
                )

            req_fp = self._compute_adjudication_fingerprint(
                proposal=proposal,
                checker_id=checker.id,
                action=request.action,
                resolved_reason=resolved_reason,
                rejection_reason=clean_rejection,
                expected_snapshot_fingerprint=request.expected_snapshot_fingerprint,
                expected_active_membership_ids=request.expected_active_membership_ids,
                expected_source_record_version_ids=request.expected_source_record_version_ids,
            )

            # Reject adjudication after execution
            if proposal.status == "EXECUTED":
                raise CorrectionConflictError(
                    "PROPOSAL_ALREADY_EXECUTED",
                    "Executed correction proposals cannot be adjudicated again.",
                )

            # Idempotency check on APPROVED, REJECTED, REQUEST_MORE_EVIDENCE, or identical DEFER
            is_replayable_state = proposal.status in (
                "APPROVED",
                "REJECTED",
                "REQUEST_MORE_EVIDENCE",
            ) or (proposal.status == "DEFERRED" and request.action == "DEFER")

            if is_replayable_state:
                if proposal.adjudication_request_fingerprint == req_fp:
                    return W08CorrectionAdjudicateResponse(
                        proposal_id=str(proposal.id),
                        task_id=str(task.id) if task else "",
                        action_taken=proposal.adjudication_action or request.action,
                        proposal_status=proposal.status,
                        is_terminal=proposal.status in TERMINAL_PROPOSAL_STATUSES,
                        can_approve=False,
                        decision_id=(
                            str(proposal.review_decision_id)
                            if proposal.status == "APPROVED" and proposal.review_decision_id
                            else None
                        ),
                        decision_status="APPROVED" if proposal.status == "APPROVED" else None,
                        decision_reason=proposal.decision_reason,
                        rejection_reason=proposal.rejection_reason,
                        rejected_by=str(proposal.rejected_by) if proposal.rejected_by else None,
                        rejected_at=proposal.rejected_at,
                        is_active=False,
                        identity_link_activated=False,
                        ready_for_activation=(proposal.status == "APPROVED"),
                        idempotent_replay=True,
                        adjudicated_by=str(proposal.adjudicated_by or checker.id),
                        adjudicated_at=proposal.adjudicated_at or datetime.now(timezone.utc),
                    )
                raise CorrectionConflictError(
                    "ADJUDICATION_REPLAY_MISMATCH",
                    f"Proposal is already '{proposal.status}' and incoming adjudication request differs.",
                )

            if proposal.status not in ("PENDING_APPROVAL", "DEFERRED"):
                raise CorrectionConflictError(
                    "INVALID_PROPOSAL_STATE",
                    f"Proposal cannot be adjudicated from status '{proposal.status}'.",
                )

            # Validate required reasons
            if request.action == "REJECT":
                if not clean_rejection:
                    raise CorrectionValidationError(
                        "REJECTION_REASON_REQUIRED",
                        "rejection_reason is mandatory when action is REJECT.",
                    )
            elif not resolved_reason:
                raise CorrectionValidationError(
                    "REASON_REQUIRED",
                    f"decision_reason is mandatory when action is {request.action}.",
                )

            # Verify optional expected_* pins against proposal (never ignore mismatches)
            if (
                request.expected_snapshot_fingerprint is not None
                and request.expected_snapshot_fingerprint != proposal.snapshot_fingerprint
            ):
                raise CorrectionConflictError(
                    "SNAPSHOT_MISMATCH",
                    "expected_snapshot_fingerprint does not match the proposal snapshot.",
                )
            if request.expected_active_membership_ids is not None:
                expected_mem_set = {i.expected_active_membership_id for i in items}
                if set(request.expected_active_membership_ids) != expected_mem_set or len(
                    request.expected_active_membership_ids
                ) != len(items):
                    raise CorrectionConflictError(
                        "EXPECTED_MEMBERSHIPS_MISMATCH",
                        "expected_active_membership_ids do not match proposal items.",
                    )
            if request.expected_source_record_version_ids is not None:
                expected_ver_set = {i.expected_source_record_version_id for i in items}
                if set(request.expected_source_record_version_ids) != expected_ver_set or len(
                    request.expected_source_record_version_ids
                ) != len(items):
                    raise CorrectionConflictError(
                        "EXPECTED_VERSIONS_MISMATCH",
                        "expected_source_record_version_ids do not match proposal items.",
                    )

            now_dt = datetime.now(timezone.utc)
            decision_id: Optional[UUID] = None
            decision_status: Optional[str] = None

            if request.action == "APPROVE":
                is_ev_stale, is_mem_stale, stale_reasons = self._evaluate_live_staleness(
                    session, proposal, items
                )
                if is_ev_stale or is_mem_stale:
                    raise CorrectionConflictError(
                        "STALE_PROPOSAL_STATE",
                        "Proposal is stale and cannot be approved: " + "; ".join(stale_reasons),
                    )
                if task is None:
                    raise CorrectionConflictError("REVIEW_TASK_MISSING", "Linked ReviewTask is missing.")

                dec_id = uuid.uuid4()
                decision = ReviewDecision(
                    id=dec_id,
                    review_task_id=task.id,
                    subject="entity_identity",
                    decision_type=proposal.change_type,
                    proposed_by=proposal.proposed_by,
                    approved_by=checker.id,
                    proposed_at=proposal.proposed_at,
                    approved_at=now_dt,
                    status="APPROVED",
                    is_active=False,
                    is_latest=True,
                    decision_rationale=proposal.decision_rationale,
                    adjudication_notes=resolved_reason,
                    evidence_snapshot={
                        "correction": {
                            "proposal_id": str(proposal.id),
                            "canonical_entity_id": str(proposal.canonical_entity_id),
                            "change_type": proposal.change_type,
                            "target_mode": proposal.target_mode,
                            "effective_at": None,
                            "persist_must_not_merge": True,
                            "snapshot_fingerprint": proposal.snapshot_fingerprint,
                        }
                    },
                    created_at=now_dt,
                )
                session.add(decision)
                session.flush()

                task.status = "RESOLVED"
                task.updated_at = now_dt
                session.flush()

                proposal.status = "APPROVED"
                proposal.review_decision_id = dec_id
                proposal.decision_reason = resolved_reason
                proposal.adjudication_action = "APPROVE"
                proposal.adjudication_request_fingerprint = req_fp
                proposal.adjudicated_by = checker.id
                proposal.adjudicated_at = now_dt
                proposal.updated_at = now_dt
                decision_id = dec_id
                decision_status = "APPROVED"

                self._append_audit_event(
                    session,
                    event_type="CORRECTION_PROPOSAL_APPROVED",
                    actor=checker,
                    target_type="correction_proposals",
                    target_id=str(proposal.id),
                    action="APPROVE",
                    details={
                        "review_decision_id": str(dec_id),
                        "decision_reason": resolved_reason,
                        "is_active": False,
                    },
                )

            elif request.action == "REJECT":
                # BA-DEC-02: Zero ReviewDecision, Zero MUST_NOT_MERGE
                if task is not None:
                    task.status = "CANCELLED"
                    task.updated_at = now_dt
                proposal.status = "REJECTED"
                proposal.rejection_reason = clean_rejection
                proposal.rejected_by = checker.id
                proposal.rejected_at = now_dt
                proposal.decision_reason = resolved_reason
                proposal.adjudication_action = "REJECT"
                proposal.adjudication_request_fingerprint = req_fp
                proposal.adjudicated_by = checker.id
                proposal.adjudicated_at = now_dt
                proposal.updated_at = now_dt

                self._append_audit_event(
                    session,
                    event_type="CORRECTION_PROPOSAL_REJECTED",
                    actor=checker,
                    target_type="correction_proposals",
                    target_id=str(proposal.id),
                    action="REJECT",
                    details={
                        "rejection_reason": clean_rejection,
                        "must_not_merge_created": False,
                    },
                )

            elif request.action == "DEFER":
                if task is not None:
                    task.status = "DEFERRED"
                    task.updated_at = now_dt
                proposal.status = "DEFERRED"
                proposal.deferred_reason = resolved_reason
                proposal.deferred_by = checker.id
                proposal.deferred_at = now_dt
                proposal.decision_reason = resolved_reason
                proposal.adjudication_action = "DEFER"
                proposal.adjudication_request_fingerprint = req_fp
                proposal.adjudicated_by = checker.id
                proposal.adjudicated_at = now_dt
                proposal.updated_at = now_dt

                self._append_audit_event(
                    session,
                    event_type="CORRECTION_PROPOSAL_DEFERRED",
                    actor=checker,
                    target_type="correction_proposals",
                    target_id=str(proposal.id),
                    action="DEFER",
                    details={"reason": resolved_reason},
                )

            elif request.action == "REQUEST_MORE_EVIDENCE":
                if task is not None:
                    task.status = "ESCALATED"
                    task.updated_at = now_dt
                proposal.status = "REQUEST_MORE_EVIDENCE"
                proposal.evidence_requested_reason = resolved_reason
                proposal.evidence_requested_by = checker.id
                proposal.evidence_requested_at = now_dt
                proposal.decision_reason = resolved_reason
                proposal.adjudication_action = "REQUEST_MORE_EVIDENCE"
                proposal.adjudication_request_fingerprint = req_fp
                proposal.adjudicated_by = checker.id
                proposal.adjudicated_at = now_dt
                proposal.updated_at = now_dt

                self._append_audit_event(
                    session,
                    event_type="CORRECTION_EVIDENCE_REQUESTED",
                    actor=checker,
                    target_type="correction_proposals",
                    target_id=str(proposal.id),
                    action="UPDATE",
                    details={"reason": resolved_reason},
                )

            session.commit()
            return W08CorrectionAdjudicateResponse(
                proposal_id=str(proposal.id),
                task_id=str(task.id) if task else "",
                action_taken=request.action,
                proposal_status=proposal.status,
                is_terminal=proposal.status in TERMINAL_PROPOSAL_STATUSES,
                can_approve=False,
                decision_id=str(decision_id) if decision_id else None,
                decision_status=decision_status,
                decision_reason=proposal.decision_reason,
                rejection_reason=proposal.rejection_reason,
                rejected_by=str(proposal.rejected_by) if proposal.rejected_by else None,
                rejected_at=proposal.rejected_at,
                is_active=False,
                identity_link_activated=False,
                ready_for_activation=(proposal.status == "APPROVED"),
                idempotent_replay=False,
                adjudicated_by=str(checker.id),
                adjudicated_at=now_dt,
            )
        except (
            CorrectionRevokedError,
            CorrectionAuthError,
            CorrectionNotFoundError,
            CorrectionConflictError,
            CorrectionValidationError,
        ):
            session.rollback()
            raise
        except IntegrityError as exc:
            session.rollback()
            raise CorrectionConflictError("CONCURRENT_ADJUDICATION_CONFLICT", str(exc)) from exc
        except Exception:
            session.rollback()
            raise

    def activate_correction_decision(
        self,
        session: Session,
        *,
        decision: ReviewDecision,
        task: ReviewTask,
        proposal: CorrectionProposal,
        caller: User,
        request: W08CorrectionActivationRequest,
    ) -> W08CorrectionActivationResponse:
        """Execute or idempotently replay an APPROVED W08 CorrectionProposal via batch persistence."""
        if request.persist_must_not_merge is False:
            raise CorrectionValidationError(
                "INVALID_PERSIST_MUST_NOT_MERGE",
                "BA-DEC-06 forbids persist_must_not_merge=false in W08 v1.",
            )
        if request.expected_proposal_id is not None and request.expected_proposal_id != proposal.id:
            raise CorrectionConflictError(
                "PROPOSAL_ID_MISMATCH",
                "expected_proposal_id does not match the decision's CorrectionProposal.",
            )

        items = session.execute(
            select(CorrectionProposalItem)
            .where(CorrectionProposalItem.correction_proposal_id == proposal.id)
            .order_by(CorrectionProposalItem.source_record_id)
        ).scalars().all()
        if not items:
            raise CorrectionConflictError(
                "CORRECTION_ITEMS_MISSING",
                "CorrectionProposal has no pinned membership items.",
            )

        # Replay fingerprint guard: never permit omitting expected_* to bypass initial pin expectations
        if request.expected_snapshot_fingerprint is not None and (
            request.expected_snapshot_fingerprint != proposal.snapshot_fingerprint
        ):
            raise CorrectionConflictError(
                "SNAPSHOT_MISMATCH",
                "expected_snapshot_fingerprint does not match the approved proposal.",
            )
        if request.expected_active_membership_ids is not None:
            if set(request.expected_active_membership_ids) != {i.expected_active_membership_id for i in items} or len(
                request.expected_active_membership_ids
            ) != len(items):
                raise CorrectionConflictError(
                    "EXPECTED_MEMBERSHIPS_MISMATCH",
                    "expected_active_membership_ids do not match approved proposal items.",
                )
        if request.expected_source_record_version_ids is not None:
            if set(request.expected_source_record_version_ids) != {i.expected_source_record_version_id for i in items} or len(
                request.expected_source_record_version_ids
            ) != len(items):
                raise CorrectionConflictError(
                    "EXPECTED_VERSIONS_MISMATCH",
                    "expected_source_record_version_ids do not match approved proposal items.",
                )

        if proposal.status not in ("APPROVED", "EXECUTED"):
            raise CorrectionConflictError(
                "INVALID_CORRECTION_STATE_FOR_ACTIVATION",
                f"CorrectionProposal status is '{proposal.status}'; expected APPROVED or EXECUTED.",
            )
        if decision.status != "APPROVED" or not decision.is_latest or task.status != "RESOLVED":
            raise CorrectionConflictError(
                "INVALID_DECISION_OR_TASK_STATE",
                "Correction decision/task must be APPROVED and RESOLVED before activation.",
            )

        activation_pin_fp = _sha256_json(
            {
                "expected_proposal_id_present": request.expected_proposal_id is not None,
                "expected_snapshot_fingerprint_present": request.expected_snapshot_fingerprint is not None,
                "expected_active_membership_ids_present": request.expected_active_membership_ids is not None,
                "expected_source_record_version_ids_present": request.expected_source_record_version_ids is not None,
                "persist_must_not_merge_present": request.persist_must_not_merge is not None,
                "persist_must_not_merge": True if request.persist_must_not_merge is None else request.persist_must_not_merge,
            }
        )

        # If already EXECUTED, verify replay consistency including optional pin presence before delegating
        if proposal.status == "EXECUTED":
            prior_exec = session.execute(
                select(AuditEvent)
                .where(
                    AuditEvent.event_type == "W08_CORRECTION_ACTIVATED",
                    AuditEvent.target_entity_id == str(proposal.id),
                )
                .order_by(AuditEvent.created_at.desc())
                .limit(1)
            ).scalar_one_or_none()
            if (
                prior_exec is None
                or not isinstance(prior_exec.details_payload, dict)
                or prior_exec.details_payload.get("activation_pin_fp") != activation_pin_fp
            ):
                raise CorrectionConflictError(
                    "REPLAY_MISMATCH",
                    "Stored correction activation differs from replay request parameters.",
                )

        if proposal.status == "APPROVED":
            is_ev_stale, is_mem_stale, stale_reasons = self._evaluate_live_staleness(
                session, proposal, items
            )
            if is_ev_stale or is_mem_stale:
                raise CorrectionConflictError(
                    "STALE_PROPOSAL_STATE",
                    "Approved proposal became stale before activation: " + "; ".join(stale_reasons),
                )

        reason_for_db = proposal.decision_reason or decision.adjudication_notes or proposal.decision_rationale
        cmd = BatchTemporalCorrectionCommand(
            source_canonical_entity_id=proposal.canonical_entity_id,
            change_type=proposal.change_type,
            items=[
                BatchCorrectionItem(
                    source_record_id=i.source_record_id,
                    expected_active_membership_id=i.expected_active_membership_id,
                    expected_source_record_version_id=i.expected_source_record_version_id,
                )
                for i in items
            ],
            reason=reason_for_db,
            actor_user_id=caller.id,
            actor_username=caller.username,
            review_decision_id=decision.id,
            persist_must_not_merge=True,
            allow_unscoped_default=False,
        )

        try:
            batch_res = self.reversal_persistence.apply_temporal_correction_batch(session, cmd)
        except ReversalAuthorizationError as exc:
            if exc.code in ("ACTOR_INACTIVE", "ACTOR_REVOKED"):
                raise CorrectionRevokedError(exc.message, code=exc.code) from exc
            raise CorrectionAuthError(exc.code, exc.message) from exc
        except ReversalNotFoundError as exc:
            raise CorrectionNotFoundError(exc.code, exc.message) from exc
        except (ReversalStaleMappingError, ReversalConflictError) as exc:
            raise CorrectionConflictError(exc.code, exc.message) from exc
        except ReversalValidationError as exc:
            raise CorrectionValidationError(exc.code, exc.message) from exc

        if not batch_res.idempotent_replay:
            proposal.status = "EXECUTED"
            proposal.executed_at = batch_res.batch_effective_at
            proposal.updated_at = datetime.now(timezone.utc)
            self._append_audit_event(
                session,
                event_type="W08_CORRECTION_ACTIVATED",
                actor=caller,
                target_type="correction_proposals",
                target_id=str(proposal.id),
                action=proposal.change_type,
                details={
                    "review_decision_id": str(decision.id),
                    "activation_pin_fp": activation_pin_fp,
                    "batch_effective_at": batch_res.batch_effective_at.isoformat(),
                    "new_canonical_entity_id": batch_res.new_canonical_entity_id,
                },
            )
            session.commit()

        src_entity = session.get(CanonicalEntity, proposal.canonical_entity_id)
        new_entity = (
            session.get(CanonicalEntity, UUID(batch_res.new_canonical_entity_id))
            if batch_res.new_canonical_entity_id
            else None
        )

        return W08CorrectionActivationResponse(
            decision_id=str(decision.id),
            proposal_id=str(proposal.id),
            decision_type=proposal.change_type,
            review_decision_is_active=bool(decision.is_active),
            activation_status="REUSED" if batch_res.idempotent_replay else "ACTIVATED",
            idempotent_replay=batch_res.idempotent_replay,
            batch_effective_at=batch_res.batch_effective_at,
            source_canonical_entity=W08EntityRefSummary(
                canonical_entity_id=str(src_entity.id),
                canonical_code=src_entity.canonical_code,
                entity_type=src_entity.entity_type,
                status=src_entity.status,
                retired_at=src_entity.retired_at,
            ),
            new_canonical_entity=(
                W08EntityRefSummary(
                    canonical_entity_id=str(new_entity.id),
                    canonical_code=new_entity.canonical_code,
                    entity_type=new_entity.entity_type,
                    status=new_entity.status,
                    retired_at=new_entity.retired_at,
                )
                if new_entity is not None
                else None
            ),
            closed_membership_ids=batch_res.closed_membership_ids,
            created_membership_ids=batch_res.created_membership_ids,
            created_constraint_ids=batch_res.created_constraint_ids,
            invalidated_canonical_field_ids=batch_res.invalidated_canonical_field_ids,
            golden_record_recalculation_required=bool(batch_res.invalidated_canonical_field_ids),
            manifest_ids=batch_res.manifest_ids,
            audit_event_id=batch_res.audit_event_id,
        )

    def get_entity_history_safe(
        self,
        session: Session,
        *,
        canonical_id: UUID,
        caller_user_id: Union[str, UUID],
    ) -> W08EntityHistoryResponse:
        """Return PII-redacted W08 entity history with strict Auth + revoked_at + UserAccessScope.

        BA-OPEN-02 rules:
        - Returns `decision_reason` ONLY (never falls back to `decision_rationale`).
        - Redacts `field_value`, `raw_payload`, `record_payload`, `competing_values`, and raw snapshots.
        """
        caller, _, _ = self._auth_w08_user(
            session,
            caller_user_id,
            required_roles={"DATA_STEWARD", "APPROVER", "AUDITOR", "ADMINISTRATOR"},
            required_permissions={"RECORD_VIEW", "AUDIT_VIEW"},
            forbid_admin=False,
        )

        entity = session.get(CanonicalEntity, canonical_id)
        if entity is None:
            raise CorrectionNotFoundError(
                "CANONICAL_NOT_FOUND",
                f"CanonicalEntity '{canonical_id}' was not found.",
            )

        try:
            verify_entity_full_access_scope(
                session,
                caller.id,
                entity.id,
                include_historical=True,
                include_provenance=True,
            )
        except PermissionError as exc:
            raise CorrectionAuthError("RESTRICTED_ACCESS_LABEL", str(exc)) from exc

        raw_hist = self.reversal_persistence.query_entity_history(session, entity.id)

        # Build safe membership details & decision_reason mapping without exposing decision_rationale
        memberships = session.execute(
            select(CanonicalMembership)
            .where(CanonicalMembership.canonical_entity_id == entity.id)
            .order_by(CanonicalMembership.valid_from.asc(), CanonicalMembership.created_at.asc())
        ).scalars().all()

        manifest_reason_by_mem: Dict[str, str] = {}
        for cm in raw_hist.get("changed_mapping_manifests", []):
            reason_val = cm.get("reason")
            if reason_val:
                if cm.get("old_canonical_entity_id") == str(entity.id):
                    # keyed by source_record_id + review_decision_id fallback below
                    manifest_reason_by_mem[f"{cm.get('source_record_id')}:{cm.get('review_decision_id')}"] = reason_val
                if cm.get("new_canonical_entity_id") == str(entity.id):
                    manifest_reason_by_mem[f"{cm.get('source_record_id')}:{cm.get('review_decision_id')}"] = reason_val

        # Map exact manifest by membership ID directly from DB for precise reason attribution
        manifests_orm = session.execute(
            select(ChangedMappingManifest)
            .where(
                (ChangedMappingManifest.old_canonical_entity_id == entity.id)
                | (ChangedMappingManifest.new_canonical_entity_id == entity.id)
            )
            .order_by(ChangedMappingManifest.created_at.asc())
        ).scalars().all()
        reason_by_exact_mem_id: Dict[UUID, str] = {}
        for m_row in manifests_orm:
            if m_row.old_canonical_entity_id == entity.id and m_row.reason:
                reason_by_exact_mem_id[m_row.old_membership_id] = m_row.reason
            if m_row.new_canonical_entity_id == entity.id and m_row.new_membership_id and m_row.reason:
                reason_by_exact_mem_id[m_row.new_membership_id] = m_row.reason

        membership_items: List[W08HistoryMembershipItem] = []
        detail_memberships: List[CanonicalMembershipLinkView] = []
        decision_refs: List[CanonicalDecisionRef] = []
        seen_dec_ids: Set[UUID] = set()
        active_count = 0
        status_counts: Dict[str, int] = {}

        for m in memberships:
            status_counts[m.status] = status_counts.get(m.status, 0) + 1
            if m.status == "USABLE" and m.valid_to is None:
                active_count += 1

            src_row = session.execute(
                select(SourceRecord, SourceSystem)
                .join(SourceSystem, SourceRecord.source_system_id == SourceSystem.id)
                .where(SourceRecord.id == m.source_record_id)
            ).first()
            rec_obj = src_row[0] if src_row else None
            sys_obj = src_row[1] if src_row else None

            pinned_ver = (
                session.get(SourceRecordVersion, m.source_record_version_id)
                if m.source_record_version_id
                else None
            )
            latest_ver = session.execute(
                select(SourceRecordVersion).where(
                    SourceRecordVersion.source_record_id == m.source_record_id,
                    SourceRecordVersion.is_current.is_(True),
                )
            ).scalar_one_or_none()
            has_stale = bool(
                m.status == "USABLE"
                and m.valid_to is None
                and pinned_ver is not None
                and latest_ver is not None
                and pinned_ver.id != latest_ver.id
            )

            dec_obj = session.get(ReviewDecision, m.review_decision_id) if m.review_decision_id else None
            approver_username: Optional[str] = None
            if dec_obj is not None:
                if dec_obj.approved_by:
                    app_user = session.get(User, dec_obj.approved_by)
                    approver_username = app_user.username if app_user else str(dec_obj.approved_by)
                if dec_obj.id not in seen_dec_ids:
                    seen_dec_ids.add(dec_obj.id)
                    prop_user = session.get(User, dec_obj.proposed_by)
                    decision_refs.append(
                        CanonicalDecisionRef(
                            decision_id=str(dec_obj.id),
                            review_task_id=str(dec_obj.review_task_id),
                            decision_type=dec_obj.decision_type,
                            status=dec_obj.status,
                            proposed_by=prop_user.username if prop_user else str(dec_obj.proposed_by),
                            approved_by=approver_username,
                            proposed_at=dec_obj.proposed_at,
                            approved_at=dec_obj.approved_at,
                            snapshot_redacted=True,
                        )
                    )

            # Strictly decision_reason ONLY (from ChangedMappingManifest or CorrectionProposal or ReviewDecision.adjudication_notes), NEVER decision_rationale
            corr_prop = (
                session.execute(
                    select(CorrectionProposal).where(
                        CorrectionProposal.review_decision_id == dec_obj.id
                    )
                ).scalar_one_or_none()
                if dec_obj is not None
                else None
            )
            official_reason = (
                reason_by_exact_mem_id.get(m.id)
                or (corr_prop.decision_reason if corr_prop and corr_prop.decision_reason else None)
                or (dec_obj.adjudication_notes if dec_obj and dec_obj.adjudication_notes else None)
            )

            membership_items.append(
                W08HistoryMembershipItem(
                    membership_id=str(m.id),
                    canonical_entity_id=str(m.canonical_entity_id),
                    canonical_code=entity.canonical_code,
                    source_record_id=str(m.source_record_id),
                    source_system_code=sys_obj.source_code if sys_obj else None,
                    source_key=rec_obj.source_key if rec_obj else None,
                    record_version_number=pinned_ver.version_number if pinned_ver else None,
                    status=m.status,
                    valid_from=m.valid_from,
                    valid_to=m.valid_to,
                    decision_time=dec_obj.approved_at if dec_obj else m.created_at,
                    decision_reason=official_reason,
                    review_decision_id=str(m.review_decision_id) if m.review_decision_id else None,
                    approved_by=approver_username,
                    has_stale_source_since_activation=has_stale,
                )
            )
            detail_memberships.append(
                CanonicalMembershipLinkView(
                    membership_id=str(m.id),
                    canonical_entity_id=str(m.canonical_entity_id),
                    canonical_code=entity.canonical_code,
                    canonical_status=entity.status,
                    source_record_id=str(m.source_record_id),
                    source_system_code=sys_obj.source_code if sys_obj else None,
                    source_key=rec_obj.source_key if rec_obj else None,
                    entity_type=entity.entity_type,
                    status=m.status,
                    is_active_link=(m.status == "USABLE" and m.valid_to is None),
                    valid_from=m.valid_from,
                    valid_to=m.valid_to,
                    pinned_source_record_version_id=str(m.source_record_version_id) if m.source_record_version_id else None,
                    pinned_version=(
                        CanonicalVersionRef(
                            version_id=str(pinned_ver.id),
                            version_number=pinned_ver.version_number,
                            import_batch_id=str(pinned_ver.import_batch_id),
                            effective_from=pinned_ver.effective_from,
                            effective_to=pinned_ver.effective_to,
                            is_current=pinned_ver.is_current,
                            belongs_to_source_record=(pinned_ver.source_record_id == m.source_record_id),
                        )
                        if pinned_ver
                        else None
                    ),
                    latest_version=(
                        CanonicalVersionRef(
                            version_id=str(latest_ver.id),
                            version_number=latest_ver.version_number,
                            import_batch_id=str(latest_ver.import_batch_id),
                            effective_from=latest_ver.effective_from,
                            effective_to=latest_ver.effective_to,
                            is_current=latest_ver.is_current,
                            belongs_to_source_record=(latest_ver.source_record_id == m.source_record_id),
                        )
                        if latest_ver
                        else None
                    ),
                    has_stale_source_since_activation=has_stale,
                    review_decision_id=str(m.review_decision_id) if m.review_decision_id else None,
                    created_at=m.created_at,
                )
            )

        # Explicitly drop field_value from raw_hist canonical_fields
        field_items = [
            W08HistoryFieldMetadataItem(
                canonical_field_id=str(f["id"]),
                field_name=str(f["field_name"]),
                precedence_rule=f.get("precedence_rule"),
                is_current=bool(f["is_current"]),
                valid_from=datetime.fromisoformat(f["valid_from"]),
                valid_to=datetime.fromisoformat(f["valid_to"]) if f.get("valid_to") else None,
                field_value_redacted=True,
                competing_values_redacted=True,
            )
            for f in raw_hist.get("canonical_fields", [])
        ]

        manifest_items = [
            W08HistoryManifestItem(
                manifest_id=str(m_row.id),
                change_type=m_row.change_type,
                source_record_id=str(m_row.source_record_id),
                old_canonical_entity_id=str(m_row.old_canonical_entity_id),
                new_canonical_entity_id=str(m_row.new_canonical_entity_id) if m_row.new_canonical_entity_id else None,
                old_membership_id=str(m_row.old_membership_id),
                new_membership_id=str(m_row.new_membership_id) if m_row.new_membership_id else None,
                review_decision_id=str(m_row.review_decision_id) if m_row.review_decision_id else None,
                affected_export_job_id=str(m_row.affected_export_job_id) if m_row.affected_export_job_id else None,
                decision_reason=m_row.reason,
                created_at=m_row.created_at,
            )
            for m_row in manifests_orm
        ]

        audit_items = [
            CanonicalAuditTrailItem(
                audit_event_id=str(a["id"]),
                event_type=str(a["event_type"]),
                action=str(a["action"]),
                target_entity_type=str(a["target_entity_type"]),
                target_entity_id=str(a["target_entity_id"]),
                actor_username=str(a["actor_username"]),
                created_at=datetime.fromisoformat(a["created_at"]),
                payload_redacted=True,
            )
            for a in raw_hist.get("audit_events", [])
        ]

        redirect_info = CanonicalRedirectInfo(
            has_redirect=(entity.redirect_to_canonical_id is not None),
            redirect_to_canonical_id=str(entity.redirect_to_canonical_id) if entity.redirect_to_canonical_id else None,
        )
        detail = CanonicalEntityDetailResponse(
            id=str(entity.id),
            canonical_code=entity.canonical_code,
            entity_type=entity.entity_type,
            status=entity.status,
            created_by=str(entity.created_by) if entity.created_by else None,
            created_at=entity.created_at,
            updated_at=entity.updated_at,
            retired_at=entity.retired_at,
            retirement_reason=entity.retirement_reason,
            redirect_info=redirect_info,
            membership_summary=CanonicalMembershipSummary(
                active_membership_count=active_count,
                total_membership_count=len(memberships),
                status_counts=status_counts,
            ),
            memberships=detail_memberships,
            review_decisions=decision_refs,
            consistency_warnings=[],
        )

        return W08EntityHistoryResponse(
            canonical_entity=detail,
            membership_history=membership_items,
            canonical_fields_metadata=field_items,
            entity_relationships=raw_hist.get("entity_relationships", []),
            changed_mapping_manifests=manifest_items,
            audit_events_metadata=audit_items,
            consistency_warnings=[],
        )
