"""Shared DB Access Control, Evidence Snapshot & Conflict Safety Helpers for Review Workflow."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Set, Tuple, Union
from uuid import UUID

from sqlalchemy import and_, select
from sqlalchemy.orm import Session

from backend.matching.blocking_engine import clean_tax_id, extract_tax_root
from backend.models.access_control import (
    Permission,
    Role,
    RolePermission,
    User,
    UserAccessScope,
    UserRole,
    UserSecurityState,
)
from backend.models.canonical import (
    CanonicalField,
    CanonicalFieldProvenance,
    CanonicalMembership,
)
from backend.models.intake import SourceRecord, SourceRecordVersion
from backend.models.matching import CandidatePair, CandidatePairEvidence
from backend.models.review import (
    CandidateCluster,
    CandidateClusterMember,
    PairDecisionConstraint,
    ReviewTask,
)
from backend.review.security import UserContext

NON_BLOCKING_CONFLICT_FIELDS = {"brand_match_legal_variance"}


def verify_active_db_user(
    session: Session,
    user_id: Union[str, UUID],
    required_roles: Optional[Set[str]] = None,
    required_permissions: Optional[Set[str]] = None,
    enforce_configured_permissions: bool = True,
) -> Tuple[User, Set[str], Set[str]]:
    """Verify user exists in DB, is ACTIVE, and holds required DB roles and permissions.

    Strictly checks both roles and DB RolePermission grants with NO fallback from
    permission-based authorization to role-only authorization when permissions
    are revoked or empty.
    """
    _ = enforce_configured_permissions  # Deprecated flag; permissions are always enforced when specified.
    try:
        u_uuid = UUID(str(user_id))
    except ValueError:
        raise PermissionError("Invalid authenticated user identifier.")

    db_user = session.execute(select(User).where(User.id == u_uuid)).scalar_one_or_none()
    if db_user is None or not db_user.is_active or db_user.status != "ACTIVE":
        raise PermissionError(
            "Access denied: User account is inactive, revoked, or not registered in database."
        )

    role_rows = session.execute(
        select(Role.id, Role.role_code)
        .join(UserRole, Role.id == UserRole.role_id)
        .where(UserRole.user_id == db_user.id)
    ).all()
    role_codes_by_id = {rid: rc.upper() for rid, rc in role_rows if rc}
    db_roles = set(role_codes_by_id.values())

    perms_by_role: Dict[UUID, Set[str]] = {rid: set() for rid in role_codes_by_id}
    if role_codes_by_id:
        rp_rows = session.execute(
            select(RolePermission.role_id, Permission.permission_code)
            .join(Permission, Permission.id == RolePermission.permission_id)
            .where(RolePermission.role_id.in_(list(role_codes_by_id.keys())))
        ).all()
        for r_id, p_code in rp_rows:
            if p_code:
                perms_by_role.setdefault(r_id, set()).add(p_code.upper())
    db_perms = {p for pset in perms_by_role.values() for p in pset}

    if required_roles and required_permissions:
        req_roles_upper = {r.upper() for r in required_roles}
        if not (db_roles & req_roles_upper):
            raise PermissionError(
                f"Permission denied: User '{db_user.username}' lacks required role."
            )
        req_perms_upper = {p.upper() for p in required_permissions}
        has_compatible_binding = any(
            role_code in req_roles_upper and bool(perms_by_role.get(r_id, set()) & req_perms_upper)
            for r_id, role_code in role_codes_by_id.items()
        )
        if not has_compatible_binding:
            raise PermissionError(
                f"Permission denied: User '{db_user.username}' lacks a DB role holding required permission."
            )
    elif required_roles:
        req_roles_upper = {r.upper() for r in required_roles}
        if not (db_roles & req_roles_upper):
            raise PermissionError(
                f"Permission denied: User '{db_user.username}' lacks required role."
            )
    elif required_permissions:
        req_perms_upper = {p.upper() for p in required_permissions}
        if not (db_perms & req_perms_upper):
            raise PermissionError(
                f"Permission denied: User '{db_user.username}' lacks required DB permission."
            )

    return db_user, db_roles, db_perms


class ActorRevokedError(PermissionError):
    """Raised when the user is inactive or revoked via user_security_states (HTTP 401)."""

    def __init__(self, message: str, code: str = "ACTOR_REVOKED"):
        super().__init__(message)
        self.code = code
        self.message = message


def verify_active_db_user_with_security_state(
    session: Session,
    user_id: Union[str, UUID],
    required_roles: Optional[Set[str]] = None,
    required_permissions: Optional[Set[str]] = None,
    *,
    forbid_admin: bool = True,
) -> Tuple[User, Set[str], Set[str]]:
    """Verify DB user is active, NOT revoked in user_security_states, and satisfies DB RBAC.

    - Missing/inactive user or UserSecurityState.revoked_at IS NOT NULL -> raises ActorRevokedError (401).
    - ADMINISTRATOR on W08 write operations (`forbid_admin=True`) or missing role/permission -> raises PermissionError (403).
    """
    try:
        u_uuid = UUID(str(user_id))
    except ValueError:
        raise ActorRevokedError("Invalid authenticated user identifier.", code="ACTOR_INACTIVE")

    db_user = session.execute(select(User).where(User.id == u_uuid)).scalar_one_or_none()
    if db_user is None or not db_user.is_active or db_user.status != "ACTIVE":
        raise ActorRevokedError(
            "Access denied: User account is inactive or not registered in database.",
            code="ACTOR_INACTIVE",
        )

    sec_state = session.get(UserSecurityState, db_user.id)
    if sec_state is not None and sec_state.revoked_at is not None:
        raise ActorRevokedError(
            f"Actor user '{db_user.username}' has been revoked via user_security_states (SEC 02).",
            code="ACTOR_REVOKED",
        )

    role_rows = session.execute(
        select(Role.id, Role.role_code)
        .join(UserRole, Role.id == UserRole.role_id)
        .where(UserRole.user_id == db_user.id)
    ).all()
    role_codes_by_id = {rid: rc.upper() for rid, rc in role_rows if rc}
    db_roles = set(role_codes_by_id.values())

    if forbid_admin and "ADMINISTRATOR" in db_roles:
        raise PermissionError(
            "SEC 01: ADMINISTRATOR role is prohibited from performing W08 canonical correction operations."
        )

    perms_by_role: Dict[UUID, Set[str]] = {rid: set() for rid in role_codes_by_id}
    if role_codes_by_id:
        rp_rows = session.execute(
            select(RolePermission.role_id, Permission.permission_code)
            .join(Permission, Permission.id == RolePermission.permission_id)
            .where(RolePermission.role_id.in_(list(role_codes_by_id.keys())))
        ).all()
        for r_id, p_code in rp_rows:
            if p_code:
                perms_by_role.setdefault(r_id, set()).add(p_code.upper())
    db_perms = {p for pset in perms_by_role.values() for p in pset}

    if required_roles and required_permissions:
        req_roles_upper = {r.upper() for r in required_roles}
        if not (db_roles & req_roles_upper):
            raise PermissionError(
                f"Permission denied: User '{db_user.username}' lacks required role."
            )
        req_perms_upper = {p.upper() for p in required_permissions}
        has_compatible_binding = any(
            role_code in req_roles_upper and bool(perms_by_role.get(r_id, set()) & req_perms_upper)
            for r_id, role_code in role_codes_by_id.items()
        )
        if not has_compatible_binding:
            raise PermissionError(
                f"Permission denied: User '{db_user.username}' lacks a DB role holding required permission."
            )
    elif required_roles:
        req_roles_upper = {r.upper() for r in required_roles}
        if not (db_roles & req_roles_upper):
            raise PermissionError(
                f"Permission denied: User '{db_user.username}' lacks required role."
            )
    elif required_permissions:
        req_perms_upper = {p.upper() for p in required_permissions}
        if not (db_perms & req_perms_upper):
            raise PermissionError(
                f"Permission denied: User '{db_user.username}' lacks required DB permission."
            )

    return db_user, db_roles, db_perms


def verify_entity_full_access_scope(
    session: Session,
    user_id: Union[str, UUID],
    canonical_entity_id: Optional[Union[str, UUID]],
    *,
    include_historical: bool = True,
    include_provenance: bool = True,
    extra_record_ids: Sequence[Union[str, UUID]] = (),
) -> None:
    """Enforce fail-closed DB UserAccessScope across every record linked to a CanonicalEntity.

    Never uses any `internal_sales` unscoped default fallback for W08.
    """
    u_uuid = UUID(str(user_id))
    record_ids: Set[UUID] = {UUID(str(rid)) for rid in extra_record_ids}

    if canonical_entity_id is not None:
        ent_uuid = UUID(str(canonical_entity_id))
        mem_query = select(CanonicalMembership.source_record_id).where(
            CanonicalMembership.canonical_entity_id == ent_uuid
        )
        if not include_historical:
            mem_query = mem_query.where(
                CanonicalMembership.status == "USABLE",
                CanonicalMembership.valid_to.is_(None),
            )
        record_ids.update(session.execute(mem_query).scalars().all())

        if include_provenance:
            prov_ids = session.execute(
                select(CanonicalFieldProvenance.source_record_id)
                .join(CanonicalField, CanonicalFieldProvenance.canonical_field_id == CanonicalField.id)
                .where(CanonicalField.canonical_entity_id == ent_uuid)
            ).scalars().all()
            record_ids.update(prov_ids)

    if not record_ids:
        return

    records = session.execute(
        select(SourceRecord).where(SourceRecord.id.in_(list(record_ids)))
    ).scalars().all()
    if not records:
        return

    active_scopes = session.execute(
        select(UserAccessScope).where(
            UserAccessScope.user_id == u_uuid,
            UserAccessScope.is_active.is_(True),
            UserAccessScope.revoked_at.is_(None),
        )
    ).scalars().all()

    if not active_scopes:
        raise PermissionError(
            "Access denied: User holds no active UserAccessScope grants for canonical entity records."
        )

    for rec in records:
        label = (rec.access_label or "").strip()
        matched = any(
            (sc.source_system_id is None or sc.source_system_id == rec.source_system_id)
            and (sc.entity_type is None or sc.entity_type == rec.entity_type)
            and (sc.access_label is None or sc.access_label == label)
            for sc in active_scopes
        )
        if not matched:
            raise PermissionError(
                f"Access denied: User lacks UserAccessScope for record '{rec.id}' "
                f"(access_label='{label}', entity_type='{rec.entity_type}')."
            )


def _compute_fingerprint(payload: Dict[str, Any]) -> str:
    serialized = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def _normalize_dt_utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _normalize_uuid_token(raw: Optional[str]) -> Tuple[Optional[str], bool]:
    """Return (canonical_uuid_str_or_prefix, is_complete_uuid)."""
    if not isinstance(raw, str) or not raw:
        return None, False
    tok = raw.strip()
    if tok.startswith("num_"):
        return tok, False
    try:
        return str(UUID(tok)), True
    except ValueError:
        hex_only = tok.replace("-", "")
        if re.fullmatch(r"[0-9a-fA-F]{32}", hex_only):
            return str(UUID(hex_only)), True
        return tok, False


def extract_matching_version_provenance(
    pair: CandidatePair,
    evidences: List[CandidatePairEvidence],
) -> Dict[str, Any]:
    """
    Extract matching-time SourceRecordVersion references from schema 0011 columns (if present)
    or CandidatePairEvidence.provenance.
    """
    col_left = getattr(pair, "left_source_record_version_id", None)
    col_right = getattr(pair, "right_source_record_version_id", None)
    if col_left is not None and col_right is not None:
        return {
            "source": "SCHEMA_0011",
            "left_version_id": str(col_left),
            "right_version_id": str(col_right),
            "left_complete": True,
            "right_complete": True,
            "provenance_truncated": False,
        }

    for ev in evidences:
        prov = (ev.provenance or "").strip()
        if not prov:
            continue
        if prov.startswith("{"):
            try:
                parsed = json.loads(prov)
                lv_raw = parsed.get("left_version_id") or parsed.get("left_ver")
                rv_raw = parsed.get("right_version_id") or parsed.get("right_ver")
                lv, lv_ok = _normalize_uuid_token(lv_raw)
                rv, rv_ok = _normalize_uuid_token(rv_raw)
                if lv or rv:
                    return {
                        "source": "PROVENANCE_JSON",
                        "left_version_id": lv,
                        "right_version_id": rv,
                        "left_complete": lv_ok,
                        "right_complete": rv_ok,
                        "provenance_truncated": not (lv_ok and rv_ok),
                    }
            except (ValueError, TypeError):
                pass

        m_left = re.search(r"(?:^|:)(?:left|lv|left_ver)=([^:]+)", prov)
        m_right = re.search(r"(?:^|:)(?:right|rv|right_ver)=([^:]+)", prov)
        if m_left or m_right:
            lv_raw = m_left.group(1) if m_left else None
            rv_raw = m_right.group(1) if m_right else None
            lv, lv_ok = _normalize_uuid_token(lv_raw)
            rv, rv_ok = _normalize_uuid_token(rv_raw)
            return {
                "source": "PROVENANCE",
                "left_version_id": lv,
                "right_version_id": rv,
                "left_complete": lv_ok,
                "right_complete": rv_ok,
                "provenance_truncated": not (lv_ok and rv_ok),
            }

    return {
        "source": "NONE",
        "left_version_id": None,
        "right_version_id": None,
        "left_complete": False,
        "right_complete": False,
        "provenance_truncated": any(bool(ev.provenance) for ev in evidences),
    }


def evaluate_matching_version_freshness(
    session: Session,
    pair: CandidatePair,
    evidences: List[CandidatePairEvidence],
    left_rec: Optional[SourceRecord] = None,
    right_rec: Optional[SourceRecord] = None,
) -> Dict[str, Any]:
    """
    Distinguish matching-time source record versions vs latest SourceRecordVersion / SourceRecord state.
    Detects:
    - Underlying SourceRecord or SourceRecordVersion changing AFTER Matching (even BEFORE proposal!).
    - Missing/truncated provenance on versioned records without schema 0011 version FK columns.
    """
    if left_rec is None:
        left_rec = session.execute(
            select(SourceRecord).where(SourceRecord.id == pair.left_source_record_id)
        ).scalar_one_or_none()
    if right_rec is None:
        right_rec = session.execute(
            select(SourceRecord).where(SourceRecord.id == pair.right_source_record_id)
        ).scalar_one_or_none()

    left_latest = _get_latest_version_info(session, pair.left_source_record_id)
    right_latest = _get_latest_version_info(session, pair.right_source_record_id)
    left_ver_count = len(
        session.execute(
            select(SourceRecordVersion.id).where(SourceRecordVersion.source_record_id == pair.left_source_record_id)
        ).scalars().all()
    )
    right_ver_count = len(
        session.execute(
            select(SourceRecordVersion.id).where(SourceRecordVersion.source_record_id == pair.right_source_record_id)
        ).scalars().all()
    )

    matching_prov = extract_matching_version_provenance(pair, evidences)
    match_ts = _normalize_dt_utc(pair.created_at)

    reasons: List[str] = []
    status_code = "VERIFIED_FRESH"

    # 1. Check SourceRecord updated_at drift relative to CandidatePair.created_at
    for side_label, rec in (("left", left_rec), ("right", right_rec)):
        if rec is not None and match_ts is not None:
            rec_upd = _normalize_dt_utc(rec.updated_at)
            if rec_upd is not None and rec_upd > match_ts:
                status_code = "STALE_SOURCE_UPDATED_SINCE_MATCHING"
                reasons.append(
                    f"{side_label.capitalize()} SourceRecord was modified after MatchingRun created CandidatePair."
                )

    # 2. Check latest SourceRecordVersion.created_at / version drift relative to matching provenance
    if left_ver_count > 0 or right_ver_count > 0:
        for side_label, latest_info, m_ver, m_complete in (
            ("left", left_latest, matching_prov["left_version_id"], matching_prov["left_complete"]),
            ("right", right_latest, matching_prov["right_version_id"], matching_prov["right_complete"]),
        ):
            if latest_info is None:
                status_code = "STALE_SOURCE_UPDATED_SINCE_MATCHING"
                reasons.append(f"Missing latest SourceRecordVersion for {side_label} record.")
                continue

            if m_ver is not None:
                if m_complete:
                    if m_ver != latest_info["version_id"]:
                        status_code = "STALE_SOURCE_UPDATED_SINCE_MATCHING"
                        reasons.append(
                            f"{side_label.capitalize()} SourceRecordVersion changed after Matching "
                            f"(matched={m_ver}, latest={latest_info['version_id']})."
                        )
                else:
                    if not latest_info["version_id"].startswith(m_ver):
                        status_code = "STALE_SOURCE_UPDATED_SINCE_MATCHING"
                        reasons.append(
                            f"{side_label.capitalize()} SourceRecordVersion prefix mismatch after Matching."
                        )
            else:
                # No provenance version ID; check timestamp/version drift
                latest_ver_obj = session.execute(
                    select(SourceRecordVersion).where(SourceRecordVersion.id == UUID(latest_info["version_id"]))
                ).scalar_one_or_none()
                if latest_ver_obj is not None and match_ts is not None:
                    v_ts = _normalize_dt_utc(latest_ver_obj.created_at)
                    if v_ts is not None and v_ts > match_ts:
                        status_code = "STALE_SOURCE_UPDATED_SINCE_MATCHING"
                        reasons.append(
                            f"{side_label.capitalize()} SourceRecordVersion v{latest_info['version_number']} was created after Matching."
                        )

        # If not already marked stale, require verifiable provenance or schema 0011 on versioned records
        if status_code == "VERIFIED_FRESH":
            has_both_complete = matching_prov["left_complete"] and matching_prov["right_complete"]
            if not has_both_complete:
                status_code = "UNVERIFIABLE_PROVENANCE_OR_SCHEMA_0011"
                reasons.append(
                    "Blocker (schema 0010 / provenance): Cannot verify both matching-time SourceRecordVersions "
                    "(provenance missing/truncated and candidate_pairs lacks schema 0011 version FK columns); "
                    "unsafe DUPLICATE approval blocked."
                )
    else:
        # 0 SourceRecordVersion rows exist: block if evidence explicitly references version provenance
        # that cannot be resolved in DB; allow legacy W05 unversioned fixtures with no post-match drift.
        if matching_prov["source"] != "NONE":
            status_code = "UNVERIFIABLE_PROVENANCE_OR_SCHEMA_0011"
            reasons.append(
                "CandidatePairEvidence references SourceRecordVersion provenance, but DB has no SourceRecordVersion rows to verify freshness."
            )
        elif not reasons:
            status_code = "LEGACY_UNVERSIONED_NO_DRIFT"

    is_fresh = status_code in ("VERIFIED_FRESH", "LEGACY_UNVERSIONED_NO_DRIFT")
    return {
        "status": status_code,
        "is_fresh": is_fresh,
        "matching_provenance": matching_prov,
        "reasons": reasons,
        "blocker": reasons[0] if reasons else None,
    }


def _get_latest_version_info(session: Session, record_id: UUID) -> Optional[Dict[str, Any]]:
    ver = session.execute(
        select(SourceRecordVersion)
        .where(SourceRecordVersion.source_record_id == record_id)
        .order_by(SourceRecordVersion.version_number.desc(), SourceRecordVersion.id.desc())
        .limit(1)
    ).scalar_one_or_none()
    if ver is None:
        return None
    return {
        "version_id": str(ver.id),
        "version_number": ver.version_number,
        "checksum": ver.checksum,
    }


def build_pair_evidence_snapshot(
    session: Session,
    candidate_pair_id: Union[str, UUID],
) -> Dict[str, Any]:
    """Build deterministic server-side evidence snapshot & SHA-256 fingerprint for a CandidatePair."""
    p_uuid = UUID(str(candidate_pair_id))
    pair = session.execute(select(CandidatePair).where(CandidatePair.id == p_uuid)).scalar_one_or_none()
    if pair is None:
        raise ValueError(f"CandidatePair '{candidate_pair_id}' not found.")

    evidence_rows = session.execute(
        select(CandidatePairEvidence)
        .where(CandidatePairEvidence.candidate_pair_id == pair.id)
        .order_by(CandidatePairEvidence.rule_name, CandidatePairEvidence.field_name, CandidatePairEvidence.id)
    ).scalars().all()

    rec_a, rec_b = (
        (pair.left_source_record_id, pair.right_source_record_id)
        if pair.left_source_record_id < pair.right_source_record_id
        else (pair.right_source_record_id, pair.left_source_record_id)
    )
    constraints = session.execute(
        select(PairDecisionConstraint)
        .where(
            and_(
                PairDecisionConstraint.source_record_a_id == rec_a,
                PairDecisionConstraint.source_record_b_id == rec_b,
                PairDecisionConstraint.is_active == True,
            )
        )
        .order_by(PairDecisionConstraint.id)
    ).scalars().all()

    left_ver = _get_latest_version_info(session, pair.left_source_record_id)
    right_ver = _get_latest_version_info(session, pair.right_source_record_id)
    freshness = evaluate_matching_version_freshness(session, pair, evidence_rows)

    core_state = {
        "target_type": "CANDIDATE_PAIR",
        "candidate_pair_id": str(pair.id),
        "candidate_version": pair.version,
        "matching_run_id": str(pair.matching_run_id),
        "entity_pool": pair.entity_type,
        "total_score": pair.total_score,
        "decision_tier": pair.decision_tier,
        "proposed_category": pair.proposed_category,
        "same_entity_blocked": pair.same_entity_blocked,
        "weak_evidence_only": pair.weak_evidence_only,
        "matching_source_record_versions": freshness["matching_provenance"],
        "matching_evidence_freshness": {
            "status": freshness["status"],
            "is_fresh": freshness["is_fresh"],
        },
        "left_source_record_version": left_ver,
        "right_source_record_version": right_ver,
        "evidence_items": [
            {
                "id": str(ev.id),
                "rule_name": ev.rule_name,
                "field_name": ev.field_name,
                "similarity_score": ev.similarity_score,
                "evidence_direction": ev.evidence_direction,
                "evidence_weight": ev.evidence_weight,
                "blocks_same_entity": ev.blocks_same_entity,
                "policy_version": ev.policy_version,
            }
            for ev in evidence_rows
        ],
        "active_constraints": [
            {
                "id": str(con.id),
                "constraint_type": con.constraint_type,
            }
            for con in constraints
        ],
    }

    return {
        **core_state,
        "matching_evidence_freshness": freshness,
        "evidence_ids": [str(ev.id) for ev in evidence_rows],
        "policy_versions": sorted({ev.policy_version for ev in evidence_rows if ev.policy_version}),
        "snapshot_fingerprint": _compute_fingerprint(core_state),
    }


def build_cluster_evidence_snapshot(
    session: Session,
    cluster_id: Union[str, UUID],
) -> Dict[str, Any]:
    """Build deterministic server-side snapshot & SHA-256 fingerprint for a CandidateCluster."""
    c_uuid = UUID(str(cluster_id))
    cluster = session.execute(select(CandidateCluster).where(CandidateCluster.id == c_uuid)).scalar_one_or_none()
    if cluster is None:
        raise ValueError(f"CandidateCluster '{cluster_id}' not found.")

    members = session.execute(
        select(CandidateClusterMember)
        .where(
            and_(
                CandidateClusterMember.candidate_cluster_id == cluster.id,
                CandidateClusterMember.status == "ACTIVE",
            )
        )
        .order_by(CandidateClusterMember.source_record_id)
    ).scalars().all()

    member_ids = [m.source_record_id for m in members]
    constraints = []
    if len(member_ids) >= 2:
        constraints = session.execute(
            select(PairDecisionConstraint)
            .where(
                and_(
                    PairDecisionConstraint.is_active == True,
                    PairDecisionConstraint.source_record_a_id.in_(member_ids),
                    PairDecisionConstraint.source_record_b_id.in_(member_ids),
                )
            )
            .order_by(PairDecisionConstraint.id)
        ).scalars().all()

    core_state = {
        "target_type": "CANDIDATE_CLUSTER",
        "candidate_cluster_id": str(cluster.id),
        "cluster_status": cluster.status,
        "entity_pool": cluster.entity_pool,
        "members": [
            {
                "source_record_id": str(m.source_record_id),
                "latest_version": _get_latest_version_info(session, m.source_record_id),
            }
            for m in members
        ],
        "active_constraints": [
            {
                "id": str(con.id),
                "constraint_type": con.constraint_type,
                "a": str(con.source_record_a_id),
                "b": str(con.source_record_b_id),
            }
            for con in constraints
        ],
    }

    return {
        **core_state,
        "snapshot_fingerprint": _compute_fingerprint(core_state),
    }


def build_task_evidence_snapshot(session: Session, task: ReviewTask) -> Dict[str, Any]:
    if task.candidate_pair_id:
        return build_pair_evidence_snapshot(session, task.candidate_pair_id)
    if task.candidate_cluster_id:
        return build_cluster_evidence_snapshot(session, task.candidate_cluster_id)
    raise ValueError(f"ReviewTask '{task.id}' has neither candidate_pair_id nor candidate_cluster_id.")


def _matching_tax_id(session: Session, record: SourceRecord, version_id: Optional[str]) -> str:
    # SourceRecord keeps the original import even when matching uses a newer version.
    version = session.get(SourceRecordVersion, UUID(version_id)) if version_id is not None else None
    payload = (version.raw_payload if version is not None else record.record_payload) or {}
    return clean_tax_id(payload.get("tax_code") or payload.get("tax_id") or "")


def check_pair_duplicate_safety(
    session: Session,
    candidate_pair_id: Union[str, UUID],
) -> Tuple[bool, List[str]]:
    """Evaluate all safety guardrails preventing unsafe DUPLICATE / same_entity approval or proposal."""
    p_uuid = UUID(str(candidate_pair_id))
    pair = session.execute(select(CandidatePair).where(CandidatePair.id == p_uuid)).scalar_one_or_none()
    if pair is None:
        return False, [f"CandidatePair '{candidate_pair_id}' not found."]

    reasons: List[str] = []

    if pair.same_entity_blocked:
        reasons.append("CandidatePair has same_entity_blocked=True.")

    evidences = session.execute(
        select(CandidatePairEvidence).where(CandidatePairEvidence.candidate_pair_id == pair.id)
    ).scalars().all()

    for ev in evidences:
        if ev.blocks_same_entity:
            reasons.append(f"Evidence '{ev.rule_name}:{ev.field_name}' has blocks_same_entity=True.")
        if ev.field_name and ev.field_name.upper() == "TAX_ID" and ev.evidence_direction == "NEGATIVE":
            reasons.append("Negative TAX_ID conflict detected (BR-01).")
        if (
            ev.rule_name == "RULE_CONFLICT_DETECTION"
            and ev.evidence_direction == "NEGATIVE"
            and ev.field_name not in NON_BLOCKING_CONFLICT_FIELDS
        ):
            reasons.append(f"Unresolved conflict detected: {ev.field_name}.")
        if (
            ev.rule_name == "RULE_TAX_ID"
            and ev.explanation
            and "Branch/Headquarter" in ev.explanation
        ):
            reasons.append("Tax ID indicates Branch/Headquarter relationship (PAIR-002).")

    rec_a, rec_b = (
        (pair.left_source_record_id, pair.right_source_record_id)
        if pair.left_source_record_id < pair.right_source_record_id
        else (pair.right_source_record_id, pair.left_source_record_id)
    )
    active_must_not_merge = session.execute(
        select(PairDecisionConstraint).where(
            and_(
                PairDecisionConstraint.source_record_a_id == rec_a,
                PairDecisionConstraint.source_record_b_id == rec_b,
                PairDecisionConstraint.constraint_type == "MUST_NOT_MERGE",
                PairDecisionConstraint.is_active == True,
            )
        )
    ).scalars().all()
    if active_must_not_merge:
        reasons.append("Active PairDecisionConstraint MUST_NOT_MERGE exists.")

    left_rec = session.execute(
        select(SourceRecord).where(SourceRecord.id == pair.left_source_record_id)
    ).scalar_one_or_none()
    right_rec = session.execute(
        select(SourceRecord).where(SourceRecord.id == pair.right_source_record_id)
    ).scalar_one_or_none()

    freshness = evaluate_matching_version_freshness(
        session, pair, evidences, left_rec=left_rec, right_rec=right_rec
    )
    if not freshness["is_fresh"]:
        reasons.extend(freshness["reasons"])

    if left_rec is not None and right_rec is not None:
        left_lvl = (left_rec.entity_level or "").strip().upper()
        right_lvl = (right_rec.entity_level or "").strip().upper()
        left_sub = (left_rec.entity_subtype or "").strip().upper()
        right_sub = (right_rec.entity_subtype or "").strip().upper()
        if (left_lvl and right_lvl and left_lvl != right_lvl) or (
            left_sub and right_sub and left_sub != right_sub
        ):
            reasons.append(
                f"Entity level/subtype mismatch ({left_lvl or left_sub} vs {right_lvl or right_sub}) "
                "cannot be approved as DUPLICATE without AI/BA resolution."
            )

    if left_rec is not None and right_rec is not None and freshness["is_fresh"]:
        matching = freshness["matching_provenance"]
        l_tax = _matching_tax_id(session, left_rec, matching["left_version_id"])
        r_tax = _matching_tax_id(session, right_rec, matching["right_version_id"])
        if l_tax and r_tax:
            l_root = extract_tax_root(l_tax)
            r_root = extract_tax_root(r_tax)
            if l_root and r_root and l_root != r_root:
                reasons.append(f"Conflicting Tax ID roots in source records ({l_root} vs {r_root}).")
            elif l_root and l_root == r_root and l_tax != r_tax:
                reasons.append(
                    f"Parent/Branch Tax ID mismatch ({l_tax} vs {r_tax}) requires RELATED_BUT_DISTINCT review."
                )

    return len(reasons) == 0, list(dict.fromkeys(reasons))
