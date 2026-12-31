"""W09 Frontend Browser Regression & Security Tests (KAN-94).

Covers Success Paths, Failure Paths (401/403/404/409), and Security Scenarios
(no Mock fallback, no Live/Mock mixing, no Mock CSV export, HELD/STALE exclusion,
metadata_only PII protection, and no CRM writeback).
"""

from __future__ import annotations

import json
import os
import socket
import threading
import time
import uuid
from pathlib import Path

import pytest
import uvicorn

sync_playwright = pytest.importorskip("playwright.sync_api").sync_playwright

from backend.review.security import create_access_token
from main import app


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _detect_browser_executable() -> str | None:
    env_path = os.getenv("CHROME_PATH")
    if env_path and Path(env_path).exists():
        return env_path
    candidates = [
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        "/usr/bin/google-chrome",
        "/usr/bin/chromium",
        "/usr/bin/chromium-browser",
    ]
    for path in candidates:
        if Path(path).exists():
            return path
    return None


@pytest.fixture(scope="module")
def live_server_url():
    port = _find_free_port()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    deadline = time.time() + 15
    while not server.started and time.time() < deadline:
        time.sleep(0.1)
    assert server.started, "Uvicorn test server failed to start within 15s"

    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    thread.join(timeout=5)


@pytest.fixture(scope="module")
def browser():
    exec_path = _detect_browser_executable()
    with sync_playwright() as p:
        launch_kwargs = {"headless": True, "args": ["--disable-gpu"]}
        if exec_path:
            launch_kwargs["executable_path"] = exec_path
        b = p.chromium.launch(**launch_kwargs)
        yield b
        b.close()


def _make_jwt(username: str, roles: list[str], perms: list[str]) -> str:
    return create_access_token(
        user_id=str(uuid.uuid5(uuid.NAMESPACE_DNS, f"{username}.songnhat.crm")),
        username=username,
        roles=roles,
        permissions=perms,
    )


def _open_canonical_screen(browser, url: str, jwt_token: str | None = None):
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    page = context.new_page()
    # W10 Protected Route compatibility: allow index.html bootstrap to stay on workspace
    page.route(
        "**/api/auth/me",
        lambda r: r.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps({
                "user_id": "00000000-0000-4000-8000-000000000909",
                "username": "w09_fixture",
                "full_name": "W09 Fixture User",
                "tenant_code": "W09_TEST",
                "roles": ["DATA_STEWARD", "APPROVER"],
                "permissions": ["RECORD_VIEW", "TASK_REVIEW", "DECISION_PROPOSE", "DECISION_APPROVE"],
                "must_change_password": False,
            }),
        ),
    )
    boot_tok = jwt_token or "w09.bootstrap.fixture"
    page.add_init_script(f"localStorage.setItem('ai13-w06-bearer-token', {json.dumps(boot_tok)});")
    page.goto(url, wait_until="domcontentloaded")
    page.wait_for_function("() => typeof switchScreen === 'function'", timeout=10000)
    if jwt_token:
        page.evaluate("(tok) => localStorage.setItem('ai13-w06-bearer-token', tok)", jwt_token)
    else:
        page.evaluate("() => localStorage.removeItem('ai13-w06-bearer-token')")
    page.evaluate("() => { isLiveApiMode = true; switchScreen('canonical'); }")
    page.wait_for_selector("#w09-lookup-box", timeout=10000)
    return context, page


def test_w09_success_lookup_by_code_provenance_and_redirect_info(browser, live_server_url):
    """SUCCESS PATH: Lookup by canonical_code fetches detail + provenance and displays redirect/retirement."""
    jwt_tok = _make_jwt("approver_01", ["APPROVER"], ["RECORD_VIEW", "TASK_REVIEW"])
    context, page = _open_canonical_screen(browser, live_server_url, jwt_tok)
    can_id = "00000000-0000-4000-8000-000000000901"

    try:
        page.route(
            "**/api/canonical/entities/by-code/CAN-ACC-RETIRED-901",
            lambda r: r.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({
                    "contract_status": "PROPOSED_W07",
                    "metadata_only": True,
                    "id": can_id,
                    "canonical_code": "CAN-ACC-RETIRED-901",
                    "entity_type": "ACCOUNT",
                    "status": "RETIRED",
                    "created_at": "2026-12-01T00:00:00Z",
                    "updated_at": "2026-12-20T00:00:00Z",
                    "retired_at": "2026-12-20T00:00:00Z",
                    "retirement_reason": "Merged into surviving canonical entity after W08 approval",
                    "redirect_info": {
                        "has_redirect": True,
                        "redirect_to_canonical_id": "00000000-0000-4000-8000-000000000999",
                        "target_canonical_code": "CAN-ACC-ACTIVE-999",
                        "target_status": "ACTIVE",
                        "target_accessible": True,
                        "auto_followed": False,
                    },
                    "membership_summary": {"active_membership_count": 0, "total_membership_count": 1, "status_counts": {"SUPERSEDED": 1}},
                    "memberships": [{
                        "membership_id": "mem-901",
                        "canonical_entity_id": can_id,
                        "canonical_code": "CAN-ACC-RETIRED-901",
                        "canonical_status": "RETIRED",
                        "source_record_id": "src-uuid-901",
                        "source_system_code": "CRM_A",
                        "source_key": "ACC-901",
                        "entity_type": "ACCOUNT",
                        "status": "SUPERSEDED",
                        "is_active_link": False,
                        "valid_from": "2026-12-01T00:00:00Z",
                        "valid_to": "2026-12-20T00:00:00Z",
                        "pinned_source_record_version_id": "ver-uuid-901-v1",
                        "pinned_version": {"version_number": 1},
                        "has_stale_source_since_activation": False,
                        "review_decision_id": "dec-901",
                        "created_at": "2026-12-01T00:00:00Z",
                    }],
                    "review_decisions": [],
                    "consistency_warnings": [],
                }),
            ),
        )
        page.route(
            f"**/api/canonical/entities/{can_id}/provenance*",
            lambda r: r.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({
                    "contract_status": "PROPOSED_W07",
                    "metadata_only": True,
                    "canonical_entity_id": can_id,
                    "canonical_code": "CAN-ACC-RETIRED-901",
                    "entity_type": "ACCOUNT",
                    "status": "RETIRED",
                    "total_fields": 1,
                    "limit": 50,
                    "offset": 0,
                    "field_provenance": [{
                        "canonical_field_id": "cf-1",
                        "field_name": "legal_name",
                        "precedence_rule": "CRM_A_PRIORITY",
                        "is_current": False,
                        "valid_from": "2026-12-01T00:00:00Z",
                        "valid_to": "2026-12-20T00:00:00Z",
                        "review_decision_id": "dec-901",
                        "field_value_redacted": True,
                        "competing_values_redacted": True,
                        "has_competing_values": False,
                        "created_at": "2026-12-01T00:00:00Z",
                        "provenance_sources": [{
                            "provenance_id": "prov-1",
                            "source_record_id": "src-uuid-901",
                            "source_system_code": "CRM_A",
                            "source_key": "ACC-901",
                            "source_record_version_id": "ver-uuid-901-v1",
                            "version_number": 1,
                            "source_field_name": "company_name",
                            "provenance_type": "DIRECT_SOURCE",
                            "created_at": "2026-12-01T00:00:00Z",
                        }],
                    }],
                }),
            ),
        )

        page.fill("#canonical-lookup-id", "CAN-ACC-RETIRED-901")
        page.click("#btn-run-canonical-lookup")
        page.wait_for_selector("#w09-redirect-retirement-banner", timeout=10000)

        card_text = page.locator("#w09-lookup-result-card").inner_text()
        assert "CAN-ACC-ACTIVE-999" in card_text
        assert "auto_followed = false" in card_text
        assert "Merged into surviving canonical entity" in card_text
        assert "legal_name" in card_text
        assert "CRM_A_PRIORITY" in card_text
        assert "metadata_only=true" in card_text
        # Retired/Superseded must have 0 current usable crosswalk rows
        assert page.locator("#w09-crosswalk-current-count").inner_text() == "0 dòng"
        assert page.locator("#w09-crosswalk-history-count").inner_text() == "1 dòng"
    finally:
        context.close()


def test_w09_success_source_tuple_lookup_temporal_crosswalk_and_as_of(browser, live_server_url):
    """SUCCESS PATH: Tuple lookup separates Current Usable vs Historical/HELD/STALE and supports as_of filter."""
    jwt_tok = _make_jwt("approver_01", ["APPROVER"], ["RECORD_VIEW"])
    context, page = _open_canonical_screen(browser, live_server_url, jwt_tok)

    try:
        page.route(
            "**/api/canonical/mappings*",
            lambda r: r.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({
                    "contract_status": "PROPOSED_W07",
                    "metadata_only": True,
                    "lookup_mode": "BY_SOURCE_TUPLE",
                    "mapping_status": "ACTIVE_MAPPED",
                    "include_historical": True,
                    "source_record": {
                        "source_record_id": "src-uuid-100",
                        "source_system_code": "CRM_A",
                        "entity_type": "ACCOUNT",
                        "source_key": "ACC-100",
                        "eligibility_status": "ELIGIBLE",
                        "status": "ACTIVE",
                        "latest_version": {"version_number": 2},
                    },
                    "active_canonical_entity": {
                        "canonical_entity_id": "00000000-0000-4000-8000-000000000100",
                        "canonical_code": "CAN-ACC-100",
                        "entity_type": "ACCOUNT",
                        "status": "ACTIVE",
                        "membership_id": "mem-cur-100",
                        "valid_from": "2026-12-15T00:00:00Z",
                    },
                    "total_links": 4,
                    "entity_links": [
                        {
                            "membership_id": "mem-cur-100",
                            "canonical_entity_id": "00000000-0000-4000-8000-000000000100",
                            "canonical_code": "CAN-ACC-100",
                            "canonical_status": "ACTIVE",
                            "source_record_id": "src-uuid-100",
                            "source_system_code": "CRM_A",
                            "source_key": "ACC-100",
                            "entity_type": "ACCOUNT",
                            "status": "USABLE",
                            "is_active_link": True,
                            "valid_from": "2026-12-15T00:00:00Z",
                            "valid_to": None,
                            "pinned_source_record_version_id": "ver-100-v2",
                            "pinned_version": {"version_number": 2},
                            "has_stale_source_since_activation": False,
                            "review_decision_id": "dec-cur-100",
                        },
                        {
                            "membership_id": "mem-old-100",
                            "canonical_entity_id": "00000000-0000-4000-8000-000000000099",
                            "canonical_code": "CAN-ACC-099",
                            "canonical_status": "SPLIT",
                            "source_record_id": "src-uuid-100",
                            "source_system_code": "CRM_A",
                            "source_key": "ACC-100",
                            "entity_type": "ACCOUNT",
                            "status": "SUPERSEDED",
                            "is_active_link": False,
                            "valid_from": "2026-12-01T00:00:00Z",
                            "valid_to": "2026-12-15T00:00:00Z",
                            "pinned_source_record_version_id": "ver-100-v1",
                            "pinned_version": {"version_number": 1},
                            "has_stale_source_since_activation": False,
                            "review_decision_id": "dec-old-099",
                        },
                        {
                            "membership_id": "mem-held-100",
                            "canonical_entity_id": "00000000-0000-4000-8000-000000000098",
                            "canonical_code": "CAN-ACC-HELD",
                            "canonical_status": "ACTIVE",
                            "source_record_id": "src-uuid-100",
                            "source_system_code": "CRM_A",
                            "source_key": "ACC-100",
                            "entity_type": "ACCOUNT",
                            "status": "HELD",
                            "is_active_link": False,
                            "valid_from": "2026-12-10T00:00:00Z",
                            "valid_to": None,
                            "pinned_source_record_version_id": "ver-100-v1",
                            "pinned_version": {"version_number": 1},
                            "has_stale_source_since_activation": False,
                            "review_decision_id": "dec-held-098",
                        },
                        {
                            "membership_id": "mem-ret-100",
                            "canonical_entity_id": "00000000-0000-4000-8000-000000000097",
                            "canonical_code": "CAN-ACC-RET",
                            "canonical_status": "ACTIVE",
                            "source_record_id": "src-uuid-100",
                            "source_system_code": "CRM_A",
                            "source_key": "ACC-100",
                            "entity_type": "ACCOUNT",
                            "status": "RETRACTED",
                            "is_active_link": False,
                            "valid_from": "2026-12-05T00:00:00Z",
                            "valid_to": "2026-12-06T00:00:00Z",
                            "pinned_source_record_version_id": "ver-100-v1",
                            "pinned_version": {"version_number": 1},
                            "has_stale_source_since_activation": False,
                            "review_decision_id": "dec-ret-097",
                        },
                    ],
                    "consistency_warnings": [],
                }),
            ),
        )
        page.route("**/api/canonical/entities/00000000-0000-4000-8000-000000000100*", lambda r: r.fulfill(status=404, body="{}"))

        page.select_option("#canonical-lookup-system", "CRM_A")
        page.select_option("#canonical-lookup-entity-type", "ACCOUNT")
        page.fill("#canonical-lookup-key", "ACC-100")
        page.click("#btn-run-canonical-lookup")
        page.wait_for_selector("#w09-crosswalk-current-table", timeout=10000)

        assert page.locator("#w09-crosswalk-current-count").inner_text() == "1 dòng"
        assert page.locator("#w09-crosswalk-history-count").inner_text() == "3 dòng"

        cur_text = page.locator("#w09-crosswalk-current-table").inner_text()
        hist_text = page.locator("#w09-crosswalk-history-table").inner_text()
        assert "CAN-ACC-100" in cur_text and "ver-100-v2" in cur_text and "dec-cur-100" in cur_text
        assert "CAN-ACC-HELD" not in cur_text and "CAN-ACC-099" not in cur_text and "CAN-ACC-RET" not in cur_text
        assert "CAN-ACC-HELD" in hist_text and "SUPERSEDED" in hist_text and "RETRACTED" in hist_text

        # Test temporal as_of filter on 2026-12-12 -> only CAN-ACC-099 valid, HELD still excluded per Annex C
        page.fill("#w09-crosswalk-as-of", "2026-12-12T12:00")
        page.click("#btn-w09-as-of-apply")
        as_of_cur = page.locator("#w09-crosswalk-current-table").inner_text()
        assert "CAN-ACC-099" in as_of_cur
        assert "CAN-ACC-HELD" not in as_of_cur
    finally:
        context.close()


def test_w09_success_versioned_export_manifest_and_superseded_warning(browser, live_server_url):
    """SUCCESS PATH: Export Manifest renders all 7 required fields and warns on SUPERSEDED exports."""
    jwt_tok = _make_jwt("approver_01", ["APPROVER"], ["RECORD_VIEW", "EXPORT_CROSSWALK"])
    context, page = _open_canonical_screen(browser, live_server_url, jwt_tok)

    try:
        page.route(
            "**/api/canonical/downloads*",
            lambda r: r.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({
                    "manifests": [
                        {
                            "export_id": "EXP-W09-002",
                            "creation_time": "2026-12-26T10:00:00Z",
                            "extraction_time": "2026-12-26T09:59:30Z",
                            "mapping_versions": ["v4", "v5"],
                            "permitted_audience": "INTERNAL_SALES",
                            "source_coverage": ["CRM_A", "CRM_B"],
                            "unresolved_count": 3,
                            "export_status": "READY",
                            "is_superseded": False,
                            "superseded_status": "ACTIVE",
                            "download_url": "/api/canonical/download/account-crosswalk",
                        },
                        {
                            "export_id": "EXP-W09-001",
                            "creation_time": "2026-12-20T08:00:00Z",
                            "extraction_time": "2026-12-20T07:59:00Z",
                            "mapping_versions": ["v3"],
                            "permitted_audience": "INTERNAL_SALES",
                            "source_coverage": ["CRM_A"],
                            "unresolved_count": 5,
                            "export_status": "SUPERSEDED",
                            "is_superseded": True,
                            "superseded_reason": "W08 SPLIT correction invalidated prior mapping",
                            "download_url": "/api/canonical/download/account-crosswalk",
                        },
                    ]
                }),
            ),
        )

        page.click("#btn-w09-load-exports")
        page.wait_for_selector('[data-export-id="EXP-W09-002"]', timeout=10000)

        assert page.locator("#w09-export-superseded-warning").is_visible()
        warn_txt = page.locator("#w09-export-superseded-warning").inner_text()
        assert "SUPERSEDED" in warn_txt

        manifest_txt = page.locator("#w09-export-manifest-container").inner_text()
        for expected in [
            "EXP-W09-002",
            "2026-12-26T10:00:00Z",
            "2026-12-26T09:59:30Z",
            "v4, v5",
            "INTERNAL_SALES",
            "CRM_A, CRM_B",
            "Unresolved (permitted): 3",
            "W08 SPLIT correction invalidated prior mapping",
        ]:
            assert expected in manifest_txt
    finally:
        context.close()


def test_w09_failure_real_live_api_export_403_and_lookup_401_no_mock_fallback(browser, live_server_url):
    """FAILURE PATH (REAL API): Unauthenticated lookup gets real 401; Export gets real 403 fail-closed."""
    context, page = _open_canonical_screen(browser, live_server_url, jwt_token=None)
    try:
        # 1. Real FastAPI Lookup without JWT -> 401
        page.fill("#canonical-lookup-id", "CAN-ACC-REAL-401")
        page.click("#btn-run-canonical-lookup")
        page.wait_for_selector('[data-w09-http-error="401"]', timeout=10000)
        assert "401" in page.locator("#canonical-lookup-result").inner_text()
        assert "[MOCK]" not in page.locator("#canonical-lookup-result").inner_text()

        # 2. Real FastAPI Export -> 403 EXPORT_GOVERNANCE_UNAVAILABLE
        page.click("#btn-w09-request-export")
        page.wait_for_selector('#w09-export-feedback [data-w09-http-error="403"]', timeout=10000)
        fb_txt = page.locator("#w09-export-feedback").inner_text()
        assert "403" in fb_txt
        assert "không tự fallback sang Mock" in fb_txt
    finally:
        context.close()


def test_w09_failure_lookup_404_and_409_conflict_handling(browser, live_server_url):
    """FAILURE PATH: Lookup surfaces HTTP 404 Not Found and HTTP 409 Conflict cleanly."""
    jwt_tok = _make_jwt("approver_01", ["APPROVER"], ["RECORD_VIEW"])
    context, page = _open_canonical_screen(browser, live_server_url, jwt_tok)
    try:
        page.route(
            "**/api/canonical/entities/by-code/CAN-MISSING-404",
            lambda r: r.fulfill(
                status=404,
                content_type="application/json",
                body=json.dumps({"detail": {"code": "ENTITY_NOT_FOUND", "message": "Canonical entity not found"}}),
            ),
        )
        page.fill("#canonical-lookup-id", "CAN-MISSING-404")
        page.click("#btn-run-canonical-lookup")
        page.wait_for_selector('[data-w09-http-error="404"]', timeout=10000)
        assert "ENTITY_NOT_FOUND" in page.locator("#canonical-lookup-result").inner_text()

        page.route(
            "**/api/canonical/mappings*",
            lambda r: r.fulfill(
                status=409,
                content_type="application/json",
                body=json.dumps({"detail": {"code": "MULTIPLE_ACTIVE_MEMBERSHIPS", "message": "Pre-0014 multi-active conflict"}}),
            ),
        )
        page.fill("#canonical-lookup-id", "")
        page.select_option("#canonical-lookup-system", "CRM_A")
        page.select_option("#canonical-lookup-entity-type", "ACCOUNT")
        page.fill("#canonical-lookup-key", "ACC-CONFLICT")
        page.click("#btn-run-canonical-lookup")
        page.wait_for_selector('[data-w09-http-error="409"]', timeout=10000)
        assert "MULTIPLE_ACTIVE_MEMBERSHIPS" in page.locator("#canonical-lookup-result").inner_text()
    finally:
        context.close()


def test_w09_security_mock_blocks_export_and_never_mixes_live_and_mock(browser, live_server_url):
    """SECURITY: Mock mode disables Export completely; toggling Live <-> Mock wipes stale results."""
    jwt_tok = _make_jwt("approver_01", ["APPROVER"], ["RECORD_VIEW"])
    context, page = _open_canonical_screen(browser, live_server_url, jwt_tok)
    try:
        page.evaluate("() => { isLiveApiMode = false; loadCanonicalEntities(true); }")
        page.wait_for_selector("#w09-export-mock-lock:not(.hidden)", timeout=10000)
        assert page.locator("#btn-w09-request-export").is_disabled()
        assert page.locator("#btn-w09-load-exports").is_disabled()

        # Perform Mock lookup, then switch back to Live -> must wipe Mock lookup/crosswalk output
        page.fill("#canonical-lookup-id", "CAN-ACC-W07-001")
        page.click("#btn-run-canonical-lookup")
        page.wait_for_selector("#canonical-lookup-result:not(.hidden)", timeout=5000)
        assert "[MOCK]" in page.locator("#canonical-lookup-result").inner_text()

        page.evaluate("() => { isLiveApiMode = true; updateCanonicalCapabilityUI(); }")
        assert page.locator("#canonical-lookup-result").is_hidden()
        assert "[MOCK]" not in page.locator("#w09-crosswalk-current").inner_text()
    finally:
        context.close()


def test_w09_security_held_and_stale_never_treated_as_current_usable_identity(browser, live_server_url):
    """SECURITY: Membership that is HELD or has_stale_source_since_activation=true never appears in Current Usable Crosswalk."""
    jwt_tok = _make_jwt("approver_01", ["APPROVER"], ["RECORD_VIEW"])
    context, page = _open_canonical_screen(browser, live_server_url, jwt_tok)
    try:
        page.route(
            "**/api/canonical/mappings*",
            lambda r: r.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({
                    "contract_status": "PROPOSED_W07",
                    "metadata_only": True,
                    "lookup_mode": "BY_SOURCE_TUPLE",
                    "mapping_status": "ACTIVE_MAPPED",
                    "include_historical": True,
                    "source_record": {
                        "source_record_id": "src-stale-1",
                        "source_system_code": "CRM_B",
                        "entity_type": "CONTACT",
                        "source_key": "CON-STALE",
                        "eligibility_status": "ELIGIBLE",
                        "status": "ACTIVE",
                        "latest_version": {"version_number": 3},
                    },
                    "active_canonical_entity": {
                        "canonical_entity_id": "00000000-0000-4000-8000-000000000555",
                        "canonical_code": "CAN-CON-555",
                        "entity_type": "CONTACT",
                        "status": "ACTIVE",
                        "membership_id": "mem-stale-1",
                        "valid_from": "2026-12-01T00:00:00Z",
                    },
                    "total_links": 2,
                    "entity_links": [
                        {
                            "membership_id": "mem-stale-1",
                            "canonical_entity_id": "00000000-0000-4000-8000-000000000555",
                            "canonical_code": "CAN-CON-555",
                            "canonical_status": "ACTIVE",
                            "source_record_id": "src-stale-1",
                            "source_system_code": "CRM_B",
                            "source_key": "CON-STALE",
                            "entity_type": "CONTACT",
                            "status": "USABLE",
                            "is_active_link": True,
                            "valid_from": "2026-12-01T00:00:00Z",
                            "valid_to": None,
                            "pinned_version": {"version_number": 2},
                            "latest_version": {"version_number": 3},
                            "has_stale_source_since_activation": True,
                            "review_decision_id": "dec-555",
                        },
                        {
                            "membership_id": "mem-held-2",
                            "canonical_entity_id": "00000000-0000-4000-8000-000000000556",
                            "canonical_code": "CAN-CON-HELD",
                            "canonical_status": "ACTIVE",
                            "source_record_id": "src-stale-1",
                            "source_system_code": "CRM_B",
                            "source_key": "CON-STALE",
                            "entity_type": "CONTACT",
                            "status": "HELD",
                            "is_active_link": False,
                            "valid_from": "2026-12-05T00:00:00Z",
                            "valid_to": None,
                            "pinned_version": {"version_number": 2},
                            "has_stale_source_since_activation": False,
                            "review_decision_id": "dec-556",
                        },
                    ],
                }),
            ),
        )
        page.route("**/api/canonical/entities/00000000-0000-4000-8000-000000000555*", lambda r: r.fulfill(status=404, body="{}"))

        page.select_option("#canonical-lookup-system", "CRM_B")
        page.select_option("#canonical-lookup-entity-type", "CONTACT")
        page.fill("#canonical-lookup-key", "CON-STALE")
        page.click("#btn-run-canonical-lookup")
        page.wait_for_selector("#w09-lookup-result-card", timeout=10000)

        assert "Không có identity hiện tại khả dụng" in page.locator("#w09-lookup-result-card").inner_text()
        assert page.locator("#w09-crosswalk-current-count").inner_text() == "0 dòng"
        assert page.locator("#w09-crosswalk-history-count").inner_text() == "2 dòng"
    finally:
        context.close()


def test_w09_security_restricted_scope_403_and_no_crm_writeback(browser, live_server_url):
    """SECURITY: Restricted access_label 403 leaks no data; UI exposes zero CRM Writeback controls."""
    jwt_tok = _make_jwt("sales_viewer", ["DATA_STEWARD"], ["RECORD_VIEW"])
    context, page = _open_canonical_screen(browser, live_server_url, jwt_tok)
    try:
        page.route(
            "**/api/canonical/entities/by-code/CAN-VIP-RESTRICTED",
            lambda r: r.fulfill(
                status=403,
                content_type="application/json",
                body=json.dumps({"detail": {"code": "ACCESS_SCOPE_DENIED", "message": "access_label vip_restricted denied"}}),
            ),
        )
        page.fill("#canonical-lookup-id", "CAN-VIP-RESTRICTED")
        page.click("#btn-run-canonical-lookup")
        page.wait_for_selector('[data-w09-http-error="403"]', timeout=10000)
        assert "ACCESS_SCOPE_DENIED" in page.locator("#canonical-lookup-result").inner_text()

        # Verify no CRM writeback action buttons exist on the Canonical/Export screen
        writeback_btns = page.locator("#screen-canonical button", has_text="Writeback").count()
        assert writeback_btns == 0
    finally:
        context.close()
