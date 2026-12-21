# W08 Database Integrity Report

**Revision hiện tại (HEAD):** `0016` (`0016_w08_reversible_resolution_and_integrity.py`)<br>
**Tổng số bảng:** **42 bảng** (38 bảng lõi + 3 bảng `legacy_*` + `alembic_version`)<br>
**Tổng số SQLite Triggers bảo vệ:** **22 triggers** (`8` triggers từ `0010`–`0014` + `14` triggers từ `0016`)

## 1. Tổng hợp lớp bảo vệ toàn vẹn ở tầng CSDL

| Nhóm bảo vệ | Cơ chế thực thi (SQLite & PostgreSQL 15) | Revision |
|---|---|---|
| **Raw Evidence Immutability (`DAT 01`)** | `trg_source_records_immutable_raw`, `trg_source_record_versions_immutable_raw` | `0010`, `0013` |
| **Append-Only Governance (`SEC 05`, `REV 01`)** | `trg_review_decisions_no_update/delete`, `trg_audit_events_no_update/delete` + SHA-256 hash chain | `0010` |
| **Pool Isolation (`DAT 04`)** | Composite FK `(id, entity_type)` xuyên suốt `source_systems` → `source_records` → `candidate_pairs` → `canonical_memberships` | `0003`–`0006` |
| **Maker-Checker (`REV 03`)** | `chk_no_self_approval` (`proposed_by <> approved_by`), `chk_approved_requires_approver` | `0005`, `0010` |
| **Temporal Non-Overlap (`Section 6`, `Annex C`)** | Partial unique index `uq_active_canonical_membership` + 2 trigger SQLite (`trg_prevent_membership_temporal_overlap_*`) + PostgreSQL `EXCLUDE USING gist` | `0014` |
| **Admin No-Write & RBAC Scoping (`SEC 01–03`)** | Thu hồi quyền ghi khỏi `ADMINISTRATOR`, `user_access_scopes`, `user_security_states` | `0015` |
| **Run Completeness & Ceiling (`DAT 03`, `MAT 08`)** | `uq_run_source_per_system`, `chk_match_run_no_complete_on_breach`, `trg_prevent_incomplete_run_complete*`, `trg_prevent_incomplete_source_on_completed_run*` | `0015`, `0016` |
| **Canonical ID Immutability, Non-Reuse & Cycle Guard (`REV 05`, W08)** | `chk_canonical_no_self_redirect`, `trg_prevent_canonical_id_mutation`, `trg_prevent_canonical_entity_delete`, `trg_prevent_canonical_id_reactivation`, `trg_prevent_usable_membership_on_inactive_canonical*`, `trg_prevent_canonical_redirect_cycle` | `0014`, `0016` |
| **Temporal History & Reversal Manifest (`REV 02`, `REV 06`, `REV 07`)** | `trg_prevent_membership_physical_delete`, `trg_prevent_relationship_physical_delete`, bảng `changed_mapping_manifests` (`chk_manifest_decision_required_unless_hold`) + lossless downgrade guard | `0016` |

## 2. Ma trận kết quả kiểm thử W08 (`tests/test_w08_temporal_reversal_persistence.py`)

| Test Scenario | Test Case | Kết quả |
|---|---|---|
| **Migration roundtrip (22 SQLite triggers) & lossless downgrade guard** | `test_w08_01_migration_0016_roundtrip_preserves_history_triggers_and_downgrade_guard` | Verified |
| **Temporal SPLIT, field provenance invalidation, zero-member SPLIT retirement, export supersession & no physical delete** | `test_w08_02_temporal_split_preserves_history_invalidates_field_and_supersedes_export` | Verified |
| **Duplicate activation / idempotency** | `test_w08_03_duplicate_activation_is_idempotent` | Verified |
| **Stale mapping & stale source version** | `test_w08_04_stale_mapping_and_stale_source_version_blocked` | Verified |
| **Transaction failure & savepoint rollback** | `test_w08_05_transaction_failure_rolls_back_completely` | Verified |
| **Canonical ID immutability, non-reuse, active-member redirect guard & 3-node redirect cycle** | `test_w08_06_canonical_id_non_reuse_immutability_and_redirect_cycle_prevention` | Verified |
| **Concurrent correction (2 threads on file SQLite)** | `test_w08_07_concurrent_correction_produces_no_conflicting_memberships` | Verified |
| **Overlapping interval & bidirectional incomplete run/source guards** | `test_w08_08_overlapping_interval_and_incomplete_run_blocked_bidirectionally` | Verified |
| **Emergency HOLD without prior ReviewDecision & `usable_only` historical query** | `test_w08_09_emergency_hold_without_decision_and_usable_only_historical_query` | Verified |
| **RBAC admin no-write, immediate revocation, no self-execution & combined-cluster `access_label` scope** | `test_w08_10_rbac_revocation_self_execution_and_access_label_scoping` | Verified |
| **Cluster `MUST_NOT_MERGE` persistence & conflicting identifier recheck** | `test_w08_11_cluster_distinctness_must_not_merge_and_conflicting_identifier_recheck` | Verified |
| **Typed `EntityRelationship` temporal reversal & physical delete protection** | `test_w08_12_typed_entity_relationship_reversal_and_physical_delete_protection` | Verified |

### Kiểm tra bổ sung Part 1C

Đóng hết membership USABLE đang mở trước khi đổi thực thể sang trạng thái khác ACTIVE. Trên PostgreSQL việc gắn membership lấy khóa FOR SHARE trên thực thể. Preflight và trigger INSERT/UPDATE duyệt chuỗi chuyển hướng bằng UNION để loại các nút đã gặp. Service theo dõi tập ID đã duyệt. Ca hồi quy 35 nút kiểm tra cả chuỗi hợp lệ và cạnh khép vòng.
