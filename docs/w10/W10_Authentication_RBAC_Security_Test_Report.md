# W10 — Authentication, RBAC & Security Test Report

## 1. Tổng hợp kết quả thực thi thực tế
| Bộ kiểm thử | Lệnh chạy | Kết quả | Thời gian |
|---|---|---|---|
| **W10 Security Matrix + Credential Scan + Live Playwright E2E + RFP Multi-tenant** | `pytest tests/test_w10_auth_security_and_browser.py tests/test_rfp_auth_multitenant.py -v` | **5 / 5 PASSED** | 28.62s |
| **W06 Review & Approval API** | `pytest tests/test_w06_review_approval_api.py` | **PASSED** | (trong tổ hợp 102/103) |
| **W07 Canonical Registry API & Stage 2 Security** | `pytest tests/test_w07_canonical_registry_api.py tests/test_w07_stage2_security_and_safety.py` | **PASSED** (đã xác nhận thêm 2/2 pre-0014 schema tests) | 6.82s |
| **W08 Reversible Resolution API & Temporal/Batch Reversal** | `pytest tests/test_w08_reversible_resolution_api.py tests/test_w08_temporal_reversal_persistence.py tests/test_w08_batch_reversal_persistence.py` | **PASSED** | (trong tổ hợp 102/103) |

## 2. Ma trận 17 kịch bản bảo mật W10 Mục 7 (Tất cả đã kiểm chứng tự động)

| # | Kịch bản kiểm thử | Phạm vi | Kết quả mong đợi | Trạng thái |
|---|---|---|---|---|
| 1 | **Valid Login** | API + Playwright Browser | Đăng nhập thành công, trả JWT, `last_login_at`, chuyển đúng workspace | **PASS** |
| 2 | **Invalid Password** | API + Playwright Browser | Trả `401`, hiển thị `#err-box`, ở lại `/login` | **PASS** |
| 3 | **Invalid Account** | API | Trả `401` với thông báo giống hệt sai mật khẩu (anti-enumeration) | **PASS** |
| 4 | **Empty Credentials** | API + HTML5 | Backend trả `422`; Frontend chặn submit bằng `required` | **PASS** |
| 5 | **Brute-force (Sai liên tiếp)** | API | 5 lần sai liên tiếp trong 15 phút → `429 LOGIN_RATE_LIMITED` + ghi `AUTH_LOGIN_LOCKED` | **PASS** |
| 6 | **Disabled Account** | API | Bị chặn `401` khi login và JWT cũ bị chặn `401` ngay lập tức trên `/me` & `/api/candidates/{id}` | **PASS** |
| 7 | **Missing Token** | API | Trả `401` trên `/api/auth/me`, `/api/review/proposals/pending`, `/api/intake/batches`, `/api/canonical/entities` | **PASS** |
| 8 | **Invalid / Tampered Token** | API | JWT sai định dạng hoặc bị sửa chữ ký → `401` | **PASS** |
| 9 | **Expired Token** | API | JWT `exp` quá hạn → `401` trên `/api/auth/me` & `/api/review/proposals/pending` | **PASS** |
| 10 | **Unauthorized Role** | API | Steward gọi Approver Queue (`403`), Approver upload CSV (`403`), Admin đọc Intake (`403`) | **PASS** |
| 11 | **Revoked Role / Scope** | API | Thu hồi user/role giữa phiên → JWT cũ bị từ chối `401` ngay lập tức | **PASS** |
| 12 | **Direct Protected Page Access** | Playwright Browser | Truy cập thẳng `/`, `/admin`, `/duplicate_review.html` khi chưa login → tự chuyển `/login` | **PASS** |
| 13 | **Page Reload** | Playwright Browser | F5 sau khi đăng nhập khôi phục đúng phiên `DATA_STEWARD` qua `GET /api/auth/me` | **PASS** |
| 14 | **Logout** | API + Playwright Browser | `POST /api/auth/logout` tăng `token_version`; JWT cũ gọi lại `/me` & `/api/review/proposals/pending` bị `401`; FE quay lại `/login` | **PASS** |
| 15 | **Self-Approval** | API | User có cả 2 role tự duyệt đề xuất của chính mình → bị chặn `403`; Approver độc lập duyệt thành công (`200`) | **PASS** |
| 16 | **Unauthorized Export** | API | `POST /api/canonical/export` & `GET /api/canonical/downloads` fail-closed `403` | **PASS** |
| 17 | **Credential Exposure & Backend Unavailable** | Static Scan + Playwright Browser | 0 mật khẩu hardcode trong 4 file HTML, 0 `password_hash` trong API; khi ngắt mạng `/api/auth/login` hiển thị lỗi rõ ràng, không fallback Mock | **PASS** |
