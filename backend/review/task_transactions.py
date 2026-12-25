"""Lock the task before updating its proposal, queue state, or adjudication."""

import hashlib
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from backend.canonical.snapshot_transactions import reserve_sqlite_writer
from backend.models.governance import AuditEvent
from backend.models.intake import MatchingRun
from backend.models.matching import CandidatePair
from backend.models.review import ReviewTask

ACTIVE_PAIR_REVIEW_STATUSES = ("OPEN", "IN_PROGRESS", "DEFERRED", "ESCALATED")
PROPOSAL_SUPERSEDED = "PROPOSAL_SUPERSEDED"
TASK_SUPERSEDED = "REVIEW_TASK_SUPERSEDED"
PAIR_TASK_REFRESHED = "REVIEW_TASK_CANDIDATE_REFRESHED"
# A retry can reset started_at and persist a candidate later than a newer run.
ASSESSMENT_TIME = MatchingRun.created_at


def pair_scope(pair: CandidatePair):
    return (
        CandidatePair.left_source_record_id == pair.left_source_record_id,
        CandidatePair.right_source_record_id == pair.right_source_record_id,
        CandidatePair.entity_type == pair.entity_type,
    )


def active_pair_tasks(session: Session, pair: CandidatePair, *, lock: bool = False):
    statement = (
        select(ReviewTask, ASSESSMENT_TIME)
        .join(CandidatePair, ReviewTask.candidate_pair_id == CandidatePair.id)
        .join(MatchingRun, MatchingRun.id == CandidatePair.matching_run_id)
        .where(*pair_scope(pair), ReviewTask.status.in_(ACTIVE_PAIR_REVIEW_STATUSES))
        .order_by(ASSESSMENT_TIME.desc(), ReviewTask.updated_at.desc(), ReviewTask.id.desc())
        .execution_options(populate_existing=True)
    )
    return session.execute(statement.with_for_update(of=ReviewTask) if lock else statement).all()


def lock_pair_review_scope(session: Session, left: UUID, right: UUID, entity_pool: str) -> None:
    """Lock the pair on PostgreSQL; SQLite callers reserve the writer before reading the scope."""
    if session.get_bind().dialect.name == "postgresql":
        first, second = sorted((left, right))
        scope = f"review:pair:{entity_pool}:{first}:{second}"
        key = int.from_bytes(hashlib.sha256(scope.encode("utf-8")).digest()[:8], "big", signed=True)
        session.execute(select(func.pg_advisory_xact_lock(key)))


def lock_review_task(session: Session, task_id: UUID) -> ReviewTask | None:
    reserve_sqlite_writer(session)
    if session.get_bind().dialect.name == "postgresql":
        # Acquire the pair lock before any task row lock, even if a refresh changed candidate IDs.
        scope = session.execute(select(
            CandidatePair.left_source_record_id, CandidatePair.right_source_record_id, CandidatePair.entity_type,
        ).join(ReviewTask, ReviewTask.candidate_pair_id == CandidatePair.id)
            .where(ReviewTask.id == task_id)).one_or_none()
        if scope:
            lock_pair_review_scope(session, *scope)
    return session.scalar(select(ReviewTask).where(ReviewTask.id == task_id)
                          .with_for_update().execution_options(populate_existing=True))


def latest_task_proposal_event(session: Session, task_id: UUID) -> AuditEvent | None:
    return session.scalar(select(AuditEvent).where(
        AuditEvent.target_entity_type == "review_tasks",
        AuditEvent.target_entity_id == str(task_id),
        AuditEvent.event_type.in_((
            "PROPOSAL_SUBMITTED", "EVIDENCE_REQUESTED", "REVIEW_DEFERRED", PROPOSAL_SUPERSEDED, TASK_SUPERSEDED,
        )),
    ).order_by(AuditEvent.created_at.desc(), AuditEvent.id.desc()).limit(1))


def pair_task_was_refreshed(session: Session, task_id: UUID) -> bool:
    return session.scalar(select(AuditEvent.id).where(
        AuditEvent.target_entity_type == "review_tasks",
        AuditEvent.target_entity_id == str(task_id),
        AuditEvent.event_type == PAIR_TASK_REFRESHED,
    ).limit(1)) is not None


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
