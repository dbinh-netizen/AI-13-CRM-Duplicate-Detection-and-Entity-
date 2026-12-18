# W08 PostgreSQL Runtime Verification Report (0015 & 0016)

**Target Engine:** PostgreSQL 15 (`postgres:15-alpine`, ephemeral CI container trong job `postgres-w06-governance`)  
**Verification Suite:** `.github/verification/test_postgresql_w06.py` & `.github/verification/verify_postgresql_w06.py`

## 1. Bằng chứng kiểm chứng Migration 0015 trên PostgreSQL 15 (PR #28 / `main`)
- Job CI **`W05 Integration & Test CI / postgres-w06-governance`** trên PR #28 (`66cb290`) đã chạy PASS trên `postgres:15-alpine`:
  - `PG28-01`..`PG28-05` (`test_pg28_upgrade_and_guard`, `test_pg28_duplicate_preflight`, `test_pg28_scope_defaults_and_history`, `test_pg28_registry_activation`, `test_pg28_non_admin_roundtrip`): kiểm chứng `0014 -> 0015 -> 0014 -> 0015`, bảo toàn `trg_source_record_versions_immutable_raw`, `excl_canonical_membership_no_overlap` (`btree_gist`), và dữ liệu `retention_policies`.
  - Xác nhận role `ADMINISTRATOR` không còn quyền ghi dữ liệu nghiệp vụ và bị từ chối `HTTP 403` khi cố kích hoạt Canonical Entity.
  - Các bài test `test_pg28_*` đã được pin tường minh tại revision `"0015"` để không bị ảnh hưởng khi HEAD tiến lên `"0016"`.

## 2. Bổ sung kiểm chứng Migration 0016 trên PostgreSQL 15 (`PG-W08-01` & `PG-W08-02`)
Đã bổ sung và đăng ký vào `PLAN` trong `.github/verification/verify_postgresql_w06.py` hai bài test PostgreSQL 15 chuyên biệt:
1. **`PG-W08-01` (`test_w08_postgresql_0016_reversal_and_lifecycle_triggers`):**
   - Kiểm chứng upgrade `0016` và clean roundtrip `0016 -> 0015 -> 0016` trên PostgreSQL 15.
   - Kiểm chứng 7 trigger PL/pgSQL:
     - `trg_prevent_canonical_redirect_cycle` (kèm `pg_advisory_xact_lock(7080016)` chống race cycle ở `READ COMMITTED`) → chặn vòng lặp `CANONICAL_REDIRECT_CYCLE`.
     - `trg_prevent_canonical_id_reactivation` → chặn `RETIRED -> ACTIVE` (`CANONICAL_ID_NON_REUSE`).
     - `trg_prevent_canonical_id_mutation` → chặn sửa `canonical_code` (`CANONICAL_ID_IMMUTABLE`).
     - `trg_prevent_canonical_entity_delete` → chặn xóa vật lý `canonical_entities` (`CANONICAL_ID_NON_REUSE`).
     - `trg_prevent_usable_membership_on_inactive_canonical` → chặn gắn `USABLE` membership vào thực thể `RETIRED` (`CANONICAL_ID_NON_REUSE`).
     - `trg_prevent_relationship_physical_delete` → chặn xóa vật lý `entity_relationships` (`TEMPORAL_HISTORY_PROTECTED`).
     - `trg_prevent_incomplete_run_complete` → chặn `COMPLETED` trên `matching_runs` khi `run_sources.is_complete = FALSE` (`INCOMPLETE_RUN_VIOLATION`).
2. **`PG-W08-02` (`test_w08_postgresql_0016_temporal_reversal_and_downgrade_guard`):**
   - Thực thi `TemporalReversalPersistence.apply_temporal_correction` (`SPLIT` với `pg_advisory_xact_lock` + `SELECT ... FOR UPDATE`, vô hiệu hóa `CanonicalField` theo provenance, chuyển thực thể rỗng sang `SPLIT`, chặn xóa vật lý `canonical_memberships`).
   - Kiểm chứng `_preflight_downgrade` từ chối `downgrade 0015` khi `changed_mapping_manifests` đang có dữ liệu lịch sử (bảo toàn 100% dữ liệu).

## 3. Ghi chú trung thực về môi trường thực thi
- Trên máy cục bộ Windows hiện tại: đã chạy kiểm chứng `python .github/verification/verify_postgresql_w06.py --check-plan` xác nhận toàn bộ test plan PostgreSQL thu thập hợp lệ 100%, và chạy thực thi đầy đủ trên SQLite.
- Runtime container `postgres:15-alpine` cho `PG-W08-01` & `PG-W08-02` được thực thi tự động trên GitHub Actions (`W05 Integration & Test CI / postgres-w06-governance`, `postgres-intake-concurrency`, `verify-integration`) ngay khi push lên nhánh `feat/w08-db-temporal-reversal-persistence`.
