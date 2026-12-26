# W08 Correction Safety Test

## Scenarios

1. **Correction in a three-record cluster:** create A-B, A-C, and B-C with direct supporting evidence, change C after matching, and validate the entire 3-pair graph. The existing cluster reports stale evidence rather than validating only the pair being edited.
2. **Split:** retain the original split cluster and removed memberships; rerunning cluster creation does not recreate a cluster from the same records.
3. **W06 DISTINCT and legacy Unlink:** approve a real Maker proposal through an independent Checker and rerun matching. The approved constraint holds the pair and prevents cluster creation. Direct legacy Unlink returns HTTP 409 for an authorized caller and leaves the decision, constraint, and audit history intact.
4. **Approved W08 batch SPLIT and UNLINK:** run full and incremental matching after correction. Cross-group pairs stay on Hold and outside the active review queue. Verified members moved to a shared destination and unrelated eligible pairs can still be matched. Missing lineage keeps the inferred Hold in effect.

## Focused tests

- `tests/test_w08_matching_safety.py::test_cluster_correction_checks_all_pairs_and_split_is_not_recreated`
- `tests/test_w08_matching_safety.py::test_independently_approved_distinct_pair_is_held_in_later_matching_run`
- `tests/test_w08_matching_safety.py::test_pr32_matching_after_approved_batch_correction`
- `tests/test_w06_approval_safety_audit.py::test_legacy_resolution_mutation_guards`

## PR31 baseline evidence

PASS — both scenarios are included in the focused W08/W05-W07 command recorded in [W08_Regression_Report.md](./W08_Regression_Report.md): **39 passed**. Full suite: **391 passed**.

## PR33 verification

See the [PostgreSQL verification report](../database_erd/W08_PostgreSQL_Verification_Report.md#4-pr-33-part-1c4-verification-at-revision-0017) for the revised test inventory, SQLite evidence, and PostgreSQL runtime status.
