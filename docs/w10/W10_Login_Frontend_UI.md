# W10 — Frontend Login UI & Protected Routes

## 1. Thiết kế trang đăng nhập (`frontend/login.html`)
- **Nhận diện SongNhat CRM:** Hiển thị logo chính thức Công ty TNHH TM DV Song Nhật (`/assets/songnhat-logo.png`), tên hệ thống **SongNhat CRM**, thanh menu góc phải (*Giới thiệu · Về chúng tôi · Liên hệ*) với đầy đủ thông tin văn phòng/nhà xưởng/hotline Song Nhật.
- **Thành phần biểu mẫu đầy đủ theo W10 Mục 4:**
  - Trường `Tên đăng nhập hoặc Email` (`#inp-user`, `required`).
  - Trường `Mật khẩu` (`#inp-pass`, `required`, kèm nút hiện/ẩn mật khẩu `togglePw`).
  - Nút đăng nhập (`#btn-submit`) hỗ trợ gửi bằng phím `Enter` và hiển thị Loading State (`Đang xác thực...`) khi chờ Backend.
  - Khung cảnh báo lỗi (`#err-box` / `#err-msg`) phân biệt rõ đăng nhập thất bại (`401`/`429`) và lỗi kết nối hệ thống (Backend Unavailable) — **tuyệt đối không fallback sang Mock**.
  - Luồng đổi mật khẩu bắt buộc lần đầu (`#card-change-pw`) cho tài khoản mới cấp mật khẩu tạm.
- **Bảo mật Frontend:**
  - Đã xóa hoàn toàn mọi tài khoản demo và mật khẩu hardcode khỏi `frontend/login.html`.
  - Không lưu/đưa JWT lên URL, không in JWT ra console/giao diện.

## 2. Tích hợp Protected Routes & Authentication State trên toàn hệ thống
| Trang Frontend | Kiểm soát truy cập khi chưa đăng nhập | Hiển thị User & Role | Đăng xuất & xử lý `401` |
|---|---|---|---|
| `frontend/index.html` (`/` — Steward / Approver / Auditor) | `applyRoleWorkspace()` kiểm tra token + gọi `GET /api/auth/me`; thiếu hoặc `401` → `window.location.replace("/login")`. | Hiển thị `full_name`, `tenant_code`, `roles` thật từ `/api/auth/me`; ẩn hoàn toàn chức năng ngoài role. | Nút Đăng xuất gọi `POST /api/auth/logout` + xóa `localStorage` → `/login`. Wrapper `window.fetch` tự xóa phiên & chuyển `/login` nếu gặp `401`. |
| `frontend/duplicate_review.html` (Steward Review) | `enforceReviewAuthGuard()` (chế độ Live) kiểm tra token + `GET /api/auth/me`; chưa đăng nhập hoặc `401` → chuyển `/login`; Admin/Approver tự chuyển đúng trang của mình. | Hiển thị tên, avatar viết tắt, `tenant_code · roles` thật trên header. | Nút Đăng xuất (`#btn-review-logout`) gọi `POST /api/auth/logout` + xóa token → `/login`. |
| `frontend/admin.html` (`/admin` — Main/Sub Admin) | Kiểm tra token + `/api/auth/me`; non-admin tự chuyển `/`; thiếu/401 → `/login`. | Hiển thị tên Admin, cấp độ Main/Sub Admin, công ty. | Nút Đăng xuất gọi `POST /api/auth/logout` + xóa token → `/login`; gặp `401` tự chuyển `/login`. |

## 3. Thay thế luồng nhập JWT thủ công
- Khung dán JWT thủ công trên `Approver Queue` và nút nhập token QA đã được ẩn trong luồng sử dụng thông thường; toàn bộ request `/api/*` tự động gắn `Authorization: Bearer <JWT>` từ phiên đăng nhập hợp lệ.
