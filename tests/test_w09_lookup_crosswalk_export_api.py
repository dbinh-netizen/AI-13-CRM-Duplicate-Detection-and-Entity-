"""W09 Backend HTTP API Tests: Canonical Lookup, Temporal Crosswalk & Versioned Export.

Verifies:
1. OpenAPI capability exposure (as_of on /mappings, /lookup, /crosswalk, /export, /downloads, /download/jobs/{id}).
2. Operational & Registry Lookup (/api/canonical/mappings & /api/canonical/lookup & /entities*):
   - Current vs historical `as_of` half-open [valid_from, valid_to) semantics.
   - `HELD` -> `mapping_status="UNMAPPED"`, `resolution_state="HELD_EXCLUDED"` (per W09 Decision 2).
   - `STALE` -> `mapping_status="HISTORICAL_ONLY"`, `resolution_state="STALE_EXCLUDED"` when excluded.
   - `RETRACTED` (`UNLINK`) excluded from current and `as_of` operational resolution while history preserved.
   - `RETIRED` redirect exposed without silent auto-follow, and restricted targets hidden.
   - `UserAccessScope` & `UserSecurityState.revoked_at` enforcement; `ADMINISTRATOR` blocked with `ACCESS_LABEL_RESTRICTED`.
3. Temporal Crosswalk (`GET /api/canonical/crosswalk`):
   - Pool isolation (`ACCOUNT`/`CONTACT`), `source_system_code`, pagination, `as_of`, and scoped counts.
4. Versioned Export & FE Adapter (`POST /api/canonical/export`, `GET /api/canonical/downloads`,
   `GET /api/canonical/download/jobs/{export_job_id}`, `/api/canonical/download/account-crosswalk`,
   `/api/canonical/download/contact-account-mapping`):
   - Fail-closed 403 for unauthenticated `{}` (W06 parity), forbidden audience, `ADMINISTRATOR`, missing `can_export`, revoked user.
   - Per-job immutable CSV artifacts (`export_dir/jobs/<job_code>/`), `ALL` pool generates both 18-col Account Crosswalk
     and 21-col Contact-Account Mapping, historical artifact bytes & SHA-256 preserved across subsequent exports and W08 SPLIT/UNLINK/HOLD supersession.
   - FE KAN-94 adapter fields (`export_id`, `creation_time`, `extraction_time`, string lists `mapping_versions`/`source_coverage`,
     `export_status`, `superseded_status`, `superseded_reason`, `download_url`, `artifact_download_urls`).
"""

from __future__ import annotations

import csv
import hashlib
import io
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

from backend.canonical.constants import (
    ACCOUNT_CROSSWALK_A_B_HEADERS,
    CONTACT_ACCOUNT_MAPPING_HEADERS,
)
from backend.canonical.reversal_persistence import (
    TemporalCorrectionCommand,
    TemporalReversalPersistence,
)
from backend.database import get_db
from backend.models import (
    CandidatePair,
    CanonicalEntity,
    CanonicalMembership,
    EntityRelationship,
    ExportJob,
    ImportBatch,
    MatchingRun,
    ReviewDecision,
    ReviewTask,
    Role,
    SourceRecord,
    SourceRecordVersion,
    SourceSystem,
    User,
    UserAccessScope,
    UserRole,
    UserSecurityState,
)
from backend.review.security import create_access_token, get_password_hash
from main import app


@pytest.fixture
def w09_api_env(tmp_path, sqlite_migrate):
    db_path = tmp_path / "w09_api.db"
    sqlite_migrate(db_path, "head", foreign_keys=True)
    engine = create_engine(
        f"sqlite:///{db_path.as_posix()}",
        connect_args={"check_same_thread": False},
    )

    @event.listens_for(engine, "connect")
    def _fk_on(dbapi_conn, _):
        dbapi_conn.execute("PRAGMA foreign_keys = ON")

    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    session = SessionLocal()

    def override_db():
        yield session

    app.dependency_overrides[get_db] = override_db
    try:
        with TestClient(app) as tc:
            yield tc, session, tmp_path
    finally:
        app.dependency_overrides.pop(get_db, None)
        session.close()
        engine.dispose()


def _seed_w09_http_dataset(session):
    t_extract_a = datetime(2026, 12, 20, 1, 0, 0, tzinfo=timezone.utc)
    t_extract_b = datetime(2026, 12, 20, 2, 0, 0, tzinfo=timezone.utc)
    t0 = datetime(2026, 12, 20, 3, 0, 0, tzinfo=timezone.utc)
    t_split = datetime(2026, 12, 22, 10, 0, 0, tzinfo=timezone.utc)

    steward_role = session.query(Role).filter_by(role_code="DATA_STEWARD").one()
    approver_role = session.query(Role).filter_by(role_code="APPROVER").one()
    auditor_role = session.query(Role).filter_by(role_code="AUDITOR").one()
    admin_role = session.query(Role).filter_by(role_code="ADMINISTRATOR").one()

    def make_user(uname, role_obj, *, extra_scopes=()):
        u = User(
            username=uname,
            email=f"{uname}@songnhat.vn",
            full_name=uname,
            password_hash=get_password_hash("pw"),
            status="ACTIVE",
            is_active=True,
        )
        session.add(u)
        session.flush()
        session.add(UserRole(user_id=u.id, role_id=role_obj.id))
        session.flush()
        for sc in extra_scopes:
            session.add(UserAccessScope(user_id=u.id, **sc))
        session.flush()
        tok = create_access_token(u.id, u.username, roles=[role_obj.role_code])
        return u, {"Authorization": f"Bearer {tok}"}

    steward, steward_h = make_user("w09_steward", steward_role)
    approver, approver_h = make_user(
        "w09_approver",
        approver_role,
        extra_scopes=[{"entity_type": None, "access_label": "internal_sales", "can_export": True}],
    )
    exporter, exporter_h = make_user(
        "w09_exporter",
        approver_role,
        extra_scopes=[{"entity_type": None, "access_label": "internal_sales", "can_export": True}],
    )
    auditor, auditor_h = make_user(
        "w09_auditor",
        auditor_role,
        extra_scopes=[{"entity_type": None, "access_label": "internal_sales", "can_export": False}],
    )
    vip_auditor, vip_auditor_h = make_user(
        "w09_vip_auditor",
        auditor_role,
        extra_scopes=[
            {"entity_type": None, "access_label": "internal_sales", "can_export": False},
            {"entity_type": None, "access_label": "restricted_vip", "can_export": False},
        ],
    )
    admin, admin_h = make_user(
        "w09_admin",
        admin_role,
        extra_scopes=[{"entity_type": None, "access_label": "internal_sales", "can_export": True}],
    )

    sys_a = session.query(SourceSystem).filter_by(source_code="CRM_A").one()
    sys_b = session.query(SourceSystem).filter_by(source_code="CRM_B").one()
    sys_c = session.query(SourceSystem).filter_by(source_code="CRM_C").one()

    batch_a = ImportBatch(
        source_system_id=sys_a.id,
        batch_code="W09-HTTP-A",
        batch_type="FULL",
        file_name="accounts_a.csv",
        file_checksum="chk-a-" + uuid.uuid4().hex[:8],
        file_size_bytes=512,
        total_rows_received=5,
        total_rows_valid=5,
        status="COMPLETED",
        extraction_at=t_extract_a,
        imported_at=t_extract_a,
    )
    batch_b = ImportBatch(
        source_system_id=sys_b.id,
        batch_code="W09-HTTP-B",
        batch_type="FULL",
        file_name="accounts_b.csv",
        file_checksum="chk-b-" + uuid.uuid4().hex[:8],
        file_size_bytes=512,
        total_rows_received=2,
        total_rows_valid=2,
        status="COMPLETED",
        extraction_at=t_extract_b,
        imported_at=t_extract_b,
    )
    batch_c = ImportBatch(
        source_system_id=sys_c.id,
        batch_code="W09-HTTP-C",
        batch_type="FULL",
        file_name="contacts_c.csv",
        file_checksum="chk-c-" + uuid.uuid4().hex[:8],
        file_size_bytes=256,
        total_rows_received=1,
        total_rows_valid=1,
        status="COMPLETED",
        extraction_at=t_extract_b,
        imported_at=t_extract_b,
    )
    session.add_all([batch_a, batch_b, batch_c])
    session.flush()

    def make_record(sys_obj, batch_obj, etype, key, payload, *, access_label="internal_sales", version_num=1):
        rec = SourceRecord(
            source_system_id=sys_obj.id,
            import_batch_id=batch_obj.id,
            entity_type=etype,
            source_key=key,
            record_payload=payload,
            eligibility_status="eligible",
            status="ACTIVE",
            access_label=access_label,
        )
        session.add(rec)
        session.flush()
        ver = SourceRecordVersion(
            source_record_id=rec.id,
            version_number=version_num,
            import_batch_id=batch_obj.id,
            row_anchor_hash=f"ah-{key}-v{version_num}",
            raw_payload=payload,
            checksum=f"sum-{key}-v{version_num}-{uuid.uuid4().hex[:6]}",
            effective_from=t0,
            is_current=True,
        )
        session.add(ver)
        session.flush()
        return rec, ver

    rec_a1, ver_a1 = make_record(sys_a, batch_a, "ACCOUNT", "ACC-W09-101", {"legal_name": "Alpha Corp", "tax_code": "0301000101"})
    rec_b1, ver_b1 = make_record(sys_b, batch_b, "ACCOUNT", "ACC-W09-201", {"legal_name": "Alpha Corp B", "tax_code": "0301000101"})
    rec_held, ver_held = make_record(sys_a, batch_a, "ACCOUNT", "ACC-W09-HELD", {"legal_name": "Held Corp"})
    rec_stale, ver_stale_v1 = make_record(sys_a, batch_a, "ACCOUNT", "ACC-W09-STALE", {"legal_name": "Stale Corp v1"})
    # Advance rec_stale to v2 without updating membership -> stale
    ver_stale_v1.is_current = False
    ver_stale_v1.effective_to = t_split
    ver_stale_v2 = SourceRecordVersion(
        source_record_id=rec_stale.id,
        version_number=2,
        import_batch_id=batch_a.id,
        row_anchor_hash="ah-ACC-W09-STALE-v2",
        raw_payload={"legal_name": "Stale Corp v2 Unreviewed"},
        checksum="sum-stale-v2-" + uuid.uuid4().hex[:6],
        effective_from=t_split,
        is_current=True,
    )
    session.add(ver_stale_v2)

    rec_unmapped, ver_unmapped = make_record(sys_a, batch_a, "ACCOUNT", "ACC-W09-UNM", {"legal_name": "Unmapped Corp"})
    rec_retracted, ver_retracted = make_record(sys_a, batch_a, "ACCOUNT", "ACC-W09-RET", {"legal_name": "Retracted Corp"})
    rec_vip, ver_vip = make_record(
        sys_b,
        batch_b,
        "ACCOUNT",
        "ACC-W09-VIP",
        {"legal_name": "VIP Restricted Corp"},
        access_label="restricted_vip",
    )
    rec_c1, ver_c1 = make_record(
        sys_c,
        batch_c,
        "CONTACT",
        "CON-W09-301",
        {"full_name": "Nguyen Van A", "company_affiliation": "Alpha Corp"},
    )

    mrun = MatchingRun(
        run_code="W09-HTTP-RUN",
        entity_pool="ACCOUNT",
        status="COMPLETED",
    )
    session.add(mrun)
    session.flush()

    left_id, right_id = sorted([rec_a1.id, rec_b1.id], key=str)
    pair_ab = CandidatePair(
        matching_run_id=mrun.id,
        entity_type="ACCOUNT",
        left_source_record_id=left_id,
        right_source_record_id=right_id,
        left_source_record_version_id=ver_a1.id if left_id == rec_a1.id else ver_b1.id,
        right_source_record_version_id=ver_b1.id if right_id == rec_b1.id else ver_a1.id,
        total_score=99.0,
        decision_tier="HIGH_CONFIDENCE",
        proposed_category="SAME_ENTITY",
    )
    session.add(pair_ab)
    session.flush()

    task_ab = ReviewTask(
        task_code="TASK-W09-AB",
        task_type="PAIR_REVIEW",
        candidate_pair_id=pair_ab.id,
        status="RESOLVED",
        assigned_to=steward.id,
    )
    session.add(task_ab)
    session.flush()

    dec_ab = ReviewDecision(
        review_task_id=task_ab.id,
        decision_type="SAME_ENTITY",
        status="APPROVED",
        decision_rationale="Confirmed exact tax and legal name match.",
        proposed_by=steward.id,
        approved_by=approver.id,
        proposed_at=t0,
        approved_at=t0 + timedelta(minutes=5),
        evidence_snapshot={"version_pins": {str(rec_a1.id): str(ver_a1.id), str(rec_b1.id): str(ver_b1.id)}},
    )
    session.add(dec_ab)
    session.flush()

    canon_alpha = CanonicalEntity(
        canonical_code="CAN-ACC-W09-ALPHA",
        entity_type="ACCOUNT",
        status="ACTIVE",
        created_by=approver.id,
        created_at=t0,
        updated_at=t0,
    )
    canon_old = CanonicalEntity(
        canonical_code="CAN-ACC-W09-OLD",
        entity_type="ACCOUNT",
        status="RETIRED",
        created_by=approver.id,
        retired_at=t_split,
        retirement_reason="Merged into Alpha",
        created_at=t0,
        updated_at=t_split,
    )
    canon_held = CanonicalEntity(
        canonical_code="CAN-ACC-W09-HELD",
        entity_type="ACCOUNT",
        status="ACTIVE",
        created_by=approver.id,
        created_at=t0,
        updated_at=t0,
    )
    canon_stale = CanonicalEntity(
        canonical_code="CAN-ACC-W09-STALE",
        entity_type="ACCOUNT",
        status="ACTIVE",
        created_by=approver.id,
        created_at=t0,
        updated_at=t0,
    )
    canon_vip = CanonicalEntity(
        canonical_code="CAN-ACC-W09-VIP",
        entity_type="ACCOUNT",
        status="ACTIVE",
        created_by=approver.id,
        created_at=t0,
        updated_at=t0,
    )
    canon_contact = CanonicalEntity(
        canonical_code="CAN-CON-W09-301",
        entity_type="CONTACT",
        status="ACTIVE",
        created_by=approver.id,
        created_at=t0,
        updated_at=t0,
    )
    session.add_all([canon_alpha, canon_old, canon_held, canon_stale, canon_vip, canon_contact])
    session.flush()

    canon_old.redirect_to_canonical_id = canon_alpha.id

    mem_a1 = CanonicalMembership(
        canonical_entity_id=canon_alpha.id,
        source_record_id=rec_a1.id,
        source_record_version_id=ver_a1.id,
        entity_type="ACCOUNT",
        valid_from=t0,
        valid_to=None,
        status="USABLE",
        review_decision_id=dec_ab.id,
        created_at=t0,
    )
    # Temporal history on rec_b1: [t0, t_split) at canon_old (SUPERSEDED), [t_split, None) at canon_alpha (USABLE)
    mem_b1_old = CanonicalMembership(
        canonical_entity_id=canon_old.id,
        source_record_id=rec_b1.id,
        source_record_version_id=ver_b1.id,
        entity_type="ACCOUNT",
        valid_from=t0,
        valid_to=t_split,
        status="SUPERSEDED",
        created_at=t0,
    )
    mem_b1_cur = CanonicalMembership(
        canonical_entity_id=canon_alpha.id,
        source_record_id=rec_b1.id,
        source_record_version_id=ver_b1.id,
        entity_type="ACCOUNT",
        valid_from=t_split,
        valid_to=None,
        status="USABLE",
        review_decision_id=dec_ab.id,
        created_at=t_split,
    )
    mem_held = CanonicalMembership(
        canonical_entity_id=canon_held.id,
        source_record_id=rec_held.id,
        source_record_version_id=ver_held.id,
        entity_type="ACCOUNT",
        valid_from=t0,
        valid_to=None,
        status="HELD",
        created_at=t0,
    )
    mem_stale = CanonicalMembership(
        canonical_entity_id=canon_stale.id,
        source_record_id=rec_stale.id,
        source_record_version_id=ver_stale_v1.id,
        entity_type="ACCOUNT",
        valid_from=t0,
        valid_to=None,
        status="USABLE",
        created_at=t0,
    )
    mem_retracted = CanonicalMembership(
        canonical_entity_id=canon_old.id,
        source_record_id=rec_retracted.id,
        source_record_version_id=ver_retracted.id,
        entity_type="ACCOUNT",
        valid_from=t0,
        valid_to=t_split,
        status="RETRACTED",
        created_at=t0,
    )
    mem_vip = CanonicalMembership(
        canonical_entity_id=canon_vip.id,
        source_record_id=rec_vip.id,
        source_record_version_id=ver_vip.id,
        entity_type="ACCOUNT",
        valid_from=t0,
        valid_to=None,
        status="USABLE",
        created_at=t0,
    )
    mem_c1 = CanonicalMembership(
        canonical_entity_id=canon_contact.id,
        source_record_id=rec_c1.id,
        source_record_version_id=ver_c1.id,
        entity_type="CONTACT",
        valid_from=t0,
        valid_to=None,
        status="USABLE",
        created_at=t0,
    )
    rel_c1 = EntityRelationship(
        relationship_type="PERSON_WORKS_FOR_COMPANY",
        from_canonical_id=canon_contact.id,
        to_canonical_id=canon_alpha.id,
        from_source_record_id=rec_c1.id,
        status="ACTIVE",
        valid_from=t0,
        valid_to=None,
        created_at=t0,
    )
    session.add_all([mem_a1, mem_b1_old, mem_b1_cur, mem_held, mem_stale, mem_retracted, mem_vip, mem_c1, rel_c1])
    session.commit()

    return {
        "t0": t0,
        "t_split": t_split,
        "steward": steward,
        "steward_h": steward_h,
        "approver": approver,
        "approver_h": approver_h,
        "exporter": exporter,
        "exporter_h": exporter_h,
        "auditor": auditor,
        "auditor_h": auditor_h,
        "vip_auditor": vip_auditor,
        "vip_auditor_h": vip_auditor_h,
        "admin": admin,
        "admin_h": admin_h,
        "rec_a1": rec_a1,
        "ver_a1": ver_a1,
        "mem_a1": mem_a1,
        "rec_b1": rec_b1,
        "rec_held": rec_held,
        "rec_stale": rec_stale,
        "rec_unmapped": rec_unmapped,
        "rec_retracted": rec_retracted,
        "rec_vip": rec_vip,
        "rec_c1": rec_c1,
        "canon_alpha": canon_alpha,
        "canon_old": canon_old,
        "canon_vip": canon_vip,
        "canon_contact": canon_contact,
    }


def test_w09_openapi_exposes_as_of_lookup_crosswalk_and_export(w09_api_env):
    client, _, _ = w09_api_env
    spec = client.get("/openapi.json").json()
    paths = spec["paths"]

    for expected_path in (
        "/api/canonical/mappings",
        "/api/canonical/lookup",
        "/api/canonical/crosswalk",
        "/api/canonical/export",
        "/api/canonical/downloads",
        "/api/canonical/download/jobs/{export_job_id}",
    ):
        assert expected_path in paths
    assert not any(p.startswith("/api/api") for p in paths)

    mapping_params = {p["name"] for p in paths["/api/canonical/mappings"]["get"]["parameters"]}
    assert {"as_of", "exclude_held_and_stale", "include_historical"}.issubset(mapping_params)


def test_w09_http_lookup_held_stale_as_of_redirect_and_access_scope(w09_api_env):
    client, session, _ = w09_api_env
    fx = _seed_w09_http_dataset(session)

    # 1. HELD on /mappings -> UNMAPPED + resolution_state=HELD_EXCLUDED (Decision 2)
    r_held = client.get(
        f"/api/canonical/mappings?source_record_id={fx['rec_held'].id}",
        headers=fx["auditor_h"],
    )
    assert r_held.status_code == 200, r_held.text
    hb = r_held.json()
    assert hb["mapping_status"] == "UNMAPPED"
    assert hb["resolution_state"] == "HELD_EXCLUDED"
    assert hb["active_canonical_entity"] is None
    assert any(w["code"] == "HELD_MEMBERSHIP_EXCLUDED" for w in hb["consistency_warnings"])

    # HELD on operational /lookup -> is_held=True, is_usable=False
    r_lkp_held = client.get(
        f"/api/canonical/lookup?source_record_id={fx['rec_held'].id}",
        headers=fx["auditor_h"],
    )
    assert r_lkp_held.status_code == 200
    assert r_lkp_held.json()["is_usable"] is False
    assert r_lkp_held.json()["is_held"] is True
    assert r_lkp_held.json()["resolution_state"] == "HELD_EXCLUDED"

    # 2. STALE on /mappings with exclude_held_and_stale=true vs /lookup
    r_stale = client.get(
        f"/api/canonical/mappings?source_record_id={fx['rec_stale'].id}&exclude_held_and_stale=true",
        headers=fx["auditor_h"],
    )
    assert r_stale.status_code == 200
    sb = r_stale.json()
    assert sb["mapping_status"] == "HISTORICAL_ONLY"
    assert sb["resolution_state"] == "STALE_EXCLUDED"
    assert sb["active_canonical_entity"] is None
    assert any(w["code"] == "STALE_ACTIVE_MEMBERSHIP_EXCLUDED" for w in sb["consistency_warnings"])

    r_lkp_stale = client.get(
        f"/api/canonical/lookup?source_record_id={fx['rec_stale'].id}",
        headers=fx["auditor_h"],
    )
    assert r_lkp_stale.status_code == 200
    assert r_lkp_stale.json()["is_usable"] is False
    assert r_lkp_stale.json()["is_stale"] is True
    assert r_lkp_stale.json()["resolution_state"] == "STALE_EXCLUDED"

    # 3. Point-in-time as_of across SUPERSEDED -> USABLE split boundary and RETRACTED exclusion
    t_before_split = (fx["t_split"] - timedelta(seconds=1)).isoformat()
    t_at_split = fx["t_split"].isoformat()

    r_b1_t1 = client.get(
        "/api/canonical/mappings",
        params={
            "source_system_code": "CRM_B",
            "entity_type": "ACCOUNT",
            "source_key": "ACC-W09-201",
            "as_of": t_before_split,
        },
        headers=fx["auditor_h"],
    )
    assert r_b1_t1.status_code == 200, r_b1_t1.text
    assert r_b1_t1.json()["active_canonical_entity"]["canonical_code"] == "CAN-ACC-W09-OLD"
    assert r_b1_t1.json()["resolution_state"] == "HISTORICAL_USABLE"

    r_b1_t2 = client.get(
        "/api/canonical/mappings",
        params={
            "source_system_code": "CRM_B",
            "entity_type": "ACCOUNT",
            "source_key": "ACC-W09-201",
            "as_of": t_at_split,
        },
        headers=fx["auditor_h"],
    )
    assert r_b1_t2.status_code == 200
    assert r_b1_t2.json()["active_canonical_entity"]["canonical_code"] == "CAN-ACC-W09-ALPHA"

    # RETRACTED record excluded at T1 < valid_to and currently HISTORICAL_ONLY
    r_ret_t1 = client.get(
        "/api/canonical/mappings",
        params={"source_record_id": str(fx["rec_retracted"].id), "as_of": t_before_split},
        headers=fx["auditor_h"],
    )
    assert r_ret_t1.status_code == 200
    assert r_ret_t1.json()["active_canonical_entity"] is None
    assert r_ret_t1.json()["mapping_status"] == "HISTORICAL_ONLY"

    # 4. RETIRED entity returns redirect_info without auto-follow
    r_old = client.get(f"/api/canonical/entities/by-code/{fx['canon_old'].canonical_code}", headers=fx["auditor_h"])
    assert r_old.status_code == 200
    ob = r_old.json()
    assert ob["status"] == "RETIRED"
    assert ob["redirect_info"]["has_redirect"] is True
    assert ob["redirect_info"]["auto_followed"] is False
    assert ob["redirect_info"]["target_canonical_code"] == "CAN-ACC-W09-ALPHA"

    # 5. Access scope & ADMINISTRATOR fail-closed vs authorized UserAccessScope
    r_admin_vip = client.get(
        f"/api/canonical/mappings?source_record_id={fx['rec_vip'].id}",
        headers=fx["admin_h"],
    )
    assert r_admin_vip.status_code == 403
    assert r_admin_vip.json()["detail"]["code"] == "ACCESS_LABEL_RESTRICTED"

    r_lkp_admin_vip = client.get(
        f"/api/canonical/lookup?source_record_id={fx['rec_vip'].id}",
        headers=fx["admin_h"],
    )
    assert r_lkp_admin_vip.status_code == 403
    assert r_lkp_admin_vip.json()["detail"]["code"] == "ACCESS_LABEL_RESTRICTED"

    r_vip_ok = client.get(
        f"/api/canonical/mappings?source_record_id={fx['rec_vip'].id}",
        headers=fx["vip_auditor_h"],
    )
    assert r_vip_ok.status_code == 200
    assert r_vip_ok.json()["active_canonical_entity"]["canonical_code"] == "CAN-ACC-W09-VIP"

    # Immediate revocation via UserSecurityState.revoked_at
    session.add(UserSecurityState(user_id=fx["auditor"].id, revoked_at=datetime.now(timezone.utc)))
    session.commit()
    assert client.get(f"/api/canonical/mappings?source_record_id={fx['rec_a1'].id}", headers=fx["auditor_h"]).status_code == 403


def test_w09_http_temporal_crosswalk_current_vs_as_of_and_scope(w09_api_env):
    client, session, _ = w09_api_env
    fx = _seed_w09_http_dataset(session)

    # Current ACCOUNT crosswalk: only A1 and B1 -> CAN-ACC-W09-ALPHA; HELD, STALE, RETRACTED, UNMAPPED, VIP excluded
    r_cur = client.get("/api/canonical/crosswalk?entity_type=ACCOUNT", headers=fx["auditor_h"])
    assert r_cur.status_code == 200, r_cur.text
    cb = r_cur.json()
    assert cb["total_usable_rows"] == 2
    assert {row["source_key"] for row in cb["rows"]} == {"ACC-W09-101", "ACC-W09-201"}
    assert all(row["canonical_code"] == "CAN-ACC-W09-ALPHA" for row in cb["rows"])
    assert cb["held_excluded_count"] == 1
    assert cb["stale_excluded_count"] == 1
    assert cb["authorized_unresolved_count"] == 4  # held + stale + unmapped + retracted (VIP excluded!)

    # Point-in-time crosswalk before t_split: B1 maps to CAN-ACC-W09-OLD; STALE v1 was active at t_before
    t_before_split = (fx["t_split"] - timedelta(seconds=1)).isoformat()
    r_hist = client.get(
        "/api/canonical/crosswalk",
        params={"entity_type": "ACCOUNT", "source_system_code": "CRM_B", "as_of": t_before_split},
        headers=fx["auditor_h"],
    )
    assert r_hist.status_code == 200
    hb = r_hist.json()
    assert hb["total_usable_rows"] == 1
    assert hb["rows"][0]["source_key"] == "ACC-W09-201"
    assert hb["rows"][0]["canonical_code"] == "CAN-ACC-W09-OLD"

    # VIP auditor sees restricted_vip row too
    r_vip_cw = client.get("/api/canonical/crosswalk?entity_type=ACCOUNT&source_system_code=CRM_B", headers=fx["vip_auditor_h"])
    assert r_vip_cw.status_code == 200
    assert {r["source_key"] for r in r_vip_cw.json()["rows"]} == {"ACC-W09-201", "ACC-W09-VIP"}


def test_w09_http_versioned_export_authorization_fe_adapter_and_immutable_history(w09_api_env):
    client, session, tmp_path = w09_api_env
    fx = _seed_w09_http_dataset(session)
    exp_dir = str(tmp_path / "w09_exports")

    # 1. Fail-closed authorization checks (W06 403 compatibility + SEC 01-03)
    assert client.post("/api/canonical/export", params={"export_dir": exp_dir}).status_code == 403
    assert client.get("/api/canonical/downloads", params={"export_dir": exp_dir}).status_code == 403
    assert client.post(
        "/api/canonical/export",
        params={"export_dir": exp_dir},
        headers=fx["exporter_h"],
        json={"entity_pool": "ALL", "permitted_audience": "UNVERIFIED", "approved_only": True, "exclude_held_and_stale": True},
    ).status_code == 403
    assert client.post(
        "/api/canonical/export",
        params={"export_dir": exp_dir},
        headers=fx["admin_h"],
        json={"entity_pool": "ALL", "permitted_audience": "INTERNAL_SALES", "approved_only": True, "exclude_held_and_stale": True},
    ).status_code == 403
    assert client.post(
        "/api/canonical/export",
        params={"export_dir": exp_dir},
        headers=fx["auditor_h"],
        json={"entity_pool": "ALL", "permitted_audience": "INTERNAL_SALES", "approved_only": True, "exclude_held_and_stale": True},
    ).status_code == 403

    # 2. Authorized POST /api/canonical/export (entity_pool=ALL -> Account Crosswalk + Contact-Account Mapping)
    r_exp1 = client.post(
        "/api/canonical/export",
        params={"export_dir": exp_dir},
        headers=fx["exporter_h"],
        json={"entity_pool": "ALL", "permitted_audience": "INTERNAL_SALES", "approved_only": True, "exclude_held_and_stale": True},
    )
    assert r_exp1.status_code == 200, r_exp1.text
    j1 = r_exp1.json()
    assert j1["export_id"] == j1["job_code"]
    assert j1["creation_time"] == j1["created_at"]
    assert j1["extraction_time"] == j1["extraction_at"]
    assert j1["export_status"] == "COMPLETED"
    assert j1["is_superseded"] is False
    assert j1["superseded_status"] == "ACTIVE"
    assert isinstance(j1["mapping_versions"], list) and all(isinstance(x, str) for x in j1["mapping_versions"])
    assert isinstance(j1["source_coverage"], list) and all(isinstance(x, str) for x in j1["source_coverage"])
    assert j1["held_excluded_count"] == 1
    assert j1["stale_excluded_count"] == 1
    assert j1["unresolved_count"] == 4
    assert j1["total_items_exported"] == 3  # A1, B1, C1 (HELD, STALE, RETRACTED, UNMAPPED, VIP excluded)
    assert len(j1["artifacts"]) == 2
    assert {a["file_name"] for a in j1["artifacts"]} == {
        "account_crosswalk_A_B.csv",
        "contact_account_mapping.csv",
    }

    # Verify per-job CSV contents and checksum before supersession
    r_dl_acc1 = client.get(j1["download_url"], params={"export_dir": exp_dir}, headers=fx["exporter_h"])
    assert r_dl_acc1.status_code == 200, r_dl_acc1.text
    j1_acc_bytes = r_dl_acc1.content
    j1_acc_sha = hashlib.sha256(j1_acc_bytes).hexdigest()
    assert r_dl_acc1.headers["x-export-checksum-sha256"] == j1_acc_sha
    assert r_dl_acc1.headers["x-export-superseded"] == "false"
    acc_rows = list(csv.DictReader(io.StringIO(j1_acc_bytes.decode("utf-8"))))
    assert list(acc_rows[0].keys()) == ACCOUNT_CROSSWALK_A_B_HEADERS
    assert {r["source_record_key"] for r in acc_rows} == {"ACC-W09-101", "ACC-W09-201"}

    con_url = j1["artifact_download_urls"]["contact_account_mapping.csv"]
    r_dl_con1 = client.get(
        f"{con_url}&export_dir={exp_dir}",
        headers=fx["exporter_h"],
    )
    assert r_dl_con1.status_code == 200
    con_rows = list(csv.DictReader(io.StringIO(r_dl_con1.content.decode("utf-8"))))
    assert list(con_rows[0].keys()) == CONTACT_ACCOUNT_MAPPING_HEADERS
    assert len(con_rows) == 1
    assert con_rows[0]["canonical_account_id"] == "CAN-ACC-W09-ALPHA"
    assert con_rows[0]["relationship_type"] == "PERSON_WORKS_FOR_COMPANY"
    assert con_rows[0]["relationship_resolution_status"] == "RESOLVED"

    # 3. Trigger HOLD on rec_a1 -> J1 MUST become SUPERSEDED automatically!
    TemporalReversalPersistence().apply_temporal_correction(
        session,
        TemporalCorrectionCommand(
            source_record_id=fx["rec_a1"].id,
            expected_active_membership_id=fx["mem_a1"].id,
            expected_source_record_version_id=fx["ver_a1"].id,
            change_type="HOLD",
            reason="Post-export regulatory review hold",
            actor_user_id=fx["steward"].id,
            actor_username=fx["steward"].username,
        ),
    )
    session.commit()

    # Reject path-traversal job_code (422)
    assert client.post(
        "/api/canonical/export",
        params={"export_dir": exp_dir},
        headers=fx["exporter_h"],
        json={
            "entity_pool": "ALL",
            "permitted_audience": "INTERNAL_SALES",
            "approved_only": True,
            "exclude_held_and_stale": True,
            "job_code": "../../escape",
        },
    ).status_code == 422

    # 4. Create Export #2 (post-HOLD) -> must NOT overwrite Export #1's CSV file or checksum!
    r_exp2 = client.post(
        "/api/canonical/export",
        params={"export_dir": exp_dir},
        headers=fx["exporter_h"],
        json={
            "entity_pool": "ALL",
            "permitted_audience": "INTERNAL_SALES",
            "approved_only": True,
            "exclude_held_and_stale": True,
            "supersede_previous_job_id": j1["export_job_id"],
        },
    )
    assert r_exp2.status_code == 200, r_exp2.text
    j2 = r_exp2.json()
    assert j2["total_items_exported"] == 2  # A1 now HELD, so only B1 & C1 exported
    assert j2["held_excluded_count"] == 2
    assert "file_path" not in j2["artifacts"][0]
    db_j1 = session.get(ExportJob, uuid.UUID(j1["export_job_id"]))
    db_j2 = session.get(ExportJob, uuid.UUID(j2["export_job_id"]))
    assert Path(db_j2.file_path).resolve() != Path(db_j1.file_path).resolve()

    # 5. Inspect GET /api/canonical/downloads & verify historical J1 artifact unchanged
    r_list = client.get("/api/canonical/downloads", params={"export_dir": exp_dir}, headers=fx["exporter_h"])
    assert r_list.status_code == 200
    manifests = {m["export_job_id"]: m for m in r_list.json()["manifests"]}
    m1 = manifests[j1["export_job_id"]]
    assert m1["is_superseded"] is True
    assert m1["export_status"] == "SUPERSEDED"
    assert m1["superseded_status"] == "SUPERSEDED"
    assert m1["superseded_by_job_id"] == j2["export_job_id"]
    assert m1["superseded_reason"] and "Post-export regulatory review hold" in m1["superseded_reason"]

    r_dl_acc1_after = client.get(m1["download_url"], params={"export_dir": exp_dir}, headers=fx["exporter_h"])
    assert r_dl_acc1_after.status_code == 200
    assert r_dl_acc1_after.content == j1_acc_bytes
    assert r_dl_acc1_after.headers["x-export-checksum-sha256"] == j1_acc_sha
    assert r_dl_acc1_after.headers["x-export-superseded"] == "true"

    # Revoking exporter immediately blocks downloads, manifests, AND probing non-existent job UUIDs (403 before 404)
    session.add(UserSecurityState(user_id=fx["exporter"].id, revoked_at=datetime.now(timezone.utc)))
    session.commit()
    assert client.get("/api/canonical/downloads", params={"export_dir": exp_dir}, headers=fx["exporter_h"]).status_code == 403
    assert client.get(j2["download_url"], params={"export_dir": exp_dir}, headers=fx["exporter_h"]).status_code == 403
    assert client.get(f"/api/canonical/download/jobs/{uuid.uuid4()}", params={"export_dir": exp_dir}, headers=fx["exporter_h"]).status_code == 403
