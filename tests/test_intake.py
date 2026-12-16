from backend.models.access_control import Permission, Role, RolePermission, User, UserRole
from backend.models.intake import (
    SourceRecord,
    SourceRecordVersion,
)
from backend.review.security import create_access_token, get_password_hash


def _steward_headers(db_session):
    role = Role(role_code="DATA_STEWARD", role_name="Data Steward")
    db_session.add(role)
    db_session.flush()
    for p_code, mod in (("RECORD_VIEW", "intake"), ("TASK_REVIEW", "review"), ("DECISION_PROPOSE", "review")):
        perm = db_session.query(Permission).filter_by(permission_code=p_code).one_or_none()
        if perm is None:
            perm = Permission(permission_code=p_code, module=mod)
            db_session.add(perm)
            db_session.flush()
        db_session.add(RolePermission(role_id=role.id, permission_id=perm.id))
    user = User(
        username="intake_steward",
        email="intake_steward@example.com",
        full_name="Intake Steward",
        password_hash=get_password_hash("pw"),
        status="ACTIVE",
        is_active=True,
    )
    db_session.add(user)
    db_session.flush()
    db_session.add(UserRole(user_id=user.id, role_id=role.id))
    db_session.commit()
    token = create_access_token(user_id=user.id, username=user.username, roles=["DATA_STEWARD"])
    return {"Authorization": f"Bearer {token}"}


def test_intake_import_csv_success(client, db_session, tmp_path):
    headers = _steward_headers(db_session)

    # 1. Tạo CSV thử nghiệm
    csv_path = tmp_path / "test_accounts.csv"

    csv_path.write_text(
        "source_key,legal_name,tax_code\n"
        "ACC-TEST-101,Cong ty Test A,0101234567\n"
        "ACC-TEST-102,Cong ty Test B,0107654321\n",
        encoding="utf-8",
    )

    # 2. Gọi Intake API (yêu cầu Bearer JWT hợp lệ)
    response = client.post(
        "/api/canonical/ingest",
        headers=headers,
        json={
            "file_path": str(csv_path),
            "source_code": "TEST_CRM",
            "entity_pool": "ACCOUNT",
        },
    )

    # 3. Kiểm tra response
    assert response.status_code == 200, response.text

    body = response.json()

    assert body["status"] == "SUCCESS"

    report = body["report"]

    assert report["total_rows_received"] == 2
    assert report["total_rows_valid"] == 2
    assert report["total_rows_quarantined"] == 0
    assert report["total_rows_rejected"] == 0

    # 4. Kiểm tra dữ liệu trong Database test
    records = db_session.query(SourceRecord).all()

    assert len(records) == 2

    source_keys = {record.source_key for record in records}

    assert source_keys == {
        "ACC-TEST-101",
        "ACC-TEST-102",
    }

    # 5. Kiểm tra SourceRecordVersion
    versions = db_session.query(SourceRecordVersion).all()

    assert len(versions) == 2

    # 6. Kiểm tra dữ liệu qua Source Records API
    list_response = client.get(
        "/api/v1/source-records?limit=50&offset=0"
    )

    assert list_response.status_code == 200
    assert list_response.json()["total"] == 2