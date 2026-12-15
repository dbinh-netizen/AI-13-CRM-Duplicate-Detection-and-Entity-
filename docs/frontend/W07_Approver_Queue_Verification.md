# W07 Approver Queue Verification (KAN-80)

## Part 1B runtime follow-up (2026-12-15)

- Used the integrated frontend and FastAPI service on `127.0.0.1:8765`, backed by an isolated SQLite database migrated to Alembic `head`. The database held three candidate fixtures and zero canonical entities.
- Clicked the Dashboard Steward Review button for an ACCOUNT candidate. It opened the exact UUID and source key pair in `duplicate_review.html` with `mode=live` and `return_to=approver`.
- The review page loaded protected source details and evidence with the existing Steward bearer token. Without a token, the detail panel stayed hidden and the page reported that authorization was required.
- Sent one `RELATED` proposal with the supported `PARENT_SUBSIDIARY` relationship. The existing Maker endpoint returned success; the page displayed its proposal/task identifiers. The page did not write to its mock proposal storage.
- Returned through the internal Dashboard link with `?screen=approver`; the Approver Queue loaded the pending proposal. No adjudication or activation action was taken in this browser run.
- A second fixture verified CONTACT display and neutral `NAME_MISSING`. A blocked ACCOUNT fixture displayed `BLOCKS_SAME_ENTITY` and disabled the `same` decision. Deliberately mismatched candidate/source parameters hid the detail instead of selecting another pair.
- Blocking `/api/candidates` at the browser network layer produced an API error state, an empty live queue, and no mock records. Explicit `mode=mock` still displayed the labeled local demo.
- Final real-backend authorization checks used a no-role token: candidate detail returned `403`, remained hidden, and the page showed the forbidden state. An `APPROVER` token could read details but the Maker proposal endpoint returned `403`; no proposal success state appeared.

This follow-up verifies the Steward-to-pending-Approver-Queue handoff, not independent approval or canonical activation. The canonical list returned an empty DATABASE result; Detail and Lookup routes remain absent from runtime OpenAPI.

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
