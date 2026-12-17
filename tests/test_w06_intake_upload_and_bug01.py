"""W06 Phase 2C BLK-01 CSV Intake Error Testing & BUG-01 Legal Name Validation Tests."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from backend.models.access_control import Permission, Role, RolePermission, User, UserRole
from backend.models.governance import AuditEvent
from backend.models.intake import BatchRowResult, ImportBatch, SourceRecord
from backend.models.matching import CandidatePair, CandidatePairEvidence
from backend.review.security import create_access_token, get_password_hash
from backend.services.intake_processor import run_intake_pipeline


@pytest.fixture
def intake_actors(db_session):
    steward_role = Role(role_code="DATA_STEWARD", role_name="Data Steward")
    auditor_role = Role(role_code="AUDITOR", role_name="Auditor")
    approver_role = Role(role_code="APPROVER", role_name="Approver")
    db_session.add_all([steward_role, auditor_role, approver_role])
    db_session.flush()

    perm_objs = {}
    for p_code, mod in (
        ("RECORD_VIEW", "intake"),
        ("TASK_REVIEW", "review"),
        ("DECISION_PROPOSE", "review"),
        ("DECISION_APPROVE", "review"),
        ("AUDIT_VIEW", "governance"),
    ):
        p = Permission(permission_code=p_code, module=mod)
        db_session.add(p)
        db_session.flush()
        perm_objs[p_code] = p

    for role_obj, codes in (
        (steward_role, ("RECORD_VIEW", "TASK_REVIEW", "DECISION_PROPOSE")),
        (approver_role, ("RECORD_VIEW", "TASK_REVIEW", "DECISION_APPROVE")),
        (auditor_role, ("RECORD_VIEW", "AUDIT_VIEW")),
    ):
        for code in codes:
            db_session.add(RolePermission(role_id=role_obj.id, permission_id=perm_objs[code].id))
    db_session.flush()

    steward = User(
        username="blk01_steward",
        email="blk01_steward@example.com",
        full_name="BLK01 Steward",
        password_hash=get_password_hash("pw"),
        status="ACTIVE",
        is_active=True,
    )
    auditor = User(
        username="blk01_auditor",
        email="blk01_auditor@example.com",
        full_name="BLK01 Auditor",
        password_hash=get_password_hash("pw"),
        status="ACTIVE",
        is_active=True,
    )
    approver = User(
        username="blk01_approver",
        email="blk01_approver@example.com",
        full_name="BLK01 Approver",
        password_hash=get_password_hash("pw"),
        status="ACTIVE",
        is_active=True,
    )
    revoked = User(
        username="blk01_revoked",
        email="blk01_revoked@example.com",
        full_name="BLK01 Revoked",
        password_hash=get_password_hash("pw"),
        status="REVOKED",
        is_active=False,
    )
    db_session.add_all([steward, auditor, approver, revoked])
    db_session.flush()
    db_session.add_all(
        [
            UserRole(user_id=steward.id, role_id=steward_role.id),
            UserRole(user_id=auditor.id, role_id=auditor_role.id),
            UserRole(user_id=approver.id, role_id=approver_role.id),
            UserRole(user_id=revoked.id, role_id=steward_role.id),
        ]
    )
    db_session.commit()

    def hdr(u, roles):
        return {"Authorization": f"Bearer {create_access_token(user_id=u.id, username=u.username, roles=roles)}"}

    return {
        "steward": hdr(steward, ["DATA_STEWARD"]),
        "auditor": hdr(auditor, ["AUDITOR"]),
        "approver": hdr(approver, ["APPROVER"]),
        "revoked": hdr(revoked, ["DATA_STEWARD"]),
    }


def _assert_no_sensitive_leak(response_text: str):
    lowered = response_text.lower()
    assert "traceback" not in lowered
    assert "sqlalchemy://" not in lowered
    assert "songnhat_crm.db" not in lowered
    assert "secret" not in lowered


def test_blk01_upload_requires_auth_and_steward_rbac(client, intake_actors):
    csv_bytes = b"source_key,legal_name,tax_code\nACC-1,Cong ty A,0312345678\n"

    r401 = client.post(
        "/api/canonical/ingest/upload",
        data={"source_code": "CRM_A", "entity_pool": "ACCOUNT"},
        files={"file": ("valid.csv", csv_bytes, "text/csv")},
    )
    assert r401.status_code == 401

    for role_hdr in (intake_actors["auditor"], intake_actors["approver"], intake_actors["revoked"]):
        r403 = client.post(
            "/api/canonical/ingest/upload",
            headers=role_hdr,
            data={"source_code": "CRM_A", "entity_pool": "ACCOUNT"},
            files={"file": ("valid.csv", csv_bytes, "text/csv")},
        )
        assert r403.status_code == 403


def test_blk01_upload_validation_errors_and_no_sensitive_leak(client, db_session, intake_actors, monkeypatch):
    hdr = intake_actors["steward"]

    # 1. Invalid source_code & entity_pool
    r_src = client.post(
        "/api/canonical/ingest/upload",
        headers=hdr,
        data={"source_code": "../bad source!", "entity_pool": "ACCOUNT"},
        files={"file": ("a.csv", b"source_key,legal_name\nA1,Co\n", "text/csv")},
    )
    assert r_src.status_code == 400
    assert r_src.json()["detail"]["code"] == "INVALID_SOURCE_CODE"

    r_pool = client.post(
        "/api/canonical/ingest/upload",
        headers=hdr,
        data={"source_code": "CRM_A", "entity_pool": "ORGANIZATION"},
        files={"file": ("a.csv", b"source_key,legal_name\nA1,Co\n", "text/csv")},
    )
    assert r_pool.status_code == 400
    assert r_pool.json()["detail"]["code"] == "INVALID_ENTITY_POOL"

    # 2. Empty file
    r_empty = client.post(
        "/api/canonical/ingest/upload",
        headers=hdr,
        data={"source_code": "CRM_A", "entity_pool": "ACCOUNT"},
        files={"file": ("empty.csv", b"   \n  ", "text/csv")},
    )
    assert r_empty.status_code == 400
    assert r_empty.json()["detail"]["code"] == "EMPTY_FILE"

    # 3. Non-CSV file (.json / NUL binary)
    r_ext = client.post(
        "/api/canonical/ingest/upload",
        headers=hdr,
        data={"source_code": "CRM_A", "entity_pool": "ACCOUNT"},
        files={"file": ("payload.json", b'{"a":1}', "application/json")},
    )
    assert r_ext.status_code == 400
    assert r_ext.json()["detail"]["code"] == "INVALID_FILE_TYPE"

    r_bin = client.post(
        "/api/canonical/ingest/upload",
        headers=hdr,
        data={"source_code": "CRM_A", "entity_pool": "ACCOUNT"},
        files={"file": ("fake.csv", b"source_key\x00,legal_name\n", "text/csv")},
    )
    assert r_bin.status_code == 400
    assert r_bin.json()["detail"]["code"] == "INVALID_FILE_TYPE"

    # 4. Invalid UTF-8 encoding
    r_enc = client.post(
        "/api/canonical/ingest/upload",
        headers=hdr,
        data={"source_code": "CRM_A", "entity_pool": "ACCOUNT"},
        files={"file": ("latin1.csv", b"source_key,legal_name\nACC-1,\xff\xfe\xfd\n", "text/csv")},
    )
    assert r_enc.status_code == 400
    assert r_enc.json()["detail"]["code"] == "INVALID_ENCODING"
    _assert_no_sensitive_leak(r_enc.text)

    # 5. Missing key header & duplicate header & header-only 0 data rows
    r_hdr = client.post(
        "/api/canonical/ingest/upload",
        headers=hdr,
        data={"source_code": "CRM_A", "entity_pool": "ACCOUNT"},
        files={"file": ("bad_header.csv", b"col_x,col_y\n1,2\n", "text/csv")},
    )
    assert r_hdr.status_code == 400
    assert r_hdr.json()["detail"]["code"] == "INVALID_CSV_HEADER"

    r_nodata = client.post(
        "/api/canonical/ingest/upload",
        headers=hdr,
        data={"source_code": "CRM_A", "entity_pool": "ACCOUNT"},
        files={"file": ("header_only.csv", b"source_key,legal_name,tax_code\n", "text/csv")},
    )
    assert r_nodata.status_code == 400
    assert r_nodata.json()["detail"]["code"] == "NO_DATA_ROWS"

    # 6. Malformed CSV (unclosed quote & inconsistent columns)
    r_quote = client.post(
        "/api/canonical/ingest/upload",
        headers=hdr,
        data={"source_code": "CRM_A", "entity_pool": "ACCOUNT"},
        files={"file": ("unclosed.csv", b'source_key,legal_name\nACC-1,"Unclosed quote\n', "text/csv")},
    )
    assert r_quote.status_code == 400
    assert r_quote.json()["detail"]["code"] == "MALFORMED_CSV"

    r_cols = client.post(
        "/api/canonical/ingest/upload",
        headers=hdr,
        data={"source_code": "CRM_A", "entity_pool": "ACCOUNT"},
        files={"file": ("extra_col.csv", b"source_key,legal_name\nACC-1,Co A,EXTRA\n", "text/csv")},
    )
    assert r_cols.status_code == 400
    assert r_cols.json()["detail"]["code"] == "MALFORMED_CSV"

    # 7. Size and row safety limits
    monkeypatch.setenv("INGEST_MAX_CSV_BYTES", "60")
    r_big = client.post(
        "/api/canonical/ingest/upload",
        headers=hdr,
        data={"source_code": "CRM_A", "entity_pool": "ACCOUNT"},
        files={"file": ("big.csv", b"source_key,legal_name\nACC-1," + b"X" * 100 + b"\n", "text/csv")},
    )
    assert r_big.status_code == 413
    assert r_big.json()["detail"]["code"] == "FILE_TOO_LARGE"

    monkeypatch.setenv("INGEST_MAX_CSV_BYTES", "1048576")
    monkeypatch.setenv("INGEST_MAX_CSV_ROWS", "2")
    r_rows = client.post(
        "/api/canonical/ingest/upload",
        headers=hdr,
        data={"source_code": "CRM_A", "entity_pool": "ACCOUNT"},
        files={
            "file": (
                "many.csv",
                b"source_key,legal_name\nA1,Co1\nA2,Co2\nA3,Co3\n",
                "text/csv",
            )
        },
    )
    assert r_rows.status_code == 413
    assert r_rows.json()["detail"]["code"] == "ROW_LIMIT_EXCEEDED"

    # Assert zero DB pollution from rejected files
    assert db_session.query(ImportBatch).count() == 0
    assert db_session.query(SourceRecord).count() == 0


def test_blk01_upload_row_reconciliation_path_sanitization_pool_mismatch_and_rollback(
    client, db_session, intake_actors, monkeypatch
):
    hdr = intake_actors["steward"]

    # 1. Mixed rows with path-traversal filename -> sanitized to basename, batch counts reconcile
    mixed_csv = (
        "source_key,legal_name,tax_code\n"
        "ACC-OK-1,Cong ty Hop Le,0311111111\n"
        ",Missing Key Co,0322222222\n"
        "ACC-OK-1,Duplicate Key Co,0333333333\n"
        "ACC-NONAME,   ,0344444444\n"
    ).encode("utf-8")

    r_mix = client.post(
        "/api/canonical/ingest/upload",
        headers=hdr,
        data={"source_code": "CRM_QA_A", "entity_pool": "ACCOUNT"},
        files={"file": ("../../evil/path/qa_mixed.csv", mixed_csv, "text/csv")},
    )
    assert r_mix.status_code == 200, r_mix.text
    rep = r_mix.json()["report"]
    assert rep["file_name"] == "qa_mixed.csv"
    assert rep["total_rows_received"] == 4
    assert rep["total_rows_valid"] == 1
    assert rep["total_rows_rejected"] == 1
    assert rep["total_rows_quarantined"] == 2
    assert (
        rep["total_rows_valid"] + rep["total_rows_quarantined"] + rep["total_rows_rejected"]
        == rep["total_rows_received"]
    )

    # 2. Cross-pool mismatch on already registered SourceSystem (CRM_QA_A is ACCOUNT, sending CONTACT -> 400)
    r_mismatch = client.post(
        "/api/canonical/ingest/upload",
        headers=hdr,
        data={"source_code": "CRM_QA_A", "entity_pool": "CONTACT"},
        files={"file": ("c.csv", b"source_key,full_name\nCON-1,Nguyen Van A\n", "text/csv")},
    )
    assert r_mismatch.status_code == 400
    assert r_mismatch.json()["detail"]["code"] == "ENTITY_POOL_MISMATCH"

    # 3. /api/canonical/ingest missing file inside allowed data/ returns sanitized FILE_NOT_FOUND
    r_missing = client.post(
        "/api/canonical/ingest",
        headers=hdr,
        json={"file_path": "data/sample_csv/nonexistent_qa_missing.csv", "source_code": "CRM_QA_A", "entity_pool": "ACCOUNT"},
    )
    assert r_missing.status_code == 400
    assert r_missing.json()["detail"]["code"] == "FILE_NOT_FOUND"
    _assert_no_sensitive_leak(r_missing.text)

    # 4. Rollback safety if DB error occurs mid-ingestion
    before_batches = db_session.query(ImportBatch).count()
    before_recs = db_session.query(SourceRecord).count()
    from backend.canonical.intake_service import IntakeService

    def fail_midway(*args, **kwargs):
        raise RuntimeError("Simulated mid-batch DB failure")

    monkeypatch.setattr(IntakeService, "ingest_csv_file", fail_midway)
    r_err = client.post(
        "/api/canonical/ingest/upload",
        headers=hdr,
        data={"source_code": "CRM_QA_B", "entity_pool": "ACCOUNT"},
        files={"file": ("ok.csv", b"source_key,legal_name\nB1,Co B\n", "text/csv")},
    )
    assert r_err.status_code == 500
    assert r_err.json()["detail"]["code"] == "INGEST_INTERNAL_ERROR"
    _assert_no_sensitive_leak(r_err.text)
    assert db_session.query(ImportBatch).count() == before_batches
    assert db_session.query(SourceRecord).count() == before_recs


def test_blk01_legacy_ingest_path_restriction_and_traversal_blocked(client, intake_actors, tmp_path, monkeypatch):
    """Final Review: POST /api/canonical/ingest must reject arbitrary/traversal paths and non-.csv files."""
    hdr = intake_actors["steward"]
    for bad_path, expected_code in (
        ("../.env", "INVALID_FILE_TYPE"),
        ("../../etc/passwd", "INVALID_FILE_TYPE"),
        ("data/songnhat_crm.db", "INVALID_FILE_TYPE"),
        ("main.py", "INVALID_FILE_TYPE"),
        ("/nonexistent/secret_dir/nope.csv", "PATH_NOT_ALLOWED"),
        ("../outside_secret.csv", "PATH_NOT_ALLOWED"),
    ):
        r = client.post(
            "/api/canonical/ingest",
            headers=hdr,
            json={"file_path": bad_path, "source_code": "CRM_A", "entity_pool": "ACCOUNT"},
        )
        assert r.status_code == 400, f"Expected 400 for {bad_path}, got {r.status_code}: {r.text}"
        assert r.json()["detail"]["code"] == expected_code
        _assert_no_sensitive_leak(r.text)

    # Outside pytest context (no PYTEST_CURRENT_TEST), temp dir .csv outside data/ is also blocked
    outside_csv = tmp_path / "outside.csv"
    outside_csv.write_text("source_key,legal_name\nA1,Co\n", encoding="utf-8")
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    r_prod = client.post(
        "/api/canonical/ingest",
        headers=hdr,
        json={"file_path": str(outside_csv), "source_code": "CRM_A", "entity_pool": "ACCOUNT"},
    )
    assert r_prod.status_code == 400
    assert r_prod.json()["detail"]["code"] == "PATH_NOT_ALLOWED"


def test_bug01_legal_name_technical_vs_business_differences_documented(db_session):
    """
    BUG-01 (updated for W07 3B.2 Backend BA Policy):
    1) IntakeService quarantines empty/whitespace AND unambiguous placeholder names
       ('N/A', '---', 'NULL', etc.) with NAME_MISSING while keeping raw_row_data untouched.
    2) run_intake_pipeline/intake_processor keeps all 3 valid with norm_name_exact == "" for A1
       (legacy pipeline divergence preserved explicitly).
    3) Không tạo bằng chứng khớp tên từ chuỗi rỗng/whitespace/placeholder.
    """
    from backend.canonical.intake_service import IntakeService

    csv_acc = (
        "source_key,source_system,entity_type,legal_name,tax_code,phone,email,address\n"
        "A1,CRM_A,ACCOUNT,,0312345678,0901234567,a@ex.com,HCMC\n"
        "A2,CRM_A,ACCOUNT,N/A,0312345679,0901234568,b@ex.com,HCMC\n"
        "A3,CRM_A,ACCOUNT,---,0312345680,0901234569,c@ex.com,HCMC\n"
    ).encode("utf-8")

    # Legacy/Contract intake_processor keeps A1 (empty legal_name) as valid with empty normalized name
    proc_res = run_intake_pipeline(csv_acc, "acc.csv", "ACCOUNT")
    assert proc_res["stats"]["valid_count"] == 3
    by_key = {r["stable_key"]: r for r in proc_res["normalized_records"]}
    assert by_key["A1"]["norm_name_exact"] == ""

    # IntakeService quarantines A1 (empty), A2 ('N/A'), and A3 ('---') under W07 NAME_MISSING policy
    svc = IntakeService()
    rep = svc.ingest_csv_file(db_session, csv_acc, source_code="CRM_A", entity_pool="ACCOUNT")
    assert rep.total_rows_received == 3
    assert rep.total_rows_quarantined == 3
    assert rep.total_rows_valid == 0
    assert all(
        r.row_status == "QUARANTINED" and any("NAME_MISSING" in err for err in r.validation_errors)
        for r in rep.row_results
    )
