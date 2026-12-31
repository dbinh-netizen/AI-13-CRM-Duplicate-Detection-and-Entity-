# W10 — Authentication API Contract Mapping

## 1. Bảng ánh xạ Frontend ↔ Backend Authentication API

| Luồng Frontend | Endpoint Backend | Request | Response thành công | Xử lý lỗi (Fail-closed) |
|---|---|---|---|---|
| Đăng nhập (`login.html`) | `POST /api/auth/login` | `{username_or_email, password}` | `200`: `{access_token, token_type, must_change_password, user: {user_id, username, email, full_name, status, is_active, tenant_code, roles, permissions, last_login_at, home_url}}` | `401` (sai thông tin / bị khóa), `422` (thiếu trường), `429` (sai >= 5 lần/15p), lỗi mạng → hiển thị `#err-box`, không fallback Mock |
| Khôi phục phiên khi tải lại trang (`index.html`, `admin.html`, `duplicate_review.html`) | `GET /api/auth/me` | Header `Authorization: Bearer <JWT>` | `200`: User profile + live `roles`, `permissions`, `last_login_at` | `401` → xóa `localStorage`, chuyển `/login`; `403` (chưa đổi MK tạm) → chuyển `/login` |
| Đổi mật khẩu lần đầu (`login.html`) | `POST /api/auth/change-password` | `{current_password, new_password}` + Bearer JWT | `200`: `{access_token (token_version mới), user}` | `400`/`422` (mật khẩu yếu/trùng), `401` → báo lỗi trực tiếp |
| Đăng xuất (`index.html`, `admin.html`, `duplicate_review.html`) | `POST /api/auth/logout` | Header `Authorization: Bearer <JWT>` | `200`: `{status: "logged_out"}` (DB tăng `token_version += 1`) | Dù mạng lỗi vẫn xóa `localStorage` và chuyển `/login` |

## 2. Ánh xạ RBAC & Protected APIs (W06–W10)

| Nhóm chức năng | Endpoint | Role / Quyền yêu cầu ở Backend | Kiểm soát bổ sung |
|---|---|---|---|
| **Data Intake (CSV & Scan)** | `POST /api/intake/upload/{slot}`, `POST /api/intake/run-matching`, `GET /api/intake/batches`, `GET /api/intake/runs` | `DATA_STEWARD` (ghi), `DATA_STEWARD`/`APPROVER`/`AUDITOR` (đọc); `ADMINISTRATOR` bị chặn `403` | Cô lập hoàn toàn theo `tenant_id` (`SEC 03`) |
| **Candidate Detail & Evidence** | `GET /api/candidates/{id}`, `/summary`, `/evidence` | `get_current_user` + `verify_candidate_read_access` | Chặn `401` khi thiếu/hết hạn/logout token |
| **Steward Proposal** | `POST /api/review/candidates/{id}/proposal`, `POST /api/review/tasks/{id}/proposal` | `DATA_STEWARD` (`DECISION_PROPOSE`) | Kiểm tra `expected_candidate_version`, không kích hoạt canonical |
| **Approver Queue & Independent Approval** | `GET /api/review/proposals/pending`, `POST /api/review/tasks/{id}/adjudicate` | `APPROVER` (`DECISION_APPROVE`) | Bắt buộc `proposer != approver` (`403`), cô lập theo tenant, không có Admin bypass |
| **Split / Unlink / Correction (W08)** | `POST /api/review/corrections/*`, `POST /api/canonical/entities/{id}/split` | Quyền đề xuất (Steward) & quyền quyết định độc lập (Approver) | Bảo toàn lịch sử SCD2, stale check `409` |
| **Canonical Lookup & History** | `GET /api/canonical/entities*`, `/mappings`, `/provenance` | `get_current_user` + `user_access_scopes` | Giới hạn theo scope, không lộ PII nhạy cảm |
| **Crosswalk Export** | `POST /api/canonical/export`, `GET /api/canonical/downloads`, `/download/*` | Kiểm tra scope, audience, `can_export` | Hiện **fail-closed `403 EXPORT_GOVERNANCE_UNAVAILABLE`** chờ Backend W09 |
| **Admin Governance** | `/api/admin/tenants`, `/api/admin/users`, `/api/admin/governance/*` | `ADMINISTRATOR` (tách bạch Main Admin vs Sub-Admin) | Không xem/ghi dữ liệu CRM nghiệp vụ (`SEC 01`) |
