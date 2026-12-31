"""Maker Proposal Service for SongNhat CRM Review Workflow.

Sub-milestone: P2.4.4 / W06 Phase 2B - Maker Proposal & Pending Queue
Module: backend.review.proposal_service

Key Responsibilities:
1. Proposal Submission by Data Steward (Maker):
   - Submits formal proposals for 4 decision categories:
     * DUPLICATE (Same Entity)
     * RELATED (Related but Distinct with relationship type)
     * DISTINCT (Different Entities)
     * INSUFFICIENT_EVIDENCE (Needs additional evidence)
2. Server-Side DB RBAC & Safety Guardrails:
   - Verifies active DB User & role DATA_STEWARD/ADMINISTRATOR (never trusts client proposer_id/role).
   - Validates evidence_refs strictly belong to the candidate under review.
   - Prohibits DUPLICATE proposal when unresolved conflicts, MUST_NOT_MERGE, or PAIR-002 mismatch exist.
   - Builds authoritative server-side evidence snapshot & SHA-256 fingerprint from Database.
3. Audit Trail & Persistence:
   - Emits PROPOSAL_SUBMITTED audit event with SHA-256 hash chaining & actor_id.
   - Persists ReviewTask linkage without auto-activating CanonicalEntity/CanonicalMembership.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Any, Dict, List, Optional, Union
from uuid import UUID

from pydantic import BaseModel, Field, field_validator
from sqlalchemy import and_, desc, select
from sqlalchemy.orm import Session

from backend.canonical.snapshot_transactions import reserve_sqlite_writer
from backend.models.governance import AuditEvent
from backend.models.matching import CandidatePair, CandidatePairEvidence
from backend.models.review import CandidateCluster, ReviewDecision, ReviewTask
from backend.review.cluster_service import ClusterService
from backend.review.evidence_snapshot import (
    build_task_evidence_snapshot,
    check_pair_duplicate_safety,
    verify_active_db_user,
)
from backend.review.pair_protection import HOLD_LOST_BLOCKER, PAIR_LOST_BLOCKER, PAIR_ON_HOLD, held_review_task, pair_is_held
from backend.review.queue_service import ReviewQueueService
from backend.review.security import verify_independent_approver
from backend.review.snapshots import ReviewedSnapshot, capture_review_snapshot
from backend.review.task_transactions import (
    PROPOSAL_SUPERSEDED,
    active_pair_tasks,
    last_review_deferral,
    latest_task_proposal_event,
    lock_review_task,
    pair_task_was_refreshed,
)

logger = logging.getLogger(__name__)


class ProposalDecisionType(str, Enum):
    DUPLICATE = "DUPLICATE"
    RELATED = "RELATED"
    DISTINCT = "DISTINCT"
    INSUFFICIENT_EVIDENCE = "INSUFFICIENT_EVIDENCE"


class RelationshipType(str, Enum):
    PARENT_SUBSIDIARY = "PARENT_SUBSIDIARY"
    HEADQUARTERS_BRANCH = "HEADQUARTERS_BRANCH"
    COMPANY_AFFILIATION = "COMPANY_AFFILIATION"
    LEGAL_REPRESENTATIVE = "LEGAL_REPRESENTATIVE"


class ProposalSubmissionRequest(BaseModel):
    """Payload contract for submitting a Maker review proposal."""

    task_id: str
    decision_type: ProposalDecisionType
    decision_rationale: str = Field(min_length=5, description="Detailed business reason for proposal")
    relationship_type: Optional[RelationshipType] = None
    evidence_refs: Optional[List[str]] = None
    expected_candidate_version: Optional[int] = None
    evidence_snapshot: Optional[Dict[str, Any]] = None

    @field_validator("decision_rationale", mode="before")
    @classmethod
    def _validate_rationale_non_blank(cls, v: Any) -> str:
        if not isinstance(v, str) or len(v.strip()) < 5:
            raise ValueError("decision_rationale must contain at least 5 non-whitespace characters.")
        return v.strip()


class CandidateProposalRequest(BaseModel):
    """Payload contract for submitting a Maker proposal directly by candidate_pair_id."""

    decision_type: ProposalDecisionType
    decision_rationale: str = Field(min_length=5, description="Detailed business reason for proposal")
    relationship_type: Optional[RelationshipType] = None
    evidence_refs: Optional[List[str]] = None
    expected_candidate_version: Optional[int] = None
    priority: str = "MEDIUM"

    @field_validator("decision_rationale", mode="before")
    @classmethod
    def _validate_rationale_non_blank(cls, v: Any) -> str:
        if not isinstance(v, str) or len(v.strip()) < 5:
            raise ValueError("decision_rationale must contain at least 5 non-whitespace characters.")
        return v.strip()


class ProposalView(BaseModel):
    """Active proposal information associated with a review task."""

    proposal_id: str
    task_id: str
    task_code: str
    candidate_pair_id: Optional[str] = None
    candidate_cluster_id: Optional[str] = None
    proposer_id: str
    proposer_username: str
    decision_type: str
    relationship_type: Optional[str] = None
    decision_rationale: str
    evidence_snapshot: Optional[Dict[str, Any]] = None
    submitted_at: datetime
    reviewed_snapshot: Optional[ReviewedSnapshot] = Field(default=None, exclude=True, repr=False)


class PendingProposalItemView(BaseModel):
    """Pending proposal view for Approver Pending Queue."""

    proposal_id: str
    task_id: str
    task_code: str
    task_type: str
    task_status: str
    priority: str
    candidate_pair_id: Optional[str] = None
    candidate_cluster_id: Optional[str] = None
    entity_pool: Optional[str] = None
    proposer_id: str
    proposer_username: str
    decision_type: str
    relationship_type: Optional[str] = None
    decision_rationale: str
    evidence_snapshot: Optional[Dict[str, Any]] = None
    submitted_at: datetime
    can_current_user_approve: bool
    is_evidence_stale: bool
    has_unresolved_conflict: bool


class PendingProposalQueueResponse(BaseModel):
    """Paginated pending proposals waiting for independent Approver adjudication."""

    total_count: int
    page: int
    limit: int
    total_pages: int
    proposals: List[PendingProposalItemView] = Field(default_factory=list)


class ProposalService:
    """Service handling Maker proposal creation, validation, evidence linking, and audit."""

    def submit_proposal_for_candidate(
        self,
        session: Session,
        candidate_pair_id: Union[str, UUID],
        request: CandidateProposalRequest,
        proposer_user_id: Union[str, UUID],
        actor_username: str,
    ) -> ProposalView:
        """Create or reuse the single ReviewTask for a CandidatePair and submit a Maker proposal."""
        try:
            return self._submit_proposal_for_candidate(
                session, candidate_pair_id, request, proposer_user_id, actor_username,
            )
        except Exception:
            session.rollback()
            raise

    def _submit_proposal_for_candidate(
        self,
        session: Session,
        candidate_pair_id: Union[str, UUID],
        request: CandidateProposalRequest,
        proposer_user_id: Union[str, UUID],
        actor_username: str,
    ) -> ProposalView:
        reserve_sqlite_writer(session)
        actor, _, _ = verify_active_db_user(
            session=session,
            user_id=proposer_user_id,
            required_roles={"DATA_STEWARD", "ADMINISTRATOR"},
            required_permissions={"DECISION_PROPOSE"},
            enforce_configured_permissions=True,
        )

        p_uuid = UUID(str(candidate_pair_id))
        task = ReviewQueueService().resolve_pair_task(
            session, p_uuid, request.priority or "MEDIUM", actor.username, actor_id=actor.id,
            require_requested_assessment=True,
        )
        if task.candidate_pair_id != p_uuid:
            raise RuntimeError("The review task uses a different assessment. Reload the candidate before submitting.")

        wrapped_req = ProposalSubmissionRequest(
            task_id=str(task.id),
            decision_type=request.decision_type,
            decision_rationale=request.decision_rationale,
            relationship_type=request.relationship_type,
            evidence_refs=request.evidence_refs,
            expected_candidate_version=request.expected_candidate_version,
        )
        return self._submit_proposal(
            session=session,
            request=wrapped_req,
            proposer_user_id=proposer_user_id,
            actor_username=actor_username,
            reviewed_candidate_id=p_uuid,
        )

    def submit_proposal(
        self,
        session: Session,
        request: ProposalSubmissionRequest,
        proposer_user_id: Union[str, UUID],
        actor_username: str,
    ) -> ProposalView:
        """
        Submit a formal proposal for a ReviewTask by an active Data Steward.
        Raises:
        - PermissionError (403): inactive/revoked user or lacks DATA_STEWARD/ADMINISTRATOR.
        - LookupError (404): ReviewTask not found.
        - RuntimeError (409): closed task, existing decision, stale version, or conflict guardrail.
        - ValueError (400): invalid inputs or evidence_refs not belonging to candidate.
        """
        try:
            return self._submit_proposal(session, request, proposer_user_id, actor_username)
        except Exception:
            session.rollback()
            raise

    def _submit_proposal(
        self,
        session: Session,
        request: ProposalSubmissionRequest,
        proposer_user_id: Union[str, UUID],
        actor_username: str,
        *,
        reviewed_candidate_id: UUID | None = None,
    ) -> ProposalView:
        reserve_sqlite_writer(session)
        db_user, db_roles, _ = verify_active_db_user(
            session=session,
            user_id=proposer_user_id,
            required_roles={"DATA_STEWARD", "ADMINISTRATOR"},
            required_permissions={"DECISION_PROPOSE"},
            enforce_configured_permissions=True,
        )

        try:
            t_uuid = UUID(str(request.task_id))
        except ValueError:
            raise ValueError(f"Invalid task_id UUID: '{request.task_id}'.")

        task = lock_review_task(session, t_uuid)
        if not task:
            raise LookupError(f"ReviewTask '{request.task_id}' not found.")
        if task.task_type == "CORRECTION_REVIEW":
            raise RuntimeError("W08 CORRECTION_REVIEW tasks must use POST /api/review/corrections.")

        if (
            task.status == "IN_PROGRESS"
            and task.assigned_to is not None
            and task.assigned_to != db_user.id
            and "ADMINISTRATOR" not in db_roles
        ):
            raise PermissionError(
                f"Access denied: ReviewTask '{task.task_code}' is currently assigned to another Data Steward."
            )

        if task.status in ("RESOLVED", "CANCELLED"):
            raise RuntimeError(f"Cannot submit proposal: Task '{task.task_code}' is already {task.status}.")

        if task.candidate_pair_id:
            pair = session.get(CandidatePair, task.candidate_pair_id, populate_existing=True)
            if pair.proposed_category == HOLD_LOST_BLOCKER:
                raise RuntimeError(PAIR_LOST_BLOCKER)
            if pair_is_held(session, pair):
                raise RuntimeError(PAIR_ON_HOLD)
            active = active_pair_tasks(session, pair)
            if active and active[0][0].id != task.id:
                raise RuntimeError("This task was superseded by another review of the same pair.")

        existing_decision = session.execute(
            select(ReviewDecision).where(ReviewDecision.review_task_id == t_uuid)
        ).scalar_one_or_none()
        if existing_decision is not None:
            if existing_decision.status == "DEFERRED":
                raise ValueError("A historical deferred decision occupies this task. A reviewed transition is required.")
            raise RuntimeError(
                f"Cannot submit proposal: Task '{task.task_code}' already has a final ReviewDecision."
            )
        deferral = last_review_deferral(session, t_uuid) if task.status == "DEFERRED" else None

        # Validate evidence_refs belong to this candidate pair
        validated_refs: List[str] = []
        if request.evidence_refs:
            if not task.candidate_pair_id:
                raise ValueError("evidence_refs can only be validated for candidate pair review tasks.")
            ref_uuids: List[UUID] = []
            for raw_ref in request.evidence_refs:
                try:
                    ref_uuids.append(UUID(str(raw_ref)))
                except ValueError:
                    raise ValueError(f"Invalid evidence reference UUID: '{raw_ref}'.")
            unique_ref_uuids = list(dict.fromkeys(ref_uuids))
            matched_refs = session.execute(
                select(CandidatePairEvidence.id).where(
                    and_(
                        CandidatePairEvidence.candidate_pair_id == task.candidate_pair_id,
                        CandidatePairEvidence.id.in_(unique_ref_uuids),
                    )
                )
            ).scalars().all()
            if len(matched_refs) != len(unique_ref_uuids):
                raise ValueError(
                    "Invalid evidence_refs: one or more evidence IDs do not belong to the candidate under review."
                )
            validated_refs = [str(uid) for uid in unique_ref_uuids]

        # If RELATED is selected, relationship_type must be specified
        if request.decision_type == ProposalDecisionType.RELATED and not request.relationship_type:
            raise ValueError("When proposing RELATED, relationship_type must be explicitly provided.")

        # Build authoritative server-side evidence snapshot from DB
        server_snapshot = build_task_evidence_snapshot(session, task, lock_cluster=True)
        freshness = server_snapshot.get("matching_evidence_freshness")
        if freshness is not None and not freshness.get("is_fresh", False):
            blocker = "; ".join(freshness.get("reasons") or []) or "Matching evidence is stale."
            raise RuntimeError(
                "Proposal held because source evidence is stale: " + blocker
            )
        reviewed_snapshot = capture_review_snapshot(session, task, cluster_snapshot=server_snapshot)
        if task.candidate_cluster_id and reviewed_snapshot is None:
            status = server_snapshot["cluster_evidence_status"].lower()
            raise RuntimeError(f"Proposal held because evidence from the reviewed matching run is {status}.")

        # Verify client-supplied version/fingerprint expectations against DB (never trust blindly)
        if request.expected_candidate_version is not None:
            current_ver = server_snapshot.get("candidate_version")
            if current_ver != request.expected_candidate_version:
                raise RuntimeError(
                    f"Stale candidate version: expected {request.expected_candidate_version}, found {current_ver}."
                )

        client_fp = None
        if request.evidence_snapshot:
            client_ver = request.evidence_snapshot.get("candidate_version")
            if client_ver is None:
                client_ver = request.evidence_snapshot.get("pair_version")
            if client_ver is not None and server_snapshot.get("candidate_version") is not None:
                if int(client_ver) != int(server_snapshot["candidate_version"]):
                    raise RuntimeError(
                        f"Stale snapshot candidate_version: client sent {client_ver}, "
                        f"DB has {server_snapshot['candidate_version']}."
                    )
            client_fp = request.evidence_snapshot.get("snapshot_fingerprint")
            if client_fp is not None and client_fp != server_snapshot["snapshot_fingerprint"]:
                raise RuntimeError(
                    "Stale snapshot_fingerprint: candidate or evidence has changed in Database."
                )

        if (task.candidate_pair_id and reviewed_candidate_id is None and not validated_refs
                and not client_fp and pair_task_was_refreshed(session, task.id)):
            raise RuntimeError("Review the refreshed assessment and reference its current evidence before submitting.")

        if validated_refs:
            server_snapshot["evidence_refs"] = validated_refs

        # Enforce same-entity conflict guardrails for DUPLICATE proposals
        if request.decision_type == ProposalDecisionType.DUPLICATE:
            if task.candidate_pair_id:
                is_safe, conflict_reasons = check_pair_duplicate_safety(session, task.candidate_pair_id)
                if not is_safe:
                    raise RuntimeError(
                        "Cannot propose DUPLICATE due to unresolved safety constraints: "
                        + "; ".join(conflict_reasons)
                    )
            elif task.candidate_cluster_id:
                val_res = ClusterService().validate_cluster_transitive_consistency(
                    session=session,
                    cluster_id=task.candidate_cluster_id,
                )
                if not val_res.is_valid:
                    raise RuntimeError(
                        "Cannot propose DUPLICATE on cluster with transitive contradiction: "
                        + "; ".join(val_res.reasons)
                    )

        now_dt = datetime.now(timezone.utc)
        proposal_id = str(uuid.uuid4())
        try:
            previous = latest_task_proposal_event(session, task.id) if task.candidate_pair_id else None
            if previous and previous.event_type == "PROPOSAL_SUBMITTED":
                prior_snapshot = previous.details_payload.get("evidence_snapshot") or {}
                if prior_snapshot.get("snapshot_fingerprint") != server_snapshot["snapshot_fingerprint"]:
                    self._record_audit(
                        session=session, action="UPDATE", event_type=PROPOSAL_SUPERSEDED,
                        target_id=str(task.id), actor=db_user.username, actor_id=db_user.id,
                        details={
                            "proposal_id": previous.details_payload.get("proposal_id", str(previous.id)),
                            "candidate_pair_id": str(task.candidate_pair_id),
                            "reason": "The Maker reviewed changed evidence before resubmitting.",
                        },
                    )
            task.assigned_to = db_user.id
            task.status = "IN_PROGRESS"
            task.updated_at = now_dt

            proposal_payload = {
                "proposal_id": proposal_id,
                "task_id": str(task.id),
                "task_code": task.task_code,
                "candidate_pair_id": str(task.candidate_pair_id) if task.candidate_pair_id else None,
                "candidate_cluster_id": str(task.candidate_cluster_id) if task.candidate_cluster_id else None,
                "proposer_id": str(db_user.id),
                "proposer_username": db_user.username,
                "decision_type": request.decision_type.value,
                "relationship_type": request.relationship_type.value if request.relationship_type else None,
                "decision_rationale": request.decision_rationale,
                "evidence_refs": validated_refs,
                "evidence_snapshot": server_snapshot,
                "submitted_at": now_dt.isoformat(),
            }
            if reviewed_snapshot is not None:
                proposal_payload["reviewed_snapshot"] = reviewed_snapshot.model_dump(mode="json")
            if deferral is not None:
                proposal_payload["resumed_from_proposal_id"] = deferral["proposal_id"]

            self._record_audit(
                session=session,
                action="PROPOSE",
                event_type="PROPOSAL_SUBMITTED",
                target_id=str(task.id),
                actor=db_user.username,
                actor_id=db_user.id,
                details=proposal_payload,
            )

            session.commit()
        except Exception:
            session.rollback()
            raise

        return ProposalView(
            proposal_id=proposal_id,
            task_id=str(task.id),
            task_code=task.task_code,
            candidate_pair_id=str(task.candidate_pair_id) if task.candidate_pair_id else None,
            candidate_cluster_id=str(task.candidate_cluster_id) if task.candidate_cluster_id else None,
            proposer_id=str(db_user.id),
            proposer_username=db_user.username,
            decision_type=request.decision_type.value,
            relationship_type=request.relationship_type.value if request.relationship_type else None,
            decision_rationale=request.decision_rationale,
            evidence_snapshot=server_snapshot,
            submitted_at=now_dt,
            reviewed_snapshot=reviewed_snapshot,
        )

    def get_active_proposal(
        self,
        session: Session,
        task_id: Union[str, UUID],
    ) -> Optional[ProposalView]:
        """Fetch the active proposal, accounting for later review transitions."""
        t_uuid = UUID(str(task_id))
        task = session.execute(select(ReviewTask).where(ReviewTask.id == t_uuid)).scalar_one_or_none()
        audit = latest_task_proposal_event(session, t_uuid)

        if not audit or audit.event_type != "PROPOSAL_SUBMITTED":
            return None

        details = audit.details_payload or {}
        reviewed_snapshot = details.get("reviewed_snapshot")
        return ProposalView(
            proposal_id=details.get("proposal_id", str(audit.id)),
            task_id=details.get("task_id", str(t_uuid)),
            task_code=details.get("task_code", task.task_code if task else ""),
            candidate_pair_id=details.get(
                "candidate_pair_id",
                str(task.candidate_pair_id) if task and task.candidate_pair_id else None,
            ),
            candidate_cluster_id=details.get(
                "candidate_cluster_id",
                str(task.candidate_cluster_id) if task and task.candidate_cluster_id else None,
            ),
            proposer_id=details.get("proposer_id", str(audit.actor_id) if audit.actor_id else ""),
            proposer_username=details.get("proposer_username", audit.actor_username),
            decision_type=details.get("decision_type", "DUPLICATE"),
            relationship_type=details.get("relationship_type"),
            decision_rationale=details.get("decision_rationale", ""),
            evidence_snapshot=details.get("evidence_snapshot"),
            submitted_at=audit.created_at,
            reviewed_snapshot=reviewed_snapshot,
        )

    def get_pending_proposals(
        self,
        session: Session,
        approver_user_id: Union[str, UUID],
        page: int = 1,
        limit: int = 20,
        entity_pool: Optional[str] = None,
        decision_type: Optional[str] = None,
        exclude_own_proposals: bool = False,
    ) -> PendingProposalQueueResponse:
        """Retrieve pending proposals waiting for independent Approver adjudication."""
        db_approver, _, _ = verify_active_db_user(
            session=session,
            user_id=approver_user_id,
            required_roles={"APPROVER", "ADMINISTRATOR"},
            required_permissions={"DECISION_APPROVE"},
            enforce_configured_permissions=True,
        )

        # SEC 03: Tenant isolation — if approver belongs to a tenant with source bindings,
        # restrict pending proposals strictly to pairs belonging to that tenant's sources.
        from backend.models.access_control import TenantMembership, TenantSourceBinding
        from backend.models.intake import SourceRecord

        approver_tenant_ids = [
            row[0]
            for row in session.execute(
                select(TenantMembership.tenant_id).where(
                    TenantMembership.user_id == db_approver.id,
                )
            ).all()
        ]
        allowed_source_ids: Optional[set] = None
        if approver_tenant_ids:
            bound_sources = set(
                session.execute(
                    select(TenantSourceBinding.source_system_id).where(
                        TenantSourceBinding.tenant_id.in_(approver_tenant_ids)
                    )
                ).scalars().all()
            )
            if bound_sources:
                allowed_source_ids = bound_sources

        # Tasks not RESOLVED/CANCELLED that do not yet have a ReviewDecision row
        decided_task_ids = set(
            session.execute(select(ReviewDecision.review_task_id)).scalars().all()
        )
        open_tasks = session.execute(
            select(ReviewTask)
            .where(
                ReviewTask.status.in_(["IN_PROGRESS", "ESCALATED", "OPEN"]),
                ~held_review_task(session),
                ReviewTask.task_type != "CORRECTION_REVIEW",
            )
            .order_by(
                desc(ReviewTask.priority == "HIGH"),
                desc(ReviewTask.priority == "MEDIUM"),
                desc(ReviewTask.updated_at),
            )
        ).scalars().all()

        pending_items: List[PendingProposalItemView] = []
        pool_filter = entity_pool.upper() if entity_pool else None
        decision_filter = decision_type.upper() if decision_type else None

        for task in open_tasks:
            if task.id in decided_task_ids:
                continue

            proposal = self.get_active_proposal(session, task.id)
            if proposal is None:
                continue

            if decision_filter and proposal.decision_type.upper() != decision_filter:
                continue

            if exclude_own_proposals and not verify_independent_approver(
                proposal.proposer_id, db_approver.id
            ):
                continue

            item_pool: Optional[str] = None
            has_conflict = False
            if task.candidate_pair_id:
                pair = session.execute(
                    select(CandidatePair).where(CandidatePair.id == task.candidate_pair_id)
                ).scalar_one_or_none()
                if allowed_source_ids is not None and pair is not None:
                    left_src_id = session.execute(
                        select(SourceRecord.source_system_id).where(SourceRecord.id == pair.left_source_record_id)
                    ).scalar_one_or_none()
                    if left_src_id not in allowed_source_ids:
                        continue
                item_pool = pair.entity_type if pair else None
                is_safe, _ = check_pair_duplicate_safety(session, task.candidate_pair_id)
                has_conflict = not is_safe
            elif task.candidate_cluster_id:
                cluster = session.execute(
                    select(CandidateCluster).where(CandidateCluster.id == task.candidate_cluster_id)
                ).scalar_one_or_none()
                item_pool = cluster.entity_pool if cluster else None
                val_res = ClusterService().validate_cluster_transitive_consistency(
                    session, task.candidate_cluster_id
                )
                has_conflict = not val_res.is_valid

            if pool_filter and item_pool != pool_filter:
                continue

            # Compare current DB fingerprint against proposal snapshot fingerprint
            snap = proposal.evidence_snapshot or {}
            prop_fp = snap.get("snapshot_fingerprint")
            is_stale = True
            if prop_fp:
                try:
                    current_snap = build_task_evidence_snapshot(session, task)
                    is_stale = current_snap.get("snapshot_fingerprint") != prop_fp
                except ValueError:
                    is_stale = True

            can_approve = verify_independent_approver(proposal.proposer_id, db_approver.id)

            pending_items.append(
                PendingProposalItemView(
                    proposal_id=proposal.proposal_id,
                    task_id=str(task.id),
                    task_code=task.task_code,
                    task_type=task.task_type,
                    task_status=task.status,
                    priority=task.priority,
                    candidate_pair_id=str(task.candidate_pair_id) if task.candidate_pair_id else None,
                    candidate_cluster_id=str(task.candidate_cluster_id) if task.candidate_cluster_id else None,
                    entity_pool=item_pool,
                    proposer_id=proposal.proposer_id,
                    proposer_username=proposal.proposer_username,
                    decision_type=proposal.decision_type,
                    relationship_type=proposal.relationship_type,
                    decision_rationale=proposal.decision_rationale,
                    evidence_snapshot=proposal.evidence_snapshot,
                    submitted_at=proposal.submitted_at,
                    can_current_user_approve=can_approve,
                    is_evidence_stale=is_stale,
                    has_unresolved_conflict=has_conflict,
                )
            )

        total_count = len(pending_items)
        offset = (page - 1) * limit
        paged = pending_items[offset : offset + limit]
        total_pages = (total_count + limit - 1) // limit if limit > 0 else 1

        return PendingProposalQueueResponse(
            total_count=total_count,
            page=page,
            limit=limit,
            total_pages=total_pages,
            proposals=paged,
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
    ) -> AuditEvent:
        """Append an auditable event with cryptographic hash chaining."""
        from backend.matching.matching_run_service import generate_event_hash

        now_dt = datetime.now(timezone.utc)
        last_row = session.execute(
            select(AuditEvent.event_hash, AuditEvent.created_at)
            .where(
                AuditEvent.target_entity_type == "review_tasks",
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
            target_type="review_tasks",
            target_id=target_id,
            timestamp_str=now_dt.isoformat(),
            payload=details,
        )

        audit_rec = AuditEvent(
            id=uuid.uuid4(),
            event_type=event_type,
            actor_id=UUID(str(actor_id)) if actor_id else None,
            actor_username=actor,
            target_entity_type="review_tasks",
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
