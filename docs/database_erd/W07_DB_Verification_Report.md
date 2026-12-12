# W07 DATABASE VERIFICATION REPORT
## SongNhat CRM Duplicate Detection & Entity Resolution System

**Milestone:** `[W07][DB]` Xác minh nền tảng Database W05–W06 & Phát triển Canonical Entity Registry
**Nhánh Git:** `feat/w07-db-canonical-entity-registry`
**Phiên bản Schema chính thức:** Alembic Revision **`0014 (head)`**
**Ngày kiểm chứng:** 10/12/2026

---

## Part 1 integration verification update (12/12/2026)

- This review integrates the verified `origin/main` baseline with the PR #24 feature head and adds migration enforcement for the existing half-open temporal non-overlap contract.
- The post-remediation SQLite W07 suite passed **10/10 tests** on Windows with Python 3.12.10. It covers migration replay, historical-row preservation, fail-fast checks for existing self-redirects and overlaps, adjacent intervals, insert/update rejection, and the evidence-level activation blocker.
- PostgreSQL was **not run locally** because Docker and a PostgreSQL server are unavailable. GitHub's green run was against the original PR head before this remediation; the updated exclusion constraint still requires Part 2 PostgreSQL verification.
- The original feature report's 316-test result is historical and is not evidence for this integrated tree. The integrated full SQLite suite passed **333/333 tests** with **254 warnings**; the focused W06 governance/RBAC suite passed **35/35 tests**. A fresh disposable SQLite database upgraded to `0014`, and `alembic check` reported no new upgrade operations.

## 1. Xác minh Baseline W05–W06 & Migration Runtime (`BLK-PM-02`)

### 1.1. Chuỗi Alembic Migration & Kiểm tra Schema Drift
- **Chuỗi Migration đầy đủ:** `<base> -> 0001 -> 0002 -> 0003 -> 0004 -> 0005 -> 0006 -> 0007 -> 0008 -> 0009 -> 0010 -> 0011 -> 0012 -> 0013 -> 0014 (head)` (single head, không phân nhánh).
- **`python -m alembic current`:** `0014 (head)`.
- **`python -m alembic check`:** `No new upgrade operations detected.` on a fresh disposable SQLite database (0 differences between the ORM metadata and SQLite migration schema).
- **Tổng số bảng:** **37 bảng** (33 bảng nghiệp vụ cốt lõi + 3 bảng `legacy_*` + 1 bảng `alembic_version`).
- **SQLite trigger count:** **8** (6 immutability triggers and 2 temporal membership triggers). PostgreSQL keeps the 6 immutability triggers and adds an exclusion constraint instead of temporal triggers.
- **PostgreSQL:** The original CI run applied pre-remediation `0014`; PostgreSQL execution of the new exclusion constraint remains a Part 2 gate.

### 1.2. Kết quả Kiểm tra Fresh Migration, Historical Migration & Replay
| Hạng mục kiểm chứng | Bài test tự động | Kết quả |
| :--- | :--- | :--- |
| Fresh migration `<base> -> 0014 (head)` + 37 bảng + 8 triggers | `tests/test_w07_canonical_entity_registry.py::test_w07_01_fresh_migration_0014_and_reversibility` | **PASS (SQLite)** |
| Migration reversibility `0014 -> 0013 -> 0014` | `tests/test_w07_canonical_entity_registry.py::test_w07_01_fresh_migration_0014_and_reversibility` | **PASS** |
| Historical membership preservation and refusal of existing interval overlaps | `test_w07_07_migration_0013_preserves_historical_memberships`, `test_w07_08_migration_refuses_existing_overlapping_memberships` | **PASS (SQLite)** |
| Existing self-redirect refusal before DDL | `test_w07_09_migration_refuses_existing_self_redirect` | **PASS (SQLite)** |
| Half-open interval enforcement, including closed-interval overlap and adjacent intervals | `test_w07_10_sqlite_enforces_half_open_membership_temporal_non_overlap` | **PASS (SQLite)** |
| Migration trên DB có dữ liệu lịch sử (Legacy F2) & Replay | `tests/test_historical_f2_migration.py` | **PASS** |
| An toàn migration với `PRAGMA foreign_keys = ON` & bảo toàn dữ liệu | `tests/test_w06_migration_safety.py` (26/26 tests) | **PASS** |
| Review Proposal & Approval Decision persistence qua khởi động lại app | `tests/test_w06_review_persistence.py` & `tests/test_w07_canonical_entity_registry.py::test_w07_06` | **PASS** |
| Khắc phục lỗi môi trường Windows (`%3A` URL interpolation trong `conftest.py`) | Toàn bộ test suite chạy sạch trên Windows & Linux | **PASS** |

---

## 2. Xác minh Phát triển W07 – Canonical Entity Registry & Entity Link

### 2.1. Rà soát & Bổ sung Migration `0014` (Chỉ bổ sung ràng buộc thiết yếu)
Sau khi rà soát toàn bộ 5 bảng Domain 5 (`canonical_entities`, `canonical_memberships`, `canonical_fields`, `canonical_field_provenance`, `entity_relationships`), migration `0014` enforces the existing W07 integrity contracts without adding tables:
1. **Partial Unique Index `uq_active_canonical_membership`** trên `canonical_memberships(source_record_id)` với điều kiện `WHERE status = 'USABLE' AND valid_to IS NULL` — bảo đảm ở tầng DB engine mỗi bản ghi nguồn tại một thời điểm chỉ thuộc tối đa 1 Canonical Entity.
2. **Check Constraint `chk_canonical_no_self_redirect`** trên `canonical_entities` (`redirect_to_canonical_id IS NULL OR redirect_to_canonical_id <> id`) — ngăn lỗi tự chuyển hướng vòng lặp.
3. **Temporal non-overlap** for `USABLE` memberships, using PostgreSQL exclusion and SQLite insert/update triggers over half-open `[valid_from, valid_to)` intervals. The migration reports existing conflicting row IDs and leaves those rows unchanged.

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

- **Bộ test W07 after Part 1 remediation:** **10/10 PASSED** (SQLite, Windows).
- **Bộ test an toàn migration (`tests/test_w06_migration_safety.py`):** **26/26 PASSED** in the full run.
- **W06 governance/RBAC focused suite:** **35/35 PASSED**.
- **Full SQLite regression suite:** **333/333 PASSED, 0 FAILED, 254 warnings**.
