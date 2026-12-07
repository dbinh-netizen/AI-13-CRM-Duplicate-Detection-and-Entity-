## [W06][DEVOPS] Chuẩn hóa môi trường tích hợp & Access Control cho Review

### Thay đổi chính
- Thêm tài liệu chuẩn hóa môi trường tích hợp `docs/devops/W06_Integration_Environment.md` (xác nhận migration `0011`, API base URL, Mock vs Live API, tài khoản RBAC).
- Cập nhật `.env.example` và `README.md` với hướng dẫn tái hiện môi trường từng bước.
- Bổ sung `tests/test_access_control_w06.py` kiểm thử phân quyền Steward, Approver, Admin, thu hồi quyền và chống bypass quy trình.
- Cập nhật `.github/workflows/ci-integration.yml` chạy bước `Run W06 Access Control & Security Tests`.

### Checklist
- [x] Không commit credentials hoặc dữ liệu khách hàng thật.
- [x] `alembic upgrade head` thành công trên PostgreSQL 15.
- [x] CI pipeline pass toàn bộ regression & access control tests.
