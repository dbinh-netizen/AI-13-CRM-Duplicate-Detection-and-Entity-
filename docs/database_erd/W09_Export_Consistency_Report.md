# W09 Export Consistency & Concurrent Correction Report

**Task:** `KAN-95` — `[W09][DB] Temporal Crosswalk, Identity Lookup, Versioned Export Persistence & Database Integrity`  
**Module Verified:** `backend/canonical/export_service.py` & `backend/canonical/reversal_persistence.py`  
**RFP Clauses Covered:** `REV 06`, `REV 07`, `SEC 01`, `SEC 02`, `SEC 03`, `Annex C (Export Manifest Contract)`

---

## 1. RFP Annex C Export Manifest Reconciliation Matrix

RFP Annex C requires every versioned export manifest to persist and expose **7 mandatory governance attributes**. All 7 are satisfied directly on the `0017` schema (`export_jobs`, `export_manifest_items`, `changed_mapping_manifests`) without schema changes:

| # | RFP Annex C Requirement | Database Persistence Mapping (`0017`) | `VersionedExportManifestView` Field |
|---|---|---|---|
| 1 | **Export ID** | `export_jobs.id` (UUID PK) & `export_jobs.job_code` (`uq_export_jobs_code`) | `export_job_id`, `job_code` |
| 2 | **Creation & Extraction Times** | `export_jobs.created_at`, `export_jobs.completed_at`, `export_jobs.extraction_at` (derived from `max(import_batches.extraction_at)`) | `created_at`, `completed_at`, `extraction_at` |
| 3 | **Permitted Audience** | `export_jobs.permitted_audience` (validated non-empty; wildcards `*`, `PUBLIC`, `UNVERIFIED`, `ALL` rejected) | `permitted_audience` |
| 4 | **Included Mapping Versions** | `export_manifest_items` (`canonical_membership_id`, `source_record_id`, `canonical_entity_id`, `is_superseded`) + `export_jobs.filter_criteria["mapping_versions"]` pinning `source_record_version_id` & `version_number` | `mapping_versions: List[MappingVersionEntry]` |
| 5 | **Source Coverage** | `export_jobs.filter_criteria["source_coverage"]` summarizing per-`SourceSystem` & `entity_type` batch IDs/codes, `authorized_active_records`, `exported_usable_records`, and `latest_extraction_at` | `source_coverage: List[SourceCoverageEntry]` |
| 6 | **Unresolved Counts (Authorized Scope Only)** | `export_jobs.unresolved_count` + `filter_criteria["held_excluded_count" / "stale_excluded_count"]` computed **strictly over records matching caller's `UserAccessScope(can_export=True)`** | `unresolved_count`, `held_excluded_count`, `stale_excluded_count` |
| 7 | **Superseded Status & Delta Lineage** | `export_jobs.status` (`SUPERSEDED`), `export_jobs.superseded_by_job_id` (self-FK), `export_manifest_items.is_superseded`, and `changed_mapping_manifests.affected_export_job_id` | `status`, `is_superseded`, `superseded_by_job_id`, `superseded_items_count`, `supersession_deltas` |

### 1.1 Preservation of W06 Closed Official Deliverable Gate
- `CanonicalExportService.execute_complete_export(...)` and unverified HTTP download routes remain **closed by design** (`PermissionError(EXPORT_GOVERNANCE_UNAVAILABLE)`), preserving 100% compatibility with W06 security regression tests (`test_w06_review_persistence.py` & `PG-EXP-GUARD`).
- Governed versioned snapshots execute through `CanonicalExportService.create_versioned_export_snapshot(...)`, which enforces:
  - **`SEC 01`:** `ADMINISTRATOR` role is strictly blocked (`ADMINISTRATOR_EXPORT_FORBIDDEN`), even if granted a scope row.
  - **`SEC 02`:** Immediate check against `user_security_states.revoked_at` (`ACTOR_REVOKED`).
  - **`SEC 03`:** Requires active `UserAccessScope(can_export=True, is_active=True, revoked_at=None)`. Out-of-scope records (e.g., `legal_restricted`) and combined clusters containing any out-of-scope peer member are excluded from both exported rows **and** `unresolved_count`.

---

## 2. Concurrent Export vs. Correction Consistency Proof

### 2.1 Lock Protocol Alignment
To eliminate read-skew and lost-supersession anomalies when `create_versioned_export_snapshot` runs concurrently with `apply_temporal_correction` or `apply_temporal_correction_batch`:
- **SQLite:** Both paths call `reserve_sqlite_writer(session)` (`BEGIN IMMEDIATE`) inside `session.begin_nested()`, serializing writer transactions deterministically.
- **PostgreSQL 15 (`READ COMMITTED`):**
  - Both paths sort affected `SourceRecord.id` UUIDs lexicographically (`sorted(set(record_ids), key=str)`) and acquire `SELECT pg_advisory_xact_lock(:key)` using the **exact same 64-bit SHA-256 lock function** `TemporalReversalPersistence._lock_key(rid)`.
  - Export then re-reads `SourceRecord`, `SourceRecordVersion`, and `CanonicalMembership` (`WITH FOR SHARE` + `populate_existing=True`).

### 2.2 Interleaving Outcomes (Zero Deadlocks, Zero Stale Completed Exports)

| Interleaving | Execution Sequence | Verified Post-Commit Database State |
|---|---|---|
| **Case A: Export Acquires Lock First (`PG-W09-02`)** | Export snapshots fresh `USABLE` memberships, writes `ExportJob(status='COMPLETED')` + `ExportManifestItem`s, and commits. Blocked Correction wakes up, closes/holds the membership, scans committed `ExportManifestItem`s, updates `ExportJob.status = 'SUPERSEDED'` & `ExportManifestItem.is_superseded = True`, and writes `ChangedMappingManifest(affected_export_job_id=job.id)`. | `ExportJob.status == 'SUPERSEDED'`, `is_superseded == True`, `superseded_items_count == 1`, `len(supersession_deltas) == 1`. |
| **Case B: Correction Acquires Lock First (`PG-W09-03`)** | Correction closes/holds old membership (and creates new `SPLIT` membership if applicable) and commits. Blocked Export wakes up, reads fresh post-commit rows (`populate_existing=True`), excludes closed/held memberships, snapshots only post-correction `USABLE` memberships, and commits. | `ExportJob.status == 'COMPLETED'`, `is_superseded == False`; manifest contains **only** valid post-correction `USABLE` memberships. |

In **neither** interleaving is it possible for a `COMPLETED`, non-superseded export to reference a `SUPERSEDED`, `RETRACTED`, `HELD`, or `STALE` membership.
