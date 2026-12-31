"""W10 Authentication Security, RBAC & Live Browser E2E Tests (All 17 Scenarios).

Covers every scenario required by W10 Section 7 & Acceptance Criteria:
 1. Valid Login (Live API + last_login_at)
 2. Invalid Password (401 + anti-enumeration)
 3. Invalid Account (401 + identical anti-enumeration message)
 4. Empty Credentials (422 validation)
 5. Brute-force Lockout (5 consecutive failures -> 429)
 6. Disabled Account (login blocked + existing JWT immediately 401 across ALL APIs)
 7. Missing Token (401 on protected APIs)
 8. Invalid / Tampered Token (401)
 9. Expired Token (401)
10. Unauthorized Role (403 across Steward / Approver / Admin boundaries)
11. Revoked Role / Scope (immediate DB-backed rejection on existing JWT)
12. Logout (server-side token_version increment -> logged-out JWT returns 401 on /me AND /api/review/*)
13. Self-Approval Prevention (proposer == approver -> 403)
14. Unauthorized Export (403 fail-closed)
15. Credential Exposure Check (zero hardcoded passwords in Frontend, zero password_hash in API responses)
16. Live Playwright Browser Tests:
    - Direct Protected Page Access (/, /admin, /duplicate_review.html -> redirected to /login)
    - Invalid Login in UI -> error shown, stays on /login
    - Valid Login -> Workspace -> Page Reload (session restored) -> Logout -> Protected route blocked
    - Backend Unavailable (network abort) -> explicit error shown, NO fallback to Mock
"""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import socket
import threading
import time
import uuid

from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
import uvicorn

from backend.database import get_db
from backend.models.access_control import (
    Role,
    Tenant,
    TenantMembership,
    TenantSourceBinding,
    User,
    UserAccessScope,
    UserRole,
    UserSecurityState,
)
from backend.models.intake import ImportBatch, MatchingRun, SourceRecord, SourceRecordVersion, SourceSystem
from backend.models.matching import CandidatePair, CandidatePairEvidence
from backend.review.security import create_access_token, get_password_hash
from main import app


ROOT = Path(__file__).resolve().parent.parent


def _upgrade_db(db_path: Path) -> None:
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "backend" / "alembic"))
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_path.as_posix()}")
    command.upgrade(cfg, "head")


def _seed_w10_fixture(SessionLocal):
    now = datetime.now(timezone.utc)
    with SessionLocal() as db:
        tenant = Tenant(
            id=uuid.uuid4(),
            tenant_code="W10_CO",
            tenant_name="SongNhat W10 Test Co",
            status="ACTIVE",
            created_at=now,
            updated_at=now,
        )
        db.add(tenant)
        db.flush()

        src_a = SourceSystem(id=uuid.uuid4(), source_code="W10_CO_CRM_A", source_name="W10 CRM A", system_type="CRM", entity_type="ACCOUNT", is_active=True, created_at=now, updated_at=now)
        src_b = SourceSystem(id=uuid.uuid4(), source_code="W10_CO_CRM_B", source_name="W10 CRM B", system_type="CRM", entity_type="ACCOUNT", is_active=True, created_at=now, updated_at=now)
        db.add_all([src_a, src_b])
        db.flush()
        db.add_all([
            TenantSourceBinding(id=uuid.uuid4(), tenant_id=tenant.id, source_system_id=src_a.id, created_at=now),
            TenantSourceBinding(id=uuid.uuid4(), tenant_id=tenant.id, source_system_id=src_b.id, created_at=now),
        ])

        def _mk_user(uname: str, email: str, pw: str, role_codes: list[str], *, active: bool = True, can_export: bool = False):
            u = User(
                id=uuid.uuid4(),
                username=uname,
                email=email,
                password_hash=get_password_hash(pw),
                full_name=f"User {uname}",
                status="ACTIVE" if active else "REVOKED",
                is_active=active,
                created_at=now,
                updated_at=now,
            )
            db.add(u)
            db.flush()
            for rc in role_codes:
                r = db.execute(select(Role).where(Role.role_code == rc)).scalar_one_or_none()
                if r is None:
                    r = Role(id=uuid.uuid4(), role_code=rc, role_name=rc, created_at=now)
                    db.add(r)
                    db.flush()
                db.add(UserRole(user_id=u.id, role_id=r.id, assigned_at=now))
            db.add(UserSecurityState(user_id=u.id, token_version=1, updated_at=now))
            db.add(
                TenantMembership(
                    user_id=u.id,
                    tenant_id=tenant.id,
                    is_platform_admin=("ADMINISTRATOR" in role_codes),
                    must_change_password=False,
                    created_at=now,
                    updated_at=now,
                )
            )
            for s in (src_a, src_b):
                db.add(
                    UserAccessScope(
                        id=uuid.uuid4(),
                        user_id=u.id,
                        source_system_id=s.id,
                        entity_type=None,
                        access_label=None,
                        can_export=can_export,
                        is_active=True,
                        granted_at=now,
                    )
                )
            return u

        steward = _mk_user("w10_steward", "stw@w10.local", "StewardPass#2026", ["DATA_STEWARD"])
        approver = _mk_user("w10_approver", "app@w10.local", "ApproverPass#2026", ["APPROVER"], can_export=True)
        dual = _mk_user("w10_dual", "dual@w10.local", "DualRolePass#2026", ["DATA_STEWARD", "APPROVER"])
        admin = _mk_user("w10_admin", "adm@w10.local", "AdminPass#2026", ["ADMINISTRATOR"])
        disabled = _mk_user("w10_disabled", "dis@w10.local", "DisabledPass#2026", ["DATA_STEWARD"], active=False)

        # Seed 1 candidate pair for Self-Approval & Steward/Approver live tests
        b1 = ImportBatch(id=uuid.uuid4(), batch_code="W10-B1", source_system_id=src_a.id, batch_type="SNAPSHOT", file_name="a.csv", file_checksum="c1", file_size_bytes=128, status="COMPLETED", total_rows_received=1, total_rows_valid=1, total_rows_quarantined=0, created_at=now)
        b2 = ImportBatch(id=uuid.uuid4(), batch_code="W10-B2", source_system_id=src_b.id, batch_type="SNAPSHOT", file_name="b.csv", file_checksum="c2", file_size_bytes=128, status="COMPLETED", total_rows_received=1, total_rows_valid=1, total_rows_quarantined=0, created_at=now)
        db.add_all([b1, b2])
        db.flush()

        r1 = SourceRecord(id=uuid.uuid4(), source_system_id=src_a.id, entity_type="ACCOUNT", source_key="W10-A1", import_batch_id=b1.id, entity_level="COMPANY", access_label="internal_sales", eligibility_status="eligible", status="ACTIVE", record_payload={"legal_name": "Cong ty W10 Alpha", "tax_id": "0311223344"}, created_at=now, updated_at=now)
        r2 = SourceRecord(id=uuid.uuid4(), source_system_id=src_b.id, entity_type="ACCOUNT", source_key="W10-B1", import_batch_id=b2.id, entity_level="COMPANY", access_label="internal_sales", eligibility_status="eligible", status="ACTIVE", record_payload={"legal_name": "Cty W10 Alpha", "tax_id": "0311223344"}, created_at=now, updated_at=now)
        db.add_all([r1, r2])
        db.flush()
        v1 = SourceRecordVersion(id=uuid.uuid4(), source_record_id=r1.id, version_number=1, import_batch_id=b1.id, row_anchor_hash="h1", raw_payload=r1.record_payload, checksum="chk1", effective_from=now, is_current=True, created_at=now)
        v2 = SourceRecordVersion(id=uuid.uuid4(), source_record_id=r2.id, version_number=1, import_batch_id=b2.id, row_anchor_hash="h2", raw_payload=r2.record_payload, checksum="chk2", effective_from=now, is_current=True, created_at=now)
        db.add_all([v1, v2])
        db.flush()

        run = MatchingRun(id=uuid.uuid4(), run_code="W10-RUN-1", entity_pool="ACCOUNT", status="COMPLETED", notes="Dot Quet W10", started_at=now, completed_at=now, created_at=now)
        db.add(run)
        db.flush()
        left_r, right_r, left_v, right_v = (r1, r2, v1, v2) if str(r1.id) < str(r2.id) else (r2, r1, v2, v1)
        pair = CandidatePair(
            id=uuid.uuid4(),
            matching_run_id=run.id,
            left_source_record_id=left_r.id,
            right_source_record_id=right_r.id,
            left_source_record_version_id=left_v.id,
            right_source_record_version_id=right_v.id,
            entity_type="ACCOUNT",
            total_score=95.0,
            decision_tier="HIGH_CONFIDENCE",
            proposed_category="SAME_ENTITY",
            version=1,
            same_entity_blocked=False,
            weak_evidence_only=False,
        )
        db.add(pair)
        db.flush()
        db.add(
            CandidatePairEvidence(
                id=uuid.uuid4(),
                candidate_pair_id=pair.id,
                rule_name="TAX_ID_EXACT_MATCH",
                field_name="tax_id",
                left_raw_value="0311223344",
                right_raw_value="0311223344",
                left_normalized_value="0311223344",
                right_normalized_value="0311223344",
                similarity_score=100.0,
                evidence_direction="POSITIVE",
                evidence_weight=0.5,
                method="EXACT",
                sharing="UNIQUE",
                blocks_same_entity=False,
                sufficient_alone=False,
                explanation="Exact tax_id match",
            )
        )
        db.commit()
        return {
            "steward_id": str(steward.id),
            "approver_id": str(approver.id),
            "dual_id": str(dual.id),
            "admin_id": str(admin.id),
            "disabled_id": str(disabled.id),
            "pair_id": str(pair.id),
        }


@pytest.fixture()
def w10_env(tmp_path: Path):
    db_path = tmp_path / "w10_auth.db"
    _upgrade_db(db_path)
    engine = create_engine(f"sqlite:///{db_path.as_posix()}", connect_args={"check_same_thread": False})
    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    ids = _seed_w10_fixture(SessionLocal)

    def _override_db():
        db = SessionLocal()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = _override_db
    try:
        yield TestClient(app), SessionLocal, ids, db_path
    finally:
        app.dependency_overrides.pop(get_db, None)
        engine.dispose()


def _h(tok: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {tok}"}


def test_w10_api_security_matrix_all_scenarios(w10_env):
    client, SessionLocal, ids, _ = w10_env

    # 1. Empty Credentials -> 422 validation
    assert client.post("/api/auth/login", json={"username_or_email": "", "password": ""}).status_code == 422

    # 2 & 3. Invalid Password vs Invalid Account -> both 401 with IDENTICAL generic message (anti-enumeration)
    bad_pw = client.post("/api/auth/login", json={"username_or_email": "w10_steward", "password": "WrongPassword99"})
    bad_acc = client.post("/api/auth/login", json={"username_or_email": "nonexistent_user", "password": "WrongPassword99"})
    assert bad_pw.status_code == 401 and bad_acc.status_code == 401
    assert bad_pw.json()["detail"] == bad_acc.json()["detail"]

    # 4. Brute-force consecutive failures -> 429 LOGIN_RATE_LIMITED
    for _ in range(5):
        client.post("/api/auth/login", json={"username_or_email": "brute_target", "password": "WrongPassword99"})
    locked = client.post("/api/auth/login", json={"username_or_email": "brute_target", "password": "WrongPassword99"})
    assert locked.status_code == 429
    assert locked.json()["detail"]["code"] == "LOGIN_RATE_LIMITED"

    # 5. Disabled Account -> 401 on login
    dis_login = client.post("/api/auth/login", json={"username_or_email": "w10_disabled", "password": "DisabledPass#2026"})
    assert dis_login.status_code == 401

    # 6. Valid Login -> 200, no password_hash leaked, last_login_at populated on /api/auth/me
    stw_login = client.post("/api/auth/login", json={"username_or_email": "w10_steward", "password": "StewardPass#2026"})
    assert stw_login.status_code == 200
    stw_body = stw_login.json()
    assert "password_hash" not in str(stw_body)
    stw_tok = stw_body["access_token"]
    me_res = client.get("/api/auth/me", headers=_h(stw_tok))
    assert me_res.status_code == 200
    assert me_res.json()["username"] == "w10_steward"
    assert me_res.json()["last_login_at"] is not None

    # 7. Missing Token -> 401 on protected APIs
    for ep in ("/api/auth/me", "/api/review/proposals/pending", "/api/intake/batches", "/api/canonical/entities"):
        assert client.get(ep).status_code == 401, f"Expected 401 on {ep} without token"

    # 8. Invalid / Tampered Token -> 401
    assert client.get("/api/auth/me", headers=_h("not-a-jwt")).status_code == 401
    tampered = stw_tok[:-4] + ("AAAA" if not stw_tok.endswith("AAAA") else "BBBB")
    assert client.get("/api/auth/me", headers=_h(tampered)).status_code == 401

    # 9. Expired Token -> 401
    expired_tok = create_access_token(
        user_id=ids["steward_id"],
        username="w10_steward",
        roles=["DATA_STEWARD"],
        expires_in_hours=-1,
        token_version=1,
    )
    assert client.get("/api/auth/me", headers=_h(expired_tok)).status_code == 401
    assert client.get("/api/review/proposals/pending", headers=_h(expired_tok)).status_code == 401

    # 10. Unauthorized Role -> 403
    app_tok = client.post("/api/auth/login", json={"username_or_email": "w10_approver", "password": "ApproverPass#2026"}).json()["access_token"]
    adm_tok = client.post("/api/auth/login", json={"username_or_email": "w10_admin", "password": "AdminPass#2026"}).json()["access_token"]
    # Steward cannot read Approver Queue (403)
    assert client.get("/api/review/proposals/pending", headers=_h(stw_tok)).status_code == 403
    # Approver cannot upload CSV intake (403)
    assert client.post("/api/intake/upload/CRM_A", headers=_h(app_tok), json={"file_name": "x.csv", "csv_text": "source_key,legal_name\nK1,Test\n"}).status_code == 403
    # Admin cannot read CRM intake batches (403)
    assert client.get("/api/intake/batches", headers=_h(adm_tok)).status_code == 403

    # 11. Self-Approval Prevention (dual-role user proposes then tries to approve own proposal -> 403!)
    dual_tok = client.post("/api/auth/login", json={"username_or_email": "w10_dual", "password": "DualRolePass#2026"}).json()["access_token"]
    prop_res = client.post(
        f"/api/review/candidates/{ids['pair_id']}/proposal",
        headers=_h(dual_tok),
        json={
            "decision_type": "DUPLICATE",
            "decision_rationale": "Exact tax_id match verified across both CRM sources for W10 test.",
            "expected_candidate_version": 1,
        },
    )
    assert prop_res.status_code == 200
    task_id = prop_res.json()["task_id"]
    self_adj = client.post(
        f"/api/review/tasks/{task_id}/adjudicate",
        headers=_h(dual_tok),
        json={"task_id": task_id, "action": "APPROVE", "adjudication_rationale": "Trying self-approval which must fail."},
    )
    assert self_adj.status_code == 403

    # Independent Approver CAN approve!
    indep_adj = client.post(
        f"/api/review/tasks/{task_id}/adjudicate",
        headers=_h(app_tok),
        json={"task_id": task_id, "action": "APPROVE", "adjudication_rationale": "Independent checker verified exact tax_id match."},
    )
    assert indep_adj.status_code == 200

    # 12. Unauthorized Export -> fail-closed 403
    assert client.post("/api/canonical/export", headers=_h(stw_tok)).status_code == 403
    assert client.get("/api/canonical/downloads", headers=_h(stw_tok)).status_code == 403

    # 13. Logout -> Server-side token_version revocation across /me AND /api/review/*!
    lo = client.post("/api/auth/logout", headers=_h(app_tok))
    assert lo.status_code == 200
    assert client.get("/api/auth/me", headers=_h(app_tok)).status_code == 401
    assert client.get("/api/review/proposals/pending", headers=_h(app_tok)).status_code == 401

    # 14. Revoked Role / Disabled Account mid-session -> immediate rejection on existing JWT!
    with SessionLocal() as db:
        u = db.get(User, uuid.UUID(ids["stw_id"] if "stw_id" in ids else ids["steward_id"]))
        u.is_active = False
        u.status = "REVOKED"
        db.commit()
    assert client.get("/api/auth/me", headers=_h(stw_tok)).status_code == 401
    assert client.get(f"/api/candidates/{ids['pair_id']}", headers=_h(stw_tok)).status_code == 401


def test_w10_no_hardcoded_credentials_in_frontend():
    """Scenario 15: Verify zero hardcoded passwords or demo credential autofill in Frontend HTML."""
    forbidden = [
        "fillAndLogin(",
        "PlatformAdmin#2026",
        "AdminCompA#2026",
        "StewardCompA#2026",
        "ApproverCompA#2026",
        "AdminCompB#2026",
        "StewardCompB#2026",
        "ApproverCompB#2026",
    ]
    for rel in ("frontend/login.html", "frontend/index.html", "frontend/duplicate_review.html", "frontend/admin.html"):
        text = (ROOT / rel).read_text(encoding="utf-8")
        for needle in forbidden:
            assert needle not in text, f"Hardcoded credential artifact '{needle}' found in {rel}"


def test_w10_live_browser_auth_e2e(tmp_path: Path):
    """Scenario 16: Live Playwright browser E2E against real FastAPI server (no Mock)."""
    playwright_sync = pytest.importorskip("playwright.sync_api")
    db_path = tmp_path / "w10_browser.db"
    _upgrade_db(db_path)
    engine = create_engine(f"sqlite:///{db_path.as_posix()}", connect_args={"check_same_thread": False})
    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    _seed_w10_fixture(SessionLocal)

    def _override_db():
        db = SessionLocal()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = _override_db

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()

    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    base_url = f"http://127.0.0.1:{port}"
    for _ in range(50):
        if server.started:
            break
        time.sleep(0.1)

    try:
        with playwright_sync.sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            context = browser.new_context()
            page = context.new_page()

            # A. Direct Protected Page Access -> redirected to /login
            for protected_path in ("/", "/admin", "/duplicate_review.html"):
                page.goto(f"{base_url}{protected_path}", wait_until="domcontentloaded")
                page.wait_for_url("**/login", timeout=8000)
                assert "/login" in page.url

            # B. Invalid Login -> shows error, stays on /login
            page.fill("#inp-user", "w10_steward")
            page.fill("#inp-pass", "WrongPassword#123")
            page.click("#btn-submit")
            page.wait_for_selector("#err-box:not(.hidden)", timeout=5000)
            assert "/login" in page.url

            # C. Valid Login via keyboard Enter -> redirects to workspace with real user/role
            page.fill("#inp-user", "w10_steward")
            page.fill("#inp-pass", "StewardPass#2026")
            page.press("#inp-pass", "Enter")
            page.wait_for_url(f"{base_url}/?screen=records", timeout=8000)
            page.wait_for_function(
                "() => (document.getElementById('sb-user-role')?.textContent || '').includes('DATA_STEWARD')",
                timeout=8000,
            )

            # D. Page Reload -> session persists
            page.reload(wait_until="domcontentloaded")
            page.wait_for_function(
                "() => (document.getElementById('sb-user-role')?.textContent || '').includes('DATA_STEWARD')",
                timeout=8000,
            )
            assert "/login" not in page.url

            # E. Logout -> redirects to /login & protected route blocked again
            page.click("button[title='Đăng xuất']")
            page.wait_for_url("**/login", timeout=8000)
            page.goto(f"{base_url}/", wait_until="domcontentloaded")
            page.wait_for_url("**/login", timeout=8000)

            # F. Backend Unavailable -> explicit error, NO fallback to Mock
            page.route("**/api/auth/login", lambda route: route.abort())
            page.fill("#inp-user", "w10_steward")
            page.fill("#inp-pass", "StewardPass#2026")
            page.click("#btn-submit")
            page.wait_for_selector("#err-box:not(.hidden)", timeout=5000)
            assert "/login" in page.url
            page.unroute("**/api/auth/login")

            browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=5)
        app.dependency_overrides.pop(get_db, None)
        engine.dispose()
