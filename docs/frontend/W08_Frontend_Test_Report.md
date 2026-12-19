# W08 Frontend Browser Test Report (KAN-86)

- **Ngày thực hiện:** 2026-12-19
- **Môi trường:** Windows 11, Python `3.12.10`, `pytest 8.3.3`, `playwright 1.66.1` (Chromium Headless), FastAPI Uvicorn server chạy trực tiếp `main:app` + `frontend/index.html`.
- **File kiểm thử:** `tests/test_w08_frontend_browser.py`
- **Lệnh chạy:** `python -m pytest tests/test_w08_frontend_browser.py -v`
- **Kết quả tổng hợp:** **6 / 6 PASSED (`0 failed`, thời gian `12.52s`)** + `node --check` trên toàn bộ JS của `frontend/index.html` trả về **`RC = 0`**.

## Bảng kết quả Browser Test (Success Paths & Failure Paths)

| # | Test Case | Nhóm | Nội dung xác minh trên trình duyệt thật | Kết quả |
|---|---|---|---|---|
| 1 | `test_w08_success_correction_queue_before_after_and_confirmation` | **Success Path** | Hiển thị đủ 3 loại `SPLIT`, `UNLINK`, `CORRECTION`; mở Before/After Visualization có nhãn `PREVIEW — Chưa kích hoạt` và `MUST_NOT_MERGE`; chặn gửi khi thiếu `decision_reason`; hiện Confirmation 2 bước; chỉ gọi `POST /adjudicate` sau khi bấm xác nhận gửi. | **PASSED** |
| 2 | `test_w08_success_canonical_membership_history_9_columns_and_privacy` | **Success Path** | Tải danh sách & chi tiết Canonical Entity từ API (`metadata_only: true`); render chính xác đủ **9 cột** (`Canonical ID`, `Source Key`, `Record Version`, `Valid From`, `Valid To`, `Decision Time`, `Decision Reason`, `Membership Status`, `Approval Reference`); hiển thị trạng thái `USABLE` / `SUPERSEDED` và không lộ raw PII. | **PASSED** |
| 3 | `test_w08_failure_unauthenticated_401_no_mock_fallback` | **Failure Path** | Không gắn JWT → gọi thẳng Live FastAPI thật (`GET /api/review/proposals/pending`) trả `HTTP 401`; giao diện khóa màn hình Unauthorized và **không tự fallback sang Mock**. | **PASSED** |
| 4 | `test_w08_failure_steward_cannot_self_approve_on_ui` | **Failure Path** | Gắn JWT role `DATA_STEWARD` → UI hiển thị cảnh báo `#w08-rbac-lock-box`, vô hiệu hóa radio `APPROVE`, `REJECT` và nút `Xác nhận Quyết định Approver`. | **PASSED** |
| 5 | `test_w08_failure_stale_decision_ui_disables_approve_and_reloads` | **Failure Path** | Proposal gắn `is_evidence_stale=true` và `is_membership_stale=true` → hiển thị đủ 2 cảnh báo, thông báo yêu cầu tạo proposal mới/review lại, **vô hiệu hóa `APPROVE`**, và bấm `Tải lại dữ liệu mới nhất` gọi lại API thực tế. | **PASSED** |
| 6 | `test_w08_failure_backend_409_error_never_shows_success` | **Failure Path** | Backend trả `HTTP 409` (`STALE_MEMBERSHIP`) → hiển thị nguyên văn lỗi trong `#approver-modal-feedback`, giữ nguyên Modal mở, không báo thành công và không tự thay đổi active membership. | **PASSED** |

## Ghi chú phạm vi tích hợp
- Test #3 chạy hoàn toàn không mock đối với FastAPI thật trên cổng local.
- Các test W08 payload (`SPLIT`/`UNLINK`/`CORRECTION` và `CanonicalEntityDetailResponse` mẫu) dùng `page.route` để xác minh chặt chẽ hợp đồng Frontend–Backend trong khi Backend W08 (DB `0016`) chưa merge vào `main`; cần chạy lại E2E không intercept ngay sau khi Backend W08 merge.
