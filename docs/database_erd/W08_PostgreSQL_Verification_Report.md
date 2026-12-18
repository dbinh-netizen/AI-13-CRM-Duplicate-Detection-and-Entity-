# W08 PostgreSQL Runtime Verification Report (0015 & 0016)

**Target Engine:** PostgreSQL 15 (`postgres:15-alpine`, ephemeral CI container trong job `postgres-w06-governance`)  
**Verification Suite:** `.github/verification/test_postgresql_w06.py` & `.github/verification/verify_postgresql_w06.py`

## 1. Bằng chứng kiểm chứng Migration 0015 trên PostgreSQL 15 (từ PR #28 / `main`)
- Job CI **`W05 Integration & Test CI / postgres-w06-governance`** trên PR #28 (`66cb290`) đã chạy thành công trên `postgres:15-alpine`:
  - `test_pg28_non_admin_roundtrip`: kiểm chứng `0014 -> 0015 -> 0014 -> 0015`, bảo toàn `trg_source_record_versions_immutable_raw`, `excl_canonical_membership_no_overlap` (`btree_gist`), và dữ liệu `retention_policies`.
  - Xác nhận role `ADMINISTRATOR` không còn quyền ghi dữ liệu nghiệp vụ và bị từ chối `HTTP 403` khi cố kích hoạt Canonical Entity.
  - Xác nhận tương thích hoàn toàn với các bài kiểm thử di trú lịch sử `0012 -> 0013 -> 0014` (`postgres-intake-concurrency` & `postgres-w06-governance`).

## 2. Bổ sung kiểm chứng Migration 0016 trên PostgreSQL 15 (W08)
Đã bổ sung test **`test_w08_postgresql_0016_reversal_and_lifecycle_triggers`** vào `.github/verification/test_postgresql_w06.py`:
1. Chạy `alembic upgrade 0016` trên PostgreSQL 15 và xác nhận bảng `changed_mapping_manifests` tồn tại.
2. Kiểm chứng trigger PL/pgSQL **`trg_prevent_canonical_redirect_cycle`** chặn vòng lặp redirect `e1 -> e2 -> e1` với lỗi `CANONICAL_REDIRECT_CYCLE`.
3. Kiểm chứng trigger PL/pgSQL **`trg_prevent_canonical_id_reactivation`** chặn khôi phục `RETIRED -> ACTIVE` với lỗi `CANONICAL_ID_NON_REUSE`.
4. Kiểm chứng trigger PL/pgSQL **`trg_prevent_canonical_entity_delete`** chặn xóa vật lý `canonical_entities` với lỗi `CANONICAL_ID_NON_REUSE`.
5. Kiểm chứng khả năng rollback an toàn **`0016 -> 0015 -> 0016`** (drop/recreate triggers, functions và bảng `changed_mapping_manifests` sạch sẽ).

## 3. Ghi chú môi trường chạy thực tế
- Môi trường cục bộ Windows dùng SQLite cho phát triển nhanh; toàn bộ bài kiểm thử PostgreSQL 15 được thực thi tự động bởi GitHub Actions workflow `.github/workflows/ci-integration.yml` ngay khi mở PR nhánh `feat/w08-db-temporal-reversal-persistence`.
