"""Lock the task before updating its proposal, queue state, or adjudication."""

from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from backend.canonical.snapshot_transactions import reserve_sqlite_writer
from backend.models.governance import AuditEvent
from backend.models.review import ReviewTask


def lock_review_task(session: Session, task_id: UUID) -> ReviewTask | None:
    reserve_sqlite_writer(session)
    return session.scalar(select(ReviewTask).where(ReviewTask.id == task_id)
                          .with_for_update().execution_options(populate_existing=True))


def last_review_deferral(session: Session, task_id: UUID) -> dict | None:
    return session.scalar(select(AuditEvent.details_payload).where(
        AuditEvent.target_entity_type == "review_tasks",
        AuditEvent.target_entity_id == str(task_id),
        AuditEvent.event_type == "REVIEW_DEFERRED",
    ).order_by(AuditEvent.created_at.desc(), AuditEvent.id.desc()).limit(1))


def count_task_proposals(session: Session, task_id: UUID) -> int:
    return int(
        session.scalar(
            select(func.count(AuditEvent.id)).where(
                AuditEvent.target_entity_type == "review_tasks",
                AuditEvent.target_entity_id == str(task_id),
                AuditEvent.event_type == "PROPOSAL_SUBMITTED",
            )
        )
        or 0
    )
