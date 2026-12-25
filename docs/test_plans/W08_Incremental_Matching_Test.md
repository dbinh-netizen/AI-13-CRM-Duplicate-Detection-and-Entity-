# W08 Incremental Matching Test

## Scenario

The test starts with two records sharing an authoritative tax identifier, then advances one source record to a materially different identifier and runs INCREMENTAL matching with that record as the delta and the peer as unchanged input.

## Assertions

- The first run persists a non-conflicting candidate using source version 1.
- The second run re-scores the same record pair against version 2.
- The updated evidence detects `authoritative_identifier_conflict_tax_id`.
- The second candidate is held with `same_entity_blocked=True` and `proposed_category=HOLD_CONFLICT`.
- The old candidate is stale against current source versions; the reassessed candidate points to the current snapshot.
- Repeated queue creation does not create a second active review task; an unproposed OPEN task is rebound with an audit event.
- A rejected DISTINCT task is not reopened based on a later score.

## Focused test

`tests/test_w08_matching_safety.py::test_incremental_matching_reassesses_changed_source_snapshot`

## Result

PASS — included in the focused W08/W05-W07 command recorded in [W08_Regression_Report.md](./W08_Regression_Report.md): **39 passed**. The full suite also passed: **391 passed**.
