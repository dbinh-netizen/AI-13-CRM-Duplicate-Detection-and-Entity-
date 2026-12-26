# W08 Matching Safety Report

## PR #31 Part 1C findings and decisions

PM approved PM-31-01 through PM-31-24 for this remediation. Matching remains advisory. Review proposals, independent approval, and activation remain separate operations. The approved behavior and supporting tests are recorded below.

| Finding | Implemented behavior | Focused evidence |
|---|---|---|
| AI31-01 — Incomplete and mutable cluster evidence | Require every direct edge from the reviewed run. Keep live cross-run conflict checks. The proposal fingerprint binds candidate IDs, evidence content, and source versions. Approval and internal activation revalidate the binding. Public cluster activation remains guarded. | `test_ai31_01_*` and `test_act_snap_08` verify foreign supporting edges, foreign conflicts, changed evidence and source versions, Maker-Checker, and authorized activation with unchanged evidence. |
| AI31-02 — Review task lifecycle | Resolve one active task per pair and entity pool across runs. Refresh only to a strictly newer verified assessment and retain stale proposal and task history through supersession audit events. Use the pair advisory lock before task row locks in PostgreSQL. | `test_ai31_02_*` covers retries, supersession, fresh proposals, and SQLite writer interleavings. The PostgreSQL plan tests lock contention and ordering with separate sessions. |
| AI31-03 — Incremental reassessment | `POST /api/canonical/match-all?run_type=INCREMENTAL` uses accepted source versions and the last successful checkpoint for each matching step. `FULL` remains the default. Historical pairs losing their last shared blocker receive a new non-actionable `HOLD_LOST_BLOCKER` assessment with version lineage. The checkpoint, evidence, and task transitions commit together. | `test_ai31_03_*` verifies default and explicit execution, version changes, lost blockers, rollback and retry, and repeat input without duplicate work. |
| AI31-04 — Split and Unlink safety | Derive exact separated peers from approved persisted correction history. Honor explicit constraints and hold separated peers even when the correction created none. Unrelated pairs remain eligible, and transitive activation checks resulting membership. | `test_ai31_04_*` exercises real temporal Split and Unlink with and without constraints, historical membership queries, unrelated third records, candidate Split audit partitions, and prevention of indirect relinking. |
| AI31-05 — Rejection and suppression | A rejected DUPLICATE or approved DISTINCT remains protected across matching, queue creation, and proposal submission. Retain historical and superseded decisions. Reopening stays held pending a supported workflow with material evidence change, a recorded reason, and authorized approval. | `test_ai31_05_*` uses real adjudication followed by fresh matching and verifies the effective Hold and absence of new actionable tasks. The PostgreSQL plan also injects failure after writing a rejection and its Hold. |
| AI31-06 — Candidate worklist | Default to the latest assessment per pair and entity pool. Apply filters before pagination and totals. Include constraint-only Holds in conflict filtering and return consistent freshness, source versions, reasons, and actionability across list, detail, and evidence. Prior assessments remain available through `matching_run_id`, `include_history=true`, and direct lookup. | `test_ai31_06_*` verifies that the current score of 75 is selected over the stale historical score of 100, including list and summary counts. Candidate API tests cover historical review tasks, authorization, and identifier redaction. |
| AI31-07 — Raw address and CONTACT affiliation evidence | Preserve source payload and available raw address text, including missing-side and province-only cases. Trim CSV header names for CONTACT affiliation lookup. Keep existing weights and score rules, and redact restricted raw and normalized evidence from API responses. | `test_ai31_07_*`, `test_address_evidence_retains_source_text`, and the PAIR-002 end-to-end regression. |

There is no automatic DISTINCT decision or canonical membership change from lost blocking keys. `HOLD_LOST_BLOCKER` uses the existing `candidate_pairs.proposed_category` string column and is returned by the candidate APIs with `is_actionable=false`. The queue and proposal paths enforce that state.

The sole Alembic head is `0016`. The temporal guard uses the existing correction-history table. W07 and PR #28 verification still runs against actual revisions `0014` and `0015`. Those revisions use explicit constraints and effective review decisions while the correction-history table is absent. The guard fails closed if the history table is missing from a database that should have it.

## PostgreSQL 15 verification

**PENDING CI.** No isolated PostgreSQL 15 instance was available locally. `--check-plan` exited 0 and collected 93 selections for 108 case IDs without a PostgreSQL connection. All 72 original selections, their mappings to 93 case IDs, and the existing native test assertions were retained.

| Added case IDs | Selections | Coverage |
|---|---:|---|
| `PG-AI31-01-INCOMPLETE`, `PG-AI31-01-CROSS-RUN`, `PG-AI31-01-BINDING` | 6 | Missing edges, cross-run conflicts, evidence mutation before approval and activation, and valid unchanged activation. |
| `PG-AI31-02-CREATE`, `PG-AI31-02-CREATE-ROLLBACK`, `PG-AI31-02-REFRESH-SUBMIT`, `PG-AI31-02-REFRESH-ADJUDICATE` | 4 | Separate PostgreSQL sessions contend on the same pair across run IDs. Observe the waiting advisory lock and its owner in PostgreSQL before releasing it. Check lock order, task uniqueness, stale request rejection, and successful fresh submission. |
| `PG-AI31-03-LOST-BLOCKER`, `PG-AI31-03-CHECKPOINT-ROLLBACK` | 2 | HTTP pipeline, accepted versions, lost-blocker persistence and API visibility, and atomic retry after a failed checkpoint. |
| `PG-AI31-04-SPLIT`, `PG-AI31-04-UNLINK`, `PG-AI31-04-EXACT-PAIR` | 5 | Real temporal correction with and without explicit constraints, unrelated matching, and exact candidate Split partitions. |
| `PG-AI31-05-REJECT-ROLLBACK`, `PG-AI31-05-TERMINAL-HOLD` | 3 | Verify that a second session sees no partial task change, rejection, Hold, or audit before a forced rollback. Verify a clean retry and fresh matching after rejected DUPLICATE and approved DISTINCT. |
| `PG-AI31-06-WORKLIST` | 1 | Current and historical evidence, constraint-only conflicts, pagination, and matching totals. |

Run plan collection with `python -B .github/verification/verify_postgresql_w06.py --check-plan`. PostgreSQL runtime uses the existing disposable PostgreSQL 15 verifier and its per-test database isolation.

## Focused SQLite evidence and carry-over

- Part 1C.5 passed 37 AI31 cases, including the two pre-W08 schema compatibility cases, and 65 candidate API, PAIR-002, W07 activation, and W08 temporal persistence cases. Both runs exited 0.
- Part 1C.4 passed the 39 candidate API cases. The 18-case matching suite included PAIR-002, W08 matching safety, and intake/evidence coverage. The prior AI31 safeguards passed 52 selected cases. These groups overlap.
- BUG-02 and PAIR-002 preserve the identity conflict, explanation, version lineage, and total score of **85.9**. BLK-02 remains covered by the complete-cluster and live conflict checks.
- BUG-W07-05 retains raw address provenance. The missing-side and province-only examples scored **90** and **92**, respectively, both before and after the evidence fix. The CONTACT whitespace-header example moved from **90** to **100** because the existing affiliation component was restored.
- The original W08 report recorded 391 full-suite passes and 39 focused passes before the Part 1C remediation. Full regression on the current integration is pending.

## Backend W08 and frontend dependencies

- Live Correction remains guarded pending the Backend W08 API and data contract. The migration `0016` persistence service already supports approved temporal corrections and is exercised directly.
- The live Duplicate Review form checks persisted `same_entity_blocked` and explicit constraints. It does not yet bind `is_actionable` or `hold_reasons`, so it can still offer a proposal on a lost-blocker assessment without an explicit constraint. The backend blocks the attempt. The dashboard also derives its conflict display from evidence rows, which can omit a constraint-only Hold even though the API includes it in conflict filtering.
- Browser verification and full regression remain pending for the integrated worktree. PostgreSQL runtime remains pending CI.
