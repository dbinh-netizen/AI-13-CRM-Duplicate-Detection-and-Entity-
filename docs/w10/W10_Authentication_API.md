# W10 — Backend Authentication API

## 1. Danh sách Endpoint Authentication
Toàn bộ endpoint sử dụng thống nhất prefix `/api/auth/*` trong `backend/api/auth_routes.py`:

| Method & Endpoint | Mục đích | Yêu cầu JWT | Mã phản hồi chính |
|---|---|---|---|
| `POST /api/auth/login` | Xác thực username/email + mật khẩu, cấp JWT | Không | `200`, `401`, `403`, `422`, `429` |
| `GET /api/auth/me` | Lấy hồ sơ, role, permissions, `last_login_at`, `home_url` hiện tại | Có | `200`, `401`, `403` |
| `POST /api/auth/logout` | Tăng `token_version += 1` trong DB, ghi `AUTH_LOGOUT` | Có | `200`, `401` |
| `POST /api/auth/change-password` | Đổi mật khẩu (bắt buộc lần đầu với mật khẩu tạm), hủy JWT cũ | Có | `200`, `400`, `401`, `422` |

## 2. Chi tiết kiểm soát bảo mật
### 2.1. `POST /api/auth/login`
- Kiểm tra đầu vào bằng Pydantic (`username_or_email`, `password` bắt buộc, trống trả `422`).
- **Kiểm soát đăng nhập sai liên tiếp (Brute-force):** Đếm số lần `AUTH_LOGIN_FAILED` liên tiếp kể từ lần đăng nhập thành công gần nhất trong cửa sổ **15 phút**. Nếu `>= 5` lần → ghi `AUTH_LOGIN_LOCKED` và trả `HTTP 429` (`LOGIN_RATE_LIMITED`).
- **Chống dò tài khoản (Anti-enumeration):** Sai mật khẩu hoặc tài khoản không tồn tại đều trả cùng mã `401` và cùng nội dung `{"code": "INVALID_CREDENTIALS", "message": "Sai tên đăng nhập hoặc mật khẩu."}`.
- Kiểm tra `user.is_active`, `user.status == "ACTIVE"`, `user_security_states.revoked_at is None`, và trạng thái `Tenant`.
- Cấp JWT chuẩn HMAC-SHA256 (`HS256`), thời hạn `JWT_EXPIRATION_HOURS = 8` giờ, chứa `sub`, `username`, `roles`, `permissions`, `tenant_id`, `tenant_code`, `token_version`, `iat`, `exp`.
- Không bao giờ trả về `password_hash` hoặc secret.

### 2.2. `GET /api/auth/me`
- Gọi `get_current_user()` + `_verify_live_user(db, ctx, allow_temp_pw=True)`.
- Trả về thông tin thực tế từ DB (kể cả `roles`, `permissions`, `status`, `is_active`, `last_login_at`) để Frontend khôi phục phiên khi tải lại trang.

### 2.3. `POST /api/auth/logout` & Token Lifecycle
- Tăng `user_security_states.token_version += 1` trong Database và ghi `AuditEvent(AUTH_LOGOUT)`.
- Trong `backend/review/security.py`, `get_current_user()` đối chiếu `token_version`, `revoked_at`, `users.is_active`, `users.status` và làm mới `roles`/`permissions` từ DB trên **mọi API được bảo vệ**.
- Do đó, việc xóa JWT ở Frontend chỉ là bước dọn dẹp UI; **Backend là nơi thu hồi thực sự** — mọi request dùng lại JWT đã logout/revoke đều bị từ chối `401 Unauthorized` ngay lập tức.
- Không triển khai Refresh Token vì phiên 8 giờ + thu hồi tức thì qua `token_version` đã đáp ứng đầy đủ nhu cầu pilot.
