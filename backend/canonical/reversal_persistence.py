"""W08 Temporal Reversal & Canonical Lifecycle Persistence Interface.

Module: backend.canonical.reversal_persistence

Provides the database-layer persistence contract for Backend Reversible Resolution
(Split, Unlink, Hold, Supersede, Typed Relationship Reversal, Canonical Redirect/Retirement,
and Historical Queries) without duplicating Backend HTTP/API orchestration logic.

Key RFP & W08 Guarantees:
1. Never physically deletes CanonicalMembership, CanonicalEntity, or EntityRelationship history.
2. Enforces half-open temporal intervals [valid_from, valid_to) with zero overlap.
3. Enforces Maker-Checker APPROVED ReviewDecision (`proposed_by <> approved_by` and
   `actor_user_id <> proposed_by`), while allowing immediate `HOLD` without prior decision
   on material evidence change / tombstone / erasure (`REV 06`, Annex A Figure 3).
4. Enforces DB RBAC permissions (`SEC 01` — ADMINISTRATOR cannot execute canonical writes),
   immediate revocation checks via `user_security_states` (`SEC 02`), and combined-cluster
   `access_label` / `user_access_scopes` checks across all affected members (`SEC 03`).
5. Rechecks target cluster distinctness (`PairDecisionConstraint` `MUST_NOT_MERGE`) and
   blocking identifier conflicts (`CandidatePair.same_entity_blocked` / `blocks_same_entity`)
   before moving a record into an existing CanonicalEntity (`MAT 05`, `MAT 06`, `MAT 07`).
6. Invalidates current `CanonicalField` rows whose provenance came from a departed record,
   and retires/splits emptied CanonicalEntities so retired IDs are never reused (`REV 04`, `REV 05`).
7. Idempotent on duplicate activation/correction and atomic via nested SAVEPOINT rollback.
8. Concurrency safety via PostgreSQL advisory/row locks and SQLite BEGIN IMMEDIATE.
9. Preserves append-only hash-chained AuditEvents and marks dependent ExportJobs SUPERSEDED.
"""
from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Union
from uuid import UUID

from sqlalchemy import and_, desc, exists, inspect, not_, or_, select, text
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from backend.canonical.constants import CanonicalStatus, MembershipStatus
from backend.canonical.snapshot_transactions import reserve_sqlite_writer
from backend.models.access_control import (
    Permission,
    Role,
    RolePermission,
    User,
    UserAccessScope,
    UserRole,
    UserSecurityState,
)
from backend.models.canonical import (
    CanonicalEntity,
    CanonicalField,
    CanonicalFieldProvenance,
    CanonicalMembership,
    EntityRelationship,
)
from backend.models.correction import CorrectionProposal, CorrectionProposalItem
from backend.models.governance import (
    AuditEvent,
    ChangedMappingManifest,
    ExportJob,
    ExportManifestItem,
)
from backend.models.intake import SourceRecord, SourceRecordVersion, SourceSystem
from backend.models.matching import CandidatePair, CandidatePairEvidence
from backend.models.review import PairDecisionConstraint, ReviewDecision, ReviewTask


DEFAULT_UNSCOPED_ACCESS_LABELS = {"internal_sales"}
CANONICAL_WRITE_PERMISSIONS = {"CANONICAL_SPLIT", "CANONICAL_MERGE"}
EMERGENCY_HOLD_PERMISSIONS = {
    "CANONICAL_SPLIT",
    "CANONICAL_MERGE",
    "DECISION_APPROVE",
    "DECISION_PROPOSE",
    "RECORD_EDIT",
}
READ_LOOKUP_PERMISSIONS = {
    "RECORD_VIEW",
    "AUDIT_VIEW",
    "DECISION_PROPOSE",
    "DECISION_APPROVE",
    "CANONICAL_MERGE",
    "CANONICAL_SPLIT",
    "EXPORT_DATA",
}


# ---------------------------------------------------------------------------
# Typed Persistence Exceptions (mapped cleanly by Backend API layer)
# ---------------------------------------------------------------------------

class ReversalPersistenceError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class ReversalAuthorizationError(ReversalPersistenceError):
    pass


class ReversalNotFoundError(ReversalPersistenceError):
    pass


class ReversalValidationError(ReversalPersistenceError):
    pass


class ReversalStaleMappingError(ReversalPersistenceError):
    pass


class ReversalConflictError(ReversalPersistenceError):
    pass


def is_retryable_lock_error(error: OperationalError) -> bool:
    sqlstate = getattr(error.orig, "pgcode", None) or getattr(error.orig, "sqlstate", None)
    return sqlstate in {"55P03", "40P01", "40001"}


# ---------------------------------------------------------------------------
# Persistence Data Contracts
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class TemporalCorrectionCommand:
    """Explicit persistence command for a single source record reversal/correction."""

    source_record_id: Union[UUID, str]
    expected_active_membership_id: Union[UUID, str]
    change_type: str  # SPLIT, UNLINK, HOLD, SUPERSEDE
    reason: str
    actor_user_id: Union[UUID, str]
    actor_username: str
    # Mandatory for SPLIT / UNLINK / SUPERSEDE; optional ONLY for immediate HOLD (REV 06):
    review_decision_id: Optional[Union[UUID, str]] = None
    effective_at: Optional[datetime] = None
    expected_source_record_version_id: Optional[Union[UUID, str]] = None
    # Explicit surviving/target Canonical ID policy — persistence layer never guesses:
    target_canonical_entity_id: Optional[Union[UUID, str]] = None
    create_new_canonical_code: Optional[str] = None
    # MAT 07: Optionally persist MUST_NOT_MERGE constraints against remaining cluster peers:
    persist_must_not_merge: bool = False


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
    invalidated_canonical_field_ids: List[str] = field(default_factory=list)
    created_constraint_ids: List[str] = field(default_factory=list)
    old_canonical_entity_status: Optional[str] = None
    audit_event_id: Optional[str] = None
    idempotent_replay: bool = False


@dataclass(frozen=True)
class BatchCorrectionItem:
    """Single source record item inside an atomic W08 Batch Correction command."""

    source_record_id: Union[UUID, str]
    expected_active_membership_id: Union[UUID, str]
    expected_source_record_version_id: Union[UUID, str]


@dataclass(frozen=True)
class BatchTemporalCorrectionCommand:
    """Atomic batch persistence command for W08 Partial Split or Unlink."""

    source_canonical_entity_id: Union[UUID, str]
    change_type: str  # SPLIT, UNLINK
    items: Sequence[BatchCorrectionItem]
    reason: str
    actor_user_id: Union[UUID, str]
    actor_username: str
    review_decision_id: Union[UUID, str]
    persist_must_not_merge: bool = True
    allow_unscoped_default: bool = False
    activation_pin_fingerprint: Optional[str] = None


@dataclass(frozen=True)
class BatchTemporalCorrectionResult:
    source_canonical_entity_id: str
    change_type: str
    old_canonical_entity_status: str
    new_canonical_entity_id: Optional[str]
    new_canonical_code: Optional[str]
    batch_effective_at: datetime
    source_record_ids: List[str] = field(default_factory=list)
    closed_membership_ids: List[str] = field(default_factory=list)
    created_membership_ids: List[str] = field(default_factory=list)
    manifest_ids: List[str] = field(default_factory=list)
    superseded_export_job_ids: List[str] = field(default_factory=list)
    invalidated_canonical_field_ids: List[str] = field(default_factory=list)
    created_constraint_ids: List[str] = field(default_factory=list)
    audit_event_id: Optional[str] = None
    idempotent_replay: bool = False


def correction_snapshot_fingerprint(snapshot: Dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(snapshot, sort_keys=True).encode("utf-8")).hexdigest()


def correction_membership_pins(memberships: Sequence[CanonicalMembership]) -> List[List[Optional[str]]]:
    return [
        [str(m.source_record_id), str(m.id), str(m.source_record_version_id) if m.source_record_version_id else None]
        for m in sorted(memberships, key=lambda m: (m.source_record_id, m.id))
    ]


@dataclass(frozen=True)
class CanonicalRedirectResult:
    source_canonical_entity_id: str
    target_canonical_entity_id: str
    status: str
    audit_event_id: str


@dataclass(frozen=True)
class RelationshipReversalResult:
    relationship_id: str
    change_type: str
    new_status: str
    valid_to: datetime
    audit_event_id: Optional[str]
    idempotent_replay: bool = False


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


@dataclass(frozen=True)
class UsableIdentityLookupResult:
    """W09 Operational Identity Lookup contract enforcing HELD/stale exclusion and as_of intervals."""

    lookup_mode: str
    as_of: Optional[datetime]
    resolution_state: str
    is_usable: bool
    is_held: bool
    is_stale: bool
    source_record_id: Optional[str] = None
    source_system_code: Optional[str] = None
    entity_type: Optional[str] = None
    source_key: Optional[str] = None
    current_source_record_version_id: Optional[str] = None
    membership_id: Optional[str] = None
    canonical_entity_id: Optional[str] = None
    canonical_code: Optional[str] = None
    canonical_status: Optional[str] = None
    pinned_source_record_version_id: Optional[str] = None
    review_decision_id: Optional[str] = None
    valid_from: Optional[datetime] = None
    valid_to: Optional[datetime] = None
    redirect_to_canonical_id: Optional[str] = None
    redirect_to_canonical_code: Optional[str] = None
    retired_at: Optional[datetime] = None
    retirement_reason: Optional[str] = None
    active_usable_member_count: int = 0


@dataclass(frozen=True)
class TemporalCrosswalkRow:
    """Single usable crosswalk mapping row (current or historical as_of)."""

    source_record_id: str
    source_system_code: str
    entity_type: str
    source_key: str
    membership_id: str
    canonical_entity_id: str
    canonical_code: str
    canonical_status: str
    membership_status: str
    pinned_source_record_version_id: Optional[str]
    current_source_record_version_id: Optional[str]
    review_decision_id: Optional[str]
    valid_from: datetime
    valid_to: Optional[datetime]


@dataclass(frozen=True)
class TemporalCrosswalkPage:
    """Paginated Temporal Crosswalk snapshot with authorized-scope unresolved & excluded counts."""

    as_of: Optional[datetime]
    entity_type: Optional[str]
    source_system_code: Optional[str]
    total_usable_rows: int
    authorized_unresolved_count: int
    held_excluded_count: int
    stale_excluded_count: int
    limit: int
    offset: int
    rows: List[TemporalCrosswalkRow] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Persistence Service
# ---------------------------------------------------------------------------

class TemporalReversalPersistence:
    """Database persistence interface for W08 Reversible Resolution."""

    VALID_CHANGE_TYPES = {"SPLIT", "UNLINK", "HOLD", "SUPERSEDE"}
    VALID_RELATIONSHIP_CHANGES = {"HOLD", "UNLINK", "SUPERSEDE"}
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
    def _ordered_pair(id_a: UUID, id_b: UUID) -> tuple[UUID, UUID]:
        return (id_a, id_b) if str(id_a) < str(id_b) else (id_b, id_a)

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

    def _acquire_locks(
        self,
        session: Session,
        record_ids: Sequence[UUID],
        entity_ids: Sequence[UUID] = (),
    ) -> None:
        dialect = session.get_bind().dialect.name
        if dialect == "sqlite":
            reserve_sqlite_writer(session)
            return
        if dialect == "postgresql":
            sorted_records = sorted(set(record_ids), key=str)
            sorted_entities = sorted(set(entity_ids), key=str)
            for rid in sorted_records:
                session.execute(
                    text("SELECT pg_advisory_xact_lock(:key)"),
                    {"key": self._lock_key(rid)},
                )
            for eid in sorted_entities:
                session.execute(
                    text("SELECT pg_advisory_xact_lock(:key)"),
                    {"key": self._lock_key(eid)},
                )
            if sorted_records:
                session.execute(
                    select(SourceRecord.id)
                    .where(SourceRecord.id.in_(sorted_records))
                    .order_by(SourceRecord.id)
                    .with_for_update()
                ).all()
            if sorted_entities:
                session.execute(
                    select(CanonicalEntity.id)
                    .where(CanonicalEntity.id.in_(sorted_entities))
                    .order_by(CanonicalEntity.id)
                    .with_for_update()
                ).all()

    def _verify_actor_and_scopes(
        self,
        session: Session,
        *,
        actor_id: UUID,
        required_permissions: Set[str],
        decision: Optional[ReviewDecision] = None,
        involved_records: Iterable[SourceRecord] = (),
        allow_unscoped_default: bool = True,
        forbid_admin: bool = False,
    ) -> User:
        """Enforce SEC 01 (RBAC no-admin-write), SEC 02 (immediate revocation),
        SEC 03 (combined-cluster access_label scoping), and REV 03 (no proposer self-execution).
        """
        user = session.get(User, actor_id, populate_existing=True)
        if user is None or not user.is_active or user.status != "ACTIVE":
            raise ReversalAuthorizationError(
                "ACTOR_INACTIVE",
                f"Actor user '{actor_id}' does not exist or is not ACTIVE.",
            )

        sec_state = session.get(UserSecurityState, actor_id, populate_existing=True)
        if sec_state is not None and sec_state.revoked_at is not None:
            raise ReversalAuthorizationError(
                "ACTOR_REVOKED",
                f"Actor user '{actor_id}' has been revoked via user_security_states (SEC 02).",
            )

        if decision is not None and decision.proposed_by == actor_id:
            raise ReversalAuthorizationError(
                "SELF_EXECUTION_BLOCKED",
                "Maker-Checker violation: proposal author cannot execute canonical reversal or activation.",
            )

        if forbid_admin:
            actor_roles = {
                row[0].upper()
                for row in session.execute(
                    select(Role.role_code)
                    .join(UserRole, UserRole.role_id == Role.id)
                    .where(UserRole.user_id == actor_id)
                ).all()
                if row[0]
            }
            if "ADMINISTRATOR" in actor_roles:
                raise ReversalAuthorizationError(
                    "ADMINISTRATOR_WRITE_FORBIDDEN",
                    "SEC 01: ADMINISTRATOR role is prohibited from executing W08 canonical corrections.",
                )

        actor_perms = {
            row[0].upper()
            for row in session.execute(
                select(Permission.permission_code)
                .join(RolePermission, RolePermission.permission_id == Permission.id)
                .join(UserRole, UserRole.role_id == RolePermission.role_id)
                .where(UserRole.user_id == actor_id)
            ).all()
            if row[0]
        }
        req_upper = {p.upper() for p in required_permissions}
        if not (actor_perms & req_upper):
            raise ReversalAuthorizationError(
                "INSUFFICIENT_PERMISSION",
                f"Actor '{user.username}' lacks required DB write permission ({sorted(req_upper)}).",
            )

        all_user_scopes: List[UserAccessScope] = []
        bind = session.get_bind()
        if bind is not None and inspect(bind).has_table(UserAccessScope.__tablename__):
            all_user_scopes = list(
                session.execute(
                    select(UserAccessScope).where(UserAccessScope.user_id == actor_id)
                ).scalars().all()
            )
        active_scopes = [
            sc for sc in all_user_scopes if sc.is_active and sc.revoked_at is None
        ]
        if all_user_scopes and not active_scopes:
            raise ReversalAuthorizationError(
                "ACCESS_SCOPE_REVOKED",
                f"Actor '{user.username}' has had all UserAccessScope grants revoked or deactivated (SEC 03).",
            )

        records = list(involved_records)
        if records:
            for rec in records:
                label = (rec.access_label or "").strip()
                if active_scopes:
                    matched = any(
                        (sc.source_system_id is None or sc.source_system_id == rec.source_system_id)
                        and (sc.entity_type is None or sc.entity_type == rec.entity_type)
                        and (sc.access_label is None or sc.access_label == label)
                        for sc in active_scopes
                    )
                    if not matched:
                        raise ReversalAuthorizationError(
                            "RESTRICTED_ACCESS_LABEL",
                            f"Actor '{user.username}' lacks active UserAccessScope for record "
                            f"'{rec.id}' (access_label='{label}', pool='{rec.entity_type}').",
                        )
                elif not allow_unscoped_default or label not in DEFAULT_UNSCOPED_ACCESS_LABELS:
                    raise ReversalAuthorizationError(
                        "RESTRICTED_ACCESS_LABEL",
                        f"Record '{rec.id}' carries access_label '{label}' and actor "
                        f"'{user.username}' holds no explicit UserAccessScope grant (SEC 03).",
                    )

        return user

    def _load_cluster_member_records(
        self,
        session: Session,
        canonical_entity_ids: Sequence[UUID],
    ) -> List[SourceRecord]:
        if not canonical_entity_ids:
            return []
        return list(
            session.execute(
                select(SourceRecord)
                .join(CanonicalMembership, CanonicalMembership.source_record_id == SourceRecord.id)
                .where(
                    and_(
                        CanonicalMembership.canonical_entity_id.in_(list(set(canonical_entity_ids))),
                        CanonicalMembership.status == MembershipStatus.USABLE.value,
                        CanonicalMembership.valid_to.is_(None),
                    )
                )
            ).scalars().all()
        )

    def _verify_target_cluster_compatibility(
        self,
        session: Session,
        *,
        rec_id: UUID,
        target_entity_id: UUID,
    ) -> None:
        """Enforce MAT 05, MAT 06 & MAT 07 before moving a record into an existing cluster."""
        peer_ids = [
            row[0]
            for row in session.execute(
                select(CanonicalMembership.source_record_id).where(
                    and_(
                        CanonicalMembership.canonical_entity_id == target_entity_id,
                        CanonicalMembership.status == MembershipStatus.USABLE.value,
                        CanonicalMembership.valid_to.is_(None),
                        CanonicalMembership.source_record_id != rec_id,
                    )
                )
            ).all()
        ]
        for peer_id in peer_ids:
            a_id, b_id = self._ordered_pair(rec_id, peer_id)
            active_constraint = session.execute(
                select(PairDecisionConstraint).where(
                    and_(
                        PairDecisionConstraint.source_record_a_id == a_id,
                        PairDecisionConstraint.source_record_b_id == b_id,
                        PairDecisionConstraint.is_active.is_(True),
                        PairDecisionConstraint.constraint_type == "MUST_NOT_MERGE",
                    )
                )
            ).scalar_one_or_none()
            if active_constraint is not None:
                raise ReversalConflictError(
                    "DISTINCTNESS_CONSTRAINT_VIOLATION",
                    f"Cannot attach record '{rec_id}' to canonical entity '{target_entity_id}': "
                    f"active MUST_NOT_MERGE constraint '{active_constraint.id}' exists against member '{peer_id}'.",
                )

            blocking_pair = session.execute(
                select(CandidatePair.id).where(
                    and_(
                        CandidatePair.left_source_record_id == a_id,
                        CandidatePair.right_source_record_id == b_id,
                        or_(
                            CandidatePair.same_entity_blocked.is_(True),
                            exists(
                                select(CandidatePairEvidence.id).where(
                                    and_(
                                        CandidatePairEvidence.candidate_pair_id == CandidatePair.id,
                                        CandidatePairEvidence.blocks_same_entity.is_(True),
                                    )
                                )
                            ),
                        ),
                    )
                ).limit(1)
            ).scalar_one_or_none()
            if blocking_pair is not None:
                raise ReversalConflictError(
                    "CONFLICTING_IDENTIFIER_BLOCKED",
                    f"Cannot attach record '{rec_id}' to canonical entity '{target_entity_id}': "
                    f"conflicting identifier block exists with cluster member '{peer_id}' (pair '{blocking_pair}').",
                )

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

    @staticmethod
    def _check_binding(session, decision, action, original_id, source_ids, binding):
        task = session.get(ReviewTask, decision.review_task_id)
        pair = session.get(CandidatePair, task.candidate_pair_id) if task and task.candidate_pair_id else None
        snapshot = decision.evidence_snapshot
        # Some historical pairs have no pinned versions. Never override a pin that exists.
        pins = {
            str(pair.left_source_record_id): pair.left_source_record_version_id,
            str(pair.right_source_record_id): pair.right_source_record_version_id,
        } if pair else {}
        pin = pins.get(binding.get("source_record_id"))
        if (
            decision.id == original_id or not decision.is_latest or decision.decision_type != action
            or not task or task.status != "RESOLVED" or task.task_type != "PAIR_REVIEW"
            or not pair or not source_ids
            or not source_ids.issubset({pair.left_source_record_id, pair.right_source_record_id})
            or (pin is not None and str(pin) != binding["version_id"])
            or not isinstance(snapshot, dict) or snapshot.get("correction") != binding
        ):
            raise ReversalValidationError("DECISION_SCOPE_MISMATCH", "Approval does not match this correction.")

    @staticmethod
    def _check_replay(session, event_type, target_id, request):
        events = session.scalars(select(AuditEvent).where(
            AuditEvent.event_type == event_type, AuditEvent.target_entity_id == str(target_id)
        )).all()
        if len(events) != 1 or events[0].details_payload.get("request") != request:
            raise ReversalConflictError("REPLAY_MISMATCH", "Stored correction differs from request.")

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

        if change_type != "HOLD" and cmd.review_decision_id is None:
            raise ReversalValidationError(
                "DECISION_REQUIRED",
                f"Approved ReviewDecision is mandatory for change_type='{change_type}'. "
                "Only emergency HOLD permits review_decision_id=None (REV 06).",
            )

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
        if not needs_target and (cmd.target_canonical_entity_id or cmd.create_new_canonical_code):
            raise ReversalValidationError(
                "UNEXPECTED_CANONICAL_TARGET",
                f"change_type='{change_type}' closes/holds membership and must not specify a replacement target.",
            )

        rec_id = self._to_uuid(cmd.source_record_id)
        dec_id = self._to_uuid(cmd.review_decision_id) if cmd.review_decision_id is not None else None
        expected_mem_id = self._to_uuid(cmd.expected_active_membership_id)
        actor_id = self._to_uuid(cmd.actor_user_id)
        target_uuid_opt = (
            self._to_uuid(cmd.target_canonical_entity_id)
            if cmd.target_canonical_entity_id is not None
            else None
        )
        effective_at = self._ensure_utc(cmd.effective_at)
        binding = {
            "source_record_id": str(rec_id), "membership_id": str(expected_mem_id),
            "target_id": str(target_uuid_opt) if target_uuid_opt else None,
            "new_code": cmd.create_new_canonical_code,
            "effective_at": effective_at.isoformat() if cmd.effective_at else None,
            "persist_must_not_merge": cmd.persist_must_not_merge,
        }
        request = dict(binding, actor=str(actor_id), reason=cmd.reason.strip(),
                       decision=str(dec_id) if dec_id else None,
                       expected_version=str(self._to_uuid(cmd.expected_source_record_version_id))
                       if cmd.expected_source_record_version_id is not None else None)

        try:
            with session.begin_nested():
                if session.get_bind().dialect.name == "sqlite":
                    reserve_sqlite_writer(session)
                pre_entity_ids: Set[UUID] = set()
                if target_uuid_opt is not None:
                    pre_entity_ids.add(target_uuid_opt)
                expected_mem_hint = session.get(CanonicalMembership, expected_mem_id)
                if expected_mem_hint is not None:
                    pre_entity_ids.add(expected_mem_hint.canonical_entity_id)
                pre_record_ids: Set[UUID] = {rec_id}
                if pre_entity_ids:
                    for crec in self._load_cluster_member_records(session, list(pre_entity_ids)):
                        pre_record_ids.add(crec.id)

                self._acquire_locks(
                    session,
                    list(pre_record_ids),
                    list(pre_entity_ids),
                )

                decision = self._validate_approved_decision(session, dec_id) if dec_id is not None else None
                source_rec = session.get(SourceRecord, rec_id)
                if source_rec is None:
                    raise ReversalNotFoundError("SOURCE_RECORD_NOT_FOUND", f"SourceRecord '{rec_id}' not found.")

                # 1. Idempotency / duplicate activation guard
                if dec_id is not None:
                    existing_manifests = session.execute(
                        select(ChangedMappingManifest).where(
                            and_(
                                ChangedMappingManifest.source_record_id == rec_id,
                                ChangedMappingManifest.review_decision_id == dec_id,
                                ChangedMappingManifest.change_type == change_type,
                            )
                        )
                    ).scalars().all()
                else:
                    existing_manifests = session.execute(
                        select(ChangedMappingManifest).where(
                            and_(
                                ChangedMappingManifest.source_record_id == rec_id,
                                ChangedMappingManifest.old_membership_id == expected_mem_id,
                                ChangedMappingManifest.review_decision_id.is_(None),
                                ChangedMappingManifest.change_type == "HOLD",
                            )
                        )
                    ).scalars().all()

                if existing_manifests:
                    req_perms = EMERGENCY_HOLD_PERMISSIONS if change_type == "HOLD" else CANONICAL_WRITE_PERMISSIONS
                    self._verify_actor_and_scopes(
                        session,
                        actor_id=actor_id,
                        required_permissions=req_perms,
                        decision=decision,
                        involved_records=[source_rec],
                    )
                    first = existing_manifests[0]
                    self._check_replay(session, f"TEMPORAL_REVERSAL_{change_type}", first.old_membership_id, request)
                    old_ent = session.get(CanonicalEntity, first.old_canonical_entity_id)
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
                        old_canonical_entity_status=old_ent.status if old_ent else None,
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

                # Lock any newly discovered cluster members and verify actor + combined-representation scopes (SEC 01/02/03)
                involved_entity_ids = [old_mem.canonical_entity_id]
                if target_uuid_opt is not None:
                    involved_entity_ids.append(target_uuid_opt)
                cluster_records = self._load_cluster_member_records(session, involved_entity_ids)
                all_record_map: Dict[UUID, SourceRecord] = {source_rec.id: source_rec}
                for crec in cluster_records:
                    all_record_map[crec.id] = crec

                if (set(all_record_map.keys()) - pre_record_ids) or (set(involved_entity_ids) - pre_entity_ids):
                    self._acquire_locks(session, list(all_record_map.keys()), involved_entity_ids)

                req_perms = EMERGENCY_HOLD_PERMISSIONS if change_type == "HOLD" else CANONICAL_WRITE_PERMISSIONS
                self._verify_actor_and_scopes(
                    session,
                    actor_id=actor_id,
                    required_permissions=req_perms,
                    decision=decision,
                    involved_records=all_record_map.values(),
                )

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

                if decision is not None:
                    if current_version is None:
                        raise ReversalValidationError("DECISION_SCOPE_MISMATCH", "Missing current version.")
                    self._check_binding(session, decision, change_type, old_mem.review_decision_id,
                                        {rec_id}, dict(binding, version_id=str(current_version.id)))

                # 4. Validate half-open temporal boundary: effective_at > old_mem.valid_from
                old_valid_from = self._ensure_utc(old_mem.valid_from)
                if effective_at <= old_valid_from:
                    raise ReversalValidationError(
                        "INVALID_TEMPORAL_BOUNDARY",
                        f"effective_at ({effective_at.isoformat()}) must be strictly after "
                        f"current valid_from ({old_valid_from.isoformat()}).",
                    )

                # 5. Pre-validate target cluster before mutating old_mem
                target_entity: Optional[CanonicalEntity] = None
                if needs_target and target_uuid_opt is not None:
                    target_entity = session.get(CanonicalEntity, target_uuid_opt)
                    if target_entity is None:
                        raise ReversalNotFoundError(
                            "TARGET_CANONICAL_NOT_FOUND",
                            f"Target CanonicalEntity '{target_uuid_opt}' not found.",
                        )
                    if target_entity.entity_type != source_rec.entity_type:
                        raise ReversalValidationError(
                            "ENTITY_POOL_MISMATCH",
                            f"Target entity pool '{target_entity.entity_type}' != source pool '{source_rec.entity_type}'.",
                        )
                    if target_entity.status != CanonicalStatus.ACTIVE.value:
                        raise ReversalConflictError(
                            "TARGET_CANONICAL_NOT_ACTIVE",
                            f"Target CanonicalEntity '{target_uuid_opt}' status is '{target_entity.status}'; cannot reuse retired/non-active ID.",
                        )
                    self._verify_target_cluster_compatibility(
                        session,
                        rec_id=rec_id,
                        target_entity_id=target_entity.id,
                    )

                # 6. Close old membership without deleting history
                old_mem.valid_to = effective_at
                old_mem.status = (
                    MembershipStatus.HELD.value
                    if change_type == "HOLD"
                    else (
                        MembershipStatus.RETRACTED.value
                        if change_type == "UNLINK"
                        else MembershipStatus.SUPERSEDED.value
                    )
                )
                session.flush()

                # 7. Invalidate current CanonicalField values derived from the departed source record (REV 04, Annex C)
                affected_fields = session.execute(
                    select(CanonicalField)
                    .join(
                        CanonicalFieldProvenance,
                        CanonicalFieldProvenance.canonical_field_id == CanonicalField.id,
                    )
                    .where(
                        and_(
                            CanonicalField.canonical_entity_id == old_mem.canonical_entity_id,
                            CanonicalField.is_current.is_(True),
                            CanonicalFieldProvenance.source_record_id == rec_id,
                        )
                    )
                ).scalars().all()
                invalidated_field_ids: List[str] = []
                seen_field_ids: Set[UUID] = set()
                for cfield in affected_fields:
                    if cfield.id in seen_field_ids:
                        continue
                    seen_field_ids.add(cfield.id)
                    cfield.is_current = False
                    if effective_at > self._ensure_utc(cfield.valid_from):
                        cfield.valid_to = effective_at
                    invalidated_field_ids.append(str(cfield.id))
                if invalidated_field_ids:
                    session.flush()

                # 8. Optionally create corrected replacement membership
                new_canonical_id: Optional[UUID] = None
                new_mem: Optional[CanonicalMembership] = None
                if needs_target:
                    if target_entity is not None:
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

                # 9. Retire / mark SPLIT on old CanonicalEntity if zero active USABLE members remain (REV 05)
                old_entity = session.get(CanonicalEntity, old_mem.canonical_entity_id)
                remaining_peer_ids = [
                    row[0]
                    for row in session.execute(
                        select(CanonicalMembership.source_record_id).where(
                            and_(
                                CanonicalMembership.canonical_entity_id == old_mem.canonical_entity_id,
                                CanonicalMembership.status == MembershipStatus.USABLE.value,
                                CanonicalMembership.valid_to.is_(None),
                            )
                        )
                    ).all()
                ]
                if (
                    old_entity is not None
                    and change_type in {"SPLIT", "UNLINK", "SUPERSEDE"}
                    and len(remaining_peer_ids) == 0
                    and old_entity.status == CanonicalStatus.ACTIVE.value
                ):
                    old_entity.status = (
                        CanonicalStatus.SPLIT.value
                        if change_type == "SPLIT"
                        else CanonicalStatus.RETIRED.value
                    )
                    old_entity.retired_at = effective_at
                    old_entity.retirement_reason = cmd.reason.strip()
                    session.flush()

                # 10. MAT 07: Optionally persist MUST_NOT_MERGE constraints against remaining peers
                created_constraint_ids: List[str] = []
                if (
                    cmd.persist_must_not_merge
                    and dec_id is not None
                    and change_type in {"SPLIT", "UNLINK"}
                ):
                    for peer_id in remaining_peer_ids:
                        if peer_id == rec_id:
                            continue
                        a_id, b_id = self._ordered_pair(rec_id, peer_id)
                        existing_c = session.execute(
                            select(PairDecisionConstraint).where(
                                and_(
                                    PairDecisionConstraint.source_record_a_id == a_id,
                                    PairDecisionConstraint.source_record_b_id == b_id,
                                    PairDecisionConstraint.is_active.is_(True),
                                )
                            )
                        ).scalar_one_or_none()
                        if existing_c is None:
                            new_c = PairDecisionConstraint(
                                source_record_a_id=a_id,
                                source_record_b_id=b_id,
                                constraint_type="MUST_NOT_MERGE",
                                review_decision_id=dec_id,
                                is_active=True,
                            )
                            session.add(new_c)
                            session.flush()
                            created_constraint_ids.append(str(new_c.id))

                # 11. Supersede dependent exports & write ChangedMappingManifest rows (REV 07)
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

                # 12. Append immutable AuditEvent linking proposal, approval & rationale
                audit = self._append_audit_event(
                    session,
                    event_type=f"TEMPORAL_REVERSAL_{change_type}",
                    actor_id=actor_id,
                    actor_username=cmd.actor_username,
                    target_entity_type="CanonicalMembership",
                    target_entity_id=str(old_mem.id),
                    action=self._ACTION_MAP[change_type],
                    details_payload={
                        "request": request,
                        "source_record_id": str(rec_id),
                        "source_record_version_id": str(pinned_version_id) if pinned_version_id else None,
                        "old_canonical_entity_id": str(old_mem.canonical_entity_id),
                        "old_canonical_entity_status": old_entity.status if old_entity else None,
                        "new_canonical_entity_id": str(new_canonical_id) if new_canonical_id else None,
                        "old_membership_id": str(old_mem.id),
                        "new_membership_id": str(new_mem.id) if new_mem else None,
                        "review_decision_id": str(dec_id) if dec_id else None,
                        "review_task_id": str(decision.review_task_id) if decision else None,
                        "proposed_by": str(decision.proposed_by) if decision else None,
                        "approved_by": str(decision.approved_by) if decision else None,
                        "decision_rationale": decision.decision_rationale if decision else None,
                        "correction_reason": cmd.reason.strip(),
                        "effective_at": effective_at.isoformat(),
                        "invalidated_canonical_field_ids": invalidated_field_ids,
                        "created_constraint_ids": created_constraint_ids,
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
                    invalidated_canonical_field_ids=invalidated_field_ids,
                    created_constraint_ids=created_constraint_ids,
                    old_canonical_entity_status=old_entity.status if old_entity else None,
                    audit_event_id=str(audit.id),
                    idempotent_replay=False,
                )
        except ReversalPersistenceError:
            raise
        except (IntegrityError, OperationalError) as exc:
            raise ReversalConflictError("DB_INTEGRITY_OR_LOCK_CONFLICT", str(exc)) from exc

    @staticmethod
    def _generate_opaque_canonical_code(session: Session, entity_type: str) -> str:
        prefix = "CAN-ACC-" if entity_type == "ACCOUNT" else "CAN-CON-"
        for _ in range(16):
            candidate = f"{prefix}{uuid.uuid4().hex[:12].upper()}"
            exists_row = session.execute(
                select(CanonicalEntity.id).where(CanonicalEntity.canonical_code == candidate).limit(1)
            ).scalar_one_or_none()
            if exists_row is None:
                return candidate
        raise ReversalConflictError("CANONICAL_CODE_GENERATION_FAILED", "Could not allocate unique canonical_code.")

    @staticmethod
    def _validate_batch_approval(
        session: Session,
        decision: ReviewDecision,
        task: Optional[ReviewTask],
        task_proposal_id: Optional[UUID],
        proposal: Optional[CorrectionProposal],
        source_entity_id: UUID,
        change_type: str,
    ) -> tuple[CorrectionProposal, Dict[str, Any], List[List[str]]]:
        if (
            task is None or proposal is None or task_proposal_id != proposal.id
            or task.task_type != "CORRECTION_REVIEW" or task.status != "RESOLVED"
            or task.candidate_pair_id is not None or task.candidate_cluster_id is not None
            or not decision.is_latest or decision.is_active
            or proposal.status not in ("APPROVED", "EXECUTED")
            or proposal.canonical_entity_id != source_entity_id
            or proposal.change_type != change_type or decision.decision_type != change_type
            or proposal.proposed_by != decision.proposed_by
            or proposal.adjudicated_by != decision.approved_by
            or proposal.adjudication_action != "APPROVE"
            or not proposal.persist_must_not_merge
        ):
            raise ReversalConflictError(
                "APPROVAL_BINDING_MISMATCH", "Decision, task, proposal, or correction target does not match approval.",
            )

        evidence = decision.evidence_snapshot
        binding = evidence.get("correction") if isinstance(evidence, dict) else None
        snapshot = binding.get("approved_snapshot") if isinstance(binding, dict) else None
        expected_binding = {
            "task_id": str(task.id),
            "proposal_id": str(proposal.id),
            "canonical_entity_id": str(source_entity_id),
            "change_type": change_type,
            "target_mode": proposal.target_mode,
            "persist_must_not_merge": True,
            "effective_at": None,
            "snapshot_fingerprint": proposal.snapshot_fingerprint,
        }
        if (
            not isinstance(snapshot, dict)
            or any(binding.get(key) != value for key, value in expected_binding.items())
            or correction_snapshot_fingerprint(snapshot) != proposal.snapshot_fingerprint
        ):
            raise ReversalConflictError(
                "APPROVAL_SNAPSHOT_MISMATCH", "Decision lacks a matching immutable correction snapshot. Re-propose the correction.",
            )

        items = session.scalars(
            select(CorrectionProposalItem)
            .where(CorrectionProposalItem.correction_proposal_id == proposal.id)
            .order_by(CorrectionProposalItem.source_record_id)
            .with_for_update().execution_options(populate_existing=True)
        ).all()
        approved_items = snapshot.get("items")
        if not isinstance(approved_items, list) or not approved_items or any(
            not isinstance(item, dict) for item in approved_items
        ):
            raise ReversalConflictError("APPROVAL_SNAPSHOT_MISMATCH", "Decision has no approved correction items.")
        pins = [
            [item.get("source_record_id"), item.get("membership_id"), item.get("version_id")]
            for item in approved_items
        ]
        if pins != [
            [str(item.source_record_id), str(item.expected_active_membership_id), str(item.expected_source_record_version_id)]
            for item in items
        ]:
            raise ReversalConflictError("APPROVAL_BINDING_MISMATCH", "Proposal items differ from the approved snapshot.")
        return proposal, snapshot, pins

    @staticmethod
    def _batch_scope_record_ids(session: Session, entity_id: UUID) -> Set[UUID]:
        memberships = select(CanonicalMembership.source_record_id).where(
            CanonicalMembership.canonical_entity_id == entity_id
        )
        provenance = (
            select(CanonicalFieldProvenance.source_record_id)
            .join(CanonicalField, CanonicalField.id == CanonicalFieldProvenance.canonical_field_id)
            .where(CanonicalField.canonical_entity_id == entity_id)
        )
        return set(session.scalars(memberships.union(provenance)))

    def apply_temporal_correction_batch(
        self,
        session: Session,
        cmd: BatchTemporalCorrectionCommand,
    ) -> BatchTemporalCorrectionResult:
        """Apply the immutable W08 approval in the caller's transaction."""
        change_type = cmd.change_type.upper()
        if change_type not in {"SPLIT", "UNLINK"}:
            raise ReversalValidationError(
                "UNSUPPORTED_BATCH_CHANGE_TYPE",
                f"W08 Batch Correction supports only SPLIT and UNLINK (got '{cmd.change_type}').",
            )
        if not cmd.persist_must_not_merge:
            raise ReversalValidationError(
                "INVALID_PERSIST_MUST_NOT_MERGE",
                "BA-DEC-06 requires persist_must_not_merge=True (fail-closed) for SPLIT and UNLINK.",
            )
        if not cmd.reason or not cmd.reason.strip():
            raise ReversalValidationError("REASON_REQUIRED", "Correction reason is mandatory.")
        if not cmd.items:
            raise ReversalValidationError("EMPTY_BATCH_ITEMS", "At least one correction item is required.")
        if cmd.allow_unscoped_default:
            raise ReversalAuthorizationError("RESTRICTED_ACCESS_LABEL", "W08 batch corrections require explicit access scope.")

        src_entity_id = self._to_uuid(cmd.source_canonical_entity_id)
        dec_id = self._to_uuid(cmd.review_decision_id)
        actor_id = self._to_uuid(cmd.actor_user_id)

        parsed_items: List[tuple[UUID, UUID, UUID]] = []
        seen_recs: Set[UUID] = set()
        seen_mems: Set[UUID] = set()
        for item in cmd.items:
            rid = self._to_uuid(item.source_record_id)
            mid = self._to_uuid(item.expected_active_membership_id)
            vid = self._to_uuid(item.expected_source_record_version_id)
            if rid in seen_recs:
                raise ReversalValidationError("DUPLICATE_SOURCE_RECORD_IN_BATCH", f"Duplicate source_record_id '{rid}'.")
            if mid in seen_mems:
                raise ReversalValidationError("DUPLICATE_MEMBERSHIP_IN_BATCH", f"Duplicate membership_id '{mid}'.")
            seen_recs.add(rid)
            seen_mems.add(mid)
            parsed_items.append((rid, mid, vid))

        parsed_items.sort(key=lambda t: str(t[0]))
        batch_request = {
            "source_canonical_entity_id": str(src_entity_id),
            "change_type": change_type,
            "items": [[str(r), str(m), str(v)] for r, m, v in parsed_items],
            "actor": str(actor_id),
            "reason": cmd.reason.strip(),
            "decision": str(dec_id),
            "persist_must_not_merge": True,
            "activation_pin_fp": cmd.activation_pin_fingerprint,
        }

        try:
            # SQLite must start the outer write transaction before the savepoint is opened.
            reserve_sqlite_writer(session)
            with session.begin_nested():
                # Share adjudication's proposal-before-task order. The decision is append-only.
                proposal = session.scalar(
                    select(CorrectionProposal).where(CorrectionProposal.review_decision_id == dec_id)
                    .with_for_update(nowait=True).execution_options(populate_existing=True)
                )
                decision = self._validate_approved_decision(session, dec_id)
                task, task_proposal_id = None, None
                if proposal is not None:
                    task, task_proposal_id = session.execute(
                        select(ReviewTask, ReviewTask.__table__.c.correction_proposal_id)
                        .where(ReviewTask.id == decision.review_task_id)
                        .with_for_update().execution_options(populate_existing=True)
                    ).one_or_none() or (None, None)

                # Scope covers the source's history and provenance, including on replay.
                existing_manifests = session.execute(
                    select(ChangedMappingManifest)
                    .where(
                        ChangedMappingManifest.review_decision_id == dec_id,
                        ChangedMappingManifest.change_type == change_type,
                    )
                    .order_by(ChangedMappingManifest.created_at, ChangedMappingManifest.id)
                ).scalars().all()

                scope_rec_ids = (
                    seen_recs | self._batch_scope_record_ids(session, src_entity_id)
                    | {manifest.source_record_id for manifest in existing_manifests}
                )
                # Acquire the full source set in one pass before the entity and membership rows.
                self._acquire_locks(session, list(scope_rec_ids), [src_entity_id])
                src_entity = session.get(CanonicalEntity, src_entity_id, populate_existing=True)
                if src_entity is None:
                    raise ReversalNotFoundError("CANONICAL_NOT_FOUND", f"CanonicalEntity '{src_entity_id}' not found.")
                if self._batch_scope_record_ids(session, src_entity_id) - scope_rec_ids:
                    raise ReversalConflictError(
                        "CONCURRENT_ACTIVATION_BUSY", "Correction access scope changed while acquiring locks; retry shortly.",
                    )
                all_usable = session.scalars(
                    select(CanonicalMembership).where(
                        CanonicalMembership.canonical_entity_id == src_entity_id,
                        CanonicalMembership.status == MembershipStatus.USABLE.value,
                        CanonicalMembership.valid_to.is_(None),
                    ).order_by(CanonicalMembership.id)
                    .with_for_update().execution_options(populate_existing=True)
                ).all()

                scope_records = list(
                    session.execute(
                        select(SourceRecord).where(SourceRecord.id.in_(list(scope_rec_ids)))
                        .execution_options(populate_existing=True)
                    ).scalars().all()
                )
                record_map: Dict[UUID, SourceRecord] = {rec.id: rec for rec in scope_records}

                # 2. Enforce Auth, revocation, RBAC (no ADMIN), Maker-Checker, and UserAccessScope BEFORE replay check
                actor = self._verify_actor_and_scopes(
                    session,
                    actor_id=actor_id,
                    required_permissions={"CANONICAL_SPLIT"},
                    decision=decision,
                    involved_records=scope_records,
                    allow_unscoped_default=False,
                    forbid_admin=True,
                )
                proposal, approved_snapshot, approved_pins = self._validate_batch_approval(
                    session, decision, task, task_proposal_id, proposal, src_entity_id, change_type,
                )
                if bool(existing_manifests) != (proposal.status == "EXECUTED"):
                    raise ReversalConflictError(
                        "CORRECTION_EXECUTION_MISMATCH", "Proposal execution state does not match its correction manifests.",
                    )

                # 3. Idempotent replay check (only AFTER security gate)
                if existing_manifests:
                    event_type = f"TEMPORAL_REVERSAL_BATCH_{change_type}"
                    candidates = session.scalars(
                        select(AuditEvent).where(
                            AuditEvent.event_type == event_type,
                            AuditEvent.target_entity_id == str(src_entity_id),
                        )
                    ).all()
                    matching_events = [
                        ev for ev in candidates
                        if isinstance(ev.details_payload, dict)
                        and ev.details_payload.get("review_decision_id") == str(dec_id)
                    ]
                    if (
                        approved_pins != batch_request["items"] or len(matching_events) != 1
                        or matching_events[0].details_payload.get("request") != batch_request
                    ):
                        raise ReversalConflictError(
                            "REPLAY_MISMATCH",
                            "Stored batch correction differs from replay request.",
                        )
                    payload = matching_events[0].details_payload
                    manifest_ids = payload.get("manifest_ids", [])
                    if sorted(manifest_ids) != sorted(str(manifest.id) for manifest in existing_manifests):
                        raise ReversalConflictError("REPLAY_MISMATCH", "Stored correction manifest IDs do not match.")
                    return BatchTemporalCorrectionResult(
                        source_canonical_entity_id=str(src_entity_id),
                        change_type=change_type,
                        old_canonical_entity_status=payload["old_canonical_entity_status"],
                        new_canonical_entity_id=payload.get("new_canonical_entity_id"),
                        new_canonical_code=payload.get("new_canonical_code"),
                        batch_effective_at=datetime.fromisoformat(payload["effective_at"]),
                        source_record_ids=payload.get("source_record_ids", []),
                        closed_membership_ids=payload.get("closed_membership_ids", []),
                        created_membership_ids=payload.get("created_membership_ids", []),
                        manifest_ids=manifest_ids,
                        superseded_export_job_ids=payload.get("superseded_export_job_ids", []),
                        invalidated_canonical_field_ids=payload.get("invalidated_canonical_field_ids", []),
                        created_constraint_ids=payload.get("created_constraint_ids", []),
                        audit_event_id=str(matching_events[0].id),
                        idempotent_replay=True,
                    )

                # 4. Validate active entity, active source records, live memberships, versions & k/n invariants
                if src_entity.status != CanonicalStatus.ACTIVE.value:
                    raise ReversalConflictError(
                        "ENTITY_NOT_ACTIVE",
                        f"Source CanonicalEntity '{src_entity_id}' has status '{src_entity.status}'; must be ACTIVE.",
                    )

                usable_by_rec: Dict[UUID, CanonicalMembership] = {m.source_record_id: m for m in all_usable}
                resolved_items: List[tuple[UUID, CanonicalMembership, SourceRecordVersion]] = []
                for rid, expected_mid, expected_vid in parsed_items:
                    rec = record_map.get(rid)
                    if rec is None:
                        raise ReversalNotFoundError("SOURCE_RECORD_NOT_FOUND", f"SourceRecord '{rid}' not found.")
                    if rec.status != "ACTIVE":
                        raise ReversalValidationError(
                            "INACTIVE_SOURCE_RECORD",
                            f"SourceRecord '{rid}' has status '{rec.status}'; must be ACTIVE for W08 correction.",
                        )
                    live_mem = usable_by_rec.get(rid)
                    if live_mem is None or live_mem.id != expected_mid:
                        raise ReversalStaleMappingError(
                            "STALE_ACTIVE_MEMBERSHIP",
                            f"Expected active membership '{expected_mid}' for SourceRecord '{rid}' is stale or missing.",
                        )
                    current_ver = session.execute(
                        select(SourceRecordVersion).where(
                            SourceRecordVersion.source_record_id == rid,
                            SourceRecordVersion.is_current.is_(True),
                        )
                    ).scalar_one_or_none()
                    if current_ver is None or current_ver.id != expected_vid:
                        raise ReversalStaleMappingError(
                            "STALE_SOURCE_VERSION",
                            f"Expected SourceRecordVersion '{expected_vid}' for SourceRecord '{rid}' is stale.",
                        )
                    resolved_items.append((rid, live_mem, current_ver))

                n_open = len(all_usable)
                k_moving = len(resolved_items)
                if change_type == "SPLIT":
                    if n_open < 2 or not (1 <= k_moving < n_open):
                        raise ReversalValidationError(
                            "PARTIAL_SPLIT_MUST_RETAIN_MEMBER",
                            f"Partial SPLIT requires n >= 2 and 1 <= k < n (got k={k_moving}, n={n_open}).",
                        )

                if approved_pins != batch_request["items"]:
                    raise ReversalConflictError("APPROVAL_BINDING_MISMATCH", "Requested items differ from the approved snapshot.")
                locked_snapshot = {
                    **approved_snapshot,
                    "entity_status": src_entity.status,
                    "usable_memberships": correction_membership_pins(all_usable),
                    "items": [
                        {
                            "source_record_id": str(rid), "membership_id": str(membership.id),
                            "version_id": str(version.id), "version_number": version.version_number,
                            "source_status": record_map[rid].status,
                        }
                        for rid, membership, version in resolved_items
                    ],
                }
                if correction_snapshot_fingerprint(locked_snapshot) != proposal.snapshot_fingerprint:
                    raise ReversalStaleMappingError(
                        "STALE_PROPOSAL_STATE", "Canonical membership or evidence changed since correction approval.",
                    )

                # 5. Single server UTC timestamp for entire batch
                batch_effective_at = datetime.now(timezone.utc)
                for _, mem, _ in resolved_items:
                    mem_valid_from = self._ensure_utc(mem.valid_from)
                    if batch_effective_at <= mem_valid_from:
                        batch_effective_at = mem_valid_from

                if any(batch_effective_at <= self._ensure_utc(mem.valid_from) for _, mem, _ in resolved_items):
                    # Bump by 1 microsecond only if clock tie with valid_from
                    from datetime import timedelta
                    batch_effective_at = max(self._ensure_utc(mem.valid_from) for _, mem, _ in resolved_items) + timedelta(microseconds=1)

                # 6. Close old memberships (SPLIT -> SUPERSEDED, UNLINK -> RETRACTED)
                closed_membership_ids: List[str] = []
                closed_status = (
                    MembershipStatus.SUPERSEDED.value
                    if change_type == "SPLIT"
                    else MembershipStatus.RETRACTED.value
                )
                for _, mem, _ in resolved_items:
                    mem.valid_to = batch_effective_at
                    mem.status = closed_status
                    closed_membership_ids.append(str(mem.id))
                session.flush()

                # 7. Invalidate CanonicalFields derived from moving records (NO Golden Record recompute)
                affected_fields = session.execute(
                    select(CanonicalField)
                    .join(
                        CanonicalFieldProvenance,
                        CanonicalFieldProvenance.canonical_field_id == CanonicalField.id,
                    )
                    .where(
                        CanonicalField.canonical_entity_id == src_entity_id,
                        CanonicalField.is_current.is_(True),
                        CanonicalFieldProvenance.source_record_id.in_(list(seen_recs)),
                    )
                ).scalars().all()
                invalidated_field_ids: List[str] = []
                seen_fields: Set[UUID] = set()
                for cfield in affected_fields:
                    if cfield.id in seen_fields:
                        continue
                    seen_fields.add(cfield.id)
                    cfield.is_current = False
                    if batch_effective_at > self._ensure_utc(cfield.valid_from):
                        cfield.valid_to = batch_effective_at
                    invalidated_field_ids.append(str(cfield.id))
                if invalidated_field_ids:
                    session.flush()

                # 8. Create single new entity & memberships on SPLIT (BA-DEC-04: opaque at ACTIVATE)
                new_entity_id: Optional[UUID] = None
                new_canonical_code: Optional[str] = None
                created_membership_ids: List[str] = []
                new_mem_by_rec: Dict[UUID, CanonicalMembership] = {}
                if change_type == "SPLIT":
                    new_canonical_code = self._generate_opaque_canonical_code(session, src_entity.entity_type)
                    new_entity = CanonicalEntity(
                        canonical_code=new_canonical_code,
                        entity_type=src_entity.entity_type,
                        status=CanonicalStatus.ACTIVE.value,
                        created_by=actor_id,
                    )
                    session.add(new_entity)
                    session.flush()
                    new_entity_id = new_entity.id

                    for rid, _, ver in resolved_items:
                        new_mem = CanonicalMembership(
                            canonical_entity_id=new_entity.id,
                            source_record_id=rid,
                            source_record_version_id=ver.id,
                            entity_type=src_entity.entity_type,
                            valid_from=batch_effective_at,
                            valid_to=None,
                            status=MembershipStatus.USABLE.value,
                            review_decision_id=dec_id,
                        )
                        session.add(new_mem)
                        session.flush()
                        new_mem_by_rec[rid] = new_mem
                        created_membership_ids.append(str(new_mem.id))

                # 9. Retire old entity ONLY when UNLINK removes final USABLE membership (k = n)
                staying_peers = sorted(
                    {m.source_record_id for m in all_usable if m.source_record_id not in seen_recs},
                    key=str,
                )
                if change_type == "UNLINK" and not staying_peers:
                    src_entity.status = CanonicalStatus.RETIRED.value
                    src_entity.retired_at = batch_effective_at
                    src_entity.retirement_reason = cmd.reason.strip()
                    session.flush()

                # 10. Persist MUST_NOT_MERGE strictly for moving_set x staying_peers
                created_constraint_ids: List[str] = []
                if staying_peers:
                    for rid, _, _ in resolved_items:
                        for peer_id in staying_peers:
                            a_id, b_id = self._ordered_pair(rid, peer_id)
                            existing_c = session.execute(
                                select(PairDecisionConstraint).where(
                                    PairDecisionConstraint.source_record_a_id == a_id,
                                    PairDecisionConstraint.source_record_b_id == b_id,
                                    PairDecisionConstraint.is_active.is_(True),
                                )
                            ).scalar_one_or_none()
                            if existing_c is None:
                                new_c = PairDecisionConstraint(
                                    source_record_a_id=a_id,
                                    source_record_b_id=b_id,
                                    constraint_type="MUST_NOT_MERGE",
                                    review_decision_id=dec_id,
                                    is_active=True,
                                )
                                session.add(new_c)
                                session.flush()
                                created_constraint_ids.append(str(new_c.id))

                # 11. Supersede dependent export jobs & record ChangedMappingManifest per moved item
                old_mem_ids = [mem.id for _, mem, _ in resolved_items]
                export_items = session.execute(
                    select(ExportManifestItem).where(
                        ExportManifestItem.canonical_membership_id.in_(old_mem_ids)
                    )
                ).scalars().all()
                superseded_by_mem: Dict[UUID, List[UUID]] = {}
                all_superseded_jobs: List[UUID] = []
                for e_item in export_items:
                    e_item.is_superseded = True
                    job = session.get(ExportJob, e_item.export_job_id)
                    if job is not None and job.status != "SUPERSEDED":
                        job.status = "SUPERSEDED"
                    superseded_by_mem.setdefault(e_item.canonical_membership_id, []).append(e_item.export_job_id)
                    all_superseded_jobs.append(e_item.export_job_id)
                superseded_job_ids = list(dict.fromkeys(all_superseded_jobs))
                session.flush()

                manifest_rows: List[ChangedMappingManifest] = []
                for rid, old_mem, _ in resolved_items:
                    targets = list(dict.fromkeys(superseded_by_mem.get(old_mem.id, []))) or [None]
                    n_mem = new_mem_by_rec.get(rid)
                    for job_id in targets:
                        manifest = ChangedMappingManifest(
                            source_record_id=rid,
                            old_canonical_entity_id=src_entity_id,
                            new_canonical_entity_id=new_entity_id,
                            old_membership_id=old_mem.id,
                            new_membership_id=n_mem.id if n_mem else None,
                            review_decision_id=dec_id,
                            affected_export_job_id=job_id,
                            change_type=change_type,
                            reason=cmd.reason.strip(),
                        )
                        session.add(manifest)
                        manifest_rows.append(manifest)
                session.flush()
                manifest_ids = [
                    str(row.id) for row in sorted(manifest_rows, key=lambda row: (row.created_at, row.id))
                ]

                # Persist the replay response and the executed proposal in the same savepoint.
                audit = self._append_audit_event(
                    session,
                    event_type=f"TEMPORAL_REVERSAL_BATCH_{change_type}",
                    actor_id=actor_id,
                    actor_username=actor.username,
                    target_entity_type="CanonicalEntity",
                    target_entity_id=str(src_entity_id),
                    action=self._ACTION_MAP[change_type],
                    details_payload={
                        "request": batch_request,
                        "source_canonical_entity_id": str(src_entity_id),
                        "old_canonical_entity_status": src_entity.status,
                        "new_canonical_entity_id": str(new_entity_id) if new_entity_id else None,
                        "new_canonical_code": new_canonical_code,
                        "source_record_ids": [str(r) for r, _, _ in resolved_items],
                        "closed_membership_ids": closed_membership_ids,
                        "created_membership_ids": created_membership_ids,
                        "manifest_ids": manifest_ids,
                        "review_decision_id": str(dec_id),
                        "effective_at": batch_effective_at.isoformat(),
                        "invalidated_canonical_field_ids": invalidated_field_ids,
                        "created_constraint_ids": created_constraint_ids,
                        "superseded_export_job_ids": [str(jid) for jid in superseded_job_ids],
                    },
                )
                proposal.status = "EXECUTED"
                proposal.executed_at = batch_effective_at
                proposal.updated_at = datetime.now(timezone.utc)
                self._append_audit_event(
                    session,
                    event_type="W08_CORRECTION_ACTIVATED",
                    actor_id=actor_id,
                    actor_username=actor.username,
                    target_entity_type="correction_proposals",
                    target_entity_id=str(proposal.id),
                    action=change_type,
                    details_payload={
                        "review_decision_id": str(dec_id),
                        "activation_pin_fp": cmd.activation_pin_fingerprint,
                        "batch_effective_at": batch_effective_at.isoformat(),
                        "new_canonical_entity_id": str(new_entity_id) if new_entity_id else None,
                    },
                )

                return BatchTemporalCorrectionResult(
                    source_canonical_entity_id=str(src_entity_id),
                    change_type=change_type,
                    old_canonical_entity_status=src_entity.status,
                    new_canonical_entity_id=str(new_entity_id) if new_entity_id else None,
                    new_canonical_code=new_canonical_code,
                    batch_effective_at=batch_effective_at,
                    source_record_ids=[str(r) for r, _, _ in resolved_items],
                    closed_membership_ids=closed_membership_ids,
                    created_membership_ids=created_membership_ids,
                    manifest_ids=manifest_ids,
                    superseded_export_job_ids=[str(jid) for jid in superseded_job_ids],
                    invalidated_canonical_field_ids=invalidated_field_ids,
                    created_constraint_ids=created_constraint_ids,
                    audit_event_id=str(audit.id),
                    idempotent_replay=False,
                )
        except ReversalConflictError as exc:
            if exc.code == "CONCURRENT_ACTIVATION_BUSY":
                session.rollback()
            raise
        except OperationalError as exc:
            if is_retryable_lock_error(exc):
                session.rollback()
                raise ReversalConflictError(
                    "CONCURRENT_ACTIVATION_BUSY",
                    "Concurrent correction transaction locked affected records; retry shortly.",
                ) from exc
            raise ReversalConflictError("DB_LOCK_CONFLICT", str(exc)) from exc
        except IntegrityError as exc:
            raise ReversalConflictError("DB_INTEGRITY_CONFLICT", str(exc)) from exc

    def reverse_entity_relationship(
        self,
        session: Session,
        *,
        relationship_id: Union[UUID, str],
        change_type: str,
        reason: str,
        actor_user_id: Union[UUID, str],
        actor_username: str,
        review_decision_id: Optional[Union[UUID, str]] = None,
        effective_at: Optional[datetime] = None,
    ) -> RelationshipReversalResult:
        """Temporally hold, unlink (terminate), or supersede a typed EntityRelationship without physical delete."""
        chg = change_type.upper()
        if chg not in self.VALID_RELATIONSHIP_CHANGES:
            raise ReversalValidationError(
                "INVALID_RELATIONSHIP_CHANGE_TYPE",
                f"Unsupported relationship change_type '{change_type}'. Allowed: {sorted(self.VALID_RELATIONSHIP_CHANGES)}.",
            )
        if not reason or not reason.strip():
            raise ReversalValidationError("REASON_REQUIRED", "Relationship reversal reason is mandatory.")
        if chg != "HOLD" and review_decision_id is None:
            raise ReversalValidationError(
                "DECISION_REQUIRED",
                f"Approved ReviewDecision is mandatory for relationship change_type='{chg}'.",
            )

        rel_id = self._to_uuid(relationship_id)
        actor_id = self._to_uuid(actor_user_id)
        dec_id = self._to_uuid(review_decision_id) if review_decision_id is not None else None
        eff_utc = self._ensure_utc(effective_at)
        target_status = "HELD" if chg == "HOLD" else ("TERMINATED" if chg == "UNLINK" else "SUPERSEDED")

        try:
            with session.begin_nested():
                if session.get_bind().dialect.name == "sqlite":
                    reserve_sqlite_writer(session)

                decision = self._validate_approved_decision(session, dec_id) if dec_id is not None else None
                rel = session.get(EntityRelationship, rel_id)
                if rel is None:
                    raise ReversalNotFoundError(
                        "RELATIONSHIP_NOT_FOUND",
                        f"EntityRelationship '{rel_id}' not found.",
                    )

                involved_recs: List[SourceRecord] = []
                for srid in (rel.from_source_record_id, rel.to_source_record_id):
                    if srid is not None:
                        srec = session.get(SourceRecord, srid)
                        if srec is not None:
                            involved_recs.append(srec)
                can_ids = [cid for cid in (rel.from_canonical_id, rel.to_canonical_id) if cid is not None]
                involved_recs.extend(self._load_cluster_member_records(session, can_ids))

                req_perms = EMERGENCY_HOLD_PERMISSIONS if chg == "HOLD" else CANONICAL_WRITE_PERMISSIONS
                self._verify_actor_and_scopes(
                    session,
                    actor_id=actor_id,
                    required_permissions=req_perms,
                    decision=decision,
                    involved_records={r.id: r for r in involved_recs}.values(),
                )

                binding = {
                    "relationship_id": str(rel.id),
                    "effective_at": eff_utc.isoformat() if effective_at else None,
                    **{key: str(getattr(rel, key)) if getattr(rel, key) else None
                       for key in ("from_source_record_id", "to_source_record_id",
                                   "from_canonical_id", "to_canonical_id")},
                }
                request = dict(binding, actor=str(actor_id), reason=reason.strip(),
                               decision=str(dec_id) if dec_id else None)
                if rel.status == target_status and rel.valid_to is not None:
                    self._check_replay(session, f"RELATIONSHIP_REVERSAL_{chg}", rel.id, request)
                    return RelationshipReversalResult(
                        relationship_id=str(rel.id),
                        change_type=chg,
                        new_status=rel.status,
                        valid_to=self._ensure_utc(rel.valid_to),
                        audit_event_id=None,
                        idempotent_replay=True,
                    )

                if decision is not None:
                    # CandidatePair enforces same-pool endpoints in DB, whereas typed relationships (e.g. CONTACT->ACCOUNT)
                    # span pools; bind via from_source_record_id when present (exact snapshot["correction"] still verified).
                    if rel.from_source_record_id is not None and rel.to_source_record_id is not None:
                        from_rec = session.get(SourceRecord, rel.from_source_record_id)
                        to_rec = session.get(SourceRecord, rel.to_source_record_id)
                        if from_rec is not None and to_rec is not None and from_rec.entity_type != to_rec.entity_type:
                            endpoints = {rel.from_source_record_id}
                        else:
                            endpoints = {record.id for record in involved_recs}
                    elif rel.from_source_record_id is not None:
                        endpoints = {rel.from_source_record_id}
                    else:
                        endpoints = {record.id for record in involved_recs}
                    self._check_binding(session, decision, chg, rel.review_decision_id, endpoints, binding)

                rel_valid_from = self._ensure_utc(rel.valid_from)
                if eff_utc <= rel_valid_from:
                    raise ReversalValidationError(
                        "INVALID_TEMPORAL_BOUNDARY",
                        f"effective_at ({eff_utc.isoformat()}) must be strictly after "
                        f"relationship valid_from ({rel_valid_from.isoformat()}).",
                    )

                rel.status = target_status
                rel.valid_to = eff_utc
                if dec_id is not None:
                    rel.review_decision_id = dec_id
                session.flush()

                # Propagate contact-account relationship reversal to dependent contact/ALL exports & manifests
                contact_mems: List[CanonicalMembership] = []
                if rel.from_source_record_id is not None:
                    c_preds = [
                        CanonicalMembership.source_record_id == rel.from_source_record_id,
                        or_(
                            CanonicalMembership.valid_to.is_(None),
                            exists(
                                select(ExportManifestItem.id).where(
                                    ExportManifestItem.canonical_membership_id == CanonicalMembership.id
                                )
                            ),
                        ),
                    ]
                    if rel.from_canonical_id is not None:
                        c_preds.append(CanonicalMembership.canonical_entity_id == rel.from_canonical_id)
                    contact_mems = list(
                        session.execute(
                            select(CanonicalMembership)
                            .where(and_(*c_preds))
                            .order_by(CanonicalMembership.valid_from.desc(), CanonicalMembership.id.asc())
                        ).scalars().all()
                    )
                elif rel.from_canonical_id is not None:
                    contact_mems = list(
                        session.execute(
                            select(CanonicalMembership)
                            .where(
                                and_(
                                    CanonicalMembership.canonical_entity_id == rel.from_canonical_id,
                                    or_(
                                        CanonicalMembership.valid_to.is_(None),
                                        exists(
                                            select(ExportManifestItem.id).where(
                                                ExportManifestItem.canonical_membership_id == CanonicalMembership.id
                                            )
                                        ),
                                    ),
                                )
                            )
                            .order_by(CanonicalMembership.valid_from.desc(), CanonicalMembership.id.asc())
                        ).scalars().all()
                    )

                superseded_job_ids: List[UUID] = []
                if contact_mems:
                    mem_ids = [cm.id for cm in contact_mems]
                    exp_rows = session.execute(
                        select(ExportManifestItem, ExportJob)
                        .join(ExportJob, ExportJob.id == ExportManifestItem.export_job_id)
                        .where(ExportManifestItem.canonical_membership_id.in_(mem_ids))
                    ).all()
                    mem_affected_jobs: Dict[UUID, List[UUID]] = {}
                    for item, job in exp_rows:
                        fc = job.filter_criteria if isinstance(job.filter_criteria, dict) else {}
                        pool = str(fc.get("entity_pool", "ALL")).upper()
                        artifacts = fc.get("artifacts") if isinstance(fc.get("artifacts"), list) else []
                        has_contact_csv = any(
                            isinstance(a, dict) and a.get("file_name") == "contact_account_mapping.csv"
                            for a in artifacts
                        )
                        if pool not in {"CONTACT", "ALL"} and not has_contact_csv:
                            continue
                        item.is_superseded = True
                        if job.status != "SUPERSEDED":
                            job.status = "SUPERSEDED"
                        superseded_job_ids.append(job.id)
                        mem_affected_jobs.setdefault(item.canonical_membership_id, []).append(job.id)
                    session.flush()

                    for cm in contact_mems:
                        target_jobs: List[Optional[UUID]] = (
                            list(dict.fromkeys(mem_affected_jobs.get(cm.id, []))) or [None]
                        )
                        for job_id in target_jobs:
                            session.add(
                                ChangedMappingManifest(
                                    source_record_id=cm.source_record_id,
                                    old_canonical_entity_id=cm.canonical_entity_id,
                                    new_canonical_entity_id=cm.canonical_entity_id,
                                    old_membership_id=cm.id,
                                    new_membership_id=cm.id if cm.valid_to is None else None,
                                    review_decision_id=dec_id,
                                    affected_export_job_id=job_id,
                                    change_type=chg,
                                    reason=reason.strip(),
                                )
                            )
                    session.flush()

                audit = self._append_audit_event(
                    session,
                    event_type=f"RELATIONSHIP_REVERSAL_{chg}",
                    actor_id=actor_id,
                    actor_username=actor_username,
                    target_entity_type="EntityRelationship",
                    target_entity_id=str(rel.id),
                    action=chg,
                    details_payload={
                        "request": request,
                        "relationship_id": str(rel.id),
                        "relationship_type": rel.relationship_type,
                        "from_canonical_id": str(rel.from_canonical_id) if rel.from_canonical_id else None,
                        "to_canonical_id": str(rel.to_canonical_id) if rel.to_canonical_id else None,
                        "new_status": target_status,
                        "review_decision_id": str(dec_id) if dec_id else None,
                        "reason": reason.strip(),
                        "effective_at": eff_utc.isoformat(),
                        "superseded_export_job_ids": [str(j) for j in dict.fromkeys(superseded_job_ids)],
                    },
                )
                return RelationshipReversalResult(
                    relationship_id=str(rel.id),
                    change_type=chg,
                    new_status=target_status,
                    valid_to=eff_utc,
                    audit_event_id=str(audit.id),
                    idempotent_replay=False,
                )
        except ReversalPersistenceError:
            raise
        except (IntegrityError, OperationalError) as exc:
            raise ReversalConflictError("DB_RELATIONSHIP_CONFLICT", str(exc)) from exc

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
        if not retirement_reason or not retirement_reason.strip():
            raise ReversalValidationError("REASON_REQUIRED", "retirement_reason is mandatory.")

        try:
            with session.begin_nested():
                self._acquire_locks(session, (), [src_id, tgt_id])
                src = session.get(CanonicalEntity, src_id)
                tgt = session.get(CanonicalEntity, tgt_id)
                if src is None:
                    raise ReversalNotFoundError("SOURCE_CANONICAL_NOT_FOUND", f"CanonicalEntity '{src_id}' not found.")
                if tgt is None:
                    raise ReversalNotFoundError("TARGET_CANONICAL_NOT_FOUND", f"CanonicalEntity '{tgt_id}' not found.")
                if src.entity_type != tgt.entity_type:
                    raise ReversalValidationError("ENTITY_POOL_MISMATCH", "Cannot redirect across ACCOUNT/CONTACT pools.")

                cluster_records = self._load_cluster_member_records(session, [src_id, tgt_id])
                self._verify_actor_and_scopes(
                    session,
                    actor_id=actor_id,
                    required_permissions=CANONICAL_WRITE_PERMISSIONS,
                    involved_records={r.id: r for r in cluster_records}.values(),
                )

                active_on_src = session.execute(
                    select(CanonicalMembership.id).where(
                        and_(
                            CanonicalMembership.canonical_entity_id == src_id,
                            CanonicalMembership.status == MembershipStatus.USABLE.value,
                            CanonicalMembership.valid_to.is_(None),
                        )
                    ).limit(1)
                ).scalar_one_or_none()
                if active_on_src is not None:
                    raise ReversalConflictError(
                        "SOURCE_CANONICAL_HAS_ACTIVE_MEMBERS",
                        f"Cannot retire/redirect CanonicalEntity '{src_id}' while active USABLE membership "
                        f"'{active_on_src}' remains open; split/supersede memberships first.",
                    )

                # Traverse redirect chain to prevent multi-hop cycles (also enforced by 0016 DB trigger)
                visited = {src_id}
                curr: Optional[CanonicalEntity] = tgt
                while curr is not None:
                    if curr.id in visited:
                        raise ReversalConflictError(
                            "CANONICAL_REDIRECT_CYCLE",
                            f"Redirect {src_id} -> {tgt_id} creates a cycle.",
                        )
                    visited.add(curr.id)
                    if curr.redirect_to_canonical_id is None:
                        break
                    curr = session.get(CanonicalEntity, curr.redirect_to_canonical_id)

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
        *,
        usable_only: bool = True,
    ) -> HistoricalSnapshot:
        """Point-in-time historical query returning the membership active at `as_of`.

        When `usable_only=True` (default per Annex C Page 21), retracted intervals and
        open-ended HELD intervals are excluded from identity resolution while closed
        historical intervals [valid_from, valid_to) remain queryable for timestamps
        strictly prior to their hold/supersede cutoff.
        """
        rec_id = self._to_uuid(source_record_id)
        as_of_utc = self._ensure_utc(as_of)

        predicates = [
            CanonicalMembership.source_record_id == rec_id,
            CanonicalMembership.valid_from <= as_of_utc,
            or_(
                CanonicalMembership.valid_to.is_(None),
                CanonicalMembership.valid_to > as_of_utc,
            ),
        ]
        if usable_only:
            predicates.append(CanonicalMembership.status != MembershipStatus.RETRACTED.value)
            predicates.append(
                not_(
                    and_(
                        CanonicalMembership.status == MembershipStatus.HELD.value,
                        CanonicalMembership.valid_to.is_(None),
                    )
                )
            )

        row = session.execute(
            select(CanonicalMembership, CanonicalEntity.canonical_code)
            .join(CanonicalEntity, CanonicalEntity.id == CanonicalMembership.canonical_entity_id)
            .where(and_(*predicates))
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
        """Retrieve complete membership, canonical field, relationship, manifest, and audit history for Backend/QA."""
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

        relationships = session.execute(
            select(EntityRelationship)
            .where(
                or_(
                    EntityRelationship.from_canonical_id == ent_id,
                    EntityRelationship.to_canonical_id == ent_id,
                )
            )
            .order_by(EntityRelationship.valid_from, EntityRelationship.created_at)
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
        rel_ids = {str(r.id) for r in relationships}
        target_ids = mem_ids | rel_ids | {str(ent_id)}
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
            "entity_relationships": [
                {
                    "id": str(r.id),
                    "relationship_type": r.relationship_type,
                    "from_canonical_id": str(r.from_canonical_id) if r.from_canonical_id else None,
                    "to_canonical_id": str(r.to_canonical_id) if r.to_canonical_id else None,
                    "status": r.status,
                    "valid_from": r.valid_from.isoformat(),
                    "valid_to": r.valid_to.isoformat() if r.valid_to else None,
                    "review_decision_id": str(r.review_decision_id) if r.review_decision_id else None,
                }
                for r in relationships
            ],
            "changed_mapping_manifests": [
                {
                    "id": str(cm.id),
                    "change_type": cm.change_type,
                    "source_record_id": str(cm.source_record_id),
                    "old_canonical_entity_id": str(cm.old_canonical_entity_id),
                    "new_canonical_entity_id": str(cm.new_canonical_entity_id) if cm.new_canonical_entity_id else None,
                    "review_decision_id": str(cm.review_decision_id) if cm.review_decision_id else None,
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

    # -----------------------------------------------------------------------
    # W09 Operational Identity Lookup & Temporal Crosswalk (Reuse Interface)
    # -----------------------------------------------------------------------

    @staticmethod
    def _record_permitted_for_scopes(
        rec: SourceRecord,
        active_scopes: Sequence[UserAccessScope],
        allow_unscoped_default: bool,
    ) -> bool:
        label = (rec.access_label or "").strip()
        if active_scopes:
            return any(
                (sc.source_system_id is None or sc.source_system_id == rec.source_system_id)
                and (sc.entity_type is None or sc.entity_type == rec.entity_type)
                and (sc.access_label is None or sc.access_label == label)
                for sc in active_scopes
            )
        return bool(allow_unscoped_default and label in DEFAULT_UNSCOPED_ACCESS_LABELS)

    def _load_all_linked_records_for_entities(
        self,
        session: Session,
        canonical_entity_ids: Sequence[UUID],
    ) -> Dict[UUID, List[SourceRecord]]:
        if not canonical_entity_ids:
            return {}
        rows = session.execute(
            select(CanonicalMembership.canonical_entity_id, SourceRecord)
            .join(SourceRecord, SourceRecord.id == CanonicalMembership.source_record_id)
            .where(CanonicalMembership.canonical_entity_id.in_(list(set(canonical_entity_ids))))
        ).all()
        grouped: Dict[UUID, Dict[UUID, SourceRecord]] = {}
        for cid, srec in rows:
            grouped.setdefault(cid, {})[srec.id] = srec
        return {cid: list(rec_map.values()) for cid, rec_map in grouped.items()}

    def _resolve_current_versions_map(
        self,
        session: Session,
        record_ids: Sequence[UUID],
    ) -> Dict[UUID, SourceRecordVersion]:
        if not record_ids:
            return {}
        versions = session.execute(
            select(SourceRecordVersion)
            .where(SourceRecordVersion.source_record_id.in_(list(set(record_ids))))
            .order_by(
                SourceRecordVersion.is_current.desc(),
                SourceRecordVersion.version_number.desc(),
            )
        ).scalars().all()
        current_map: Dict[UUID, SourceRecordVersion] = {}
        for ver in versions:
            if ver.source_record_id not in current_map:
                current_map[ver.source_record_id] = ver
        return current_map

    def resolve_usable_identity(
        self,
        session: Session,
        *,
        source_record_id: Optional[Union[UUID, str]] = None,
        source_system_code: Optional[str] = None,
        entity_type: Optional[str] = None,
        source_key: Optional[str] = None,
        canonical_entity_id: Optional[Union[UUID, str]] = None,
        canonical_code: Optional[str] = None,
        as_of: Optional[datetime] = None,
        actor_user_id: Optional[Union[UUID, str]] = None,
        allow_unscoped_default: bool = True,
    ) -> UsableIdentityLookupResult:
        """Operational Identity Lookup for Backend W09 enforcing HELD & stale exclusion.

        Guarantees (RFP REV 05, REV 06, SEC 01–03, Annex A/B/C):
        - Current lookup (`as_of=None`): NEVER treats open `HELD` memberships, stale
          memberships (`source_record_version_id != current SourceRecordVersion.id`),
          non-ACTIVE SourceRecords, or retired/split CanonicalEntities as valid usable mappings.
        - Historical lookup (`as_of=<datetime>`): Evaluates half-open `[valid_from, valid_to)`
          while excluding `RETRACTED` intervals and open-ended `HELD` intervals.
        - Canonical lookup (`canonical_entity_id` / `canonical_code`): Reports retired/redirect
          lifecycle state (`RETIRED_REDIRECT` / `RETIRED_TERMINAL`) explicitly without silently
          auto-following redirects or treating emptied/stale entities as usable.
        """
        has_src_id = source_record_id is not None
        has_tuple = any(v is not None and str(v).strip() != "" for v in (source_system_code, entity_type, source_key))
        has_can_id = canonical_entity_id is not None
        has_can_code = canonical_code is not None and canonical_code.strip() != ""

        modes_selected = sum(bool(x) for x in (has_src_id, has_tuple, has_can_id, has_can_code))
        if modes_selected != 1:
            raise ReversalValidationError(
                "AMBIGUOUS_LOOKUP_SELECTOR",
                "Provide exactly one selector: source_record_id, (source_system_code, entity_type, source_key), "
                "canonical_entity_id, or canonical_code.",
            )

        as_of_utc = self._ensure_utc(as_of) if as_of is not None else None
        actor_uuid = self._to_uuid(actor_user_id) if actor_user_id is not None else None

        # --- Branch 1: Canonical Entity Lookup (by ID or canonical_code) ---
        if has_can_id or has_can_code:
            if has_can_id:
                lookup_mode = "BY_CANONICAL_ID"
                ent = session.get(CanonicalEntity, self._to_uuid(canonical_entity_id))
            else:
                lookup_mode = "BY_CANONICAL_CODE"
                ent = session.execute(
                    select(CanonicalEntity).where(CanonicalEntity.canonical_code == canonical_code.strip())
                ).scalar_one_or_none()

            if ent is None:
                raise ReversalNotFoundError("CANONICAL_NOT_FOUND", "CanonicalEntity not found for lookup selector.")

            linked_map = self._load_all_linked_records_for_entities(session, [ent.id])
            involved = list(linked_map.get(ent.id, []))
            if ent.redirect_to_canonical_id is not None:
                tgt_linked = self._load_all_linked_records_for_entities(session, [ent.redirect_to_canonical_id])
                involved.extend(tgt_linked.get(ent.redirect_to_canonical_id, []))

            if actor_uuid is not None:
                self._verify_actor_and_scopes(
                    session,
                    actor_id=actor_uuid,
                    required_permissions=READ_LOOKUP_PERMISSIONS,
                    involved_records={r.id: r for r in involved}.values(),
                    allow_unscoped_default=allow_unscoped_default,
                )
            else:
                for rec in involved:
                    if not self._record_permitted_for_scopes(rec, (), allow_unscoped_default):
                        raise ReversalAuthorizationError(
                            "RESTRICTED_ACCESS_LABEL",
                            f"CanonicalEntity '{ent.id}' references restricted record '{rec.id}' (SEC 03).",
                        )

            redirect_code: Optional[str] = None
            if ent.redirect_to_canonical_id is not None:
                tgt = session.get(CanonicalEntity, ent.redirect_to_canonical_id)
                redirect_code = tgt.canonical_code if tgt is not None else None

            mems = session.execute(
                select(CanonicalMembership)
                .where(CanonicalMembership.canonical_entity_id == ent.id)
                .order_by(CanonicalMembership.valid_from.asc(), CanonicalMembership.id.asc())
            ).scalars().all()
            rec_ids = [m.source_record_id for m in mems]
            recs = {
                r.id: r
                for r in (
                    session.execute(select(SourceRecord).where(SourceRecord.id.in_(rec_ids))).scalars().all()
                    if rec_ids
                    else []
                )
            }
            cur_vers = self._resolve_current_versions_map(session, rec_ids)

            if as_of_utc is not None:
                hist_mems = [
                    m
                    for m in mems
                    if self._ensure_utc(m.valid_from) <= as_of_utc
                    and (m.valid_to is None or self._ensure_utc(m.valid_to) > as_of_utc)
                    and m.status != MembershipStatus.RETRACTED.value
                    and not (m.status == MembershipStatus.HELD.value and m.valid_to is None)
                ]
                usable_cnt = len(hist_mems)
                res_state = "HISTORICAL_USABLE" if usable_cnt > 0 else (
                    "RETIRED_REDIRECT"
                    if ent.redirect_to_canonical_id is not None
                    else ("RETIRED_TERMINAL" if ent.status != CanonicalStatus.ACTIVE.value else "UNMAPPED")
                )
                return UsableIdentityLookupResult(
                    lookup_mode=lookup_mode,
                    as_of=as_of_utc,
                    resolution_state=res_state,
                    is_usable=usable_cnt > 0,
                    is_held=False,
                    is_stale=False,
                    entity_type=ent.entity_type,
                    canonical_entity_id=str(ent.id),
                    canonical_code=ent.canonical_code,
                    canonical_status=ent.status,
                    redirect_to_canonical_id=str(ent.redirect_to_canonical_id) if ent.redirect_to_canonical_id else None,
                    redirect_to_canonical_code=redirect_code,
                    retired_at=ent.retired_at,
                    retirement_reason=ent.retirement_reason,
                    active_usable_member_count=usable_cnt,
                )

            if ent.status != CanonicalStatus.ACTIVE.value:
                res_state = "RETIRED_REDIRECT" if ent.redirect_to_canonical_id is not None else "RETIRED_TERMINAL"
                return UsableIdentityLookupResult(
                    lookup_mode=lookup_mode,
                    as_of=None,
                    resolution_state=res_state,
                    is_usable=False,
                    is_held=False,
                    is_stale=False,
                    entity_type=ent.entity_type,
                    canonical_entity_id=str(ent.id),
                    canonical_code=ent.canonical_code,
                    canonical_status=ent.status,
                    redirect_to_canonical_id=str(ent.redirect_to_canonical_id) if ent.redirect_to_canonical_id else None,
                    redirect_to_canonical_code=redirect_code,
                    retired_at=ent.retired_at,
                    retirement_reason=ent.retirement_reason,
                    active_usable_member_count=0,
                )

            open_usable = [
                m for m in mems if m.status == MembershipStatus.USABLE.value and m.valid_to is None
            ]
            # Latest membership per source_record_id on this entity to detect terminal HELD state
            latest_mem_by_rec: Dict[UUID, CanonicalMembership] = {}
            for m in mems:
                latest_mem_by_rec[m.source_record_id] = m
            held_members = [
                m
                for m in latest_mem_by_rec.values()
                if m.status == MembershipStatus.HELD.value
            ]
            fresh_usable = []
            has_stale_member = False
            for m in open_usable:
                srec = recs.get(m.source_record_id)
                cver = cur_vers.get(m.source_record_id)
                if (
                    srec is None
                    or srec.status != "ACTIVE"
                    or (cver is not None and m.source_record_version_id != cver.id)
                ):
                    has_stale_member = True
                else:
                    fresh_usable.append(m)

            if fresh_usable:
                return UsableIdentityLookupResult(
                    lookup_mode=lookup_mode,
                    as_of=None,
                    resolution_state="USABLE_ACTIVE",
                    is_usable=True,
                    is_held=False,
                    is_stale=has_stale_member,
                    entity_type=ent.entity_type,
                    canonical_entity_id=str(ent.id),
                    canonical_code=ent.canonical_code,
                    canonical_status=ent.status,
                    active_usable_member_count=len(fresh_usable),
                )
            if has_stale_member:
                return UsableIdentityLookupResult(
                    lookup_mode=lookup_mode,
                    as_of=None,
                    resolution_state="STALE_EXCLUDED",
                    is_usable=False,
                    is_held=bool(held_members),
                    is_stale=True,
                    entity_type=ent.entity_type,
                    canonical_entity_id=str(ent.id),
                    canonical_code=ent.canonical_code,
                    canonical_status=ent.status,
                    active_usable_member_count=0,
                )
            if held_members:
                return UsableIdentityLookupResult(
                    lookup_mode=lookup_mode,
                    as_of=None,
                    resolution_state="HELD_EXCLUDED",
                    is_usable=False,
                    is_held=True,
                    is_stale=False,
                    entity_type=ent.entity_type,
                    canonical_entity_id=str(ent.id),
                    canonical_code=ent.canonical_code,
                    canonical_status=ent.status,
                    active_usable_member_count=0,
                )
            return UsableIdentityLookupResult(
                lookup_mode=lookup_mode,
                as_of=None,
                resolution_state="HISTORICAL_ONLY" if mems else "UNMAPPED",
                is_usable=False,
                is_held=False,
                is_stale=False,
                entity_type=ent.entity_type,
                canonical_entity_id=str(ent.id),
                canonical_code=ent.canonical_code,
                canonical_status=ent.status,
                active_usable_member_count=0,
            )

        # --- Branch 2: Source Record Lookup (by ID or (source_system_code, entity_type, source_key)) ---
        if has_src_id:
            lookup_mode = "BY_SOURCE_RECORD_ID"
            src_row = session.execute(
                select(SourceRecord, SourceSystem)
                .join(SourceSystem, SourceSystem.id == SourceRecord.source_system_id)
                .where(SourceRecord.id == self._to_uuid(source_record_id))
            ).first()
        else:
            clean_sys = (source_system_code or "").strip()
            clean_pool = (entity_type or "").strip().upper()
            clean_key = (source_key or "").strip()
            if not (clean_sys and clean_pool and clean_key):
                raise ReversalValidationError(
                    "INCOMPLETE_SOURCE_TUPLE",
                    "Source tuple lookup requires non-empty source_system_code, entity_type, and source_key.",
                )
            if clean_pool not in {"ACCOUNT", "CONTACT"}:
                raise ReversalValidationError("INVALID_ENTITY_TYPE", "entity_type must be ACCOUNT or CONTACT.")
            lookup_mode = "BY_SOURCE_TUPLE"
            src_row = session.execute(
                select(SourceRecord, SourceSystem)
                .join(SourceSystem, SourceSystem.id == SourceRecord.source_system_id)
                .where(
                    and_(
                        SourceSystem.source_code == clean_sys,
                        SourceRecord.entity_type == clean_pool,
                        SourceRecord.source_key == clean_key,
                    )
                )
            ).first()

        if src_row is None:
            raise ReversalNotFoundError("SOURCE_RECORD_NOT_FOUND", "SourceRecord not found for lookup selector.")
        src_rec, src_sys = src_row

        all_mems = session.execute(
            select(CanonicalMembership, CanonicalEntity)
            .join(CanonicalEntity, CanonicalEntity.id == CanonicalMembership.canonical_entity_id)
            .where(CanonicalMembership.source_record_id == src_rec.id)
            .order_by(CanonicalMembership.valid_from.desc(), CanonicalMembership.created_at.desc())
        ).all()

        linked_entity_ids = [ce.id for _, ce in all_mems]
        peer_map = self._load_all_linked_records_for_entities(session, linked_entity_ids)
        involved_records: Dict[UUID, SourceRecord] = {src_rec.id: src_rec}
        for peer_list in peer_map.values():
            for pr in peer_list:
                involved_records[pr.id] = pr

        if actor_uuid is not None:
            self._verify_actor_and_scopes(
                session,
                actor_id=actor_uuid,
                required_permissions=READ_LOOKUP_PERMISSIONS,
                involved_records=involved_records.values(),
                allow_unscoped_default=allow_unscoped_default,
            )
        else:
            for rec in involved_records.values():
                if not self._record_permitted_for_scopes(rec, (), allow_unscoped_default):
                    raise ReversalAuthorizationError(
                        "RESTRICTED_ACCESS_LABEL",
                        f"Lookup touches restricted record '{rec.id}' (access_label='{rec.access_label}') (SEC 03).",
                    )

        cur_ver = self._resolve_current_versions_map(session, [src_rec.id]).get(src_rec.id)
        cur_ver_id_str = str(cur_ver.id) if cur_ver is not None else None

        # Point-in-time historical mode (`as_of` provided)
        if as_of_utc is not None:
            matching_at_ts = [
                (m, ce)
                for m, ce in all_mems
                if self._ensure_utc(m.valid_from) <= as_of_utc
                and (m.valid_to is None or self._ensure_utc(m.valid_to) > as_of_utc)
            ]
            open_held_at_ts = [
                (m, ce)
                for m, ce in matching_at_ts
                if m.status == MembershipStatus.HELD.value and m.valid_to is None
            ]
            usable_at_ts = [
                (m, ce)
                for m, ce in matching_at_ts
                if m.status != MembershipStatus.RETRACTED.value
                and not (m.status == MembershipStatus.HELD.value and m.valid_to is None)
            ]
            if usable_at_ts:
                mem, ce = usable_at_ts[0]
                redir_code: Optional[str] = None
                if ce.redirect_to_canonical_id is not None:
                    tgt_ce = session.get(CanonicalEntity, ce.redirect_to_canonical_id)
                    redir_code = tgt_ce.canonical_code if tgt_ce is not None else None
                return UsableIdentityLookupResult(
                    lookup_mode=lookup_mode,
                    as_of=as_of_utc,
                    resolution_state="HISTORICAL_USABLE",
                    is_usable=True,
                    is_held=False,
                    is_stale=False,
                    source_record_id=str(src_rec.id),
                    source_system_code=src_sys.source_code,
                    entity_type=src_rec.entity_type,
                    source_key=src_rec.source_key,
                    current_source_record_version_id=cur_ver_id_str,
                    membership_id=str(mem.id),
                    canonical_entity_id=str(ce.id),
                    canonical_code=ce.canonical_code,
                    canonical_status=ce.status,
                    pinned_source_record_version_id=str(mem.source_record_version_id) if mem.source_record_version_id else None,
                    review_decision_id=str(mem.review_decision_id) if mem.review_decision_id else None,
                    valid_from=mem.valid_from,
                    valid_to=mem.valid_to,
                    redirect_to_canonical_id=str(ce.redirect_to_canonical_id) if ce.redirect_to_canonical_id else None,
                    redirect_to_canonical_code=redir_code,
                    retired_at=ce.retired_at,
                    retirement_reason=ce.retirement_reason,
                )
            if open_held_at_ts:
                mem, _ = open_held_at_ts[0]
                return UsableIdentityLookupResult(
                    lookup_mode=lookup_mode,
                    as_of=as_of_utc,
                    resolution_state="HELD_EXCLUDED",
                    is_usable=False,
                    is_held=True,
                    is_stale=False,
                    source_record_id=str(src_rec.id),
                    source_system_code=src_sys.source_code,
                    entity_type=src_rec.entity_type,
                    source_key=src_rec.source_key,
                    current_source_record_version_id=cur_ver_id_str,
                    membership_id=str(mem.id),
                    pinned_source_record_version_id=str(mem.source_record_version_id) if mem.source_record_version_id else None,
                    valid_from=mem.valid_from,
                    valid_to=mem.valid_to,
                )
            return UsableIdentityLookupResult(
                lookup_mode=lookup_mode,
                as_of=as_of_utc,
                resolution_state="UNMAPPED",
                is_usable=False,
                is_held=False,
                is_stale=False,
                source_record_id=str(src_rec.id),
                source_system_code=src_sys.source_code,
                entity_type=src_rec.entity_type,
                source_key=src_rec.source_key,
                current_source_record_version_id=cur_ver_id_str,
            )

        # Current operational mode (`as_of is None`)
        open_usable_rows = [
            (m, ce) for m, ce in all_mems if m.status == MembershipStatus.USABLE.value and m.valid_to is None
        ]
        open_held_rows = [
            (m, ce) for m, ce in all_mems if m.status == MembershipStatus.HELD.value and m.valid_to is None
        ]
        latest_held_rows = (
            [all_mems[0]]
            if all_mems and all_mems[0][0].status == MembershipStatus.HELD.value
            else []
        )
        effective_held_rows = open_held_rows or latest_held_rows
        if len(open_usable_rows) > 1:
            raise ReversalConflictError(
                "MULTIPLE_ACTIVE_CANONICAL_MEMBERSHIPS",
                f"Integrity anomaly: SourceRecord '{src_rec.id}' has {len(open_usable_rows)} active USABLE memberships.",
            )

        if open_usable_rows:
            mem, ce = open_usable_rows[0]
            version_mismatch = cur_ver is not None and mem.source_record_version_id != cur_ver.id
            inactive_endpoint = src_rec.status != "ACTIVE" or ce.status != CanonicalStatus.ACTIVE.value
            if version_mismatch or inactive_endpoint:
                return UsableIdentityLookupResult(
                    lookup_mode=lookup_mode,
                    as_of=None,
                    resolution_state="STALE_EXCLUDED",
                    is_usable=False,
                    is_held=False,
                    is_stale=True,
                    source_record_id=str(src_rec.id),
                    source_system_code=src_sys.source_code,
                    entity_type=src_rec.entity_type,
                    source_key=src_rec.source_key,
                    current_source_record_version_id=cur_ver_id_str,
                    membership_id=str(mem.id),
                    canonical_entity_id=None,
                    canonical_code=None,
                    canonical_status=ce.status,
                    pinned_source_record_version_id=str(mem.source_record_version_id) if mem.source_record_version_id else None,
                    review_decision_id=str(mem.review_decision_id) if mem.review_decision_id else None,
                    valid_from=mem.valid_from,
                    valid_to=mem.valid_to,
                )
            return UsableIdentityLookupResult(
                lookup_mode=lookup_mode,
                as_of=None,
                resolution_state="USABLE_ACTIVE",
                is_usable=True,
                is_held=False,
                is_stale=False,
                source_record_id=str(src_rec.id),
                source_system_code=src_sys.source_code,
                entity_type=src_rec.entity_type,
                source_key=src_rec.source_key,
                current_source_record_version_id=cur_ver_id_str,
                membership_id=str(mem.id),
                canonical_entity_id=str(ce.id),
                canonical_code=ce.canonical_code,
                canonical_status=ce.status,
                pinned_source_record_version_id=str(mem.source_record_version_id) if mem.source_record_version_id else None,
                review_decision_id=str(mem.review_decision_id) if mem.review_decision_id else None,
                valid_from=mem.valid_from,
                valid_to=mem.valid_to,
                active_usable_member_count=1,
            )

        if effective_held_rows:
            mem, _ = effective_held_rows[0]
            return UsableIdentityLookupResult(
                lookup_mode=lookup_mode,
                as_of=None,
                resolution_state="HELD_EXCLUDED",
                is_usable=False,
                is_held=True,
                is_stale=False,
                source_record_id=str(src_rec.id),
                source_system_code=src_sys.source_code,
                entity_type=src_rec.entity_type,
                source_key=src_rec.source_key,
                current_source_record_version_id=cur_ver_id_str,
                membership_id=str(mem.id),
                canonical_entity_id=None,
                canonical_code=None,
                pinned_source_record_version_id=str(mem.source_record_version_id) if mem.source_record_version_id else None,
                review_decision_id=str(mem.review_decision_id) if mem.review_decision_id else None,
                valid_from=mem.valid_from,
                valid_to=mem.valid_to,
            )

        return UsableIdentityLookupResult(
            lookup_mode=lookup_mode,
            as_of=None,
            resolution_state="HISTORICAL_ONLY" if all_mems else "UNMAPPED",
            is_usable=False,
            is_held=False,
            is_stale=False,
            source_record_id=str(src_rec.id),
            source_system_code=src_sys.source_code,
            entity_type=src_rec.entity_type,
            source_key=src_rec.source_key,
            current_source_record_version_id=cur_ver_id_str,
        )

    def query_temporal_crosswalk(
        self,
        session: Session,
        *,
        entity_type: Optional[str] = None,
        source_system_code: Optional[str] = None,
        as_of: Optional[datetime] = None,
        actor_user_id: Optional[Union[UUID, str]] = None,
        allow_unscoped_default: bool = True,
        limit: int = 500,
        offset: int = 0,
    ) -> TemporalCrosswalkPage:
        """Batch Temporal Crosswalk query for current or point-in-time (`as_of`) resolution.

        Enforces:
        - Pool isolation (`ACCOUNT` vs `CONTACT`) and optional `source_system_code` filter.
        - SEC 01–03 authorized scope filtering (including combined-cluster `access_label` check
          so restricted records never appear in rows OR leak into `authorized_unresolved_count`).
        - Exclusion of `HELD` and `STALE` memberships from current crosswalks, and exclusion of
          `RETRACTED` / open `HELD` intervals from historical `as_of` crosswalks.
        """
        clean_pool = entity_type.strip().upper() if entity_type is not None and entity_type.strip() else None
        if clean_pool is not None and clean_pool not in {"ACCOUNT", "CONTACT"}:
            raise ReversalValidationError("INVALID_ENTITY_TYPE", "entity_type must be ACCOUNT or CONTACT.")
        clean_sys = source_system_code.strip() if source_system_code is not None and source_system_code.strip() else None
        if limit < 1 or offset < 0:
            raise ReversalValidationError("INVALID_PAGINATION", "limit must be >= 1 and offset >= 0.")

        as_of_utc = self._ensure_utc(as_of) if as_of is not None else None
        active_scopes: List[UserAccessScope] = []
        if actor_user_id is not None:
            actor_uuid = self._to_uuid(actor_user_id)
            self._verify_actor_and_scopes(
                session,
                actor_id=actor_uuid,
                required_permissions=READ_LOOKUP_PERMISSIONS,
                involved_records=(),
                allow_unscoped_default=allow_unscoped_default,
            )
            active_scopes = list(
                session.execute(
                    select(UserAccessScope).where(
                        and_(
                            UserAccessScope.user_id == actor_uuid,
                            UserAccessScope.is_active.is_(True),
                            UserAccessScope.revoked_at.is_(None),
                        )
                    )
                ).scalars().all()
            )

        rec_filters = []
        if clean_pool is not None:
            rec_filters.append(SourceRecord.entity_type == clean_pool)
        if clean_sys is not None:
            rec_filters.append(SourceSystem.source_code == clean_sys)

        src_query = (
            select(SourceRecord, SourceSystem.source_code)
            .join(SourceSystem, SourceSystem.id == SourceRecord.source_system_id)
            .order_by(SourceSystem.source_code.asc(), SourceRecord.source_key.asc(), SourceRecord.id.asc())
        )
        if rec_filters:
            src_query = src_query.where(and_(*rec_filters))

        candidate_rows = session.execute(src_query).all()
        authorized_records: List[tuple[SourceRecord, str]] = [
            (rec, scode)
            for rec, scode in candidate_rows
            if self._record_permitted_for_scopes(rec, active_scopes, allow_unscoped_default)
        ]

        if not authorized_records:
            return TemporalCrosswalkPage(
                as_of=as_of_utc,
                entity_type=clean_pool,
                source_system_code=clean_sys,
                total_usable_rows=0,
                authorized_unresolved_count=0,
                held_excluded_count=0,
                stale_excluded_count=0,
                limit=limit,
                offset=offset,
                rows=[],
            )

        auth_rec_ids = [rec.id for rec, _ in authorized_records]
        cur_ver_map = self._resolve_current_versions_map(session, auth_rec_ids)

        mem_predicates = [CanonicalMembership.source_record_id.in_(auth_rec_ids)]
        if as_of_utc is not None:
            mem_predicates.extend(
                [
                    CanonicalMembership.valid_from <= as_of_utc,
                    or_(
                        CanonicalMembership.valid_to.is_(None),
                        CanonicalMembership.valid_to > as_of_utc,
                    ),
                ]
            )
        else:
            mem_predicates.append(
                or_(
                    CanonicalMembership.valid_to.is_(None),
                    CanonicalMembership.status == MembershipStatus.HELD.value,
                )
            )

        mem_rows = session.execute(
            select(CanonicalMembership, CanonicalEntity)
            .join(CanonicalEntity, CanonicalEntity.id == CanonicalMembership.canonical_entity_id)
            .where(and_(*mem_predicates))
            .order_by(CanonicalMembership.valid_from.desc(), CanonicalMembership.created_at.desc())
        ).all()

        # Combined-cluster SEC 03 check: ensure every linked canonical entity has NO restricted peers
        candidate_entity_ids = list({ce.id for _, ce in mem_rows})
        entity_peers = self._load_all_linked_records_for_entities(session, candidate_entity_ids)
        permitted_entity_ids: Set[UUID] = {
            cid
            for cid, peers in entity_peers.items()
            if all(self._record_permitted_for_scopes(pr, active_scopes, allow_unscoped_default) for pr in peers)
        }

        mems_by_rec: Dict[UUID, List[tuple[CanonicalMembership, CanonicalEntity]]] = {}
        for mem, ce in mem_rows:
            mems_by_rec.setdefault(mem.source_record_id, []).append((mem, ce))

        usable_rows: List[TemporalCrosswalkRow] = []
        authorized_unresolved_count = 0
        held_excluded_count = 0
        stale_excluded_count = 0

        for rec, scode in authorized_records:
            cver = cur_ver_map.get(rec.id)
            cver_str = str(cver.id) if cver is not None else None
            rec_mems = mems_by_rec.get(rec.id, [])

            if as_of_utc is not None:
                at_ts = [
                    (m, ce)
                    for m, ce in rec_mems
                    if self._ensure_utc(m.valid_from) <= as_of_utc
                    and (m.valid_to is None or self._ensure_utc(m.valid_to) > as_of_utc)
                ]
                usable_at_ts = [
                    (m, ce)
                    for m, ce in at_ts
                    if m.status != MembershipStatus.RETRACTED.value
                    and not (m.status == MembershipStatus.HELD.value and m.valid_to is None)
                ]
                open_held_at_ts = [
                    (m, ce)
                    for m, ce in at_ts
                    if m.status == MembershipStatus.HELD.value and m.valid_to is None
                ]
                if usable_at_ts:
                    mem, ce = usable_at_ts[0]
                    if ce.id not in permitted_entity_ids:
                        # Out-of-scope combined cluster: exclude completely without leaking count
                        continue
                    usable_rows.append(
                        TemporalCrosswalkRow(
                            source_record_id=str(rec.id),
                            source_system_code=scode,
                            entity_type=rec.entity_type,
                            source_key=rec.source_key,
                            membership_id=str(mem.id),
                            canonical_entity_id=str(ce.id),
                            canonical_code=ce.canonical_code,
                            canonical_status=ce.status,
                            membership_status=mem.status,
                            pinned_source_record_version_id=str(mem.source_record_version_id) if mem.source_record_version_id else None,
                            current_source_record_version_id=cver_str,
                            review_decision_id=str(mem.review_decision_id) if mem.review_decision_id else None,
                            valid_from=mem.valid_from,
                            valid_to=mem.valid_to,
                        )
                    )
                else:
                    if open_held_at_ts:
                        held_excluded_count += 1
                    authorized_unresolved_count += 1
                continue

            # Current crosswalk mode (`as_of is None`)
            if rec.status != "ACTIVE":
                continue

            open_usable = [
                (m, ce) for m, ce in rec_mems if m.status == MembershipStatus.USABLE.value and m.valid_to is None
            ]
            open_or_latest_held = [
                (m, ce) for m, ce in rec_mems if m.status == MembershipStatus.HELD.value
            ]
            if open_usable:
                mem, ce = open_usable[0]
                if ce.id not in permitted_entity_ids:
                    continue
                is_stale = (cver is not None and mem.source_record_version_id != cver.id) or (
                    ce.status != CanonicalStatus.ACTIVE.value
                )
                if is_stale:
                    stale_excluded_count += 1
                    authorized_unresolved_count += 1
                else:
                    usable_rows.append(
                        TemporalCrosswalkRow(
                            source_record_id=str(rec.id),
                            source_system_code=scode,
                            entity_type=rec.entity_type,
                            source_key=rec.source_key,
                            membership_id=str(mem.id),
                            canonical_entity_id=str(ce.id),
                            canonical_code=ce.canonical_code,
                            canonical_status=ce.status,
                            membership_status=mem.status,
                            pinned_source_record_version_id=str(mem.source_record_version_id) if mem.source_record_version_id else None,
                            current_source_record_version_id=cver_str,
                            review_decision_id=str(mem.review_decision_id) if mem.review_decision_id else None,
                            valid_from=mem.valid_from,
                            valid_to=mem.valid_to,
                        )
                    )
            else:
                if open_or_latest_held:
                    held_excluded_count += 1
                authorized_unresolved_count += 1

        paged = usable_rows[offset : offset + limit]
        return TemporalCrosswalkPage(
            as_of=as_of_utc,
            entity_type=clean_pool,
            source_system_code=clean_sys,
            total_usable_rows=len(usable_rows),
            authorized_unresolved_count=authorized_unresolved_count,
            held_excluded_count=held_excluded_count,
            stale_excluded_count=stale_excluded_count,
            limit=limit,
            offset=offset,
            rows=paged,
        )
