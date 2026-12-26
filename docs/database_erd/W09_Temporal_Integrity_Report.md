# W09 Temporal Integrity & Identity Lookup Verification Report

**Task:** `KAN-95` — `[W09][DB] Temporal Crosswalk, Identity Lookup, Versioned Export Persistence & Database Integrity`  
**Modules Verified:** `backend/canonical/reversal_persistence.py`, `backend/canonical/registry_service.py`  
**RFP Clauses Covered:** `REV 02`, `REV 04`, `REV 05`, `REV 06`, `REV 07`, `SEC 01–03`, `Annex A (Figures 1 & 3)`, `Annex B (B 06)`, `Annex C`

---

## 1. Half-Open Temporal Semantics (`[valid_from, valid_to)`)

All membership and relationship intervals in `canonical_memberships` and `entity_relationships` follow strict **half-open UTC interval semantics**:

$$\text{active\_at}(m, t_{\text{as\_of}}) \iff m.\text{valid\_from} \le t_{\text{as\_of}} \land (m.\text{valid\_to} \text{ IS NULL} \lor m.\text{valid\_to} > t_{\text{as\_of}})$$

### 1.1 Database-Enforced Temporal Invariants (Migrations `0014` & `0016`)
1. **Valid Interval Ordering:** `chk_membership_temporal_bounds` enforces `valid_to IS NULL OR valid_to > valid_from` (zero-width or inverted intervals are rejected).
2. **Single Open Usable Link:** Partial unique index `uq_active_canonical_membership` (`WHERE status = 'USABLE' AND valid_to IS NULL`) guarantees at most one open usable canonical link per `source_record_id`.
3. **Zero Overlapping Intervals:**
   - **PostgreSQL 15:** GiST exclusion constraint `excl_canonical_membership_no_overlap` (`USING gist (source_record_id WITH =, tstzrange(valid_from, COALESCE(valid_to, 'infinity'::timestamptz), '[)') WITH &&) WHERE (status <> 'RETRACTED')`).
   - **SQLite:** `BEFORE INSERT` / `BEFORE UPDATE` triggers `trg_canonical_memberships_no_overlap_insert` and `trg_canonical_memberships_no_overlap_update`.
4. **No Physical Deletion (`REV 02`, `REV 05`):**
   - Triggers on `canonical_entities`, `canonical_memberships`, `entity_relationships`, `correction_proposals`, and `audit_events` abort physical `DELETE` statements (`TEMPORAL_HISTORY_PROTECTED` / `CANONICAL_ID_NON_REUSE` / `CORRECTION_HISTORY_PROTECTED`).

---

## 2. Current vs. Historical (`as_of`) Resolution State Matrix

`TemporalReversalPersistence.resolve_usable_identity` and `query_temporal_crosswalk` enforce distinct operational rules for **Current Lookup (`as_of=None`)** versus **Historical Point-in-Time Lookup (`as_of=T`)**:

| Scenario | DB Membership State | Current Lookup (`as_of=None`) | Historical Lookup (`as_of=T` inside `[valid_from, valid_to)`) |
|---|---|---|---|
| Fresh active merge / singleton | `status='USABLE'`, `valid_to IS NULL`, `pinned_ver == current_ver`, `CanonicalEntity.status='ACTIVE'` | `is_usable=True`, `resolution_state="USABLE_ACTIVE"` | `is_usable=True`, `resolution_state="HISTORICAL_USABLE"` |
| Emergency Material-Change Hold (`REV 06`) | `status='HELD'`, `valid_to IS NULL` | **Excluded:** `is_usable=False`, `is_held=True`, `resolution_state="HELD_EXCLUDED"`, `canonical_entity_id=None` | **Excluded** at open `HELD` timestamp (`HELD_EXCLUDED`); prior closed `SUPERSEDED` interval before `t_hold` remains queryable |
| Unreviewed New Source Version (`v1 -> v2`) | `status='USABLE'`, `valid_to IS NULL`, `pinned_ver (v1) != current_ver (v2)` | **Excluded:** `is_usable=False`, `is_stale=True`, `resolution_state="STALE_EXCLUDED"`, `canonical_entity_id=None` | Historical interval at `T` reflects approved version `v1` effective at `T` (`HISTORICAL_USABLE`) |
| Approved Temporal `SPLIT` (`t_split`) | Old row `status='SUPERSEDED'`, `valid_to=t_split`; New row `status='USABLE'`, `valid_from=t_split` | Resolves to **new** canonical entity (`USABLE_ACTIVE`) | `T < t_split` resolves to **old** entity; `T >= t_split` resolves to **new** entity (exact microsecond boundary verified) |
| Approved Erroneous `UNLINK` (`t_unlink`) | Closed row `status='RETRACTED'`, `valid_to=t_unlink` | `is_usable=False`, `resolution_state="HISTORICAL_ONLY"` | **Excluded** (`is_usable=False`, `resolution_state="UNMAPPED"`) because `RETRACTED` denotes an erroneous link retracted from operational use (`Annex C`) |
| Retired Canonical Entity with Redirect | `CanonicalEntity.status IN ('RETIRED','SPLIT','MERGED')`, `redirect_to_canonical_id = target` | `is_usable=False`, `resolution_state="RETIRED_REDIRECT"`, exposes `redirect_to_canonical_code` **without silent auto-follow** | Returns historical members if `T` falls within prior valid intervals; otherwise `RETIRED_REDIRECT` |

---

## 3. Verification Evidence Summary

1. **Boundary Precision (`test_w09_02_identity_lookup_current_vs_historical_as_of_and_redirect`):**
   - Verified `t0 - 1s` (`UNMAPPED`), `t1_split - 1µs` (`CAN-ACC-W09-02`), `t1_split` exact (`CAN-ACC-W09-02-SPLIT`), post-`UNLINK` `RETRACTED` exclusion across `[t1_split, t2_unlink)`, and `RETIRED_REDIRECT` inspection without silent redirect traversal.
2. **`HELD` & `STALE` Operational Guard (`test_w09_03_held_and_stale_memberships_excluded_from_current_lookup_crosswalk_and_export`):**
   - Verified emergency `HOLD` on `rec_a1` and `SourceRecordVersion` advancement `v1 -> v2` on `rec_b1` immediately exclude both records from `resolve_usable_identity(as_of=None)`, `query_temporal_crosswalk(as_of=None)`, `CanonicalRegistryService.lookup_mappings(exclude_held_and_stale=True)`, and `CanonicalExportService.create_versioned_export_snapshot`.
   - Confirmed backward compatibility: `CanonicalRegistryService.lookup_mappings` with default `exclude_held_and_stale=False` continues to satisfy all W07 read-only metadata tests (`test_w07_canonical_registry_api.py`).
3. **Zero Provenance / Audit / History Loss (`test_w09_05_affected_export_detection_and_supersession_on_split_unlink_hold`):**
   - Confirmed 100% preservation of prior `CanonicalMembership` rows, `CanonicalFieldProvenance` links, `SourceRecordVersion` snapshots, and hash-chained `AuditEvent` entries across single and W08 batch corrections.
