# W07 DATABASE VERIFICATION REPORT
## SongNhat CRM Duplicate Detection & Entity Resolution System

**Milestone:** `[W07][DB]` Xác minh nền tảng Database W05–W06 & Phát triển Canonical Entity Registry  
**Nhánh Git:** `feat/w07-db-canonical-entity-registry`  
**Phiên bản Schema chính thức:** Alembic Revision **`0014 (head)`**  
**Ngày kiểm chứng:** 10/12/2026  

---

## 1. Xác minh Baseline W05–W06 & Migration Runtime (`BLK-PM-02`)

### 1.1. Chuỗi Alembic Migration & Kiểm tra Schema Drift
- **Chuỗi Migration đầy đủ:** `<base> -> 0001 -> 0002 -> 0003 -> 0004 -> 0005 -> 0006 -> 0007 -> 0008 -> 0009 -> 0010 -> 0011 -> 0012 -> 0013 -> 0014 (head)` (single head, không phân nhánh).
- **`python -m alembic current`:** `0014 (head)`.
- **`python -m alembic check`:** `No new upgrade operations detected.` (0 sai lệch giữa SQLAlchemy ORM Models và Database).
- **Tổng số bảng:** **37 bảng** (33 bảng nghiệp vụ cốt lõi + 3 bảng `legacy_*` + 1 bảng `alembic_version`).
- **Tổng số SQL Immutability Triggers:** **6 triggers** (bảo vệ `source_records.record_payload`, `source_record_versions.raw_payload`, `review_decisions`, `audit_events`).
- **Tương thích PostgreSQL:** Hỗ trợ đầy đủ PostgreSQL 15+ (CI chạy `postgres:15-alpine`, đã kiểm chứng migration `0001 -> 0013` trên PostgreSQL Cloud và `0014` hỗ trợ dual-dialect SQLite/PostgreSQL).

### 1.2. Kết quả Kiểm tra Fresh Migration, Historical Migration & Replay
| Hạng mục kiểm chứng | Bài test tự động | Kết quả |
| :--- | :--- | :--- |
| Fresh migration `<base> -> 0014 (head)` + 37 bảng + 6 triggers | `tests/test_w07_canonical_entity_registry.py::test_w07_01_fresh_migration_0014_and_reversibility` | **PASS** |
| Migration reversibility `0014 -> 0013 -> 0014` | `tests/test_w07_canonical_entity_registry.py::test_w07_01_fresh_migration_0014_and_reversibility` | **PASS** |
| Migration trên DB có dữ liệu lịch sử (Legacy F2) & Replay | `tests/test_historical_f2_migration.py` | **PASS** |
| An toàn migration với `PRAGMA foreign_keys = ON` & bảo toàn dữ liệu | `tests/test_w06_migration_safety.py` (26/26 tests) | **PASS** |
| Review Proposal & Approval Decision persistence qua khởi động lại app | `tests/test_w06_review_persistence.py` & `tests/test_w07_canonical_entity_registry.py::test_w07_06` | **PASS** |
| Khắc phục lỗi môi trường Windows (`%3A` URL interpolation trong `conftest.py`) | Toàn bộ test suite chạy sạch trên Windows & Linux | **PASS** |

---

## 2. Xác minh Phát triển W07 – Canonical Entity Registry & Entity Link

### 2.1. Rà soát & Bổ sung Migration `0014` (Chỉ bổ sung ràng buộc thiết yếu)
Sau khi rà soát toàn bộ 5 bảng Domain 5 (`canonical_entities`, `canonical_memberships`, `canonical_fields`, `canonical_field_provenance`, `entity_relationships`), phát hiện 2 ràng buộc toàn vẹn tầng DB cần bổ sung để đáp ứng đầy đủ Contract W07 mà không phát sinh bảng mới:
1. **Partial Unique Index `uq_active_canonical_membership`** trên `canonical_memberships(source_record_id)` với điều kiện `WHERE status = 'USABLE' AND valid_to IS NULL` — bảo đảm ở tầng DB engine mỗi bản ghi nguồn tại một thời điểm chỉ thuộc tối đa 1 Canonical Entity.
2. **Check Constraint `chk_canonical_no_self_redirect`** trên `canonical_entities` (`redirect_to_canonical_id IS NULL OR redirect_to_canonical_id <> id`) — ngăn lỗi tự chuyển hướng vòng lặp.

### 2.2. Củng cố Guard tại `CanonicalActivationService`
Bổ sung phương thức `_enforce_no_merge_blockers()` trong `backend/canonical/activation_service.py`:
- Chặn kích hoạt `DUPLICATE`/`MERGE` nếu tồn tại `PairDecisionConstraint(constraint_type='MUST_NOT_MERGE', is_active=True)` giữa bất kỳ cặp bản ghi nào (cả cấp Pair và Cluster).
- Chặn kích hoạt `DUPLICATE`/`MERGE` nếu `CandidatePair.same_entity_blocked == True` hoặc `CandidatePairEvidence.blocks_same_entity == True`.

### 2.3. Ma trận Kiểm chứng Acceptance Criteria W07
| Tiêu chí hoàn thành (W07) | Bài test kiểm chứng | Kết quả |
| :--- | :--- | :--- |
| Canonical ID ổn định, không phụ thuộc thuộc tính thay đổi | `test_w07_02_canonical_id_stability_and_temporal_entity_link_provenance` | **PASS** |
| Entity Link bảo toàn `source_record_id`, `source_record_version_id`, `review_decision_id`, `valid_from/to`, `status` | `test_w07_02_canonical_id_stability_and_temporal_entity_link_provenance` | **PASS** |
| Ràng buộc `uq_active_canonical_membership`, `chk_canonical_no_self_redirect`, tách pool `ACCOUNT`/`CONTACT` | `test_w07_02_canonical_id_stability_and_temporal_entity_link_provenance` | **PASS** |
| Chặn activation khi có `MUST_NOT_MERGE` hoặc conflicting identifiers (`same_entity_blocked`) | `test_w07_03_distinctness_and_conflicting_identifiers_block_activation` | **PASS** |
| Ngăn activation trái phép (non-`APPROVED`) và stale evidence (version nguồn đã thay đổi) | `test_w07_04_unauthorized_activation_and_stale_evidence_blocked` | **PASS** |
| Tính nguyên tử transaction & Rollback kỹ thuật (0 bản ghi mồ côi khi lỗi giữa chừng) | `test_w07_05_atomic_transaction_and_technical_rollback` | **PASS** |
| Đối soát DB/API trên cùng snapshot + Bất biến dữ liệu nguồn (`source_records` & `source_record_versions`) | `test_w07_06_db_api_snapshot_reconciliation_and_raw_immutability` | **PASS** |

---

## 3. Tổng hợp Kết quả Regression Test Suite

- **Bộ test W07 (`pytest -v tests/test_w07_canonical_entity_registry.py`):** **6/6 PASSED**.
- **Bộ test an toàn migration (`pytest -q tests/test_w06_migration_safety.py`):** **26/26 PASSED**.
- **Tổng toàn bộ hệ thống (W04 + W05 + W06 + W07):** **316/316 PASSED, 0 FAILED, 0 ERRORS**.
