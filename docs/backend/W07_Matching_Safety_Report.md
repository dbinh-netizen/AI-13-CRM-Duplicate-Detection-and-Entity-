# W07 Matching Safety and Canonical Identity Evidence

**Status:** implementation and local regression evidence recorded; external Data/QA/BA sign-off remains outstanding.  
**Date:** 2026-12-12  
**Scope:** W05/W06 reconciliation, original PAIR-002 (GT-005), cluster safety, evidence provenance, and activation guards.

## 1. Executive summary

PR #23 (`Fix W06 matching conflict and cluster safety`) is already merged. Its base is
`aa5de7eb1250355d780970a15ca31a8b747e52c7`; the merge commit is
`2ae53a71dd4737fe3717a7b76220f4a373056adb`. The merge contains 13 changed files
(1,177 additions, 30 deletions), including the matching/evidence implementation,
PAIR-002 and cluster regressions, and the W06 root-cause report.

The original repository fixture identifies `GT-005: ACC001 ↔ CUS014` as a match.
The source extract also contains a second, materially different `ACC001` row in
the same `CRM_A` source system. Intake correctly quarantines both `ACC001` rows
as `CONFLICTING_DUPLICATE_KEY`; therefore neither row has a persisted source
record ID, record version, nor a candidate pair in this local intake run.

For forensic comparison only, scoring the documented `Ánh Dương` row directly
against `CUS014` yields **100.00**, with exact normalized matches on tax ID,
company name, phone, email, and address. The second `ACC001` row against
`CUS014` scores **24.53** and has negative tax/name/phone/email evidence. This
fixture does not reproduce a false-positive match on the documented true-match
pair. It reproduces a duplicate-source-key intake quarantine that prevents a
safe, versioned candidate from being formed. The reported QA observation of
99% cannot be independently confirmed without its exact source extract,
build/run identifier, and record versions.

A separate W06 fixture covers the false-positive risk: `ACC-2010` (COMPANY)
and `ACC-2015` (BRANCH) score **85.9** because the tax root is shared while
full identifiers differ. The scorer records `PARENT_BRANCH_RELATIONSHIP`,
and the pipeline persists `HOLD_CONFLICT` with `same_entity_blocked=true`.
This is a supplementary safety fixture, not the original `ACC001`/`CUS014`
source pair.

## 2. PAIR-002 source evidence and normalization

### Original source rows

| Source row | Source system / key | Raw values | Intake result |
|---|---|---|---|
| Original GT-005 side | `CRM_A / ACC001` (first row in `accounts_source_a.csv`) | Ánh Dương; tax `0312345678`; phone `0901234567`; `contact@anhduong.vn`; `12 Nguyễn Huệ, Quận 1, TP.HCM` | Quarantined because `ACC001` conflicts with another row under the same source system |
| Conflicting duplicate | `CRM_A / ACC001` (second row in `accounts_source_a.csv`) | Sao Mai; tax `0399887766`; phone `0909998888`; `info@saomai.vn`; `100 Nguyễn Huệ, Quận 1, TP.HCM` | Quarantined with the first row as `CONFLICTING_DUPLICATE_KEY` |
| Original GT-005 other side | `CRM_B / CUS014` (`accounts_source_b.csv`) | Ánh Dương; tax `0312345678`; phone `0901 234 567`; `CONTACT@ANHDUONG.VN`; `12 Nguyen Hue, Quan 1, TP.HCM` | Valid intake row |

| Compared attributes | First `ACC001` normalized | `CUS014` normalized | Score / evidence |
|---|---|---|---|
| Company name | `ANH DUONG` | `ANH DUONG` | 100, positive |
| Tax identifier | `0312345678` | `0312345678` | 100, positive |
| Phone | `0901234567` | `0901234567` | 100, positive |
| Email | `contact@anhduong.vn` | `contact@anhduong.vn` | 100, positive |
| Address | `:12 NGUYEN HUE QUAN 1 TP HCM` | `:12 NGUYEN HUE QUAN 1 TP HCM` | 100, positive |
| Total | — | — | **100.00**; raw name variation is flagged as `BRAND_MATCH_LEGAL_VARIANCE`, not as an identity-blocking conflict |

The alternative `ACC001`/`CUS014` comparison has score **24.53**. Tax ID,
company name, phone, and email are negative; its similar street/address
components do not override those negative signals.

### Source key and version lineage

- Source keys are source-system scoped. Here, `ACC001` is duplicated **within**
  `CRM_A`, so intake does not select one row arbitrarily.
- `CUS014` is unique in `CRM_B`.
- The original quarantined `ACC001` rows have no persisted `source_record_id`
  or `SourceRecordVersion`; consequently, an actual source-version evidence
  reference or candidate evidence API response cannot exist for this pair yet.
- The new regression uses explicit fixture row anchors for forensic scoring and
  asserts that no version ID is fabricated. It does not represent a persisted
  candidate or claim an API-level source lineage for quarantined data.

### Before / after evidence

| Stage | Result |
|---|---|
| Before intake reconciliation | Selecting a record by the non-unique key `ACC001` could ambiguously refer to either company; the repository ground truth does not make the conflicting row safe to select. |
| Current intake result | Both `CRM_A / ACC001` rows are quarantined; `CRM_B / CUS014` remains valid. No candidate pair or canonical link can be formed from this pair until Data resolves the source-key collision and re-ingests versioned records. |
| Current direct scoring diagnostic | The exact GT-005 company pair scores 100.00; the other `ACC001` row scores 24.53. The diagnostic is not persisted matching evidence because the first row is quarantined. |

## 3. W05–W06 false-positive safety reconciliation

The PAIR-002 regression in `tests/test_pair002_reconciliation.py` is a
**supplementary W06 fixture** (`ACC-2010` / `ACC-2015`), distinct from the
original GT-005 fixture above. It verifies:

- Total score remains **85.9**; the TAX_ID component is a match on the common
  tax root, and the component explanation retains the COMPANY/BRANCH context.
- The full tax identifiers (`0314892100` and `0314892100-001`) and hierarchy
  difference generate `PARENT_BRANCH_RELATIONSHIP`.
- Persisted candidate state is `HOLD_CONFLICT` and `same_entity_blocked=true`.
- The conflicting evidence is retained through candidate list/detail/evidence
  APIs with source system, source key, record type/subtype, and candidate
  version metadata.
- A high similarity score cannot silently suppress a blocking identifier
  conflict or create an active Canonical Entity/Entity Link.

The root-cause analysis and original W06 implementation are preserved in
`PAIR002_Root_Cause_Report.md`; PR #23 adds the scorer, evidence, candidate
API, persistence, and cluster regression changes relative to baseline.

## 4. Cluster safety and evidence

Cluster formation continues to require direct, conflict-free pairwise evidence
for every pair of members. A connected A–B–C path alone is insufficient.
`tests/test_w06_matching_safety.py` covers:

- A–B and B–C without direct A–C evidence: blocked for missing direct evidence.
- A–B and B–C with an A–C identity conflict: blocked for unresolved identity
  conflict; no cluster is created.
- Shared phone, email, or address without direct identity evidence: blocked.
- Complete, conflict-free, direct pairwise evidence: a candidate cluster may
  be proposed; it is not an approval or activation.

W07 adds a read-only diagnostic at
`GET /api/review/cluster-safety?matching_run_id=<UUID>&entity_pool=ACCOUNT`.
It returns each candidate component's source-record membership, candidate
pair IDs, `ELIGIBLE`/`BLOCKED` status, and explicit hold/block reasons. The
route requires an active authorized review user and does not create or activate
a cluster.

## 5. Canonical Identity and distinctness safety

- Candidate matching remains advisory. Matching score alone does not create
  or activate a Canonical Entity or Entity Link.
- Review proposal/adjudication remains subject to Maker–Checker,
  active-user/role checks, current evidence snapshots, and pair conflict guards.
- Canonical activation requires a valid independently approved decision and
  matching source-version snapshot. Existing W06 approval-safety regressions
  verify blocked candidates and missing/invalid approval cannot activate
  canonical memberships.
- Distinctness constraints remain a cluster hold condition. Cluster evaluation
  surfaces the reason; activation/review guardrails remain authoritative.

## 6. Regression commands and results

Focused PAIR-002 and cluster-safety regression:

```powershell
python -m pytest -q tests/test_w07_pair002_original_fixture.py tests/test_pair002_reconciliation.py tests/test_w06_matching_safety.py
```

Result: **15 passed, 1 warning** (Starlette/AnyIO deprecation warning).

The broader targeted integration command includes matching, candidate APIs,
review routes, source-version persistence, intake, and approval safety:

```powershell
python -m pytest -q tests/test_w07_pair002_original_fixture.py tests/test_pair002_reconciliation.py tests/test_matching_validation.py tests/test_matching_pipeline.py tests/test_matching_integration.py tests/test_candidate_api.py tests/test_candidate_phase2a_api.py tests/test_review_routes.py tests/test_review_safety.py tests/test_w06_approval_safety_audit.py tests/test_w06_matching_safety.py tests/test_w06_review_persistence.py tests/test_kan66_intake_and_evidence.py
```

Result: **200 passed, 83 warnings in 391.72s**. Warnings are existing
Starlette/AnyIO and Alembic deprecation warnings.

## 7. PR, review, CI, and external blockers

- PR #23 was merged on 2026-12-09; its GitHub review is **APPROVED**.
- The six reported PR check runs completed with **success**:
  `postgres-intake-concurrency`, `postgres-w06-governance`, and
  `verify-integration` (each represented in two runs).
- PR #23 is closed/merged and cannot be updated in place. This W07 work is a
  local follow-up; a new PR or PM-approved integration route is needed to
  submit these changes.
- QA/Data have not supplied the exact 99% observation, an authoritative
  versioned source extract for `ACC001`/`CUS014`, or a staging retest result.
  Until the duplicate `CRM_A / ACC001` key is corrected/explicitly adjudicated,
  the original pair cannot produce persisted candidate evidence or a safe
  Canonical Entity Link.
- BA confirmation of proposal eligibility and cluster threshold policy, and
  PM acceptance of the W07 follow-up, remain external sign-off items. No
  external approval or QA retest is claimed here.

## 8. Deliverable index

| Deliverable | Evidence |
|---|---|
| W07 Matching Safety Report | This report |
| W07 PAIR-002 regression fixture | `tests/test_w07_pair002_original_fixture.py`, using the original source CSVs and GT-005 ground truth |
| W07 cluster safety test | `tests/test_w06_matching_safety.py` (A–B–C conflict, transitive-only, shared identifiers, and safe complete graph) |
| W07 cluster evidence | `GET /api/review/cluster-safety` and the structured response assertions in the W07 cluster safety test |
| Source code and regression tests | `backend/review/cluster_service.py`, `backend/api/review_routes.py`, and the test files listed above |
| PR #23 review and CI evidence | Merged PR #23, approved review, six successful checks; W07 follow-up still needs a new PR or PM-approved route |
