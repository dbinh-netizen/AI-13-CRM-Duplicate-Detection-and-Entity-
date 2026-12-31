# W10 — Authentication Architecture Review

## 1. Mục tiêu rà soát
Rà soát toàn bộ hạ tầng xác thực (Authentication), phân quyền (RBAC), lưu trữ tài khoản và vòng đời JWT hiện có của **SongNhat CRM Duplicate Detection & Entity Resolution** trước khi tích hợp đăng nhập thực tế (W10), bảo đảm **không xây dựng hệ thống Auth/RBAC mới song song**.

## 2. Thành phần hiện có được tái sử dụng 100%
| Thành phần | File nguồn | Vai trò tái sử dụng trong W10 |
|---|---|---|
| **User / Role / Permission / UserRole / RolePermission** | `backend/models/access_control.py` | Lưu tài khoản, `password_hash`, `status`, `is_active`, phân quyền RBAC (`DATA_STEWARD`, `APPROVER`, `AUDITOR`, `ADMINISTRATOR`). |
| **UserAccessScope** | `backend/models/access_control.py` | Kiểm soát phạm vi dữ liệu theo `source_system_id`, `entity_type`, `access_label`, `can_export`. |
| **UserSecurityState** | `backend/models/access_control.py` | Lưu `token_version`, `revoked_at`, `revocation_reason` phục vụ thu hồi phiên tức thì (`SEC 02`). |
| **PBKDF2-HMAC-SHA256 & JWT HS256** | `backend/review/security.py` | Băm mật khẩu an toàn (100.000 vòng + salt 16-byte), cấp/giải mã JWT (`JWT_EXPIRATION_HOURS = 8`), `get_current_user()`, `require_role()`, `require_permission()`, `verify_independent_approver()`. |
| **AuditEvent (Hash-chained)** | `backend/models/governance.py` | Ghi nhận append-only toàn bộ sự kiện đăng nhập, thất bại, khóa tạm, đổi mật khẩu, đăng xuất, thu hồi quyền (`SEC 05`). |

## 3. Khoảng trống đã phát hiện & đã xử lý trong W10
1. **Server-side Token Revocation toàn cục (`get_current_user`):** Trước W10, `get_current_user()` chỉ kiểm tra chữ ký & `exp` của JWT. Đã nâng cấp để đối chiếu trực tiếp `users.is_active`, `users.status`, `user_security_states.token_version`, `revoked_at` và làm mới `roles`/`permissions` từ Database trên mọi API được bảo vệ (giữ tương thích ngược cho schema pre-0015).
2. **Chống Brute-force đăng nhập sai liên tiếp:** Đã bổ sung kiểm tra chuỗi thất bại liên tiếp từ `audit_events` (`>= 5` lần trong 15 phút → `HTTP 429 LOGIN_RATE_LIMITED`).
3. **Thông tin `last_login_at`:** Truy xuất trực tiếp từ sự kiện `AUTH_LOGIN_SUCCESS` gần nhất trong `audit_events` (không cần tạo migration mới).
4. **Protected Routes & gỡ bỏ mật khẩu hardcode ở Frontend:** Gỡ bỏ toàn bộ tài khoản demo hardcode khỏi `frontend/login.html`, bổ sung Auth Guard + Logout cho `frontend/duplicate_review.html`, và tự động xóa phiên + chuyển về `/login` khi gặp `HTTP 401`.
5. **Rà soát Endpoint legacy:** Ghi nhận `GET /api/v1/source-records` và `GET /api/candidates` hiện vẫn dùng `resolve_optional_tenant_source_ids()` để duy trì tương thích với các bộ test W05–W07 cũ; đã chốt ghi chú phối hợp với Backend Reviewer trước khi bật bắt buộc `401` toàn bộ.

## 4. Sơ đồ luồng Authentication (Frontend → Backend → Database)
```mermaid
sequenceDiagram
    actor U as Người dùng (Steward / Approver / Admin)
    participant FE as Frontend (/login, /, /admin, /duplicate_review.html)
    participant API as FastAPI Auth & Protected APIs
    participant SEC as security.py (get_current_user)
    participant DB as Database (users, user_security_states, audit_events)

    U->>FE: Mở trang được bảo vệ khi chưa đăng nhập
    FE-->>U: Chuyển hướng về /login
    U->>FE: Nhập username/email + password
    FE->>API: POST /api/auth/login
    API->>DB: Kiểm tra brute-force (5 lỗi/15p), verify PBKDF2, status=ACTIVE
    DB-->>API: Hợp lệ + token_version + roles/permissions
    API->>DB: Ghi AuditEvent(AUTH_LOGIN_SUCCESS)
    API-->>FE: 200 OK {access_token (JWT), user, home_url}
    FE->>FE: Lưu JWT, điều hướng đúng workspace theo role
    FE->>API: GET /api/auth/me hoặc API nghiệp vụ (Authorization: Bearer JWT)
    API->>SEC: get_current_user()
    SEC->>DB: Verify chữ ký, exp, is_active, revoked_at, token_version & live roles
    DB-->>SEC: Hợp lệ
    SEC-->>API: UserContext
    API-->>FE: 200 OK (dữ liệu đúng phạm vi quyền)
    U->>FE: Bấm Đăng xuất
    FE->>API: POST /api/auth/logout
    API->>DB: token_version += 1 + AuditEvent(AUTH_LOGOUT)
    API-->>FE: 200 OK
    FE->>FE: Xóa JWT khỏi localStorage -> chuyển về /login
    Note over API,DB: Mọi request dùng lại JWT cũ đều bị chặn 401 ngay tại Backend
```
