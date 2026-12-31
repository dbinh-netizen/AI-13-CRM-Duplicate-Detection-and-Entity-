# W10 — User Account & Authentication Persistence

## 1. Ánh xạ 10 trường dữ liệu yêu cầu vào Database Schema hiện có
Toàn bộ lớp dữ liệu tái sử dụng các bảng có sẵn trong `backend/models/access_control.py` và `backend/models/governance.py`:

| Trường dữ liệu W10 | Bảng & Cột trong Database | Ghi chú kỹ thuật |
|---|---|---|
| **User ID** | `users.id` (`GUIDType`, Primary Key) | UUID ổn định, bất biến, giữ nguyên làm tham chiếu Audit ngay cả khi tài khoản bị thu hồi. |
| **Username / Login Identifier** | `users.username` (`UNIQUE`), `users.email` (`UNIQUE`) | Kiểm tra duy nhất ở tầng DB + so sánh không phân biệt hoa/thường khi đăng nhập & tạo tài khoản. |
| **Password Hash** | `users.password_hash` (`String(255)`) | Băm bằng `PBKDF2-HMAC-SHA256` (100.000 vòng, salt 16-byte ngẫu nhiên); định dạng `pbkdf2_sha256$100000$<salt>$<hash>`. |
| **Display Name** | `users.full_name` (`String(255)`) | Hiển thị tên thật của người dùng trên giao diện workspace. |
| **Role Assignment** | `user_roles` (`user_id`, `role_id`, `assigned_at`, `assigned_by`) + `roles` | Quan hệ N–N giữa `users` và `roles` (`DATA_STEWARD`, `APPROVER`, `AUDITOR`, `ADMINISTRATOR`). |
| **Access Scope** | `user_access_scopes` (`source_system_id`, `entity_type`, `access_label`, `can_export`, `is_active`, `revoked_at`) | Kiểm soát phạm vi nguồn, loại thực thể, nhãn truy cập và quyền export (`SEC 01`, `SEC 03`). |
| **Account Status** | `users.status` (`ACTIVE`/`REVOKED`/`SUSPENDED`), `users.is_active`, `user_security_states.revoked_at` | Kiểm tra cả khi login và trên mọi request qua `get_current_user()`. |
| **Created At** | `users.created_at` (`ISOUtcDateTime`) | Thời điểm tạo tài khoản (UTC). |
| **Updated At** | `users.updated_at` (`ISOUtcDateTime`) | Tự động cập nhật khi thay đổi trạng thái/thông tin. |
| **Last Login At** | Truy xuất từ `audit_events.created_at` (`event_type='AUTH_LOGIN_SUCCESS'`) | Trả về trong trường `last_login_at` của `POST /api/auth/login` và `GET /api/auth/me` mà không cần thêm cột/migration dư thừa. |

## 2. Cơ chế bảo vệ & toàn vẹn dữ liệu
- **Không lưu mật khẩu plaintext:** Mật khẩu luôn được băm bằng `get_password_hash()` và xác minh theo thời gian hằng số (`hmac.compare_digest`).
- **Không tự nâng quyền:** Không có endpoint cho phép người dùng tự sửa `user_roles` hoặc `user_access_scopes`.
- **Bảo toàn Audit khi vô hiệu hóa:** Thu hồi tài khoản chỉ đặt `users.is_active = False`, `users.status = 'REVOKED'`, `user_security_states.revoked_at = now`, `token_version += 1`; không xóa bản ghi `users` nên toàn bộ `audit_events` và `review_decisions` được bảo toàn 100%.
- **Tương thích PostgreSQL:** Đã sửa `server_default` trên 2 cột `Boolean` của `TenantMembership` trong `backend/models/access_control.py` sang `sa.false()` / `sa.true()` đồng bộ với migration `0018_multitenant_admin_hierarchy.py`.

## 3. Cơ chế khởi tạo tài khoản kiểm thử (không hardcode mật khẩu)
- Khởi tạo Admin hệ thống: `python scripts/create_platform_admin.py` (hoặc `create_admin.bat` / `./create_admin.sh`) — nhập mật khẩu trực tiếp từ bàn phím.
- Khởi tạo bộ tài khoản kiểm thử W10 (`DATA_STEWARD`, `APPROVER`, `AUDITOR`):
  ```bash
  python scripts/seed_w10_test_accounts.py --tenant DEMO_W10 --skip-force-change
  ```
  Mật khẩu mạnh được sinh ngẫu nhiên tại runtime qua `secrets` và chỉ in ra terminal 1 lần, tuyệt đối không commit lên repository.
