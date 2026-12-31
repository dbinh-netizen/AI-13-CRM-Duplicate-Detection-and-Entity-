"""KAN-86 browser regression. Run explicitly with Playwright and Chromium.
The backend-only CI does not provision Playwright. The PM checkpoint runner
requires this module to run in full, with no skips.
"""
import json
import os
import secrets
from pathlib import Path
import socket
import subprocess
import sys
import time
from urllib.request import urlopen

import pytest

pw = pytest.importorskip("playwright.sync_api", reason="Browser suite requires Playwright")
ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    db = tmp_path_factory.mktemp("kan86") / "isolated.db"
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    origin = f"http://127.0.0.1:{port}"
    env = dict(os.environ, DATABASE_URL="sqlite:///" + db.as_posix(),
               JWT_SECRET_KEY=secrets.token_hex(32), APP_ENV="integration")
    migrate = ("import os; from alembic.config import Config; from alembic import command; "
               "c=Config('alembic.ini'); c.set_main_option('sqlalchemy.url', "
               "os.environ['DATABASE_URL'].replace('%','%%')); command.upgrade(c,'head')")
    subprocess.run([sys.executable, "-B", "-c", migrate], cwd=ROOT, env=env, check=True)
    proc = subprocess.Popen(
        [sys.executable, "-B", "-m", "uvicorn", "main:app", "--host", "127.0.0.1",
         "--port", str(port), "--log-level", "error"], cwd=ROOT,
        env=env,
    )
    try:
        for _ in range(150):
            assert proc.poll() is None, "FastAPI exited during startup"
            try:
                with urlopen(origin + "/openapi.json", timeout=1) as response:
                    assert response.status == 200
                break
            except OSError:
                time.sleep(0.2)
        else:
            pytest.fail("FastAPI startup timed out")
        yield origin, env["DATABASE_URL"], env["JWT_SECRET_KEY"]
    finally:
        proc.terminate()
        proc.wait(timeout=15)


@pytest.fixture(scope="module")
def browser(server):
    with pw.sync_playwright() as driver:
        instance = driver.chromium.launch(executable_path=os.getenv("CHROME_PATH"),
                                          args=["--disable-gpu"])
        yield instance
        instance.close()


@pytest.fixture
def page(browser, server):
    server = server[0]
    tab = browser.new_page()
    errors = []
    tab.on("pageerror", lambda e: errors.append(str(e)))
    # No CDN or outbound writes. Only explicitly intercepted POSTs may succeed.
    tab.route("**/*", lambda r: r.continue_() if r.request.method == "GET"
              and r.request.url.startswith(server + "/") else r.abort())
    # W10 Protected Route compatibility: satisfy /api/auth/me bootstrap for legacy W08 UI tests
    tab.route(
        "**/api/auth/me",
        lambda r: r.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps({
                "user_id": "00000000-0000-4000-8000-000000000808",
                "username": "w08_fixture",
                "full_name": "W08 Fixture User",
                "tenant_code": "W08_TEST",
                "roles": ["AUDITOR"],
                "permissions": ["RECORD_VIEW"],
                "must_change_password": False,
            }),
        ),
    )
    tab.add_init_script(
        "window.tailwind={};"
        "if (!localStorage.getItem('ai13-w06-bearer-token')) "
        "localStorage.setItem('ai13-w06-bearer-token', 'w08.bootstrap.fixture');"
    )
    tab.goto(server + "/")
    try:
        yield tab
    finally:
        tab.close()
        assert not errors


def live(page, **overrides):
    page.evaluate("""async opts => {
      isLiveApiMode = true;
      const claims = {sub:'checker', roles:['APPROVER'], exp:Date.now()/1000+600, ...opts.claims};
      localStorage.setItem(APPROVER_TOKEN_KEY, 'test.'+btoa(JSON.stringify(claims))+'.fixture');
      APPROVER_QUEUE = [normalizeApproverItem({
        task_id:'T', task_code:'TASK', proposal_id:'P', decision_type:'DISTINCT',
        proposer_id:'maker', proposer_username:'maker', can_current_user_approve:true,
        is_evidence_stale:false, ...opts.item
      })];
      await openApproverModal('T');
    }""", overrides)


def mock(page, index=0):
    page.evaluate("""async i => {
        isLiveApiMode=false;
        await loadApproverQueue();
        await openApproverModal(APPROVER_QUEUE[i].task_id);
    }""", index)


def submit(page, action="APPROVE"):
    page.evaluate("""async action => {
        document.querySelector('input[value="'+action+'"][name="adj_action"]').click();
        document.querySelector('#adj-notes').value='reviewed';
        if(action==='REJECT') document.querySelector('#adj-reject-reason').value='conflict';
        await submitAdjudication();
    }""", action)
    assert not page.evaluate("document.querySelector('#adj-confirm-box').classList.contains('hidden')")


def test_unauthenticated_real_api(page):
    state = page.evaluate("""async()=>{
        localStorage.removeItem(APPROVER_TOKEN_KEY);
        isLiveApiMode=true; await loadApproverQueue();
        return [approverState,APPROVER_QUEUE.length,isLiveApiMode,
                document.querySelector('#approver-unauth-msg').textContent]}""")
    assert state[:3] == ["UNAUTHORIZED", 0, True]
    assert "401" in state[3]


def test_mock_preview_and_reason(page):
    mock(page)
    assert page.evaluate("APPROVER_QUEUE.map(x=>x.proposal_category)") == ["SPLIT","UNLINK","CORRECTION"]
    text = page.locator("#w08-before-after-panel").text_content()
    assert "PREVIEW" in text and "MUST_NOT_MERGE" in text
    page.evaluate("""async()=>{document.querySelector('#adj-radio-reject').click();
        document.querySelector('#adj-reject-reason').value='old';
        document.querySelector('#adj-radio-approve').click(); await submitAdjudication()}""")
    assert "decision_reason" in page.locator("#approver-modal-feedback").text_content()
    submit(page)
    page.evaluate("confirmAndSendAdjudication()")
    assert "MOCK_PREVIEW" in page.evaluate("APPROVER_HISTORY[0].status")


def test_stale(page):
    mock(page, 2)
    assert page.locator("#adj-radio-approve").is_disabled()
    live(page, item={"is_membership_stale": True})
    assert page.locator("#adj-radio-approve").is_disabled()
    live(page, item={"is_evidence_stale": True})
    assert page.locator("#adj-radio-approve").is_disabled()


def test_roles_and_independence(page):
    for claims in ({"roles":[]},{"roles":["DATA_STEWARD"]},{"roles":["ADMINISTRATOR"]},
                   {"sub":"maker"},{"sub":None},{"exp":1}):
        live(page, claims=claims)
        assert page.locator("#btn-submit-adjudication").is_disabled()
    for flag in (False, None):
        live(page, item={"can_current_user_approve":flag})
        assert page.locator("#adj-radio-approve").is_disabled()
    live(page, claims={"roles":["ADMINISTRATOR","APPROVER"]})
    assert page.locator("#adj-radio-approve").is_enabled()


def test_correction_never_posts_to_w06(page):
    calls = []
    page.route("**/adjudicate", lambda r: (calls.append(r.request.url), r.abort()))
    for kind in ("SPLIT","UNLINK","CORRECTION","HOLD","SUPERSEDE"):
        live(page, item={"decision_type":kind})
        assert page.locator("#btn-submit-adjudication").is_disabled()
        page.evaluate("confirmAndSendAdjudication()")
    assert not calls


def test_metadata_only(page):
    data = page.evaluate("""()=>{
        isLiveApiMode=true;
        const rows=buildCanonicalMembershipHistoryRows({metadata_only:true,id:'C',
          review_decisions:[{decision_id:'D',adjudication_notes:'secret'}],
          memberships:[{status:'HELD',created_at:'2026-01-01',decision_reason:'secret',
            review_decision_id:'D',pinned_version:{version_number:2}},
            {status:'USABLE',is_active_link:true},{status:'SUPERSEDED',valid_to:'2026-01-02'}]});
        const root=document.createElement('div');root.innerHTML=renderCanonicalHistoryTable(rows);
        return [rows,root.querySelectorAll('thead th').length,root.textContent]
    }""")
    rows, count, text = data
    assert count == 9 and "secret" not in text
    assert rows[0]["valid_to"] == "Tạm giữ" and rows[0]["decision_time"] == "—"
    assert rows[0]["record_version"] == "v2" and rows[0]["canonical_id"] == "C"
    assert rows[1]["valid_to"] == "Đang hiệu lực" and rows[2]["valid_to"] == "2026-01-02"


def test_edit_invalidates_confirmation(page):
    live(page)
    calls = []
    page.route("**/adjudicate", lambda r: (calls.append(r.request.url), r.abort()))
    submit(page)
    page.evaluate("document.querySelector('#adj-notes').value='changed'")
    page.evaluate("confirmAndSendAdjudication()")
    assert not calls
    submit(page)
    page.locator("#adj-notes").fill("new reason")
    assert page.evaluate("document.querySelector('#adj-confirm-box').classList.contains('hidden')")


def result(action="APPROVE"):
    return dict(task_id="T", task_code="TASK", action_taken=action, decision_type="DISTINCT",
                proposed_by="maker", approved_by="checker", adjudicated_at="2026-12-18T12:00:00Z",
                status={"APPROVE":"APPROVED","REJECT":"REJECTED","DEFER":"DEFERRED",
                        "REQUEST_MORE_EVIDENCE":"ESCALATED"}[action],
                decision_id="D" if action in ("APPROVE","REJECT") else None,
                is_active=False, identity_link_activated=False)


@pytest.mark.parametrize("action", ["APPROVE","REJECT","DEFER","REQUEST_MORE_EVIDENCE"])
def test_live_w06_response_contract(page, action):
    live(page)
    calls = []

    def respond(route):
        calls.append(route.request.post_data_json)
        route.fulfill(json=result(action))

    page.route("**/adjudicate", respond)
    submit(page, action)
    assert not calls
    page.evaluate("confirmAndSendAdjudication()")
    assert len(calls) == 1 and calls[0]["expected_proposal_id"] == "P"
    assert calls[0]["action"] == action
    assert page.evaluate("APPROVER_HISTORY[0].status") == result(action)["status"]


def test_invalid_response_and_conflict(page):
    live(page)
    cases = [(409, {"detail":"STALE_MEMBERSHIP"}), (200, {})]
    cases += [(200, dict(result(), **bad)) for bad in (
        {"task_id":"other"}, {"status":"REJECTED"}, {"decision_id":None},
        {"action_taken":"REJECT"}, {"is_active":True}, {"identity_link_activated":True},
    )]
    for status, body in cases:
        page.route("**/adjudicate", lambda r: r.fulfill(status=status, json=body))
        submit(page)
        page.evaluate("confirmAndSendAdjudication()")
        assert page.evaluate("APPROVER_HISTORY.length") == 0
        assert not page.evaluate("document.querySelector('#approver-modal').classList.contains('hidden')")
        message = page.locator("#approver-modal-feedback").text_content()
        assert ("409" if status == 409 else "Không xác minh") in message
        page.unroute("**/adjudicate")


def test_real_w06_proposal_and_independent_approval(page, server, monkeypatch):
    """Use actual HTTP and migrated SQLite, with two synthetic users and no response stubs."""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    from backend.models import User, UserRole, Role, ReviewDecision
    from backend.review import security
    from test_w06_review_approval_api import _create_pair_fixture, _headers, _assert_no_identity_activation

    origin, database, key = server
    monkeypatch.setattr(security, "JWT_SECRET_KEY", key)
    engine = create_engine(database)
    try:
        with Session(engine) as db:
            headers = {}
            for role in ("DATA_STEWARD", "APPROVER"):
                user = User(username=role, email=role+"@example.test", full_name=role,
                            password_hash="disabled", status="ACTIVE", is_active=True)
                db.add(user)
                db.flush()
                role_id = db.query(Role).filter_by(role_code=role).one().id
                db.add(UserRole(user_id=user.id, role_id=role_id))
                headers[role] = _headers(user, [role])
            pair = _create_pair_fixture(db, code_suffix="KAN86", with_task=False)
            pair_id, evidence = pair["pair"].id, pair["evidence"].id

        response = page.request.post(origin + f"/api/review/candidates/{pair_id}/proposal",
                                     headers=headers["DATA_STEWARD"],
                                     data={"decision_type":"DUPLICATE",
                                           "decision_rationale":"Independent review fixture",
                                           "evidence_refs":[str(evidence)]})
        assert response.status == 200
        task = response.json()["task_id"]
        page.evaluate("""async ([token,task])=>{
            isLiveApiMode=true;
            localStorage.setItem(APPROVER_TOKEN_KEY,token);
            await loadApproverQueue();
            await openApproverModal(task);
        }""", [headers["APPROVER"]["Authorization"].split()[1], task])
        submit(page)
        page.route(origin + f"/api/review/tasks/{task}/adjudicate", lambda r: r.continue_())
        page.evaluate("confirmAndSendAdjudication()")
        assert page.evaluate("APPROVER_HISTORY[0]?.status") == "APPROVED"
        with Session(engine) as db:
            decision = db.query(ReviewDecision).filter_by(status="APPROVED").one()
            assert str(decision.review_task_id) == task
            assert decision.proposed_by != decision.approved_by and not decision.is_active
            _assert_no_identity_activation(db)
    finally:
        engine.dispose()


def test_live_lost_blocker_shows_reason_and_never_posts_proposal(page, server, monkeypatch):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    from backend.models import Role, User, UserRole
    from backend.review import security
    from backend.review.pair_protection import HOLD_LOST_BLOCKER, PAIR_LOST_BLOCKER
    from test_w06_review_approval_api import _create_pair_fixture, _headers

    origin, database, key = server
    monkeypatch.setattr(security, "JWT_SECRET_KEY", key)
    engine = create_engine(database)
    try:
        with Session(engine) as db:
            steward = User(username="lost_blocker_steward", email="lost_blocker@example.test",
                           full_name="Lost Blocker Steward", password_hash="disabled",
                           status="ACTIVE", is_active=True)
            db.add(steward)
            db.flush()
            role = db.query(Role).filter_by(role_code="DATA_STEWARD").one()
            db.add(UserRole(user_id=steward.id, role_id=role.id))
            token = _headers(steward, ["DATA_STEWARD"])["Authorization"].split()[1]
            held = _create_pair_fixture(db, code_suffix="KAN86-LOST", with_task=False)["pair"]
            held.proposed_category = HOLD_LOST_BLOCKER
            held_id = str(held.id)
            eligible = _create_pair_fixture(db, code_suffix="KAN86-ELIGIBLE", with_task=False)["pair"]
            eligible_id = str(eligible.id)
            db.commit()

        proposal_posts = []

        def record_proposal(route):
            if route.request.method == "POST":
                proposal_posts.append(route.request.url)
            route.abort()

        page.route("**/api/review/candidates/*/proposal", record_proposal)
        page.evaluate("(token) => localStorage.setItem('ai13-w06-bearer-token', token)", token)
        page.goto(origin + f"/duplicate_review.html?mode=live&id={held_id}")
        reason = page.locator("#proposal-hold-reason")
        submit_button = page.locator('#proposal-form button[type="submit"]')
        pw.expect(reason).to_have_text(PAIR_LOST_BLOCKER)
        pw.expect(reason).to_be_visible()
        pw.expect(submit_button).to_be_disabled()

        page.locator('input[name="decision_category"][value="insufficient"]').check()
        page.locator("#field-reason").fill("Reviewed the newly held assessment.")
        page.locator("#proposal-form").dispatch_event("submit")
        pw.expect(page.locator("#form-error")).to_have_text(PAIR_LOST_BLOCKER)
        assert proposal_posts == []

        page.goto(origin + f"/duplicate_review.html?mode=live&id={eligible_id}")
        pw.expect(page.locator("#pair-heading")).to_contain_text(eligible_id)
        pw.expect(reason).to_have_text("")
        pw.expect(submit_button).to_be_enabled()
        assert proposal_posts == []
    finally:
        engine.dispose()
