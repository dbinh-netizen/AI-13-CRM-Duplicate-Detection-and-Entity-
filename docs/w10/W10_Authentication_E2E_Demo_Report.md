# W10 — Authentication End-to-End Demo Report

## 1. Phạm vi & Môi trường Demo Live
- **Backend:** FastAPI thật (`uvicorn main:app`), SQLite Alembic head (`0018`), không sử dụng Mock Authentication.
- **Frontend:** `frontend/login.html`, `frontend/index.html`, `frontend/duplicate_review.html`, `frontend/admin.html`.
- **Kiểm chứng tự động E2E:** `tests/test_w10_auth_security_and_browser.py::test_w10_live_browser_auth_e2e` (Playwright Chromium headless chạy trực tiếp trên server Uvicorn thật).

## 2. Kết quả từng bước trong Luồng Demo Tối Thiểu (Mục 9)

| Bước | Hành động Demo | Kết quả quan sát thực tế | Trạng thái |
|---|---|---|---|
| **1** | Mở `/`, `/admin`, `/duplicate_review.html` khi chưa đăng nhập | Cả 3 trang lập tức chuyển hướng về `/login`. | **PASS** |
| **2** | Nhập sai mật khẩu trên `/login` | API trả `401`, hiển thị `#err-box` thông báo chung, giữ nguyên trang `/login`. | **PASS** |
| **3** | Đăng nhập bằng tài khoản **Data Steward** (nhấn `Enter`) | `POST /api/auth/login` trả `200` + JWT, chuyển thẳng vào `/?screen=records`, hiển thị đúng tên & role `DATA_STEWARD`, ẩn hoàn toàn `Approver Queue`. | **PASS** |
| **4** | Tải lại trang (`F5` / `page.reload()`) | Frontend gọi `GET /api/auth/me` khôi phục đúng phiên `DATA_STEWARD` mà không cần đăng nhập lại. | **PASS** |
| **5** | Steward tạo đề xuất ghép cặp; thử gọi API Approver | Steward gửi đề xuất thành công; gọi `GET /api/review/proposals/pending` bị chặn `403`. | **PASS** |
| **6** | Đăng xuất Steward → Đăng nhập tài khoản **Approver** riêng biệt | `POST /api/auth/logout` tăng `token_version` trong DB, xóa phiên, chuyển `/login`. Approver đăng nhập vào thẳng `Approver Queue` (ẩn các chức năng Steward), phê duyệt độc lập (`proposer != approver`) thành công (`200`). | **PASS** |
| **7** | Kiểm tra token đã Logout / hết hạn / bị thu hồi | Dùng JWT cũ của Approver sau Logout hoặc JWT hết hạn gọi `/api/auth/me` & `/api/review/proposals/pending` đều bị chặn `401` ngay tại Backend. | **PASS** |
| **8** | Mô phỏng Backend Unavailable (ngắt kết nối `/api/auth/login`) | Trang `/login` hiển thị lỗi kết nối rõ ràng, không chuyển trang, không fallback sang Mock. | **PASS** |

## 3. Các Blocker minh bạch ghi nhận tại thời điểm Demo
1. **Export Live HTTP API (`POST /api/canonical/export`, `/downloads`):** Đang khóa fail-closed `403 EXPORT_GOVERNANCE_UNAVAILABLE` chờ Backend W09.
2. **Server-side `as_of` trên `/api/canonical/mappings`:** Chưa mở tham số trên Live API (mới kiểm chứng ở tầng DB).
3. **Legacy Optional Auth trên `GET /api/v1/source-records` và `GET /api/candidates`:** Hiện vẫn giữ `resolve_optional_tenant_source_ids()` để tránh gãy các test cũ W05–W07; cần thống nhất với Backend Reviewer thời điểm bật bắt buộc `401` toàn bộ.
*(Lưu ý: PostgreSQL 15.20 runtime verification đã hoàn tất và PASS 100% — xem `W10_Database_Integration_Verification_Report.md`.)*
