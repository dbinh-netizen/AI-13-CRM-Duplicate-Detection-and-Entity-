"""Review Task Queue & Assignment Service for SongNhat CRM.

Sub-milestone: P2.4.3 - Review Task Assignment & Queue
Module: backend.review.queue_service

Key Responsibilities:
1. Review Task Creation & Queue Population:
   - Initializes tasks from Candidate Pairs or Candidate Clusters.
   - Enforces target exclusivity: `chk_task_target_exclusivity`.
2. Multi-dimensional Queue Filtering & Pagination:
   - Filter by status, entity_pool, priority, assigned_to, matching_run_id, cluster_id.
3. Task Assignment & Role Verification:
   - Assigns/reassigns tasks only to users possessing role `DATA_STEWARD` or permission `TASK_REVIEW`.
4. Optimistic Locking & Concurrency Protection:
   - Protects against concurrent modifications using timestamp/version checks.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple, Union
from uuid import UUID

from pydantic import BaseModel, Field
from sqlalchemy import select, and_, or_, desc, func
from sqlalchemy.orm import Session

from backend.canonical.snapshot_transactions import reserve_sqlite_writer
from backend.models.access_control import User, Role, UserRole
from backend.models.governance import AuditEvent
from backend.models.intake import MatchingRun
from backend.models.matching import CandidatePair
from backend.models.review import CandidateCluster, ReviewDecision, ReviewTask
from backend.review.evidence_snapshot import build_pair_evidence_snapshot, verify_active_db_user
from backend.review.pair_protection import (
    HOLD_LOST_BLOCKER, PAIR_LOST_BLOCKER, PAIR_ON_HOLD, effective_hold_decision, held_review_task, pair_is_held,
)
from backend.review.task_transactions import (
    ACTIVE_PAIR_REVIEW_STATUSES,
    ASSESSMENT_TIME,
    PAIR_TASK_REFRESHED,
    PROPOSAL_SUPERSEDED,
    TASK_SUPERSEDED,
    active_pair_tasks,
    latest_task_proposal_event,
    lock_pair_review_scope,
    lock_review_task,
    pair_scope,
)

logger = logging.getLogger(__name__)


class TaskFilterParams(BaseModel):
    """Filter parameters for querying Review Task queues."""

    status: Optional[str] = None  # OPEN, IN_PROGRESS, RESOLVED, ESCALATED, CANCELLED
    task_type: Optional[str] = None  # PAIR_REVIEW, CLUSTER_REVIEW
    priority: Optional[str] = None  # HIGH, MEDIUM, LOW
    assigned_to: Optional[str] = None
    matching_run_id: Optional[str] = None
    entity_pool: Optional[str] = None  # ACCOUNT, CONTACT
    has_conflicts: Optional[bool] = None
    search_keyword: Optional[str] = None
    page: int = 1
    limit: int = 20


class TaskSummaryView(BaseModel):
    """View model for a task in the queue."""

    task_id: str
    task_code: str
    task_type: str
    status: str
    priority: str
    assigned_to: Optional[str] = None
    assigned_username: Optional[str] = None
    candidate_pair_id: Optional[str] = None
    candidate_cluster_id: Optional[str] = None
    entity_pool: Optional[str] = None
    target_summary: Optional[str] = None
    score: Optional[float] = None
    created_at: datetime
    updated_at: datetime


class QueueResponse(BaseModel):
    """Paginated response container for review tasks."""

    total_count: int
    page: int
    limit: int
    total_pages: int
    tasks: List[TaskSummaryView] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Review Queue Service Implementation
# ---------------------------------------------------------------------------

class ReviewQueueService:
    """Service managing review task creation, filtering, assignment, and concurrency control."""

    def create_task_for_pair(
        self,
        session: Session,
        candidate_pair_id: Union[str, UUID],
        priority: str = "MEDIUM",
        actor_username: str = "system",
    ) -> ReviewTask:
        """Resolve and commit a pair task for queue processing."""
        try:
            task = self.resolve_pair_task(session, candidate_pair_id, priority, actor_username)
            session.commit()
            return task
        except Exception:
            session.rollback()
            raise

    def resolve_pair_task(
        self,
        session: Session,
        candidate_pair_id: Union[str, UUID],
        priority: str = "MEDIUM",
        actor_username: str = "system",
        *,
        actor_id: UUID | None = None,
        require_requested_assessment: bool = False,
    ) -> ReviewTask:
        """Resolve the shared pair task within the caller's write transaction."""
        reserve_sqlite_writer(session)
        p_uuid = UUID(str(candidate_pair_id))
        pair = session.get(CandidatePair, p_uuid, populate_existing=True)
        if pair is None:
            raise LookupError(f"CandidatePair '{candidate_pair_id}' not found.")
        lock_pair_review_scope(session, pair.left_source_record_id, pair.right_source_record_id, pair.entity_type)

        if pair.proposed_category == HOLD_LOST_BLOCKER:
            raise RuntimeError(PAIR_LOST_BLOCKER)
        if pair_is_held(session, pair):
            if not require_requested_assessment:
                history = session.scalar(select(ReviewTask)
                    .join(CandidatePair, ReviewTask.candidate_pair_id == CandidatePair.id)
                    .join(ReviewDecision, ReviewDecision.review_task_id == ReviewTask.id)
                    .where(*pair_scope(pair), ReviewTask.status == "RESOLVED", effective_hold_decision())
                    .order_by(ReviewDecision.approved_at.desc(), ReviewTask.id.desc()).limit(1))
                if history:
                    return history
            raise RuntimeError(PAIR_ON_HOLD)

        active = active_pair_tasks(session, pair, lock=True)
        candidate_time = session.scalar(select(ASSESSMENT_TIME).where(MatchingRun.id == pair.matching_run_id))
        latest_time = session.scalar(select(func.max(ASSESSMENT_TIME))
            .select_from(CandidatePair).join(MatchingRun, MatchingRun.id == CandidatePair.matching_run_id)
            .where(*pair_scope(pair)))
        if require_requested_assessment and candidate_time < latest_time:
            raise RuntimeError("A newer matching assessment exists. Review the latest candidate before submitting.")

        if active:
            task, task_time = active[0]
            for duplicate, _ in active[1:]:
                self._supersede_pair_task(session, duplicate, actor_username, actor_id, replacement_task_id=task.id)

            newer = task.candidate_pair_id != p_uuid and candidate_time > task_time and candidate_time == latest_time
            if not newer or not build_pair_evidence_snapshot(session, p_uuid)["matching_evidence_freshness"]["is_fresh"]:
                return task

            # A historical decision owns its original task and target.
            decision_id = session.scalar(select(ReviewDecision.id).where(ReviewDecision.review_task_id == task.id))
            if decision_id is None:
                self._refresh_pair_task(session, task, p_uuid, actor_username, actor_id)
                return task
            self._supersede_pair_task(session, task, actor_username, actor_id, replacement_candidate_id=p_uuid)
        else:
            existing = session.scalar(select(ReviewTask).where(
                ReviewTask.candidate_pair_id == p_uuid,
            ).order_by(ReviewTask.created_at.desc(), ReviewTask.id.desc()).limit(1))
            if existing:
                return existing
            if candidate_time < latest_time:
                raise RuntimeError("A newer matching assessment exists. Queue the latest candidate.")

        now_dt = datetime.now(timezone.utc)
        task_id = uuid.uuid4()
        task_code = f"TSK-PAIR-{now_dt.strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:6]}"

        task = ReviewTask(
            id=task_id,
            task_code=task_code,
            task_type="PAIR_REVIEW",
            candidate_pair_id=p_uuid,
            candidate_cluster_id=None,
            assigned_to=None,
            status="OPEN",
            priority=priority.upper(),
            created_at=now_dt,
            updated_at=now_dt,
        )
        session.add(task)
        session.flush()

        self._record_audit(
            session=session,
            action="CREATE",
            event_type="REVIEW_TASK_CREATED",
            target_id=str(task_id),
            actor=actor_username,
            actor_id=actor_id,
            details={"task_code": task_code, "candidate_pair_id": str(p_uuid)},
        )

        return task

    def reconcile_pair_assessment(self, session: Session, pair: CandidatePair, actor: str) -> None:
        """Invalidate or refresh existing review work in the matching transaction."""
        lock_pair_review_scope(session, pair.left_source_record_id, pair.right_source_record_id, pair.entity_type)
        active = active_pair_tasks(session, pair, lock=True)
        if not active:
            return
        if pair.proposed_category != HOLD_LOST_BLOCKER and not pair_is_held(session, pair):
            self.resolve_pair_task(session, pair.id, actor_username=actor)
            return

        assessment_time = session.scalar(select(ASSESSMENT_TIME).where(MatchingRun.id == pair.matching_run_id))
        if not build_pair_evidence_snapshot(session, pair.id)["matching_evidence_freshness"]["is_fresh"]:
            return
        reason = PAIR_LOST_BLOCKER if pair.proposed_category == HOLD_LOST_BLOCKER else PAIR_ON_HOLD
        for task, task_time in active:
            if task_time < assessment_time:
                self._supersede_pair_task(
                    session, task, actor, None, replacement_candidate_id=pair.id, reason=reason,
                )

    def _refresh_pair_task(
        self, session: Session, task: ReviewTask, candidate_id: UUID, actor: str, actor_id: UUID | None,
    ) -> None:
        previous_id = task.candidate_pair_id
        proposal_event = latest_task_proposal_event(session, task.id)
        if proposal_event and proposal_event.event_type == "PROPOSAL_SUBMITTED":
            self._record_audit(
                session=session, action="UPDATE", event_type=PROPOSAL_SUPERSEDED,
                target_id=str(task.id), actor=actor, actor_id=actor_id,
                details={
                    "proposal_id": proposal_event.details_payload.get("proposal_id", str(proposal_event.id)),
                    "previous_candidate_pair_id": str(previous_id),
                    "candidate_pair_id": str(candidate_id),
                    "reason": "A newer matching assessment requires fresh review.",
                },
            )
        task.candidate_pair_id = candidate_id
        task.updated_at = datetime.now(timezone.utc)
        self._record_audit(
            session=session, action="UPDATE", event_type=PAIR_TASK_REFRESHED,
            target_id=str(task.id), actor=actor, actor_id=actor_id,
            details={
                "previous_candidate_pair_id": str(previous_id),
                "candidate_pair_id": str(candidate_id),
                "reason": "A newer matching run reassessed the same source record pair.",
            },
        )

    def _supersede_pair_task(
        self, session: Session, task: ReviewTask, actor: str, actor_id: UUID | None, *,
        replacement_task_id: UUID | None = None, replacement_candidate_id: UUID | None = None,
        reason: str = "Review work moved to the current pair assessment.",
    ) -> None:
        task.status = "CANCELLED"
        task.updated_at = datetime.now(timezone.utc)
        self._record_audit(
            session=session, action="UPDATE", event_type=TASK_SUPERSEDED,
            target_id=str(task.id), actor=actor, actor_id=actor_id,
            details={
                "candidate_pair_id": str(task.candidate_pair_id),
                "replacement_task_id": str(replacement_task_id) if replacement_task_id else None,
                "replacement_candidate_pair_id": str(replacement_candidate_id) if replacement_candidate_id else None,
                "reason": reason,
            },
        )

    def create_task_for_cluster(
        self,
        session: Session,
        candidate_cluster_id: Union[str, UUID],
        priority: str = "HIGH",
        actor_username: str = "system",
    ) -> ReviewTask:
        """Create a dedicated ReviewTask for a candidate cluster."""
        c_uuid = UUID(str(candidate_cluster_id))
        cluster = session.execute(
            select(CandidateCluster).where(CandidateCluster.id == c_uuid)
        ).scalar_one_or_none()

        if not cluster:
            raise ValueError(f"CandidateCluster '{candidate_cluster_id}' not found.")

        existing = session.execute(
            select(ReviewTask).where(ReviewTask.candidate_cluster_id == c_uuid)
        ).scalar_one_or_none()
        if existing:
            return existing

        now_dt = datetime.now(timezone.utc)
        task_id = uuid.uuid4()
        task_code = f"TSK-CLUS-{now_dt.strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:6]}"

        task = ReviewTask(
            id=task_id,
            task_code=task_code,
            task_type="CLUSTER_REVIEW",
            candidate_pair_id=None,
            candidate_cluster_id=c_uuid,
            assigned_to=None,
            status="OPEN",
            priority=priority.upper(),
            created_at=now_dt,
            updated_at=now_dt,
        )
        session.add(task)
        session.flush()

        self._record_audit(
            session=session,
            action="CREATE",
            event_type="REVIEW_TASK_CREATED",
            target_id=str(task_id),
            actor=actor_username,
            details={"task_code": task_code, "candidate_cluster_id": str(c_uuid)},
        )

        session.commit()
        return task

    def get_queue(
        self,
        session: Session,
        filters: TaskFilterParams,
    ) -> QueueResponse:
        """Retrieve paginated and filtered tasks from the review queue."""
        query = select(ReviewTask, User.username).outerjoin(User, ReviewTask.assigned_to == User.id)

        conditions = [
            or_(~ReviewTask.status.in_(ACTIVE_PAIR_REVIEW_STATUSES), ~held_review_task(session)),
            ReviewTask.task_type != "CORRECTION_REVIEW",
        ]
        if filters.status:
            conditions.append(ReviewTask.status == filters.status.upper())
        if filters.task_type:
            conditions.append(ReviewTask.task_type == filters.task_type.upper())
        if filters.priority:
            conditions.append(ReviewTask.priority == filters.priority.upper())
        if filters.assigned_to:
            conditions.append(ReviewTask.assigned_to == UUID(str(filters.assigned_to)))

        if conditions:
            query = query.where(and_(*conditions))

        # Count total
        count_query = select(func.count(ReviewTask.id))
        if conditions:
            count_query = count_query.where(and_(*conditions))
        total_count = session.execute(count_query).scalar_one()

        # Sort priority HIGH -> MEDIUM -> LOW, then newest first
        query = query.order_by(
            desc(ReviewTask.priority == "HIGH"),
            desc(ReviewTask.priority == "MEDIUM"),
            desc(ReviewTask.created_at),
        )

        # Pagination
        offset = (filters.page - 1) * filters.limit
        query = query.offset(offset).limit(filters.limit)

        results = session.execute(query).all()
        tasks_views: List[TaskSummaryView] = []

        for task, username in results:
            tasks_views.append(
                TaskSummaryView(
                    task_id=str(task.id),
                    task_code=task.task_code,
                    task_type=task.task_type,
                    status=task.status,
                    priority=task.priority,
                    assigned_to=str(task.assigned_to) if task.assigned_to else None,
                    assigned_username=username,
                    candidate_pair_id=str(task.candidate_pair_id) if task.candidate_pair_id else None,
                    candidate_cluster_id=str(task.candidate_cluster_id) if task.candidate_cluster_id else None,
                    created_at=task.created_at,
                    updated_at=task.updated_at,
                )
            )

        total_pages = (total_count + filters.limit - 1) // filters.limit if filters.limit > 0 else 1
        return QueueResponse(
            total_count=total_count,
            page=filters.page,
            limit=filters.limit,
            total_pages=total_pages,
            tasks=tasks_views,
        )

    def assign_task(
        self,
        session: Session,
        task_id: Union[str, UUID],
        user_id: Union[str, UUID],
        actor_username: str,
        actor_user_id: Optional[Union[str, UUID]] = None,
        expected_updated_at: Optional[datetime] = None,
    ) -> ReviewTask:
        """
        Assign or reassign a review task to a Data Steward with DB RBAC and Optimistic Locking.
        Raises PermissionError if caller or assignee is inactive or lacks DATA_STEWARD/ADMINISTRATOR.
        Raises ValueError if task not found.
        Raises RuntimeError on concurrent modification or closed task conflict.
        """
        t_uuid = UUID(str(task_id))
        u_uuid = UUID(str(user_id))

        caller_id = actor_user_id or u_uuid
        caller_user, _, _ = verify_active_db_user(
            session=session,
            user_id=caller_id,
            required_roles={"DATA_STEWARD", "ADMINISTRATOR"},
            required_permissions={"TASK_REVIEW"},
        )
        assignee_user, _, _ = verify_active_db_user(
            session=session,
            user_id=u_uuid,
            required_roles={"DATA_STEWARD", "ADMINISTRATOR"},
            required_permissions={"TASK_REVIEW"},
        )

        task = lock_review_task(session, t_uuid)

        if not task:
            raise ValueError(f"ReviewTask '{task_id}' not found.")
        if task.task_type == "CORRECTION_REVIEW":
            raise RuntimeError("W08 CORRECTION_REVIEW tasks cannot be assigned via W06 queue API.")
        if task.status == "DEFERRED":
            raise RuntimeError("Resume a deferred review by submitting an updated proposal.")

        if task.status in ("RESOLVED", "CANCELLED"):
            raise RuntimeError(
                f"Cannot assign task '{task.task_code}': task is already {task.status}."
            )
        if task.candidate_pair_id and session.scalar(select(ReviewTask.id).where(
            ReviewTask.id == task.id, held_review_task(session),
        )):
            raise RuntimeError(PAIR_ON_HOLD)

        # Optimistic locking check
        if expected_updated_at and task.updated_at != expected_updated_at:
            raise RuntimeError(
                f"Concurrent modification conflict: Task '{task.task_code}' was modified by another process. "
                f"Expected {expected_updated_at}, found {task.updated_at}."
            )

        prev_assigned = str(task.assigned_to) if task.assigned_to else None
        now_dt = datetime.now(timezone.utc)

        task.assigned_to = assignee_user.id
        task.status = "IN_PROGRESS"
        task.updated_at = now_dt

        event_type = "TASK_REASSIGNED" if prev_assigned else "TASK_ASSIGNED"
        self._record_audit(
            session=session,
            action="UPDATE",
            event_type=event_type,
            target_id=str(t_uuid),
            actor=caller_user.username,
            actor_id=caller_user.id,
            details={
                "task_code": task.task_code,
                "previous_assigned_to": prev_assigned,
                "new_assigned_to": str(assignee_user.id),
            },
        )

        session.commit()
        return task

    def release_task(
        self,
        session: Session,
        task_id: Union[str, UUID],
        actor_username: str,
        actor_user_id: Optional[Union[str, UUID]] = None,
        expected_updated_at: Optional[datetime] = None,
    ) -> ReviewTask:
        """Release claimed task back to OPEN queue with caller DB RBAC verification."""
        if not actor_user_id:
            raise PermissionError("Caller user_id is required to release a task.")

        caller_user, caller_roles, _ = verify_active_db_user(
            session=session,
            user_id=actor_user_id,
            required_roles={"DATA_STEWARD", "ADMINISTRATOR"},
            required_permissions={"TASK_REVIEW"},
        )

        t_uuid = UUID(str(task_id))
        task = lock_review_task(session, t_uuid)

        if not task:
            raise ValueError(f"ReviewTask '{task_id}' not found.")
        if task.task_type == "CORRECTION_REVIEW":
            raise RuntimeError("W08 CORRECTION_REVIEW tasks cannot be released via W06 queue API.")
        if task.status == "DEFERRED":
            raise RuntimeError("Resume a deferred review by submitting an updated proposal.")

        if task.status in ("RESOLVED", "CANCELLED"):
            raise RuntimeError(
                f"Cannot release task '{task.task_code}': task is already {task.status}."
            )

        if (
            task.assigned_to is not None
            and task.assigned_to != caller_user.id
            and "ADMINISTRATOR" not in caller_roles
        ):
            raise PermissionError(
                "Permission denied: Only the assigned Data Steward or ADMINISTRATOR can release this task."
            )

        if expected_updated_at and task.updated_at != expected_updated_at:
            raise RuntimeError("Concurrent modification conflict: Task was modified by another process.")

        prev_user = str(task.assigned_to) if task.assigned_to else None
        now_dt = datetime.now(timezone.utc)

        task.assigned_to = None
        task.status = "OPEN"
        task.updated_at = now_dt

        self._record_audit(
            session=session,
            action="UPDATE",
            event_type="TASK_RELEASED",
            target_id=str(t_uuid),
            actor=caller_user.username,
            actor_id=caller_user.id,
            details={"task_code": task.task_code, "released_by": prev_user},
        )

        session.commit()
        return task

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
