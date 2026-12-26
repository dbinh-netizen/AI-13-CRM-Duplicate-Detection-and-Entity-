"""RESTful API Endpoints for SongNhat CRM Review Workflow & Maker-Checker Engine.

Sub-milestones: P2.4.3, P2.4.4, P2.4.5, P2.4.6, P2.4.7
Module: backend.api.review_routes
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session

from backend.api.canonical_schemas import (
    W08CorrectionAdjudicateRequest,
    W08CorrectionAdjudicateResponse,
    W08CorrectionCreateRequest,
    W08CorrectionProposalView,
    W08CorrectionQueueResponse,
)
from backend.canonical.correction_service import (
    CorrectionAuthError,
    CorrectionConflictError,
    CorrectionNotFoundError,
    CorrectionRevokedError,
    CorrectionValidationError,
    W08CorrectionService,
)
from backend.database import get_db
from backend.review.approval_service import (
    AdjudicationAction,
    AdjudicationRequest,
    AdjudicationResultView,
    ApprovalService,
    ReviewDecisionListResponse,
    ReviewDecisionView,
)
from backend.review.cluster_service import (
    ClusterDetailView,
    ClusterService,
    ClusterValidationResult,
)
from backend.review.evidence_snapshot import ActorRevokedError, verify_active_db_user
from backend.review.proposal_service import (
    CandidateProposalRequest,
    PendingProposalQueueResponse,
    ProposalDecisionType,
    ProposalService,
    ProposalSubmissionRequest,
    ProposalView,
    RelationshipType,
)
from backend.review.queue_service import (
    QueueResponse,
    ReviewQueueService,
    TaskFilterParams,
    TaskSummaryView,
)
from backend.review.resolution_service import (
    ConflictItem,
    LegacyResolutionConflict,
    ResolutionService,
    SplitClusterRequest,
    SplitClusterResult,
    UnlinkPairRequest,
)
from backend.review.security import (
    UserContext,
    get_current_user,
    require_permission,
    require_role,
)

router = APIRouter(prefix="/review", tags=["Review Workflow & Maker-Checker Engine"])

queue_service = ReviewQueueService()
cluster_service = ClusterService()
proposal_service = ProposalService()
approval_service = ApprovalService(proposal_service=proposal_service, cluster_service=cluster_service)
resolution_service = ResolutionService()
correction_service = W08CorrectionService()


# ---------------------------------------------------------------------------
# 1. Review Queue & Task Assignment Endpoints (P2.4.3)
# ---------------------------------------------------------------------------

@router.get("/queue", response_model=QueueResponse)
def get_review_queue(
    status_filter: Optional[str] = Query(None, alias="status"),
    task_type: Optional[str] = Query(None),
    priority: Optional[str] = Query(None),
    assigned_to: Optional[str] = Query(None),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    user: UserContext = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Retrieve filtered and paginated review task queue."""
    try:
        verify_active_db_user(
            session=db,
            user_id=user.user_id,
            required_roles={"DATA_STEWARD", "APPROVER", "AUDITOR", "ADMINISTRATOR"},
            required_permissions={"TASK_REVIEW", "RECORD_VIEW", "AUDIT_VIEW"},
        )
    except PermissionError as e:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(e))

    filters = TaskFilterParams(
        status=status_filter,
        task_type=task_type,
        priority=priority,
        assigned_to=assigned_to,
        page=page,
        limit=limit,
    )
    return queue_service.get_queue(db, filters)


@router.post("/tasks/{task_id}/assign")
def assign_review_task(
    task_id: str,
    user_id: Optional[str] = None,
    user: UserContext = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Assign or claim review task for Data Steward (Optimistic Locking)."""
    # If user_id not provided, assign to self
    target_user_id = user_id or user.user_id
    try:
        task = queue_service.assign_task(
            session=db,
            task_id=task_id,
            user_id=target_user_id,
            actor_username=user.username,
            actor_user_id=user.user_id,
        )
        return {"status": "SUCCESS", "task_id": str(task.id), "assigned_to": str(task.assigned_to)}
    except PermissionError as e:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(e))
    except LookupError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except RuntimeError as e:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))


@router.post("/tasks/{task_id}/release")
def release_review_task(
    task_id: str,
    user: UserContext = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Release claimed review task back to the OPEN queue."""
    try:
        task = queue_service.release_task(
            session=db,
            task_id=task_id,
            actor_username=user.username,
            actor_user_id=user.user_id,
        )
        return {"status": "SUCCESS", "task_id": str(task.id), "task_status": task.status}
    except PermissionError as e:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(e))
    except LookupError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except RuntimeError as e:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))


# ---------------------------------------------------------------------------
# 2. Maker Proposal Submission Endpoints (P2.4.4 / W06 Phase 2B)
# ---------------------------------------------------------------------------

@router.post("/tasks/{task_id}/proposal", response_model=ProposalView)
def submit_maker_proposal(
    task_id: str,
    request: ProposalSubmissionRequest,
    user: UserContext = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Submit formal decision proposal by Data Steward (Maker)."""
    if str(task_id) != str(request.task_id):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Path task_id does not match payload task_id.")
    try:
        proposal = proposal_service.submit_proposal(
            session=db,
            request=request,
            proposer_user_id=user.user_id,
            actor_username=user.username,
        )
        return proposal
    except PermissionError as e:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(e))
    except LookupError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except RuntimeError as e:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))


@router.post("/candidates/{candidate_id}/proposal", response_model=ProposalView)
def submit_candidate_proposal(
    candidate_id: str,
    request: CandidateProposalRequest,
    user: UserContext = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Create or reuse ReviewTask for a CandidatePair and submit a Maker proposal."""
    try:
        return proposal_service.submit_proposal_for_candidate(
            session=db,
            candidate_pair_id=candidate_id,
            request=request,
            proposer_user_id=user.user_id,
            actor_username=user.username,
        )
    except PermissionError as e:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(e))
    except LookupError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except RuntimeError as e:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))


@router.get("/tasks/{task_id}/proposal", response_model=Optional[ProposalView])
def get_task_active_proposal(
    task_id: str,
    user: UserContext = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Get active pending proposal associated with a ReviewTask."""
    try:
        verify_active_db_user(
            session=db,
            user_id=user.user_id,
            required_roles={"DATA_STEWARD", "APPROVER", "AUDITOR", "ADMINISTRATOR"},
            required_permissions={"TASK_REVIEW", "RECORD_VIEW", "AUDIT_VIEW"},
        )
        return proposal_service.get_active_proposal(db, task_id)
    except PermissionError as e:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))


@router.get("/proposals/pending", response_model=PendingProposalQueueResponse)
def get_pending_proposals_queue(
    entity_pool: Optional[str] = Query(None),
    decision_type: Optional[str] = Query(None),
    exclude_own_proposals: bool = Query(False),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    user: UserContext = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Retrieve pending Maker proposals awaiting independent Approver adjudication."""
    try:
        return proposal_service.get_pending_proposals(
            session=db,
            approver_user_id=user.user_id,
            page=page,
            limit=limit,
            entity_pool=entity_pool,
            decision_type=decision_type,
            exclude_own_proposals=exclude_own_proposals,
        )
    except PermissionError as e:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))


# ---------------------------------------------------------------------------
# 3. Independent Checker Approval & Decision Query Endpoints (P2.4.5 / W06)
# ---------------------------------------------------------------------------

@router.post("/tasks/{task_id}/adjudicate", response_model=AdjudicationResultView)
def adjudicate_checker_decision(
    task_id: str,
    request: AdjudicationRequest,
    user: UserContext = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Adjudicate a review task under strict Dual Control (Maker-Checker).
    Enforces that Approver is strictly distinct from Proposer (proposer <> approver).
    """
    if str(task_id) != str(request.task_id):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Path task_id does not match payload task_id.")
    try:
        result = approval_service.adjudicate_task(
            session=db,
            request=request,
            approver_user_id=user.user_id,
            actor_username=user.username,
        )
        return result
    except PermissionError as e:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(e))
    except LookupError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except RuntimeError as e:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))


@router.get("/decisions", response_model=ReviewDecisionListResponse)
def list_review_decisions(
    status_filter: Optional[str] = Query(None, alias="status"),
    decision_type: Optional[str] = Query(None),
    task_id: Optional[str] = Query(None),
    candidate_pair_id: Optional[str] = Query(None),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    user: UserContext = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """List persisted ReviewDecisions directly from Database."""
    try:
        return approval_service.get_decisions(
            session=db,
            caller_user_id=user.user_id,
            status_filter=status_filter,
            decision_type=decision_type,
            task_id=task_id,
            candidate_pair_id=candidate_pair_id,
            page=page,
            limit=limit,
        )
    except PermissionError as e:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))


@router.get("/tasks/{task_id}/decision", response_model=ReviewDecisionView)
def get_review_task_decision(
    task_id: str,
    user: UserContext = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Retrieve persisted ReviewDecision for a specific ReviewTask."""
    try:
        return approval_service.get_task_decision(
            session=db,
            caller_user_id=user.user_id,
            task_id=task_id,
        )
    except PermissionError as e:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(e))
    except LookupError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))


# ---------------------------------------------------------------------------
# 4. Cluster Management, Split, Unlink & Conflict Endpoints (P2.4.2 & P2.4.6)
# ---------------------------------------------------------------------------

@router.get("/clusters/{cluster_id}", response_model=ClusterDetailView)
def get_cluster_details(
    cluster_id: str,
    user: UserContext = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Retrieve comprehensive candidate cluster details and members."""
    try:
        verify_active_db_user(
            session=db,
            user_id=user.user_id,
            required_roles={"DATA_STEWARD", "APPROVER", "AUDITOR", "ADMINISTRATOR"},
            required_permissions={"TASK_REVIEW", "RECORD_VIEW", "AUDIT_VIEW"},
        )
        return cluster_service.get_cluster_details(db, cluster_id)
    except PermissionError as e:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))


def _legacy_actor_http_error(error: ActorRevokedError) -> HTTPException:
    if error.code == "ACTOR_REVOKED":
        return HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=error.message,
            headers={"WWW-Authenticate": "Bearer"},
        )
    return HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=error.message)


@router.post("/clusters/{cluster_id}/split", response_model=SplitClusterResult)
def split_candidate_cluster(
    cluster_id: str,
    request: SplitClusterRequest,
    user: UserContext = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Split candidate cluster into multiple partitions (Approver only)."""
    if str(cluster_id) != str(request.cluster_id):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Path cluster_id does not match payload cluster_id.")
    try:
        return resolution_service.split_cluster(
            session=db,
            request=request,
            approver_user_id=user.user_id,
            actor_username=user.username,
        )
    except ActorRevokedError as e:
        raise _legacy_actor_http_error(e) from e
    except LegacyResolutionConflict as e:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e)) from e
    except PermissionError as e:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(e))
    except LookupError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))


@router.post("/pairs/unlink")
def unlink_candidate_pair(
    request: UnlinkPairRequest,
    user: UserContext = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Require an approved review for unlinking records."""
    try:
        resolution_service.unlink_pair(
            session=db,
            request=request,
            approver_user_id=user.user_id,
            actor_username=user.username,
        )
    except ActorRevokedError as e:
        raise _legacy_actor_http_error(e) from e
    except LegacyResolutionConflict as e:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e)) from e
    except PermissionError as e:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))


@router.get("/conflicts", response_model=List[ConflictItem])
def get_detected_conflicts(
    cluster_id: Optional[str] = Query(None),
    user: UserContext = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Retrieve detected contradictions across candidate clusters."""
    try:
        verify_active_db_user(
            session=db,
            user_id=user.user_id,
            required_roles={"DATA_STEWARD", "APPROVER", "AUDITOR", "ADMINISTRATOR"},
            required_permissions={"TASK_REVIEW", "RECORD_VIEW", "AUDIT_VIEW"},
        )
    except PermissionError as e:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(e))
    return resolution_service.detect_conflicts(db, cluster_id=cluster_id)


# ---------------------------------------------------------------------------
# 5. W08 Reversible Resolution Correction Proposals & Adjudication (Maker-Checker)
# ---------------------------------------------------------------------------

def _handle_correction_exception(exc: Exception) -> HTTPException:
    if isinstance(exc, CorrectionRevokedError):
        return HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"code": exc.code, "message": exc.message},
            headers={"WWW-Authenticate": "Bearer"},
        )
    if isinstance(exc, CorrectionAuthError):
        return HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": exc.code, "message": exc.message},
        )
    if isinstance(exc, CorrectionNotFoundError):
        return HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": exc.code, "message": exc.message},
        )
    if isinstance(exc, CorrectionConflictError):
        return HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": exc.code, "message": exc.message},
        )
    if isinstance(exc, CorrectionValidationError):
        return HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"code": exc.code, "message": exc.message},
        )
    raise exc


@router.post(
    "/corrections",
    response_model=W08CorrectionProposalView,
    status_code=status.HTTP_201_CREATED,
    summary="[W08] Create SPLIT or UNLINK Correction Proposal (Maker)",
)
def create_w08_correction_proposal(
    request: W08CorrectionCreateRequest,
    user: UserContext = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    try:
        return correction_service.create_proposal(
            db,
            request=request,
            proposer_user_id=user.user_id,
        )
    except Exception as exc:
        raise _handle_correction_exception(exc)


@router.get(
    "/corrections/pending",
    response_model=W08CorrectionQueueResponse,
    summary="[W08] List scoped W08 Correction Proposals with dynamic staleness",
)
def list_w08_pending_corrections(
    change_type: Optional[str] = Query(default=None),
    status_filter: Optional[str] = Query(default=None, alias="status"),
    entity_pool: Optional[str] = Query(default=None),
    include_terminal: bool = Query(default=False),
    exclude_own_proposals: bool = Query(default=False),
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=20, ge=1, le=100),
    user: UserContext = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    try:
        return correction_service.list_pending_corrections(
            db,
            caller_user_id=user.user_id,
            change_type=change_type,
            status_filter=status_filter,
            entity_pool=entity_pool,
            include_terminal=include_terminal,
            exclude_own_proposals=exclude_own_proposals,
            page=page,
            limit=limit,
        )
    except Exception as exc:
        raise _handle_correction_exception(exc)


@router.post(
    "/corrections/{proposal_id}/adjudicate",
    response_model=W08CorrectionAdjudicateResponse,
    summary="[W08] Independent Approver adjudication for SPLIT/UNLINK CorrectionProposal",
)
def adjudicate_w08_correction_proposal(
    proposal_id: UUID,
    request: W08CorrectionAdjudicateRequest,
    user: UserContext = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    try:
        return correction_service.adjudicate_proposal(
            db,
            proposal_id=proposal_id,
            request=request,
            checker_user_id=user.user_id,
        )
    except Exception as exc:
        raise _handle_correction_exception(exc)
