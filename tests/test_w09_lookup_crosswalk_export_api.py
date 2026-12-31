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
    ChangedMappingManifest,
    EntityRelationship,
    ExportJob,
    ExportManifestItem,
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
        "ver_c1": ver_c1,
        "mem_c1": mem_c1,
        "rel_c1": rel_c1,
        "pair": pair_ab,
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

    # Immediate revocation via UserSecurityState.revoked_at (W10 global auth guard returns 401; legacy handler 403)
    session.add(UserSecurityState(user_id=fx["auditor"].id, revoked_at=datetime.now(timezone.utc)))
    session.commit()
    assert client.get(f"/api/canonical/mappings?source_record_id={fx['rec_a1'].id}", headers=fx["auditor_h"]).status_code in {401, 403}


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


def test_w09_gap01_cross_user_audience_and_dual_pool_export_isolation(w09_api_env):
    """HIGH Export Auth: enforce audience role/scope gating, ALL dual-pool scope, and cross-user isolation."""
    client, session, tmp_path = w09_api_env
    fx = _seed_w09_http_dataset(session)
    exp_dir = str(tmp_path / "w09_gap_auth")

    approver_role = session.query(Role).filter_by(role_code="APPROVER").one()
    auditor_role = session.query(Role).filter_by(role_code="AUDITOR").one()

    # Auditor granted can_export=True -> allowed for GOVERNANCE_AUDIT ONLY, forbidden for INTERNAL_SALES / BI_ANALYTICS
    audit_exporter = User(
        username="w09_audit_exp",
        email="w09_audit_exp@songnhat.vn",
        full_name="Audit Exporter",
        password_hash=get_password_hash("pw"),
        status="ACTIVE",
        is_active=True,
    )
    acc_only_exporter = User(
        username="w09_acc_only_exp",
        email="w09_acc_only_exp@songnhat.vn",
        full_name="Account Only Exporter",
        password_hash=get_password_hash("pw"),
        status="ACTIVE",
        is_active=True,
    )
    session.add_all([audit_exporter, acc_only_exporter])
    session.flush()
    session.add_all(
        [
            UserRole(user_id=audit_exporter.id, role_id=auditor_role.id),
            UserRole(user_id=acc_only_exporter.id, role_id=approver_role.id),
            UserAccessScope(
                user_id=audit_exporter.id,
                entity_type=None,
                access_label="internal_sales",
                can_export=True,
                is_active=True,
            ),
            UserAccessScope(
                user_id=acc_only_exporter.id,
                entity_type="ACCOUNT",
                access_label="internal_sales",
                can_export=True,
                is_active=True,
            ),
        ]
    )
    session.commit()
    audit_exp_h = {"Authorization": f"Bearer {create_access_token(audit_exporter.id, audit_exporter.username, roles=['AUDITOR'])}"}
    acc_only_h = {"Authorization": f"Bearer {create_access_token(acc_only_exporter.id, acc_only_exporter.username, roles=['APPROVER'])}"}

    # 1. APPROVER without AUDIT_VIEW cannot export GOVERNANCE_AUDIT or arbitrary unverified audience
    for bad_aud in ("GOVERNANCE_AUDIT", "EXTERNAL_UNVERIFIED"):
        r_bad = client.post(
            "/api/canonical/export",
            params={"export_dir": exp_dir},
            headers=fx["exporter_h"],
            json={"entity_pool": "ALL", "permitted_audience": bad_aud, "approved_only": True, "exclude_held_and_stale": True},
        )
        assert r_bad.status_code == 403, r_bad.text
        assert r_bad.json()["detail"]["code"] == "AUDIENCE_NOT_AUTHORIZED"

    # 2. AUDITOR with can_export=True cannot export INTERNAL_SALES or BI_ANALYTICS, CAN export GOVERNANCE_AUDIT
    for op_aud in ("INTERNAL_SALES", "BI_ANALYTICS"):
        r_op_denied = client.post(
            "/api/canonical/export",
            params={"export_dir": exp_dir},
            headers=audit_exp_h,
            json={"entity_pool": "ALL", "permitted_audience": op_aud, "approved_only": True, "exclude_held_and_stale": True},
        )
        assert r_op_denied.status_code == 403, r_op_denied.text
        assert r_op_denied.json()["detail"]["code"] == "AUDIENCE_NOT_AUTHORIZED"

    r_audit_ok = client.post(
        "/api/canonical/export",
        params={"export_dir": exp_dir},
        headers=audit_exp_h,
        json={"entity_pool": "ACCOUNT", "permitted_audience": "GOVERNANCE_AUDIT", "approved_only": True, "exclude_held_and_stale": True},
    )
    assert r_audit_ok.status_code == 200, r_audit_ok.text
    audit_job = r_audit_ok.json()

    # 3. entity_pool="ALL" requires BOTH ACCOUNT & CONTACT export scopes
    r_acc_ok = client.post(
        "/api/canonical/export",
        params={"export_dir": exp_dir},
        headers=acc_only_h,
        json={"entity_pool": "ACCOUNT", "permitted_audience": "INTERNAL_SALES", "approved_only": True, "exclude_held_and_stale": True},
    )
    assert r_acc_ok.status_code == 200, r_acc_ok.text
    r_all_denied = client.post(
        "/api/canonical/export",
        params={"export_dir": exp_dir},
        headers=acc_only_h,
        json={"entity_pool": "ALL", "permitted_audience": "INTERNAL_SALES", "approved_only": True, "exclude_held_and_stale": True},
    )
    assert r_all_denied.status_code == 403
    assert r_all_denied.json()["detail"]["code"] == "EXPORT_SCOPE_REQUIRED"

    # 4. Exporter creates INTERNAL_SALES job; peer approver & audit_exporter CANNOT list, filter, or download it
    r_sales_ok = client.post(
        "/api/canonical/export",
        params={"export_dir": exp_dir},
        headers=fx["exporter_h"],
        json={"entity_pool": "ALL", "permitted_audience": "INTERNAL_SALES", "approved_only": True, "exclude_held_and_stale": True},
    )
    assert r_sales_ok.status_code == 200, r_sales_ok.text
    sales_job = r_sales_ok.json()

    # Peer approver with identical internal_sales role sees 0 of exporter's jobs and gets 403 on download
    r_peer_list = client.get("/api/canonical/downloads", params={"export_dir": exp_dir}, headers=fx["approver_h"])
    assert r_peer_list.status_code == 200
    assert r_peer_list.json()["total"] == 0
    r_peer_dl = client.get(sales_job["download_url"], params={"export_dir": exp_dir}, headers=fx["approver_h"])
    assert r_peer_dl.status_code == 403
    assert r_peer_dl.json()["detail"]["code"] == "EXPORT_JOB_ACCESS_DENIED"

    # Audit exporter cannot access sales job or filter downloads by unauthorized audience
    assert client.get(sales_job["download_url"], params={"export_dir": exp_dir}, headers=audit_exp_h).status_code == 403
    assert client.get(
        "/api/canonical/downloads",
        params={"export_dir": exp_dir, "permitted_audience": "INTERNAL_SALES"},
        headers=audit_exp_h,
    ).status_code == 403
    r_audit_list = client.get(
        "/api/canonical/downloads",
        params={"export_dir": exp_dir, "permitted_audience": "GOVERNANCE_AUDIT"},
        headers=audit_exp_h,
    )
    assert r_audit_list.status_code == 200
    assert [m["export_job_id"] for m in r_audit_list.json()["manifests"]] == [audit_job["export_job_id"]]


def test_w09_gap02_supersede_ownership_state_validation_and_duplicate_job_code_409(w09_api_env):
    """HIGH Integrity: duplicate job_code -> 409 without side effects; validate supersede target ownership & state."""
    client, session, tmp_path = w09_api_env
    fx = _seed_w09_http_dataset(session)
    exp_dir = str(tmp_path / "w09_gap_integrity")

    r_j1 = client.post(
        "/api/canonical/export",
        params={"export_dir": exp_dir},
        headers=fx["exporter_h"],
        json={
            "entity_pool": "ALL",
            "permitted_audience": "INTERNAL_SALES",
            "approved_only": True,
            "exclude_held_and_stale": True,
            "job_code": "EXP-W09-DUP-001",
        },
    )
    assert r_j1.status_code == 200, r_j1.text
    j1 = r_j1.json()
    j1_uuid = uuid.UUID(j1["export_job_id"])
    db_j1 = session.get(ExportJob, j1_uuid)
    orig_csv_bytes = Path(db_j1.file_path).read_bytes()
    orig_sha = db_j1.file_checksum

    # Duplicate job_code -> 409 CONFLICT, original ExportJob & CSV bytes completely intact
    r_dup = client.post(
        "/api/canonical/export",
        params={"export_dir": exp_dir},
        headers=fx["exporter_h"],
        json={
            "entity_pool": "ALL",
            "permitted_audience": "INTERNAL_SALES",
            "approved_only": True,
            "exclude_held_and_stale": True,
            "job_code": "EXP-W09-DUP-001",
        },
    )
    assert r_dup.status_code == 409, r_dup.text
    assert r_dup.json()["detail"]["code"] == "EXPORT_JOB_CODE_ALREADY_EXISTS"
    session.expire_all()
    assert session.query(ExportJob).filter_by(job_code="EXP-W09-DUP-001").count() == 1
    db_j1 = session.get(ExportJob, j1_uuid)
    assert db_j1.status == "COMPLETED"
    assert db_j1.file_checksum == orig_sha
    assert Path(db_j1.file_path).read_bytes() == orig_csv_bytes

    # Cross-user supersede attempt -> 403 EXPORT_JOB_ACCESS_DENIED (j1 remains COMPLETED)
    r_cross_sup = client.post(
        "/api/canonical/export",
        params={"export_dir": exp_dir},
        headers=fx["approver_h"],
        json={
            "entity_pool": "ALL",
            "permitted_audience": "INTERNAL_SALES",
            "approved_only": True,
            "exclude_held_and_stale": True,
            "supersede_previous_job_id": j1["export_job_id"],
        },
    )
    assert r_cross_sup.status_code == 403
    assert r_cross_sup.json()["detail"]["code"] == "EXPORT_JOB_ACCESS_DENIED"
    session.refresh(db_j1)
    assert db_j1.status == "COMPLETED"

    # Cross-audience supersede attempt -> 403 EXPORT_JOB_AUDIENCE_MISMATCH
    r_aud_sup = client.post(
        "/api/canonical/export",
        params={"export_dir": exp_dir},
        headers=fx["exporter_h"],
        json={
            "entity_pool": "ALL",
            "permitted_audience": "BI_ANALYTICS",
            "approved_only": True,
            "exclude_held_and_stale": True,
            "supersede_previous_job_id": j1["export_job_id"],
        },
    )
    assert r_aud_sup.status_code == 403
    assert r_aud_sup.json()["detail"]["code"] == "EXPORT_JOB_AUDIENCE_MISMATCH"

    # Superseding a FAILED job -> 422 INVALID_EXPORT_JOB_STATE
    failed_job = ExportJob(
        id=uuid.uuid4(),
        job_code="EXP-W09-FAILED-01",
        export_type="VERSIONED_CROSSWALK_SNAPSHOT",
        status="FAILED",
        permitted_audience="INTERNAL_SALES",
        filter_criteria={"entity_pool": "ALL"},
        requested_by=fx["exporter"].id,
    )
    session.add(failed_job)
    session.commit()
    r_fail_sup = client.post(
        "/api/canonical/export",
        params={"export_dir": exp_dir},
        headers=fx["exporter_h"],
        json={
            "entity_pool": "ALL",
            "permitted_audience": "INTERNAL_SALES",
            "approved_only": True,
            "exclude_held_and_stale": True,
            "supersede_previous_job_id": str(failed_job.id),
        },
    )
    assert r_fail_sup.status_code == 422
    assert r_fail_sup.json()["detail"]["code"] == "INVALID_EXPORT_JOB_STATE"

    # Valid supersede j1 -> j2 succeeds; re-superseding j1 -> j3 blocked with 409
    r_j2 = client.post(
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
    assert r_j2.status_code == 200, r_j2.text
    r_j3_dup_sup = client.post(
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
    assert r_j3_dup_sup.status_code == 409
    assert r_j3_dup_sup.json()["detail"]["code"] == "EXPORT_JOB_ALREADY_SUPERSEDED"


def test_w09_gap03_all_scopes_revoked_blocks_internal_sales_fallback(w09_api_env):
    """MEDIUM Scope: user whose UserAccessScope rows are ALL revoked never falls back to internal_sales."""
    client, session, _ = w09_api_env
    fx = _seed_w09_http_dataset(session)

    # Confirm user with active internal_sales scope can read all 4 endpoints initially
    for url in (
        f"/api/canonical/mappings?source_record_id={fx['rec_a1'].id}",
        f"/api/canonical/lookup?source_record_id={fx['rec_a1'].id}",
        "/api/canonical/crosswalk",
        "/api/canonical/entities",
    ):
        assert client.get(url, headers=fx["auditor_h"]).status_code == 200

    # Revoke ALL UserAccessScope rows for w09_auditor (revoked_at + is_active=False)
    aud_scopes = session.query(UserAccessScope).filter_by(user_id=fx["auditor"].id).all()
    assert len(aud_scopes) >= 1
    now_utc = datetime.now(timezone.utc)
    for sc in aud_scopes:
        sc.is_active = False
        sc.revoked_at = now_utc
    session.commit()

    # All 4 endpoints MUST deny with 403 (never fall back to internal_sales)
    for url in (
        f"/api/canonical/mappings?source_record_id={fx['rec_a1'].id}",
        f"/api/canonical/lookup?source_record_id={fx['rec_a1'].id}",
        "/api/canonical/crosswalk",
        "/api/canonical/entities",
    ):
        r_denied = client.get(url, headers=fx["auditor_h"])
        assert r_denied.status_code == 403, f"Expected 403 for revoked scope user on {url}, got {r_denied.status_code}"

    # Meanwhile never-configured unscoped user (0 UserAccessScope rows) retains W07 internal_sales default
    assert session.query(UserAccessScope).filter_by(user_id=fx["steward"].id).count() == 0
    for url in (
        f"/api/canonical/mappings?source_record_id={fx['rec_a1'].id}",
        f"/api/canonical/lookup?source_record_id={fx['rec_a1'].id}",
        "/api/canonical/crosswalk",
        "/api/canonical/entities",
    ):
        assert client.get(url, headers=fx["steward_h"]).status_code == 200


def test_w09_gap04_contact_account_export_historical_timestamps_and_hold_supersession(w09_api_env):
    """MEDIUM Contact Export: valid_from/decision_time are deterministic DB timestamps; HOLD supersedes export."""
    client, session, tmp_path = w09_api_env
    fx = _seed_w09_http_dataset(session)
    exp_dir = str(tmp_path / "w09_gap_contact_hold")

    # Export #1 & Export #2 before DB change -> contact_account_mapping.csv timestamps & SHA-256 MUST match exactly
    r1 = client.post(
        "/api/canonical/export",
        params={"export_dir": exp_dir},
        headers=fx["exporter_h"],
        json={"entity_pool": "ALL", "permitted_audience": "INTERNAL_SALES", "approved_only": True, "exclude_held_and_stale": True},
    )
    r2 = client.post(
        "/api/canonical/export",
        params={"export_dir": exp_dir},
        headers=fx["exporter_h"],
        json={"entity_pool": "ALL", "permitted_audience": "INTERNAL_SALES", "approved_only": True, "exclude_held_and_stale": True},
    )
    assert r1.status_code == 200 and r2.status_code == 200
    j1, j2 = r1.json(), r2.json()

    dl1 = client.get(f"{j1['artifact_download_urls']['contact_account_mapping.csv']}&export_dir={exp_dir}", headers=fx["exporter_h"])
    dl2 = client.get(f"{j2['artifact_download_urls']['contact_account_mapping.csv']}&export_dir={exp_dir}", headers=fx["exporter_h"])
    assert dl1.status_code == 200 and dl2.status_code == 200
    assert dl1.content == dl2.content
    orig_con_sha = hashlib.sha256(dl1.content).hexdigest()

    con_rows = list(csv.DictReader(io.StringIO(dl1.content.decode("utf-8"))))
    assert len(con_rows) == 1
    assert con_rows[0]["valid_from"] == fx["t0"].isoformat()
    assert con_rows[0]["decision_time"] == fx["t0"].isoformat()
    assert con_rows[0]["source_contact_version"] == str(fx["ver_c1"].id)
    assert con_rows[0]["account_source_key"] != ""
    assert con_rows[0]["valid_to"] == ""

    # HOLD EntityRelationship -> supersedes J1 & J2, writes ChangedMappingManifest, preserves J1 CSV bytes
    TemporalReversalPersistence().reverse_entity_relationship(
        session,
        relationship_id=fx["rel_c1"].id,
        change_type="HOLD",
        reason="Suspected stale contact affiliation",
        actor_user_id=fx["steward"].id,
        actor_username=fx["steward"].username,
        effective_at=fx["t_split"],
    )
    session.commit()

    session.expire_all()
    assert session.get(ExportJob, uuid.UUID(j1["export_job_id"])).status == "SUPERSEDED"
    assert session.get(ExportJob, uuid.UUID(j2["export_job_id"])).status == "SUPERSEDED"
    cmm_hold = session.query(ChangedMappingManifest).filter_by(
        affected_export_job_id=uuid.UUID(j1["export_job_id"]),
        change_type="HOLD",
    ).all()
    assert len(cmm_hold) == 1

    # Re-download J1 after HOLD -> immutable historical CSV bytes untouched, superseded header true
    dl1_after = client.get(f"{j1['artifact_download_urls']['contact_account_mapping.csv']}&export_dir={exp_dir}", headers=fx["exporter_h"])
    assert dl1_after.status_code == 200
    assert dl1_after.headers["x-export-superseded"] == "true"
    assert hashlib.sha256(dl1_after.content).hexdigest() == orig_con_sha

    # Export #3 after HOLD -> contact affiliation now UNRESOLVED
    r3 = client.post(
        "/api/canonical/export",
        params={"export_dir": exp_dir},
        headers=fx["exporter_h"],
        json={
            "entity_pool": "CONTACT",
            "permitted_audience": "INTERNAL_SALES",
            "approved_only": True,
            "exclude_held_and_stale": True,
            "supersede_previous_job_id": j1["export_job_id"],
        },
    )
    assert r3.status_code == 200
    dl3 = client.get(f"{r3.json()['artifact_download_urls']['contact_account_mapping.csv']}&export_dir={exp_dir}", headers=fx["exporter_h"])
    assert dl3.status_code == 200
    rows3 = list(csv.DictReader(io.StringIO(dl3.content.decode("utf-8"))))
    assert rows3[0]["relationship_resolution_status"] == "UNRESOLVED"
    assert rows3[0]["valid_from"] == ""


def test_w09_gap05_contact_account_relationship_unlink_supersedes_export_without_mutating_csv(w09_api_env):
    """MEDIUM Contact Export: approved UNLINK on EntityRelationship supersedes export and records decision/approver."""
    client, session, tmp_path = w09_api_env
    fx = _seed_w09_http_dataset(session)
    exp_dir = str(tmp_path / "w09_gap_contact_unlink")

    t_dec = datetime(2026, 12, 21, 9, 30, 0, tzinfo=timezone.utc)
    t_rel_start = datetime(2026, 12, 21, 10, 0, 0, tzinfo=timezone.utc)
    t_unlink = datetime(2026, 12, 23, 8, 0, 0, tzinfo=timezone.utc)

    # Seed an approved ReviewDecision + active relationship between a dedicated contact and singleton account
    sys_a = session.query(SourceSystem).filter_by(source_code="CRM_A").one()
    batch_a = session.query(ImportBatch).filter_by(batch_code="W09-HTTP-A").one()
    sys_c = session.query(SourceSystem).filter_by(source_code="CRM_C").one()
    batch_c = session.query(ImportBatch).filter_by(batch_code="W09-HTTP-C").one()
    rec_emp = SourceRecord(
        source_system_id=sys_a.id,
        import_batch_id=batch_a.id,
        entity_type="ACCOUNT",
        source_key="ACC-W09-EMP302",
        record_payload={"legal_name": "Employer Omega Ltd"},
        eligibility_status="eligible",
        status="ACTIVE",
        access_label="internal_sales",
    )
    rec_c2 = SourceRecord(
        source_system_id=sys_c.id,
        import_batch_id=batch_c.id,
        entity_type="CONTACT",
        source_key="CON-W09-302",
        record_payload={"full_name": "Tran Thi B", "company_affiliation": "Employer Omega Ltd"},
        eligibility_status="eligible",
        status="ACTIVE",
        access_label="internal_sales",
    )
    session.add_all([rec_emp, rec_c2])
    session.flush()
    ver_emp = SourceRecordVersion(
        source_record_id=rec_emp.id,
        version_number=1,
        import_batch_id=batch_a.id,
        row_anchor_hash="ah-ACC-W09-EMP302-v1",
        raw_payload=rec_emp.record_payload,
        checksum="sum-emp-302-v1-" + uuid.uuid4().hex[:6],
        effective_from=t_dec,
        is_current=True,
    )
    ver_c2 = SourceRecordVersion(
        source_record_id=rec_c2.id,
        version_number=1,
        import_batch_id=batch_c.id,
        row_anchor_hash="ah-CON-W09-302-v1",
        raw_payload=rec_c2.record_payload,
        checksum="sum-con-302-v1-" + uuid.uuid4().hex[:6],
        effective_from=t_dec,
        is_current=True,
    )
    canon_emp = CanonicalEntity(
        canonical_code="CAN-ACC-W09-EMP302",
        entity_type="ACCOUNT",
        status="ACTIVE",
        created_by=fx["approver"].id,
        created_at=t_dec,
        updated_at=t_dec,
    )
    canon_c2 = CanonicalEntity(
        canonical_code="CAN-CON-W09-302",
        entity_type="CONTACT",
        status="ACTIVE",
        created_by=fx["approver"].id,
        created_at=t_dec,
        updated_at=t_dec,
    )
    session.add_all([ver_emp, ver_c2, canon_emp, canon_c2])
    session.flush()
    mem_emp = CanonicalMembership(
        canonical_entity_id=canon_emp.id,
        source_record_id=rec_emp.id,
        source_record_version_id=ver_emp.id,
        entity_type="ACCOUNT",
        valid_from=t_dec,
        valid_to=None,
        status="USABLE",
        created_at=t_dec,
    )
    mem_c2 = CanonicalMembership(
        canonical_entity_id=canon_c2.id,
        source_record_id=rec_c2.id,
        source_record_version_id=ver_c2.id,
        entity_type="CONTACT",
        valid_from=t_dec,
        valid_to=None,
        status="USABLE",
        created_at=t_dec,
    )
    left_ep, right_ep = sorted([fx["rec_c1"].id, rec_c2.id], key=str)
    pair_emp_c2 = CandidatePair(
        matching_run_id=fx["pair"].matching_run_id,
        entity_type="CONTACT",
        left_source_record_id=left_ep,
        right_source_record_id=right_ep,
        total_score=95.0,
        decision_tier="HIGH_CONFIDENCE",
        proposed_category="RELATED",
    )
    session.add_all([mem_emp, mem_c2, pair_emp_c2])
    session.flush()
    rel_task = ReviewTask(
        task_code="TASK-W09-REL-302",
        candidate_pair_id=pair_emp_c2.id,
        task_type="PAIR_REVIEW",
        status="RESOLVED",
        assigned_to=fx["steward"].id,
        created_at=t_dec,
        updated_at=t_dec,
    )
    session.add(rel_task)
    session.flush()
    rel_dec = ReviewDecision(
        review_task_id=rel_task.id,
        decision_type="SAME_ENTITY",
        proposed_by=fx["steward"].id,
        approved_by=fx["approver"].id,
        proposed_at=t_dec,
        approved_at=t_dec,
        status="APPROVED",
        is_active=True,
        is_latest=True,
        decision_rationale="Approved employer link",
        created_at=t_dec,
    )
    session.add(rel_dec)
    session.flush()
    rel_approved = EntityRelationship(
        relationship_type="PERSON_WORKS_FOR_COMPANY",
        from_canonical_id=canon_c2.id,
        to_canonical_id=canon_emp.id,
        from_source_record_id=rec_c2.id,
        to_source_record_id=rec_emp.id,
        status="ACTIVE",
        valid_from=t_rel_start,
        valid_to=None,
        review_decision_id=rel_dec.id,
        created_at=t_rel_start,
    )
    session.add(rel_approved)
    session.commit()

    r1 = client.post(
        "/api/canonical/export",
        params={"export_dir": exp_dir},
        headers=fx["exporter_h"],
        json={"entity_pool": "CONTACT", "permitted_audience": "INTERNAL_SALES", "approved_only": True, "exclude_held_and_stale": True},
    )
    assert r1.status_code == 200, r1.text
    j1 = r1.json()
    dl1 = client.get(f"{j1['artifact_download_urls']['contact_account_mapping.csv']}&export_dir={exp_dir}", headers=fx["exporter_h"])
    orig_bytes = dl1.content
    rows1 = {r["source_contact_key"]: r for r in csv.DictReader(io.StringIO(orig_bytes.decode("utf-8")))}
    assert rows1["CON-W09-302"]["approver"] == fx["approver"].username
    assert rows1["CON-W09-302"]["decision_time"] == t_dec.isoformat()
    assert rows1["CON-W09-302"]["valid_from"] == t_rel_start.isoformat()
    assert rows1["CON-W09-302"]["account_source_key"] == "ACC-W09-EMP302"

    # Approved UNLINK decision bound to rel_approved (pair left/right cover rec_c2 & rec_emp)
    unlink_task = ReviewTask(
        task_code="TASK-W09-UNLINK-302",
        candidate_pair_id=pair_emp_c2.id,
        task_type="PAIR_REVIEW",
        status="RESOLVED",
        assigned_to=fx["steward"].id,
        created_at=t_unlink,
        updated_at=t_unlink,
    )
    session.add(unlink_task)
    session.flush()
    unlink_dec = ReviewDecision(
        review_task_id=unlink_task.id,
        decision_type="UNLINK",
        proposed_by=fx["steward"].id,
        approved_by=fx["approver"].id,
        proposed_at=t_unlink,
        approved_at=t_unlink,
        status="APPROVED",
        is_active=True,
        is_latest=True,
        decision_rationale="Approved relationship unlink",
        evidence_snapshot={
            "correction": {
                "relationship_id": str(rel_approved.id),
                "effective_at": t_unlink.isoformat(),
                "from_source_record_id": str(rec_c2.id),
                "to_source_record_id": str(rec_emp.id),
                "from_canonical_id": str(canon_c2.id),
                "to_canonical_id": str(canon_emp.id),
            }
        },
        created_at=t_unlink,
    )
    session.add(unlink_dec)
    session.commit()

    TemporalReversalPersistence().reverse_entity_relationship(
        session,
        relationship_id=rel_approved.id,
        change_type="UNLINK",
        reason="Confirmed employment separation",
        actor_user_id=fx["exporter"].id,
        actor_username=fx["exporter"].username,
        review_decision_id=unlink_dec.id,
        effective_at=t_unlink,
    )
    session.commit()

    session.expire_all()
    assert session.get(ExportJob, uuid.UUID(j1["export_job_id"])).status == "SUPERSEDED"
    cmm_unlink = session.query(ChangedMappingManifest).filter_by(
        affected_export_job_id=uuid.UUID(j1["export_job_id"]),
        change_type="UNLINK",
        source_record_id=rec_c2.id,
    ).all()
    assert len(cmm_unlink) == 1
    assert cmm_unlink[0].review_decision_id == unlink_dec.id

    # Original CSV file remains bit-for-bit intact
    dl1_after = client.get(f"{j1['artifact_download_urls']['contact_account_mapping.csv']}&export_dir={exp_dir}", headers=fx["exporter_h"])
    assert dl1_after.status_code == 200
    assert dl1_after.content == orig_bytes
    assert dl1_after.headers["x-export-superseded"] == "true"


def test_w09_gap06_download_nonexistent_job_blocks_missing_can_export_with_403(w09_api_env):
    """Low Security: caller lacking can_export=True receives 403 EXPORT_SCOPE_REQUIRED even for non-existent job UUID."""
    client, session, tmp_path = w09_api_env
    fx = _seed_w09_http_dataset(session)
    exp_dir = str(tmp_path / "w09_gap_probe")

    approver_role = session.query(Role).filter_by(role_code="APPROVER").one()
    no_exp_approver = User(
        username="w09_approver_no_export",
        email="w09_approver_no_export@songnhat.vn",
        full_name="Approver No Export",
        password_hash=get_password_hash("pw"),
        status="ACTIVE",
        is_active=True,
    )
    session.add(no_exp_approver)
    session.flush()
    session.add_all(
        [
            UserRole(user_id=no_exp_approver.id, role_id=approver_role.id),
            UserAccessScope(
                user_id=no_exp_approver.id,
                entity_type=None,
                access_label="internal_sales",
                can_export=False,
                is_active=True,
            ),
        ]
    )
    session.commit()
    no_exp_h = {
        "Authorization": f"Bearer {create_access_token(no_exp_approver.id, no_exp_approver.username, roles=['APPROVER'])}"
    }

    r_exp = client.post(
        "/api/canonical/export",
        params={"export_dir": exp_dir},
        headers=fx["exporter_h"],
        json={"entity_pool": "ACCOUNT", "permitted_audience": "INTERNAL_SALES", "approved_only": True, "exclude_held_and_stale": True},
    )
    assert r_exp.status_code == 200
    existing_job_id = r_exp.json()["export_job_id"]
    nonexistent_job_id = str(uuid.uuid4())

    # Active APPROVER without can_export=True gets identical 403 EXPORT_SCOPE_REQUIRED for both existing & missing UUIDs
    for target_id in (existing_job_id, nonexistent_job_id):
        res = client.get(
            f"/api/canonical/download/jobs/{target_id}",
            params={"export_dir": exp_dir},
            headers=no_exp_h,
        )
        assert res.status_code == 403, res.text
        assert res.json()["detail"]["code"] == "EXPORT_SCOPE_REQUIRED"

    # Authorized exporter with valid can_export=True gets 404 EXPORT_JOB_NOT_FOUND for unknown UUID
    r_not_found = client.get(
        f"/api/canonical/download/jobs/{nonexistent_job_id}",
        params={"export_dir": exp_dir},
        headers=fx["exporter_h"],
    )
    assert r_not_found.status_code == 404
    assert r_not_found.json()["detail"]["code"] == "EXPORT_JOB_NOT_FOUND"

    # Unauthenticated, ADMINISTRATOR, and revoked users continue returning 403 before 404
    assert client.get(f"/api/canonical/download/jobs/{nonexistent_job_id}", params={"export_dir": exp_dir}).status_code == 403
    assert client.get(f"/api/canonical/download/jobs/{nonexistent_job_id}", params={"export_dir": exp_dir}, headers=fx["admin_h"]).status_code == 403


def test_w09_gap07_supersede_prev_job_uses_for_update_and_sqlite_single_winner(w09_api_env, monkeypatch):
    """Low Concurrency: verify with_for_update() compiles to FOR UPDATE on PostgreSQL and works cleanly on SQLite."""
    from sqlalchemy.dialects import postgresql
    from sqlalchemy.sql.selectable import Select
    from backend.canonical.export_service import CanonicalExportService

    client, session, tmp_path = w09_api_env
    fx = _seed_w09_http_dataset(session)
    exp_dir = str(tmp_path / "w09_gap_for_update")

    r1 = client.post(
        "/api/canonical/export",
        params={"export_dir": exp_dir},
        headers=fx["exporter_h"],
        json={"entity_pool": "ACCOUNT", "permitted_audience": "INTERNAL_SALES", "approved_only": True, "exclude_held_and_stale": True},
    )
    assert r1.status_code == 200
    j1_id = uuid.UUID(r1.json()["export_job_id"])

    # Intercept executed statements during supersede to prove ExportJob query carries FOR UPDATE for PostgreSQL
    captured_prev_stmts = []
    orig_execute = session.execute

    def spy_execute(stmt, *args, **kwargs):
        if isinstance(stmt, Select) and "export_jobs" in str(stmt):
            captured_prev_stmts.append(stmt)
        return orig_execute(stmt, *args, **kwargs)

    monkeypatch.setattr(session, "execute", spy_execute)

    svc = CanonicalExportService(export_dir=exp_dir)
    j2_view = svc.create_versioned_export_snapshot(
        session,
        actor_user_id=fx["exporter"].id,
        actor_username=fx["exporter"].username,
        permitted_audience="INTERNAL_SALES",
        entity_pool="ACCOUNT",
        supersede_previous_job_id=j1_id,
        write_csv_artifacts=True,
        enforce_verified_audience=True,
    )
    session.commit()
    assert j2_view.status == "COMPLETED"

    for_update_pg_sql = [
        str(s.compile(dialect=postgresql.dialect()))
        for s in captured_prev_stmts
        if "FOR UPDATE" in str(s.compile(dialect=postgresql.dialect()))
    ]
    assert len(for_update_pg_sql) == 1, f"Expected FOR UPDATE on prev ExportJob lookup, got: {captured_prev_stmts}"

    # Second sequential supersede against j1_id is rejected with 409 EXPORT_JOB_ALREADY_SUPERSEDED
    r_dup_sup = client.post(
        "/api/canonical/export",
        params={"export_dir": exp_dir},
        headers=fx["exporter_h"],
        json={
            "entity_pool": "ACCOUNT",
            "permitted_audience": "INTERNAL_SALES",
            "approved_only": True,
            "exclude_held_and_stale": True,
            "supersede_previous_job_id": str(j1_id),
        },
    )
    assert r_dup_sup.status_code == 409
    assert r_dup_sup.json()["detail"]["code"] == "EXPORT_JOB_ALREADY_SUPERSEDED"
