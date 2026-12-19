import re
from collections import defaultdict
from typing import Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import and_, or_
from sqlalchemy.orm import Session, aliased

from backend.api.candidate_schemas import (
    CandidateDetailResponse,
    CandidateEvidenceDetailResponse,
    CandidateListResponse,
    CandidateSummaryResponse,
    MatchingEvidenceOutput,
)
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
    extract_matching_version_provenance,
    verify_active_db_user,
)
from backend.review.security import UserContext, get_current_user

router = APIRouter(tags=["Candidate Pairs API"])

DEFAULT_SCOPE_NOTE = (
    "Default scope includes all matching_runs unless matching_run_id is provided "
    "(temporary W05-compatible behavior pending BA/FE confirmation)."
)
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
    ).model_dump()


def _candidate_hold_reasons(
    pair: CandidatePair,
    freshness: dict[str, Any],
    active_constraints: list[PairDecisionConstraint],
) -> list[str]:
    reasons = list(freshness.get("reasons", []))
    if pair.same_entity_blocked:
        reasons.append("Candidate has unresolved same-entity conflict flags.")
    if active_constraints:
        reasons.append("An active pair decision constraint prevents automatic relinking.")
    return list(dict.fromkeys(reasons))


def _freshness_with_source_versions(snapshot: dict[str, Any]) -> dict[str, Any]:
    freshness = dict(snapshot["matching_evidence_freshness"])
    freshness["left_source_record_version"] = snapshot["left_source_record_version"]
    freshness["right_source_record_version"] = snapshot["right_source_record_version"]
    return freshness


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

    if entity_type is not None:
        query = query.filter(CandidatePair.entity_type == entity_type)

    if matching_run_id is not None:
        query = query.filter(CandidatePair.matching_run_id == matching_run_id)

    if same_entity_blocked is not None:
        query = query.filter(CandidatePair.same_entity_blocked == same_entity_blocked)

    rows = query.order_by(
        CandidatePair.total_score.desc(),
        CandidatePair.id.asc(),
    ).all()

    pair_ids = [pair.id for pair, _, _, _, _ in rows]

    evidence_by_pair: dict[UUID, list[dict[str, Any]]] = defaultdict(list)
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
                evidence_by_pair[item.candidate_pair_id].append(
                    _serialize_evidence(item)
                )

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
    for pair, l_rec, r_rec, l_sys_code, r_sys_code in rows:
        evidence = evidence_by_pair[pair.id]
        conflicts = [item for item in evidence if _is_conflict_evidence(item)]
        review_tasks = tasks_by_pair[pair.id]
        current_review_state = review_tasks[0]["status"] if review_tasks else None

        if review_state is not None:
            if review_state == "UNREVIEWED":
                if current_review_state is not None:
                    continue
            elif current_review_state != review_state:
                continue

        pair_has_conflicts = len(conflicts) > 0
        if has_conflicts is not None and pair_has_conflicts != has_conflicts:
            continue

        filtered_items.append(
            {
                "id": pair.id,
                "matching_run_id": pair.matching_run_id,
                "left_source_record_id": pair.left_source_record_id,
                "right_source_record_id": pair.right_source_record_id,
                "left_source_key": l_rec.source_key,
                "right_source_key": r_rec.source_key,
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
                    evidence, conflicts, paths_by_pair[pair.id]
                ),
                "review_state": current_review_state,
                "review_tasks": review_tasks,
                "created_at": pair.created_at,
            }
        )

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

    left_ver = (
        db.query(SourceRecordVersion)
        .filter(SourceRecordVersion.source_record_id == left_rec.id)
        .order_by(SourceRecordVersion.version_number.desc())
        .first()
    )
    right_ver = (
        db.query(SourceRecordVersion)
        .filter(SourceRecordVersion.source_record_id == right_rec.id)
        .order_by(SourceRecordVersion.version_number.desc())
        .first()
    )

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

    return {
        "pair": pair,
        "left_rec": left_rec,
        "right_rec": right_rec,
        "left_sys": left_sys,
        "right_sys": right_sys,
        "left_ver": left_ver,
        "right_ver": right_ver,
        "left_matched": left_matched,
        "right_matched": right_matched,
        "evidence": evidence,
        "conflicts": conflicts,
        "matching_evidence": _matching_evidence_output(
            evidence, conflicts, blocking_paths
        ),
        "blocking_paths": blocking_paths,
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
):
    filtered_items = _query_filtered_candidates(
        db,
        entity_type=entity_type,
        matching_run_id=matching_run_id,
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
):
    filtered_items = _query_filtered_candidates(
        db,
        entity_type=entity_type,
        matching_run_id=matching_run_id,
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

        unique_pairs.add((item["left_source_record_id"], item["right_source_record_id"]))
        run_ids.add(item["matching_run_id"])

        if item["same_entity_blocked"] is True:
            same_entity_blocked_count += 1
        if item["conflicts"]:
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
            "includes_all_runs_by_default": True,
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

    review_tasks = (
        db.query(ReviewTask)
        .filter(ReviewTask.candidate_pair_id == pair.id)
        .order_by(ReviewTask.created_at.desc(), ReviewTask.id.desc())
        .all()
    )

    rec_a, rec_b = (
        (left_rec.id, right_rec.id)
        if left_rec.id < right_rec.id
        else (right_rec.id, left_rec.id)
    )
    active_constraints = (
        db.query(PairDecisionConstraint)
        .filter(
            and_(
                PairDecisionConstraint.source_record_a_id == rec_a,
                PairDecisionConstraint.source_record_b_id == rec_b,
                PairDecisionConstraint.is_active == True,
            )
        )
        .order_by(PairDecisionConstraint.created_at.desc())
        .all()
    )
    evidence_snapshot = build_pair_evidence_snapshot(db, pair.id)
    freshness = _freshness_with_source_versions(evidence_snapshot)
    hold_reasons = _candidate_hold_reasons(pair, freshness, active_constraints)
    extra_conflict_flags = (
        ["active_pair_decision_constraint"] if active_constraints else []
    )
    if not freshness["is_fresh"]:
        extra_conflict_flags.append("stale_source_evidence")

    def _serialize_record_detail(rec, sys_obj, ver_obj):
        return {
            "id": rec.id,
            "source_key": rec.source_key,
            "source_system_id": rec.source_system_id,
            "source_system_code": sys_obj.source_code if sys_obj else "UNKNOWN",
            "source_system_name": sys_obj.source_name if sys_obj else None,
            "entity_type": rec.entity_type,
            "entity_subtype": rec.entity_subtype,
            "entity_level": rec.entity_level,
            "status": rec.status,
            "import_batch_id": rec.import_batch_id,
            "record_payload": rec.record_payload,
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
        "matching_evidence": _matching_evidence_output(
            evidence,
            conflicts,
            blocking_paths,
            freshness=freshness,
            hold_reasons=hold_reasons,
            extra_conflict_flags=extra_conflict_flags,
        ),
        "evidence_is_stale": not freshness["is_fresh"],
        "evidence_freshness_status": freshness["status"],
        "hold_reasons": hold_reasons,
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
            for con in active_constraints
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
    evidence_snapshot = build_pair_evidence_snapshot(db, pair.id)
    freshness = _freshness_with_source_versions(evidence_snapshot)
    active_constraints = evidence_snapshot["active_constraints"]
    hold_reasons = list(freshness.get("reasons", []))
    if pair.same_entity_blocked:
        hold_reasons.append("Candidate has unresolved same-entity conflict flags.")
    if active_constraints:
        hold_reasons.append("An active pair decision constraint prevents automatic relinking.")
    hold_reasons = list(dict.fromkeys(hold_reasons))
    extra_conflict_flags = (
        ["active_pair_decision_constraint"] if active_constraints else []
    )
    if not freshness["is_fresh"]:
        extra_conflict_flags.append("stale_source_evidence")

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
        "left_source_key": left_rec.source_key,
        "right_source_key": right_rec.source_key,
        "left_source_record_version": _serialize_ver(left_ver),
        "right_source_record_version": _serialize_ver(right_ver),
        "total_score": pair.total_score,
        "same_entity_blocked": pair.same_entity_blocked,
        "weak_evidence_only": pair.weak_evidence_only,
        "policy_versions": policy_versions,
        "blocking_paths": blocking_paths,
        "evidence_count": len(evidence),
        "conflicts_count": len(conflicts),
        "evidence": evidence,
        "conflicts": conflicts,
        "matching_evidence": _matching_evidence_output(
            evidence,
            conflicts,
            blocking_paths,
            freshness=freshness,
            hold_reasons=hold_reasons,
            extra_conflict_flags=extra_conflict_flags,
        ),
        "evidence_is_stale": not freshness["is_fresh"],
        "evidence_freshness_status": freshness["status"],
        "hold_reasons": hold_reasons,
    }
