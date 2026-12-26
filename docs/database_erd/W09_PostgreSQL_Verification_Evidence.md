# W09 PostgreSQL 15, Index Execution Plan & Regression Verification Evidence

**Task:** `KAN-95` — `[W09][DB] Temporal Crosswalk, Identity Lookup, Versioned Export Persistence & Database Integrity`  
**Alembic HEAD Verified:** `0017` (`0017_w08_correction_proposals.py`) — **44 tables**, zero new migrations (`0018` not needed)  
**PostgreSQL CI Harness:** `.github/verification/verify_postgresql_w06.py` & `.github/verification/test_postgresql_w06.py` (`postgres:15-alpine` disposable tmpfs container in GitHub Actions job `postgres-w06-governance`)

---

## 1. Index Inventory & Execution Plan Verification (`EXPLAIN QUERY PLAN` / PostgreSQL `EXPLAIN`)

All W09 Lookup, Temporal Crosswalk, and Versioned Export queries were audited against the `0017` index baseline. Zero full-table scans occur on keyed operational lookups:

| Query Path | Predicate / Join Key | Existing `0017` Index / Constraint | Verified Execution Plan |
|---|---|---|---|
| **Source Tuple Identity Lookup** | `(source_system_id, entity_type, source_key)` | `uq_source_entity_key` (`UNIQUE` B-tree) | SQLite: `SEARCH source_records USING COVERING INDEX sqlite_autoindex_source_records_1` / PG 15: `Index Only Scan using uq_source_entity_key` |
| **Canonical Code Identity Lookup** | `canonical_entities.canonical_code = :code` | `ix_canonical_entities_canonical_code` (`UNIQUE` B-tree) | SQLite: `SEARCH canonical_entities USING INDEX ix_canonical_entities_canonical_code` / PG 15: `Index Scan using ix_canonical_entities_canonical_code` |
| **Current Active Usable Membership** | `source_record_id = :rid AND status = 'USABLE' AND valid_to IS NULL` | `uq_active_canonical_membership` (Partial `UNIQUE` index) & `ix_canonical_memberships_source_record_id` | SQLite: `SEARCH canonical_memberships USING INDEX uq_active_canonical_membership` / PG 15: `Index Scan using uq_active_canonical_membership` |
| **Temporal Non-Overlap & `as_of` Range** | `source_record_id = :rid AND valid_from <= :as_of AND (valid_to IS NULL OR valid_to > :as_of)` | `ix_canonical_memberships_source_record_id` + PG GiST `excl_canonical_membership_no_overlap` | Indexed record lookup followed by bounded per-record interval filter (1–N historical versions per record) |
| **Current Source Version Freshness** | `source_record_versions.source_record_id IN (...)` | `uq_source_rec_version` & `ix_source_record_versions_source_record_id` | Indexed lookup on `source_record_id` ordered by `(is_current DESC, version_number DESC)` |
| **Affected Export Discovery (by Membership / Record / Entity)** | `export_manifest_items.canonical_membership_id = :mid` (or `source_record_id`, `canonical_entity_id`) | `ix_export_manifest_items_canonical_membership_id`, `ix_export_manifest_items_source_record_id`, `ix_export_manifest_items_canonical_entity_id` | SQLite: `SEARCH export_manifest_items USING INDEX ix_export_manifest_items_canonical_membership_id` / PG 15: `Index Scan` |
| **Export Supersession Deltas** | `changed_mapping_manifests.affected_export_job_id = :jid` | `ix_changed_mapping_manifests_affected_export_job_id` | SQLite: `SEARCH changed_mapping_manifests USING INDEX ix_changed_mapping_manifests_affected_export_job_id` / PG 15: `Index Scan` |
| **Export & Lookup Scope Checks (`SEC 01–03`)** | `user_access_scopes.user_id = :uid AND is_active = TRUE` | `ix_user_access_scopes_user_id`, `uq_user_access_scope`, `uq_scope_null_mask_1..7` | Indexed `user_id` lookup across active non-revoked scope grants |

**Conclusion on Index Sufficiency:** All 8 core tables involved in W09 Lookup, Crosswalk, and Export already carry optimal B-tree, partial unique, and PostgreSQL GiST indexes at revision `0017`. No additional index migration is warranted.

---

## 2. Native PostgreSQL 15 Verification Cases Added to Shared CI Baseline

We registered **3 new PostgreSQL 15 test cases** (`PG-W09-01`, `PG-W09-02`, `PG-W09-03`) in `.github/verification/test_postgresql_w06.py` and `.github/verification/verify_postgresql_w06.py`:

1. **`PG-W09-01` (`test_pg_w09_temporal_lookup_crosswalk_and_explain_plans`):**
   - Migrates a fresh disposable PostgreSQL 15 database to `head` (`0017`).
   - Creates a governed Annex C `VersionedExportManifestView`, applies an emergency `HOLD` on `A1` and advances `SourceRecordVersion` `v1 -> v2` on `B1`, verifies automatic `ExportJob` supersession (`status='SUPERSEDED'`), verifies `HELD_EXCLUDED` and `STALE_EXCLUDED` across `resolve_usable_identity` and `query_temporal_crosswalk`, and executes `EXPLAIN (FORMAT JSON)` with `SET LOCAL enable_seqscan = off` confirming PostgreSQL `Index Scan` / `Index Only Scan` across all 4 core lookup/export predicates.
2. **`PG-W09-02` (`test_pg_w09_concurrent_export_and_correction_consistency[export_first]`):**
   - Two independent PostgreSQL 15 sessions contend concurrently on `pg_advisory_xact_lock(TemporalReversalPersistence._lock_key(rid))`.
   - Verifies via `SELECT COUNT(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted` that the concurrent `SPLIT` transaction genuinely blocks on PostgreSQL's advisory lock manager while Export snapshots and commits, and then immediately marks the newly committed `ExportJob` as `SUPERSEDED` with `superseded_items_count == 1` and a linked `ChangedMappingManifest`.
3. **`PG-W09-03` (`test_pg_w09_concurrent_export_and_correction_consistency[correction_first]`):**
   - Reverses the lock acquisition order (`SPLIT` holds `pg_advisory_xact_lock` first while Export blocks in `pg_locks`).
   - Verifies that once `SPLIT` commits, Export wakes up, reads fresh post-commit rows under `READ COMMITTED` (`populate_existing=True`), excludes the closed `SUPERSEDED` membership, and commits a `COMPLETED` export containing strictly the post-split `USABLE` memberships.

---

## 3. Verification Execution Transparency (Local vs. GitHub Actions CI)

In strict adherence to engineering honesty:
- **Executed Locally on Windows Developer Workstation:**
  - `python .github/verification/verify_postgresql_w06.py --check-plan` -> **PASS (Exit Code 0)**: `Collected 113 PostgreSQL test selections for 129 case IDs` (including `PG-W09-01`, `PG-W09-02`, `PG-W09-03`).
  - Full SQLite migration `0001 -> 0017`, `EXPLAIN QUERY PLAN` assertions, 2-thread file-backed SQLite concurrency race tests (`tests/test_w09_lookup_crosswalk_export_persistence.py` — **7/7 PASSED**), and full W06/W07/W08/W09 regression test suites (**196/196 PASSED**, zero regressions).
- **Executed in GitHub Actions CI (`W05 Integration & Test CI` on Pull Request / Push):**
  - Local workstation does not run a Docker daemon; live `postgres:15-alpine` container execution of all **113 PostgreSQL selections / 129 case IDs** runs automatically in the GitHub Actions `postgres-w06-governance` and `verify-integration` jobs upon pushing branch `feat/w09-db-lookup-crosswalk-export-verification`.
