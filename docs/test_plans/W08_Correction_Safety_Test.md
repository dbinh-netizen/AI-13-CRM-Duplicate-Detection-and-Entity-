# W08 Correction Safety Test

## Scenarios

1. **Correction in a three-record cluster:** create A-B, A-C, and B-C with direct supporting evidence, change C after matching, and validate the entire 3-pair graph. The existing cluster reports stale evidence rather than validating only the pair being edited.
2. **Split:** retain the original split cluster and removed memberships; rerunning cluster creation does not recreate a cluster from the same records.
3. **Unlink:** call the resolution service to add an active MUST_NOT_MERGE constraint, then rerun matching. The pair is held and is not used to create a cluster.

## Focused tests

- `tests/test_w08_matching_safety.py::test_cluster_correction_checks_all_pairs_and_split_is_not_recreated`
- `tests/test_w08_matching_safety.py::test_unlinked_pair_is_held_in_later_matching_run`

## Result

PASS — both scenarios are included in the focused W08/W05-W07 command recorded in [W08_Regression_Report.md](./W08_Regression_Report.md): **39 passed**. Full suite: **391 passed**.
