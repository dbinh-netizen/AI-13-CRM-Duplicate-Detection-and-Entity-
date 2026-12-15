
from fastapi.testclient import TestClient

from main import app


client = TestClient(app)


def test_review_routes_have_correct_prefix():
    """Kiểm tra các endpoint Review có đúng prefix."""

    response = client.get("/openapi.json")

    assert response.status_code == 200

    paths = response.json()["paths"]

    expected_routes = {
        "/api/review/queue": ["get"],
        "/api/review/tasks/{task_id}/assign": ["post"],
        "/api/review/tasks/{task_id}/release": ["post"],
        "/api/review/tasks/{task_id}/proposal": ["get", "post"],
        "/api/review/candidates/{candidate_id}/proposal": ["post"],
        "/api/review/proposals/pending": ["get"],
        "/api/review/tasks/{task_id}/adjudicate": ["post"],
        "/api/review/decisions": ["get"],
        "/api/review/tasks/{task_id}/decision": ["get"],
        "/api/review/clusters/{cluster_id}": ["get"],
        "/api/review/clusters/{cluster_id}/split": ["post"],
        "/api/review/pairs/unlink": ["post"],
        "/api/review/conflicts": ["get"],
    }

    for path, methods in expected_routes.items():
        assert path in paths, f"Missing route: {path}"

        for method in methods:
            assert method in paths[path], (
                f"Missing method: {method.upper()} {path}"
            )


def test_review_routes_have_no_duplicate_prefix():
    """Đảm bảo không còn route /api/api/review."""

    response = client.get("/openapi.json")

    assert response.status_code == 200

    paths = response.json()["paths"]

    duplicate_routes = [
        path
        for path in paths
        if path.startswith("/api/api/review")
    ]

    assert not duplicate_routes, (
        f"Duplicate review routes: {duplicate_routes}"
    )


def test_no_duplicate_api_prefix_across_all_openapi_routes():
    """BUG-W05-02: Kiểm tra toàn bộ OpenAPI paths không có route bị lặp /api/api hoặc //."""

    response = client.get("/openapi.json")
    assert response.status_code == 200

    paths = list(response.json()["paths"].keys())
    assert len(paths) > 0

    bad_prefix_routes = [
        path for path in paths
        if "/api/api" in path or "//" in path
    ]
    assert not bad_prefix_routes, (
        f"Routes with duplicated prefix or double slash: {bad_prefix_routes}"
    )


def test_expected_core_api_prefixes_present():
    """BUG-W05-02: Xác nhận toàn bộ prefix chuẩn đang được đăng ký đúng trên FastAPI."""

    response = client.get("/openapi.json")
    assert response.status_code == 200
    paths = response.json()["paths"]

    expected_core_routes = {
        "/api/candidates": ["get"],
        "/api/candidates/summary": ["get"],
        "/api/candidates/{candidate_id}": ["get"],
        "/api/candidates/{candidate_id}/evidence": ["get"],
        "/api/candidates/exact": ["get"],
        "/api/canonical/ingest": ["post"],
        "/api/canonical/ingest/upload": ["post"],
        "/api/canonical/match-all": ["post"],
        "/api/v1/source-records": ["get"],
        "/api/v1/source-records/{record_id}": ["get"],
        "/api/records": ["get"],
        "/api/approve": ["post"],
        "/api/export/crosswalk.csv": ["get"],
    }

    for path, methods in expected_core_routes.items():
        assert path in paths, f"Missing route: {path}"
        for method in methods:
            assert method in paths[path], f"Missing method: {method.upper()} {path}"


def test_duplicate_review_prefix_returns_404(client):
    """BUG-W05-02: Endpoint lặp /api/api/review/... phải trả 404, endpoint chuẩn /api/review/... hoạt động."""

    assert client.get("/api/api/review/queue").status_code == 404
    assert client.post("/api/api/review/tasks/00000000-0000-4000-8000-000000000001/proposal").status_code == 404
    # Endpoint chuẩn phải tồn tại (trả 401 do thiếu JWT chứ không phải 404)
    assert client.get("/api/review/queue").status_code == 401
    assert client.get("/api/review/conflicts").status_code == 401


def test_review_endpoints_functional_with_valid_auth(client, db_session):
    """BUG-W05-02: Xác nhận các endpoint Review hiện tại hoạt động với JWT hợp lệ và User active trong DB."""
    from uuid import UUID
    from backend.models.access_control import Permission, Role, RolePermission, User, UserRole
    from backend.review.security import create_access_token, get_password_hash

    uid = UUID("00000000-0000-4000-8000-000000000010")
    role = db_session.query(Role).filter_by(role_code="DATA_STEWARD").one_or_none()
    if role is None:
        role = Role(role_code="DATA_STEWARD", role_name="Data Steward")
        db_session.add(role)
        db_session.flush()
    for p_code, mod in (("RECORD_VIEW", "intake"), ("TASK_REVIEW", "review"), ("DECISION_PROPOSE", "review")):
        perm = db_session.query(Permission).filter_by(permission_code=p_code).one_or_none()
        if perm is None:
            perm = Permission(permission_code=p_code, module=mod)
            db_session.add(perm)
            db_session.flush()
        if db_session.query(RolePermission).filter_by(role_id=role.id, permission_id=perm.id).one_or_none() is None:
            db_session.add(RolePermission(role_id=role.id, permission_id=perm.id))

    user = User(
        id=uid,
        username="audit_reviewer",
        email="audit_reviewer@example.com",
        full_name="Audit Reviewer",
        password_hash=get_password_hash("pw"),
        status="ACTIVE",
        is_active=True,
    )
    db_session.add(user)
    db_session.flush()
    db_session.add(UserRole(user_id=user.id, role_id=role.id))
    db_session.commit()

    token = create_access_token(
        user_id=str(uid),
        username="audit_reviewer",
        roles=["DATA_STEWARD"],
    )
    headers = {"Authorization": f"Bearer {token}"}

    queue_res = client.get("/api/review/queue", headers=headers)
    assert queue_res.status_code == 200, queue_res.text
    assert queue_res.json()["total_count"] == 0

    conflicts_res = client.get("/api/review/conflicts", headers=headers)
    assert conflicts_res.status_code == 200, conflicts_res.text
    assert conflicts_res.json() == []