# W07 Approver Queue Verification (KAN-80)

- **Ngày kiểm thử:** 2026-12-11 16:02:44 UTC
- **Tài khoản kiểm thử DB:** Approver=`approver_01` (in_db=True), Steward=`steward_01` (in_db=True)
- **Endpoint trên `main`:** `GET /api/review/proposals/pending`, `GET /api/review/queue`, `GET /api/review/tasks/{task_id}/proposal`, `POST /api/review/tasks/{task_id}/adjudicate` (PR #20 đã merge)

## 1. Ma trận kiểm thử API & Trạng thái lỗi

| Ca kiểm thử | Endpoint & Điều kiện | HTTP thực tế | Kết quả mong đợi | Trạng thái |
| :--- | :--- | :---: | :--- | :---: |
| Không có Bearer JWT | `GET /api/review/proposals/pending` (no auth) | `401` | `401 Unauthorized` — hiển thị màn khóa, không fallback Mock | **PASS** |
| Sai quyền (Steward gọi Pending) | `GET /api/review/proposals/pending` (`DATA_STEWARD`) | `403` | `403 Forbidden` (hoặc theo RBAC Backend) | **RECORDED** |
| Đúng quyền Approver | `GET /api/review/proposals/pending` (`APPROVER`) | `200` | `200 OK` — đọc proposal đã lưu từ Steward (`1` mục chờ duyệt) | **PASS** |
| Adjudicate thiếu JWT | `POST /api/review/tasks/{id}/adjudicate` (no auth) | `401` | `401 Unauthorized` — không hiển thị thành công giả | **PASS** |
| Adjudicate sai quyền | `POST /api/review/tasks/{id}/adjudicate` (`DATA_STEWARD`) | `403` | `403 Forbidden` — chặn Steward tự duyệt | **PASS** |
| Invalid State / Non-existent | `POST /api/review/tasks/{id}/adjudicate` (task RESOLVED REV-W06-001) | `409` | `400/404/409` — báo lỗi rõ ràng trên UI, không cập nhật giả | **PASS** |

## 2. Kiểm tra luồng giao diện & Kết nối Steward Review

- **Proposal Detail & Evidence Detail:** Drawer `Approver Evidence & Adjudication` hiển thị đủ Raw A/B, danh sách bằng chứng Backend (`POSITIVE`/`NEGATIVE`/`CONFLICT`), cảnh báo `Stale Evidence` và `Identifier Conflict`, nhãn `Chờ phê duyệt • is_active = false`.
- **Approve / Reject + Reason:** Gọi trực tiếp `POST /api/review/tasks/{task_id}/adjudicate`; khi API thất bại, giao diện giữ nguyên lỗi Backend và không báo thành công.
- **Kết nối Steward Review ↔ Approver Queue:** Nút `Mở trang Steward Review` đã bỏ chặn W05 (`KAN-53`), truyền đúng `id`, `source_a`, `source_b`, `mode`, `return_to=approver` sang `/duplicate_review.html`, và tự tải lại Approver Queue khi người dùng quay về tab.
