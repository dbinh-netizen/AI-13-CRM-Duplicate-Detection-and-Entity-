# PAIR-002 Root Cause and W06 Matching Safety Report

## Executive summary

The W05 PAIR-002 fixture pairs `CRM_A / ACC-2010` (ACCOUNT, COMPANY) with
`CRM_B / ACC-2015` (ACCOUNT, BRANCH). Both tax identifiers have the same
Vietnamese tax root (`0314892100`), but the branch record carries a different
full identifier (`0314892100-001`). The matching engine previously treated a
shared tax root as an identity match and did not add a conflict. The persistence
layer then assigned `MERGE_CANDIDATE` from the score threshold without
considering unresolved conflicts.

The synthetic W05 fixture produced a score of **85.9**, not the **99%** cited
in the QA report. The exact QA data, record IDs, build identifier, and source
system payload were not present in this workspace, so the exact 99% observation
and the suspected `ACC001` collision cannot be independently reproduced here.
The regression below recreates the documented ACC-2010/ACC-2015 case on the
current local build.

## Source-record reconciliation

| Field | Left | Right |
|---|---|---|
| Source system | `CRM_A` | `CRM_B` |
| Source key | `ACC-2010` | `ACC-2015` |
| Entity pool / record type | `ACCOUNT` | `ACCOUNT` |
| Entity subtype | `COMPANY` | `BRANCH` |
| Tax identifier | `0314892100` | `0314892100-001` |
| Tax root | `0314892100` | `0314892100` |
| Source-record version | Version 1 in the synthetic ingest fixture; UUIDs are generated per run | Version 1 in the synthetic ingest fixture; UUIDs are generated per run |
| Candidate ID | Generated for the run; asserted through the persisted `CandidatePair` and API | Same candidate pair |

The fixture does **not** contain an `ACC001` duplicate. Source keys are
system-scoped; the two records above have distinct source keys and distinct
source systems. A QA-side collision must be checked against the original
source-system/key/version values rather than treating `source_key` as globally
unique.

## Root-cause localization

1. **Source mapping:** `build_source_record_input` retained `entity_subtype`
   and tax values. The test verifies COMPANY and BRANCH reach the scorer.
2. **Matching Engine (primary defect):** tax-root equality returned a positive
   TAX_ID score while failing to emit `PARENT_BRANCH_RELATIONSHIP` for different
   full identifiers at different hierarchy levels. In-scope authoritative
   identifiers with the same type, issuer, jurisdiction, role, and entity level
   also were not compared as scoped identifiers.
3. **Evidence generation:** the scorer's conflict list was not represented as
   a blocking evidence row with the conflicting raw values.
4. **Persistence (coupled defect):** candidate category and tier were derived
   only from score thresholds; unresolved blocking conflicts were discarded.
5. **Backend/API mapping:** the existing record/source-system mapping was
   preserved. The updated regression verifies source system, source key,
   subtype, evidence, candidate hold, and conflict flags through the candidate
   APIs. A separate frontend runtime/browser integration with an external
   deployment was not available.

## Fix and safety behavior

- The scorer emits a hold-worthy conflict for branch/head-office tax-root
  relationships with different full identifiers and for differing
  authoritative identifiers in the same scope.
- Evidence records retain both raw and normalized values and distinguish
  support from conflict. Authoritative conflicts set `blocks_same_entity`.
- Candidate persistence writes `same_entity_blocked=true`,
  `decision_tier=REVIEW_REQUIRED`, and `proposed_category=HOLD_CONFLICT`
  regardless of a high similarity score.
- Review Workspace responses include `matching_evidence`: rule versions,
  score components, supporting and conflicting evidence, conflict flags,
  candidate-generation blocking paths, and explicit evidence limitations.
- Cluster proposals require direct, conflict-free pairwise evidence for every
  pair of members. A transitive A-B/B-C path alone, shared phone/email/address alone,
  a blocking identifier conflict, or an active distinctness constraint prevents
  cluster proposal.
- No matching or cluster path approves a review or activates a canonical
  identity link. Human review remains mandatory.
- Missing names stay `MISSING`/`NEUTRAL`; evidence explanations are taken from
  the actual score detail rather than generated independently.

## Regression and integration evidence

The synthetic PAIR-002 test exercises ingest -> source mapping -> scorer ->
evidence persistence -> candidate list/detail/evidence APIs. The synthetic
three-record cluster fixture covers transitive-only edges, identifier conflict,
shared phone, shared address, and a complete safe triangle.

Run the focused checks from the repository root:

```powershell
python -m pytest -q tests/test_pair002_reconciliation.py tests/test_matching_validation.py tests/test_w06_matching_safety.py
```

Additional candidate, matching integration, and approval-safety checks:

```powershell
python -m pytest -q tests/test_matching_pipeline.py tests/test_matching_integration.py tests/test_candidate_api.py tests/test_candidate_phase2a_api.py tests/test_review_safety.py tests/test_w06_approval_safety_audit.py tests/test_pair002_reconciliation.py tests/test_w06_matching_safety.py
```

Focused final regression command above: **34 passed, 1 warning**. The broader
matching/API/approval integration command above passed **73 tests**. The full
suite command `python -m pytest -q` passed **318 tests** with **237 deprecation
warnings**. The complete run preceded the final defensive BUG-02 explanation
assertion and shared-email fixture addition; both passed in the 34-test final
focused run. These local SQLite tests do not substitute for QA rerunning the
exact source extract/build or for a shared PostgreSQL staging run.

## BA / Data/API contract review notes

Feedback prepared for BA:

1. Treat `source_key` as unique only within `source_system`; include
   `source_record_id`, source system, source key, record type/subtype, and
   source-record version in PAIR-002 evidence.
2. Keep the score and its component weights for audit, but make unresolved
   authoritative conflicts override score-threshold categories with a hold.
3. Define identifier scope explicitly (`identifier_type`, issuer,
   jurisdiction, role/primary status, entity level) and define branch/head-office
   relationships separately from same-entity identity.
4. Review Workspace should render support and conflict separately and display
   that a candidate is advisory, shared contact/address data may not be unique,
   and missing fields are neutral.
5. Define cluster suggestions as complete pairwise checks, not connected
   components alone; preserve active `MUST_NOT_MERGE` decisions.

These are documented review comments; no BA communication channel or external
QA environment was available from this workspace, so neither external review nor
integrated QA sign-off is claimed.
