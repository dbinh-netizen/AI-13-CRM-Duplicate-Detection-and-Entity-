import re
from collections import defaultdict
from typing import Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import and_, func, select, tuple_
from sqlalchemy.orm import Session, aliased

from backend.api.candidate_schemas import (
    CandidateDetailResponse,
    CandidateEvidenceDetailResponse,
    CandidateListResponse,
    CandidateSummaryResponse,
    MatchingEvidenceOutput,
)
from backend.canonical.registry_service import _is_access_label_permitted
from backend.database import get_db
from backend.models import MatchingRun, SourceRecord
from backend.models.intake import SourceRecordVersion, SourceSystem
from backend.models.matching import (
    CandidateBlockingPath,
    CandidatePair,
    CandidatePairEvidence,
)
from backend.models.review import PairDecisionConstraint, ReviewTask
from backend.review.evidence_snapshot import (
    build_pair_evidence_snapshot,
    evaluate_matching_version_freshness,
    extract_matching_version_provenance,
    source_version_info,
    verify_active_db_user,
)
from backend.review.pair_protection import HOLD_LOST_BLOCKER, PAIR_LOST_BLOCKER, PAIR_ON_HOLD, protected_pairs
from backend.review.security import UserContext, get_current_user
from backend.review.task_transactions import ASSESSMENT_TIME

router = APIRouter(tags=["Candidate Pairs API"])

DEFAULT_SCOPE_NOTE = "Current assessment per pair and entity pool. Use matching_run_id or include_history for history."
ALLOWED_CANDIDATE_READ_ROLES = {"DATA_STEWARD", "APPROVER", "AUDITOR", "ADMINISTRATOR"}
ALLOWED_CANDIDATE_READ_PERMISSIONS = {"RECORD_VIEW", "AUDIT_VIEW"}
REVIEW_STATE_KEYS = ("UNREVIEWED", "OPEN", "IN_PROGRESS", "RESOLVED", "ESCALATED", "DEFERRED", "CANCELLED")


def verify_candidate_read_access(
    user: UserContext = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> UserContext:
    """Server-side DB RBAC check requiring active user, allowed role, and RECORD_VIEW/AUDIT_VIEW."""
    try:
        verify_active_db_user(
            session=db,
            user_id=user.user_id,
            required_roles=ALLOWED_CANDIDATE_READ_ROLES,
            required_permissions=ALLOWED_CANDIDATE_READ_PERMISSIONS,
        )
    except PermissionError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=str(exc),
        )
    return user


def _serialize_evidence(item: CandidatePairEvidence) -> dict[str, Any]:
    return {
        "id": item.id,
        "rule_name": item.rule_name,
        "field_name": item.field_name,
        "left_raw_value": item.left_raw_value,
        "right_raw_value": item.right_raw_value,
        "left_normalized_value": item.left_normalized_value,
        "right_normalized_value": item.right_normalized_value,
        "similarity_score": item.similarity_score,
        "weighted_score": (
            round(item.similarity_score * item.evidence_weight, 4)
            if item.similarity_score is not None and item.evidence_weight is not None
            else None
        ),
        "evidence_direction": item.evidence_direction,
        "evidence_weight": item.evidence_weight,
        "method": item.method,
        "sharing": item.sharing,
        "blocks_same_entity": item.blocks_same_entity,
        "sufficient_alone": item.sufficient_alone,
        "explanation": item.explanation,
        "explanation_source": item.explanation_source,
        "is_legacy_evidence": item.is_legacy_evidence,
        "provenance": item.provenance,
        "policy_version": item.policy_version,
        "created_at": item.created_at,
    }


def _is_conflict_evidence(ev: dict[str, Any]) -> bool:
    return (
        ev.get("rule_name") == "RULE_CONFLICT_DETECTION"
        and ev.get("evidence_direction") == "NEGATIVE"
    ) or (ev.get("blocks_same_entity") is True)


_AUTHORITATIVE_CONFLICT_VALUE_FIELDS = (
    "left_raw_value",
    "right_raw_value",
    "left_normalized_value",
    "right_normalized_value",
)


def _is_authoritative_identifier_conflict(ev: dict[str, Any]) -> bool:
    if ev.get("rule_name") != "RULE_CONFLICT_DETECTION":
        return False
    field_name = str(ev.get("field_name") or "").casefold()
    return (
        field_name.startswith("authoritative_identifier_conflict_")
        or field_name in {"same_name_different_tax_id", "parent_branch_relationship"}
        or ev.get("method") == "AUTHORITATIVE_IDENTIFIER_COMPARISON"
    )


def _redact_public_authoritative_conflict_values(candidate: dict[str, Any]) -> None:
    """Redact identifier values from the public list response without changing stored evidence."""
    evidence = candidate.get("evidence", [])
    authoritative_conflicts = [
        item for item in evidence if _is_authoritative_identifier_conflict(item)
    ]
    sensitive_values = {
        value
        for item in authoritative_conflicts
        for field in _AUTHORITATIVE_CONFLICT_VALUE_FIELDS
        if isinstance((value := item.get(field)), str) and value
    }

    if not sensitive_values:
        return

    value_pattern = re.compile(
        "|".join(re.escape(value) for value in sorted(sensitive_values, key=len, reverse=True)),
        re.IGNORECASE,
    )

    def redact(value: Any) -> Any:
        if isinstance(value, dict):
            is_authoritative_conflict = _is_authoritative_identifier_conflict(value)
            for key, child in value.items():
                if is_authoritative_conflict and key in _AUTHORITATIVE_CONFLICT_VALUE_FIELDS:
                    value[key] = None
                else:
                    value[key] = redact(child)
            return value
        if isinstance(value, list):
            return [redact(item) for item in value]
        if isinstance(value, str):
            return value_pattern.sub("[REDACTED]", value)
        return value

    for key in ("evidence", "conflicts", "matching_evidence"):
        if key in candidate:
            candidate[key] = redact(candidate[key])


def _matching_evidence_output(
    evidence: list[dict[str, Any]],
    conflicts: list[dict[str, Any]],
    blocking_paths: list[dict[str, Any]],
    *,
    freshness: dict[str, Any] | None = None,
    hold_reasons: list[str] | None = None,
    extra_conflict_flags: list[str] | None = None,
    evidence_snapshot: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the Review Workspace contract from persisted evidence, not prose guesses."""
    versions = sorted(
        {str(item["policy_version"]) for item in evidence if item.get("policy_version")}
    )
    return MatchingEvidenceOutput(
        rule_version=versions,
        score_components=[
            item for item in evidence
            if item.get("rule_name") != "RULE_CONFLICT_DETECTION"
        ],
        supporting_evidence=[
            item for item in evidence if item.get("evidence_direction") == "POSITIVE"
        ],
        conflicting_evidence=conflicts,
        conflict_flags=sorted({
            str(item.get("field_name") or item.get("rule_name"))
            for item in conflicts
        } | set(extra_conflict_flags or [])),
        candidate_generation_reasons=sorted({
            f"Blocking path: {item['blocking_key_name']}"
            for item in blocking_paths
        }),
        evidence_limitations=[
            "Candidate generation and similarity scores are advisory; human review is required.",
            "Shared phone, email, or address values may not uniquely identify an entity.",
            "Missing attributes are neutral and do not prove a match or a mismatch.",
        ],
        freshness_status=freshness.get("status") if freshness else None,
        hold_reasons=hold_reasons or [],
        source_versions=(
            {
                "matching": freshness.get("matching_provenance", {}),
                "current_left": freshness.get("left_source_record_version"),
                "current_right": freshness.get("right_source_record_version"),
            }
            if freshness
            else {}
        ),
        evidence_snapshot=evidence_snapshot,
    ).model_dump()


def _assessment_status(
    pair: CandidatePair,
    freshness: dict[str, Any],
    conflicts: list[dict[str, Any]],
    *,
    is_current: bool,
    explicit_constraint: bool,
    is_protected: bool,
    review_state: str | None = None,
) -> tuple[dict[str, Any], list[str]]:
    reasons = list(freshness.get("reasons", []))
    flags = []
    evidence_blocks = any(item["blocks_same_entity"] for item in conflicts)
    blocked = bool(pair.same_entity_blocked or pair.proposed_category == "HOLD_CONFLICT" or evidence_blocks)
    if evidence_blocks or (blocked and not (explicit_constraint or is_protected)):
        reasons.append("Candidate has unresolved same-entity conflict flags.")
        if not conflicts:
            flags.append("same_entity_blocked")
    if explicit_constraint:
        reasons.append("An active pair decision constraint prevents automatic relinking.")
        flags.append("active_pair_decision_constraint")
    elif is_protected:
        reasons.append(PAIR_ON_HOLD)
        flags.append("effective_pair_protection")
    if pair.proposed_category == HOLD_LOST_BLOCKER:
        reasons.append(PAIR_LOST_BLOCKER)
        flags.append("lost_blocking_key")
    if not is_current:
        reasons.append("A newer matching assessment is available for this pair.")
        flags.append("historical_assessment")
    if not freshness["is_fresh"]:
        flags.append("stale_source_evidence")
    return {
        "is_current_assessment": is_current,
        "is_actionable": is_current and freshness["is_fresh"] and not reasons
        and review_state not in {"RESOLVED", "CANCELLED"},
        "has_conflicts": bool(conflicts or blocked or is_protected or explicit_constraint),
        "evidence_is_stale": not freshness["is_fresh"],
        "evidence_freshness_status": freshness["status"],
        "hold_reasons": reasons,
    }, flags


def _assessment_freshness(
    db: Session,
    pair: CandidatePair,
    evidence: list[CandidatePairEvidence],
    left_record: SourceRecord,
    right_record: SourceRecord,
    latest_versions: dict[UUID, SourceRecordVersion],
) -> dict[str, Any]:
    freshness = evaluate_matching_version_freshness(
        db, pair, evidence, left_record, right_record, latest_versions=latest_versions,
    )
    freshness["left_source_record_version"] = source_version_info(latest_versions.get(left_record.id))
    freshness["right_source_record_version"] = source_version_info(latest_versions.get(right_record.id))
    return freshness


def _ranked_assessments(entity_type: str | None, endpoints: tuple[UUID, UUID] | None = None):
    pair = aliased(CandidatePair)
    ranked = select(
        pair.id.label("pair_id"),
        func.row_number().over(
            partition_by=(pair.left_source_record_id, pair.right_source_record_id, pair.entity_type),
            order_by=(ASSESSMENT_TIME.desc(), pair.created_at.desc(), pair.id.desc()),
        ).label("position"),
    ).join(MatchingRun, MatchingRun.id == pair.matching_run_id)
    if entity_type is not None:
        ranked = ranked.where(pair.entity_type == entity_type)
    if endpoints is not None:
        ranked = ranked.where(
            pair.left_source_record_id == endpoints[0], pair.right_source_record_id == endpoints[1],
        )
    return ranked.subquery()


def _latest_source_versions(db: Session, record_ids: set[UUID]) -> dict[UUID, SourceRecordVersion]:
    latest = {}
    ordered_ids = sorted(record_ids)
    for start in range(0, len(ordered_ids), 500):
        ranked = select(
            SourceRecordVersion.id.label("version_id"),
            func.row_number().over(
                partition_by=SourceRecordVersion.source_record_id,
                order_by=(SourceRecordVersion.version_number.desc(), SourceRecordVersion.id.desc()),
            ).label("position"),
        ).where(SourceRecordVersion.source_record_id.in_(ordered_ids[start:start + 500])).subquery()
        versions = db.scalars(select(SourceRecordVersion).join(
            ranked, and_(ranked.c.version_id == SourceRecordVersion.id, ranked.c.position == 1),
        ))
        latest.update((version.source_record_id, version) for version in versions)
    return latest


def _redact_restricted_pair_values(evidence, blocking_paths, left_record, right_record):
    if _is_access_label_permitted(left_record.access_label) and _is_access_label_permitted(right_record.access_label):
        return
    for item in evidence:
        for key in (*_AUTHORITATIVE_CONFLICT_VALUE_FIELDS, "explanation", "provenance"):
            item[key] = None
    for path in blocking_paths:
        path["blocking_value"] = "[REDACTED]"


def _serialize_review_task_summary(task: ReviewTask) -> dict[str, Any]:
    return {
        "task_id": task.id,
        "task_code": task.task_code,
        "status": task.status,
        "priority": task.priority,
    }


def _query_filtered_candidates(
    db: Session,
    *,
    entity_type: Literal["ACCOUNT", "CONTACT"] | None = None,
    matching_run_id: UUID | None = None,
    include_history: bool = False,
    review_state: Literal[
        "UNREVIEWED",
        "OPEN",
        "IN_PROGRESS",
        "RESOLVED",
        "ESCALATED",
        "DEFERRED",
        "CANCELLED",
    ] | None = None,
    same_entity_blocked: bool | None = None,
    has_conflicts: bool | None = None,
) -> list[dict[str, Any]]:
    """Shared scope & filter pipeline for Candidate List and Candidate Summary."""
    left_record = aliased(SourceRecord)
    right_record = aliased(SourceRecord)
    left_system = aliased(SourceSystem)
    right_system = aliased(SourceSystem)

    query = (
        db.query(
            CandidatePair,
            left_record,
            right_record,
            left_system.source_code,
            right_system.source_code,
        )
        .join(
            left_record,
            CandidatePair.left_source_record_id == left_record.id,
        )
        .join(
            right_record,
            CandidatePair.right_source_record_id == right_record.id,
        )
        .join(
            left_system,
            left_record.source_system_id == left_system.id,
        )
        .join(
            right_system,
            right_record.source_system_id == right_system.id,
        )
    )

    ranked = _ranked_assessments(entity_type)
    query = query.add_columns(ranked.c.position).join(ranked, ranked.c.pair_id == CandidatePair.id)
    if not include_history and matching_run_id is None:
        query = query.filter(ranked.c.position == 1)

    if matching_run_id is not None:
        query = query.filter(CandidatePair.matching_run_id == matching_run_id)

    if same_entity_blocked is not None:
        query = query.filter(CandidatePair.same_entity_blocked == same_entity_blocked)

    rows = query.order_by(
        CandidatePair.total_score.desc().nulls_last(),
        CandidatePair.id.asc(),
    ).all()

    pair_ids = [pair.id for pair, *_ in rows]
    endpoints = {(pair.left_source_record_id, pair.right_source_record_id) for pair, *_ in rows}
    holds = protected_pairs(db, endpoints)
    constraint_pairs = set()
    ordered_pairs = sorted(holds)
    for start in range(0, len(ordered_pairs), 400):
        constraint_pairs.update(db.execute(select(
            PairDecisionConstraint.source_record_a_id, PairDecisionConstraint.source_record_b_id,
        ).where(
            PairDecisionConstraint.is_active.is_(True),
            PairDecisionConstraint.constraint_type == "MUST_NOT_MERGE",
            tuple_(PairDecisionConstraint.source_record_a_id, PairDecisionConstraint.source_record_b_id)
            .in_(ordered_pairs[start:start + 400]),
        )).tuples())
    latest_versions = _latest_source_versions(db, {record_id for pair in endpoints for record_id in pair})

    evidence_by_pair: dict[UUID, list[CandidatePairEvidence]] = defaultdict(list)
    tasks_by_pair: dict[UUID, list[dict[str, Any]]] = defaultdict(list)
    paths_by_pair: dict[UUID, list[dict[str, Any]]] = defaultdict(list)

    if pair_ids:
        for idx in range(0, len(pair_ids), 500):
            chunk_ids = pair_ids[idx : idx + 500]
            evidence_rows = (
                db.query(CandidatePairEvidence)
                .filter(CandidatePairEvidence.candidate_pair_id.in_(chunk_ids))
                .order_by(
                    CandidatePairEvidence.rule_name,
                    CandidatePairEvidence.id,
                )
                .all()
            )
            for item in evidence_rows:
                evidence_by_pair[item.candidate_pair_id].append(item)

            review_tasks = (
                db.query(ReviewTask)
                .filter(ReviewTask.candidate_pair_id.in_(chunk_ids))
                .order_by(
                    ReviewTask.created_at.desc(),
                    ReviewTask.id.desc(),
                )
                .all()
            )
            for task in review_tasks:
                tasks_by_pair[task.candidate_pair_id].append(
                    _serialize_review_task_summary(task)
                )
            blocking_paths = (
                db.query(CandidateBlockingPath)
                .filter(CandidateBlockingPath.candidate_pair_id.in_(chunk_ids))
                .order_by(
                    CandidateBlockingPath.blocking_key_name,
                    CandidateBlockingPath.id,
                )
                .all()
            )
            for path in blocking_paths:
                paths_by_pair[path.candidate_pair_id].append({
                    "id": path.id,
                    "blocking_key_name": path.blocking_key_name,
                    "blocking_value": path.blocking_value,
                })

    filtered_items: list[dict[str, Any]] = []
    for pair, l_rec, r_rec, l_sys_code, r_sys_code, position in rows:
        review_tasks = tasks_by_pair[pair.id]
        current_review_state = review_tasks[0]["status"] if review_tasks else None

        if review_state is not None:
            if review_state == "UNREVIEWED":
                if current_review_state is not None:
                    continue
            elif current_review_state != review_state:
                continue

        evidence_rows = evidence_by_pair[pair.id]
        evidence = [_serialize_evidence(item) for item in evidence_rows]
        blocking_paths = paths_by_pair[pair.id]
        _redact_restricted_pair_values(evidence, blocking_paths, l_rec, r_rec)
        conflicts = [item for item in evidence if _is_conflict_evidence(item)]
        freshness = _assessment_freshness(db, pair, evidence_rows, l_rec, r_rec, latest_versions)
        pair_key = (pair.left_source_record_id, pair.right_source_record_id)
        assessment, flags = _assessment_status(
            pair, freshness, conflicts, is_current=position == 1,
            explicit_constraint=pair_key in constraint_pairs, is_protected=pair_key in holds,
            review_state=current_review_state,
        )
        if has_conflicts is not None and assessment["has_conflicts"] != has_conflicts:
            continue

        filtered_items.append(
            {
                "id": pair.id,
                "matching_run_id": pair.matching_run_id,
                "left_source_record_id": pair.left_source_record_id,
                "right_source_record_id": pair.right_source_record_id,
                "left_source_key": l_rec.source_key if _is_access_label_permitted(l_rec.access_label) else "[REDACTED]",
                "right_source_key": r_rec.source_key if _is_access_label_permitted(r_rec.access_label) else "[REDACTED]",
                "left_source_system_code": l_sys_code,
                "right_source_system_code": r_sys_code,
                "left_record_type": l_rec.entity_type,
                "right_record_type": r_rec.entity_type,
                "left_entity_subtype": l_rec.entity_subtype,
                "right_entity_subtype": r_rec.entity_subtype,
                "left_entity_level": l_rec.entity_level,
                "right_entity_level": r_rec.entity_level,
                "entity_pool": pair.entity_type,
                "similarity_score": pair.total_score,
                "decision_tier": pair.decision_tier,
                "proposed_category": pair.proposed_category,
                "same_entity_blocked": pair.same_entity_blocked,
                "weak_evidence_only": pair.weak_evidence_only,
                "version": pair.version,
                "evidence": evidence,
                "conflicts": conflicts,
                "matching_evidence": _matching_evidence_output(
                    evidence, conflicts, blocking_paths, freshness=freshness,
                    hold_reasons=assessment["hold_reasons"], extra_conflict_flags=flags,
                ),
                **assessment,
                "review_state": current_review_state,
                "review_tasks": review_tasks,
                "created_at": pair.created_at,
            }
        )

    # The database supplies score order. Move historical and stale assessments
    # behind current, fresh evidence before computing pages or counts.
    filtered_items.sort(key=lambda item: (not item["is_current_assessment"], item["evidence_is_stale"]))
    return filtered_items


def _load_candidate_pair_bundle(
    db: Session,
    candidate_id: UUID,
) -> dict[str, Any]:
    """Load and validate a CandidatePair with its two SourceRecords, systems, and versions."""
    pair = db.query(CandidatePair).filter(CandidatePair.id == candidate_id).first()
    if pair is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "code": "CANDIDATE_NOT_FOUND",
                "message": "Candidate pair not found",
            },
        )

    left_rec = (
        db.query(SourceRecord)
        .filter(SourceRecord.id == pair.left_source_record_id)
        .first()
    )
    right_rec = (
        db.query(SourceRecord)
        .filter(SourceRecord.id == pair.right_source_record_id)
        .first()
    )
    if left_rec is None or right_rec is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "code": "CANDIDATE_SOURCE_RECORD_MISSING",
                "message": "Candidate pair source records not found",
            },
        )

    if left_rec.entity_type != pair.entity_type or right_rec.entity_type != pair.entity_type:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Candidate pair entity pool integrity mismatch.",
        )

    left_sys = db.query(SourceSystem).filter(SourceSystem.id == left_rec.source_system_id).first()
    right_sys = db.query(SourceSystem).filter(SourceSystem.id == right_rec.source_system_id).first()

    latest_versions = _latest_source_versions(db, {left_rec.id, right_rec.id})

    evidence_rows = (
        db.query(CandidatePairEvidence)
        .filter(CandidatePairEvidence.candidate_pair_id == pair.id)
        .order_by(CandidatePairEvidence.rule_name, CandidatePairEvidence.id)
        .all()
    )
    matching = extract_matching_version_provenance(pair, evidence_rows)
    left_matched = _load_matching_version(
        db, left_rec.id, pair.left_source_record_version_id, matching, "left",
    )
    right_matched = _load_matching_version(
        db, right_rec.id, pair.right_source_record_version_id, matching, "right",
    )
    evidence = [_serialize_evidence(item) for item in evidence_rows]
    conflicts = [item for item in evidence if _is_conflict_evidence(item)]

    blocking_paths = [
        {
            "id": bp.id,
            "blocking_key_name": bp.blocking_key_name,
            "blocking_value": bp.blocking_value,
        }
        for bp in (
            db.query(CandidateBlockingPath)
            .filter(CandidateBlockingPath.candidate_pair_id == pair.id)
            .order_by(CandidateBlockingPath.blocking_key_name, CandidateBlockingPath.id)
            .all()
        )
    ]
    _redact_restricted_pair_values(evidence, blocking_paths, left_rec, right_rec)
    freshness = _assessment_freshness(db, pair, evidence_rows, left_rec, right_rec, latest_versions)
    endpoints = (pair.left_source_record_id, pair.right_source_record_id)
    ranked = _ranked_assessments(pair.entity_type, endpoints)
    position = db.scalar(select(ranked.c.position).where(ranked.c.pair_id == pair.id))
    active_constraints = db.scalars(select(PairDecisionConstraint).where(
        PairDecisionConstraint.source_record_a_id == endpoints[0],
        PairDecisionConstraint.source_record_b_id == endpoints[1],
        PairDecisionConstraint.is_active.is_(True),
    ).order_by(PairDecisionConstraint.created_at.desc())).all()
    review_tasks = db.scalars(select(ReviewTask).where(
        ReviewTask.candidate_pair_id == pair.id,
    ).order_by(ReviewTask.created_at.desc(), ReviewTask.id.desc())).all()
    assessment, flags = _assessment_status(
        pair, freshness, conflicts, is_current=position == 1,
        explicit_constraint=any(item.constraint_type == "MUST_NOT_MERGE" for item in active_constraints),
        is_protected=bool(protected_pairs(db, {endpoints})),
        review_state=review_tasks[0].status if review_tasks else None,
    )
    snapshot = build_pair_evidence_snapshot(db, pair.id)
    evidence_snapshot = {
        "candidate_pair_id": snapshot["candidate_pair_id"],
        "candidate_version": snapshot["candidate_version"],
        "matching_run_id": snapshot["matching_run_id"],
        "entity_pool": snapshot["entity_pool"],
        "source_record_ids": [str(pair.left_source_record_id), str(pair.right_source_record_id)],
        "matching_source_record_versions": snapshot["matching_source_record_versions"],
        "matching_evidence_freshness": snapshot["matching_evidence_freshness"],
        "evidence_ids": snapshot["evidence_ids"],
        "policy_versions": snapshot["policy_versions"],
        "snapshot_fingerprint": snapshot["snapshot_fingerprint"],
    }

    return {
        "pair": pair,
        "left_rec": left_rec,
        "right_rec": right_rec,
        "left_sys": left_sys,
        "right_sys": right_sys,
        "left_ver": latest_versions.get(left_rec.id),
        "right_ver": latest_versions.get(right_rec.id),
        "left_matched": left_matched,
        "right_matched": right_matched,
        "evidence": evidence,
        "conflicts": conflicts,
        "matching_evidence": _matching_evidence_output(
            evidence, conflicts, blocking_paths, freshness=freshness,
            hold_reasons=assessment["hold_reasons"], extra_conflict_flags=flags,
            evidence_snapshot=evidence_snapshot,
        ),
        "blocking_paths": blocking_paths,
        "assessment": assessment,
        "active_constraints": active_constraints,
        "review_tasks": review_tasks,
    }


def _load_matching_version(db, record_id, version_id, provenance, side):
    if version_id is None and provenance[f"{side}_complete"]:
        version_id = UUID(provenance[f"{side}_version_id"])
    version = db.get(SourceRecordVersion, version_id) if version_id is not None else None
    return version if version is not None and version.source_record_id == record_id else None


@router.get(
    "/candidates",
    response_model=CandidateListResponse,
    summary="Get candidate pairs from Database",
    description=(
        "Read persisted matching results, source system & record type mappings, "
        "evidence, conflicts, and review task statuses. "
        "No automatic merge or CRM writeback is performed."
    ),
)
def get_duplicate_candidates(
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    entity_type: Literal["ACCOUNT", "CONTACT"] | None = None,
    matching_run_id: UUID | None = None,
    review_state: Literal[
        "UNREVIEWED",
        "OPEN",
        "IN_PROGRESS",
        "RESOLVED",
        "ESCALATED",
        "DEFERRED",
        "CANCELLED",
    ] | None = None,
    same_entity_blocked: bool | None = None,
    has_conflicts: bool | None = None,
    db: Session = Depends(get_db),
    include_history: bool = False,
):
    filtered_items = _query_filtered_candidates(
        db,
        entity_type=entity_type,
        matching_run_id=matching_run_id,
        include_history=include_history,
        review_state=review_state,
        same_entity_blocked=same_entity_blocked,
        has_conflicts=has_conflicts,
    )
    total = len(filtered_items)
    page_items = filtered_items[offset : offset + limit]
    for candidate in page_items:
        _redact_public_authoritative_conflict_values(candidate)

    return {
        "data_source": "DATABASE",
        "total_candidates": total,
        "limit": limit,
        "offset": offset,
        "scope_note": DEFAULT_SCOPE_NOTE,
        "candidates": page_items,
    }


@router.get(
    "/candidates/summary",
    response_model=CandidateSummaryResponse,
    summary="Get aggregated candidate pair summary from Database",
    description=(
        "Compute aggregate counts over the full filtered candidate dataset "
        "using the exact same scope and filter semantics as GET /api/candidates."
    ),
)
def get_candidates_summary(
    entity_type: Literal["ACCOUNT", "CONTACT"] | None = None,
    matching_run_id: UUID | None = None,
    review_state: Literal[
        "UNREVIEWED",
        "OPEN",
        "IN_PROGRESS",
        "RESOLVED",
        "ESCALATED",
        "DEFERRED",
        "CANCELLED",
    ] | None = None,
    same_entity_blocked: bool | None = None,
    has_conflicts: bool | None = None,
    user: UserContext = Depends(verify_candidate_read_access),
    db: Session = Depends(get_db),
    include_history: bool = False,
):
    filtered_items = _query_filtered_candidates(
        db,
        entity_type=entity_type,
        matching_run_id=matching_run_id,
        include_history=include_history,
        review_state=review_state,
        same_entity_blocked=same_entity_blocked,
        has_conflicts=has_conflicts,
    )

    by_entity_pool = {"ACCOUNT": 0, "CONTACT": 0}
    by_review_state = {key: 0 for key in REVIEW_STATE_KEYS}
    by_decision_tier: dict[str, int] = defaultdict(int)
    by_proposed_category: dict[str, int] = defaultdict(int)

    unique_pairs = set()
    run_ids = set()
    same_entity_blocked_count = 0
    with_conflicts_count = 0
    escalated_review_count = 0
    weak_evidence_only_count = 0

    for item in filtered_items:
        pool = item["entity_pool"]
        if pool in by_entity_pool:
            by_entity_pool[pool] += 1

        state_key = item["review_state"] if item["review_state"] is not None else "UNREVIEWED"
        by_review_state[state_key] = by_review_state.get(state_key, 0) + 1

        if item["decision_tier"] is not None:
            by_decision_tier[item["decision_tier"]] += 1
        if item["proposed_category"] is not None:
            by_proposed_category[item["proposed_category"]] += 1

        unique_pairs.add((pool, item["left_source_record_id"], item["right_source_record_id"]))
        run_ids.add(item["matching_run_id"])

        if item["same_entity_blocked"] is True:
            same_entity_blocked_count += 1
        if item["has_conflicts"]:
            with_conflicts_count += 1
        if item["review_state"] == "ESCALATED":
            escalated_review_count += 1
        if item["weak_evidence_only"] is True:
            weak_evidence_only_count += 1

    return {
        "data_source": "DATABASE",
        "scope": {
            "entity_type": entity_type,
            "matching_run_id": matching_run_id,
            "review_state": review_state,
            "same_entity_blocked": same_entity_blocked,
            "has_conflicts": has_conflicts,
            "includes_all_runs_by_default": False,
            "include_history": include_history,
            "note": DEFAULT_SCOPE_NOTE,
        },
        "total_candidates": len(filtered_items),
        "unique_source_record_pairs": len(unique_pairs),
        "distinct_matching_runs": len(run_ids),
        "by_entity_pool": by_entity_pool,
        "by_review_state": by_review_state,
        "held_and_conflict_counts": {
            "same_entity_blocked_count": same_entity_blocked_count,
            "with_conflicts_count": with_conflicts_count,
            "escalated_review_count": escalated_review_count,
            "weak_evidence_only_count": weak_evidence_only_count,
        },
        "by_decision_tier": dict(by_decision_tier),
        "by_proposed_category": dict(by_proposed_category),
    }


@router.get(
    "/candidates/{candidate_id}",
    response_model=CandidateDetailResponse,
    summary="Get detailed candidate pair view from Database",
    description=(
        "Read complete candidate pair details, both source records with source system "
        "metadata and latest versions, evidence, conflicts, active constraints, "
        "and review tasks. Strictly read-only."
    ),
    responses={
        404: {
            "description": "Candidate pair not found",
            "content": {
                "application/json": {
                    "example": {
                        "detail": {
                            "code": "CANDIDATE_NOT_FOUND",
                            "message": "Candidate pair not found",
                        }
                    }
                }
            },
        }
    },
)
def get_candidate_detail(
    candidate_id: UUID,
    user: UserContext = Depends(verify_candidate_read_access),
    db: Session = Depends(get_db),
):
    bundle = _load_candidate_pair_bundle(db, candidate_id)
    pair = bundle["pair"]
    left_rec = bundle["left_rec"]
    right_rec = bundle["right_rec"]
    left_sys = bundle["left_sys"]
    right_sys = bundle["right_sys"]
    left_ver = bundle["left_ver"]
    right_ver = bundle["right_ver"]
    evidence = bundle["evidence"]
    conflicts = bundle["conflicts"]
    blocking_paths = bundle["blocking_paths"]

    matching_run = (
        db.query(MatchingRun)
        .filter(MatchingRun.id == pair.matching_run_id)
        .first()
    )

    review_tasks = bundle["review_tasks"]

    def _serialize_record_detail(rec, sys_obj, ver_obj):
        permitted = _is_access_label_permitted(rec.access_label)
        return {
            "id": rec.id,
            "source_key": rec.source_key if permitted else "[REDACTED]",
            "source_system_id": rec.source_system_id,
            "source_system_code": sys_obj.source_code if sys_obj else "UNKNOWN",
            "source_system_name": sys_obj.source_name if sys_obj else None,
            "entity_type": rec.entity_type,
            "entity_subtype": rec.entity_subtype,
            "entity_level": rec.entity_level,
            "status": rec.status,
            "import_batch_id": rec.import_batch_id,
            "record_payload": rec.record_payload if permitted else None,
            "latest_version": {
                "id": ver_obj.id,
                "version_number": ver_obj.version_number,
                "checksum": ver_obj.checksum,
                "is_current": ver_obj.is_current,
                "effective_from": ver_obj.effective_from,
            }
            if ver_obj
            else None,
        }

    policy_versions = sorted(
        {item["policy_version"] for item in evidence if item.get("policy_version")}
    )
    evidence_provenances = sorted(
        {str(item["provenance"]) for item in evidence if item.get("provenance")}
    )

    return {
        "data_source": "DATABASE",
        "id": pair.id,
        "matching_run_id": pair.matching_run_id,
        "matching_run": {
            "id": matching_run.id,
            "run_code": matching_run.run_code,
            "entity_pool": matching_run.entity_pool,
            "status": matching_run.status,
            "policy_id": matching_run.policy_id,
            "total_candidates": matching_run.total_candidates,
        }
        if matching_run
        else None,
        "entity_pool": pair.entity_type,
        "similarity_score": pair.total_score,
        "decision_tier": pair.decision_tier,
        "proposed_category": pair.proposed_category,
        "same_entity_blocked": pair.same_entity_blocked,
        "weak_evidence_only": pair.weak_evidence_only,
        "version": pair.version,
        "left_record": _serialize_record_detail(left_rec, left_sys, left_ver),
        "right_record": _serialize_record_detail(right_rec, right_sys, right_ver),
        "blocking_paths": blocking_paths,
        "evidence": evidence,
        "conflicts": conflicts,
        "matching_evidence": bundle["matching_evidence"],
        **bundle["assessment"],
        "active_constraints": [
            {
                "id": con.id,
                "constraint_type": con.constraint_type,
                "source_record_a_id": con.source_record_a_id,
                "source_record_b_id": con.source_record_b_id,
                "review_decision_id": con.review_decision_id,
                "is_active": con.is_active,
                "created_at": con.created_at,
            }
            for con in bundle["active_constraints"]
        ],
        "review_state": review_tasks[0].status if review_tasks else None,
        "review_tasks": [
            {
                "task_id": task.id,
                "task_code": task.task_code,
                "task_type": task.task_type,
                "status": task.status,
                "priority": task.priority,
                "assigned_to": task.assigned_to,
                "created_at": task.created_at,
                "updated_at": task.updated_at,
            }
            for task in review_tasks
        ],
        "provenance": {
            "matching_run_id": str(pair.matching_run_id),
            "matching_run_code": matching_run.run_code if matching_run else None,
            "policy_versions": policy_versions,
            "evidence_provenances": evidence_provenances,
            "left_version_id": str(bundle["left_matched"].id) if bundle["left_matched"] else None,
            "right_version_id": str(bundle["right_matched"].id) if bundle["right_matched"] else None,
            "legacy_pair_id": pair.legacy_pair_id,
            "is_migrated_legacy": pair.is_migrated_legacy,
        },
        "created_at": pair.created_at,
    }


@router.get(
    "/candidates/{candidate_id}/evidence",
    response_model=CandidateEvidenceDetailResponse,
    summary="Get persisted evidence and conflicts for a candidate pair",
    description=(
        "Retrieve attribute-level evidence, conflict signals, blocking paths, "
        "and real database version metadata for a specific candidate pair."
    ),
    responses={
        404: {
            "description": "Candidate pair not found",
            "content": {
                "application/json": {
                    "example": {
                        "detail": {
                            "code": "CANDIDATE_NOT_FOUND",
                            "message": "Candidate pair not found",
                        }
                    }
                }
            },
        }
    },
)
def get_candidate_evidence(
    candidate_id: UUID,
    user: UserContext = Depends(verify_candidate_read_access),
    db: Session = Depends(get_db),
):
    bundle = _load_candidate_pair_bundle(db, candidate_id)
    pair = bundle["pair"]
    left_rec = bundle["left_rec"]
    right_rec = bundle["right_rec"]
    left_sys = bundle["left_sys"]
    right_sys = bundle["right_sys"]
    left_ver = bundle["left_matched"]
    right_ver = bundle["right_matched"]
    evidence = bundle["evidence"]
    conflicts = bundle["conflicts"]
    blocking_paths = bundle["blocking_paths"]
    policy_versions = sorted(
        {item["policy_version"] for item in evidence if item.get("policy_version")}
    )

    def _serialize_ver(ver_obj):
        if ver_obj is None:
            return None
        return {
            "id": ver_obj.id,
            "version_number": ver_obj.version_number,
            "checksum": ver_obj.checksum,
            "is_current": ver_obj.is_current,
            "effective_from": ver_obj.effective_from,
        }

    return {
        "data_source": "DATABASE",
        "candidate_pair_id": pair.id,
        "matching_run_id": pair.matching_run_id,
        "entity_pool": pair.entity_type,
        "candidate_version": pair.version,
        "left_source_record_id": left_rec.id,
        "right_source_record_id": right_rec.id,
        "left_source_system_code": left_sys.source_code if left_sys else "UNKNOWN",
        "right_source_system_code": right_sys.source_code if right_sys else "UNKNOWN",
        "left_source_key": left_rec.source_key if _is_access_label_permitted(left_rec.access_label) else "[REDACTED]",
        "right_source_key": right_rec.source_key if _is_access_label_permitted(right_rec.access_label) else "[REDACTED]",
        "left_source_record_version": _serialize_ver(left_ver),
        "right_source_record_version": _serialize_ver(right_ver),
        "total_score": pair.total_score,
        "proposed_category": pair.proposed_category,
        "same_entity_blocked": pair.same_entity_blocked,
        "weak_evidence_only": pair.weak_evidence_only,
        "policy_versions": policy_versions,
        "blocking_paths": blocking_paths,
        "evidence_count": len(evidence),
        "conflicts_count": len(conflicts),
        "evidence": evidence,
        "conflicts": conflicts,
        "matching_evidence": bundle["matching_evidence"],
        **bundle["assessment"],
    }
