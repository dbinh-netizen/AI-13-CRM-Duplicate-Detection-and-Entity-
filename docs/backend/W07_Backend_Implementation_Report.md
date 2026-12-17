# W07 BACKEND IMPLEMENTATION REPORT

**Dự án:** AI-13 – CRM Duplicate Detection and Entity Resolution\
**Milestone:** Jira W07 - Final Review (2026-12-15)
**Branch Backend:** `feat/backend-w07-canonical-registry`\
**Base Commit (`main`):** `6fc5a4d42ed1be105e01eec5b5ffa6da571bd774` (PR #22, #24, #25 Data, #26 FE)

> [!IMPORTANT]
> Báo cáo phân tách rõ trạng thái **Implemented**, **Tested on SQLite**, **Pending PostgreSQL verification**, **Pending Contract approval**, **Pending DB merge**, **Pending FE integration**, và **Pending QA acceptance**. **Không** tuyên bố toàn bộ Jira W07 đã hoàn tất khi còn các blocker liên nhóm.

---

## 1. Tổng quan Jira W07
Jira W07 yêu cầu khắc phục toàn bộ các điểm tồn đọng từ W05–W06 (API prefix, BUG-01, BUG-02/PAIR-002, BLK-01 Live CSV Upload, BLK-02 Review Persistence, Maker-Checker safety, RBAC, concurrency) và xây dựng nền tảng **Canonical Entity Registry API** bảo đảm an toàn kích hoạt (fail-closed cho tới khi có Canonical Activation Policy và DB migration `0014`).

## 2. Phạm vi Backend
- **Thuộc phạm vi Backend đã thực hiện (Giai đoạn 1–5B & 3B.1–3B.2):**
  - Đồng bộ baseline `origin/main` (`6fc5a4d`), bảo toàn nguyên vẹn `0014` và `CanonicalActivationService` của nhóm DB.
  - Kiểm chứng regression toàn bộ W05–W06 và chuẩn hóa `BUG-01` placeholder qua [`name_utils.py`](../../backend/canonical/name_utils.py) (không sửa `backend/matching/*` của nhóm AI hay `raw_payload`).
  - Triển khai **6 endpoint Canonical Registry Read-Only (`PROPOSED_W07`)** dưới router `/api/canonical`.
  - Triển khai **Explicit Canonical Activation HTTP API (`POST /api/canonical/decisions/{decision_id}/activate`, `PROPOSED_W07`)** trong [`activation_api_service.py`](../../backend/canonical/activation_api_service.py) tái sử dụng `CanonicalActivationService.activate_from_decision`, kèm safety guards, idempotency, và tài liệu quy tắc nghiệp vụ [W07_Business_Rules_and_Activation_Policy.md](W07_Business_Rules_and_Activation_Policy.md) (`BE_CONFIRMED – PENDING TEAM REVIEW`).
- **Ngoài phạm vi / Giữ Fail-Closed có kiểm soát:** Không sửa `backend/models/canonical.py`, `backend/canonical/activation_service.py`, `backend/matching/*`, `frontend/*.html`; giữ fail-closed đối với singleton activation, cluster activation, cross-entity merge (`C1 != C2`), `DISTINCT`, golden-record write và export; không CRM writeback.

## 3. Baseline và Branch
- **Branch làm việc:** `feat/backend-w07-canonical-registry` (đã đồng bộ fast-forward lên `origin/main` `6fc5a4d42ed1be105e01eec5b5ffa6da571bd774`).
- **PR #20-26:** Synced from main; migration 0014 and DB activation service preserved.
- **Migration `0014_canonical_entity_registry_integrity.py` & `tests/test_w07_canonical_entity_registry.py`:** Đã được đồng bộ nguyên vẹn từ PR #24 (cùng `backend/models/canonical.py`, `backend/canonical/activation_service.py`, `.github/workflows/ci-integration.yml`, `.github/verification/*`, `tests/conftest.py`).

## 4. Các chức năng kế thừa từ W05–W06
Kế thừa đầy đủ Candidate API (`/api/candidates`, `/summary`, `/{id}`, `/{id}/evidence`), Intake CSV (`/api/canonical/ingest`, `/ingest/upload`), Matching Pipeline (`/api/canonical/match-all`), và Review/Approval workflow (`/api/review/...`), đồng thời giữ khóa `POST /api/approve` (`410 Gone`) và toàn bộ export endpoints (`403`).

## 5. Regression BUG-01 (`legal_name` & `NAME_MISSING`)
- **Implemented & Tested on SQLite (Giai đoạn 3B.2):** Bổ sung [`backend/canonical/name_utils.py`](../../backend/canonical/name_utils.py) chuẩn hóa tập placeholder an toàn (`""`, whitespace, `N/A`, `NULL`, `NIL`, `-`, `--`, `---`, `.`) bằng exact match sau trim/uppercase (không dùng substring matching) tại `IntakeService`, `MatchingPipelineService.build_source_record_input`, `ContactAccountResolver` và `normalizer.enrich_normalized_fields`.
  - `IntakeService` quarantine hàng thiếu/placeholder thành `NAME_MISSING` (vẫn giữ nguyên `raw_row_data` trong `batch_row_results`), hỗ trợ fallback sang trường tên thay thế hợp lệ.
  - `MatchingPipelineService` & preview matcher không cấp placeholder như tên thật cho `SimilarityScorer` $\rightarrow$ luôn ra `MISSING`/`NEUTRAL`, bảo toàn `record_payload` gốc.
- **Giới hạn chờ BA/Data chốt thêm:** `NA`, `NONE`, `UNKNOWN` tạm chưa tự động coi là placeholder để tránh false positive; đường `intake_processor.py` (KAN-38/W04) vẫn giữ quy tắc cũ để không phá tương thích kiểm thử nền.

## 6. Regression BUG-02 / PAIR-002
- **Tested on SQLite:** Kế thừa PR #23; Backend giữ nguyên `AUTHORITATIVE_IDENTIFIER_CONFLICT`, `PARENT_BRANCH_RELATIONSHIP`, `same_entity_blocked`, `blocks_same_entity`, `left_source_record_version_id`, `right_source_record_version_id`, provenance format cũ & mới; PAIR-002 bị chặn `409` khi cố `APPROVE DUPLICATE`.
- **Pending QA acceptance:** Chờ QA retest trên dataset chính thức.

## 7. BUG-W05-02 API Prefix
- **Implemented & Tested on SQLite:** `app.openapi()` không có `/api/api/...` hay `//`; `GET /api/api/review/queue` trả `404`; đường dẫn chuẩn `/api/review/...`, `/api/candidates/...`, `/api/canonical/...`, `/api/v1/source-records/...` được bảo toàn.

## 8. Candidate List / Summary / Detail / Evidence
- **Tested on SQLite:** `/api/candidates` và `/api/candidates/summary` dùng chung bộ lọc, `total` không lệ thuộc `limit`/`offset`; `/summary`, `/{id}`, `/{id}/evidence` bảo vệ bởi JWT + DB `RECORD_VIEW`/`AUDIT_VIEW`.
- **Known limitation:** `GET /api/candidates` vẫn public để tương thích FE; chưa có snapshot transaction xuyên suốt nhiều HTTP GET riêng lẻ nếu dữ liệu thay đổi đồng thời.

## 9. BLK-01 Live CSV Upload
- **Tested on SQLite:** `POST /api/canonical/ingest/upload` (`PROPOSED_W06`) kiểm tra file rỗng, header trùng/lỗi, CSV hỏng, encoding, entity pool, giới hạn dòng/byte, rollback khi lỗi, JWT + DB RBAC; `POST /api/canonical/ingest` khóa `file_path` trong thư mục cho phép (`data/`, `INGEST_ALLOWED_DIRS`).
- **Pending FE integration & QA acceptance:** Chưa gọi từ Live Frontend UI và chưa QA nghiệm thu trên `PROPOSED_W06`.

## 10. BLK-02 Review Persistence
- **Tested on SQLite:** Proposals lưu trong `audit_events` + `review_tasks`, decisions lưu trong `review_decisions` qua session độc lập, hoàn toàn không lệ thuộc `localStorage` ở Backend.

## 11. Steward Proposal
- **Tested on SQLite:** `POST /api/review/tasks/{id}/proposal` và `POST /api/review/candidates/{id}/proposal` yêu cầu active `DATA_STEWARD`/`ADMINISTRATOR` có `DECISION_PROPOSE` trong DB; kiểm tra assignee và phiên bản candidate/evidence.

## 12. Approver Decision
- **Tested on SQLite:** `POST /api/review/tasks/{id}/adjudicate`, `GET /api/review/proposals/pending`, `GET /api/review/decisions`, `GET /api/review/tasks/{id}/decision` đọc/ghi trực tiếp DB; mọi quyết định `APPROVED` giữ `is_active = False` và `identity_link_activated = False`.

## 13. Proposal Supersession
- **Implemented & Tested on SQLite:** Khi có `> 1` proposal trên cùng task (cả trước và sau `DEFER`), `adjudicate` bắt buộc client truyền đúng `expected_proposal_id` của proposal mới nhất (sai/thiếu trả `409`), tránh vô tình duyệt proposal B khi checker đang xem proposal A.

## 14. DEFER và Resubmission
- **Tested on SQLite:** `DEFER` chuyển `ReviewTask.status = 'DEFERRED'` và ghi `AuditEvent` (`DECISION_DEFERRED`), **không** tạo `ReviewDecision`; task `DEFERRED` bị loại khỏi pending queue; Steward resubmit proposal mới chuyển task về `IN_PROGRESS` và bắt buộc checker xác nhận `expected_proposal_id`.

## 15. Maker-Checker và Self-Approval Protection
- **Tested on SQLite:** Chặn `proposer_id == approved_by` cả ở service (`verify_independent_approver`) lẫn DB check constraint (`chk_no_self_approval`); dual-role user không thể tự duyệt đề xuất của mình.

## 16. RBAC và Permission Revocation
- **Implemented & Tested on SQLite (Stage 3A & Stage 4):**
  - `verify_active_db_user` và `verify_candidate_read_access` loại bỏ hoàn toàn fallback sang role-only khi DB không còn `RolePermission`.
  - Khi cả `required_roles` và `required_permissions` được yêu cầu, user bắt buộc phải có **ít nhất một role nằm trong `required_roles` mà chính role đó sở hữu ít nhất một permission trong `required_permissions`** — chặn kết hợp role bị thu hồi quyền + role ngoài phạm vi để vượt giới hạn nghiệp vụ.
  - Kiểm chứng đầy đủ: missing/invalid JWT (`401`), inactive/revoked user (`403`), xóa permission cuối (`403`), role không có `RolePermission` (`403`), JWT mang claim cũ sau khi DB thu hồi quyền (`403`).
  - Các endpoint read-only public tồn tại (`GET /api/candidates`, `/api/candidates/exact`, `/api/v1/source-records`, `/api/v1/source-records/{id}`) đã được ghi nhận rủi ro.

## 17. Stale Evidence và Conflict Protection
- **Tested on SQLite:** Đối chiếu `expected_candidate_version`, `expected_snapshot_fingerprint`, `SourceRecordVersion` hiện tại, `CandidatePair.same_entity_blocked`, `CandidatePairEvidence.blocks_same_entity`, `TAX_ID NEGATIVE`, `MUST_NOT_MERGE`, và `PARENT_BRANCH_RELATIONSHIP` $\rightarrow$ `409 Conflict`.

## 18. Transaction, Concurrency và Rollback
- **Tested on SQLite:** Dùng `reserve_sqlite_writer` (`BEGIN IMMEDIATE` trên SQLite) + `lock_review_task` (`with_for_update()` trên PostgreSQL), atomic conditional state update, phân tách `IntegrityError` (`uq_review_task_decision` $\rightarrow$ `409`), rollback sạch khi lỗi audit giữa chừng, và multi-threaded SQLite race test (`[200, 409]`).
- **Pending PostgreSQL verification:** Row-level locking thực tế trên PostgreSQL 15 chưa kiểm thử tại local.

## 19. Canonical Registry API (`PROPOSED_W07`, Read-Only)
- **Implemented & Tested on SQLite:** 6 endpoint trong [canonical_routes.py](../../backend/api/canonical_routes.py) + [registry_service.py](../../backend/canonical/registry_service.py) + [canonical_schemas.py](../../backend/api/canonical_schemas.py):
  - `GET /api/canonical/entities`, `/entities/by-code/{canonical_code}`, `/entities/{canonical_id}`, `/mappings`, `/source-records/{source_record_id}/links`, `/entities/{canonical_id}/provenance`.
  - **Access_label fail-closed:** Chính sách tạm thời chỉ cho phép `internal_sales` xem metadata an toàn (kể cả `ADMINISTRATOR`/`ADMIN_ALL` không được miễn trừ); mọi nhãn hạn chế/chưa xác nhận (`restricted_vip`, `NULL`, v.v.) trả `403 ACCESS_LABEL_RESTRICTED` (trước `409`/count/pagination) và ẩn hoàn toàn target ID/code nếu redirect trỏ vào tài nguyên hạn chế.
  - **Không lộ dữ liệu nhạy cảm:** Ẩn toàn bộ `field_value`, `competing_values`, `raw_payload`, `record_payload`, `reviewed_snapshot`, `details_payload` thô.
  - **Read-only SQL Capture:** Kiểm chứng bằng `before_cursor_execute` event listener cho kết quả `0` câu lệnh `INSERT`/`UPDATE`/`DELETE`/`REPLACE` trên mọi mã trạng thái (`200`, `401`, `403`, `404`, `409`, `422`).
  - **Registry anomaly detection (pre-0014):** Phát hiện `MULTIPLE_ACTIVE_CANONICAL_MEMBERSHIPS` (`409` trên `/mappings` & `/links`, warning trên `/entities/{id}`), `SELF_REDIRECT`, `CIRCULAR_REDIRECT`, `REDIRECT_CHAIN_DEPTH_EXCEEDED` (`>16`), `MISSING_REDIRECT_TARGET`, `CROSS_POOL_REDIRECT`, `PINNED_VERSION_RECORD_MISMATCH`, `MISSING_PINNED_SOURCE_VERSION`, `MULTIPLE_CURRENT_SOURCE_VERSIONS` mà không tự sửa DB.

## 20. Explicit Canonical Activation (`3B.2`) & Các Endpoint Fail-Closed
- **Explicit Activation (`POST /api/canonical/decisions/{decision_id}/activate`, `PROPOSED_W07`):** Triển khai tại [`activation_api_service.py`](../../backend/canonical/activation_api_service.py) và [`canonical_routes.py`](../../backend/api/canonical_routes.py). Yêu cầu Bearer JWT + DB `APPROVER`/`ADMINISTRATOR` có `CANONICAL_MERGE`/`CANONICAL_SPLIT`, chặn maker (`proposed_by`) tự activation (`403`), fail-closed `access_label='internal_sales'` trên toàn bộ target record và thành viên entity bị ảnh hưởng, kiểm tra lại snapshot/version/conflict blockers trên DB, hỗ trợ Pair `DUPLICATE`/`MERGE` an toàn + idempotent `REUSED`, giữ fail-closed (`409`) cho Cluster, Cross-entity Merge (`C1 != C2`), `DISTINCT` (same-entity & chưa có persistence cross-run), và Entity không `ACTIVE`.
- **Giữ nguyên Fail-Closed:** `POST /api/canonical/activate-singletons`, `/resolve-contacts`, `/golden-records` tiếp tục trả `403`; `POST /api/canonical/export`, `/downloads`, `/download/*` trả `403`; `POST /api/approve` trả `410 Gone`.

## 21. Database Integration
- **Tested on SQLite:** Alembic `0001 -> 0014 (head)` đã kiểm thử đầy đủ trên SQLite thử nghiệm (fresh upgrade `0001 -> 0014`, nâng cấp `0013 -> 0014` với dữ liệu hợp lệ, và reversibility `0014 -> 0013 -> 0014` qua test DB); không ghi đè `data/songnhat_crm.db`.
- **Kiểm thử tương thích `0013` vs `0014`:** Hai kịch bản mô phỏng dữ liệu bất thường pre-0014 (`SELF_REDIRECT` và duplicate active `CanonicalMembership`) được cô lập sang DB thử nghiệm Alembic `0013` trong `test_pre0014_schema_0013_anomalies_and_readonly_sql`, trong khi toàn bộ test Canonical Registry & Explicit Activation chạy trực tiếp trên `0014 (head)` và xác nhận `0014` từ chối vi phạm bằng `IntegrityError`.
- **Pending PostgreSQL verification:** Chưa chạy thực tế trên PostgreSQL 15 tại local (Docker Desktop daemon không bật).

## 22. OpenAPI Verification
- **Tested:** Kiểm tra `app.openapi()`: **`45` paths**, **`46` operations** (đều unique `operationId`), không trùng `/api/api`, không `//`, không trùng route; mọi endpoint Review, Registry và Explicit Activation đều khai báo `BearerAuth`; route tĩnh `/entities/by-code/{canonical_code}` đăng ký trước `/entities/{canonical_id}`; Swagger UI `/docs` trả `200 OK`.

## 23. Automated Test Results

| Verification | Result | Status |
|---|---|---|
| Full SQLite regression | 372 passed, 262 warnings, 166.27s; 0 failed/skipped | PASS_LOCAL |
| Focused W07 | 36 passed, 24 warnings, 23.57s | PASS_LOCAL |
| OpenAPI | 26/26 checks; 45 paths, 46 operations | PASS_LOCAL |
| PostgreSQL 15 | Docker Engine unavailable; scripts not executed | BLOCKED |
| pip check | No broken requirements found | PASS_LOCAL |

Python 3.14.5; pytest 9.2.0 differs from pinned 8.3.3. Pinned-environment verification pending. Tests used isolated SQLite; original DB SHA256 unchanged.

## 24. Frontend Integration Status & QA Retest

PR26 introduces live Candidate Detail with Bearer JWT, live Steward Proposal and Approver Queue. Explicit mock mode remains separate. FE's earlier RELATED_BUT_DISTINCT proposal and pending queue verification are not final adjudication or activation acceptance.

Registry List exact FE request `status=&limit=200` passes local API tests. Detail expects `source_records` or `members`, but BE returns `memberships`. FE lookup discovery expects `/api/canonical/lookup`; BE provides by-code and mappings. Source mapping requires UUID or full source tuple including entity_type. Complete live CSV, registry, provenance and activation integration remain pending. Public Candidate List and Source Record reads remain prototype risks.

QA retest: BUG-01, PAIR-002, CSV upload, persisted proposal, independent approval, explicit activation, lookup, restricted redirects, stale evidence, transitive constraints, retry and disabled writes. No final FE or QA acceptance claimed.

## 25. Acceptance Criteria Mapping
Xem bảng đối chiếu chi tiết trong [W07_Business_Rules_and_Activation_Policy.md](W07_Business_Rules_and_Activation_Policy.md) và [W07_API_Contract_Mapping.md](W07_API_Contract_Mapping.md). Phạm vi Backend W07 (Registry Read-Only + Explicit Pair Activation + Security + `BUG-01`) đã đạt kiểm thử trên SQLite; **không** đánh dấu hoàn tất toàn bộ hệ thống khi còn PostgreSQL 15 verification, Live FE integration, QA retest và các tình huống mở rộng đang fail-closed (`DISTINCT`, Cluster, Cross-entity Merge).

## 26. Known Limitations and Blockers

1. PostgreSQL 15 BLOCKED: Docker Engine unavailable; both existing verification scripts not executed. Dedicated W07 PostgreSQL concurrency tests still required.
2. Cluster, cross-entity merge and DISTINCT activation remain fail-closed; unsupported singleton/write/export remain disabled.
3. FIX-03 covers persisted active MUST_NOT_MERGE within prospective membership, not all transitive Matching conflicts.
4. Access-label policy internal_sales only and NA/NONE/UNKNOWN placeholder policy remain pending team review.
5. Public legacy reads remain a deployment risk; no shared cross-request Candidate snapshot guarantee.
6. FE contract reconciliation, QA acceptance, formal contract approval and pinned dependency verification pending.

## 27. Hướng dẫn chạy Backend và Kiểm thử
```powershell
# 1. Cài đặt môi trường & chạy thử nghiệm trên SQLite tạm (KHÔNG dùng data/songnhat_crm.db khi test)
$env:DATABASE_URL = "sqlite:///./tmp_w07_test.db"
$env:JWT_SECRET_KEY = "<REPLACE_WITH_SECURE_RANDOM_SECRET>"
python -m alembic upgrade head
python -m uvicorn main:app --host 127.0.0.1 --port 8000

# 2. Chạy toàn bộ pytest trên Windows
python -u -m pytest -q

# 3. Retest PostgreSQL 15 cho CI / DevOps (khi Docker daemon Linux hoạt động)
python -B scripts/verify_postgresql_intake_concurrency.py --run-disposable-docker --merge-gate
python -B .github/verification/verify_postgresql_w06.py --run-disposable-docker
```

## Final Review W07 - 2026-12-15

- FIX-01: Registry List redacts restricted redirect target UUID.
- FIX-02: Restricted target access precedes cross-pool anomaly reporting; target ID, code, type and status are redacted.
- FIX-03: Active persisted MUST_NOT_MERGE within prospective membership blocks supported activation and retry before REUSED, HTTP 409 CANONICAL_MEMBERSHIP_CONFLICT. Tests verify no entity, membership or audit mutation on rejection. Not proof of every transitive Matching conflict.
- FIX-04: Blank or whitespace-only Entity List status is equivalent to omitted status. Invalid non-empty status still returns 422. Membership status validation, RBAC and pagination unchanged.

Full SQLite regression: 372 passed. Focused W07: 36 passed. OpenAPI: 26/26 checks passed (45 paths, 46 operations). Original database unchanged. PostgreSQL: BLOCKED (Docker Engine unavailable). FE integration: PARTIAL. QA and formal contract approval: NOT_VERIFIED. Local pytest 9.2.0 differs from pinned 8.3.3.

PR / CI / merge: PENDING. Local verification does not constitute Jira acceptance.

## PR #27 Part 1C Integration Review — 2026-12-16

### Approved PM decisions

| Decision | Integration record |
|---|---|
| PM-27-08 | Preserve BE27-01 HTTP 422 compatibility and BE27-02 OpenAPI error-envelope corrections, including runtime codes and payload semantics. |
| PM-27-09 | Integrate only the existing explicit pair activation path. Adjudication and activation remain separate operations; approval alone creates no identity links. |
| PM-27-10 | Preserve exactly six Registry GETs; no `/api/canonical/lookup` alias was added. |
| PM-27-11 | Defer detail membership mapping, generic lookup reconciliation, source mapping, source field names, pagination, provenance UI, and activation UI to W08. No Frontend changes or end-to-end claim. |
| PM-27-12 | Keep `PROPOSED_W07` access-label checks fail-closed for `internal_sales`; restricted, missing, empty, and unknown values remain denied, including for administrators. Not formally approved. |
| PM-27-13 | Preserve exact placeholder handling and raw-source immutability. `NA`, `NONE`, and `UNKNOWN` remain pending review; W04/KAN-38 intake was not refactored. |
| PM-27-14 | Preserve fail-closed cluster, cross-entity merge/redirect, DISTINCT persistence/split, singleton, unsupported golden-record, CRM writeback, export/download, and legacy approval restrictions. |
| PM-27-15 | Extend only the existing PostgreSQL verification harness. No schema, dependency, business feature, or CI workflow changes. |
| PM-27-16 | PostgreSQL runtime verification remains a mandatory merge gate. Local runtime was unavailable; execution is pending the existing GitHub Actions PostgreSQL 15 job. |
| PM-27-17 | Jira criteria, formal W07 acceptance, Data/API Contract v0.6, 37 Pending Rules, Activation Policy, access-label matrix, QA, and G0 remain pending. |
| PM-27-18 | Technical integration uses synthetic data only. No real CRM deployment is authorized; public legacy reads and the unapproved access-label matrix remain deployment blockers. |
| PM-27-19 | Part 1C scope is verification preparation, document reconciliation, final local checks, and a local integration checkpoint only. No push, PR approval, or merge. |

### Recovered baseline and test evidence

- Branch: `pm/pr27-w07-backend-integration`; HEAD and original feature commit: `c057b3f759c5535037cf7cb62e989c46d9406e2a`; original feature tree: `a4fb68a3453086b43a330ac0818a2b095a3fbf5c`.
- Cached `origin/main`: `6fc5a4d42ed1be105e01eec5b5ffa6da571bd774`; tree: `fc73db6879c585b12cf3b18a96d988179176c8c9`; merge base matches main. Part 1B staged tree: `1348fb942c4f2dd4bcaa85f6898c65a9b4eee682`.
- Part 1B supplied regression evidence is retained: 372 passed, 260 warnings, 0 failed, 0 skipped, exit 0, 613.07 seconds.
- Part 1C focused SQLite regression: 336 passed, 260 warnings, 0 failed, 0 skipped, exit 0, 664.80 seconds.
- Part 1C full SQLite regression: 372 passed, 260 warnings, 0 failed, 0 skipped, exit 0, 1131.14 seconds. Collection remains 372 tests; the PostgreSQL module is selected only by its dedicated verifier.
- Runtime used Python 3.12.10, pytest 8.3.3, FastAPI 0.115.0, and Starlette 0.38.6.
- BE27-01 remediation retest: HTTP 422, error-envelope/OpenAPI, and fail-closed endpoint regression tests passed (3 passed, 2 warnings, 7.50 seconds). `HTTP_422_UNPROCESSABLE_CONTENT` is absent from the canonical runtime code.
- Runtime OpenAPI verification passed: 45 paths, 46 operations; six Registry GETs and explicit Activation POST have BearerAuth and declared error envelopes; operation IDs are unique; no `/api/api` or generic canonical lookup route exists.

### PostgreSQL verification preparation

The existing `postgres-w06-governance` workflow job calls `.github/verification/verify_postgresql_w06.py --run-disposable-docker`. Its exact `PLAN` is passed to pytest, and the runner checks that the collected node IDs equal the plan and returns nonzero for failed or unexecuted cases. The separate `postgres-intake-concurrency` job remains unchanged. The workflow itself was not modified.

The verifier plan check collected 59 PostgreSQL test selections covering 80 case IDs; this was collection only, not PostgreSQL execution. Python syntax/imports, test registration, selection, report classification, failure propagation, and inherited selections passed static verification. Docker is not installed locally, so PostgreSQL is `POSTGRESQL_RUNTIME_PENDING_CI`; no PostgreSQL PASS is claimed.

| Group | Registered PostgreSQL test node IDs | Status |
|---|---|---|
| PG27-01 Registry and migration 0014 | `test_w07_postgresql_registry_api_populated_readonly`; inherited `test_w07_postgresql_migration_roundtrip_and_history` | IMPLEMENTED; STATIC_VERIFICATION_PASS; COLLECTED_NOT_EXECUTED; PENDING_CI |
| PG27-02 explicit pair activation | `test_w07_postgresql_explicit_activation_maker_checker` | IMPLEMENTED; STATIC_VERIFICATION_PASS; COLLECTED_NOT_EXECUTED; PENDING_CI |
| PG27-03 same-decision concurrency | `test_w07_postgresql_concurrent_activation_same_decision` | IMPLEMENTED; STATIC_VERIFICATION_PASS; COLLECTED_NOT_EXECUTED; PENDING_CI |
| PG27-04 overlapping-source concurrency | `test_w07_postgresql_concurrent_activation_overlapping_records` | IMPLEMENTED; STATIC_VERIFICATION_PASS; COLLECTED_NOT_EXECUTED; PENDING_CI |
| PG27-05 idempotency, retry, and state guards | `test_w07_postgresql_activation_idempotency_and_retry`, `test_w07_postgresql_activation_rejects_partial_state`, overlapping and stale/conflict cases | IMPLEMENTED; STATIC_VERIFICATION_PASS; COLLECTED_NOT_EXECUTED; PENDING_CI |
| PG27-06 rollback | `test_w07_postgresql_activation_atomic_rollback` | IMPLEMENTED; STATIC_VERIFICATION_PASS; COLLECTED_NOT_EXECUTED; PENDING_CI |
| PG27-07 migration and temporal integrity | Existing migration-roundtrip, half-open interval, pool segregation, self-redirect, overlap concurrency, and preflight cases; plus overlapping activation | IMPLEMENTED; STATIC_VERIFICATION_PASS; COLLECTED_NOT_EXECUTED; PENDING_CI |
| PG27-08 stale evidence and conflict protection | `test_w07_postgresql_activation_stale_evidence_and_conflicts`; inherited stale-approved-snapshot case | IMPLEMENTED; STATIC_VERIFICATION_PASS; COLLECTED_NOT_EXECUTED; PENDING_CI |
| PG27-09 RBAC, labels, and metadata | `test_w07_postgresql_activation_rbac_maker_checker_and_labels`, Registry security checks | IMPLEMENTED; STATIC_VERIFICATION_PASS; COLLECTED_NOT_EXECUTED; PENDING_CI |
| PG27-10 inherited PostgreSQL regression | All 59 existing and added registered selections, including PR #24 temporal integrity and W06 intake/review/governance coverage | IMPLEMENTED; STATIC_VERIFICATION_PASS; COLLECTED_NOT_EXECUTED; PENDING_CI |

The new native node IDs are registered in `PLAN`; required cases cannot silently skip because an unexecuted planned selection prevents a PASS report. PostgreSQL runtime evidence must come from the existing CI job and its per-case report/logs.

### Contract and release status

- Supported activation remains an approved Maker-Checker pair with separate explicit activation and `ACTIVATED`/`REUSED` results; `ReviewDecision.is_active` remains false.
- `PROPOSED_W07` and `BE_CONFIRMED – PENDING TEAM REVIEW` remain. The 19 W07 rules do not resolve the separate 37 Pending Rules.
- Formal Jira acceptance: `NOT_VERIFIED`; QA acceptance: `PENDING`; G0: `PENDING`; Data/API Contract v0.6, final Activation Policy, and final access-label matrix approval: pending.
- W08 dependencies: Canonical Detail membership mapping; canonical lookup reconciliation; source-to-canonical mapping; source-system/source-version field reconciliation; Registry pagination; provenance UI; explicit activation UI.
- Real CRM deployment remains blocked by the public legacy read endpoints and unapproved access-label matrix. Synthetic fixtures and isolated disposable databases only.
- Future merge gates include fresh remote main/feature/PR-head checks, non-forced delivery and tree identity, actual PostgreSQL intake/governance/migration/W07 Registry/activation/concurrency PASS with no required skips, GitHub approvals/branch protection, and PM merge authorization. A green badge alone is insufficient.
