"""W07 Stage 3A Canonical Registry Read-Only API & RBAC Hardening Tests.

Covers all Section 13 requirements:
1. Canonical lookup:
   - List entities with entity_type / status filters, invalid enum -> 422, limit/offset pagination,
     total computed after access_label filtering (no hidden entity count leakage),
     and distinct active_membership_count vs total_membership_count.
   - GET /entities/{canonical_id} & /entities/by-code/{canonical_code}:
     static/dynamic ordering safety, malformed UUID -> 422, non-existent -> 404,
     retired/merged redirect_info without auto-following, self/circular/missing redirect anomaly detection.
2. Source-to-canonical mapping & link history:
   - GET /mappings by source_record_id vs full tuple (source_system_code, entity_type, source_key).
   - Reject partial or conflicting lookup params -> 422; source_record not found -> 404.
   - Distinguish unmapped (200 with active_canonical_entity=None) vs active vs historical links.
   - GET /source-records/{source_record_id}/links: full history, status filter, pagination,
     pinned vs reviewed vs matched vs latest version distinction & stale source detection.
   - Pre-0014 multi-active membership anomaly (2 active USABLE+valid_to IS NULL) -> 409 Conflict
     without silently picking first or mutating DB.
3. Provenance & Audit:
   - GET /entities/{canonical_id}/provenance: field_name / current_only filters, pagination,
     works cleanly when entity has memberships only (0 CanonicalField rows),
     scoped audit events (excludes unrelated audit events), omits field_value, competing_values,
     raw_payload, reviewed_snapshot, and raw details_payload.
4. Security & Authorization:
   - 401 when missing/invalid JWT across all 6 endpoints.
   - Revoked/inactive user, role with LAST RolePermission deleted, role with ZERO RolePermission rows,
     multi-role user (one valid role succeeds when role+perm hold; revoked primary role + unrelated helper fails),
     JWT still carrying revoked role -> 403.
   - Restricted/unverified access_label fails closed 403 (and excluded before list total)
     EVEN for ADMINISTRATOR / ADMIN_ALL!
5. Strict Read-Only Safety & Alembic migrated SQLite verification:
   - Zero mutations across canonical_entities, canonical_memberships, canonical_fields,
     review_decisions, source_records, and audit_events.
   - Full check on alembic upgrade head (0001 -> 0013) with seeded 0009 roles & permissions.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from backend.database import get_db
from backend.models.access_control import Permission, Role, RolePermission, User, UserRole
from backend.models.canonical import (
    CanonicalEntity,
    CanonicalField,
    CanonicalFieldProvenance,
    CanonicalMembership,
)
from backend.models.governance import AuditEvent
from backend.models.intake import ImportBatch, MatchingRun, SourceRecord, SourceRecordVersion, SourceSystem
from backend.models.matching import CandidatePair, CandidatePairEvidence
from backend.models.review import ReviewDecision, ReviewTask
from backend.review.security import create_access_token, get_password_hash
from backend.services.source_record_versioning import payload_checksum, save_version
from main import app


def _seed_0009_actors(session):
    roles = {}
    for code, name in (
        ("DATA_STEWARD", "Data Steward"),
        ("APPROVER", "Approver"),
        ("AUDITOR", "Auditor"),
        ("ADMINISTRATOR", "Administrator"),
        ("EXTERNAL_GUEST", "External Guest"),
        ("EMPTY_HELPER", "Empty Helper"),
    ):
        r = session.query(Role).filter_by(role_code=code).first()
        if r is None:
            r = Role(role_code=code, role_name=name)
            session.add(r)
            session.flush()
        roles[code] = r

    perms = {}
    for code, mod in (
        ("RECORD_VIEW", "intake"),
        ("RECORD_EDIT", "intake"),
        ("TASK_REVIEW", "review"),
        ("DECISION_PROPOSE", "review"),
        ("DECISION_APPROVE", "review"),
        ("CANONICAL_MERGE", "canonical"),
        ("CANONICAL_SPLIT", "canonical"),
        ("EXPORT_GENERATE", "export"),
        ("AUDIT_VIEW", "governance"),
        ("ADMIN_ALL", "admin"),
    ):
        p = session.query(Permission).filter_by(permission_code=code).first()
        if p is None:
            p = Permission(permission_code=code, module=mod)
            session.add(p)
            session.flush()
        perms[code] = p

    role_perm_map = {
        "DATA_STEWARD": ("RECORD_VIEW", "TASK_REVIEW", "DECISION_PROPOSE"),
        "APPROVER": ("RECORD_VIEW", "TASK_REVIEW", "DECISION_APPROVE", "CANONICAL_MERGE", "CANONICAL_SPLIT"),
        "AUDITOR": ("RECORD_VIEW", "AUDIT_VIEW"),
        "ADMINISTRATOR": tuple(perms.keys()),
    }
    for r_code, p_codes in role_perm_map.items():
        for p_code in p_codes:
            if (
                session.query(RolePermission)
                .filter_by(role_id=roles[r_code].id, permission_id=perms[p_code].id)
                .first()
                is None
            ):
                session.add(RolePermission(role_id=roles[r_code].id, permission_id=perms[p_code].id))
    session.flush()

    def make_user(username, role_codes, *, status="ACTIVE", is_active=True, jwt_roles=None):
        u = User(
            username=username,
            email=f"{username}@example.com",
            full_name=username,
            password_hash=get_password_hash("pw"),
            status=status,
            is_active=is_active,
        )
        session.add(u)
        session.flush()
        for rc in role_codes:
            session.add(UserRole(user_id=u.id, role_id=roles[rc].id))
        session.flush()
        tok = create_access_token(
            user_id=u.id,
            username=u.username,
            roles=jwt_roles if jwt_roles is not None else list(role_codes),
        )
        return u, {"Authorization": f"Bearer {tok}"}

    steward, steward_h = make_user("reg_steward", ["DATA_STEWARD"])
    approver, approver_h = make_user("reg_approver", ["APPROVER"])
    auditor, auditor_h = make_user("reg_auditor", ["AUDITOR"])
    admin, admin_h = make_user("reg_admin", ["ADMINISTRATOR"])
    guest, guest_h = make_user("reg_guest", ["EXTERNAL_GUEST"])
    revoked, revoked_h = make_user("reg_revoked", ["AUDITOR"], status="REVOKED", is_active=False)
    multi_valid, multi_valid_h = make_user("reg_multi_valid", ["EMPTY_HELPER", "AUDITOR"])
    session.commit()
    return {
        "roles": roles,
        "perms": perms,
        "steward": steward,
        "steward_headers": steward_h,
        "approver": approver,
        "approver_headers": approver_h,
        "auditor": auditor,
        "auditor_headers": auditor_h,
        "admin": admin,
        "admin_headers": admin_h,
        "guest_headers": guest_h,
        "revoked_headers": revoked_h,
        "multi_valid": multi_valid,
        "multi_valid_headers": multi_valid_h,
    }


def _seed_registry_dataset(session, actors):
    t0 = datetime(2026, 12, 10, 9, 0, 0, tzinfo=timezone.utc)

    def _get_or_create_sys(code: str, name: str, pool: str):
        obj = session.query(SourceSystem).filter_by(source_code=code).first()
        if obj is None:
            obj = SourceSystem(source_code=code, source_name=name, system_type="CRM", entity_type=pool, is_active=True)
            session.add(obj)
            session.flush()
        return obj

    sys_a = _get_or_create_sys("CRM_A", "CRM A", "ACCOUNT")
    sys_b = _get_or_create_sys("CRM_B", "CRM B", "ACCOUNT")
    sys_c = _get_or_create_sys("CRM_C", "CRM C", "CONTACT")

    b_a = ImportBatch(source_system_id=sys_a.id, batch_code="B-REG-A", batch_type="FULL", file_name="a.csv", file_checksum="chk-reg-a", file_size_bytes=100, status="COMPLETED")
    b_b = ImportBatch(source_system_id=sys_b.id, batch_code="B-REG-B", batch_type="FULL", file_name="b.csv", file_checksum="chk-reg-b", file_size_bytes=100, status="COMPLETED")
    b_c = ImportBatch(source_system_id=sys_c.id, batch_code="B-REG-C", batch_type="FULL", file_name="c.csv", file_checksum="chk-reg-c", file_size_bytes=100, status="COMPLETED")
    session.add_all([b_a, b_b, b_c])
    session.flush()

    rec_a1 = SourceRecord(
        id=uuid.UUID("00000000-0000-4000-8000-000000001001"),
        source_system_id=sys_a.id,
        import_batch_id=b_a.id,
        source_key="ACC-1001",
        entity_type="ACCOUNT",
        access_label="internal_sales",
        status="ACTIVE",
        record_payload={"legal_name": "Cong ty Bi mat Payload A1", "tax_code": "0301111111"},
        created_at=t0,
        updated_at=t0,
    )
    rec_b1 = SourceRecord(
        id=uuid.UUID("00000000-0000-4000-8000-000000001002"),
        source_system_id=sys_b.id,
        import_batch_id=b_b.id,
        source_key="ACC-2001",
        entity_type="ACCOUNT",
        access_label="internal_sales",
        status="ACTIVE",
        record_payload={"legal_name": "Cong ty Bi mat Payload B1", "tax_code": "0301111111"},
        created_at=t0,
        updated_at=t0,
    )
    rec_c1 = SourceRecord(
        id=uuid.UUID("00000000-0000-4000-8000-000000001003"),
        source_system_id=sys_c.id,
        import_batch_id=b_c.id,
        source_key="CON-3001",
        entity_type="CONTACT",
        access_label="internal_sales",
        status="ACTIVE",
        record_payload={"full_name": "Nguyen Van An", "email": "an@secret.vn"},
        created_at=t0,
        updated_at=t0,
    )
    rec_unmapped = SourceRecord(
        id=uuid.UUID("00000000-0000-4000-8000-000000001004"),
        source_system_id=sys_a.id,
        import_batch_id=b_a.id,
        source_key="ACC-UNMAPPED",
        entity_type="ACCOUNT",
        access_label="internal_sales",
        status="ACTIVE",
        record_payload={"legal_name": "Unmapped Corp", "tax_code": "0309998888"},
        created_at=t0,
        updated_at=t0,
    )
    rec_restr = SourceRecord(
        id=uuid.UUID("00000000-0000-4000-8000-000000001005"),
        source_system_id=sys_a.id,
        import_batch_id=b_a.id,
        source_key="ACC-SECRET-99",
        entity_type="ACCOUNT",
        access_label="restricted_vip",
        status="ACTIVE",
        record_payload={"legal_name": "Top Secret VIP Corp", "tax_code": "0399999999"},
        created_at=t0,
        updated_at=t0,
    )
    session.add_all([rec_a1, rec_b1, rec_c1, rec_unmapped, rec_restr])
    session.flush()

    ver_a1_v1, _ = save_version(session, rec_a1, batch_id=b_a.id, payload=rec_a1.record_payload, checksum=payload_checksum(rec_a1.record_payload), row_anchor_hash="ah-a1-v1")
    ver_b1_v1, _ = save_version(session, rec_b1, batch_id=b_b.id, payload=rec_b1.record_payload, checksum=payload_checksum(rec_b1.record_payload), row_anchor_hash="ah-b1-v1")
    ver_c1_v1, _ = save_version(session, rec_c1, batch_id=b_c.id, payload=rec_c1.record_payload, checksum=payload_checksum(rec_c1.record_payload), row_anchor_hash="ah-c1-v1")
    ver_unm_v1, _ = save_version(session, rec_unmapped, batch_id=b_a.id, payload=rec_unmapped.record_payload, checksum=payload_checksum(rec_unmapped.record_payload), row_anchor_hash="ah-unm-v1")
    ver_restr_v1, _ = save_version(session, rec_restr, batch_id=b_a.id, payload=rec_restr.record_payload, checksum=payload_checksum(rec_restr.record_payload), row_anchor_hash="ah-res-v1")
    session.flush()

    # Save v2 for rec_a1 so pinned(v1) != latest(v2) triggers stale detection
    a1_v2_payload = {"legal_name": "Cong ty A1 Renamed v2", "tax_code": "0301111111"}
    ver_a1_v2, _ = save_version(session, rec_a1, batch_id=b_a.id, payload=a1_v2_payload, checksum=payload_checksum(a1_v2_payload), row_anchor_hash="ah-a1-v2")
    session.flush()

    run = MatchingRun(run_code="RUN-REG-01", entity_pool="ACCOUNT", status="COMPLETED", total_candidates=1)
    session.add(run)
    session.flush()

    pair = CandidatePair(
        matching_run_id=run.id,
        left_source_record_id=rec_a1.id,
        right_source_record_id=rec_b1.id,
        left_source_record_version_id=ver_a1_v1.id,
        right_source_record_version_id=ver_b1_v1.id,
        entity_type="ACCOUNT",
        total_score=96.0,
        decision_tier="HIGH_CONFIDENCE",
        proposed_category="MERGE_CANDIDATE",
        version=1,
    )
    session.add(pair)
    session.flush()

    task = ReviewTask(
        task_code="TSK-REG-01",
        task_type="PAIR_REVIEW",
        candidate_pair_id=pair.id,
        status="RESOLVED",
        priority="HIGH",
        created_at=t0,
        updated_at=t0,
    )
    session.add(task)
    session.flush()

    decision = ReviewDecision(
        id=uuid.UUID("00000000-0000-4000-8000-000000002001"),
        review_task_id=task.id,
        decision_type="DUPLICATE",
        proposed_by=actors["steward"].id,
        approved_by=actors["approver"].id,
        proposed_at=t0,
        approved_at=t0 + timedelta(minutes=5),
        status="APPROVED",
        is_active=True,
        is_latest=True,
        decision_rationale="Verified exact tax code duplicate",
        evidence_snapshot={"sensitive_snapshot_secret": "SHOULD_NOT_LEAK"},
        created_at=t0,
    )
    session.add(decision)
    session.flush()

    # Canonical entities: Active Account, Merged Redirect Account -> Active Account, Active Contact (0 fields), Restricted Account
    canon_acc = CanonicalEntity(
        id=uuid.UUID("00000000-0000-4000-8000-000000003001"),
        canonical_code="CAN-ACC-00003001",
        entity_type="ACCOUNT",
        status="ACTIVE",
        created_at=t0 + timedelta(minutes=10),
        updated_at=t0 + timedelta(minutes=10),
        created_by=actors["approver"].id,
    )
    canon_merged = CanonicalEntity(
        id=uuid.UUID("00000000-0000-4000-8000-000000003002"),
        canonical_code="CAN-ACC-00003002",
        entity_type="ACCOUNT",
        status="MERGED",
        redirect_to_canonical_id=canon_acc.id,
        retired_at=t0 + timedelta(minutes=12),
        retirement_reason="Merged into CAN-ACC-00003001 after dual approval",
        created_at=t0 + timedelta(minutes=2),
        updated_at=t0 + timedelta(minutes=12),
    )
    canon_con = CanonicalEntity(
        id=uuid.UUID("00000000-0000-4000-8000-000000003003"),
        canonical_code="CAN-CON-00003003",
        entity_type="CONTACT",
        status="ACTIVE",
        created_at=t0 + timedelta(minutes=15),
        updated_at=t0 + timedelta(minutes=15),
    )
    canon_restr = CanonicalEntity(
        id=uuid.UUID("00000000-0000-4000-8000-000000003004"),
        canonical_code="CAN-ACC-SECRET04",
        entity_type="ACCOUNT",
        status="ACTIVE",
        created_at=t0 + timedelta(minutes=20),
        updated_at=t0 + timedelta(minutes=20),
    )
    session.add_all([canon_acc, canon_merged, canon_con, canon_restr])
    session.flush()

    # Memberships: rec_a1 has 1 historical SUPERSEDED on canon_merged + 1 active USABLE on canon_acc
    mem_a1_hist = CanonicalMembership(
        id=uuid.UUID("00000000-0000-4000-8000-000000004001"),
        canonical_entity_id=canon_merged.id,
        source_record_id=rec_a1.id,
        source_record_version_id=ver_a1_v1.id,
        entity_type="ACCOUNT",
        valid_from=t0 + timedelta(minutes=2),
        valid_to=t0 + timedelta(minutes=10),
        status="SUPERSEDED",
        created_at=t0 + timedelta(minutes=2),
    )
    mem_a1_act = CanonicalMembership(
        id=uuid.UUID("00000000-0000-4000-8000-000000004002"),
        canonical_entity_id=canon_acc.id,
        source_record_id=rec_a1.id,
        source_record_version_id=ver_a1_v1.id,
        entity_type="ACCOUNT",
        valid_from=t0 + timedelta(minutes=10),
        valid_to=None,
        status="USABLE",
        review_decision_id=decision.id,
        created_at=t0 + timedelta(minutes=10),
    )
    mem_b1_act = CanonicalMembership(
        id=uuid.UUID("00000000-0000-4000-8000-000000004003"),
        canonical_entity_id=canon_acc.id,
        source_record_id=rec_b1.id,
        source_record_version_id=ver_b1_v1.id,
        entity_type="ACCOUNT",
        valid_from=t0 + timedelta(minutes=10),
        valid_to=None,
        status="USABLE",
        review_decision_id=decision.id,
        created_at=t0 + timedelta(minutes=10),
    )
    mem_c1_act = CanonicalMembership(
        id=uuid.UUID("00000000-0000-4000-8000-000000004004"),
        canonical_entity_id=canon_con.id,
        source_record_id=rec_c1.id,
        source_record_version_id=ver_c1_v1.id,
        entity_type="CONTACT",
        valid_from=t0 + timedelta(minutes=15),
        valid_to=None,
        status="USABLE",
        created_at=t0 + timedelta(minutes=15),
    )
    mem_restr_act = CanonicalMembership(
        id=uuid.UUID("00000000-0000-4000-8000-000000004005"),
        canonical_entity_id=canon_restr.id,
        source_record_id=rec_restr.id,
        source_record_version_id=ver_restr_v1.id,
        entity_type="ACCOUNT",
        valid_from=t0 + timedelta(minutes=20),
        valid_to=None,
        status="USABLE",
        created_at=t0 + timedelta(minutes=20),
    )
    session.add_all([mem_a1_hist, mem_a1_act, mem_b1_act, mem_c1_act, mem_restr_act])
    session.flush()

    # CanonicalField & Provenance for canon_acc (current + historical)
    cf_name_curr = CanonicalField(
        id=uuid.UUID("00000000-0000-4000-8000-000000005001"),
        canonical_entity_id=canon_acc.id,
        field_name="legal_name",
        field_value="SECRET_GOLDEN_LEGAL_NAME_DO_NOT_EXPOSE",
        precedence_rule="HIGHEST_TRUST_SOURCE",
        review_decision_id=decision.id,
        competing_values={"CRM_A": "SECRET_COMPETING_A", "CRM_B": "SECRET_COMPETING_B"},
        valid_from=t0 + timedelta(minutes=10),
        is_current=True,
        created_at=t0 + timedelta(minutes=10),
    )
    cf_tax_curr = CanonicalField(
        id=uuid.UUID("00000000-0000-4000-8000-000000005002"),
        canonical_entity_id=canon_acc.id,
        field_name="tax_code",
        field_value="SECRET_TAX_0301111111",
        precedence_rule="EXACT_CONSENSUS",
        review_decision_id=decision.id,
        valid_from=t0 + timedelta(minutes=10),
        is_current=True,
        created_at=t0 + timedelta(minutes=10),
    )
    cf_name_old = CanonicalField(
        id=uuid.UUID("00000000-0000-4000-8000-000000005003"),
        canonical_entity_id=canon_acc.id,
        field_name="legal_name",
        field_value="OLD_SECRET_NAME",
        precedence_rule="INITIAL_INGEST",
        valid_from=t0,
        valid_to=t0 + timedelta(minutes=9),
        is_current=False,
        created_at=t0,
    )
    session.add_all([cf_name_curr, cf_tax_curr, cf_name_old])
    session.flush()

    session.add_all([
        CanonicalFieldProvenance(
            canonical_field_id=cf_name_curr.id,
            source_record_id=rec_a1.id,
            source_record_version_id=ver_a1_v1.id,
            source_field_name="legal_name",
            provenance_type="DIRECT_SOURCE",
            created_at=t0 + timedelta(minutes=10),
        ),
        CanonicalFieldProvenance(
            canonical_field_id=cf_tax_curr.id,
            source_record_id=rec_b1.id,
            source_record_version_id=ver_b1_v1.id,
            source_field_name="tax_code",
            provenance_type="DIRECT_SOURCE",
            created_at=t0 + timedelta(minutes=10),
        ),
    ])

    # Audit events: scoped decision approval + canonical activation + UNRELATED audit event
    reviewed_snap = {
        "target": "pair",
        "target_id": str(pair.id),
        "versions": {str(rec_a1.id): str(ver_a1_v1.id), str(rec_b1.id): str(ver_b1_v1.id)},
    }
    ae_approve = AuditEvent(
        event_type="DECISION_APPROVED",
        actor_id=actors["approver"].id,
        actor_username=actors["approver"].username,
        target_entity_type="review_decisions",
        target_entity_id=str(decision.id),
        action="APPROVE",
        details_payload={"reviewed_snapshot": reviewed_snap, "sensitive_audit_note": "DO_NOT_RETURN_RAW_AUDIT"},
        event_hash=hashlib.sha256(b"approve").hexdigest(),
        created_at=t0 + timedelta(minutes=5),
    )
    ae_canon = AuditEvent(
        event_type="CANONICAL_ACTIVATION",
        actor_id=actors["approver"].id,
        actor_username=actors["approver"].username,
        target_entity_type="canonical_entities",
        target_entity_id=str(canon_acc.id),
        action="MERGE",
        details_payload={"internal_note": "SENSITIVE_ENTITY_AUDIT_PAYLOAD"},
        event_hash=hashlib.sha256(b"canon").hexdigest(),
        created_at=t0 + timedelta(minutes=10),
    )
    ae_unrelated = AuditEvent(
        event_type="OTHER_ENTITY_EVENT",
        actor_id=actors["admin"].id,
        actor_username=actors["admin"].username,
        target_entity_type="canonical_entities",
        target_entity_id=str(canon_restr.id),
        action="CREATE",
        details_payload={"secret_unrelated": "MUST_NEVER_APPEAR_IN_CANON_ACC"},
        event_hash=hashlib.sha256(b"unrelated").hexdigest(),
        created_at=t0 + timedelta(minutes=20),
    )
    session.add_all([ae_approve, ae_canon, ae_unrelated])
    session.commit()
    return {
        "rec_a1": rec_a1,
        "rec_b1": rec_b1,
        "rec_c1": rec_c1,
        "rec_unmapped": rec_unmapped,
        "rec_restr": rec_restr,
        "ver_a1_v1": ver_a1_v1,
        "ver_a1_v2": ver_a1_v2,
        "canon_acc": canon_acc,
        "canon_merged": canon_merged,
        "canon_con": canon_con,
        "canon_restr": canon_restr,
        "decision": decision,
    }


def test_canonical_entities_list_filters_pagination_and_no_restricted_count_leak(client, db_session):
    actors = _seed_0009_actors(db_session)
    data = _seed_registry_dataset(db_session, actors)

    # All authorized roles (including multi-role user where only AUDITOR has RECORD_VIEW) succeed;
    # restricted CAN-ACC-SECRET04 is EXCLUDED before count/pagination even for ADMINISTRATOR!
    for hdr_key in ("steward_headers", "approver_headers", "auditor_headers", "admin_headers", "multi_valid_headers"):
        res = client.get("/api/canonical/entities", headers=actors[hdr_key])
        assert res.status_code == 200, res.text
        body = res.json()
        assert body["contract_status"] == "PROPOSED_W07"
        assert body["metadata_only"] is True
        assert body["total"] == 3
        codes = [item["canonical_code"] for item in body["entities"]]
        assert "CAN-ACC-SECRET04" not in codes
        assert set(codes) == {"CAN-ACC-00003001", "CAN-ACC-00003002", "CAN-CON-00003003"}

    # Check active vs total membership counts clearly distinguished
    r_active = client.get("/api/canonical/entities?entity_type=ACCOUNT&status=ACTIVE", headers=actors["auditor_headers"])
    assert r_active.status_code == 200
    assert r_active.json()["total"] == 1
    item = r_active.json()["entities"][0]
    assert item["canonical_code"] == data["canon_acc"].canonical_code
    assert item["active_membership_count"] == 2
    assert item["total_membership_count"] == 2

    # Filter status=MERGED works and counts accurately
    r_merged = client.get("/api/canonical/entities?status=MERGED", headers=actors["steward_headers"])
    assert r_merged.status_code == 200
    assert r_merged.json()["total"] == 1
    assert r_merged.json()["entities"][0]["active_membership_count"] == 0
    assert r_merged.json()["entities"][0]["total_membership_count"] == 1

    # Invalid enum filters -> 422
    assert client.get("/api/canonical/entities?entity_type=LEAD", headers=actors["steward_headers"]).status_code == 422
    assert client.get("/api/canonical/entities?status=DELETED", headers=actors["steward_headers"]).status_code == 422

    # Pagination
    p1 = client.get("/api/canonical/entities?limit=2&offset=0", headers=actors["steward_headers"]).json()
    p2 = client.get("/api/canonical/entities?limit=2&offset=2", headers=actors["steward_headers"]).json()
    assert p1["total"] == 3 and len(p1["entities"]) == 2
    assert p2["total"] == 3 and len(p2["entities"]) == 1
    assert {e["id"] for e in p1["entities"]}.isdisjoint({e["id"] for e in p2["entities"]})


def test_canonical_detail_by_id_and_by_code_redirects_and_anomalies(client, db_session):
    actors = _seed_0009_actors(db_session)
    data = _seed_registry_dataset(db_session, actors)

    # Static route /by-code/{code} works (not shadowed by /{canonical_id}) and malformed UUID -> 422
    r_bad_uuid = client.get("/api/canonical/entities/not-a-uuid", headers=actors["steward_headers"])
    assert r_bad_uuid.status_code == 422
    r_404_id = client.get(f"/api/canonical/entities/{uuid.uuid4()}", headers=actors["steward_headers"])
    assert r_404_id.status_code == 404
    r_404_code = client.get("/api/canonical/entities/by-code/CAN-ACC-MISSING", headers=actors["steward_headers"])
    assert r_404_code.status_code == 404

    # Lookup MERGED entity by code does NOT auto-follow redirect; returns explicit redirect_info
    r_merged = client.get(f"/api/canonical/entities/by-code/{data['canon_merged'].canonical_code}", headers=actors["auditor_headers"])
    assert r_merged.status_code == 200, r_merged.text
    merged_body = r_merged.json()
    assert merged_body["id"] == str(data["canon_merged"].id)
    assert merged_body["status"] == "MERGED"
    assert merged_body["redirect_info"]["has_redirect"] is True
    assert merged_body["redirect_info"]["auto_followed"] is False
    assert merged_body["redirect_info"]["redirect_to_canonical_id"] == str(data["canon_acc"].id)
    assert merged_body["redirect_info"]["target_canonical_code"] == data["canon_acc"].canonical_code
    assert merged_body["redirect_info"]["target_accessible"] is True
    assert merged_body["redirect_info"]["is_valid"] is True

    # Lookup CAN-ACC-00003001 by id returns membership summary, pinned vs latest version, no sensitive payload
    r_det = client.get(f"/api/canonical/entities/{data['canon_acc'].id}", headers=actors["steward_headers"])
    assert r_det.status_code == 200, r_det.text
    det_body = r_det.json()
    assert det_body["membership_summary"]["active_membership_count"] == 2
    assert len(det_body["memberships"]) == 2
    assert len(det_body["review_decisions"]) == 1
    assert det_body["review_decisions"][0]["snapshot_redacted"] is True
    assert "Cong ty Bi mat Payload A1" not in r_det.text
    assert "SHOULD_NOT_LEAK" not in r_det.text

    # 1. Verify schema 0014 enforces chk_canonical_no_self_redirect at DB level and rolls back cleanly
    data["canon_merged"].redirect_to_canonical_id = data["canon_merged"].id
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()
    assert db_session.get(CanonicalEntity, data["canon_merged"].id).redirect_to_canonical_id == data["canon_acc"].id

    # 2. Verify 2-hop circular redirect (A -> B -> A) is allowed by DB but detected cleanly by Registry API
    data["canon_acc"].redirect_to_canonical_id = data["canon_merged"].id
    db_session.commit()
    r_circ = client.get(f"/api/canonical/entities/{data['canon_merged'].id}", headers=actors["admin_headers"])
    assert r_circ.status_code == 200
    circ_body = r_circ.json()
    assert circ_body["redirect_info"]["is_valid"] is False
    assert circ_body["redirect_info"]["anomaly"] == "CIRCULAR_REDIRECT"
    assert any(w["code"] == "CIRCULAR_REDIRECT" for w in circ_body["consistency_warnings"])


def test_source_to_canonical_mappings_and_link_history_versions_and_0014_constraints(client, db_session):
    actors = _seed_0009_actors(db_session)
    data = _seed_registry_dataset(db_session, actors)

    # Validation & 404 checks on /mappings
    assert client.get("/api/canonical/mappings", headers=actors["steward_headers"]).status_code == 422
    assert client.get("/api/canonical/mappings?source_key=ACC-1001", headers=actors["steward_headers"]).status_code == 422
    assert (
        client.get(
            f"/api/canonical/mappings?source_record_id={data['rec_a1'].id}&source_key=ACC-1001",
            headers=actors["steward_headers"],
        ).status_code
        == 422
    )
    assert client.get(f"/api/canonical/mappings?source_record_id={uuid.uuid4()}", headers=actors["steward_headers"]).status_code == 404

    # Lookup by full tuple (CRM_A, ACCOUNT, ACC-1001)
    r_tuple = client.get(
        "/api/canonical/mappings?source_system_code=CRM_A&entity_type=ACCOUNT&source_key=ACC-1001&include_historical=true",
        headers=actors["approver_headers"],
    )
    assert r_tuple.status_code == 200, r_tuple.text
    tb = r_tuple.json()
    assert tb["lookup_mode"] == "BY_SOURCE_TUPLE"
    assert tb["mapping_status"] == "ACTIVE_MAPPED"
    assert tb["active_canonical_entity"]["canonical_code"] == "CAN-ACC-00003001"
    assert tb["total_links"] == 2
    assert "Cong ty Bi mat Payload A1" not in r_tuple.text

    # Unmapped source record returns 200 with mapping_status=UNMAPPED & active_canonical_entity=None
    r_unm = client.get(
        f"/api/canonical/mappings?source_record_id={data['rec_unmapped'].id}",
        headers=actors["steward_headers"],
    )
    assert r_unm.status_code == 200
    assert r_unm.json()["mapping_status"] == "UNMAPPED"
    assert r_unm.json()["active_canonical_entity"] is None
    assert r_unm.json()["entity_links"] == []

    # Link history distinguishes pinned vs reviewed vs matched vs latest & detects stale activation
    r_links = client.get(
        f"/api/canonical/source-records/{data['rec_a1'].id}/links",
        headers=actors["auditor_headers"],
    )
    assert r_links.status_code == 200, r_links.text
    lb = r_links.json()
    assert lb["total"] == 2
    assert lb["has_stale_source_since_activation"] is True
    act = lb["active_link"]
    assert act["pinned_version"]["version_id"] == str(data["ver_a1_v1"].id)
    assert act["pinned_version"]["version_number"] == 1
    assert act["reviewed_version"]["version_id"] == str(data["ver_a1_v1"].id)
    assert act["matched_version"]["version_id"] == str(data["ver_a1_v1"].id)
    assert act["latest_version"]["version_id"] == str(data["ver_a1_v2"].id)
    assert act["latest_version"]["version_number"] == 2
    assert lb["links"][0]["status"] == "SUPERSEDED"
    assert lb["links"][1]["status"] == "USABLE"

    # Schema 0014 enforces single-active membership (uq_active_canonical_membership); rollback preserves valid state
    now_dt = datetime.now(timezone.utc)
    db_session.add(
        CanonicalMembership(
            canonical_entity_id=data["canon_merged"].id,
            source_record_id=data["rec_a1"].id,
            source_record_version_id=data["ver_a1_v2"].id,
            entity_type="ACCOUNT",
            valid_from=now_dt,
            valid_to=None,
            status="USABLE",
            created_at=now_dt,
        )
    )
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()

    r_ok_map = client.get(
        f"/api/canonical/mappings?source_record_id={data['rec_a1'].id}&include_historical=true",
        headers=actors["admin_headers"],
    )
    assert r_ok_map.status_code == 200
    assert r_ok_map.json()["total_links"] == 2
    assert r_ok_map.json()["active_canonical_entity"]["canonical_entity_id"] == str(data["canon_acc"].id)


def test_canonical_provenance_scoped_redacted_and_handles_zero_fields(client, db_session):
    actors = _seed_0009_actors(db_session)
    data = _seed_registry_dataset(db_session, actors)

    # Entity with CanonicalFields & Provenance
    r_prov = client.get(
        f"/api/canonical/entities/{data['canon_acc'].id}/provenance?current_only=true&limit=1&offset=0",
        headers=actors["auditor_headers"],
    )
    assert r_prov.status_code == 200, r_prov.text
    pb = r_prov.json()
    assert pb["total_fields"] == 2
    assert len(pb["field_provenance"]) == 1
    fp = pb["field_provenance"][0]
    assert fp["field_name"] == "legal_name"
    assert fp["field_value_redacted"] is True
    assert fp["competing_values_redacted"] is True
    assert fp["has_competing_values"] is True
    assert fp["provenance_sources"][0]["source_system_code"] == "CRM_A"
    assert fp["provenance_sources"][0]["version_number"] == 1
    assert len(pb["membership_lineage"]) == 2
    assert len(pb["review_decisions"]) == 1
    assert len(pb["audit_trail"]) == 2
    # Sensitive values & unrelated audit payload must NEVER appear
    raw_text = r_prov.text
    for forbidden in (
        "SECRET_GOLDEN_LEGAL_NAME_DO_NOT_EXPOSE",
        "SECRET_COMPETING_A",
        "SECRET_TAX_0301111111",
        "Cong ty Bi mat Payload",
        "SHOULD_NOT_LEAK",
        "DO_NOT_RETURN_RAW_AUDIT",
        "SENSITIVE_ENTITY_AUDIT_PAYLOAD",
        "MUST_NEVER_APPEAR_IN_CANON_ACC",
    ):
        assert forbidden not in raw_text

    # Filter field_name & current_only=false
    r_hist = client.get(
        f"/api/canonical/entities/{data['canon_acc'].id}/provenance?field_name=legal_name&current_only=false",
        headers=actors["steward_headers"],
    )
    assert r_hist.status_code == 200
    assert r_hist.json()["total_fields"] == 2

    # Entity with memberships only and 0 CanonicalField rows still returns 200 cleanly
    r_zero = client.get(
        f"/api/canonical/entities/{data['canon_con'].id}/provenance",
        headers=actors["steward_headers"],
    )
    assert r_zero.status_code == 200, r_zero.text
    zb = r_zero.json()
    assert zb["total_fields"] == 0
    assert zb["field_provenance"] == []
    assert len(zb["membership_lineage"]) == 1


def test_rbac_permission_revocation_edge_cases_and_admin_access_label_fail_closed(client, db_session):
    actors = _seed_0009_actors(db_session)
    data = _seed_registry_dataset(db_session, actors)

    endpoints = [
        "/api/canonical/entities",
        f"/api/canonical/entities/{data['canon_acc'].id}",
        f"/api/canonical/entities/by-code/{data['canon_acc'].canonical_code}",
        f"/api/canonical/mappings?source_record_id={data['rec_a1'].id}",
        f"/api/canonical/source-records/{data['rec_a1'].id}/links",
        f"/api/canonical/entities/{data['canon_acc'].id}/provenance",
    ]
    # 1. Missing / bad JWT -> 401; guest / revoked -> 403
    for ep in endpoints:
        assert client.get(ep).status_code == 401
        assert client.get(ep, headers={"Authorization": "Bearer bad.jwt"}).status_code == 401
        assert client.get(ep, headers=actors["guest_headers"]).status_code == 403
        assert client.get(ep, headers=actors["revoked_headers"]).status_code == 403

    # 2. Restricted access_label MUST fail closed 403 EVEN for ADMINISTRATOR (no count/detail leak!)
    restricted_endpoints = [
        f"/api/canonical/entities/{data['canon_restr'].id}",
        f"/api/canonical/entities/by-code/{data['canon_restr'].canonical_code}",
        f"/api/canonical/mappings?source_record_id={data['rec_restr'].id}",
        f"/api/canonical/source-records/{data['rec_restr'].id}/links",
        f"/api/canonical/entities/{data['canon_restr'].id}/provenance",
    ]
    for hdr_key in ("admin_headers", "auditor_headers", "steward_headers"):
        for rep in restricted_endpoints:
            r_res = client.get(rep, headers=actors[hdr_key])
            assert r_res.status_code == 403, f"Expected 403 for {hdr_key} on {rep}"
            assert r_res.json()["detail"]["code"] == "ACCESS_LABEL_RESTRICTED"
            assert "Top Secret VIP Corp" not in r_res.text

    # 3. Role with LAST RolePermission deleted -> NO fallback to role-based auth!
    # Initially multi_valid (EMPTY_HELPER + AUDITOR) works on /entities because AUDITOR has RECORD_VIEW & AUDIT_VIEW
    assert client.get("/api/canonical/entities", headers=actors["multi_valid_headers"]).status_code == 200
    # Delete ALL RolePermission rows on AUDITOR role (removing even the last permission)
    db_session.query(RolePermission).filter_by(role_id=actors["roles"]["AUDITOR"].id).delete()
    db_session.commit()
    # Stale JWT claiming roles=["AUDITOR"] MUST now get 403 across all registry endpoints
    for ep in endpoints:
        assert client.get(ep, headers=actors["auditor_headers"]).status_code == 403
        assert client.get(ep, headers=actors["multi_valid_headers"]).status_code == 403

    # 4. Also verify Review/Approval last-permission revocation: delete DECISION_APPROVE & RECORD_VIEW from APPROVER -> 403
    db_session.query(RolePermission).filter_by(role_id=actors["roles"]["APPROVER"].id).delete()
    db_session.commit()
    stale_approver_h = {
        "Authorization": f"Bearer {create_access_token(actors['approver'].id, actors['approver'].username, roles=['APPROVER'], permissions=['DECISION_APPROVE'])}"
    }
    assert client.get("/api/review/proposals/pending", headers=stale_approver_h).status_code == 403
    assert client.get("/api/review/decisions", headers=stale_approver_h).status_code == 403


def test_canonical_registry_endpoints_strictly_read_only_and_alembic_head_compatible(tmp_path, sqlite_migrate):
    db_path = tmp_path / "w07_stage3a_alembic.db"
    sqlite_migrate(db_path, "head", foreign_keys=True)
    engine = create_engine(
        f"sqlite:///{db_path.as_posix()}",
        connect_args={"check_same_thread": False},
    )

    @event.listens_for(engine, "connect")
    def _fk(dbapi_conn, _):
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()

    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    session = SessionLocal()
    try:
        # Use 0009 seeded roles/permissions directly from Alembic DB
        steward_role = session.query(Role).filter_by(role_code="DATA_STEWARD").one()
        approver_role = session.query(Role).filter_by(role_code="APPROVER").one()
        admin_role = session.query(Role).filter_by(role_code="ADMINISTRATOR").one()
        auditor_role = session.query(Role).filter_by(role_code="AUDITOR").one()

        stew = User(username="al_stew", email="al_stew@ex.com", full_name="Al Stew", password_hash=get_password_hash("pw"), status="ACTIVE", is_active=True)
        appr = User(username="al_appr", email="al_appr@ex.com", full_name="Al Appr", password_hash=get_password_hash("pw"), status="ACTIVE", is_active=True)
        adm = User(username="al_adm", email="al_adm@ex.com", full_name="Al Adm", password_hash=get_password_hash("pw"), status="ACTIVE", is_active=True)
        aud = User(username="al_aud", email="al_aud@ex.com", full_name="Al Aud", password_hash=get_password_hash("pw"), status="ACTIVE", is_active=True)
        session.add_all([stew, appr, adm, aud])
        session.flush()
        session.add_all([
            UserRole(user_id=stew.id, role_id=steward_role.id),
            UserRole(user_id=appr.id, role_id=approver_role.id),
            UserRole(user_id=adm.id, role_id=admin_role.id),
            UserRole(user_id=aud.id, role_id=auditor_role.id),
        ])
        session.commit()
        actors = {
            "steward": stew,
            "approver": appr,
            "admin": adm,
            "steward_headers": {"Authorization": f"Bearer {create_access_token(stew.id, stew.username, ['DATA_STEWARD'])}"},
            "auditor_headers": {"Authorization": f"Bearer {create_access_token(aud.id, aud.username, ['AUDITOR'])}"},
            "admin_headers": {"Authorization": f"Bearer {create_access_token(adm.id, adm.username, ['ADMINISTRATOR'])}"},
        }
        data = _seed_registry_dataset(session, actors)

        tables = [
            "canonical_entities",
            "canonical_memberships",
            "canonical_fields",
            "canonical_field_provenance",
            "review_decisions",
            "source_records",
            "audit_events",
        ]
        before_counts = {
            t: session.execute(text(f"SELECT COUNT(*) FROM {t}")).scalar()
            for t in tables
        }

        def override_db():
            yield session

        app.dependency_overrides[get_db] = override_db
        try:
            with TestClient(app) as tc:
                openapi = tc.get("/openapi.json").json()
                for path, method in (
                    ("/api/canonical/entities", "get"),
                    ("/api/canonical/mappings", "get"),
                    ("/api/canonical/source-records/{source_record_id}/links", "get"),
                    ("/api/canonical/decisions/{decision_id}/activate", "post"),
                ):
                    responses = openapi["paths"][path][method]["responses"]
                    assert responses["403"]["content"]["application/json"]["schema"]["$ref"].endswith(
                        "/RegistryErrorEnvelope"
                    )
                    assert responses["422"]["content"]["application/json"]["schema"]["$ref"].endswith(
                        "/RegistryValidationEnvelope"
                    )
                error_fields = openapi["components"]["schemas"]["RegistryErrorDetail"]["properties"]
                assert {"code", "message", "source_record_id", "active_membership_ids"}.issubset(error_fields)

                assert tc.get("/api/canonical/entities", headers=actors["steward_headers"]).status_code == 200
                assert tc.get(f"/api/canonical/entities/{data['canon_acc'].id}", headers=actors["auditor_headers"]).status_code == 200
                assert tc.get(f"/api/canonical/entities/by-code/{data['canon_merged'].canonical_code}", headers=actors["steward_headers"]).status_code == 200
                assert tc.get(f"/api/canonical/mappings?source_record_id={data['rec_a1'].id}", headers=actors["auditor_headers"]).status_code == 200
                assert tc.get(f"/api/canonical/source-records/{data['rec_a1'].id}/links", headers=actors["steward_headers"]).status_code == 200
                assert tc.get(f"/api/canonical/entities/{data['canon_acc'].id}/provenance", headers=actors["admin_headers"]).status_code == 200
        finally:
            app.dependency_overrides.pop(get_db, None)

        after_counts = {
            t: session.execute(text(f"SELECT COUNT(*) FROM {t}")).scalar()
            for t in tables
        }
        assert before_counts == after_counts
    finally:
        session.close()
        engine.dispose()


def test_stage4_incompatible_role_permission_redirect_redaction_depth_and_sql_readonly(client, db_session):
    actors = _seed_0009_actors(db_session)
    data = _seed_registry_dataset(db_session, actors)

    # 1. Incompatible role + permission binding MUST NOT bypass authorization:
    # Remove DECISION_PROPOSE from DATA_STEWARD, grant DECISION_PROPOSE ONLY to ROGUE_HELPER role,
    # assign BOTH roles to test_mix user, and verify /api/review/.../proposal rejects 403!
    rogue_role = Role(role_code="ROGUE_HELPER", role_name="Rogue Helper")
    db_session.add(rogue_role)
    db_session.flush()
    db_session.add(RolePermission(role_id=rogue_role.id, permission_id=actors["perms"]["DECISION_PROPOSE"].id))
    db_session.query(RolePermission).filter_by(
        role_id=actors["roles"]["DATA_STEWARD"].id,
        permission_id=actors["perms"]["DECISION_PROPOSE"].id,
    ).delete()
    mix_user = User(
        username="mix_incompatible",
        email="mix_incompatible@example.com",
        full_name="Mix Incompatible",
        password_hash=get_password_hash("pw"),
        status="ACTIVE",
        is_active=True,
    )
    db_session.add(mix_user)
    db_session.flush()
    db_session.add_all([
        UserRole(user_id=mix_user.id, role_id=actors["roles"]["DATA_STEWARD"].id),
        UserRole(user_id=mix_user.id, role_id=rogue_role.id),
    ])
    # Create an open task for proposal attempt
    open_task = db_session.query(ReviewTask).filter_by(task_code="TSK-REG-01").one()
    mix_h = {"Authorization": f"Bearer {create_access_token(mix_user.id, mix_user.username, ['DATA_STEWARD', 'ROGUE_HELPER'])}"}
    db_session.commit()
    assert (
        client.post(
            f"/api/review/tasks/{open_task.id}/proposal",
            headers=mix_h,
            json={"task_id": str(open_task.id), "decision_type": "DUPLICATE", "decision_rationale": "Attempt cross-role permission bypass."},
        ).status_code
        == 403
    )

    # 2. Restricted SourceRecord MUST return 403 ACCESS_LABEL_RESTRICTED with zero IDs leaked
    for path in (
        f"/api/canonical/mappings?source_record_id={data['rec_restr'].id}",
        f"/api/canonical/source-records/{data['rec_restr'].id}/links",
    ):
        r_restr = client.get(path, headers=actors["admin_headers"])
        assert r_restr.status_code == 403
        assert r_restr.json()["detail"]["code"] == "ACCESS_LABEL_RESTRICTED"
        assert "active_membership_ids" not in r_restr.text

    # 3. Redirect target restricted MUST NOT leak target canonical_id, canonical_code, or status
    data["canon_merged"].redirect_to_canonical_id = data["canon_restr"].id
    db_session.commit()
    r_red = client.get(f"/api/canonical/entities/{data['canon_merged'].id}", headers=actors["admin_headers"])
    assert r_red.status_code == 200, r_red.text
    red_info = r_red.json()["redirect_info"]
    assert red_info["has_redirect"] is True
    assert red_info["target_accessible"] is False
    assert red_info["redirect_to_canonical_id"] is None
    assert red_info["target_canonical_code"] is None
    assert str(data["canon_restr"].id) not in r_red.text
    assert data["canon_restr"].canonical_code not in r_red.text

    # 4. Redirect chain exceeding verification limit (>16 hops) flags REDIRECT_CHAIN_DEPTH_EXCEEDED
    chain_entities = []
    t_chain = datetime(2026, 12, 10, 10, 0, 0, tzinfo=timezone.utc)
    for idx in range(20):
        ce = CanonicalEntity(
            canonical_code=f"CAN-ACC-CH{idx:03d}",
            entity_type="ACCOUNT",
            status="MERGED" if idx < 19 else "ACTIVE",
            created_at=t_chain,
            updated_at=t_chain,
        )
        chain_entities.append(ce)
        db_session.add(ce)
    db_session.flush()
    for idx in range(19):
        chain_entities[idx].redirect_to_canonical_id = chain_entities[idx + 1].id
    db_session.commit()
    r_chain = client.get(f"/api/canonical/entities/{chain_entities[0].id}", headers=actors["admin_headers"])
    assert r_chain.status_code == 200
    assert r_chain.json()["redirect_info"]["is_valid"] is False
    assert r_chain.json()["redirect_info"]["anomaly"] == "REDIRECT_CHAIN_DEPTH_EXCEEDED"
    assert any(w["code"] == "REDIRECT_CHAIN_DEPTH_EXCEEDED" for w in r_chain.json()["consistency_warnings"])

    # 5. Capture raw SQL statements & row content on 0014 across 200 / 401 / 403 / 404 / 422 -> ZERO DML writes
    before_rows = {
        "entities": [(str(r.id), r.status, str(r.redirect_to_canonical_id)) for r in db_session.query(CanonicalEntity).order_by(CanonicalEntity.id).all()],
        "memberships": [(str(m.id), m.status, str(m.valid_to)) for m in db_session.query(CanonicalMembership).order_by(CanonicalMembership.id).all()],
        "decisions": [(str(d.id), d.status, d.is_active) for d in db_session.query(ReviewDecision).order_by(ReviewDecision.id).all()],
    }

    executed_sql: list[str] = []

    def capture_sql(conn, cursor, statement, parameters, context, executemany):
        executed_sql.append(statement.strip())

    engine = db_session.get_bind()
    event.listen(engine, "before_cursor_execute", capture_sql)
    try:
        assert client.get("/api/canonical/entities", headers=actors["admin_headers"]).status_code == 200
        assert client.get(f"/api/canonical/entities/{chain_entities[19].id}", headers=actors["admin_headers"]).status_code == 200
        assert client.get(f"/api/canonical/entities/by-code/{chain_entities[19].canonical_code}", headers=actors["admin_headers"]).status_code == 200
        assert client.get(f"/api/canonical/entities/{chain_entities[19].id}/provenance", headers=actors["admin_headers"]).status_code == 200
        assert client.get(f"/api/canonical/mappings?source_record_id={data['rec_unmapped'].id}", headers=actors["admin_headers"]).status_code == 200
        assert client.get("/api/canonical/entities").status_code == 401
        assert client.get(f"/api/canonical/entities/{data['canon_restr'].id}", headers=actors["admin_headers"]).status_code == 403
        assert client.get(f"/api/canonical/entities/{uuid.uuid4()}", headers=actors["admin_headers"]).status_code == 404
        assert client.get("/api/canonical/entities/not-uuid", headers=actors["admin_headers"]).status_code == 422
    finally:
        event.remove(engine, "before_cursor_execute", capture_sql)

    write_statements = [
        stmt for stmt in executed_sql
        if stmt.upper().startswith(("INSERT", "UPDATE", "DELETE", "REPLACE"))
    ]
    assert write_statements == [], f"Unexpected write SQL detected during read-only calls: {write_statements}"

    after_rows = {
        "entities": [(str(r.id), r.status, str(r.redirect_to_canonical_id)) for r in db_session.query(CanonicalEntity).order_by(CanonicalEntity.id).all()],
        "memberships": [(str(m.id), m.status, str(m.valid_to)) for m in db_session.query(CanonicalMembership).order_by(CanonicalMembership.id).all()],
        "decisions": [(str(d.id), d.status, d.is_active) for d in db_session.query(ReviewDecision).order_by(ReviewDecision.id).all()],
    }
    assert before_rows == after_rows


def test_pre0014_schema_0013_anomalies_and_readonly_sql(tmp_path, sqlite_migrate):
    """Verify Registry anomaly detection strictly against an isolated Alembic 0013 database."""
    db_path = tmp_path / "w07_pre0014_anomalies.db"
    sqlite_migrate(db_path, "0013", foreign_keys=True)
    engine = create_engine(
        f"sqlite:///{db_path.as_posix()}",
        connect_args={"check_same_thread": False},
    )

    @event.listens_for(engine, "connect")
    def _fk(dbapi_conn, _):
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()

    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    session = SessionLocal()
    try:
        steward_role = session.query(Role).filter_by(role_code="DATA_STEWARD").one()
        approver_role = session.query(Role).filter_by(role_code="APPROVER").one()
        admin_role = session.query(Role).filter_by(role_code="ADMINISTRATOR").one()
        stew = User(username="p13_stew", email="p13_stew@ex.com", full_name="P13 Stew", password_hash=get_password_hash("pw"), status="ACTIVE", is_active=True)
        appr = User(username="p13_appr", email="p13_appr@ex.com", full_name="P13 Appr", password_hash=get_password_hash("pw"), status="ACTIVE", is_active=True)
        adm = User(username="p13_adm", email="p13_adm@ex.com", full_name="P13 Adm", password_hash=get_password_hash("pw"), status="ACTIVE", is_active=True)
        session.add_all([stew, appr, adm])
        session.flush()
        session.add_all([
            UserRole(user_id=stew.id, role_id=steward_role.id),
            UserRole(user_id=appr.id, role_id=approver_role.id),
            UserRole(user_id=adm.id, role_id=admin_role.id),
        ])
        session.commit()

        admin_h = {"Authorization": f"Bearer {create_access_token(adm.id, adm.username, ['ADMINISTRATOR'])}"}
        data = _seed_registry_dataset(session, {"steward": stew, "approver": appr, "admin": adm})

        # Seed pre-0014 anomalies directly on schema 0013:
        # 1) Self-redirect on canon_merged
        # 2) Duplicate active USABLE+valid_to=None memberships on internal_sales rec_c1 (isolated from rec_restr)
        # 3) Duplicate active USABLE+valid_to=None memberships on restricted_vip rec_restr
        now_dt = datetime.now(timezone.utc)
        data["canon_merged"].redirect_to_canonical_id = data["canon_merged"].id
        canon_con_dup = CanonicalEntity(
            canonical_code="CAN-CON-PRE14DUP",
            entity_type="CONTACT",
            status="ACTIVE",
            created_at=now_dt,
            updated_at=now_dt,
        )
        session.add(canon_con_dup)
        session.flush()
        session.add_all([
            CanonicalMembership(
                canonical_entity_id=canon_con_dup.id,
                source_record_id=data["rec_c1"].id,
                entity_type="CONTACT",
                valid_from=now_dt,
                valid_to=None,
                status="USABLE",
                created_at=now_dt,
            ),
            CanonicalMembership(
                canonical_entity_id=data["canon_acc"].id,
                source_record_id=data["rec_restr"].id,
                entity_type="ACCOUNT",
                valid_from=now_dt,
                valid_to=None,
                status="USABLE",
                created_at=now_dt,
            ),
        ])
        session.commit()

        executed_sql: list[str] = []

        def capture_sql(conn, cursor, statement, parameters, context, executemany):
            executed_sql.append(statement.strip())

        event.listen(engine, "before_cursor_execute", capture_sql)

        def override_db():
            yield session

        app.dependency_overrides[get_db] = override_db
        try:
            with TestClient(app) as tc:
                r_self = tc.get(f"/api/canonical/entities/{data['canon_merged'].id}", headers=admin_h)
                assert r_self.status_code == 200
                assert r_self.json()["redirect_info"]["is_valid"] is False
                assert r_self.json()["redirect_info"]["anomaly"] == "SELF_REDIRECT"

                r_dup_map = tc.get(f"/api/canonical/mappings?source_record_id={data['rec_c1'].id}", headers=admin_h)
                assert r_dup_map.status_code == 409
                assert r_dup_map.json()["detail"]["code"] == "MULTIPLE_ACTIVE_CANONICAL_MEMBERSHIPS"

                r_dup_links = tc.get(f"/api/canonical/source-records/{data['rec_c1'].id}/links", headers=admin_h)
                assert r_dup_links.status_code == 409
                assert r_dup_links.json()["detail"]["code"] == "MULTIPLE_ACTIVE_CANONICAL_MEMBERSHIPS"

                # Restricted record with 2 active links MUST STILL return 403 (never 409 or IDs leaked)
                for path in (
                    f"/api/canonical/mappings?source_record_id={data['rec_restr'].id}",
                    f"/api/canonical/source-records/{data['rec_restr'].id}/links",
                ):
                    r_restr = tc.get(path, headers=admin_h)
                    assert r_restr.status_code == 403
                    assert r_restr.json()["detail"]["code"] == "ACCESS_LABEL_RESTRICTED"
                    assert "active_membership_ids" not in r_restr.text
        finally:
            event.remove(engine, "before_cursor_execute", capture_sql)
            app.dependency_overrides.pop(get_db, None)

        write_statements = [
            stmt for stmt in executed_sql
            if stmt.upper().startswith(("INSERT", "UPDATE", "DELETE", "REPLACE"))
        ]
        assert write_statements == []
    finally:
        session.close()
        engine.dispose()


def test_migration_0013_to_0014_upgrade_and_registry_compatibility(tmp_path, sqlite_migrate):
    """Upgrade 0013 -> 0014 with valid synthetic fixtures and confirm all Registry APIs work on 0014."""
    db_path = tmp_path / "w07_upgrade_0013_to_0014.db"
    sqlite_migrate(db_path, "0013", foreign_keys=True)
    engine_pre = create_engine(
        f"sqlite:///{db_path.as_posix()}",
        connect_args={"check_same_thread": False},
    )

    @event.listens_for(engine_pre, "connect")
    def _fk_pre(dbapi_conn, _):
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()

    SessionPre = sessionmaker(autocommit=False, autoflush=False, bind=engine_pre)
    sess_pre = SessionPre()
    try:
        steward_role = sess_pre.query(Role).filter_by(role_code="DATA_STEWARD").one()
        approver_role = sess_pre.query(Role).filter_by(role_code="APPROVER").one()
        admin_role = sess_pre.query(Role).filter_by(role_code="ADMINISTRATOR").one()
        stew = User(username="up_stew", email="up_stew@ex.com", full_name="Up Stew", password_hash=get_password_hash("pw"), status="ACTIVE", is_active=True)
        appr = User(username="up_appr", email="up_appr@ex.com", full_name="Up Appr", password_hash=get_password_hash("pw"), status="ACTIVE", is_active=True)
        adm = User(username="up_adm", email="up_adm@ex.com", full_name="Up Adm", password_hash=get_password_hash("pw"), status="ACTIVE", is_active=True)
        sess_pre.add_all([stew, appr, adm])
        sess_pre.flush()
        sess_pre.add_all([
            UserRole(user_id=stew.id, role_id=steward_role.id),
            UserRole(user_id=appr.id, role_id=approver_role.id),
            UserRole(user_id=adm.id, role_id=admin_role.id),
        ])
        sess_pre.commit()
        data = _seed_registry_dataset(sess_pre, {"steward": stew, "approver": appr, "admin": adm})
        adm_id = adm.id
        adm_username = adm.username
        canon_acc_id = str(data["canon_acc"].id)
        canon_merged_code = data["canon_merged"].canonical_code
        rec_a1_id = str(data["rec_a1"].id)
    finally:
        sess_pre.close()
        engine_pre.dispose()

    # Upgrade 0013 -> historical revision 0014 with valid dataset intact.
    sqlite_migrate(db_path, "0014", foreign_keys=True)

    engine_post = create_engine(
        f"sqlite:///{db_path.as_posix()}",
        connect_args={"check_same_thread": False},
    )

    @event.listens_for(engine_post, "connect")
    def _fk_post(dbapi_conn, _):
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()

    SessionPost = sessionmaker(autocommit=False, autoflush=False, bind=engine_post)
    sess_post = SessionPost()
    try:
        rev = sess_post.execute(text("SELECT version_num FROM alembic_version")).scalar()
        assert rev == "0014"
        adm_h = {"Authorization": f"Bearer {create_access_token(adm_id, adm_username, ['ADMINISTRATOR'])}"}

        def override_db():
            yield sess_post

        app.dependency_overrides[get_db] = override_db
        try:
            with TestClient(app) as tc:
                assert tc.get("/api/canonical/entities", headers=adm_h).status_code == 200
                assert tc.get(f"/api/canonical/entities/{canon_acc_id}", headers=adm_h).status_code == 200
                assert tc.get(f"/api/canonical/entities/by-code/{canon_merged_code}", headers=adm_h).status_code == 200
                assert tc.get(f"/api/canonical/mappings?source_record_id={rec_a1_id}&include_historical=true", headers=adm_h).json()["total_links"] == 2
                assert tc.get(f"/api/canonical/source-records/{rec_a1_id}/links", headers=adm_h).status_code == 200
                assert tc.get(f"/api/canonical/entities/{canon_acc_id}/provenance", headers=adm_h).status_code == 200
        finally:
            app.dependency_overrides.pop(get_db, None)
    finally:
        sess_post.close()
        engine_post.dispose()



# W07 Final Review: FIX-01 and FIX-02 regression tests.

def test_w07_fix01_registry_list_restricted_redirect_no_leak(client, db_session):
    actors = _seed_0009_actors(db_session)
    data = _seed_registry_dataset(db_session, actors)

    merged = data["canon_merged"]
    restricted = data["canon_restr"]

    merged.redirect_to_canonical_id = restricted.id
    db_session.commit()

    for role in ("steward_headers", "auditor_headers", "admin_headers"):
        response = client.get(
            "/api/canonical/entities?status=MERGED",
            headers=actors[role],
        )

        assert response.status_code == 200, response.text

        body = response.json()
        assert body["total"] == 1

        item = body["entities"][0]
        assert item["id"] == str(merged.id)
        assert item.get("redirect_to_canonical_id") is None

        assert str(restricted.id) not in response.text
        assert restricted.canonical_code not in response.text


def test_w07_fix02_cross_pool_restricted_redirect_no_leak(client, db_session):
    actors = _seed_0009_actors(db_session)
    data = _seed_registry_dataset(db_session, actors)

    merged = data["canon_merged"]
    restricted_contact = data["canon_con"]

    memberships = db_session.query(CanonicalMembership).filter_by(
        canonical_entity_id=restricted_contact.id
    ).all()

    assert memberships

    for membership in memberships:
        record = db_session.get(
            SourceRecord, membership.source_record_id
        )
        record.access_label = "restricted_vip"

    merged.redirect_to_canonical_id = restricted_contact.id
    db_session.commit()

    for path in (
        f"/api/canonical/entities/{merged.id}",
        f"/api/canonical/entities/by-code/{merged.canonical_code}",
    ):
        response = client.get(
            path, headers=actors["admin_headers"]
        )

        assert response.status_code == 200, response.text

        redirect = response.json()["redirect_info"]

        assert redirect["has_redirect"] is True
        assert redirect["target_accessible"] is False
        assert redirect["redirect_to_canonical_id"] is None
        assert redirect.get("target_canonical_code") is None
        assert redirect.get("target_entity_type") is None

        assert str(restricted_contact.id) not in response.text
        assert restricted_contact.canonical_code not in response.text

# W07 Final Review: FIX-04 FE status filter compatibility.

def test_w07_fix04_registry_empty_status_fe_compatibility(client, db_session):
    actors = _seed_0009_actors(db_session)
    data = _seed_registry_dataset(db_session, actors)

    endpoint = "/api/canonical/entities"

    for role in (
        "steward_headers",
        "approver_headers",
        "auditor_headers",
        "admin_headers",
        "multi_valid_headers",
    ):
        headers = actors[role]

        baseline = client.get(
            endpoint + "?limit=200",
            headers=headers,
        )

        assert baseline.status_code == 200, baseline.text
        assert baseline.json()["total"] == 3
        assert len(baseline.json()["entities"]) == 3

        # Exact request used by Frontend PR26.
        for query in (
            "?status=&limit=200",
            "?status=%20%20&limit=200",
        ):
            response = client.get(
                endpoint + query,
                headers=headers,
            )

            assert response.status_code == 200, response.text
            assert response.json() == baseline.json()

            # Restricted entity must remain excluded.
            assert str(data["canon_restr"].id) not in response.text
            assert data["canon_restr"].canonical_code not in response.text

        # Existing valid filters must remain unchanged.
        active = client.get(
            endpoint + "?entity_type=ACCOUNT&status=active",
            headers=headers,
        )

        assert active.status_code == 200, active.text
        assert active.json()["total"] == 1
        assert active.json()["entities"][0]["status"] == "ACTIVE"

        merged = client.get(
            endpoint + "?status=MERGED",
            headers=headers,
        )

        assert merged.status_code == 200, merged.text
        assert merged.json()["total"] == 1

        # Invalid non-empty status must still fail validation.
        invalid = client.get(
            endpoint + "?status=DELETED",
            headers=headers,
        )

        assert invalid.status_code == 422, invalid.text

        # Empty status must not bypass pagination.
        paginated = client.get(
            endpoint + "?status=&limit=2&offset=0",
            headers=headers,
        )

        assert paginated.status_code == 200, paginated.text
        assert paginated.json()["total"] == 3
        assert len(paginated.json()["entities"]) == 2

    # Empty status must not bypass authentication.
    unauthorized = client.get(
        endpoint + "?status=&limit=200"
    )

    assert unauthorized.status_code == 401, unauthorized.text
