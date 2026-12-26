"""Independent Checker Approval Service for SongNhat CRM Review Workflow.

Sub-milestone: P2.4.5 / W06 Phase 2B - Independent Checker Approval & Decision Query
Module: backend.review.approval_service

Key Responsibilities:
1. Strict Dual Control & DB RBAC Enforcement:
   - Verifies active DB User (is_active=True, status='ACTIVE') and role APPROVER/ADMINISTRATOR.
   - Prohibits self-approval (proposer_id <> approver_id - REV 03 / BR-10).
2. Freshness & Unresolved Conflict Safety Guardrails:
   - Verifies proposal snapshot_fingerprint and candidate_version against live DB (HTTP 409 on stale).
   - Blocks APPROVE on DUPLICATE when same_entity_blocked, blocks_same_entity, TAX_ID NEGATIVE,
     MUST_NOT_MERGE, or PAIR-002 entity/tax-branch mismatch exist (never blocks REJECT/REQUEST_MORE_EVIDENCE).
3. Concurrency & Transaction Safety (SQLite + PostgreSQL):
   - Dialect-aware locking (with_for_update on PostgreSQL) + atomic conditional task transition.
   - Distinguishes duplicate-decision IntegrityError (HTTP 409) from other constraint errors.
   - Rolls back on failure; persists ReviewDecision + AuditEvent atomically without activating identity links.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Any, Dict, List, Optional, Union
from uuid import UUID

from pydantic import BaseModel, Field
from sqlalchemy import and_, desc, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from backend.models.access_control import User
from backend.models.canonical import CanonicalMembership
from backend.models.governance import AuditEvent
from backend.models.matching import CandidatePair
from backend.models.review import (
    CandidateCluster,
    ReviewDecision,
    ReviewTask,
)
from backend.review.cluster_service import ClusterService
from backend.review.evidence_snapshot import (
    bind_approved_pair_hold,
    build_task_evidence_snapshot,
    check_pair_duplicate_safety,
    verify_active_db_user,
)
from backend.review.proposal_service import ProposalService
from backend.review.pair_protection import HOLD_LOST_BLOCKER, PAIR_LOST_BLOCKER, PAIR_ON_HOLD, new_pair_hold, pair_is_held
from backend.review.security import verify_independent_approver
from backend.review.snapshots import capture_review_snapshot
from backend.review.task_transactions import active_pair_tasks, count_task_proposals, last_review_deferral, lock_review_task

logger = logging.getLogger(__name__)


class AdjudicationAction(str, Enum):
    APPROVE = "APPROVE"
    REJECT = "REJECT"
    DEFER = "DEFER"
    REQUEST_MORE_EVIDENCE = "REQUEST_MORE_EVIDENCE"


class AdjudicationRequest(BaseModel):
    """Payload contract for an Approver adjudicating a submitted proposal."""

    task_id: str
    action: AdjudicationAction
    adjudication_notes: Optional[str] = Field(default=None, description="Checker review notes")
    rejection_reason: Optional[str] = Field(default=None, description="Mandatory when action is REJECT")
    expected_proposal_id: Optional[UUID] = Field(
        default=None, description="ID of the reviewed proposal. Required after resuming a deferred review.",
    )
    expected_candidate_version: Optional[int] = None
    expected_snapshot_fingerprint: Optional[str] = None


class AdjudicationResultView(BaseModel):
    """View model for completed adjudication."""

    decision_id: Optional[str] = None
    task_id: str
    task_code: str
    action_taken: str
    status: str
    proposed_by: str
    approved_by: Optional[str] = None
    decision_type: str
    adjudication_notes: Optional[str] = None
    evidence_snapshot: Optional[Dict[str, Any]] = None
    is_active: bool = False
    identity_link_activated: bool = False
    adjudicated_at: datetime


class ReviewDecisionView(BaseModel):
    """Persisted ReviewDecision queried directly from Database."""

    decision_id: str
    review_task_id: str
    task_code: str
    candidate_pair_id: Optional[str] = None
    candidate_cluster_id: Optional[str] = None
    decision_type: str
    action: str
    status: str
    proposed_by: str
    proposed_by_username: Optional[str] = None
    approved_by: Optional[str] = None
    approved_by_username: Optional[str] = None
    decision_rationale: str
    adjudication_notes: Optional[str] = None
    evidence_snapshot: Optional[Dict[str, Any]] = None
    is_active: bool
    is_latest: bool
    identity_link_activated: bool
    proposed_at: datetime
    approved_at: Optional[datetime] = None
    created_at: datetime


class ReviewDecisionListResponse(BaseModel):
    """Paginated response of persisted ReviewDecisions."""

    total_count: int
    page: int
    limit: int
    total_pages: int
    decisions: List[ReviewDecisionView] = Field(default_factory=list)


class ApprovalService:
    """Service orchestrating Maker-Checker dual control verification and adjudication."""

    def __init__(
        self,
        proposal_service: Optional[ProposalService] = None,
        cluster_service: Optional[ClusterService] = None,
    ):
        self.proposal_service = proposal_service or ProposalService()
        self.cluster_service = cluster_service or ClusterService()

    def adjudicate_task(
        self,
        session: Session,
        request: AdjudicationRequest,
        approver_user_id: Union[str, UUID],
        actor_username: str,
        *,
        expected_proposal_id: Optional[Union[str, UUID]] = None,
    ) -> AdjudicationResultView:
        """
        Adjudicate a review task under strict Dual Control (Maker-Checker).
        Raises:
        - PermissionError (403): self-approval, inactive/revoked user, or missing APPROVER role.
        - LookupError (404): task not found.
        - RuntimeError (409): closed task, stale evidence/version, unresolved conflict, or concurrent decision.
        - ValueError (400): missing proposal or missing rejection_reason.
        """
        try:
            proposal_id = request.expected_proposal_id
            if expected_proposal_id is not None:
                service_proposal_id = UUID(str(expected_proposal_id))
                if proposal_id is not None and proposal_id != service_proposal_id:
                    raise RuntimeError("Conflicting expected proposal IDs were supplied.")
                proposal_id = service_proposal_id
            return self._adjudicate_task(session, request, approver_user_id, proposal_id)
        except Exception:
            session.rollback()
            raise

    def _adjudicate_task(
        self,
        session: Session,
        request: AdjudicationRequest,
        approver_user_id: Union[str, UUID],
        expected_proposal_id: Optional[UUID],
    ) -> AdjudicationResultView:
        # 1. Verify active DB User & APPROVER/ADMINISTRATOR role from DB
        approver_user, _, _ = verify_active_db_user(
            session=session,
            user_id=approver_user_id,
            required_roles={"APPROVER", "ADMINISTRATOR"},
            required_permissions={"DECISION_APPROVE"},
            enforce_configured_permissions=True,
        )
        a_uuid = approver_user.id

        try:
            t_uuid = UUID(str(request.task_id))
        except ValueError:
            raise ValueError(f"Invalid task_id UUID: '{request.task_id}'.")

        task = lock_review_task(session, t_uuid)
        if not task:
            raise LookupError(f"ReviewTask '{request.task_id}' not found.")
        if task.task_type == "CORRECTION_REVIEW":
            raise RuntimeError(
                "W08 CORRECTION_REVIEW tasks must be adjudicated via POST /api/review/corrections/{proposal_id}/adjudicate."
            )

        if task.status in ("RESOLVED", "CANCELLED"):
            raise RuntimeError(
                f"Concurrent modification conflict: Task '{task.task_code}' has already been resolved or cancelled."
            )
        if task.status == "DEFERRED":
            raise RuntimeError("This review is deferred. The Steward must submit a new proposal first.")

        # 2. Fetch active proposal for this task
        proposal = self.proposal_service.get_active_proposal(session, t_uuid)
        if not proposal:
            if expected_proposal_id is not None:
                raise RuntimeError("The reviewed proposal is no longer active. Read the current proposal before adjudicating.")
            raise ValueError(
                f"Cannot adjudicate: No active proposal submitted for task '{task.task_code}'. "
                "Data Steward must submit a proposal first."
            )

        if str(proposal.task_id) != str(task.id):
            raise RuntimeError("Proposal task_id mismatch with target ReviewTask.")

        if expected_proposal_id is not None and str(expected_proposal_id) != proposal.proposal_id:
            raise RuntimeError(
                "The reviewed proposal has changed. Read the current proposal before adjudicating."
            )
        if expected_proposal_id is None and last_review_deferral(session, t_uuid) is not None:
            raise RuntimeError("Adjudicating a resumed review requires the ID of the reviewed proposal in expected_proposal_id.")
        if expected_proposal_id is None and count_task_proposals(session, t_uuid) > 1:
            raise RuntimeError(
                "The proposal on this task has superseded an earlier proposal. "
                "Read the current proposal and supply expected_proposal_id before adjudicating."
            )

        proposer_uuid = UUID(proposal.proposer_id)

        # 3. STRICT MAKER-CHECKER ENFORCEMENT (REV 03 / BR-10 / SEC 01)
        if not verify_independent_approver(proposer_uuid, a_uuid) or (
            proposal.proposer_username
            and proposal.proposer_username.strip().lower() == approver_user.username.strip().lower()
        ):
            logger.warning(
                "Security Guardrail Triggered: User '%s' attempted self-approval on task '%s'.",
                approver_user.username,
                task.task_code,
            )
            raise PermissionError(
                "Self-approval is strictly prohibited by Business Rule BR-10 / REV 03. "
                "The Approver must be distinct from the Proposer."
            )

        # 4. Check for existing final decision
        existing_decision = session.execute(
            select(ReviewDecision).where(ReviewDecision.review_task_id == t_uuid)
        ).scalar_one_or_none()
        if existing_decision:
            raise RuntimeError(
                f"Race condition detected: ReviewTask '{task.task_code}' has already been adjudicated by another Approver."
            )

        # 5. Build live DB evidence snapshot and verify freshness
        current_snapshot = build_task_evidence_snapshot(
            session, task, lock_cluster=request.action == AdjudicationAction.APPROVE,
        )

        if request.expected_candidate_version is not None:
            curr_ver = current_snapshot.get("candidate_version")
            if curr_ver != request.expected_candidate_version:
                raise RuntimeError(
                    f"Stale candidate version: expected {request.expected_candidate_version}, found {curr_ver}."
                )

        if request.expected_snapshot_fingerprint is not None:
            if request.expected_snapshot_fingerprint != current_snapshot["snapshot_fingerprint"]:
                raise RuntimeError(
                    "Stale evidence conflict: current Database state differs from expected snapshot fingerprint."
                )

        prop_snapshot = proposal.evidence_snapshot or {}
        prop_fp = prop_snapshot.get("snapshot_fingerprint")
        prop_ver = prop_snapshot.get("candidate_version")

        pair = session.get(CandidatePair, task.candidate_pair_id) if task.candidate_pair_id else None
        if pair is not None:
            active = active_pair_tasks(session, pair)
            if active and active[0][0].id != task.id:
                raise RuntimeError("This task was superseded by another review of the same pair.")
            if request.action in (AdjudicationAction.APPROVE, AdjudicationAction.REJECT):
                if pair.proposed_category == HOLD_LOST_BLOCKER:
                    raise RuntimeError(PAIR_LOST_BLOCKER)
                if request.action == AdjudicationAction.APPROVE and pair_is_held(session, pair):
                    raise RuntimeError(PAIR_ON_HOLD)
            if request.action == AdjudicationAction.REJECT and (
                not current_snapshot["matching_evidence_freshness"]["is_fresh"]
                or prop_fp != current_snapshot["snapshot_fingerprint"]
            ):
                raise RuntimeError("Stale evidence conflict. Submit a fresh proposal before adjudicating this pair.")

        if request.action == AdjudicationAction.APPROVE:
            if not prop_fp:
                raise RuntimeError(
                    "Cannot approve: proposal lacks a verifiable server-side evidence snapshot fingerprint."
                )
            if prop_fp != current_snapshot["snapshot_fingerprint"]:
                raise RuntimeError(
                    "Stale evidence conflict: candidate, evidence, source record version, or constraints "
                    "changed after the Steward submitted the proposal."
                )
            if prop_ver is not None and current_snapshot.get("candidate_version") is not None:
                if int(prop_ver) != int(current_snapshot["candidate_version"]):
                    raise RuntimeError(
                        f"Stale candidate version: proposal was based on version {prop_ver}, "
                        f"but DB currently has version {current_snapshot['candidate_version']}."
                    )

        now_dt = datetime.now(timezone.utc)

        # -------------------------------------------------------------------
        # Action: REQUEST_MORE_EVIDENCE (never blocked by pair conflict)
        # -------------------------------------------------------------------
        if request.action == AdjudicationAction.REQUEST_MORE_EVIDENCE:
            try:
                upd = session.execute(
                    update(ReviewTask)
                    .where(
                        and_(
                            ReviewTask.id == t_uuid,
                            ReviewTask.status.notin_(["RESOLVED", "CANCELLED"]),
                        )
                    )
                    .values(status="ESCALATED", updated_at=now_dt)
                )
                if upd.rowcount != 1:
                    raise RuntimeError(
                        f"Concurrent modification conflict: Task '{task.task_code}' could not be escalated."
                    )

                self._record_audit(
                    session=session,
                    action="UPDATE",
                    event_type="EVIDENCE_REQUESTED",
                    target_id=str(task.id),
                    actor=approver_user.username,
                    actor_id=a_uuid,
                    target_type="review_tasks",
                    details={
                        "task_code": task.task_code,
                        "proposal_id": proposal.proposal_id,
                        "approver_id": str(a_uuid),
                        "proposer_id": str(proposer_uuid),
                        "notes": request.adjudication_notes,
                    },
                )
                session.commit()
            except Exception:
                session.rollback()
                raise

            return AdjudicationResultView(
                decision_id=None,
                task_id=str(task.id),
                task_code=task.task_code,
                action_taken="REQUEST_MORE_EVIDENCE",
                status="ESCALATED",
                proposed_by=str(proposer_uuid),
                approved_by=str(a_uuid),
                decision_type=proposal.decision_type,
                adjudication_notes=request.adjudication_notes,
                evidence_snapshot=current_snapshot,
                is_active=False,
                identity_link_activated=False,
                adjudicated_at=now_dt,
            )

        # -------------------------------------------------------------------
        # Action: DEFER (RFP REV 01 / Walkthrough Step 3)
        # -------------------------------------------------------------------
        if request.action == AdjudicationAction.DEFER:
            reason = (request.adjudication_notes or "").strip()
            if not reason:
                raise ValueError("A reason in adjudication_notes is required to defer a review.")
            details = {
                "task_id": str(task.id),
                "task_code": task.task_code,
                "proposal_id": proposal.proposal_id,
                "proposed_by": str(proposer_uuid),
                "reason": reason,
                "deferred_at": now_dt.isoformat(),
                "previous_status": task.status,
                "status": "DEFERRED",
                "reviewed_snapshot": (proposal.reviewed_snapshot.model_dump(mode="json")
                                      if proposal.reviewed_snapshot else None),
            }
            task.status = "DEFERRED"
            task.updated_at = now_dt

            self._record_audit(
                session=session,
                action="UPDATE",
                event_type="REVIEW_DEFERRED",
                target_id=str(task.id),
                actor=approver_user.username,
                details=details,
                target_type="review_tasks",
                actor_id=a_uuid,
            )
            session.commit()

            return AdjudicationResultView(
                decision_id=None,
                task_id=str(task.id),
                task_code=task.task_code,
                action_taken="DEFER",
                status="DEFERRED",
                proposed_by=str(proposer_uuid),
                approved_by=str(a_uuid),
                decision_type=proposal.decision_type,
                adjudication_notes=reason,
                adjudicated_at=now_dt,
            )

        # -------------------------------------------------------------------
        # Action: APPROVE
        # -------------------------------------------------------------------
        if request.action == AdjudicationAction.APPROVE:
            reviewed = proposal.reviewed_snapshot
            if task.candidate_cluster_id:
                reviewed = capture_review_snapshot(session, task, cluster_snapshot=current_snapshot)
                if reviewed is None or reviewed != proposal.reviewed_snapshot:
                    raise RuntimeError("Cannot approve cluster without verified reviewed evidence. Submit a fresh proposal.")

            if proposal.decision_type in ("DUPLICATE", "MERGE"):
                if task.candidate_pair_id:
                    is_safe, conflict_reasons = check_pair_duplicate_safety(
                        session, task.candidate_pair_id
                    )
                    if not is_safe:
                        raise RuntimeError(
                            "Unresolved conflict safety block: Cannot approve DUPLICATE — "
                            + "; ".join(conflict_reasons)
                        )

                if task.candidate_cluster_id:
                    val_result = self.cluster_service.validate_cluster_transitive_consistency(
                        session=session,
                        cluster_id=task.candidate_cluster_id,
                    )
                    if not val_result.is_valid:
                        raise RuntimeError(
                            "Cannot approve cluster: Transitive contradiction detected. "
                            f"Reasons: {'; '.join(val_result.reasons)}"
                        )

            decision_id = uuid.uuid4()
            try:
                upd = session.execute(
                    update(ReviewTask)
                    .where(
                        and_(
                            ReviewTask.id == t_uuid,
                            ReviewTask.status.notin_(["RESOLVED", "CANCELLED"]),
                        )
                    )
                    .values(status="RESOLVED", updated_at=now_dt)
                )
                if upd.rowcount != 1:
                    raise RuntimeError(
                        f"Concurrent modification conflict: Task '{task.task_code}' was already adjudicated."
                    )

                hold = None
                if pair is not None and proposal.decision_type == "DISTINCT":
                    hold = new_pair_hold(session, pair, decision_id, now_dt)
                    if hold is not None:
                        current_snapshot = bind_approved_pair_hold(current_snapshot, hold)

                decision = ReviewDecision(
                    id=decision_id,
                    review_task_id=t_uuid,
                    decision_type=proposal.decision_type,
                    proposed_by=proposer_uuid,
                    approved_by=a_uuid,
                    proposed_at=proposal.submitted_at,
                    approved_at=now_dt,
                    status="APPROVED",
                    is_active=False,
                    is_latest=True,
                    decision_rationale=proposal.decision_rationale,
                    adjudication_notes=request.adjudication_notes,
                    evidence_snapshot=current_snapshot,
                    created_at=now_dt,
                )
                session.add(decision)
                session.flush()

                if hold is not None:
                    session.add(hold)

                if task.candidate_cluster_id:
                    cluster = session.execute(
                        select(CandidateCluster).where(CandidateCluster.id == task.candidate_cluster_id)
                    ).scalar_one_or_none()
                    if cluster:
                        cluster.status = "APPROVED"
                        cluster.updated_at = now_dt

                if reviewed is not None:
                    reviewed_snapshot = {
                        "reviewed_snapshot": reviewed.model_dump(mode="json"),
                    }
                else:
                    reviewed_snapshot = {}
                self._record_audit(
                    session=session,
                    action="APPROVE",
                    event_type="DECISION_APPROVED",
                    target_id=str(decision_id),
                    actor=approver_user.username,
                    actor_id=a_uuid,
                    details={
                        "task_id": str(task.id),
                        "task_code": task.task_code,
                        "proposal_id": proposal.proposal_id,
                        "decision_type": proposal.decision_type,
                        "proposed_by": str(proposer_uuid),
                        "approved_by": str(a_uuid),
                        "adjudication_notes": request.adjudication_notes,
                        "snapshot_fingerprint": current_snapshot.get("snapshot_fingerprint"),
                        "status": "APPROVED",
                        "identity_link_activated": False,
                        **reviewed_snapshot,
                    },
                )

                session.commit()
            except IntegrityError as exc:
                session.rollback()
                self._handle_decision_integrity_error(session, t_uuid, exc)
            except Exception:
                session.rollback()
                raise

            return AdjudicationResultView(
                decision_id=str(decision_id),
                task_id=str(task.id),
                task_code=task.task_code,
                action_taken="APPROVE",
                status="APPROVED",
                proposed_by=str(proposer_uuid),
                approved_by=str(a_uuid),
                decision_type=proposal.decision_type,
                adjudication_notes=request.adjudication_notes,
                evidence_snapshot=current_snapshot,
                is_active=False,
                identity_link_activated=False,
                adjudicated_at=now_dt,
            )

        # -------------------------------------------------------------------
        # Action: REJECT (allowed even when candidate has conflicts)
        # -------------------------------------------------------------------
        if request.action == AdjudicationAction.REJECT:
            if not request.rejection_reason or len(request.rejection_reason.strip()) < 5:
                raise ValueError("When rejecting a proposal, a detailed rejection_reason (>= 5 chars) is mandatory.")

            decision_id = uuid.uuid4()
            notes_text = f"REJECTED: {request.rejection_reason.strip()}. {request.adjudication_notes or ''}".strip()

            try:
                upd = session.execute(
                    update(ReviewTask)
                    .where(
                        and_(
                            ReviewTask.id == t_uuid,
                            ReviewTask.status.notin_(["RESOLVED", "CANCELLED"]),
                        )
                    )
                    .values(status="RESOLVED", updated_at=now_dt)
                )
                if upd.rowcount != 1:
                    raise RuntimeError(
                        f"Concurrent modification conflict: Task '{task.task_code}' was already adjudicated."
                    )

                decision = ReviewDecision(
                    id=decision_id,
                    review_task_id=t_uuid,
                    decision_type=proposal.decision_type,
                    proposed_by=proposer_uuid,
                    approved_by=a_uuid,
                    proposed_at=proposal.submitted_at,
                    approved_at=now_dt,
                    status="REJECTED",
                    is_active=False,
                    is_latest=True,
                    decision_rationale=proposal.decision_rationale,
                    adjudication_notes=notes_text,
                    evidence_snapshot=current_snapshot,
                    created_at=now_dt,
                )
                session.add(decision)
                session.flush()

                if pair is not None:
                    hold = new_pair_hold(session, pair, decision_id, now_dt)
                    if hold is not None:
                        session.add(hold)

                if task.candidate_cluster_id:
                    cluster = session.execute(
                        select(CandidateCluster).where(CandidateCluster.id == task.candidate_cluster_id)
                    ).scalar_one_or_none()
                    if cluster:
                        cluster.status = "REJECTED"
                        cluster.updated_at = now_dt

                self._record_audit(
                    session=session,
                    action="REJECT",
                    event_type="DECISION_REJECTED",
                    target_id=str(decision_id),
                    actor=approver_user.username,
                    actor_id=a_uuid,
                    details={
                        "task_id": str(task.id),
                        "task_code": task.task_code,
                        "proposal_id": proposal.proposal_id,
                        "decision_type": proposal.decision_type,
                        "proposed_by": str(proposer_uuid),
                        "approved_by": str(a_uuid),
                        "rejection_reason": request.rejection_reason.strip(),
                        "status": "REJECTED",
                        "identity_link_activated": False,
                    },
                )

                session.commit()
            except IntegrityError as exc:
                session.rollback()
                self._handle_decision_integrity_error(session, t_uuid, exc)
            except Exception:
                session.rollback()
                raise

            return AdjudicationResultView(
                decision_id=str(decision_id),
                task_id=str(task.id),
                task_code=task.task_code,
                action_taken="REJECT",
                status="REJECTED",
                proposed_by=str(proposer_uuid),
                approved_by=str(a_uuid),
                decision_type=proposal.decision_type,
                adjudication_notes=notes_text,
                evidence_snapshot=current_snapshot,
                is_active=False,
                identity_link_activated=False,
                adjudicated_at=now_dt,
            )

        raise ValueError(f"Unsupported adjudication action: {request.action}")

    @staticmethod
    def _handle_decision_integrity_error(
        session: Session,
        task_uuid: UUID,
        exc: IntegrityError,
    ) -> None:
        """Distinguish duplicate-decision IntegrityError (HTTP 409) from other constraint violations."""
        msg = str(getattr(exc, "orig", exc))
        lower_msg = msg.lower()
        pgcode = getattr(getattr(exc, "orig", None), "pgcode", None)

        if "chk_no_self_approval" in lower_msg:
            raise PermissionError("Self-approval violated database constraint chk_no_self_approval.") from exc

        is_dup_decision = (
            "uq_review_task_decision" in lower_msg
            or "review_decisions.review_task_id" in lower_msg
            or (
                pgcode == "23505"
                and session.execute(
                    select(ReviewDecision.id).where(ReviewDecision.review_task_id == task_uuid)
                ).scalar_one_or_none()
                is not None
            )
            or (
                "unique" in lower_msg
                and session.execute(
                    select(ReviewDecision.id).where(ReviewDecision.review_task_id == task_uuid)
                ).scalar_one_or_none()
                is not None
            )
        )
        if is_dup_decision:
            raise RuntimeError(
                f"Concurrent modification conflict: A decision already exists for ReviewTask '{task_uuid}'."
            ) from exc

        raise exc

    def get_decisions(
        self,
        session: Session,
        caller_user_id: Union[str, UUID],
        status_filter: Optional[str] = None,
        decision_type: Optional[str] = None,
        task_id: Optional[Union[str, UUID]] = None,
        candidate_pair_id: Optional[Union[str, UUID]] = None,
        page: int = 1,
        limit: int = 20,
    ) -> ReviewDecisionListResponse:
        """Query persisted ReviewDecisions from Database with server-side RBAC."""
        verify_active_db_user(
            session=session,
            user_id=caller_user_id,
            required_roles={"DATA_STEWARD", "APPROVER", "AUDITOR", "ADMINISTRATOR"},
            required_permissions={"RECORD_VIEW", "AUDIT_VIEW"},
        )

        stmt = (
            select(ReviewDecision, ReviewTask)
            .join(ReviewTask, ReviewDecision.review_task_id == ReviewTask.id)
        )
        conditions = []
        if status_filter:
            conditions.append(ReviewDecision.status == status_filter.strip().upper())
        if decision_type:
            conditions.append(ReviewDecision.decision_type == decision_type.strip().upper())
        if task_id:
            conditions.append(ReviewDecision.review_task_id == UUID(str(task_id)))
        if candidate_pair_id:
            conditions.append(ReviewTask.candidate_pair_id == UUID(str(candidate_pair_id)))

        if conditions:
            stmt = stmt.where(and_(*conditions))

        stmt = stmt.order_by(desc(ReviewDecision.created_at), desc(ReviewDecision.id))
        rows = session.execute(stmt).all()

        total_count = len(rows)
        offset = (page - 1) * limit
        paged_rows = rows[offset : offset + limit]
        total_pages = (total_count + limit - 1) // limit if limit > 0 else 1

        views = [
            self._serialize_decision_view(session, dec, task)
            for dec, task in paged_rows
        ]
        return ReviewDecisionListResponse(
            total_count=total_count,
            page=page,
            limit=limit,
            total_pages=total_pages,
            decisions=views,
        )

    def get_task_decision(
        self,
        session: Session,
        caller_user_id: Union[str, UUID],
        task_id: Union[str, UUID],
    ) -> ReviewDecisionView:
        """Retrieve persisted ReviewDecision for a specific ReviewTask."""
        verify_active_db_user(
            session=session,
            user_id=caller_user_id,
            required_roles={"DATA_STEWARD", "APPROVER", "AUDITOR", "ADMINISTRATOR"},
            required_permissions={"RECORD_VIEW", "AUDIT_VIEW"},
        )

        t_uuid = UUID(str(task_id))
        task = session.execute(select(ReviewTask).where(ReviewTask.id == t_uuid)).scalar_one_or_none()
        if task is None:
            raise LookupError(f"ReviewTask '{task_id}' not found.")

        dec = session.execute(
            select(ReviewDecision).where(ReviewDecision.review_task_id == t_uuid)
        ).scalar_one_or_none()
        if dec is None:
            raise LookupError(f"No ReviewDecision found for ReviewTask '{task_id}'.")

        return self._serialize_decision_view(session, dec, task)

    @staticmethod
    def _serialize_decision_view(
        session: Session,
        dec: ReviewDecision,
        task: ReviewTask,
    ) -> ReviewDecisionView:
        user_ids = [uid for uid in (dec.proposed_by, dec.approved_by) if uid is not None]
        user_map: Dict[UUID, str] = {}
        if user_ids:
            users = session.execute(
                select(User.id, User.username).where(User.id.in_(user_ids))
            ).all()
            user_map = {uid: uname for uid, uname in users}

        activated_count = session.execute(
            select(CanonicalMembership.id).where(CanonicalMembership.review_decision_id == dec.id).limit(1)
        ).scalars().first()
        identity_link_activated = activated_count is not None

        action_label = (
            "APPROVE"
            if dec.status == "APPROVED"
            else ("REJECT" if dec.status == "REJECTED" else dec.status)
        )

        return ReviewDecisionView(
            decision_id=str(dec.id),
            review_task_id=str(dec.review_task_id),
            task_code=task.task_code,
            candidate_pair_id=str(task.candidate_pair_id) if task.candidate_pair_id else None,
            candidate_cluster_id=str(task.candidate_cluster_id) if task.candidate_cluster_id else None,
            decision_type=dec.decision_type,
            action=action_label,
            status=dec.status,
            proposed_by=str(dec.proposed_by),
            proposed_by_username=user_map.get(dec.proposed_by),
            approved_by=str(dec.approved_by) if dec.approved_by else None,
            approved_by_username=user_map.get(dec.approved_by) if dec.approved_by else None,
            decision_rationale=dec.decision_rationale,
            adjudication_notes=dec.adjudication_notes,
            evidence_snapshot=dec.evidence_snapshot,
            is_active=dec.is_active,
            is_latest=dec.is_latest,
            identity_link_activated=identity_link_activated,
            proposed_at=dec.proposed_at,
            approved_at=dec.approved_at,
            created_at=dec.created_at,
        )

    def _record_audit(
        self,
        session: Session,
        action: str,
        event_type: str,
        target_id: str,
        actor: str,
        details: Dict[str, Any],
        actor_id: Optional[Union[str, UUID]] = None,
        *,
        target_type: str = "review_decisions",
    ) -> AuditEvent:
        """Append an auditable event with cryptographic hash chaining."""
        from backend.matching.matching_run_service import generate_event_hash

        now_dt = datetime.now(timezone.utc)
        last_row = session.execute(
            select(AuditEvent.event_hash, AuditEvent.created_at)
            .where(
                AuditEvent.target_entity_type == target_type,
                AuditEvent.target_entity_id == target_id,
            )
            .order_by(desc(AuditEvent.created_at), desc(AuditEvent.id))
            .limit(1)
        ).first()
        last_event = last_row[0] if last_row else None
        if last_row and last_row[1] is not None:
            last_ts = last_row[1] if last_row[1].tzinfo else last_row[1].replace(tzinfo=timezone.utc)
            if now_dt <= last_ts:
                now_dt = last_ts + timedelta(microseconds=1)

        evt_hash = generate_event_hash(
            previous_hash=last_event,
            event_type=event_type,
            action=action,
            target_type=target_type,
            target_id=target_id,
            timestamp_str=now_dt.isoformat(),
            payload=details,
        )

        audit_rec = AuditEvent(
            id=uuid.uuid4(),
            event_type=event_type,
            actor_id=UUID(str(actor_id)) if actor_id else None,
            actor_username=actor,
            target_entity_type=target_type,
            target_entity_id=target_id,
            action=action,
            details_payload=details,
            previous_event_hash=last_event,
            event_hash=evt_hash,
            created_at=now_dt,
        )
        session.add(audit_rec)
        session.flush()
        return audit_rec
