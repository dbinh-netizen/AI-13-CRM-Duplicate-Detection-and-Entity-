# W07 BUSINESS RULES & CANONICAL ACTIVATION POLICY

- **Trạng thái tài liệu:** `BE_CONFIRMED – PENDING TEAM REVIEW`\
- **Trạng thái HTTP Contract & Ma trận `access_label`:** `PROPOSED_W07`\
- **Branch Backend:** `feat/backend-w07-canonical-registry` (đồng bộ `origin/main` `6fc5a4d42ed1be105e01eec5b5ffa6da571bd774`, Alembic head `0014`)\
- **Phạm vi thẩm quyền:** Trưởng nhóm giao thành viên Backend và Database kiêm vai trò BA. Các quy tắc Backend-side dưới đây được Backend xác nhận cho Giai đoạn 3B.2 trong phạm vi không làm thay đổi Database Contract của nhóm DB; **không** mặc nhiên coi thành viên DB hay toàn nhóm đã phê duyệt các đề xuất mới khi chưa có xác nhận/QA review thực tế.

---

## 1. Các quyết định nghiệp vụ W07 đã xác nhận (Backend BA Scope)

1. **Phương án B – Explicit Canonical Activation HTTP API:** Kích hoạt Canonical Entity qua endpoint riêng `POST /api/canonical/decisions/{decision_id}/activate` (`PROPOSED_W07`), tách biệt hoàn toàn khỏi bước Maker-Checker Approval (`POST /api/review/tasks/{task_id}/adjudicate`).
2. **Bảo toàn Database Contract & `CanonicalActivationService`:** Không sửa `backend/models/*`, migrations `0001–0014`, DB triggers/constraints hay `backend/canonical/activation_service.py` của nhóm DB. Backend bọc lớp kiểm soát `CanonicalActivationApiService` và giữ **fail-closed (`409`)** với mọi tình huống service DB hiện tại chưa hỗ trợ an toàn.
3. **`BUG-01` Placeholder Normalization tại Backend:** Chuẩn hóa nhận diện `legal_name` / `full_name` rỗng & placeholder tại Backend (`IntakeService`, `MatchingPipelineService`, `ContactAccountResolver`, `normalizer.enrich_normalized_fields`), **không** sửa thuật toán matching lõi trong `backend/matching/*` của nhóm AI và **không** chỉnh sửa `raw_payload` gốc.
4. **RBAC Enforcement nhất quán qua DB:** Không refactor đại trà `UserContext.has_permission` dùng cho legacy/unit helper; mọi endpoint Review & Canonical mới đều dùng `verify_active_db_user` đối chiếu Role–Permission thực tế trong DB (cùng 1 role giữ quyền, không fallback role-only, không bypass `ADMINISTRATOR`/`ADMIN_ALL`).
5. **Public Read Endpoints hiện tại:** Giữ nguyên tương thích cho FE prototype (`GET /api/candidates`, `GET /api/v1/source-records*`), ghi nhận đây là **blocker triển khai dữ liệu CRM thật** cho tới khi FE tích hợp Bearer JWT đầy đủ.

---

## 2. Nguyên tắc bất biến & Kế thừa từ Database

- **No Auto-Merge:** Không bao giờ tự động hợp nhất bản ghi hoặc kích hoạt `CanonicalMembership` khi chưa có `ReviewDecision(status='APPROVED')` hợp lệ từ luồng Maker-Checker.
- **No Singleton Auto-Activation:** `POST /api/canonical/activate-singletons` tiếp tục fail-closed (`403`).
- **No CRM Writeback & No Export:** Tuyệt đối không ghi ngược về CRM nguồn; mọi endpoint export/download/crosswalk giữ fail-closed `403`, legacy `POST /api/approve` giữ `410 Gone`.
- **Append-Only Decisions & Audit / Immutable Raw Source (`0010`–`0014`):**
  - `review_decisions` và `audit_events` bị khóa `UPDATE`/`DELETE` bằng trigger DB (`trg_review_decisions_no_update`, `trg_audit_events_no_update`).
  - `ReviewDecision.is_active` **luôn giữ `False`** và `adjudicate` luôn trả `identity_link_activated = False`. Trạng thái đã kích hoạt của quyết định **được suy xuất từ `CanonicalMembership(review_decision_id=decision.id, status='USABLE', valid_to IS NULL)`** và `AuditEvent`, không cập nhật hoặc đọc cờ `ReviewDecision.is_active`.
  - Migration `0014`: Cưỡng chế `uq_active_canonical_membership`, `chk_canonical_no_self_redirect`, và trigger/GiST chặn chồng lấn thời gian `[valid_from, valid_to)`.
  - Pool Segregation (`ACCOUNT` vs `CONTACT`) cưỡng chế bằng composite FK ở DB và kiểm tra ở API.

---

## 3. Bảng 19 Business Rules W07

| Rule ID | Chủ đề | Nguồn gốc | Nội dung quy tắc W07 | Trạng thái |
|---|---|---|---|---|
| **BR-ACT-01** | Điều kiện Activation | Kế thừa DB + BE | Chỉ kích hoạt từ `ReviewDecision(status='APPROVED', is_latest=True)` gắn `ReviewTask(status='RESOLVED')`, có `ApprovedSnapshot` hợp lệ và `SourceRecordVersion.is_current=True`. | `EXISTING_RULE` / `BE_CONFIRMED` |
| **BR-ACT-02** | Quyền kích hoạt (`RBAC`) | Mới (BE) | Caller phải active trong DB, thuộc `APPROVER` hoặc `ADMINISTRATOR`, đồng thời role đó sở hữu `CANONICAL_MERGE` (`DUPLICATE`/`MERGE`) hoặc `CANONICAL_SPLIT` (`DISTINCT`). Không tin claim cũ trên JWT. | `PROPOSED_W07` / `BE_CONFIRMED` |
| **BR-ACT-03** | `DUPLICATE` (Pair) | Kế thừa DB + BE Guard | Hỗ trợ Pair `DUPLICATE` (`0` record đã thuộc entity, `1` record thuộc entity `ACTIVE`, hoặc cả `2` thuộc **cùng 1** entity `ACTIVE` qua quyết định cũ). Cấm hợp nhất chéo 2 entity khác nhau (`409`). | `EXISTING_RULE` + Guard BE |
| **BR-ACT-04** | `MERGE` (Pair) | Hành vi DB (`activation_service`) | Hỗ trợ cùng guard như `DUPLICATE` đối với `ReviewDecision` có `decision_type='MERGE'` (lưu ý `ProposalService` chỉ mở `DUPLICATE`, `MERGE` chỉ dùng cho bản ghi quyết định cấp DB/legacy nếu có `ApprovedSnapshot`). | `IMPLEMENTATION_BEHAVIOR` + Guard BE |
| **BR-ACT-05** | `DISTINCT` | Xung đột DB $\rightarrow$ Fail-Closed BE | DB `activation_service` hiện tái sử dụng entity cũ nếu 2 record đã chung entity và trả `[]` khi retry, đồng thời cả `ApprovalService` lẫn `activation_service` chưa ghi `PairDecisionConstraint` sang các lần matching sau. **Fail-closed `409`**: `DISTINCT_SAME_ENTITY_SPLIT_UNSUPPORTED` nếu chung entity, và `DISTINCT_PERSISTENCE_UNCONFIRMED` cho các ca còn lại. | `CONFLICTING_RULE` (Fail-Closed) |
| **BR-ACT-06** | Singleton Activation | Chỉ đạo W07 | Không tự động activation singleton; `POST /api/canonical/activate-singletons` luôn trả `403 CANONICAL_ACTIVATION_POLICY_UNAVAILABLE`. | `BE_CONFIRMED` |
| **BR-ACT-07** | `REJECT` | Kế thừa DB + Review | `REJECT` tạo `ReviewDecision(status='REJECTED')` + `MUST_NOT_MERGE`; bị chặn `409 DECISION_NOT_APPROVED` tại Activation API. | `EXISTING_RULE` |
| **BR-ACT-08** | `DEFER` | Kế thừa Review | `DEFER` đặt `ReviewTask.status='DEFERRED'`, không tạo `ReviewDecision`; không thể kích hoạt. | `EXISTING_RULE` |
| **BR-ACT-09** | Stale Evidence / Version | Kế thừa DB + Review | Đối chiếu lại `ApprovedSnapshot`, `snapshot_fingerprint` trực tiếp trên DB và `evaluate_matching_version_freshness` kể cả khi client gửi `{}` $\rightarrow$ sai lệch trả `409`. | `EXISTING_RULE` + `BE_CONFIRMED` |
| **BR-ACT-10** | Conflicting Identifiers | Kế thừa DB + Review (`PAIR-002`) | Chặn `same_entity_blocked`, `blocks_same_entity`, `TAX_ID NEGATIVE`, `MUST_NOT_MERGE`, `PARENT_BRANCH_RELATIONSHIP` $\rightarrow$ `409 MERGE_SAFETY_BLOCKED`. | `EXISTING_RULE` |
| **BR-ACT-11** | Self-Approval / Maker-Checker | Kế thừa DB + BE | `proposed_by != approved_by` VÀ **proposer không được tự gọi activation** (`403 PROPOSER_CANNOT_ACTIVATE`). Actor lấy hoàn toàn từ active DB user, không nhận `actor_id` từ client. | `EXISTING_RULE` + `BE_CONFIRMED` |
| **BR-ACT-12** | Existing `CanonicalEntity` & Redirect | Mới (BE) | Entity đích tái sử dụng bắt buộc phải có `status == 'ACTIVE'` (`409 CANONICAL_ENTITY_NOT_ACTIVE` nếu `MERGED`/`SPLIT`/`RETIRED`/`ARCHIVED`). Pair `C1 != C2` bị chặn `409 CROSS_ENTITY_MERGE_REQUIRES_REDIRECT_POLICY`. Cluster bị chặn `409 CLUSTER_ACTIVATION_UNSUPPORTED`. | `PROPOSED_W07` / `BE_CONFIRMED` |
| **BR-ACT-13** | Existing Active Membership | Kế thừa DB `0014` | Phải supersede active membership cũ (`status='SUPERSEDED', valid_to=now`) trước khi gắn link mới; không được có `>1` link active trên 1 record trong cùng pool. | `EXISTING_RULE` |
| **BR-ACT-14** | Idempotency & Retry | Mới (BE) | Retry cùng `decision_id` chỉ trả `200 REUSED` khi kiểm tra đủ 2 `CanonicalMembership` active, đúng phiên bản, đúng số lượng entity đích, không `SUPERSEDED`/`PARTIAL` và snapshot không stale. Không suy ra `REUSED` từ danh sách rỗng. | `BE_CONFIRMED` |
| **BR-ACT-15** | Concurrent Activation | Kế thừa DB + BE Wrapper | Khóa `reserve_sqlite_writer` (`BEGIN IMMEDIATE` trên SQLite), khóa `ReviewDecision`, `ReviewTask`, `SourceRecord` theo thứ tự UUID tăng dần trên PostgreSQL (`SELECT ... FOR UPDATE`), bắt `IntegrityError` -> `rollback()` + `409`. (PG row-locking chờ verify thực tế trên PG15). | `EXISTING_RULE` + `BE_CONFIRMED` |
| **BR-ACT-16** | Audit Trail | Kế thừa DB + BE | Tái sử dụng `AuditEvent(event_type='CANONICAL_ACTIVATION')` do `CanonicalActivationService` ghi khi `ACTIVATED`; retry `REUSED` trả `audit_event_id=null` và **không** ghi trùng audit. Lỗi ghi audit kích hoạt rollback toàn transaction. | `EXISTING_RULE` + `BE_CONFIRMED` |
| **BR-ACT-17** | `MERGED`/`SPLIT`/`RETIRED` Entities | Kế thừa 3A + BE | Read-only Registry không auto-follow redirect; Activation API từ chối gắn link mới vào entity không `ACTIVE`. | `PROPOSED_W07` |
| **BR-ACT-18** | `ReviewDecision.is_active` | Xung đột Schema vs Trigger `0010` | Giữ nguyên `ReviewDecision.is_active = False` theo trigger append-only; Activation API trả `review_decision_is_active: false` kèm `activation_status: "ACTIVATED" or "REUSED"`. | `BE_CONFIRMED` |
| **BR-ACT-19** | CRM Writeback & Export | Kế thừa W06 | Không CRM writeback; `/api/canonical/export`, `/downloads`, `/download/*`, `/api/canonical/resolve-contacts`, `/api/canonical/golden-records` giữ fail-closed `403`. | `EXISTING_RULE` |

---

## 4. Chính sách `BUG-01` – `legal_name` / `full_name` & Placeholders

- **Phạm vi kiểm tra tên theo Pool:**
  - `ACCOUNT`: kiểm tra theo thứ tự ưu tiên trên field ánh xạ (`legal_name`, `company_name`, `primary_name` tại Matching/Resolver; `company_name`, `legal_name`, `primary_name` tại `IntakeService`).
  - `CONTACT`: `full_name`, `contact_name`, `name`.
- **Nhận diện Placeholder (Exact Match sau `trim` và không phân biệt hoa/thường):**
  - Tập placeholder an toàn đang thực thi tại [`backend/canonical/name_utils.py`](../../backend/canonical/name_utils.py): `""` (rỗng/whitespace), `"N/A"`, `"NULL"`, `"NIL"`, `"-"`, `"--"`, `"---"`, `"."`.
  - **Không dùng substring matching:** Chuỗi hợp lệ chứa từ khóa (ví dụ `"Công ty TNHH N/A Việt Nam"`, `"NullPoint Co"`, `"UnknownTech"`, `"Nguyễn Văn Na"`) được chấp nhận bình thường.
  - **Các token tạm giữ ngoài danh sách chặn tự động (`UNCONFIRMED_PLACEHOLDER_CANDIDATES`):** `"NA"`, `"NONE"`, `"UNKNOWN"` được ghi nhận trong tài liệu là chưa chặn tự động vì rủi ro false positive (ví dụ tên cá nhân ngắn `"Na"` ở `CONTACT` hoặc tên thương hiệu đơn từ) cho tới khi Data/BA chốt bộ lọc theo pool.
- **Fallback trường thay thế & Bảo toàn dữ liệu nguồn:**
  - Nếu trường tên ưu tiên là placeholder (ví dụ `legal_name="N/A"`) nhưng trường thay thế có tên thực (`company_name="Công ty Thành Đạt"`), hệ thống dùng tên hợp lệ.
  - Nếu thiếu toàn bộ trường tên hợp lệ: `IntakeService` đánh dấu `row_status = "QUARANTINED"` với mã `NAME_MISSING` trong `validation_errors` và vẫn lưu nguyên `raw_row_data` trong `batch_row_results`.
  - Với dữ liệu cũ đã tồn tại trong DB hoặc preview path: `MatchingPipelineService.build_source_record_input`, `ContactAccountResolver`, và `normalizer.enrich_normalized_fields` làm sạch placeholder thành `""` khi dựng đầu vào scoring $\rightarrow$ `SimilarityScorer` trả `AttributeStatus.MISSING` / `SignalDirection.NEUTRAL`, không tạo positive name match, không sửa `SourceRecord.record_payload`.
- **Khác biệt hai đường Intake còn tồn tại:** Pipeline W04/KAN-38 (`backend/services/intake_processor.py`) vẫn coi `legal_name` là tùy chọn (`norm_name_exact == ""`, giữ `valid_count = 3` trên fixture KAN-66) để không phá tương thích kiểm thử cũ; `IntakeService` (`backend/canonical/intake_service.py`) là đường ingest chính thức thực thi quarantine `NAME_MISSING`.

---

## 5. Chính sách RBAC & `access_label` (`PROPOSED_W07`)

### 5.1. Ma trận Role–Permission thực tế (Migration `0009`)
- **`DATA_STEWARD`:** `RECORD_VIEW`, `TASK_REVIEW`, `DECISION_PROPOSE` (được tạo proposal; **không** được approve hoặc activate).
- **`APPROVER`:** `RECORD_VIEW`, `TASK_REVIEW`, `DECISION_APPROVE`, `CANONICAL_MERGE`, `CANONICAL_SPLIT` (được adjudicate & gọi activate nếu không phải proposer).
- **`AUDITOR`:** `RECORD_VIEW`, `AUDIT_VIEW` (chỉ đọc Candidate/Decisions/Canonical Registry; **không** được propose, approve hoặc activate).
- **`ADMINISTRATOR`:** Có đủ 10 permission trong `0009` nhưng tại Review/Canonical chịu **cùng cơ chế DB RBAC và `access_label` fail-closed**, không được miễn trừ `ADMIN_ALL` khi chưa có ma trận `access_label`.

### 5.2. Chính sách `access_label` cho Canonical Registry & Activation (`PROPOSED_W07`)
- Chỉ cho phép truy cập/kích hoạt khi **toàn bộ `SourceRecord` trong cặp ứng viên VÀ toàn bộ `SourceRecord` (hiện hành hoặc lịch sử) thuộc `CanonicalEntity` đích** có `access_label == "internal_sales"` (trim, lowercase).
- Bất kỳ nhãn hạn chế hoặc chưa xác định nào (`restricted_vip`, `NULL`, rỗng, v.v.) $\rightarrow$ **`403 ACCESS_LABEL_RESTRICTED`** ngay **trước** khi trả lỗi `409`, anomaly, hoặc ID/code nhạy cảm.

---

## 6. Kịch bản hỗ trợ & Kịch bản từ chối (Fail-Closed)

| Tình huống | Kết quả HTTP | Mã lỗi / Trạng thái |
|---|---|---|
| Pair `DUPLICATE` / `MERGE`, 0 hoặc 1 record đang có entity `ACTIVE`, đủ guards & `internal_sales` | `200 OK` | `ACTIVATED` (`CREATED` / `REUSED`) |
| Pair `DUPLICATE` / `MERGE`, cả 2 record đang thuộc **cùng 1** entity `ACTIVE` từ decision khác | `200 OK` | `ACTIVATED` (`REUSED`) |
| Retry chính xác cùng `decision_id` khi 2 membership active, đúng version & không drift | `200 OK` | `REUSED` (`audit_event_id: null`) |
| Pair `DUPLICATE` / `MERGE` thuộc **2 entity `ACTIVE` khác nhau (`C1 != C2`)** | `409 Conflict` | `CROSS_ENTITY_MERGE_REQUIRES_REDIRECT_POLICY` |
| Entity đích không ở trạng thái `ACTIVE` (`MERGED`/`SPLIT`/`RETIRED`/`ARCHIVED`) | `409 Conflict` | `CANONICAL_ENTITY_NOT_ACTIVE` |
| `DISTINCT` (2 record chung entity) / `DISTINCT` (độc lập chưa có persistence cross-run) | `409 Conflict` | `DISTINCT_SAME_ENTITY_SPLIT_UNSUPPORTED` / `DISTINCT_PERSISTENCE_UNCONFIRMED` |
| Cluster target (`candidate_cluster_id`) | `409 Conflict` | `CLUSTER_ACTIVATION_UNSUPPORTED` |
| Decision `PROPOSED`/`REJECTED`/`SUPERSEDED`, `is_latest=False`, Task `DEFERRED`/chưa `RESOLVED` | `409 Conflict` | `DECISION_NOT_APPROVED` / `DECISION_NOT_LATEST` / `TASK_NOT_RESOLVED` |
| Thiếu `ApprovedSnapshot`, sai `expected_*`, drift snapshot/version sau approve, `PAIR-002`, `MUST_NOT_MERGE` | `409 Conflict` | `APPROVED_SNAPSHOT_INVALID` / `STALE_*` / `MERGE_SAFETY_BLOCKED` |
| Partial / Superseded membership khi retry | `409 Conflict` | `PARTIAL_ACTIVATION_STATE` / `DECISION_MEMBERSHIP_SUPERSEDED` |
| `activate-singletons`, `resolve-contacts`, `golden-records`, `export` | `403 Forbidden` | `CANONICAL_*_POLICY_UNAVAILABLE` / `EXPORT_GOVERNANCE_UNAVAILABLE` |

---

## 7. Acceptance Criteria & Giới hạn cần Review

### Acceptance Criteria phạm vi Backend W07 (3B.2)
- Explicit Activation API `POST /api/canonical/decisions/{decision_id}/activate` hoạt động E2E với Review Approval & Canonical Registry GET APIs trên SQLite + Alembic `0014`.
- Toàn bộ guardrails RBAC DB, Maker-Checker actor separation, `access_label` fail-closed, snapshot freshness, conflict blockers, idempotency `REUSED`, atomic rollback được kiểm chứng bằng automated tests.
- Các tình huống DB chưa an toàn (Cluster, Cross-entity merge, `DISTINCT` split/persistence, Singleton) giữ fail-closed rõ ràng, không phá vỡ `CanonicalActivationService` của nhóm DB.
- `BUG-01` xử lý được tập placeholder an toàn ở IntakeService & Matching/Preview without mutating raw data.

### Giới hạn & Điểm cần Trưởng nhóm / DB / QA / FE Review
1. **PostgreSQL 15 chưa chạy thực tế tại local** (môi trường thiếu Docker daemon Linux): cần CI hoặc thành viên có Docker PG15 chạy `verify_postgresql_w06.py`, `verify_postgresql_intake_concurrency.py` và bổ sung test PG concurrency cho W07 Activation/Registry.
2. **Nâng cấp DB Contract trong các sprint sau (nếu muốn mở rộng activation):** Cần phối hợp DB để sửa lỗi retry `DISTINCT` trả `[]`, bổ sung tách entity cho `DISTINCT` đang chung `C1` + ghi nhận distinctness cross-run, hỗ trợ `MERGED` + `redirect_to_canonical_id` cho Pair `C1 != C2`, và chốt rule reuse/idempotency cho Cluster.
3. **Chốt danh sách `NA`, `NONE`, `UNKNOWN` cho `BUG-01`** cùng Data/AI.
4. **Public Read Endpoints & Live FE Integration:** FE cần chuyển Steward sang Live API + gửi Bearer JWT cho Dashboard/Records trước khi đóng khóa public `GET /api/candidates` và `GET /api/v1/source-records*`.

## Final Review W07 - 2026-12-15

- FIX-01: Registry List redacts restricted redirect target UUID.
- FIX-02: Restricted target access precedes cross-pool anomaly reporting; target ID, code, type and status are redacted.
- FIX-03: Active persisted MUST_NOT_MERGE within prospective membership blocks supported activation and retry before REUSED, HTTP 409 CANONICAL_MEMBERSHIP_CONFLICT. Tests verify no entity, membership or audit mutation on rejection. Not proof of every transitive Matching conflict.
- FIX-04: Blank or whitespace-only Entity List status is equivalent to omitted status. Invalid non-empty status still returns 422. Membership status validation, RBAC and pagination unchanged.

Full SQLite regression: 372 passed. Focused W07: 36 passed. OpenAPI: 26/26 checks passed (45 paths, 46 operations). Original database unchanged. PostgreSQL: BLOCKED (Docker Engine unavailable). FE integration: PARTIAL. QA and formal contract approval: NOT_VERIFIED. Local pytest 9.2.0 differs from pinned 8.3.3.

BE_CONFIRMED - PENDING TEAM REVIEW. HTTP and access-label policy remain PROPOSED_W07. Existing 19 rules retained; PostgreSQL locking remains unverified.

## PR #27 Part 1C Governance and Verification Status — 2026-12-16

The existing 19 W07 rules remain proposals and implementation notes; they are not formally approved rules and do not resolve the separate 37 Pending Rules. `PROPOSED_W07` and `BE_CONFIRMED – PENDING TEAM REVIEW` remain unchanged.

### PM Decision Log application

- **PM-27-08:** Keep BE27-01 HTTP 422 compatibility and BE27-02 OpenAPI error-envelope remediation, with runtime codes and payload semantics unchanged.
- **PM-27-09 and PM-27-10:** Integrate the already implemented explicit pair activation and preserve exactly six Registry GET operations. Approval never activates identity; no lookup alias is introduced.
- **PM-27-11:** Defer Registry detail membership shape, canonical lookup, source mapping/field names, pagination, provenance UI, and activation UI to W08. Frontend and end-to-end acceptance remain untouched.
- **PM-27-12 and PM-27-13:** Keep the temporary `PROPOSED_W07` access-label policy fail-closed for any record not explicitly eligible as `internal_sales`, including administrator requests. Preserve exact-match placeholder normalization and raw-source immutability; `NA`, `NONE`, and `UNKNOWN` await Data/AI/BA review.
- **PM-27-14:** Cluster, cross-entity merge/redirect, DISTINCT persistence/split, singleton activation, unsupported golden-record writes, CRM writeback, export/download, and legacy approval remain fail-closed.
- **PM-27-15 and PM-27-16:** Extend only the existing PostgreSQL verification harness. Actual PostgreSQL runtime PASS remains mandatory before merge; runtime is pending CI.
- **PM-27-17:** Jira acceptance `NOT_VERIFIED`; QA `PENDING`; G0 `PENDING`; Data/API Contract v0.6, final Activation Policy, and access-label matrix approval remain pending.
- **PM-27-18 and PM-27-19:** No real CRM deployment. Part 1C authorizes only controlled technical integration, synthetic test data, documentation, local verification, and a local checkpoint; it does not authorize push, PR approval, or merge.

### Part 1C evidence

- Focused SQLite regression: 336 passed, 260 warnings, 0 failures, 0 skips, exit 0, 664.80 seconds.
- Full SQLite regression: 372 passed, 260 warnings, 0 failures, 0 skips, exit 0, 1131.14 seconds. Part 1B's historical result remains recorded as 372 passed, 260 warnings, 0 failures, 0 skips, 613.07 seconds.
- Runtime versions: Python 3.12.10, pytest 8.3.3, FastAPI 0.115.0, Starlette 0.38.6.
- PostgreSQL cases PG27-01 through PG27-10 are implemented in the existing verifier plan. The plan statically collected 59 test selections / 80 case IDs; collection was not execution. Docker is unavailable locally, so the PostgreSQL runtime status is `POSTGRESQL_RUNTIME_PENDING_CI`. No runtime PASS is claimed.
- The existing PostgreSQL 15 CI governance job runs the W07 cases, alongside the separate PostgreSQL intake-concurrency job. CI must show each required case executed and passed, with no skips or omissions.

W08 remains responsible for the listed Frontend contract reconciliation. Public legacy read endpoints and the unapproved access-label matrix continue to block deployment with real CRM data.
