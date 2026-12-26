"""Effective pair holds shared by matching and review."""

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import String, and_, case, cast, inspect, or_, select, text, tuple_
from sqlalchemy.orm import Session, aliased

from backend.models.canonical import CanonicalMembership
from backend.models.governance import AuditEvent, ChangedMappingManifest
from backend.models.matching import CandidatePair
from backend.models.review import CandidateClusterMember, PairDecisionConstraint, ReviewDecision, ReviewTask

PAIR_ON_HOLD = "Pair is held by an effective MUST_NOT_MERGE protection or a persisted separation."
HOLD_LOST_BLOCKER = "HOLD_LOST_BLOCKER"
PAIR_LOST_BLOCKER = "Pair no longer shares a blocking key and is held for review eligibility."


def effective_hold_decision():
    # Historical decisions can predate creation of explicit constraints.
    return and_(
        ReviewDecision.is_latest.is_(True),
        or_(
            ReviewDecision.status == "REJECTED",
            and_(ReviewDecision.status == "APPROVED", ReviewDecision.decision_type == "DISTINCT"),
        ),
    )


def _protected_endpoints(session: Session):
    source_pair = aliased(CandidatePair)
    explicit = select(
        PairDecisionConstraint.source_record_a_id.label("left_id"),
        PairDecisionConstraint.source_record_b_id.label("right_id"),
    ).where(
        PairDecisionConstraint.is_active.is_(True),
        PairDecisionConstraint.constraint_type == "MUST_NOT_MERGE",
    )
    decisions = (
        select(source_pair.left_source_record_id, source_pair.right_source_record_id)
        .select_from(ReviewDecision)
        .join(ReviewTask, ReviewTask.id == ReviewDecision.review_task_id)
        .join(source_pair, source_pair.id == ReviewTask.candidate_pair_id)
        .where(effective_hold_decision())
    )
    if not inspect(session.connection()).has_table(ChangedMappingManifest.__tablename__):
        # Historical F2, W07, and PR #28 verification use pre-W08 schemas.
        revision = session.scalar(text("SELECT version_num FROM alembic_version"))
        if revision in {"0012", "0013", "0014", "0015"}:
            return explicit.union_all(decisions).subquery()
        raise RuntimeError("Temporal correction history is unavailable on this database.")

    departed = aliased(CanonicalMembership)
    peer = aliased(CanonicalMembership)
    peer_manifest = aliased(ChangedMappingManifest)
    departed_target = aliased(CanonicalMembership)
    peer_target = aliased(CanonicalMembership)
    # Only a verified, shared destination at the correction boundary exempts a pair.
    moved_together = (
        select(1)
        .select_from(peer_manifest)
        .join(peer_target, and_(
            peer_target.id == peer_manifest.new_membership_id,
            peer_target.source_record_id == peer_manifest.source_record_id,
            peer_target.canonical_entity_id == peer_manifest.new_canonical_entity_id,
            peer_target.review_decision_id == peer_manifest.review_decision_id,
        ))
        .join(departed_target, and_(
            departed_target.id == ChangedMappingManifest.new_membership_id,
            departed_target.source_record_id == ChangedMappingManifest.source_record_id,
            departed_target.canonical_entity_id == peer_target.canonical_entity_id,
            departed_target.canonical_entity_id == ChangedMappingManifest.new_canonical_entity_id,
            departed_target.review_decision_id == ChangedMappingManifest.review_decision_id,
        ))
        .where(
            ChangedMappingManifest.change_type == "SPLIT",
            peer_manifest.change_type == "SPLIT",
            peer_manifest.review_decision_id == ChangedMappingManifest.review_decision_id,
            peer_manifest.old_membership_id == peer.id,
            peer_manifest.source_record_id == peer.source_record_id,
            peer_manifest.old_canonical_entity_id == peer.canonical_entity_id,
            departed.status == "SUPERSEDED",
            peer.status == "SUPERSEDED",
            peer.valid_to == departed.valid_to,
            departed_target.valid_from == departed.valid_to,
            peer_target.valid_from == departed.valid_to,
            departed_target.canonical_entity_id != departed.canonical_entity_id,
        )
        .correlate(ChangedMappingManifest, departed, peer)
        .exists()
    )
    # Both records must have belonged to the original identity immediately before the correction.
    # The ended membership supplies the effective boundary even for older 0016 corrections.
    corrected = (
        select(
            case((departed.source_record_id < peer.source_record_id, departed.source_record_id),
                 else_=peer.source_record_id),
            case((departed.source_record_id < peer.source_record_id, peer.source_record_id),
                 else_=departed.source_record_id),
        )
        .select_from(ChangedMappingManifest)
        .join(departed, and_(
            departed.id == ChangedMappingManifest.old_membership_id,
            departed.source_record_id == ChangedMappingManifest.source_record_id,
            departed.canonical_entity_id == ChangedMappingManifest.old_canonical_entity_id,
        ))
        .join(ReviewDecision, ReviewDecision.id == ChangedMappingManifest.review_decision_id)
        .join(peer, and_(
            peer.canonical_entity_id == departed.canonical_entity_id,
            peer.source_record_id != departed.source_record_id,
            peer.valid_from < departed.valid_to,
            or_(peer.valid_to.is_(None), peer.valid_to >= departed.valid_to),
            peer.status.in_(("USABLE", "SUPERSEDED", "HELD")),
            or_(peer.status != "HELD", peer.valid_to.is_not(None)),
        ))
        .where(
            ChangedMappingManifest.change_type.in_(("SPLIT", "UNLINK")),
            ReviewDecision.decision_type == ChangedMappingManifest.change_type,
            ReviewDecision.status == "APPROVED",
            ReviewDecision.proposed_by != ReviewDecision.approved_by,
            ~moved_together,
        )
    )
    return explicit.union_all(decisions, corrected).subquery()


def held_review_task(session: Session):
    """SQL predicate for a protected pair task, including old tasks that were already open."""
    pair = aliased(CandidatePair)
    held = _protected_endpoints(session)
    return select(1).select_from(pair).join(
        held, and_(held.c.left_id == pair.left_source_record_id, held.c.right_id == pair.right_source_record_id),
    ).where(pair.id == ReviewTask.candidate_pair_id).exists() | select(1).select_from(pair).where(
        pair.id == ReviewTask.candidate_pair_id, pair.proposed_category == HOLD_LOST_BLOCKER,
    ).exists()


def protected_pairs(session: Session, endpoints: set[tuple[UUID, UUID]]) -> set[tuple[UUID, UUID]]:
    if not endpoints:
        return set()
    protected = _protected_endpoints(session)
    result: set[tuple[UUID, UUID]] = set()
    ordered = sorted(endpoints)
    for start in range(0, len(ordered), 400):
        matches = session.execute(
            select(protected.c.left_id, protected.c.right_id).where(
                tuple_(protected.c.left_id, protected.c.right_id).in_(ordered[start:start + 400]),
            )
        )
        result.update((left, right) for left, right in matches)
    return result | _candidate_split_holds(session, endpoints - result)


def _candidate_split_holds(session: Session, endpoints: set[tuple[UUID, UUID]]) -> set[tuple[UUID, UUID]]:
    """Honor the explicitly separated groups recorded by the candidate Split workflow."""
    member_ids = sorted({record for pair in endpoints for record in pair})
    peers: dict[str, set[str]] = {}
    for left, right in endpoints:
        peers.setdefault(str(left), set()).add(str(right))
    holds = set()
    seen = set()
    for start in range(0, len(member_ids), 400):
        audits = session.scalars(select(AuditEvent).where(
            AuditEvent.event_type == "CLUSTER_SPLIT",
            AuditEvent.target_entity_type == "candidate_clusters",
            AuditEvent.target_entity_id.in_(select(cast(CandidateClusterMember.candidate_cluster_id, String))
                .where(CandidateClusterMember.source_record_id.in_(member_ids[start:start + 400]))),
        ))
        for audit in audits:
            if audit.id in seen:
                continue
            seen.add(audit.id)
            groups = {
                record: index
                for index, group in enumerate(audit.details_payload.get("new_clusters", []))
                for record in group.get("source_record_ids", [])
            }
            for record, group in groups.items():
                for peer in peers.get(record, ()):
                    if peer in groups and group != groups[peer]:
                        holds.add((UUID(record), UUID(peer)))
    return holds


def pair_is_held(session: Session, pair: CandidatePair) -> bool:
    return bool(protected_pairs(session, {(pair.left_source_record_id, pair.right_source_record_id)}))


def new_pair_hold(
    session: Session, pair: CandidatePair, decision_id: UUID, created_at: datetime,
) -> PairDecisionConstraint | None:
    """Prepare a terminal protection while retaining prior constraints and their owners."""
    existing = session.scalar(select(PairDecisionConstraint.id).where(
        PairDecisionConstraint.source_record_a_id == pair.left_source_record_id,
        PairDecisionConstraint.source_record_b_id == pair.right_source_record_id,
        PairDecisionConstraint.is_active.is_(True),
    ).limit(1))
    if existing is None:
        return PairDecisionConstraint(
            id=uuid4(),
            source_record_a_id=pair.left_source_record_id,
            source_record_b_id=pair.right_source_record_id,
            review_decision_id=decision_id,
            constraint_type="MUST_NOT_MERGE",
            is_active=True,
            created_at=created_at,
        )
    return None
