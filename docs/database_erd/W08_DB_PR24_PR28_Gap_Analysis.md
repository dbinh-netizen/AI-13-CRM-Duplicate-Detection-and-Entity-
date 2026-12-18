# W08 DB Gap Analysis: PR #24 (W07) & PR #28 (Migration 0015)

**Ngày đánh giá:** 2026-12-18  
**Baseline:** `main` (`66cb290`) — Alembic `0001` → `0015` → nâng cấp `0016` (nhánh `feat/w08-db-temporal-reversal-persistence`)

## 1. Bảng Gap Analysis PR #24 & PR #28 đối chiếu RFP và yêu cầu W08

| STT | Hạng mục | Hiện trạng sau PR #24 (`0014`) & PR #28 (`0015`) | Khoảng trống (Gap) phát hiện | Xử lý tại W08 (`0016` + Persistence Interface) |
|---|---|---|---|---|
| 1 | **Temporal Non-Overlap (`0014`)** | Đã có `uq_active_canonical_membership`, 2 trigger SQLite (`trg_prevent_membership_temporal_overlap_*`) và `EXCLUDE USING gist` trên PostgreSQL. | Chưa chặn xóa vật lý (`DELETE`) trên `canonical_memberships` để bảo vệ lịch sử liên kết khi correction. | Thêm trigger `trg_prevent_membership_physical_delete` trên cả SQLite & PostgreSQL (`0016`). |
| 2 | **Canonical ID Lifecycle (`0014`)** | Đã có `chk_canonical_no_self_redirect` chặn self-redirect `A -> A`. | Chưa chặn **redirect cycle nhiều bước** (`A -> B -> A`, `A -> B -> C -> A`), chưa chặn **tái kích hoạt ID đã `RETIRED`**, chưa chặn **xóa vật lý** `canonical_entities`. | Thêm 3 trigger ở `0016`: `trg_prevent_canonical_redirect_cycle` (Recursive CTE), `trg_prevent_canonical_id_reactivation`, `trg_prevent_canonical_entity_delete`. |
| 3 | **Changed Mapping Manifest (`REV 07`)** | Đã có `export_jobs.superseded_by_job_id` và `export_manifest_items.is_superseded` (`0012`). | Chưa có bảng lưu chi tiết delta mapping cũ → mới khi Split/Unlink/Hold/Retire để thông báo đính chính cho bản export bị `SUPERSEDED`. | Tạo bảng `changed_mapping_manifests` (`0016`) + ORM `ChangedMappingManifest`. |
| 4 | **Incomplete Run Guard (`DAT 03`, `MAT 08`)** | `0015` đã thêm `HELD` và `chk_match_run_no_complete_on_breach` + `uq_run_source_per_system`. | Chưa chặn `matching_runs.status = 'COMPLETED'` khi có `run_sources.is_complete = FALSE`. | Thêm trigger `trg_prevent_incomplete_run_complete` (`0016`). |
| 5 | **Temporal Reversal Persistence Interface** | Chưa có lớp persistence dùng chung cho Backend khi triển khai Split/Unlink/Correction. | Backend dễ gặp race condition, stale mapping, hoặc tự ý chọn Canonical ID sống sót nếu tự thao tác ORM rời rạc. | Cung cấp `backend/canonical/reversal_persistence.py` (`TemporalReversalPersistence`) với locking, savepoint rollback, idempotency và historical query. |
| 6 | **Legacy Hygiene** | File `backend/models.py` (3 bảng cũ) tồn tại song song với package `backend/models/`. | Gây nhầm lẫn khi đọc code dù bị package che khuất. | Đã xóa `backend/models.py`. |
| 7 | **Bảo toàn tương thích CI `0012`/`0013`/`0014`** | `0015` đã tách bảng 1:1 (`user_security_states`, `deletion_erasure_metadata`) để không làm vỡ test lịch sử. | Mọi thay đổi ở `0016` tuyệt đối không thêm cột vào bảng lõi cũ và không sửa 4 dòng retention `0009` để bảo toàn `test_pg28_non_admin_roundtrip`. | Đã giữ nguyên cấu trúc bảng cũ và kiểm chứng roundtrip `0015 <-> 0016`. |

## 2. Các hạng mục giữ nguyên có chủ đích (Out-of-scope DB W08)
- **3 bảng `legacy_*`**: Giữ nguyên vì các bài test hồi quy `0008`, `test_w06_review_persistence.py`, `test_w07_canonical_entity_registry.py` đang kiểm chứng sự tồn tại.
- **API nghiệp vụ Split/Unlink/Export HTTP**: Thuộc trách nhiệm Backend; DB chỉ cung cấp persistence interface và tài liệu tích hợp.
