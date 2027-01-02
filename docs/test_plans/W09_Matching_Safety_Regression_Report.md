# W09 Matching Safety Regression Report

**Task:** `[W09][AI] Matching Evidence Traceability and Canonical Crosswalk Consistency`  
**Baseline:** `main` at `0a11f53` (PR #37 integrated)  
**Scope:** Matching evidence lineage, replay/correction safety, operational lookup, crosswalk, export, and carry-over regressions from W05–W08.

## Summary

W09 leaves scoring weights, matching thresholds, activation policy, and CRM source records unchanged. Matching remains advisory; existing independent review and approval remain mandatory.

Candidate detail and evidence responses now include a typed `matching_evidence.evidence_snapshot` summary derived by the existing server-side snapshot builder. It exposes the candidate/run identity, source record IDs, matching-time source version IDs, evidence row IDs, policy versions, freshness state, and deterministic snapshot fingerprint. The evidence rows continue to carry their rule/policy version and source-version provenance.

## Regression matrix

| Risk | Evidence |
|---|---|
| PAIR-002 hierarchy/tax-root conflict is incorrectly treated as a merge | `tests/test_pair002_reconciliation.py`: end-to-end synthetic ingest, matching, evidence persistence, and candidate list/detail/evidence APIs; score remains 85.9 and category remains `HOLD_CONFLICT`. |
| Evidence detached from its source version or rule version | PAIR-002 test asserts pair source-version pins, each evidence row's provenance and policy version, and API snapshot IDs/fingerprint against the persisted evidence snapshot. |
| Same records/policy produce a different matching outcome on replay | PAIR-002 regression runs the matching pipeline twice without changing either source record or the default scoring policy; it compares score, hold outcome, source versions, and complete evidence content across runs. |
| Matching snapshot inconsistent with canonical mapping | `test_w09_matching_evidence_snapshot_versions_match_current_crosswalk` verifies both approved fixture memberships point to the same current source versions pinned by the matching evidence snapshot. |
| Stale evidence or invalid mappings used operationally | W08 stale-source and correction tests, W09 current lookup/crosswalk/export exclusion tests, and fixture exclusion assertions. |
| Rejected/distinct pairs or suppressed candidates reappear | W08 matching safety tests cover effective protection after a later matching assessment, rejected decisions, and no duplicate active review task. |
| Correction replay or concurrent correction breaks temporal mappings | W08 temporal persistence tests cover idempotent replay, stale expected mapping/version rejection, rollback, and concurrent correction; W09 persistence tests cover export/correction consistency and supersession. |
| W05–W07 behavior regresses | The test selection includes W05 verification, PAIR-002, W06 matching/approval safety, W07 activation/registry, and the W08/W09 regression modules. |

## Execution result

The focused traceability checks passed: **2 passed**.
The final replay assertion and crosswalk consistency test were rerun together: **2 passed**.

The broader W05–W09 regression selection passed: **136 passed, 62 deprecation warnings, 0 failed** (324.48 seconds).

```powershell
python -m pytest -q tests/test_w05_verification.py tests/test_pair002_reconciliation.py tests/test_kan76_regression_and_canonical.py tests/test_w06_matching_safety.py tests/test_w06_approval_safety_audit.py tests/test_w07_canonical_activation_api.py tests/test_w07_canonical_registry_api.py tests/test_w08_matching_safety.py tests/test_w08_temporal_reversal_persistence.py tests/test_w08_reversible_resolution_api.py tests/test_w09_lookup_crosswalk_export_api.py tests/test_w09_lookup_crosswalk_export_persistence.py tests/test_kan96_lookup_crosswalk_export_dataset.py
```

PostgreSQL 15 staging/CI and the original external PAIR-002 source extract are not available in this local environment and are not claimed as tested. The PR CI result is pending until GitHub Actions completes.

![W09 Canonical Crosswalk and PAIR-002 hold UI, Mock Adapter only](./W09_PAIR002_Crosswalk_UI_Mock_Evidence.png)

> Screenshot is explicitly labeled Mock Adapter; it is a UI demonstration, not evidence of a live API/database retest.

## Guardrails and remaining blockers

- No threshold, auto-activation, or source-system writeback change was made.
- Local regression uses synthetic data and SQLite. It does not substitute for a PostgreSQL 15 integration run.
- The exact original PAIR-002 QA extract/build associated with the reported 99% observation was not present; see [W09_PAIR002_Retest_Evidence.md](./W09_PAIR002_Retest_Evidence.md).

## Related deliverables

- [W09_PAIR002_Retest_Evidence.md](./W09_PAIR002_Retest_Evidence.md)
- [W09_Evidence_Traceability_Report.md](./W09_Evidence_Traceability_Report.md)
- [W09_Crosswalk_Consistency_Test.md](./W09_Crosswalk_Consistency_Test.md)
- [W09_Regression_Test_Result_Evidence.png](./W09_Regression_Test_Result_Evidence.png) — visual summary of the local regression result.
- [W09_PAIR002_Crosswalk_UI_Mock_Evidence.png](./W09_PAIR002_Crosswalk_UI_Mock_Evidence.png) — UI illustration only, not live backend evidence.
