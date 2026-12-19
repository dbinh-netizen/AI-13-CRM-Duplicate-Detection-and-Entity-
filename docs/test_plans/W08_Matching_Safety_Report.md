# W08 Matching Safety Report

## Scope delivered

- Preserved raw source payload separately from the trimmed CSV matching view so address evidence contains the exact source text.
- Exposed the matching-time and latest source versions, evidence freshness status, conflict flags, and Hold reasons in candidate detail/evidence responses.
- Reassessed changed records in incremental matching; persisted candidate rows reference the versions actually scored.
- Blocked Maker proposals on stale pair evidence (including DISTINCT decisions) and stale cluster evidence.
- Preserved one active review task for the same source-record pair across matching runs. An unproposed OPEN task is rebound to the latest candidate with an audit event; rejected DISTINCT decisions are not reopened by score alone.
- Put candidates affected by an active MUST_NOT_MERGE constraint into HOLD_CONFLICT and prevented cluster creation.
- Revalidated all direct member pairs and their freshness for cluster safety; previously split clusters cannot be automatically recreated from the same records.

## W05-W07 carry-over

| Finding | Retest evidence |
|---|---|
| BUG-02 — Matching Explainability / PAIR-002 identity reconciliation | `tests/test_pair002_reconciliation.py`; verifies ACC-2010 and ACC-2015 mapping, explanations, score weight, conflict and version output. |
| BUG-W07-05 — raw address evidence | `tests/test_w08_matching_safety.py::test_address_evidence_retains_source_text` and the PAIR-002 end-to-end address assertion. |
| BLK-02 — distinctness, conflicts and complete transitive cluster graph | `tests/test_w06_matching_safety.py` and `tests/test_w08_matching_safety.py::test_cluster_correction_checks_all_pairs_and_split_is_not_recreated`. |

## Safety boundaries

- Matching scores remain advisory. No matching path activates canonical memberships.
- Independent approval remains required by the existing activation service.
- A source correction makes old candidate evidence stale; a subsequent incremental run creates a newly assessed candidate with new provenance.
- Explicit rejection is conservatively retained. This change does not add a manual rejected-pair reopen workflow; that needs a separately reasoned, audited business action.
- Legacy cluster evidence that cannot prove matching-time versions is reported as unverifiable; canonical activation continues to fail closed when snapshot lineage is missing.

## Regression results

- Full suite: `python -m pytest -q` — **391 passed**, exit code 0.
- Focused W08/W05-W07 suite — **39 passed**, exit code 0.
- PAIR-002 identity, raw address, score components, conflict flags, and source versions are asserted by the focused suite.

## Operational verification blocker

No separate staging PostgreSQL environment or independent approver account was available in this workspace. Tests use migrated SQLite fixtures; production staging and a human independent approval remain operational verification items.
