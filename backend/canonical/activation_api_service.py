"""W07 Backend Safety Wrapper Service for Explicit Canonical Activation (Stage 3B.2).

Responsibilities:
1. Enforce strict DB RBAC (APPROVER/ADMINISTRATOR with role-bound CANONICAL_MERGE / CANONICAL_SPLIT),
   independent Maker-Checker actor checks (proposer cannot activate), and fail-closed access_label
   checks across all decision source records and any affected existing canonical entity members.
2. Enforce server-side ReviewDecision / ReviewTask / ApprovedSnapshot / Proposal lineage /
   SourceRecordVersion freshness / duplicate conflict blockers before delegating writes to
   the DB team's CanonicalActivationService.activate_from_decision.
3. Keep unsupported or ambiguous DB scenarios fail-closed (cluster activation, cross-entity
   DUPLICATE/MERGE without merge-redirect policy, non-ACTIVE canonical targets, DISTINCT split or
   DISTINCT lacking cross-run distinctness persistence) without altering DB files or triggers.
4. Provide verified idempotent REUSED semantics, atomic rollback on failure, and clean 409 mapping
   for concurrent IntegrityError conflicts.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Set, Tuple
from uuid import UUID

from sqlalchemy import and_, select
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from pydantic import ValidationError

from backend.api.canonical_schemas import (
    ActivatedCanonicalEntityView,
    CanonicalActivationRequest,
    CanonicalActivationResponse,
    W08CorrectionActivationRequest,
    W08CorrectionActivationResponse,
)
from backend.canonical.activation_service import ActivationResult, CanonicalActivationService
from backend.canonical.constants import CanonicalStatus, MembershipStatus
from backend.canonical.correction_service import (
    CorrectionAuthError,
    CorrectionConflictError,
    CorrectionNotFoundError,
    CorrectionRevokedError,
    CorrectionValidationError,
    W08CorrectionService,
)
from backend.canonical.registry_service import _entity_has_restricted_records, _is_access_label_permitted
from backend.canonical.snapshot_transactions import reserve_sqlite_writer
from backend.models.access_control import User, UserSecurityState
from backend.models.canonical import CanonicalEntity, CanonicalMembership
from backend.models.correction import CorrectionProposal
from backend.models.governance import AuditEvent
from backend.models.intake import SourceRecord, SourceRecordVersion
from backend.models.matching import CandidatePair, CandidatePairEvidence
from backend.models.review import (
    CandidateClusterMember,
    PairDecisionConstraint,
    ReviewDecision,
    ReviewTask,
)
from backend.review.evidence_snapshot import (
    ActorRevokedError,
    build_pair_evidence_snapshot,
    check_pair_duplicate_safety,
    evaluate_matching_version_freshness,
    verify_active_db_user,
    verify_active_db_user_with_security_state,
    verify_entity_full_access_scope,
)
from backend.review.security import verify_independent_approver
from backend.review.snapshots import approved_snapshot
from backend.review.task_transactions import lock_review_task


class ActivationRevokedError(PermissionError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class ActivationAuthError(PermissionError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class ActivationValidationError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class ActivationNotFoundError(LookupError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class ActivationConflictError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


_W07_ONLY_FIELDS = {"expected_task_id", "expected_candidate_version"}
_W08_ONLY_FIELDS = {
    "expected_proposal_id",
    "expected_active_membership_ids",
    "expected_source_record_version_ids",
    "persist_must_not_merge",
}


class CanonicalActivationApiService:
    """Backend HTTP safety wrapper orchestrating W07 Pair and W08 Correction activation."""

    def __init__(
        self,
        db_activation_service: Optional[CanonicalActivationService] = None,
        correction_service: Optional[W08CorrectionService] = None,
    ):
        self.db_activation_service = db_activation_service or CanonicalActivationService()
        self.correction_service = correction_service or W08CorrectionService()

    def resolve_and_activate_decision(
        self,
        session: Session,
        *,
        decision_id: UUID,
        caller_user_id: str,
        raw_body: Optional[Dict[str, Any]] = None,
    ) -> Union[CanonicalActivationResponse, W08CorrectionActivationResponse]:
        """Mutually exclusive W07 / W08 Activation Resolver.

        Security order:
        1. Immediate UserSecurityState revocation check -> 401 ACTOR_REVOKED.
        2. Coarse DB RBAC check before touching decision state -> 403.
        3. Minimal locked linkage lookup (ReviewDecision / ReviewTask / CorrectionProposal).
        4. Branch discrimination (W07 Pair vs W08 Correction) enforcing strict scope BEFORE state/replay/422.
        """
        body = raw_body if raw_body is not None else {}
        if not isinstance(body, dict):
            raise ActivationValidationError(
                "INVALID_ACTIVATION_PAYLOAD",
                "Activation request body must be a JSON object.",
            )

        try:
            u_uuid = UUID(str(caller_user_id))
            sec_state = session.get(UserSecurityState, u_uuid)
            if sec_state is not None and sec_state.revoked_at is not None:
                raise ActivationRevokedError(
                    "ACTOR_REVOKED",
                    "Actor user has been revoked via user_security_states (SEC 02).",
                )
        except ValueError:
            raise ActivationRevokedError("ACTOR_INACTIVE", "Invalid authenticated user identifier.")

        reserve_sqlite_writer(session)

        # Coarse RBAC gate before revealing 404 or decision state
        try:
            verify_active_db_user(
                session=session,
                user_id=caller_user_id,
                required_roles={"APPROVER", "ADMINISTRATOR"},
                required_permissions={"CANONICAL_MERGE", "CANONICAL_SPLIT"},
                enforce_configured_permissions=True,
            )
        except PermissionError as exc:
            raise ActivationAuthError("FORBIDDEN", str(exc)) from exc

        try:
            decision = session.execute(
                select(ReviewDecision)
                .where(ReviewDecision.id == decision_id)
                .with_for_update(nowait=True)
            ).scalar_one_or_none()
        except OperationalError as exc:
            if getattr(exc.orig, "pgcode", None) in ("55P03", "40P01", "40001"):
                raise ActivationConflictError(
                    "CONCURRENT_ACTIVATION_BUSY",
                    "Decision row is locked by another activation transaction; retry shortly.",
                ) from exc
            raise

        if decision is None:
            raise ActivationNotFoundError(
                "REVIEW_DECISION_NOT_FOUND",
                f"ReviewDecision '{decision_id}' was not found.",
            )

        task = session.execute(
            select(ReviewTask)
            .where(ReviewTask.id == decision.review_task_id)
            .with_for_update()
        ).scalar_one_or_none()
        linked_proposal = session.execute(
            select(CorrectionProposal)
            .where(CorrectionProposal.review_decision_id == decision.id)
            .with_for_update()
        ).scalar_one_or_none()

        task_corr_prop_id = (
            session.execute(
                select(ReviewTask.__table__.c.correction_proposal_id).where(ReviewTask.id == task.id)
            ).scalar_one_or_none()
            if task is not None
            else None
        )

        # Branch 1: W07 Pair / Cluster Decision
        if decision.decision_type in {"DUPLICATE", "MERGE", "DISTINCT"}:
            if linked_proposal is not None or task_corr_prop_id is not None or (
                task is not None and task.task_type == "CORRECTION_REVIEW"
            ):
                raise ActivationConflictError(
                    "ACTIVATION_BRANCH_CORRUPTION",
                    "W07 decision is unexpectedly linked to a W08 CorrectionProposal.",
                )
            forbidden_w08 = sorted(set(body.keys()) & _W08_ONLY_FIELDS)
            if forbidden_w08:
                raise ActivationValidationError(
                    "W08_PAYLOAD_NOT_ALLOWED_FOR_W07_DECISION",
                    f"W08 fields {forbidden_w08} cannot be sent for a W07 Pair decision.",
                )
            try:
                w07_req = CanonicalActivationRequest.model_validate(body)
            except ValidationError as exc:
                raise ActivationValidationError("INVALID_W07_ACTIVATION_PAYLOAD", str(exc)) from exc

            return self.activate_decision(
                session,
                decision_id=decision_id,
                caller_user_id=caller_user_id,
                request=w07_req,
            )

        # Branch 2: W08 Correction Decision (SPLIT / UNLINK)
        if decision.decision_type in {"SPLIT", "UNLINK"}:
            # Strict W08 Security BEFORE revealing binding corruption, replay, or stale state
            try:
                caller_user, _, _ = verify_active_db_user_with_security_state(
                    session=session,
                    user_id=caller_user_id,
                    required_roles={"APPROVER"},
                    required_permissions={"CANONICAL_SPLIT"},
                    forbid_admin=True,
                )
            except ActorRevokedError as exc:
                raise ActivationRevokedError(exc.code, exc.message) from exc
            except PermissionError as exc:
                raise ActivationAuthError("FORBIDDEN", str(exc)) from exc

            if linked_proposal is not None:
                try:
                    verify_entity_full_access_scope(
                        session,
                        caller_user.id,
                        linked_proposal.canonical_entity_id,
                        include_historical=True,
                        include_provenance=True,
                    )
                except PermissionError as exc:
                    raise ActivationAuthError("RESTRICTED_ACCESS_LABEL", str(exc)) from exc

                if not verify_independent_approver(linked_proposal.proposed_by, caller_user.id):
                    raise ActivationAuthError(
                        "PROPOSER_CANNOT_ACTIVATE",
                        "Self-activation is prohibited: the proposal creator cannot activate this decision.",
                    )

            if not verify_independent_approver(decision.proposed_by, caller_user.id):
                raise ActivationAuthError(
                    "PROPOSER_CANNOT_ACTIVATE",
                    "Self-activation is prohibited: the proposal creator cannot activate this decision.",
                )

            if (
                linked_proposal is None
                or task is None
                or task_corr_prop_id != linked_proposal.id
                or task.task_type != "CORRECTION_REVIEW"
                or task.candidate_pair_id is not None
                or task.candidate_cluster_id is not None
                or linked_proposal.change_type != decision.decision_type
            ):
                raise ActivationConflictError(
                    "ACTIVATION_BRANCH_MISMATCH",
                    "W08 correction decision binding to ReviewTask and CorrectionProposal is invalid or inconsistent.",
                )

            if "effective_at" in body:
                raise ActivationValidationError(
                    "CLIENT_EFFECTIVE_AT_FORBIDDEN",
                    "BA-DEC-05: clients must not pass effective_at on W08 activation.",
                )
            forbidden_w07 = sorted(set(body.keys()) & _W07_ONLY_FIELDS)
            if forbidden_w07:
                raise ActivationValidationError(
                    "W07_PAYLOAD_NOT_ALLOWED_FOR_W08_DECISION",
                    f"W07 fields {forbidden_w07} cannot be sent for a W08 Correction decision.",
                )

            try:
                w08_req = W08CorrectionActivationRequest.model_validate(body)
            except ValidationError as exc:
                raise ActivationValidationError("INVALID_W08_ACTIVATION_PAYLOAD", str(exc)) from exc

            try:
                return self.correction_service.activate_correction_decision(
                    session,
                    decision=decision,
                    task=task,
                    proposal=linked_proposal,
                    caller=caller_user,
                    request=w08_req,
                )
            except CorrectionRevokedError as exc:
                raise ActivationRevokedError(exc.code, exc.message) from exc
            except CorrectionAuthError as exc:
                raise ActivationAuthError(exc.code, exc.message) from exc
            except CorrectionNotFoundError as exc:
                raise ActivationNotFoundError(exc.code, exc.message) from exc
            except CorrectionConflictError as exc:
                raise ActivationConflictError(exc.code, exc.message) from exc
            except CorrectionValidationError as exc:
                raise ActivationValidationError(exc.code, exc.message) from exc

        raise ActivationConflictError(
            "UNSUPPORTED_DECISION_TYPE",
            f"Decision type '{decision.decision_type}' is not supported for canonical activation.",
        )

    def activate_decision(
        self,
        session: Session,
        *,
        decision_id: UUID,
        caller_user_id: str,
        request: Optional[CanonicalActivationRequest] = None,
    ) -> CanonicalActivationResponse:
        req = request or CanonicalActivationRequest()
        try:
            reserve_sqlite_writer(session)

            # 1. Coarse DB RBAC check before touching decision state (no fallback, no admin bypass)
            try:
                caller_user, _roles, _perms = verify_active_db_user(
                    session=session,
                    user_id=caller_user_id,
                    required_roles={"APPROVER", "ADMINISTRATOR"},
                    required_permissions={"CANONICAL_MERGE", "CANONICAL_SPLIT"},
                    enforce_configured_permissions=True,
                )
            except PermissionError as exc:
                raise ActivationAuthError("FORBIDDEN", str(exc)) from exc

            # 2. Load & lock ReviewDecision + ReviewTask
            try:
                decision = session.execute(
                    select(ReviewDecision)
                    .where(ReviewDecision.id == decision_id)
                    .with_for_update()
                ).scalar_one_or_none()
            except OperationalError as exc:
                if getattr(exc.orig, "pgcode", None) == "55P03":
                    raise ActivationConflictError(
                        "CONCURRENT_ACTIVATION_BUSY",
                        "Decision row is locked by another activation transaction; retry shortly.",
                    ) from exc
                raise

            if decision is None:
                raise ActivationNotFoundError(
                    "REVIEW_DECISION_NOT_FOUND",
                    f"ReviewDecision '{decision_id}' was not found.",
                )

            task = lock_review_task(session, decision.review_task_id)
            if task is None:
                raise ActivationConflictError(
                    "REVIEW_TASK_MISSING",
                    "Associated ReviewTask for this decision no longer exists.",
                )

            # 3. Collect target source records + affected entities and enforce fail-closed access_label
            #    BEFORE revealing decision status, conflicts, or entity anomalies.
            pair: Optional[CandidatePair] = None
            target_record_ids: Set[UUID] = set()
            if task.candidate_pair_id is not None:
                pair = session.execute(
                    select(CandidatePair)
                    .where(CandidatePair.id == task.candidate_pair_id)
                    .with_for_update()
                ).scalar_one_or_none()
                if pair is not None:
                    target_record_ids.update({pair.left_source_record_id, pair.right_source_record_id})
            elif task.candidate_cluster_id is not None:
                cluster_rec_ids = session.execute(
                    select(CandidateClusterMember.source_record_id).where(
                        CandidateClusterMember.candidate_cluster_id == task.candidate_cluster_id
                    )
                ).scalars().all()
                target_record_ids.update(cluster_rec_ids)

            decision_mems = session.execute(
                select(CanonicalMembership)
                .where(CanonicalMembership.review_decision_id == decision.id)
                .order_by(CanonicalMembership.id)
                .with_for_update()
            ).scalars().all()
            for mem in decision_mems:
                target_record_ids.add(mem.source_record_id)

            locked_records = self._lock_and_authorize_records(
                session,
                target_record_ids=sorted(target_record_ids),
                extra_entity_ids={m.canonical_entity_id for m in decision_mems},
            )

            # 4. Fine-grained permission check by decision_type + Maker-Checker actor separation
            self._authorize_decision_type_and_actor(
                session=session,
                decision=decision,
                caller_user=caller_user,
                caller_user_id=caller_user_id,
            )

            # 5. Enforce Pair-only scope (Cluster remains fail-closed pending cluster reuse policy)
            if task.candidate_cluster_id is not None or task.candidate_pair_id is None:
                raise ActivationConflictError(
                    "CLUSTER_ACTIVATION_UNSUPPORTED",
                    "Cluster canonical activation is fail-closed until cluster reuse and merge semantics are finalized.",
                )

            # 6. Validate Decision / Task / Candidate / Snapshot / Freshness / Conflict invariants
            self._validate_decision_and_task_state(
                decision=decision,
                task=task,
                pair=pair,
                request=req,
                locked_records=locked_records,
            )
            assert pair is not None

            approval_audit = self._validate_snapshot_and_lineage(
                session=session,
                decision=decision,
                task=task,
                pair=pair,
                request=req,
                locked_records=locked_records,
            )

            # 7. Inspect existing memberships for partial/superseded state, idempotent REUSED, or guardrails
            mem_a = self._find_active_membership(session, pair.left_source_record_id, pair.entity_type)
            mem_b = self._find_active_membership(session, pair.right_source_record_id, pair.entity_type)

            # Check ACTIVE status of any referenced CanonicalEntity before proceeding
            for existing_mem in [m for m in (mem_a, mem_b, *decision_mems) if m is not None]:
                canon_ent = session.get(CanonicalEntity, existing_mem.canonical_entity_id)
                if canon_ent is None or canon_ent.status != CanonicalStatus.ACTIVE.value:
                    raise ActivationConflictError(
                        "CANONICAL_ENTITY_NOT_ACTIVE",
                        "Target CanonicalEntity must be in ACTIVE status before membership activation.",
                    )

            if decision.decision_type in ("DUPLICATE", "MERGE"):
                self._validate_membership_constraints(
                    session=session,
                    pair=pair,
                    memberships=[
                        m for m in (mem_a, mem_b) if m is not None
                    ],
                )

            # Detect any prior activation for this decision that became superseded/partial
            if decision_mems:
                reused_response = self._evaluate_idempotent_reuse(
                    session=session,
                    decision=decision,
                    task=task,
                    pair=pair,
                    decision_mems=decision_mems,
                )
                session.rollback()
                return reused_response

            # 8. Decision-type safety rules
            if decision.decision_type == "DISTINCT":
                if mem_a is not None and mem_b is not None and mem_a.canonical_entity_id == mem_b.canonical_entity_id:
                    raise ActivationConflictError(
                        "DISTINCT_SAME_ENTITY_SPLIT_UNSUPPORTED",
                        "Both source records currently share the same active CanonicalEntity; splitting via HTTP activation is fail-closed.",
                    )
                raise ActivationConflictError(
                    "DISTINCT_PERSISTENCE_UNCONFIRMED",
                    "DISTINCT HTTP activation remains fail-closed because neither Approval nor CanonicalActivationService persists cross-run DISTINCT constraints or retry metadata without modifying DB contracts.",
                )

            if mem_a is not None and mem_b is not None and mem_a.canonical_entity_id != mem_b.canonical_entity_id:
                raise ActivationConflictError(
                    "CROSS_ENTITY_MERGE_REQUIRES_REDIRECT_POLICY",
                    "Records currently belong to two different active CanonicalEntities; merging across entities requires DB merge-redirect support.",
                )

            # 9. Delegate write to DB team's CanonicalActivationService.activate_from_decision
            results = self.db_activation_service.activate_from_decision(
                session=session,
                decision_id=decision.id,
                actor_username=caller_user.username,
            )

            activated_views = self._verify_and_serialize_results(
                session=session,
                decision=decision,
                results=results,
            )
            session.commit()

            return CanonicalActivationResponse(
                contract_status="PROPOSED_W07",
                decision_id=str(decision.id),
                review_task_id=str(task.id),
                decision_type=decision.decision_type,
                review_decision_is_active=bool(decision.is_active),
                activation_status="ACTIVATED",
                activated_entities=activated_views,
            )
        except OperationalError as exc:
            session.rollback()
            if getattr(exc.orig, "pgcode", None) in ("55P03", "40P01", "40001"):
                raise ActivationConflictError(
                    "CONCURRENT_ACTIVATION_BUSY",
                    "Concurrent activation prevented safe validation; retry shortly.",
                ) from exc
            raise
        except IntegrityError as exc:
            session.rollback()
            raise ActivationConflictError(
                "CONCURRENT_ACTIVATION_CONFLICT",
                "Concurrent activation or registry integrity constraint prevented activation.",
            ) from exc
        except (ActivationAuthError, ActivationNotFoundError, ActivationConflictError):
            session.rollback()
            raise
        except ValueError as exc:
            session.rollback()
            raise ActivationConflictError("ACTIVATION_GUARD_REJECTED", str(exc)) from exc
        except Exception:
            session.rollback()
            raise

    @staticmethod
    def _lock_and_authorize_records(
        session: Session,
        *,
        target_record_ids: List[UUID],
        extra_entity_ids: Set[UUID],
    ) -> Dict[UUID, SourceRecord]:
        locked: Dict[UUID, SourceRecord] = {}
        if target_record_ids:
            try:
                rows = (
                    session.execute(
                        select(SourceRecord)
                        .where(SourceRecord.id.in_(target_record_ids))
                        .order_by(SourceRecord.id)
                        .with_for_update(nowait=True)
                    )
                    .scalars()
                    .all()
                )
            except OperationalError as exc:
                if getattr(exc.orig, "pgcode", None) == "55P03":
                    raise ActivationConflictError(
                        "SOURCE_SNAPSHOT_BUSY",
                        "Source record snapshot is locked by another transaction; retry shortly.",
                    ) from exc
                raise
            for rec in rows:
                locked[rec.id] = rec
                if not _is_access_label_permitted(rec.access_label):
                    raise ActivationAuthError(
                        "ACCESS_LABEL_RESTRICTED",
                        "Access denied: target records require an authorized access_label policy.",
                    )

        # Gather active CanonicalEntities currently associated with the target SourceRecords
        affected_entity_ids: Set[UUID] = set(extra_entity_ids)
        if target_record_ids:
            active_mems = (
                session.execute(
                    select(CanonicalMembership)
                    .where(
                        CanonicalMembership.source_record_id.in_(target_record_ids),
                        CanonicalMembership.status == MembershipStatus.USABLE.value,
                        CanonicalMembership.valid_to.is_(None),
                    )
                    .order_by(CanonicalMembership.id)
                    .with_for_update()
                )
                .scalars()
                .all()
            )
            for m in active_mems:
                affected_entity_ids.add(m.canonical_entity_id)

        for entity_id in sorted(affected_entity_ids):
            if _entity_has_restricted_records(session, entity_id):
                raise ActivationAuthError(
                    "ACCESS_LABEL_RESTRICTED",
                    "Access denied: affected CanonicalEntity contains restricted source records.",
                )

        return locked

    @staticmethod
    def _authorize_decision_type_and_actor(
        *,
        session: Session,
        decision: ReviewDecision,
        caller_user: User,
        caller_user_id: str,
    ) -> None:
        if decision.decision_type == "DISTINCT":
            needed_perm = "CANONICAL_SPLIT"
        elif decision.decision_type in ("DUPLICATE", "MERGE"):
            needed_perm = "CANONICAL_MERGE"
        else:
            # Verify caller still lacks any restricted access first (already checked above).
            raise ActivationConflictError(
                "UNSUPPORTED_DECISION_TYPE",
                f"Decision type '{decision.decision_type}' does not activate canonical entities.",
            )

        try:
            verify_active_db_user(
                session=session,
                user_id=caller_user_id,
                required_roles={"APPROVER", "ADMINISTRATOR"},
                required_permissions={needed_perm},
                enforce_configured_permissions=True,
            )
        except PermissionError as exc:
            raise ActivationAuthError("FORBIDDEN", str(exc)) from exc

        proposer = session.get(User, decision.proposed_by)
        proposer_username = proposer.username.strip().lower() if proposer and proposer.username else None
        if not verify_independent_approver(decision.proposed_by, caller_user.id) or (
            proposer_username is not None and proposer_username == caller_user.username.strip().lower()
        ):
            raise ActivationAuthError(
                "PROPOSER_CANNOT_ACTIVATE",
                "Self-activation is prohibited: the proposal creator cannot activate this decision.",
            )

        if decision.approved_by is not None and not verify_independent_approver(decision.proposed_by, decision.approved_by):
            raise ActivationConflictError(
                "MAKER_CHECKER_VIOLATION",
                "Decision violates Maker-Checker independence (proposed_by == approved_by).",
            )

    @staticmethod
    def _validate_decision_and_task_state(
        *,
        decision: ReviewDecision,
        task: ReviewTask,
        pair: Optional[CandidatePair],
        request: CanonicalActivationRequest,
        locked_records: Dict[UUID, SourceRecord],
    ) -> None:
        if request.expected_task_id is not None and request.expected_task_id != task.id:
            raise ActivationConflictError(
                "TASK_ID_MISMATCH",
                "expected_task_id does not match the decision's ReviewTask.",
            )
        if decision.status != "APPROVED":
            raise ActivationConflictError(
                "DECISION_NOT_APPROVED",
                f"Only APPROVED ReviewDecisions can activate canonical entities (current status='{decision.status}').",
            )
        if not decision.is_latest:
            raise ActivationConflictError(
                "DECISION_NOT_LATEST",
                "Superseded or non-latest ReviewDecision cannot be activated.",
            )
        if task.status != "RESOLVED":
            raise ActivationConflictError(
                "TASK_NOT_RESOLVED",
                f"ReviewTask must be RESOLVED before activation (current status='{task.status}').",
            )
        if pair is None:
            raise ActivationConflictError(
                "CANDIDATE_PAIR_MISSING",
                "CandidatePair associated with ReviewTask no longer exists.",
            )

        left_rec = locked_records.get(pair.left_source_record_id)
        right_rec = locked_records.get(pair.right_source_record_id)
        if left_rec is None or right_rec is None:
            raise ActivationConflictError(
                "SOURCE_RECORD_MISSING",
                "One or both SourceRecords referenced by CandidatePair are missing.",
            )
        if left_rec.entity_type != pair.entity_type or right_rec.entity_type != pair.entity_type:
            raise ActivationConflictError(
                "ENTITY_POOL_MISMATCH",
                "CandidatePair source records violate entity pool segregation.",
            )
        if left_rec.status != "ACTIVE" or right_rec.status != "ACTIVE":
            raise ActivationConflictError(
                "INACTIVE_SOURCE_RECORD",
                "Cannot activate canonical entity when a source record is no longer ACTIVE.",
            )
        if request.expected_candidate_version is not None and pair.version != request.expected_candidate_version:
            raise ActivationConflictError(
                "STALE_CANDIDATE_VERSION",
                f"CandidatePair version changed (expected v{request.expected_candidate_version}, actual v{pair.version}).",
            )

    @staticmethod
    def _validate_snapshot_and_lineage(
        *,
        session: Session,
        decision: ReviewDecision,
        task: ReviewTask,
        pair: CandidatePair,
        request: CanonicalActivationRequest,
        locked_records: Dict[UUID, SourceRecord],
    ) -> Dict[str, Any]:
        snap = approved_snapshot(session, decision.id)
        if snap is None or snap.target != "pair" or snap.target_id != pair.id:
            raise ActivationConflictError(
                "APPROVED_SNAPSHOT_INVALID",
                "ApprovedSnapshot audit binding is missing or no longer matches the candidate pair.",
            )

        expected_versions = {
            pair.left_source_record_id: pair.left_source_record_version_id,
            pair.right_source_record_id: pair.right_source_record_version_id,
        }
        if snap.versions != expected_versions or any(v is None for v in snap.versions.values()):
            raise ActivationConflictError(
                "CANDIDATE_VERSION_MISMATCH",
                "CandidatePair source record versions no longer match the ApprovedSnapshot.",
            )

        # Verify DECISION_APPROVED audit payload + originating PROPOSAL_SUBMITTED audit lineage
        approval_payload = session.scalar(
            select(AuditEvent.details_payload)
            .where(
                AuditEvent.target_entity_type == "review_decisions",
                AuditEvent.target_entity_id == str(decision.id),
                AuditEvent.event_type == "DECISION_APPROVED",
            )
            .order_by(AuditEvent.created_at.desc(), AuditEvent.id.desc())
            .limit(1)
        )
        if not isinstance(approval_payload, dict) or not approval_payload.get("proposal_id"):
            raise ActivationConflictError(
                "PROPOSAL_LINEAGE_MISSING",
                "Approval audit lacks linked proposal_id lineage.",
            )
        proposal_id = str(approval_payload["proposal_id"])
        proposal_events = session.execute(
            select(AuditEvent.details_payload).where(
                AuditEvent.target_entity_type == "review_tasks",
                AuditEvent.target_entity_id == str(task.id),
                AuditEvent.event_type == "PROPOSAL_SUBMITTED",
            )
        ).scalars().all()
        if not any(isinstance(p, dict) and str(p.get("proposal_id")) == proposal_id for p in proposal_events):
            raise ActivationConflictError(
                "PROPOSAL_LINEAGE_MISSING",
                "Approved proposal_id does not match persisted PROPOSAL_SUBMITTED audit events.",
            )

        # Verify current server-side evidence snapshot fingerprint still matches approved snapshot
        live_snapshot = build_pair_evidence_snapshot(session, pair.id)
        live_fp = live_snapshot.get("snapshot_fingerprint")
        stored_fp = (
            decision.evidence_snapshot.get("snapshot_fingerprint")
            if isinstance(decision.evidence_snapshot, dict)
            else None
        )
        audit_fp = approval_payload.get("snapshot_fingerprint")
        if not stored_fp or stored_fp != live_fp or (audit_fp is not None and audit_fp != live_fp):
            raise ActivationConflictError(
                "STALE_EVIDENCE_SNAPSHOT",
                "Candidate evidence, constraints, or versions changed after Approval.",
            )
        if (
            request.expected_snapshot_fingerprint is not None
            and request.expected_snapshot_fingerprint != live_fp
        ):
            raise ActivationConflictError(
                "STALE_EVIDENCE_SNAPSHOT",
                "expected_snapshot_fingerprint does not match the approved server snapshot.",
            )

        # Freshness check against current SourceRecordVersion
        evidences = (
            session.execute(
                select(CandidatePairEvidence).where(CandidatePairEvidence.candidate_pair_id == pair.id)
            )
            .scalars()
            .all()
        )
        freshness = evaluate_matching_version_freshness(
            session,
            pair,
            evidences,
            left_rec=locked_records[pair.left_source_record_id],
            right_rec=locked_records[pair.right_source_record_id],
        )
        if not freshness["is_fresh"]:
            raise ActivationConflictError(
                "STALE_SOURCE_VERSION",
                freshness.get("blocker") or "Source records changed after Matching.",
            )

        # Current version validation
        for rec_id, approved_ver_id in snap.versions.items():
            cur_ver = session.execute(
                select(SourceRecordVersion.id).where(
                    SourceRecordVersion.source_record_id == rec_id,
                    SourceRecordVersion.is_current.is_(True),
                )
            ).scalars().all()
            if cur_ver != [approved_ver_id]:
                raise ActivationConflictError(
                    "STALE_SOURCE_VERSION",
                    "Current SourceRecordVersion no longer matches the ApprovedSnapshot.",
                )

        if decision.decision_type in ("DUPLICATE", "MERGE"):
            is_safe, reasons = check_pair_duplicate_safety(session, pair.id)
            if not is_safe:
                raise ActivationConflictError(
                    "MERGE_SAFETY_BLOCKED",
                    "Cannot activate DUPLICATE/MERGE due to safety blockers: " + "; ".join(reasons),
                )

        return approval_payload

    @staticmethod
    def _validate_membership_constraints(
        *,
        session: Session,
        pair: CandidatePair,
        memberships: List[CanonicalMembership],
    ) -> None:
        # Cross-entity merge remains governed by the existing redirect policy.
        entity_ids = {m.canonical_entity_id for m in memberships}
        if len(entity_ids) != 1:
            return

        entity_id = next(iter(entity_ids))

        # Serialize membership validation for the affected canonical entity.
        entity = session.execute(
            select(CanonicalEntity)
            .where(CanonicalEntity.id == entity_id)
            .with_for_update(nowait=True)
        ).scalar_one_or_none()

        if entity is None or entity.status != CanonicalStatus.ACTIVE.value:
            raise ActivationConflictError(
                "CANONICAL_ENTITY_NOT_ACTIVE",
                "Target CanonicalEntity must remain ACTIVE.",
            )

        if _entity_has_restricted_records(session, entity_id):
            raise ActivationAuthError(
                "ACCESS_LABEL_RESTRICTED",
                "Access denied: affected CanonicalEntity contains restricted source records.",
            )

        member_ids = set(
            session.execute(
                select(CanonicalMembership.source_record_id).where(
                    CanonicalMembership.canonical_entity_id == entity_id,
                    CanonicalMembership.status == MembershipStatus.USABLE.value,
                    CanonicalMembership.valid_to.is_(None),
                )
            ).scalars().all()
        )

        member_ids.update({
            pair.left_source_record_id,
            pair.right_source_record_id,
        })

        conflict = session.execute(
            select(PairDecisionConstraint.id)
            .where(
                PairDecisionConstraint.is_active.is_(True),
                PairDecisionConstraint.constraint_type == "MUST_NOT_MERGE",
                PairDecisionConstraint.source_record_a_id.in_(member_ids),
                PairDecisionConstraint.source_record_b_id.in_(member_ids),
            )
            .limit(1)
        ).scalar_one_or_none()

        if conflict is not None:
            raise ActivationConflictError(
                "CANONICAL_MEMBERSHIP_CONFLICT",
                "Activation blocked by an active MUST_NOT_MERGE constraint within the resulting canonical membership.",
            )

    @staticmethod
    def _find_active_membership(
        session: Session,
        source_record_id: UUID,
        entity_type: str,
    ) -> Optional[CanonicalMembership]:
        return session.execute(
            select(CanonicalMembership).where(
                CanonicalMembership.source_record_id == source_record_id,
                CanonicalMembership.entity_type == entity_type,
                CanonicalMembership.status == MembershipStatus.USABLE.value,
                CanonicalMembership.valid_to.is_(None),
            )
        ).scalar_one_or_none()

    @staticmethod
    def _evaluate_idempotent_reuse(
        *,
        session: Session,
        decision: ReviewDecision,
        task: ReviewTask,
        pair: CandidatePair,
        decision_mems: List[CanonicalMembership],
    ) -> CanonicalActivationResponse:
        if any(m.status != MembershipStatus.USABLE.value or m.valid_to is not None for m in decision_mems):
            raise ActivationConflictError(
                "DECISION_MEMBERSHIP_SUPERSEDED",
                "Memberships activated by this decision were later superseded or retracted.",
            )

        expected_versions = {
            pair.left_source_record_id: pair.left_source_record_version_id,
            pair.right_source_record_id: pair.right_source_record_version_id,
        }
        mem_by_record = {m.source_record_id: m for m in decision_mems}
        if len(decision_mems) != 2 or mem_by_record.keys() != expected_versions.keys():
            raise ActivationConflictError(
                "PARTIAL_ACTIVATION_STATE",
                "Existing activation memberships for this decision are incomplete.",
            )
        if any(mem.source_record_version_id != expected_versions[rec_id] for rec_id, mem in mem_by_record.items()):
            raise ActivationConflictError(
                "STALE_SOURCE_VERSION",
                "Existing activated membership points to a different source version.",
            )

        grouped: Dict[UUID, List[CanonicalMembership]] = {}
        for mem in decision_mems:
            grouped.setdefault(mem.canonical_entity_id, []).append(mem)

        if decision.decision_type in ("DUPLICATE", "MERGE") and len(grouped) != 1:
            raise ActivationConflictError(
                "INCONSISTENT_ACTIVATION_STATE",
                "DUPLICATE/MERGE activation memberships do not converge on a single CanonicalEntity.",
            )
        if decision.decision_type == "DISTINCT" and len(grouped) != 2:
            raise ActivationConflictError(
                "DISTINCT_SAME_ENTITY_CONFLICT",
                "DISTINCT activation memberships violate independent CanonicalEntity separation.",
            )

        views: List[ActivatedCanonicalEntityView] = []
        for canon_id in sorted(grouped.keys(), key=str):
            canon = session.get(CanonicalEntity, canon_id)
            if canon is None or canon.status != CanonicalStatus.ACTIVE.value:
                raise ActivationConflictError(
                    "CANONICAL_ENTITY_NOT_ACTIVE",
                    "Activated CanonicalEntity is no longer ACTIVE.",
                )
            mems = sorted(grouped[canon_id], key=lambda item: str(item.source_record_id))
            views.append(
                ActivatedCanonicalEntityView(
                    canonical_entity_id=str(canon.id),
                    canonical_code=canon.canonical_code,
                    entity_type=canon.entity_type,
                    status=canon.status,
                    action_taken="REUSED",
                    member_record_ids=[str(m.source_record_id) for m in mems],
                    membership_ids=[str(m.id) for m in mems],
                    audit_event_id=None,
                )
            )

        return CanonicalActivationResponse(
            contract_status="PROPOSED_W07",
            decision_id=str(decision.id),
            review_task_id=str(task.id),
            decision_type=decision.decision_type,
            review_decision_is_active=bool(decision.is_active),
            activation_status="REUSED",
            activated_entities=views,
        )

    @staticmethod
    def _verify_and_serialize_results(
        *,
        session: Session,
        decision: ReviewDecision,
        results: List[ActivationResult],
    ) -> List[ActivatedCanonicalEntityView]:
        if not results:
            raise ActivationConflictError(
                "ACTIVATION_NO_RESULT",
                "Activation did not yield canonical entity links.",
            )
        views: List[ActivatedCanonicalEntityView] = []
        for res in results:
            if not res.audit_event_id:
                raise ActivationConflictError(
                    "AUDIT_EVENT_MISSING",
                    "Activation completed without creating the mandatory audit event.",
                )
            canon = session.get(CanonicalEntity, UUID(res.canonical_entity_id))
            if canon is None or canon.status != CanonicalStatus.ACTIVE.value:
                raise ActivationConflictError(
                    "CANONICAL_ENTITY_NOT_ACTIVE",
                    "Target CanonicalEntity is missing or not ACTIVE after activation.",
                )
            views.append(
                ActivatedCanonicalEntityView(
                    canonical_entity_id=res.canonical_entity_id,
                    canonical_code=res.canonical_code,
                    entity_type=res.entity_type,
                    status=canon.status,
                    action_taken=res.action_taken,
                    member_record_ids=res.member_record_ids,
                    membership_ids=res.membership_ids,
                    audit_event_id=res.audit_event_id,
                )
            )
        return views
