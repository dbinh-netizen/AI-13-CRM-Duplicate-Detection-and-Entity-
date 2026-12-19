# W08 Regression Report

## Result

PASS — full suite and the focused W08/W05-W07 suite.

| Command | Result |
|---|---|
| `python -m pytest -q` | **391 passed**, 282 warnings, exit code 0 (871.17s). |
| `python -m pytest -q tests/test_w08_matching_safety.py tests/test_pair002_reconciliation.py tests/test_w06_matching_safety.py tests/test_w06_review_approval_api.py tests/test_w07_stage2_security_and_safety.py` | **39 passed**, 3 warnings, exit code 0 (84.79s). |
| `python -m pytest -q tests/test_w06_review_persistence.py::test_http_def_18_activation_rejects_snapshot_that_became_stale tests/test_w06_review_persistence.py::test_http_def_rejects_unbound_proposal[HTTP-DEF-11] tests/test_w06_review_persistence.py::test_act_snap_08 tests/test_w06_review_persistence.py::test_act_snap_09 tests/test_w06_review_persistence.py::test_def_12_rejects_stale_resume tests/test_w08_matching_safety.py` | **11 passed**, 6 warnings, exit code 0 (30.88s). |

Pytest emitted a non-fatal Windows temporary-directory cleanup `PermissionError` after the test processes exited; pytest itself returned exit code 0. Warnings are existing Starlette/Alembic deprecations.

## Coverage

- PAIR-002 source identity and matching evidence explainability.
- Raw vs normalized address evidence and weighted score components.
- Stale source version detection and proposal Hold.
- Incremental re-scoring after material source change.
- Active/rejected pair review preservation across matching runs.
- Conflict-guarded matching after Unlink.
- Complete transitive cluster validation after correction and no automatic recreation after Split.
- W06/W07 review and activation safety regressions.

## Evidence

The browser screenshot of the regression evidence page is [W08_Regression_Evidence.png](./W08_Regression_Evidence.png); its source is [W08_Regression_Evidence.html](./W08_Regression_Evidence.html).
