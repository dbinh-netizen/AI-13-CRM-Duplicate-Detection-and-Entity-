# KAN-76 Data Reconciliation Report and Canonical Identity Validation

Part 1C scope reassessment and verification update: 2026-12-14.

## Evidence basis and scope limits

The five documents under `review-evidence/PR25` are member-authored W07-DATA deliverables. They were read as reference evidence and were not modified. They are not formal Jira Acceptance Criteria. The available PR scope is the title `[W07][DATA][KAN-76] Complete CSV regression fixtures, snapshot manifests, source evidence and canonical identity datasets`; it does not state a required number of historical CSVs or an explicit version-transition rule.

The official KAN-76 Jira Description, Acceptance Criteria, W07 task assignment, and an approved canonical dataset schema were unavailable in the repository and no Jira connector was available. The PR page could not be read through the browser tool. No missing criteria have been inferred. The distinction used below is:

- **Explicit approved requirement:** none was available for KAN-76.
- **Member-declared behavior:** behavior described in the five W07 deliverables.
- **Existing implemented contract:** behavior enforced by checked-in intake, source-version, canonical, and regression code.
- **Reviewer-added verification:** six checks added after the original PR tests.
- **Unapproved assumption:** a test or fixture claim with no approved source requirement.

## Requirements traceability matrix

| Requirement or claim | Authority class and reference | Original deliverable | Existing implementation | Reviewer-added assertion | Verification status |
|---|---|---|---|---|---|
| W07 CSV regression snapshots | Member-declared: `W07_CSV_Regression_Fixtures.md`; PR title covers CSV regression fixtures | Three files: `accounts_w07_regression_a.csv`, `accounts_w07_regression_b.csv`, `contacts_w07_regression.csv` | Intake pipeline consumes all three | Row-level status and key checks | **Verified:** 20 rows; 15 accepted, 5 quarantined, 0 rejected; bytes match the three manifests |
| Snapshot manifests | Member-declared: `W07_Snapshot_Manifest.md`; existing manifest-aware intake tests | One manifest per listed snapshot | `_load_external_manifest` and `StorageAdapter` enforce the manifest in the tested path | SHA-256, row count, and replay assertions | **Verified:** all three manifest hashes and counts match; idempotent replay tests pass |
| Source evidence structure and four immutable fields | Member-declared: `W07_Source_Evidence_Dataset.md`; application versioning model | W07 source-evidence JSON plus inherited W06 evidence | Source version records retain source identity and version; W06 PAIR-002 evidence remains in its original fixture | Physical source-row resolution and provenance consistency | **Verified for references now present:** source system, source entity type, source key, and record version align with their cited rows. No W07 historical v1 payload is present |
| Immutable raw provenance and PAIR-002 preservation | Member-declared W07/W06 deliverables and existing W06 tests | W06 evidence JSON/CSV and PAIR-002 regression | Source payload versioning and matching/review code | KAN-66, W06, and PAIR-002 regression assertions | **Verified:** W06 files are unchanged; requested KAN-66, W06 safety, and PAIR-002 tests pass |
| W07 `v1 -> v2` transition | Member-declared only: W07 source-evidence and canonical-identity documents | The three W07 snapshots contain one row for `ACC-W07-001`; no separate historical record for that key | A first stored payload is version 1; `save_version` increments only when a subsequent payload exists | Assertions expected a historical physical CSV and a transition | **Not an approved KAN-76 requirement on available evidence.** Current fixture is corrected to the supported initial version. The member-declared transition is not demonstrated and remains a business-contract question if required |
| Multi-source merge and field precedence | Member-declared: `W07_Canonical_Identity_Dataset.md`; implemented `GoldenRecordService` policies | CAN-ACC-W07-001 and CAN-ACC-W07-002 expected records | Source priority, verified tax code, and latest valid phone behavior | Existing PR service test plus provenance checks | **Verified** for the values supported by current source rows and service policies |
| Singleton and distinct-entity scenarios | Member-declared canonical dataset | CAN-ACC-W07-003 and CAN-ACC-W07-004 | Golden record service can consolidate current source members; matching algorithm was not changed | Single-member value/source checks | **Partial:** CAN-ACC-W07-004 tax code is verified. The declared similar-name case cannot be fully demonstrated because its source row has an empty legal name. The scenario and no-merge relationship are retained and this limitation is explicit |
| Golden record values | Member-declared canonical dataset; implemented `GoldenRecordService` | Golden-record expected values and winning-source metadata | Empty fields are omitted; `VERIFIED_VALUE` chooses a 10- or 13-digit numeric tax code | Single-member golden/source equality; runtime service test | **Verified after correction:** CAN-ACC-W07-004 yields tax code `0317778899` and no legal-name field |
| Contact-to-Account behavior | Member-declared canonical dataset; implemented `ContactAccountResolver` and export status mapping | CAN-CON-W07-001 | Resolver returns `PENDING_REVIEW` for `PER-W07-003`; unresolved export status is `PENDING` | Original service test was updated in Part 1B to assert observed status | **Runtime verified:** candidate remains CAN-ACC-W07-001; status is pending, not approval |
| Regression and reconciliation documentation | PR title, four original PR test functions, and repository tests | Original KAN-76 test file and reconciliation report | Existing tests remain present | Six additional reviewer tests remain; invalid source/value references were repaired | **Verified:** all four original test functions remain; current KAN-76 file has ten tests and all pass |

## Snapshot integrity and row-level intake

The three checked-in CSV files parse as UTF-8 CSV, have the declared row counts, and match the sibling manifest SHA-256 values. The original CSV and manifest blobs are unchanged from the feature commit:

| CSV | Rows | SHA-256 | Result |
|---|---:|---|---|
| `accounts_w07_regression_a.csv` | 8 | `5c0c4f327329681c03fb21e92df410ce3d6ab4c427f25c6ab75c1fe9f507af13` | Verified |
| `accounts_w07_regression_b.csv` | 6 | `bd140d1dbf61396a27894c4fb748c34a62e815c7fef76c381ae597fd0bb5eabe` | Verified |
| `contacts_w07_regression.csv` | 6 | `2eee957680491908cbde8f4554cdfb29757404182704f0c63543dc44984bec88` | Verified |

Verified row-level W07 intake: **20 rows, 15 accepted, 5 quarantined, and 0 rejected**. The rows remain in the three original snapshots; no CSV row was changed. Duplicates and invalid rows retain their actual classifications, even where member prose described a different row allocation.

## D-04 ? missing historical source artifact

The exact missing-file reference is `data/fixtures/w07_source_evidence/source_evidence_dataset.json` at `w07_regression_evidence[0].versions[0].provenance.source_file` and `.source_row_anchor`: `accounts_w07_regression_a_v1.csv` and `accounts_w07_regression_a_v1.csv:line_2`. The paired `source_file` and `line_2` syntax denotes a physical file-row reference in this fixture. The W07 snapshot and manifest deliverables enumerate three CSVs; no approved KAN-76 criterion requires a fourth file or a separate physical CSV for every version.

The current checked-in row for `ACC-W07-001` is in `accounts_w07_regression_a.csv:line_2`. That CSV has no `record_version` column. A fresh intake of the row creates the initial source version, version 1. No authentic historical payload for that W07 key was found in the available fixture set; the claimed `v1 -> v2` transition was member-declared but not independently backed.

The source-evidence fixture now cites the existing W07 row as current version 1. The canonical fixture no longer presents a fabricated historical membership or claims a version transition. No fourth CSV, synthetic payload, or new source record was created. **Disposition: VALID ? FIX DATA OR REFERENCE** for the dangling physical pointer; the separate-file requirement is unsupported. The transition claim remains unverified and requires an approved requirement/evidence source only if the business owner considers it mandatory.

## D-05 ? incorrect historical provenance

The previous CAN-ACC-W07-001 historical member cited `accounts_evidence_v1.csv:line_2` with source key `ACC-W07-001`. That W06 CSV row is actually `CRM_A / COMPANY / ACC-EV-01`; it does not contain the W07 key. The row has no `record_version` column. It cannot establish W07 ACC-W07-001 history, and it was not relabeled. W06 files and PAIR-002 behavior remain unchanged.

The unsupported historical member and its W06 pointer were removed from the W07 canonical expectation. The current W07 member retains the four provenance values `CRM_A / COMPANY / ACC-W07-001 / version 1`, tied to the actual W07 CSV row. Runtime intake confirms version 1. No required current provenance relationship was removed. **Disposition: VALID ? FIX DATA OR REFERENCE.** A historical W07 version remains unavailable; if an approved KAN-76 criterion requires that transition, authentic source evidence must be supplied.

## D-06 ? unsupported golden values and preserved no-merge scenario

The only source member for CAN-ACC-W07-004 points to `accounts_w07_regression_a.csv:line_5`, row key `ACC-W07-004`, entity type `COMPANY`. Its source values are blank `legal_name`, tax code `0317778899`, phone `0912345678`, email `sales@noname.vn`, and address `12 Le Loi, Q1, HCM`. The fixture's prior legal name `Cong ty TNHH Minh Phat Ha Noi` and tax code `0108887766` were unsupported by that row.

The expected member raw values now match the CSV. The golden fixture now declares tax code `0317778899` with strategy `VERIFIED_VALUE`; it does not declare a legal-name golden field. `GoldenRecordService` omits empty candidate values and accepts this ten-digit tax code, and the SQLite service verification confirms the same result. No source row was changed and no legal name was invented.

The scenario label `SIMILAR_NAME_DISTINCT_ENTITY_NO_MERGE` and `non_merge_against=CAN-ACC-W07-003` are retained. The row's empty legal name means the current data cannot demonstrate the similar-name part of that scenario; only the observed distinct tax code (`0317778899` versus `0316665544`) is supported. No easier test case or matching behavior was substituted. **Disposition: VALID ? FIX DATA OR REFERENCE** for golden values; **BUSINESS CONTRACT PENDING** for whether the incomplete similar-name no-merge scenario is an approved acceptance criterion.

## Reviewer-added failing assertion audit

| Test and origin | Exact failing assertion | Requirement/evidence | Disposition |
|---|---|---|---|
| `test_w07_source_evidence_provenance_resolves_to_source_rows` ? reviewer-added | `_source_row_for_provenance`: `assert source_path is not None`, followed by row-anchor and identity-field equality | A present `source_file` plus `source_row_anchor` is a physical row reference. The referenced v1 file was not in the three-snapshot deliverable set. The test did not establish that KAN-76 required a fourth file. The fixture now references the existing current row as version 1 | **VALID ? FIX DATA OR REFERENCE.** The row-reference checks are retained; no fourth file is required or created |
| `test_w07_canonical_members_resolve_to_source_rows` ? reviewer-added | `assert source_row[field] == value` for each member raw value, and version consistency when the member duplicates that field at top level | It exposed the W07-to-W06 key mismatch and unsupported historical raw values. CAN-ACC-W07-004 stores its record version in nested provenance, so the test now checks that mandatory provenance version and only compares a duplicate top-level version when present | **VALID ? FIX DATA OR REFERENCE** for the wrong W06 link; **INCORRECT ASSUMPTION ? CORRECT ASSERTION WITH EVIDENCE** for requiring a duplicate top-level version in every member shape |
| `test_w07_single_member_golden_fields_match_source_fixture` ? reviewer-added | `assert golden_field["value"] == source_row[field]` for a single-member golden field | Source row directly disproves both old CAN-ACC-W07-004 expected values. GoldenRecordService omits empty legal names and retains the verified tax value | **VALID ? FIX DATA OR REFERENCE.** Expected fixture and runtime golden verification were corrected |

The four original PR test functions remain in the file. Six reviewer-added tests remain enabled. No test was deleted, skipped, xfailed, or bypassed. The corrected test now accepts the original fixture's nested-provenance shape without dropping the required four-field provenance checks.

## Preserved remediation and scope

D-01 scoped LF checkout rule, D-02 inherited W06 evidence count, D-03 source provenance entity types, D-07 pending Contact relationship status, DATA-08 row-level intake reconciliation, DATA-09 ACCOUNT/CONTACT canonical root types, and DATA-10 reconciliation documentation remain in place. The five original W07 reference documents, three CSV snapshots, three manifests, W06 source evidence, and PAIR-002 behavior are unchanged. No Part 1C backend, frontend, ORM, migration, RBAC, CI, or matching-algorithm change was made. No additional snapshot, source record, historical payload, or production requirement was introduced.

## Verification commands and results

All pytest commands used the project venv, disabled pytest cache, and used a Part 1C-specific `--basetemp` beneath `C:\Users\dbinh\Desktop\CMR_AI-13\pr25-part1c-test-temp-elevated-20261214`. `TEMP` and `TMP` pointed to that same temp root.

| Gate | Command arguments | Result | Exit |
|---|---|---:|---:|
| KAN-76 focused | `pytest.exe -q -p no:cacheprovider --basetemp <temp>\kan76 tests/test_kan76_regression_and_canonical.py` | 10 passed, 1 warning | 0 |
| KAN-66 regression | `pytest.exe -q -p no:cacheprovider --basetemp <temp>\kan66 tests/test_kan66_intake_and_evidence.py` | 11 passed, 1 warning | 0 |
| W07 Canonical Entity Registry | `pytest.exe -q -p no:cacheprovider --basetemp <temp>\registry tests/test_w07_canonical_entity_registry.py` | 10 passed, 18 warnings | 0 |
| W06 Matching Safety | `pytest.exe -q -p no:cacheprovider --basetemp <temp>\matching-safety tests/test_w06_matching_safety.py` | 12 passed, 1 warning | 0 |
| PAIR-002 | `pytest.exe -q -p no:cacheprovider --basetemp <temp>\pair002 tests/test_pair002_reconciliation.py tests/test_kan66_intake_and_evidence.py::test_pair002_acc001_conflict_reconciliation tests/test_w06_review_persistence.py::test_w06_02_pair_002_source_key_distinction_across_sources` | 3 passed, 2 warnings | 0 |
| Full SQLite regression | `pytest.exe -q -p no:cacheprovider --basetemp <temp>\full` | 346 passed, 254 warnings, 9m14s | 0 |

The full suite count remains 346 tests, matching Part 1B's 343 passed plus 3 failed. The three prior D-04/D-05/D-06 failures are now passes; no test was removed. Warning counts are unchanged in the full suite. The one KAN-76/KAN-66 deprecation warning is from Starlette's `BlockingPortal`; the other reported warnings are the existing Alembic `path_separator` deprecation. The CSV/manifest integrity script verified all three hashes and row counts above, and the W07 row-level test verified 20/15/5/0 reconciliation.

PostgreSQL runtime verification was not available: `docker`, `psql`, and `DATABASE_URL` were absent. No PostgreSQL runtime claim is made.

## Final status and acceptance boundary

The focused KAN-76 and KAN-66 tests, W07 registry tests, W06 matching-safety tests, PAIR-002 checks, and full SQLite regression pass. The original W07 snapshots, manifests, W06 history, and PAIR-002 behavior remain intact. The dangling fourth-file reference and wrong historical W06 pointer are corrected without adding historical data. CAN-ACC-W07-004 golden values now match its source and the implemented service.

Official Jira Acceptance Criteria and the W07 assignment remain unavailable. The member-declared `v1 -> v2` transition is not evidenced by the three snapshots, and the similar-name no-merge scenario remains incomplete because the source row has no legal name. These do not establish new production requirements; they remain explicit business-contract questions for formal acceptance. Technical SQLite integration readiness is distinct from Jira acceptance and G0 approval.
