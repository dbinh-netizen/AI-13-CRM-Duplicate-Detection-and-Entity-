"""Trusted source-version bindings recorded by the review services."""

from collections import defaultdict
from typing import Literal, Optional
from uuid import UUID

from pydantic import BaseModel, ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.models.governance import AuditEvent
from backend.models.matching import CandidatePair, CandidatePairEvidence
from backend.models.review import CandidateCluster, CandidateClusterMember, ReviewTask


class ReviewedSnapshot(BaseModel):
    target: Literal["pair", "cluster"]
    target_id: UUID
    versions: dict[UUID, UUID]


def _matches_evidence(pair: CandidatePair, provenance: list[str]) -> bool:
    left, right = pair.left_source_record_version_id, pair.right_source_record_version_id
    if left is None or right is None or not provenance:
        return False
    new = f"left={left}:right={right}"
    legacy = f"PIPELINE_CALCULATED:left_ver={left}:right_ver={right}:norm_ver="
    return all(item == new or item.startswith((new + ":norm_ver=", legacy)) for item in provenance)


def capture_review_snapshot(session: Session, task: ReviewTask) -> Optional[ReviewedSnapshot]:
    """Capture persisted Matching snapshots before the checker sees the proposal."""
    if task.candidate_pair_id:
        pair = session.get(CandidatePair, task.candidate_pair_id)
        if pair is None:
            return None
        evidence = session.scalars(select(CandidatePairEvidence.provenance).where(
            CandidatePairEvidence.candidate_pair_id == pair.id,
        )).all()
        if not _matches_evidence(pair, evidence):
            return None
        return ReviewedSnapshot(target="pair", target_id=pair.id, versions={
            pair.left_source_record_id: pair.left_source_record_version_id,
            pair.right_source_record_id: pair.right_source_record_version_id,
        })

    if task.candidate_cluster_id is None:
        return None
    cluster = session.get(CandidateCluster, task.candidate_cluster_id)
    if cluster is None:
        return None
    member_ids = set(session.scalars(select(CandidateClusterMember.source_record_id).where(
        CandidateClusterMember.candidate_cluster_id == cluster.id,
        CandidateClusterMember.status == "ACTIVE",
    )))
    if len(member_ids) < 2:
        return None

    pair_query = select(CandidatePair).where(
        CandidatePair.matching_run_id == cluster.matching_run_id,
        CandidatePair.entity_type == cluster.entity_pool,
        CandidatePair.left_source_record_id.in_(member_ids),
        CandidatePair.right_source_record_id.in_(member_ids),
    )
    pair_rows = session.execute(pair_query.outerjoin(
        CandidatePairEvidence, CandidatePairEvidence.candidate_pair_id == CandidatePair.id,
    ).add_columns(CandidatePairEvidence.provenance))
    pairs = {}
    provenance = defaultdict(list)
    for pair, evidence in pair_rows:
        pairs[pair.id] = pair
        if evidence is not None:
            provenance[pair.id].append(evidence)
    versions = {}
    edges = defaultdict(set)
    for pair in pairs.values():
        if not _matches_evidence(pair, provenance[pair.id]):
            return None
        left, right = pair.left_source_record_id, pair.right_source_record_id
        for record, version in ((left, pair.left_source_record_version_id), (right, pair.right_source_record_version_id)):
            if version is None or versions.setdefault(record, version) != version:
                return None
        edges[left].add(right)
        edges[right].add(left)

    remaining = set(member_ids)
    pending = [remaining.pop()]
    while pending:
        neighbors = edges[pending.pop()] & remaining
        remaining.difference_update(neighbors)
        pending.extend(neighbors)
    if remaining:
        return None
    return ReviewedSnapshot(target="cluster", target_id=cluster.id, versions=versions)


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
