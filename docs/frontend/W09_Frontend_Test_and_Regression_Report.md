# W09 Frontend Test & Regression Report (KAN-94)

- **Ngày thực hiện:** 2026-12-26
- **Baseline:** `main` @ `f0859fe` (migration `0016` đã apply bằng `python -m alembic upgrade head`)
- **Môi trường:** Windows 11, Python `3.12.10`, `pytest 8.3.3`, `playwright 1.66.1` (Chrome Headless), FastAPI Uvicorn chạy trực tiếp `main:app` + `frontend/index.html`.
- **Lệnh kiểm thử tổng hợp:**
```bash
CHROME_PATH="C:\Program Files\Google\Chrome\Application\chrome.exe" python -m pytest tests/test_w08_frontend_browser.py tests/test_w09_frontend_browser.py -v
```
- **Kết quả tổng hợp:** **22 / 22 PASSED (`0 failed`)** + `node --check` trên toàn bộ JavaScript của `frontend/index.html` trả về **`RC = 0`**.

## 1. Kết quả Retest tồn đọng W08 (`tests/test_w08_frontend_browser.py` — 14/14 PASSED)
- Toàn bộ **14/14 test W08** trên `main` (`f0859fe`) đều **PASSED** (bao gồm `test_unauthenticated_real_api`, `test_mock_preview_and_reason`, `test_stale`, `test_roles_and_independence`, `test_correction_never_posts_to_w06`, `test_metadata_only`, `test_edit_invalidates_confirmation`, 4 test `test_live_w06_response_contract[*]`, `test_invalid_response_and_conflict`, `test_real_w06_proposal_and_independent_approval`, `test_live_lost_blocker_shows_reason_and_never_posts_proposal`).
- **Tồn đọng / Blocker W08 được xác nhận:** Correction Approval Live API (`GET /api/review/corrections/pending`, `POST /api/review/corrections/{proposal_id}/adjudicate`) và `GET /api/canonical/entities/{canonical_id}/history` vẫn đang ở **PR #33** (`feat/backend-w08-reversible-resolution`, chưa merge vào `main`).

## 2. Kết quả Browser Regression & Security Tests W09 (`tests/test_w09_frontend_browser.py` — 8/8 PASSED)

| # | Test Case | Nhóm | Nội dung xác minh trên trình duyệt thật | Kết quả |
|---|---|---|---|---|
| 1 | `test_w09_success_lookup_by_code_provenance_and_redirect_info` | **Success Path** | Tra cứu theo `canonical_code` (`/entities/by-code/{code}` + `/provenance`), hiện `redirect_info` (`auto_followed = false`), `retirement_reason`, field provenance `metadata_only=true`, và `0 dòng` Current Crosswalk với thực thể `RETIRED`. | **PASSED** |
| 2 | `test_w09_success_source_tuple_lookup_temporal_crosswalk_and_as_of` | **Success Path** | Tra cứu tuple (`CRM_A`, `ACCOUNT`, `ACC-100`) tách chính xác `1 dòng` Current Usable (`CAN-ACC-100`, `ver-100-v2`, `dec-cur-100`) và `3 dòng` Historical/Non-Usable (`SUPERSEDED`, `HELD`, `RETRACTED`); lọc `as_of` loại trừ `HELD` theo Annex C. | **PASSED** |
| 3 | `test_w09_success_versioned_export_manifest_and_superseded_warning` | **Success Path** | Render đầy đủ 7 nhóm trường Export Manifest (`Export ID`, `Creation/Extraction Time`, `Mapping Versions`, `Permitted Audience`, `Source Coverage`, `Unresolved Count`, `Export/Superseded Status`) và bật cảnh báo đỏ khi có export `SUPERSEDED`. | **PASSED** |
| 4 | `test_w09_failure_real_live_api_export_403_and_lookup_401_no_mock_fallback` | **Failure Path (Real FastAPI)** | Không dùng mock route: Lookup không JWT nhận `401` thật từ FastAPI; Request Export nhận `403 EXPORT_GOVERNANCE_UNAVAILABLE` thật từ FastAPI; không fallback sang Mock. | **PASSED** |
| 5 | `test_w09_failure_lookup_404_and_409_conflict_handling` | **Failure Path** | Xử lý rõ ràng `HTTP 404 ENTITY_NOT_FOUND` và `HTTP 409 MULTIPLE_ACTIVE_MEMBERSHIPS`, không hiển thị dữ liệu giả. | **PASSED** |
| 6 | `test_w09_security_mock_blocks_export_and_never_mixes_live_and_mock` | **Security** | Chế độ Mock vô hiệu hóa toàn bộ nút Export (`disabled`) kèm cảnh báo cấm tạo CSV Mock; đổi qua lại Live <-> Mock xóa sạch kết quả cũ, không trộn lẫn dữ liệu. | **PASSED** |
| 7 | `test_w09_security_held_and_stale_never_treated_as_current_usable_identity` | **Security** | Membership `HELD` và `has_stale_source_since_activation=true` không bao giờ xuất hiện trong Current Usable Crosswalk (`0 dòng`) và Lookup báo rõ *Không có identity hiện tại khả dụng*. | **PASSED** |
| 8 | `test_w09_security_restricted_scope_403_and_no_crm_writeback` | **Security** | Scope `access_label` bị từ chối `403 ACCESS_SCOPE_DENIED` không rò rỉ dữ liệu; màn hình không chứa bất kỳ nút/chức năng CRM Writeback nào. | **PASSED** |
