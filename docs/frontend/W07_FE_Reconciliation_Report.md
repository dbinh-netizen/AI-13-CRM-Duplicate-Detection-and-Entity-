# W07 Frontend Reconciliation Report (KAN-80)

## Part 1B integration retest addendum (2026-12-15)

The entries below describe the current PR #26 integration. The snapshot counts in the original report remain historical evidence from 2026-12-11 and were not reproduced against the Part 1B temporary database.

### Review page and handoff

- The Dashboard opened the exact ACCOUNT candidate in `duplicate_review.html`, passing its candidate UUID, both source keys, `mode=live`, and `return_to=approver`.
- Live queue data now comes only from paginated `GET /api/candidates` (`data_source=DATABASE`). Protected record payloads and evidence load from `GET /api/candidates/{id}` with the existing bearer token. The candidate list contains source keys but does not render record payloads.
- Missing bearer token left the detail panel hidden. A blocked candidate showed the backend `same_entity_blocked` restriction and disabled `same`. CONTACT with a missing name displayed neutral `NAME_MISSING` evidence.
- A browser network block on the candidate list produced an error state and no visible sample records. `mode=mock` remains an explicit, labeled local demo and does not send proposals to the backend.
- The existing PAIR-002 mock example still classified the branch/company pair as `RELATED_BUT_DISTINCT`, retained its tax-branch and entity-type conflict evidence, and did not suggest a merge.
- One RELATED proposal using `PARENT_SUBSIDIARY` received a successful response from `POST /api/review/candidates/{candidate_id}/proposal`. The local proposal store remained empty. Returning through `?screen=approver` loaded the independent Approver Queue with one pending item; no adjudication was performed.

### Canonical API and governance

- On the migrated isolated SQLite database, unauthenticated `GET /api/canonical/entities?status=ACTIVE&limit=1` returned HTTP 200 with `{ "total": 0, "entities": [] }`. `limit` is supported; the list route has no `offset` parameter. The response contains only entity summary fields and membership count.
- Runtime OpenAPI contains `GET /api/canonical/entities`; it does not contain `GET /api/canonical/entities/{id}` or `GET /api/canonical/lookup`. Detail/provenance and lookup remain backend dependencies. No canonical entities were inserted into the runtime database.
- UI normalization checks retained `ACTIVE` only for an active result, mapped `ACTIVE` with explicit `is_active=false` to a non-active state, preserved unknown status text, and display missing status as `UNKNOWN`.
- Source payloads are shown only after the protected candidate detail request. The public candidate list remains governed by the backend redaction path; frontend code does not read deprecated `/api/records`.

### Remaining verification limits

- The historical source/candidate/evidence totals (34/10/54) were not reconciled against this temporary database.
- Canonical Detail and Lookup, live canonical source mapping/provenance, and non-empty canonical status filtering cannot be runtime-verified until the backend exposes the missing routes and authoritative records.
- The full SQLite suite passed: **346 passed, 254 warnings in 359.08s**. The two previously failing ingestion tests also passed on both main baseline and integration with identical controlled `TEMP`/`TMP` and `--basetemp` settings.
- PostgreSQL runtime was not available locally: no PostgreSQL/docker commands or service were found, and loopback port 5432 was closed.
- The initial sandboxed pytest run was blocked while enumerating its own Windows temp root. Elevated local process access resolved the test environment issue without changing tests or path policy.

- **Ngày kiểm thử:** 2026-12-11 16:02:44 UTC
- **Baseline:** `main` (`2ae53a7`, Alembic `0013`) + Branch `feature/KAN-80-w07-fe-canonical-identity`
- **Phạm vi:** Retest `BUG-W05-01`, `BUG-W05-03`, `BUG-02` (Evidence Mapping & `NAME_MISSING`)

## 1. Đối soát số liệu trên cùng Snapshot Live API (`BUG-W05-01`)

| Chỉ số đối soát | `GET /api/v1/source-records` | `GET /api/candidates` | `GET /api/candidates/summary` | Khớp UI (`frontend/index.html`) | Trạng thái |
| :--- | :---: | :---: | :---: | :---: | :---: |
| Tổng Source Records | 34 | — | — | 34 | **PASS** |
| Account Pool Records | 22 | — | — | 22 | **PASS** |
| Contact Pool Records | 12 | — | — | 12 | **PASS** |
| Tổng Candidate Pairs | — | 10 | 10 | 10 | **PASS** |
| Candidate Pool: ACCOUNT | — | 9 | 9 | 9 | **PASS** |
| Candidate Pool: CONTACT | — | 1 | 1 | 1 | **PASS** |
| Tổng Evidence Items | — | 54 | — | 54 | **PASS** |

- `GET /api/candidates/summary` không có JWT trả về `HTTP 401` (fail-closed theo Contract W06-2A); có JWT `APPROVER` trả về `HTTP 200`.
- Dashboard, Sidebar, bộ lọc và phân trang trên `frontend/index.html` cùng đọc từ một snapshot Live API duy nhất, không hardcode số đếm.

## 2. Retest tách bạch nhãn Live / Mock (`BUG-W05-03`)

- Chế độ `Live FastAPI` chỉ hiển thị duy nhất nhãn `Live FastAPI`; chế độ `Mock Adapter` chỉ bật khi người dùng chọn thủ công.
- Khi Live API lỗi mạng, `401 Unauthorized` hoặc `403 Forbidden`, giao diện hiển thị rõ màn hình lỗi tương ứng và **không tự fallback ngầm sang dữ liệu Mock**.

## 3. Kiểm tra `BUG-02` — Evidence Mapping & Contract `NAME_MISSING`

- API `GET /api/candidates` đã cung cấp đầy đủ trường `matching_evidence` (`score_components`, `supporting_evidence`, `conflicting_evidence`, `conflict_flags`): **True**.
- Frontend (`renderEvidenceCard` & `FastApiAdapter.adapt`) hiển thị rõ:
  - Điểm so khớp (`similarity_score`), phân tách badge **`POSITIVE (+)`**, **`NEGATIVE • CONFLICT`**, **`NEUTRAL`** và cờ **`BLOCKS_SAME_ENTITY`**.
  - Trường hợp **`NAME_MISSING`** (theo Contract `BUG-01`): khi bản ghi thiếu `legal_name` hoặc giá trị rỗng/khoảng trắng, giao diện gắn nhãn **`NAME_MISSING (NEUTRAL)`** và thông báo không tạo bằng chứng khớp tên (không hiển thị như khớp hoặc tự điền dữ liệu giả).
