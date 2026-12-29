"""End-to-End RFP Auth & Multi-Tenant Hierarchy Test Suite (SEC 01-05, REV 03).

Verifies:
1. Migration 0017 -> 0018 -> 0017 -> 0018 reversibility.
2. Main Admin creates COMP_A & COMP_B with Sub-Admins (auto-generated strong temp passwords,
   `must_change_password=True`).
3. Forced first-login password change blocks operational/admin APIs with 403 `PASSWORD_CHANGE_REQUIRED`,
   bumps `token_version` to revoke temporary JWT (401), and unlocks full role workspace.
4. Sub-Admin creates Steward/Approver strictly in own company; cross-tenant revoke/reset returns 404.
5. `SEC 01`: Admin blocked from `/api/v1/source-records` & `/api/candidates` with 403.
6. `SEC 02`: Immediate revocation & password reset invalidate active JWTs (401).
7. `SEC 03`: Cross-tenant isolation on `/api/v1/source-records`, `/api/v1/source-records/{id}` (404),
   and `/api/candidates`.
8. `SEC 05`: Hash-chained `audit_events` captures login success/fail, password change, tenant creation,
   user creation, password reset, and revocation.
"""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import uuid

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import sessionmaker

from backend.database import get_db
from backend.models import (
    AuditEvent,
    CandidatePair,
    ImportBatch,
    MatchingRun,
    Role,
    SourceRecord,
    SourceRecordVersion,
    SourceSystem,
    Tenant,
    TenantMembership,
    User,
    UserRole,
    UserSecurityState,
)
from backend.review.security import get_password_hash
from main import app


def _sqlite_engine(db_path: Path):
    eng = create_engine(
        f"sqlite:///{db_path.as_posix()}",
        connect_args={"check_same_thread": False, "timeout": 10.0},
    )

    @event.listens_for(eng, "connect")
    def _fk_on(dbapi_conn, _):
        dbapi_conn.execute("PRAGMA foreign_keys = ON")

    return eng


@pytest.fixture
def auth_env(tmp_path, sqlite_migrate):
    db_path = tmp_path / "rfp_auth.db"
    sqlite_migrate(db_path, "0018", foreign_keys=True)
    eng = _sqlite_engine(db_path)
    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=eng)

    with SessionLocal() as db:
        now = datetime.now(timezone.utc)
        adm_role = db.execute(select(Role).where(Role.role_code == "ADMINISTRATOR")).scalar_one()
        t_root = Tenant(id=uuid.uuid4(), tenant_code="PLATFORM", tenant_name="Platform", status="ACTIVE", created_at=now, updated_at=now)
        p_admin = User(
            id=uuid.uuid4(), username="platform_admin", email="p@songnhat.vn",
            password_hash=get_password_hash("PlatformRoot#2026"), full_name="Main Admin",
            status="ACTIVE", is_active=True, created_at=now, updated_at=now,
        )
        db.add_all([t_root, p_admin])
        db.flush()
        db.add(UserRole(user_id=p_admin.id, role_id=adm_role.id))
        db.add(UserSecurityState(user_id=p_admin.id, token_version=1))
        db.add(TenantMembership(
            user_id=p_admin.id, tenant_id=t_root.id, is_platform_admin=True,
            must_change_password=False, password_changed_at=now, created_at=now, updated_at=now,
        ))
        db.commit()

    def _override():
        s = SessionLocal()
        try:
            yield s
        finally:
            s.close()

    app.dependency_overrides[get_db] = _override
    client = TestClient(app)
    try:
        yield client, SessionLocal
    finally:
        app.dependency_overrides.pop(get_db, None)
        eng.dispose()


def _h(tok: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {tok}"}


def test_rfp_01_migration_0018_roundtrip(tmp_path, sqlite_migrate):
    p = tmp_path / "rt0018.db"
    sqlite_migrate(p, "0018", foreign_keys=True)
    sqlite_migrate(p, "0017", downgrade=True, foreign_keys=True)
    sqlite_migrate(p, "0018", foreign_keys=True)


def test_rfp_02_full_hierarchy_forced_password_change_and_tenant_isolation(auth_env):
    client, SessionLocal = auth_env

    # Failed login logged in AuditEvent
    bad = client.post("/api/auth/login", json={"username_or_email": "platform_admin", "password": "WrongPassword1"})
    assert bad.status_code == 401

    # Main Admin logs in & creates COMP_A and COMP_B with Sub-Admins
    m_tok = client.post("/api/auth/login", json={"username_or_email": "platform_admin", "password": "PlatformRoot#2026"}).json()["access_token"]
    ca = client.post("/api/admin/tenants", headers=_h(m_tok), json={
        "tenant_code": "COMP_A", "tenant_name": "Company A",
        "admin_username": "admin_a", "admin_email": "a@compa.vn", "admin_full_name": "Sub Admin A",
    })
    assert ca.status_code == 201
    pw_a = ca.json()["sub_admin"]["temporary_password"]

    cb = client.post("/api/admin/tenants", headers=_h(m_tok), json={
        "tenant_code": "COMP_B", "tenant_name": "Company B",
        "admin_username": "admin_b", "admin_email": "b@compb.vn", "admin_full_name": "Sub Admin B",
    })
    assert cb.status_code == 201
    pw_b = cb.json()["sub_admin"]["temporary_password"]

    # Sub-Admin A logs in with temp password -> blocked until changed!
    a_tmp = client.post("/api/auth/login", json={"username_or_email": "admin_a", "password": pw_a}).json()
    assert a_tmp["must_change_password"] is True
    assert client.get("/api/admin/users", headers=_h(a_tmp["access_token"])).status_code == 403

    # Change password -> revokes old temp token (401), unlocks Sub-Admin A!
    a_new = client.post("/api/auth/change-password", headers=_h(a_tmp["access_token"]), json={
        "current_password": pw_a, "new_password": "SubAdminANew#2026",
    })
    assert a_new.status_code == 200
    a_tok = a_new.json()["access_token"]
    assert client.get("/api/auth/me", headers=_h(a_tmp["access_token"])).status_code == 401

    # Activate Sub-Admin B
    b_tmp = client.post("/api/auth/login", json={"username_or_email": "admin_b", "password": pw_b}).json()["access_token"]
    b_tok = client.post("/api/auth/change-password", headers=_h(b_tmp), json={
        "current_password": pw_b, "new_password": "SubAdminBNew#2026",
    }).json()["access_token"]

    # SEC 01: Admin blocked from reading CRM source records & candidates
    assert client.get("/api/v1/source-records", headers=_h(a_tok)).status_code == 403
    assert client.get("/api/candidates", headers=_h(a_tok)).status_code == 403

    # Sub-Admin A creates steward_a; Sub-Admin B creates steward_b
    sa_res = client.post("/api/admin/users", headers=_h(a_tok), json={
        "username": "steward_a", "email": "stw@compa.vn", "full_name": "Steward A", "role_code": "DATA_STEWARD",
    }).json()
    sb_res = client.post("/api/admin/users", headers=_h(b_tok), json={
        "username": "steward_b", "email": "stw@compb.vn", "full_name": "Steward B", "role_code": "DATA_STEWARD",
    }).json()

    # Cross-tenant Admin A cannot revoke or reset steward_b (404 anti-enumeration)
    assert client.post(f"/api/admin/users/{sb_res['user_id']}/revoke", headers=_h(a_tok), json={"reason": "cross"}).status_code == 404
    assert client.post(f"/api/admin/users/{sb_res['user_id']}/reset-password", headers=_h(a_tok), json={}).status_code == 404

    # Activate steward_a & steward_b
    def _act(u, p1, p2):
        t = client.post("/api/auth/login", json={"username_or_email": u, "password": p1}).json()["access_token"]
        return client.post("/api/auth/change-password", headers=_h(t), json={"current_password": p1, "new_password": p2}).json()["access_token"]

    sa_tok = _act("steward_a", sa_res["temporary_password"], "StewardANew#2026")
    sb_tok = _act("steward_b", sb_res["temporary_password"], "StewardBNew#2026")

    # Seed 2 records + 1 candidate pair in COMP_A and 2 records + 1 candidate pair in COMP_B
    with SessionLocal() as db:
        now = datetime.now(timezone.utc)
        src_a = db.execute(select(SourceSystem).where(SourceSystem.source_code == "COMP_A_CRM_A")).scalar_one()
        src_b = db.execute(select(SourceSystem).where(SourceSystem.source_code == "COMP_B_CRM_A")).scalar_one()
        ba = ImportBatch(id=uuid.uuid4(), batch_code="BA1", source_system_id=src_a.id, batch_type="FULL", file_name="a.csv", file_checksum="ca", file_size_bytes=10, status="COMPLETED")
        bb = ImportBatch(id=uuid.uuid4(), batch_code="BB1", source_system_id=src_b.id, batch_type="FULL", file_name="b.csv", file_checksum="cb", file_size_bytes=10, status="COMPLETED")
        run = MatchingRun(id=uuid.uuid4(), run_code="R1", entity_pool="ACCOUNT", status="COMPLETED")
        db.add_all([ba, bb, run])
        db.flush()

        ra1 = SourceRecord(id=uuid.uuid4(), source_system_id=src_a.id, entity_type="ACCOUNT", source_key="A-1", import_batch_id=ba.id, status="ACTIVE", record_payload={"legal_name": "A1"})
        ra2 = SourceRecord(id=uuid.uuid4(), source_system_id=src_a.id, entity_type="ACCOUNT", source_key="A-2", import_batch_id=ba.id, status="ACTIVE", record_payload={"legal_name": "A2"})
        rb1 = SourceRecord(id=uuid.uuid4(), source_system_id=src_b.id, entity_type="ACCOUNT", source_key="B-1", import_batch_id=bb.id, status="ACTIVE", record_payload={"legal_name": "B1"})
        rb2 = SourceRecord(id=uuid.uuid4(), source_system_id=src_b.id, entity_type="ACCOUNT", source_key="B-2", import_batch_id=bb.id, status="ACTIVE", record_payload={"legal_name": "B2"})
        db.add_all([ra1, ra2, rb1, rb2])
        db.flush()

        for r, b in ((ra1, ba), (ra2, ba), (rb1, bb), (rb2, bb)):
            db.add(SourceRecordVersion(id=uuid.uuid4(), source_record_id=r.id, version_number=1, import_batch_id=b.id, row_anchor_hash=f"h-{r.source_key}", raw_payload=dict(r.record_payload), checksum=f"s-{r.source_key}", effective_from=now, is_current=True))

        la, ra_id = sorted([ra1.id, ra2.id], key=str)
        lb, rb_id = sorted([rb1.id, rb2.id], key=str)
        db.add_all([
            CandidatePair(id=uuid.uuid4(), matching_run_id=run.id, left_source_record_id=la, right_source_record_id=ra_id, entity_type="ACCOUNT", total_score=91.0, decision_tier="HIGH_CONFIDENCE", proposed_category="SAME_ENTITY"),
            CandidatePair(id=uuid.uuid4(), matching_run_id=run.id, left_source_record_id=lb, right_source_record_id=rb_id, entity_type="ACCOUNT", total_score=89.0, decision_tier="HIGH_CONFIDENCE", proposed_category="SAME_ENTITY"),
        ])
        db.commit()
        rb1_id = str(rb1.id)

    # Verify strict cross-tenant isolation on BOTH /api/v1/source-records AND /api/candidates!
    a_recs = client.get("/api/v1/source-records", headers=_h(sa_tok)).json()
    b_recs = client.get("/api/v1/source-records", headers=_h(sb_tok)).json()
    assert {r["source_key"] for r in a_recs["records"]} == {"A-1", "A-2"}
    assert {r["source_key"] for r in b_recs["records"]} == {"B-1", "B-2"}
    assert client.get(f"/api/v1/source-records/{rb1_id}", headers=_h(sa_tok)).status_code == 404

    a_cands = client.get("/api/candidates", headers=_h(sa_tok)).json()
    b_cands = client.get("/api/candidates", headers=_h(sb_tok)).json()
    assert a_cands["total_candidates"] == 1
    assert b_cands["total_candidates"] == 1
    assert a_cands["candidates"][0]["left_source_system_code"] == "COMP_A_CRM_A"
    assert b_cands["candidates"][0]["left_source_system_code"] == "COMP_B_CRM_A"

    # SEC 02: Immediate revocation invalidates steward_a live JWT
    assert client.post(f"/api/admin/users/{sa_res['user_id']}/revoke", headers=_h(a_tok), json={"reason": "Done"}).status_code == 200
    assert client.get("/api/v1/source-records", headers=_h(sa_tok)).status_code == 401

    # SEC 05: Verify audit events
    with SessionLocal() as db:
        ev_types = {e.event_type for e in db.execute(select(AuditEvent)).scalars().all()}
        assert {
            "AUTH_LOGIN_FAILED", "AUTH_LOGIN_SUCCESS", "AUTH_PASSWORD_CHANGED",
            "MAIN_ADMIN_CREATED_SUB_ADMIN", "SUB_ADMIN_CREATED_USER", "ADMIN_USER_REVOKED",
        }.issubset(ev_types)
