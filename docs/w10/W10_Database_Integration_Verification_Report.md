# W10 — Database Integration & Verification Report (W08–W09 Retest)

## 1. Kết quả Retest tổng hợp trên Baseline W10 (Migration 0018 + Auth)
Đã chạy tổ hợp 9 file kiểm thử hồi quy DB & API (`test_w06_review_approval_api.py`, `test_w07_canonical_registry_api.py`, `test_w07_stage2_security_and_safety.py`, `test_w08_reversible_resolution_api.py`, `test_w08_temporal_reversal_persistence.py`, `test_w08_batch_reversal_persistence.py`, `test_w09_lookup_crosswalk_export_persistence.py`, `test_w06_postgresql_config.py`, `test_postgresql_trigger_revision_guard.py`):

- **Tổng số test PASSED:** **103 / 103 PASSED** (đã vá tương thích ngược pre-0015 schema trong `get_current_user()` và cập nhật `test_w09_01_schema_0017_stability_no_duplicate_tables_or_migrations` để xác nhận chính xác baseline `0017` + 3 bảng multi-tenant của migration `0018`: tổng 47 bảng, 0 bảng trùng lặp).

## 2. Kiểm chứng chi tiết Mục 8.1 & 8.2

| Hạng mục kiểm chứng | Tầng kiểm chứng | Trạng thái | Chi tiết / Blocker |
|---|---|---|---|
| **Canonical Lookup & Provenance** (`entities`, `by-code`, `mappings`, `provenance`) | API + DB (`test_w07_*`, `test_w09_*`) | **PASS** | Phân biệt `ACTIVE_USABLE`, `HELD`, `STALE`, `SUPERSEDED`, `RETRACTED`; bảo toàn `source_record_version_id` & `approval_reference`. |
| **Current & Historical Membership (SCD2)** | DB (`test_w08_temporal_*`, `test_w09_*`) | **PASS** | Đảm bảo tối đa 1 active membership tại mỗi thời điểm, chặn temporal overlap. |
| **Historical Lookup theo `as_of`** | DB query (`test_w09_*`) / Live API | **PARTIAL (Blocker API)** | Tầng DB query `as_of` **PASS**; tham số server-side `as_of` trên `GET /api/canonical/mappings` chưa mở trong `canonical_routes.py`. |
| **Approved Crosswalk CSV, Export Manifest & Supersession** | DB/Persistence (`test_w09_*`) / Live API | **PARTIAL (Blocker API)** | Tầng DB Persistence **PASS** (chặn mapping `HELD`/`STALE`, nhận diện export `SUPERSEDED`); tầng HTTP Live API (`POST /api/canonical/export`, `GET /api/canonical/downloads`) đang fail-closed `403 EXPORT_GOVERNANCE_UNAVAILABLE` chờ Backend W09. |
| **Concurrency & Transaction Safety** (Concurrent Export/Split/Unlink/Correction, Duplicate Activation, Rollback) | DB (`test_w08_*`, `test_w09_*`) | **PASS** | Rollback toàn bộ khi lỗi transaction, chặn kích hoạt trùng lặp, không làm mất dữ liệu nguồn hay lịch sử export. |
| **Canonical ID Stability & Immutability** | DB (`test_w07_*`, `test_w08_*`) | **PASS** | Không tái sử dụng Canonical ID đã retire, không có CRM Writeback. |

## 3. PostgreSQL Runtime Verification (Mục 8.3 & AC #16) — ĐÃ HOÀN TẤT TRÊN POSTGRESQL 15.20 THẬT
- **Môi trường kiểm chứng thật:** Docker `postgres:15-alpine` (`PostgreSQL 15.20 on x86_64-pc-linux-musl, compiled by gcc 15.2.0, 64-bit`), driver `psycopg2 2.9.13`.
- **Alembic Migration Upgrade & Roundtrip trên PostgreSQL 15.20:**
  - `alembic upgrade head` (`0001 → 0018`): **PASS** (`0018 (head)`).
  - `alembic downgrade 0017` → `alembic upgrade head`: **PASS** (xác nhận migration `0018` nâng/hạ sạch sẽ trên PostgreSQL).
- **Sửa lỗi kiểu Boolean cho PostgreSQL:** Đã chuyển `server_default=text("0")` / `text("1")` sang `false()` / `true()` trong `backend/models/access_control.py`.
- **W10 Auth, RBAC, Revocation & Maker–Checker Runtime trên PostgreSQL 15.20 (`scripts/verify_postgresql_w10_auth.py`):**
  - **PASS 8 / 8 nhóm kiểm tra (0 lỗi):** Anti-enumeration `401`, Brute-force lockout `429`, Disabled Account `401`, Valid Login + `last_login_at`, Missing/Expired/Tampered JWT `401`, Role isolation `403`, Self-Approval bị chặn `403` + Independent Approval `200`, Server-side Logout thu hồi JWT trên `/api/auth/me` & `/api/review/proposals/pending` (`401`), và lưu `AuditEvent` trên PostgreSQL 15.20.
- **Tích hợp CI:** Đã bổ sung bước `Verify W10 Auth, RBAC & Maker-Checker on PostgreSQL` vào `.github/workflows/ci-integration.yml`.
- **Kiểm chứng cấu hình & guard tự động:** `test_w06_postgresql_config.py` và `test_postgresql_trigger_revision_guard.py` **PASSED**.
