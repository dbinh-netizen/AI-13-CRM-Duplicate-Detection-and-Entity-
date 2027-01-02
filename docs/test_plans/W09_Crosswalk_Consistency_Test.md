# W09 Crosswalk Consistency Test

**Regression:** `tests/test_w09_lookup_crosswalk_export_persistence.py::test_w09_matching_evidence_snapshot_versions_match_current_crosswalk`

## Assertions

Using isolated, synthetic W09 records, the test:

1. Pins the matching candidate to the exact `SourceRecordVersion` IDs for both source records.
2. Persists evidence with matching left/right provenance and the scoring policy version.
3. Builds the server-side evidence snapshot twice and verifies its fingerprint is deterministic, the evidence IDs are complete, and freshness is true.
4. Queries the current operational crosswalk under the fixture approver's access scope.
5. For each candidate source record, verifies:
   - an active crosswalk row exists;
   - the row resolves to the expected canonical entity;
   - the crosswalk pinned source version equals the version in the matching snapshot; and
   - the pinned version is still the record's current version.

This is a consistency check, not an activation path: no matching score or evidence causes a canonical link to be created. The fixture's canonical membership is already approved, and the test only compares its version lineage with the matching evidence.

## Correction and invalid mapping coverage

Existing W08/W09 regressions complement this direct consistency assertion:

- HELD, stale, RETRACTED, and superseded mappings are excluded from current usable lookup/crosswalk/export.
- Split/Unlink/correction history is retained; affected exports are marked superseded rather than presented as current.
- Replay of the same correction is idempotent; stale mapping/version pins and failed transactions do not mutate canonical state.
- Distinctness/rejected-pair protections survive a later matching assessment.

See the exact test command and final local result in [W09_Matching_Safety_Regression_Report.md](./W09_Matching_Safety_Regression_Report.md). PostgreSQL-specific runtime behavior remains subject to CI/staging verification.
