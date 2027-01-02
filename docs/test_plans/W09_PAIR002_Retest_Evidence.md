# W09 PAIR-002 Retest Evidence

**Test:** `tests/test_pair002_reconciliation.py::test_pair002_reconcile_backend_mapping_and_hold_identity_conflict`  
**Data classification:** Synthetic fixture only; no production CRM extract used.

## Retest result

The test recreates the documented source pair:

| Field | CRM_A record | CRM_B record |
|---|---|---|
| Source key | `ACC-2010` | `ACC-2015` |
| Entity pool | `ACCOUNT` | `ACCOUNT` |
| Entity subtype | `COMPANY` | `BRANCH` |
| Tax identifier | `0314892100` | `0314892100-001` |
| Address | `Quận 12, TP.HCM` | `KCN VSIP 1, Thuận An, Bình Dương` |

The regression verifies:

1. Ingest and source-record mapping preserve both subtypes and the two distinct source identities.
2. The preview matcher identifies `PARENT_BRANCH_RELATIONSHIP`.
3. The scoring result remains **85.9**; the tax component explains the branch/head-office relationship.
4. Matching persistence creates `HOLD_CONFLICT` with `same_entity_blocked=true`; no automatic canonical activation is performed.
5. Evidence rows preserve their left/right source-version lineage, normalization version `1.0`, and scoring policy `1.0-EXPERIMENTAL`.
6. Candidate list/detail/evidence APIs preserve source identity, raw evidence, conflict flags, freshness, evidence IDs, and the matching snapshot fingerprint.

**Local retest:** Passed as part of the W05–W09 focused regression run; see [W09_Matching_Safety_Regression_Report.md](./W09_Matching_Safety_Regression_Report.md) for the exact final command and count.

The accompanying [PAIR-002 UI screenshot](./W09_PAIR002_Crosswalk_UI_Mock_Evidence.png) is the frontend's clearly labeled Mock Adapter illustration only. It is not used as proof of the backend retest; the passing automated regression above is the retest evidence.

## Original QA evidence blocker

The original external PAIR-002 source extract, build identifier, record IDs, and QA evidence for the reported **99%** result were not present in this repository or the local workspace. Therefore, this retest proves the synthetic ACC-2010/ACC-2015 case and its current pipeline behavior, but cannot reproduce or validate that separate 99% observation. QA should rerun the exact source snapshot/build and compare system-scoped source keys plus source-record versions before declaring that blocker closed.

## Repeatability

The test creates fresh UUIDs and temporary CSV files per run. Assertions use stable source keys, values, categories, policy versions, and content relationships rather than fixed generated identifiers. The pair's evidence snapshot is checked against the snapshot builder output for that same persisted run.
