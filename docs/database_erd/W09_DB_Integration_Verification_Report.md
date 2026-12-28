# W09 Database Integration Verification Report

**Task:** `KAN-95` — `[W09][DB] Temporal Crosswalk, Identity Lookup, Versioned Export Persistence & Database Integrity`  
**Baseline:** `origin/main` @ `ec25a09` (includes PR #29 `0016`, PR #30, PR #31, PR #32, PR #33 `0017`)  
**Alembic HEAD:** `0017` (`0017_w08_correction_proposals.py`) — **44 tables** (`40` domain tables + `3` `legacy_*` backup tables + `alembic_version`)  
**Schema Change Decision:** **No new migration (`0018`), no new tables, and no duplicate persistence interfaces required.**

---

## 1. Executive Summary & Migration `0017` Sufficiency Audit

Per the W09 engineering constraint (*"Chỉ sửa schema, bổ sung index hoặc migration khi có thiếu sót được chứng minh và PM chấp thuận. Không phát sinh migration, bảng hoặc persistence interface trùng lặp"*), we audited the live schema at Alembic revision `0017` against all SongNhat RFP requirements for Identity Lookup, Temporal Crosswalk, Reversible Resolution (`W08` integration), and Versioned Export Manifests (`REV 04–07`, `SEC 01–06`, `Annex A`, `Annex B`, `Annex C`).

### 1.1 Formal Determination: Zero Schema / DDL Changes Needed

| Functional Area | Existing Schema Objects (`0017`) | Verification Result |
|---|---|---|
| **Identity Lookup (Source & Canonical)** | `source_records` (`uq_source_entity_key`, `ix_source_records_access_label`), `source_record_versions` (`uq_source_rec_version`), `canonical_entities` (`ix_canonical_entities_canonical_code`, `redirect_to_canonical_id`, `retired_at`, `retirement_reason`) | **100% Sufficient** — All lookup keys, redirect pointers, retirement metadata, and version pins are indexed and trigger-protected (`0014` & `0016`). |
| **Temporal Crosswalk (`[valid_from, valid_to)`)** | `canonical_memberships` (`uq_active_canonical_membership`, PG GiST `excl_canonical_membership_no_overlap`, `ix_canonical_memberships_source_record_id`, `ix_canonical_memberships_canonical_entity_id`) | **100% Sufficient** — Half-open temporal bounds, non-overlap constraints, and status lifecycle (`USABLE`, `HELD`, `SUPERSEDED`, `RETRACTED`) are enforced at DB level. |
| **W08 Reversible Resolution Integration** | `correction_proposals`, `correction_proposal_items` (`0017`), `changed_mapping_manifests` (`0016`), `pair_decision_constraints` (`0015`) | **100% Sufficient** — Batch `SPLIT`/`UNLINK` proposals, decision-binding triggers, and delta manifests operate atomically without physical deletion. |
| **Versioned Export Manifest (Annex C)** | `export_jobs` (`job_code`, `status`, `permitted_audience`, `extraction_at`, `unresolved_count`, `superseded_by_job_id`, `filter_criteria`, `total_items_exported`, `file_path`, `file_checksum`), `export_manifest_items` (`uq_export_job_item`), `changed_mapping_manifests` (`affected_export_job_id`) | **100% Sufficient** — Every mandatory RFP Annex C Export Manifest attribute maps cleanly onto existing columns and JSON metadata without adding columns or tables. |
| **Access Scoping & Governance (`SEC 01–03`)** | `users`, `roles`, `permissions`, `role_permissions`, `user_security_states` (`revoked_at`, `token_version`), `user_access_scopes` (`can_export`, 8 partial unique indexes), `audit_events` | **100% Sufficient** — Supports immediate revocation, `ADMINISTRATOR` write/export prohibition, and combined-cluster `access_label` enforcement. |

---

## 2. Persistence-Layer Defects Found on `main` (`ec25a09`) & Remediated in W09

While the physical database schema at `0017` required zero changes, code-level inspection of the persistence services revealed **two real defects** and **one query reuse gap**, all resolved directly inside existing service classes:

### 2.1 `BUG-W09-EXP-01`: Unfiltered Historical / `HELD` / `STALE` Memberships in `CanonicalExportService`
- **Root Cause (`backend/canonical/export_service.py`):**
  - `export_account_crosswalk_ab`, `export_contact_account_mapping`, and `export_contact_crosswalk_legacy` previously queried `CanonicalMembership` filtered only by `entity_type`, **without filtering** `status == 'USABLE'`, `valid_to IS NULL`, `CanonicalEntity.status == 'ACTIVE'`, `SourceRecord.status == 'ACTIVE'`, or freshness (`source_record_version_id == current SourceRecordVersion.id`).
  - `compute_reconciliation` counted all rows in `CanonicalMembership` (including closed `SUPERSEDED`/`RETRACTED` and `HELD` rows), causing false `reconciliation_balanced = False` discrepancies after any W08 `SPLIT`, `UNLINK`, or `HOLD`.
- **Fix Applied:**
  - Added `CanonicalExportService._select_usable_export_memberships(...)` enforcing `status == 'USABLE'`, `valid_to IS NULL`, active endpoints, and strict freshness against `SourceRecordVersion(is_current=True)`, emitting pinned `m.source_record_version_id` in CSV outputs.
  - Updated `compute_reconciliation` to reconcile against active `CanonicalEntity` rows and usable non-stale `CanonicalMembership` rows.

### 2.2 `BUG-W09-EXP-02`: Concurrent Export vs. Correction Race Window
- **Root Cause:**
  - Under PostgreSQL `READ COMMITTED`, an Export transaction reading open `USABLE` memberships without acquiring the W08 record lock domain could interleave with a concurrent `SPLIT`/`UNLINK`/`HOLD` transaction: Correction could finish scanning `export_manifest_items` *before* Export inserted its `ExportManifestItem` rows, leaving a newly `COMPLETED` `ExportJob` containing an invalidated mapping with `status != 'SUPERSEDED'`.
- **Fix Applied:**
  - `CanonicalExportService.create_versioned_export_snapshot` acquires deterministic sorted advisory locks via `TemporalReversalPersistence._lock_key(record_id)` (`pg_advisory_xact_lock` on PostgreSQL 15; `reserve_sqlite_writer` `BEGIN IMMEDIATE` on SQLite) **before** reading post-lock `SourceRecord` and `CanonicalMembership` rows (`FOR SHARE` + `populate_existing=True`).
  - Sharing the exact sorted UUID lock key domain with `TemporalReversalPersistence._acquire_locks` guarantees zero deadlocks and strict serializability under both interleavings (`export_first` and `correction_first`).

### 2.3 `GAP-W09-LKP-01`: Reusable Operational Identity Lookup & Temporal Crosswalk Interface
- **Enhancements Applied Without Duplicate Service Classes:**
  1. Extended `TemporalReversalPersistence` (`backend/canonical/reversal_persistence.py`) with:
     - `resolve_usable_identity(...)` -> `UsableIdentityLookupResult` (supports lookup by `source_record_id`, `(source_system_code, entity_type, source_key)`, `canonical_entity_id`, or `canonical_code`, in current mode or point-in-time `as_of`, enforcing `HELD`/`STALE` exclusion and `SEC 01–03` combined-cluster scoping).
     - `query_temporal_crosswalk(...)` -> `TemporalCrosswalkPage` (batch paginated current or `as_of` crosswalk with `authorized_unresolved_count`, `held_excluded_count`, and `stale_excluded_count` strictly within caller's `UserAccessScope`).
  2. Extended `CanonicalRegistryService.lookup_mappings(...)` (`backend/canonical/registry_service.py`) with optional backward-compatible keyword parameters `as_of: Optional[datetime] = None` and `exclude_held_and_stale: bool = False` (preserving 100% of W07 API behavior when omitted).
  3. Extended `CanonicalExportService` (`backend/canonical/export_service.py`) with `create_versioned_export_snapshot(...)`, `get_export_manifest_view(...)`, and `find_affected_exports(...)` while keeping W06's `execute_complete_export(...)` gate intact (`EXPORT_GOVERNANCE_UNAVAILABLE`).

---

## 3. Backend Reuse Guide (Existing Persistence Interfaces)

Backend W09 endpoints can call the existing services directly inside a request-scoped SQLAlchemy `Session`:

| Backend W09 Use Case | Existing Service & Method to Reuse | Return Contract |
|---|---|---|
| Operational Identity Lookup (Source ID / Tuple / Canonical ID / Code, current or `as_of`) | `TemporalReversalPersistence().resolve_usable_identity(session, ..., as_of=..., actor_user_id=...)` | `UsableIdentityLookupResult` |
| Metadata Registry Source-to-Canonical Mapping (`GET /api/canonical/mappings`) | `CanonicalRegistryService().lookup_mappings(session, ..., as_of=..., exclude_held_and_stale=True)` | `SourceToCanonicalMappingResponse` |
| Point-in-Time Single Record Membership Snapshot | `TemporalReversalPersistence().query_membership_as_of(session, source_record_id, as_of, usable_only=True)` | `HistoricalSnapshot` |
| Current or Historical (`as_of`) Batch Crosswalk | `TemporalReversalPersistence().query_temporal_crosswalk(session, entity_type=..., source_system_code=..., as_of=..., actor_user_id=..., limit=..., offset=...)` | `TemporalCrosswalkPage` |
| Create Governed Versioned Export Snapshot (Annex C) | `CanonicalExportService(export_dir).create_versioned_export_snapshot(session, actor_user_id=..., actor_username=..., permitted_audience=..., entity_pool=..., supersede_previous_job_id=..., write_csv_artifacts=...)` | `VersionedExportManifestView` |
| Inspect Export Manifest & Supersession Deltas | `CanonicalExportService().get_export_manifest_view(session, export_job_id)` | `VersionedExportManifestView` |
| Discover Exports Affected by Entity / Record / Membership | `CanonicalExportService().find_affected_exports(session, canonical_entity_id=..., source_record_id=..., canonical_membership_id=..., only_superseded=...)` | `List[VersionedExportManifestView]` |
