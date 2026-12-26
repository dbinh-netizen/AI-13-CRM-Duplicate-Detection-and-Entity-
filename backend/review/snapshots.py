"""Trusted source-version bindings recorded by the review services."""

from typing import Literal, Optional
from uuid import UUID

from pydantic import BaseModel, ValidationError, model_serializer
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.models.governance import AuditEvent
from backend.models.matching import CandidatePair, CandidatePairEvidence
from backend.models.review import ReviewTask
from backend.review.evidence_snapshot import build_cluster_evidence_snapshot, matches_reviewed_version_provenance


class ReviewedSnapshot(BaseModel):
    target: Literal["pair", "cluster"]
    target_id: UUID
    versions: dict[UUID, UUID]
    cluster_evidence_fingerprint: Optional[str] = None

    @model_serializer(mode="wrap")
    def _serialize(self, handler):
        data = handler(self)
        if self.cluster_evidence_fingerprint is None:
            data.pop("cluster_evidence_fingerprint", None)
        return data


def capture_review_snapshot(
    session: Session, task: ReviewTask, *, cluster_snapshot: dict | None = None,
) -> Optional[ReviewedSnapshot]:
    """Capture persisted Matching snapshots before the checker sees the proposal."""
    if task.candidate_pair_id:
        pair = session.get(CandidatePair, task.candidate_pair_id)
        if pair is None:
            return None
        evidence = session.scalars(select(CandidatePairEvidence.provenance).where(
            CandidatePairEvidence.candidate_pair_id == pair.id,
        )).all()
        if not matches_reviewed_version_provenance(pair, evidence):
            return None
        return ReviewedSnapshot(target="pair", target_id=pair.id, versions={
            pair.left_source_record_id: pair.left_source_record_version_id,
            pair.right_source_record_id: pair.right_source_record_version_id,
        })

    if task.candidate_cluster_id is None:
        return None
    if cluster_snapshot is None:
        cluster_snapshot = build_cluster_evidence_snapshot(session, task.candidate_cluster_id)
    if (cluster_snapshot["candidate_cluster_id"] != str(task.candidate_cluster_id)
            or cluster_snapshot["cluster_evidence_status"] != "VERIFIED"):
        return None
    return ReviewedSnapshot(
        target="cluster",
        target_id=task.candidate_cluster_id,
        versions={
            UUID(member["source_record_id"]): UUID(member["latest_version"]["version_id"])
            for member in cluster_snapshot["members"]
        },
        cluster_evidence_fingerprint=cluster_snapshot["cluster_evidence_fingerprint"],
    )


def approved_snapshot(session: Session, decision_id: UUID) -> Optional[ReviewedSnapshot]:
    """Read the server-owned binding from the append-only approval audit."""
    events = session.scalars(select(AuditEvent.details_payload).where(
        AuditEvent.target_entity_type == "review_decisions",
        AuditEvent.target_entity_id == str(decision_id),
        AuditEvent.event_type == "DECISION_APPROVED",
        AuditEvent.action == "APPROVE",
    ).limit(2)).all()
    if len(events) != 1:
        return None
    try:
        return ReviewedSnapshot.model_validate((events[0] or {}).get("reviewed_snapshot"))
    except (ValidationError, AttributeError):
        return None
