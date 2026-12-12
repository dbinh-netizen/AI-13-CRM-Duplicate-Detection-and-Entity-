# BACKEND API DOCUMENTATION – W06

**Dự án:** AI-13 – CRM Duplicate Detection and Entity Resolution
**Milestone:** W06 (`feat/backend-w06-review-approval`)
**Commit nền:** `eda948b` (trên nhánh `main`)
**Phạm vi kiểm thử:** Backend FastAPI, Validation (`BUG-01`, `BLK-01`), Candidate API (`2A`), Review & Approval API (`2B`), Safety & Documentation (`2C`)

> [!IMPORTANT]
> **Nguyên tắc an toàn cốt lõi:** Hệ thống **không tự động gộp bản ghi (no auto-merge)**, **không ghi ngược về CRM (no writeback)**, và **không tự kích hoạt liên kết thực thể chuẩn (`CanonicalEntity` / `CanonicalMembership`)**. Mọi quyết định phê duyệt (`status = APPROVED`) đều giữ `is_active = false` và `identity_link_activated = false`.

---

## 1. Tổng quan phạm vi Backend W06

1. **Khắc phục tồn đọng W05:**
   - `BUG-W05-02`: Xác nhận OpenAPI sạch prefix (không còn `/api/api/review`), bổ sung khai báo `BearerAuth` trong OpenAPI chỉ cho endpoint có bảo vệ và đánh dấu `deprecated=True` cho legacy endpoints; vô hiệu hóa `POST /api/approve` bằng `HTTP 410 Gone`.
   - `BUG-01`: Giữ quy tắc `legal_name` tùy chọn theo Contract W04 v0.2 (chưa đổi thành bắt buộc khi BA/Data chưa chốt), bảo đảm chuỗi rỗng/whitespace không tạo bằng chứng khớp tên (`MISSING`/`NEUTRAL`) và ghi nhận sai khác giữa `IntakeService` và `intake_processor.run_intake_pipeline`.
   - `BUG-W05-01`: Thống nhất query + filter dùng chung giữa `GET /api/candidates` và `GET /api/candidates/summary`.
   - `PAIR-002`: Bổ sung trường định danh nguồn (`source_system_code`, `record_type`, `entity_subtype`, `entity_level`, `evidence`, `conflicts`) trên Candidate API và chặn phê duyệt `DUPLICATE` khi phát hiện lệch `COMPANY` vs `BRANCH` hoặc mã số thuế chi nhánh (bảo lưu blocker AI engine chưa cập nhật trọng số).
2. **Candidate API (`Giai đoạn 2A`):** Hoàn thiện `GET /api/candidates`, thêm `GET /api/candidates/summary`, `GET /api/candidates/{candidate_id}`, `GET /api/candidates/{candidate_id}/evidence`.
3. **Review & Approval API (`Giai đoạn 2B & 2C`):**
   - Chuẩn hóa Steward Proposal (`POST /api/review/tasks/{task_id}/proposal`, `POST /api/review/candidates/{candidate_id}/proposal`), Approver Pending Queue (`GET /api/review/proposals/pending`), Checker Adjudication (`POST /api/review/tasks/{task_id}/adjudicate`), và Decision Query (`GET /api/review/decisions`, `GET /api/review/tasks/{task_id}/decision`).
   - Khắc phục 6 lỗ hổng Approval Safety, bổ sung kiểm soát truy cập DB RBAC + object-level ownership + matching-time vs latest `SourceRecordVersion` freshness check.
4. **CSV Intake Error Testing (`BLK-01`):** Đề xuất endpoint upload multipart `POST /api/canonical/ingest/upload` tái sử dụng `IntakeService`, bảo toàn tương thích `POST /api/canonical/ingest`.

---

## 2. Branch và Commit nền

- **Branch triển khai:** `feat/backend-w06-review-approval`
- **Commit nền (`main`):** `eda948b`
- **Trạng thái branch khác:** Không thay đổi hoặc xóa branch W05; không tự ý merge nhánh Database (`origin/feat/w06-db-review-persistence` chứa migration `0011`), AI hoặc Frontend.

---

## 3. Công nghệ sử dụng

- **Web Framework:** Python 3.14 + FastAPI `0.115.0` + Starlette `0.38.6`
- **Validation & Serialization:** Pydantic `>= 2.9.2`
- **ORM & Migrations:** SQLAlchemy `>= 2.0.35`, Alembic `>= 1.13.0`
- **Database Drivers:** SQLite (mặc định local dev/test), PostgreSQL 15 (`psycopg2-binary >= 2.9.9`)
- **Matching / Normalization / Parsing:** `rapidfuzz >= 3.10.0`, `pandas >= 2.2.3`, `python-multipart >= 0.0.12`
- **Testing:** `pytest` + `fastapi.testclient.TestClient` (`httpx 0.28.1`)

---

## 4. Hướng dẫn cài đặt môi trường

```powershell
python -m venv venv
.\venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
```

Thiết lập biến môi trường tối thiểu (không dùng secret mặc định trên môi trường thật):

```powershell
$env:DATABASE_URL = "sqlite:///./data/test_w06.db"
$env:JWT_SECRET_KEY = "<REPLACE_WITH_SECURE_RANDOM_SECRET>"
```

---

## 5. Cấu hình SQLite / PostgreSQL

- Cấu hình đọc từ `backend/config.py` và `backend/database.py`:
  - `DATABASE_URL` mặc định: `sqlite:///./data/songnhat_crm.db`.
  - Khi chạy SQLite, `backend/database.py` bật `PRAGMA foreign_keys=ON`, `PRAGMA busy_timeout=30000`, `isolation_level=None` và `BEGIN IMMEDIATE` cho transaction ghi.
  - Khi chạy PostgreSQL 15 (`postgresql+psycopg2://...`), `ApprovalService` và `ProposalService` tự động kích hoạt `SELECT ... FOR UPDATE` (`with_for_update()`) theo dialect.
- **Lưu ý thử nghiệm:** Chỉ chạy migration/test trên Database test riêng biệt; **không tác động** `data/songnhat_crm.db` đang dùng của nhóm.

---

## 6. Hướng dẫn migration trên Database thử nghiệm

**SQLite thử nghiệm:**

```powershell
$env:DATABASE_URL = "sqlite:///./tmp_test_w06.db"
python -m alembic upgrade head
```

**PostgreSQL 15 thử nghiệm (Docker container riêng biệt — xem `docker-compose.yml`):**

```powershell
# Khởi tạo PostgreSQL test với biến môi trường tự chọn, không xóa volume pgdata của nhóm
$env:DATABASE_URL = "postgresql+psycopg2://<pg_user>:<pg_password>@localhost:5432/<test_db>"
python -m alembic upgrade head
```

Schema đích trên nhánh này tương ứng Alembic revision **`0010`** (gồm seed role/permission ở `0009` và immutability triggers cho `source_records`, `review_decisions`, `audit_events` ở `0010`).

---

## 7. Hướng dẫn chạy FastAPI và Swagger

```powershell
$env:DATABASE_URL = "sqlite:///./tmp_test_w06.db"
python -m uvicorn main:app --reload --host 127.0.0.1 --port 8000
```

- **Swagger UI:** `http://127.0.0.1:8000/docs`
- **OpenAPI JSON:** `http://127.0.0.1:8000/openapi.json`
- Trên Swagger UI, nhấn **Authorize** và nhập Bearer JWT hợp lệ (`BearerAuth`) trước khi gọi các endpoint có biểu tượng ổ khóa.

---

## 8. Danh sách API hiện có và API mới

> **Ghi chú base path:** Dự án giữ tương thích `/api/...` (W05/Frontend hiện tại) song song với `/api/v1/source-records`. Việc chuẩn hóa toàn bộ sang `/api/v1/...` đang chờ BA/FE thống nhất.

| Method | Endpoint | Nhóm / Trạng thái | Auth (`BearerAuth`) | Vai trò / Quyền DB |
|---|---|---|---|---|
| `GET` | `/api/candidates` | Candidate (Cập nhật 2A) | Tạm mở (chờ FE) | Public (Rủi ro đã ghi nhận) |
| `GET` | `/api/candidates/summary` | Candidate (**Mới 2A**) | Bắt buộc JWT | `DATA_STEWARD`, `APPROVER`, `AUDITOR`, `ADMINISTRATOR` / `RECORD_VIEW` |
| `GET` | `/api/candidates/{candidate_id}` | Candidate (**Mới 2A**) | Bắt buộc JWT | `DATA_STEWARD`, `APPROVER`, `AUDITOR`, `ADMINISTRATOR` / `RECORD_VIEW` |
| `GET` | `/api/candidates/{candidate_id}/evidence` | Candidate (**Mới 2A**) | Bắt buộc JWT | `DATA_STEWARD`, `APPROVER`, `AUDITOR`, `ADMINISTRATOR` / `RECORD_VIEW` |
| `GET` | `/api/v1/source-records` | Source Record | Tạm mở (chờ FE) | Public (Rủi ro đã ghi nhận) |
| `GET` | `/api/v1/source-records/{record_id}` | Source Record | Tạm mở (chờ FE) | Public |
| `GET` | `/api/review/queue` | Review (**Siết RBAC 2B**) | Bắt buộc JWT | `DATA_STEWARD`, `APPROVER`, `AUDITOR`, `ADMINISTRATOR` |
| `POST` | `/api/review/tasks/{task_id}/assign` | Review (**Siết RBAC 2B**) | Bắt buộc JWT | `DATA_STEWARD`, `ADMINISTRATOR` |
| `POST` | `/api/review/tasks/{task_id}/release` | Review (**Siết RBAC 2B**) | Bắt buộc JWT | Assignee hoặc `ADMINISTRATOR` |
| `GET` | `/api/review/tasks/{task_id}/proposal` | Review (**Siết RBAC 2B/2C**) | Bắt buộc JWT | Active DB Review user |
| `POST` | `/api/review/tasks/{task_id}/proposal` | Review (**Cứng hóa 2B/2C**) | Bắt buộc JWT | `DATA_STEWARD`, `ADMINISTRATOR` (`DECISION_PROPOSE`) |
| `POST` | `/api/review/candidates/{candidate_id}/proposal` | Review (**Mới 2B**) | Bắt buộc JWT | `DATA_STEWARD`, `ADMINISTRATOR` (`DECISION_PROPOSE`) |
| `GET` | `/api/review/proposals/pending` | Approval (**Mới 2B**) | Bắt buộc JWT | `APPROVER`, `ADMINISTRATOR` |
| `POST` | `/api/review/tasks/{task_id}/adjudicate` | Approval (**Cứng hóa 2B/2C**) | Bắt buộc JWT | `APPROVER`, `ADMINISTRATOR` (`DECISION_APPROVE`) + Dual Control |
| `GET` | `/api/review/decisions` | Decision (**Mới 2B**) | Bắt buộc JWT | `DATA_STEWARD`, `APPROVER`, `AUDITOR`, `ADMINISTRATOR` |
| `GET` | `/api/review/tasks/{task_id}/decision` | Decision (**Mới 2B**) | Bắt buộc JWT | `DATA_STEWARD`, `APPROVER`, `AUDITOR`, `ADMINISTRATOR` |
| `GET` | `/api/review/clusters/{cluster_id}` | Cluster (**Siết RBAC 2B**) | Bắt buộc JWT | Active DB Review user |
| `POST` | `/api/review/clusters/{cluster_id}/split` | Cluster (**Cứng hóa 2B**) | Bắt buộc JWT | `APPROVER`, `ADMINISTRATOR` |
| `POST` | `/api/review/pairs/unlink` | Resolution (**Cứng hóa 2B**) | Bắt buộc JWT | `APPROVER`, `ADMINISTRATOR` |
| `GET` | `/api/review/conflicts` | Conflict (**Siết RBAC 2B**) | Bắt buộc JWT | Active DB Review user |
| `POST` | `/api/canonical/ingest` | Intake (W05 path) | Chưa ép JWT (W05) | Tương thích W05; xem Blocker đường dẫn |
| `POST` | `/api/canonical/ingest/upload` | Intake (**Đề xuất W06 - 2C**) | Bắt buộc JWT | `DATA_STEWARD`, `ADMINISTRATOR` (`RECORD_EDIT`) |
| `POST` | `/api/canonical/match-all` | Matching Pipeline | Nội bộ W05 | Chạy 4 bước A-A, B-B, A-B, C-C |
| `POST` | `/api/approve` | Legacy (**Disabled 410**) | N/A | **Ngừng hoạt động (`410 Gone`)**, `deprecated=True` |
| `GET` | `/api/records`, `/api/candidates/exact`, `/api/export/crosswalk.csv` | Legacy CSV (`deprecated=True`) | N/A | Giữ tương thích tạm thời cho UI W04 |

---

## 9. Candidate List, Detail, Evidence, Summary

Xem chi tiết schema và ví dụ tại [candidate_api_contract_w06.md](candidate_api_contract_w06.md). Tóm tắt:
- **`GET /api/candidates`**: Giữ tương thích trường W05; bổ sung `left_source_system_code`, `right_source_system_code`, `left_record_type`, `right_record_type`, `left_entity_subtype`, `right_entity_subtype`, `left_entity_level`, `right_entity_level`, `same_entity_blocked`, `weak_evidence_only`, `version`, và đầy đủ evidence fields (`blocks_same_entity`, `sufficient_alone`, `method`, `sharing`, `explanation`, `explanation_source`, `provenance`). Dùng `source_record_id` làm định danh chính, không suy diễn dữ liệu `null` thành `false`.
- **`GET /api/candidates/summary`**: Trả tổng quan `total_candidates`, `unique_source_record_pairs`, `distinct_matching_runs`, phân bổ `by_entity_pool`, `by_review_state`, `held_and_conflict_counts`, `by_decision_tier`, `by_proposed_category`.
- **`GET /api/candidates/{candidate_id}`**: Trả full bundle `CandidatePair`, `matching_run`, `left_record`, `right_record` (kèm `source_system_code`, `latest_version`, `record_payload`), `blocking_paths`, `evidence`, `conflicts`, `active_constraints`, `review_tasks`, `provenance`.
- **`GET /api/candidates/{candidate_id}/evidence`**: Trả danh sách evidence & conflicts riêng cho `candidate_pair_id` kèm `policy_versions`, `left_source_record_version`, `right_source_record_version`.

---

## 10. Filter, pagination và phạm vi dữ liệu

- `GET /api/candidates` và `GET /api/candidates/summary` dùng chung hàm query/filter (`entity_type`, `matching_run_id`, `review_state`, `same_entity_blocked`, `has_conflicts`).
- `GET /api/candidates` hỗ trợ `limit` (`1..200`, mặc định `50`) và `offset` (`>= 0`); `summary` luôn tính trên **toàn bộ tập đã lọc** bất kể `limit`/`offset` (`BUG-W05-01`).
- Khi không truyền `matching_run_id`, dữ liệu mặc định bao gồm tất cả `matching_runs` hiện có trong DB (Dashboard/QA có thể truyền `matching_run_id` để cô lập 1 run).

---

## 11. Luồng Steward Proposal

- **Endpoints:** `POST /api/review/tasks/{task_id}/proposal` hoặc `POST /api/review/candidates/{candidate_id}/proposal`.
- **Cơ chế:**
  1. Nếu gọi theo `candidate_id` và chưa có `ReviewTask`, hệ thống khóa dòng `CandidatePair` (`with_for_update()` trên PostgreSQL) và tạo/tái sử dụng **duy nhất 1 `ReviewTask`** (tránh tạo trùng task khi đồng thời).
  2. Xác thực `evidence_refs` (nếu có) phải thuộc đúng `candidate_pair_id`.
  3. Kiểm tra `decision_rationale` có ít nhất 5 ký tự không tính khoảng trắng; `RELATED` bắt buộc có `relationship_type`.
  4. Chặn Steward B ghi đè task đang ở trạng thái `IN_PROGRESS` do Steward A giữ (`403` trừ `ADMINISTRATOR`).
  5. Nếu `decision_type == DUPLICATE`, chạy `check_pair_duplicate_safety`: chặn (`409`) khi có conflict chặn gộp, `MUST_NOT_MERGE`, lệch `COMPANY`/`BRANCH`, tax branch mismatch, hoặc matching evidence không fresh / không xác minh được provenance.
  6. Server tạo `evidence_snapshot` + `snapshot_fingerprint` SHA-256 và ghi `AuditEvent` (`event_type = PROPOSAL_SUBMITTED`, `actor_id = db_user.id`).
- **Tái đề xuất sau `REQUEST_MORE_EVIDENCE`:** Khi task đang `ESCALATED` (vì Approver yêu cầu thêm bằng chứng), Steward gửi proposal mới sẽ đưa `ReviewTask.status` về `IN_PROGRESS` và làm vô hiệu `proposal_id` cũ.

---

## 12. Approver Pending Queue

- **Endpoint:** `GET /api/review/proposals/pending?entity_pool=&decision_type=&exclude_own_proposals=false&page=1&limit=20`
- **Quy tắc:**
  - Chỉ `APPROVER` hoặc `ADMINISTRATOR` active trong DB mới được truy vấn (`403` cho Steward-only / Auditor / user bị revoke).
  - Tự động loại bỏ task đã `RESOLVED`, `CANCELLED`, đã có `ReviewDecision`, hoặc đang `ESCALATED` vì `EVIDENCE_REQUESTED` mới hơn `PROPOSAL_SUBMITTED`.
  - Trả kèm cờ an toàn: `can_current_user_approve` (`False` nếu người xem chính là Maker của proposal), `is_evidence_stale`, `has_unresolved_conflict`.

---

## 13. Approval và Decision Query

- **Adjudication:** `POST /api/review/tasks/{task_id}/adjudicate`
  - `APPROVE`: Chặn (`409`) nếu stale snapshot/version, thiếu `snapshot_fingerprint`, proposal cũ đã bị thay thế (`expected_proposal_id`), hoặc `check_pair_duplicate_safety` phát hiện bất kỳ rủi ro nào đối với `DUPLICATE`/`MERGE`. Ghi nhận `ReviewDecision(status="APPROVED", is_active=False)`.
  - `REJECT`: Bắt buộc `rejection_reason`; **không bị chặn** bởi conflict trên candidate; chèn `PairDecisionConstraint(constraint_type="MUST_NOT_MERGE")`.
  - `REQUEST_MORE_EVIDENCE`: **Không bị chặn** bởi conflict; chuyển `ReviewTask.status = "ESCALATED"`, làm ẩn proposal cũ khỏi `proposals/pending` cho tới khi Steward gửi đề xuất mới.
- **Decision Query (đọc trực tiếp từ DB):**
  - `GET /api/review/decisions?status=&decision_type=&task_id=&candidate_pair_id=&page=1&limit=20`
  - `GET /api/review/tasks/{task_id}/decision`
  - Trả trạng thái thực tế `is_active: false` và kiểm tra bảng `canonical_memberships` để trả `identity_link_activated: false`.

---

## 14. Authentication và RBAC

- **Cơ chế xác thực:** JWT HMAC-SHA256 (`Authorization: Bearer <token>`), khai báo `BearerAuth` trong OpenAPI.
- **Xác thực hai lớp (JWT + Database):** Token hợp lệ vẫn bị từ chối `HTTP 403` nếu `verify_active_db_user` thấy `User` không tồn tại trong DB, `is_active = False`, `status != "ACTIVE"`, hoặc thiếu `Role` / `Permission` hợp lệ trong các bảng `roles`, `user_roles`, `permissions`, `role_permissions`.
- **Không nâng quyền ngầm định:** Service chỉ sử dụng role/permission được cấp trong DB (seed ở migration `0009`: `DATA_STEWARD`, `APPROVER`, `ADMINISTRATOR`, `AUDITOR`).
- **Dual Control & Object Ownership:** `proposer_id <> approver_id` (cả UUID và username), `release_task` chỉ cho assignee hoặc `ADMINISTRATOR`, proposal trên task `IN_PROGRESS` chỉ cho Steward đang giữ task hoặc `ADMINISTRATOR`.

---

## 15. Evidence Snapshot, Fingerprint và Stale Evidence

- Server tính `evidence_snapshot` gồm: `candidate_version`, `matching_run_id`, `total_score`, `decision_tier`, `proposed_category`, `same_entity_blocked`, `weak_evidence_only`, `matching_source_record_versions` (từ schema `0011` hoặc `CandidatePairEvidence.provenance`), `matching_evidence_freshness`, `left_source_record_version`, `right_source_record_version`, `evidence_items`, `active_constraints`.
- **Phân biệt Matching-time version vs Latest version:**
  - Snapshot dựa trên *latest version* **không đủ** để chứng minh matching evidence còn hợp lệ.
  - Nếu `SourceRecord` hoặc `SourceRecordVersion` bị thay đổi **sau thời điểm Matching** (kể cả **trước** hay **sau** khi Steward gửi proposal), hoặc bản ghi có version nhưng thiếu `provenance` / `provenance` bị cắt ngắn ở 100 ký tự mà schema `0010` chưa có cột FK version của `0011` -> đánh dấu `STALE_SOURCE_UPDATED_SINCE_MATCHING` hoặc `UNVERIFIABLE_PROVENANCE_OR_SCHEMA_0011` và **chặn `DUPLICATE` (`409`)**.
  - Đã khắc phục lỗi cắt chuỗi provenance mới từ `EvidenceBuilder` bằng định dạng nén không mất dữ liệu `PIPE:lv=<32hex>:rv=<32hex>:nv=<ver>` (`<= 100` ký tự, khớp `String(100)` của schema `0010`).

---

## 16. Conflict Safety và Concurrency

- **Conflict Safety (`check_pair_duplicate_safety`):** Áp dụng quy tắc tổng quát (không hard-code key/UUID fixture):
  - `CandidatePair.same_entity_blocked == True`
  - `CandidatePairEvidence.blocks_same_entity == True`
  - `field_name == "TAX_ID"` với `evidence_direction == "NEGATIVE"`
  - `RULE_CONFLICT_DETECTION` + `NEGATIVE` (trừ trường không chặn `brand_match_legal_variance` khi `blocks_same_entity=False`)
  - `RULE_TAX_ID` ghi nhận `Branch/Headquarter` hoặc MST có cùng gốc nhưng khác nhánh (`0312345678` vs `0312345678-001`)
  - Lệch `entity_level` hoặc `entity_subtype` (ví dụ `COMPANY` vs `BRANCH`)
  - Tồn tại `PairDecisionConstraint(constraint_type="MUST_NOT_MERGE", is_active=True)`
- **Concurrency:**
  - PostgreSQL dùng `with_for_update()` trên `ReviewTask` (khi adjudicate) và `CandidatePair` (khi tạo task proposal).
  - SQLite dùng `BEGIN IMMEDIATE` kết hợp conditional atomic `UPDATE review_tasks ... WHERE status NOT IN ('RESOLVED','CANCELLED')`.
  - Bắt `IntegrityError` vi phạm `uq_review_task_decision` -> `HTTP 409 Conflict`; các lỗi `IntegrityError` khác không bị nuốt thành `409`; rollback toàn bộ transaction nếu ghi `AuditEvent` lỗi.

---

## 17. Audit Events

- Mọi hành động `ASSIGN_TASK`, `TASK_RELEASED`, `PROPOSAL_SUBMITTED`, `EVIDENCE_REQUESTED`, `DECISION_APPROVED`, `DECISION_REJECTED`, `CLUSTER_SPLIT`, `PAIR_UNLINKED` đều ghi vào bảng `audit_events` kèm `actor_id`, `actor_username`, `previous_event_hash`, `event_hash` SHA-256 và timestamp tăng đơn điệu.
- Migration `0010` gắn trigger ngăn `UPDATE` / `DELETE` trên `audit_events`, `review_decisions`, và dữ liệu thô `source_records`.

---

## 18. CSV Intake Error Testing (`BLK-01`)

- **Endpoint W05 (`POST /api/canonical/ingest`):** Đã siết `_resolve_safe_ingest_path`: chỉ cho phép đọc file `.csv` nằm trong thư mục `data/` (hoặc `INGEST_ALLOWED_DIRS`; trong pytest cho phép thêm `tmp_path` qua `PYTEST_CURRENT_TEST`). Mọi truy cập ngoài thư mục dữ liệu hoặc file không phải `.csv` bị chặn bằng `HTTP 400` (`PATH_NOT_ALLOWED` / `INVALID_FILE_TYPE`). Khuyến nghị QA/FE chuyển sang `/api/canonical/ingest/upload`.
- **Endpoint Đề xuất W06 (`[Proposed W06]`):** `POST /api/canonical/ingest/upload` (`multipart/form-data`: `file`, `source_code`, `entity_pool`)
  - Yêu cầu JWT Bearer + DB `DATA_STEWARD`/`ADMINISTRATOR`.
  - Kiểm tra: `source_code` regex `^[A-Za-z0-9_-]{2,50}$`, `entity_pool` in `{ACCOUNT, CONTACT}`, khớp `SourceSystem.entity_type`, extension `.csv`, không có NUL byte, file không rỗng (`EMPTY_FILE`), kích thước <= `INGEST_MAX_CSV_BYTES` (mặc định 5MB — giới hạn an toàn kỹ thuật có thể cấu hình, **không phải** rule nghiệp vụ BA chốt), số dòng <= `INGEST_MAX_CSV_ROWS` (mặc định 10,000), UTF-8 hợp lệ (`INVALID_ENCODING`), header không rỗng/không trùng/có key (`INVALID_CSV_HEADER`), CSV không lỗi cú pháp/dấu ngoặc/sai số cột (`MALFORMED_CSV`), không chỉ có header (`NO_DATA_ROWS`), làm sạch tên file thành `Path(filename).name` (không lưu file lên thư mục hệ thống), rollback khi lỗi DB, và không trả stack trace/credential/đường dẫn nhạy cảm.

---

## 19. Error Codes & Ví dụ Request/Response (Synthetic)

| HTTP | Error Code (`detail.code` / message) | Ngữ cảnh |
|---|---|---|
| `400` | `EMPTY_FILE`, `INVALID_FILE_TYPE`, `INVALID_ENCODING`, `INVALID_CSV_HEADER`, `MALFORMED_CSV`, `NO_DATA_ROWS`, `ENTITY_POOL_MISMATCH`, `PATH_NOT_ALLOWED` | Lỗi file CSV upload (`BLK-01`), đọc path ngoài allowlist, hoặc `evidence_refs` sai cặp |
| `401` | `Missing Authorization header` / `Token validation failed` | Thiếu JWT, token sai chữ ký hoặc hết hạn |
| `403` | `Permission denied` / `Self-approval is strictly prohibited` | Sai role DB, user revoked/inactive, self-approval, hoặc sửa task của steward khác |
| `404` | `CANDIDATE_NOT_FOUND` / `ReviewTask ... not found` | Không tìm thấy candidate, task hoặc decision |
| `409` | `Stale evidence` / `Unresolved conflict` / `Concurrent modification conflict` | Dữ liệu/version thay đổi, thiếu provenance 0011, conflict `DUPLICATE`, hoặc race condition |
| `410` | `LEGACY_APPROVE_DISABLED` | Gọi legacy `POST /api/approve` |
| `413` | `FILE_TOO_LARGE`, `ROW_LIMIT_EXCEEDED` | Vượt ngưỡng an toàn dung lượng / số dòng upload |
| `422` | Pydantic validation error | UUID sai định dạng, thiếu field, `decision_rationale < 5` ký tự |

**Ví dụ Steward Proposal (`POST /api/review/candidates/{candidate_id}/proposal`):**

```json
// Request
{
  "decision_type": "DUPLICATE",
  "decision_rationale": "Synthetic test: exact tax_code and legal_name match.",
  "evidence_refs": ["00000000-0000-4000-8000-000000000101"]
}
```

```json
// Response (200 OK - rút gọn)
{
  "proposal_id": "00000000-0000-4000-8000-000000000201",
  "task_id": "00000000-0000-4000-8000-000000000301",
  "proposer_username": "steward_demo",
  "decision_type": "DUPLICATE",
  "evidence_snapshot": {
    "candidate_version": 1,
    "snapshot_fingerprint": "<64-char-sha256-hex>"
  }
}
```

**Ví dụ Approver Adjudicate (`POST /api/review/tasks/{task_id}/adjudicate`):**

```json
// Request
{
  "task_id": "00000000-0000-4000-8000-000000000301",
  "action": "APPROVE",
  "adjudication_notes": "Synthetic checker review approved.",
  "expected_snapshot_fingerprint": "<64-char-sha256-hex>"
}
```

```json
// Response (200 OK - rút gọn)
{
  "decision_id": "00000000-0000-4000-8000-000000000401",
  "task_id": "00000000-0000-4000-8000-000000000301",
  "action_taken": "APPROVE",
  "status": "APPROVED",
  "is_active": false,
  "identity_link_activated": false
}
```

---

## 20. Hướng dẫn Frontend Integration

1. `GET /api/candidates` và `GET /api/v1/source-records` tạm thời giữ mở (chưa bắt buộc JWT) để `frontend/index.html` không gãy; các endpoint mới (`summary`, `detail`, `evidence`, `/api/review/*`, `/ingest/upload`) yêu cầu gửi header `Authorization: Bearer <token>`.
2. Không sử dụng `POST /api/approve` (đã trả **`410 Gone`**); chuyển sang `POST /api/review/candidates/{candidate_id}/proposal` (Maker) và `POST /api/review/tasks/{task_id}/adjudicate` (Checker).
3. Định danh bản ghi theo `left_source_record_id`/`right_source_record_id` + `source_system_code`, không ghép theo `source_key` (lỗi trên `duplicate_review.html`).
4. Chi tiết bảng mapping từng chức năng xem tại mục Frontend Integration Mapping trong báo cáo bàn giao và `backend_w06_integration_evidence.md`.

---

## 21. Hướng dẫn chạy Pytest

```powershell
python -m pytest -v
```

> **Lưu ý Windows Sandbox / `TestClient`:** Môi trường test nội bộ sử dụng SQLite tạm (`tmp_path`) và Alembic SQLite (`0001 -> 0010`), không ghi vào `data/songnhat_crm.db`.

---

## 22. Bảng đối chiếu BUG / BLK từ W05

| Mã | Vấn đề | Trạng thái W06 | Ghi chú / Blocker |
|---|---|---|---|
| `BUG-W05-02` | Trùng prefix `/api/api/review` & OpenAPI | **Đã sửa & kiểm thử** | Có `BearerAuth` và `deprecated=True` đúng chỗ |
| `BUG-W05-01` | Lệch số lượng Candidate List vs Summary | **Đã sửa & kiểm thử** | Dùng chung query + filter theo mọi tham số |
| `BLK-02` | Proposal chỉ ở `localStorage`, thiếu Pending Queue & Decision Query | **Đã sửa & kiểm thử** | Đủ POST/GET proposal, pending queue, adjudicate, decisions |
| `BLK-01` | Thiếu kiểm thử / upload CSV lỗi qua HTTP | **Đã bổ sung endpoint đề xuất & test** | Contract `POST /api/canonical/ingest/upload` chờ BA/FE chốt |
| `BUG-01` | Xử lý `legal_name` trống | **Đạt một phần (kỹ thuật)** | Tên trống không sinh match evidence; chờ BA/Data chốt rule bắt buộc & placeholder |
| `PAIR-002` | `ACC-2010` vs `ACC-2015` (Company vs Branch) | **API & Approval Safety đã chặn; Engine chờ AI** | Candidate API trả đủ ngữ cảnh, Approval Safety chặn `DUPLICATE` (`409`); `SimilarityScorer` vẫn ra `85.9` `MERGE_CANDIDATE` |

---

## 23. Acceptance Criteria W06 (Backend)

- Không có route lặp `/api/api/...` hoặc `//`: **Đạt (kiểm thử thực tế)**.
- Đầy đủ API Candidate List, Summary, Detail, Evidence nhất quán dữ liệu và filter: **Đạt (trên SQLite & Alembic `0001 -> 0010`)**.
- Đầy đủ API Steward Proposal, Approver Pending Queue, Checker Adjudication, Decision Query đọc/ghi Database thật qua nhiều session: **Đạt (trên SQLite & Alembic `0001 -> 0010`; chờ PostgreSQL 15 integration)**.
- Khắc phục 6/6 lỗ hổng Approval Safety (`410`, `403`, `409`), chặn self-approval, inactive user, conflict `DUPLICATE`, stale snapshot/version, concurrent adjudication: **Đạt (trên SQLite)**.
- Có API kiểm thử CSV lỗi qua HTTP (`BLK-01`) không làm hỏng dữ liệu nguồn hay lộ stack trace, kèm giới hạn đường dẫn `file_path`: **Đạt một phần (chờ BA/FE chốt contract upload chính thức)**.
- `BUG-01` & `PAIR-002`: **Chưa hoàn tất nghiệm thu cuối cùng** do phụ thuộc quy tắc BA/Data (`legal_name`) và AI (`SimilarityScorer`).
- Không auto-merge, không writeback CRM, `is_active = false`, `identity_link_activated = false`: **Đạt**.

---

## 24. Known Limitations & Blockers

1. **PostgreSQL 15 chưa chạy thực tế:** Docker Desktop daemon và cổng PostgreSQL `5432` không mở trên máy dev; logic `with_for_update()` trên PostgreSQL chưa chạy integration test thực tế.
2. **Schema 0010 vs `0011`:** Nhánh Database có migration `0011` (`left_source_record_version_id` / `right_source_record_version_id` trên `candidate_pairs`) chưa merge vào `main`; với dữ liệu versioned thiếu provenance hợp lệ trên schema `0010`, Backend áp dụng fail-safe chặn `DUPLICATE` (`409`).
3. **Các endpoint chưa đủ điều kiện triển khai với dữ liệu CRM thật (thiếu JWT / RBAC / `access_label` matrix):**
   - `GET /api/candidates`, `GET /api/v1/source-records`, `GET /api/v1/source-records/{record_id}` (tạm giữ public cho FE W05).
   - `POST /api/canonical/ingest`, `POST /api/canonical/match-all`, `POST /api/canonical/activate-singletons`, `POST /api/canonical/resolve-contacts`, `POST /api/canonical/golden-records`, `POST /api/canonical/export` (chưa bọc JWT/RBAC; đặc biệt `activate-singletons` có thể tạo `CanonicalEntity`, **không mở public** khi chưa siết RBAC + BA chốt).
   - Legacy `GET /api/records`, `GET /api/candidates/exact`, `GET /api/export/crosswalk.csv` (đã đánh dấu `deprecated=True`).
4. **Hạn chế tương thích `POST /api/canonical/ingest` (`file_path`):** Hiện đã khóa chặt `.csv` trong `data/` (môi trường pytest dùng thêm `tmp_path` qua `PYTEST_CURRENT_TEST`); bất kỳ script/client nào truyền đường dẫn `.csv` ngoài `data/` cần cấu hình `INGEST_ALLOWED_DIRS` hoặc chuyển sang `POST /api/canonical/ingest/upload`.
5. **PAIR-002 & BUG-01:** Thuộc phạm vi AI/BA/Data để chốt trọng số/ngưỡng và rule nghiệp vụ cho `legal_name`.

---

## 25. Khẳng định ranh giới hệ thống

Backend W06 tuân thủ tuyệt đối nguyên tắc: **không auto-merge**, **không writeback CRM**, **không tự kích hoạt `CanonicalEntity` / `CanonicalMembership`**.
