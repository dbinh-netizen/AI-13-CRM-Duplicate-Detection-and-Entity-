# W07 Canonical Registry & Activation API (`PROPOSED_W07`)

**Trạng thái tài liệu:** `PROPOSED_W07` (Registry Read-Only + Explicit Pair Activation do Backend kiêm BA đề xuất; `access_label` matrix & các kịch bản mở rộng chờ team/QA review)\
**Branch Backend:** `feat/backend-w07-canonical-registry`\
**Base Commit (`main`):** `6fc5a4d42ed1be105e01eec5b5ffa6da571bd774` (PR #22, #24, #25, #26; migration 0014)
**Phiên bản DB đã kiểm thử thực tế:** SQLite + Alembic `0001–0014 (head)` (và DB `0013` riêng cho các test dữ liệu bất thường pre-0014)\
**Chưa kiểm thử thực tế tại local:** PostgreSQL 15 (Docker daemon không chạy tại local).

> [!IMPORTANT]
> **Nguyên tắc an toàn cốt lõi:** Toàn bộ 6 endpoint Canonical Registry trong giai đoạn này là **strictly read-only metadata views** (`INSERT`/`UPDATE`/`DELETE`/`REPLACE` = `0`). Không tự động gộp bản ghi, không kích hoạt `CanonicalEntity`/`CanonicalMembership`, không ghi ngược CRM, và **không trả dữ liệu CRM nhạy cảm**.

---

## 1. Authentication, RBAC & Kiểm soát `access_label`

### 1.1. Bearer JWT & DB RBAC (không fallback về role-only)
Tất cả 6 endpoint `/api/canonical/...` bắt buộc đi qua `get_current_user` (Bearer JWT HS256) + [`verify_active_db_user`](../../backend/review/evidence_snapshot.py):
- Thiếu hoặc sai chữ ký/hết hạn JWT $\rightarrow$ **`401 Unauthorized`**.
- User không tồn tại trong DB, `is_active = False` hoặc `status != 'ACTIVE'` $\rightarrow$ **`403 Forbidden`**.
- Kiểm tra DB **theo từng cặp `(Role, RolePermission)` tương thích** (`required_roles = {"DATA_STEWARD", "APPROVER", "AUDITOR", "ADMINISTRATOR"}` **AND** `required_permissions = {"RECORD_VIEW", "AUDIT_VIEW"}` trong cùng một role mà user đang giữ trong `user_roles`):
  - Xóa permission cuối cùng hoặc role không còn `RolePermission` $\rightarrow$ **`403 Forbidden`** (không fallback sang tên role).
  - User giữ role thuộc `required_roles` đã bị thu hồi quyền + role ngoài phạm vi mang permission $\rightarrow$ **`403 Forbidden`**.
  - JWT vẫn mang role/permission claim cũ sau khi DB thu hồi quyền $\rightarrow$ **`403 Forbidden`**.

### 1.2. Chính sách `access_label` tạm thời (`PROPOSED_W07`)
- Nguồn cột: [`source_records.access_label`](../../backend/models/intake.py#L80) (khởi tạo ở migration `0010` với giá trị mặc định `'internal_sales'`). Hiện **chưa có** bảng phân quyền hay ma trận `access_label` được BA xác nhận.
- **Không miễn trừ `ADMINISTRATOR` / `ADMIN_ALL`:** `ADMINISTRATOR` chịu cùng điều kiện kiểm tra `access_label` và che dữ liệu nhạy cảm như mọi vai trò khác.
- Chỉ bản ghi mang `access_label = 'internal_sales'` mới được đọc **metadata Canonical an toàn**. Mọi nhãn khác (`restricted_vip`, `confidential`, `NULL`, rỗng) bị **fail-closed `403 ACCESS_LABEL_RESTRICTED`** hoặc loại khỏi truy vấn danh sách **trước khi `count()` và `offset`/`limit`**.
- **Chống rò rỉ tài nguyên bị hạn chế:**
  - Nếu `SourceRecord` có `access_label` bị hạn chế đồng thời đang vướng lỗi `>1` active membership (`0013`), API vẫn trả `403 ACCESS_LABEL_RESTRICTED` (tuyệt đối không trả `409` kèm `source_record_id` / `active_membership_ids`).
  - Nếu `redirect_to_canonical_id` trỏ tới entity đích gắn bản ghi hạn chế, `redirect_info` đặt `target_accessible = false`, ẩn toàn bộ `redirect_to_canonical_id = null`, `target_canonical_code = null`, `target_entity_type = null`, `target_status = null`.

### 1.3. Dữ liệu được phép trả vs Dữ liệu bị ẩn (`metadata_only = true`)
- **Metadata Canonical an toàn (được trả):** `id`, `canonical_code`, `entity_type`, `status`, `created_at`, `updated_at`, `retired_at`, `retirement_reason`, `redirect_info`, link metadata (`membership_id`, `canonical_entity_id`, `source_record_id`, `source_system_code`, `source_key`, `status`, `valid_from`, `valid_to`), version refs (`version_id`, `version_number`, `import_batch_id`, `effective_from`, `effective_to`, `is_current`), `review_decision_id` + decision metadata, `field_name`, `precedence_rule`, `provenance_type`, `source_field_name`, `audit_event_id` + audit metadata.
- **Dữ liệu bị ẩn / không bao giờ trả ở giai đoạn hiện tại:** `CanonicalField.field_value` (`field_value_redacted=true`), `CanonicalField.competing_values` (`competing_values_redacted=true`), `SourceRecord.record_payload`, `SourceRecordVersion.raw_payload`, `ReviewDecision.evidence_snapshot` (`snapshot_redacted=true`), `AuditEvent.details_payload.reviewed_snapshot`, và `AuditEvent.details_payload` thô (`payload_redacted=true`).

---

## 2. Chi tiết 6 Endpoints & Ví dụ Request/Response (Synthetic Fixtures)

### 2.1. `GET /api/canonical/entities`
- **Mục đích:** Liệt kê summary các `CanonicalEntity` được phép xem, phân tách rõ `active_membership_count` (`status='USABLE' AND valid_to IS NULL`) và `total_membership_count` (toàn bộ lịch sử).
- **Query Params:**
  - `entity_type` (tùy chọn): `ACCOUNT` | `CONTACT` (khác $\rightarrow$ `422`).
  - `status` (tùy chọn): `ACTIVE` | `MERGED` | `SPLIT` | `ARCHIVED` | `RETIRED` (khác $\rightarrow$ `422`).
  - `limit`: `1..200` (mặc định `50`), `offset`: `>= 0` (mặc định `0`).
- **Sắp xếp & Pagination:** `created_at DESC, id ASC`; `total` được tính **sau** khi lọc `~_restricted_entity_exists_clause()` và **trước** `offset`/`limit`.
- **Request mẫu:**
```http
GET /api/canonical/entities?entity_type=ACCOUNT&status=ACTIVE&limit=50&offset=0
Authorization: Bearer <SYNTHETIC_TEST_JWT>
```
- **Response `200 OK`:**
```json
{
  "contract_status": "PROPOSED_W07",
  "metadata_only": true,
  "total": 1,
  "limit": 50,
  "offset": 0,
  "entities": [
    {
      "id": "00000000-0000-4000-8000-000000003001",
      "canonical_code": "CAN-ACC-00003001",
      "entity_type": "ACCOUNT",
      "status": "ACTIVE",
      "active_membership_count": 2,
      "total_membership_count": 2,
      "membership_count": 2,
      "redirect_to_canonical_id": null,
      "retired_at": null,
      "created_at": "2026-12-10T09:10:00Z",
      "updated_at": "2026-12-10T09:10:00Z"
    }
  ]
}
```
- **Error codes:** `401`, `403`, `422`.

---

### 2.2. `GET /api/canonical/entities/{canonical_id}` và `GET /api/canonical/entities/by-code/{canonical_code}`
- **Định tuyến & Canonical ID vs Code:**
  - Route tĩnh `/entities/by-code/{canonical_code}` được đăng ký **trước** `/entities/{canonical_id}` để không xung đột định tuyến.
  - `canonical_id` là UUID bất biến (`422` nếu sai định dạng UUID); `canonical_code` là mã đục (`CAN-ACC-...` / `CAN-CON-...`, `422` nếu rỗng/khoảng trắng). Không tự tạo entity khi `404`.
- **Redirect Semantics:** Không bao giờ auto-follow (`auto_followed: false`). Phát hiện các bất thường: `SELF_REDIRECT`, `CIRCULAR_REDIRECT`, `MISSING_REDIRECT_TARGET`, `CROSS_POOL_REDIRECT`, `REDIRECT_CHAIN_DEPTH_EXCEEDED` (>16 bước), `REDIRECT_TARGET_ACCESS_RESTRICTED` (ẩn ID/code/status đích).
- **Request mẫu (`by-code` trên entity `MERGED`):**
```http
GET /api/canonical/entities/by-code/CAN-ACC-00003002
Authorization: Bearer <SYNTHETIC_TEST_JWT>
```
- **Response `200 OK`:**
```json
{
  "contract_status": "PROPOSED_W07",
  "metadata_only": true,
  "id": "00000000-0000-4000-8000-000000003002",
  "canonical_code": "CAN-ACC-00003002",
  "entity_type": "ACCOUNT",
  "status": "MERGED",
  "created_by": null,
  "created_at": "2026-12-10T09:02:00Z",
  "updated_at": "2026-12-10T09:12:00Z",
  "retired_at": "2026-12-10T09:12:00Z",
  "retirement_reason": "Merged into CAN-ACC-00003001 after dual approval",
  "redirect_info": {
    "has_redirect": true,
    "redirect_to_canonical_id": "00000000-0000-4000-8000-000000003001",
    "target_canonical_code": "CAN-ACC-00003001",
    "target_entity_type": "ACCOUNT",
    "target_status": "ACTIVE",
    "target_exists": true,
    "target_accessible": true,
    "auto_followed": false,
    "is_valid": true,
    "anomaly": null
  },
  "membership_summary": {
    "active_membership_count": 0,
    "total_membership_count": 1,
    "status_counts": {"SUPERSEDED": 1}
  },
  "memberships": [],
  "review_decisions": [],
  "consistency_warnings": []
}
```
- **Error codes:** `401`, `403`, `404` (`CANONICAL_ENTITY_NOT_FOUND`), `422`.

---

### 2.3. `GET /api/canonical/mappings`
- **Mục đích:** Tra cứu ánh xạ từ `SourceRecord` sang `CanonicalEntity` qua `source_record_id` **hoặc** bộ định danh đầy đủ `(source_system_code, entity_type, source_key)`.
- **Validation:** Chỉ truyền `source_key` đơn lẻ hoặc truyền đồng thời `source_record_id` + tuple $\rightarrow$ **`422`** (`INCOMPLETE_LOOKUP_PARAMETERS` / `CONFLICTING_LOOKUP_PARAMETERS`).
- **Trạng thái ánh xạ:** `ACTIVE_MAPPED`, `HISTORICAL_ONLY`, `UNMAPPED` (200 OK, `active_canonical_entity = null`).
- **Request mẫu:**
```http
GET /api/canonical/mappings?source_system_code=CRM_A&entity_type=ACCOUNT&source_key=ACC-1001&include_historical=true
Authorization: Bearer <SYNTHETIC_TEST_JWT>
```
- **Response `200 OK` (rút gọn):**
```json
{
  "contract_status": "PROPOSED_W07",
  "metadata_only": true,
  "lookup_mode": "BY_SOURCE_TUPLE",
  "mapping_status": "ACTIVE_MAPPED",
  "include_historical": true,
  "source_record": {
    "source_record_id": "00000000-0000-4000-8000-000000001001",
    "source_system_code": "CRM_A",
    "entity_type": "ACCOUNT",
    "source_key": "ACC-1001",
    "eligibility_status": "eligible",
    "status": "ACTIVE",
    "latest_version": {"version_id": "...", "version_number": 2, "is_current": true}
  },
  "active_canonical_entity": {
    "canonical_entity_id": "00000000-0000-4000-8000-000000003001",
    "canonical_code": "CAN-ACC-00003001",
    "entity_type": "ACCOUNT",
    "status": "ACTIVE",
    "membership_id": "00000000-0000-4000-8000-000000004002",
    "valid_from": "2026-12-10T09:10:00Z"
  },
  "total_links": 2,
  "limit": 50,
  "offset": 0,
  "entity_links": [],
  "consistency_warnings": []
}
```
- **Error `409 Conflict` (pre-0014 khi phát hiện >1 active membership trên bản ghi hợp lệ):**
```json
{
  "detail": {
    "code": "MULTIPLE_ACTIVE_CANONICAL_MEMBERSHIPS",
    "message": "Integrity anomaly detected: SourceRecord '...' has 2 active canonical memberships (status='USABLE' and valid_to IS NULL).",
    "source_record_id": "00000000-0000-4000-8000-000000001001",
    "active_membership_ids": ["...", "..."]
  }
}
```
- **Error codes:** `401`, `403`, `404` (`SOURCE_RECORD_NOT_FOUND`), `409`, `422`.

---

### 2.4. `GET /api/canonical/source-records/{source_record_id}/links`
- **Mục đích:** Trả lịch sử SCD Type 2 của `CanonicalMembership` (`USABLE`, `HELD`, `SUPERSEDED`, `RETRACTED`) cho 1 `SourceRecord`, kèm `active_link` (`status='USABLE' AND valid_to IS NULL`) và đối chiếu 4 mốc phiên bản:
  - `pinned_version`: `CanonicalMembership.source_record_version_id`.
  - `reviewed_version`: trích từ `approved_snapshot(session, review_decision_id)` trong `AuditEvent` (`DECISION_APPROVED`).
  - `matched_version`: `CandidatePair.left/right_source_record_version_id` qua `ReviewDecision -> ReviewTask -> CandidatePair`.
  - `latest_version`: `SourceRecordVersion` (`is_current = True`).
- **Stale & Anomalies:** Khi `pinned_version != latest_version` (hoặc `!pinned_version.is_current`) trên link active $\rightarrow$ `has_stale_source_since_activation = true`, giữ nguyên `pinned_version` (không tự update link). Phát hiện `PINNED_VERSION_RECORD_MISMATCH`, `MISSING_PINNED_SOURCE_VERSION`, `MULTIPLE_CURRENT_SOURCE_VERSIONS`.
- **Query Params:** `status` (`USABLE` | `HELD` | `SUPERSEDED` | `RETRACTED`), `include_historical` (mặc định `true`), `limit` (`1..200`), `offset` (`>= 0`).
- **Error codes:** `401`, `403`, `404`, `409`, `422`.

---

### 2.5. `GET /api/canonical/entities/{canonical_id}/provenance`
- **Mục đích:** Truy xuất cấu trúc provenance của `CanonicalField` (`CanonicalFieldProvenance`), `membership_lineage`, `review_decisions` và `audit_trail` gắn chặt vào entity/membership/decision ID của entity đó.
- **Query Params:** `field_name` (tùy chọn, không chấp nhận chuỗi trắng), `current_only` (mặc định `true`), `limit` (`1..200`), `offset` (`>= 0`).
- **Hành vi khi thiếu provenance / chưa có CanonicalField:** Entity chỉ có `CanonicalMembership` mà chưa có `CanonicalField` vẫn trả `200 OK` với `total_fields = 0`, `field_provenance = []` cùng `membership_lineage` đầy đủ (không tạo provenance giả).
- **Request mẫu:**
```http
GET /api/canonical/entities/00000000-0000-4000-8000-000000003001/provenance?current_only=true&limit=50&offset=0
Authorization: Bearer <SYNTHETIC_TEST_JWT>
```
- **Response `200 OK` (rút gọn):**
```json
{
  "contract_status": "PROPOSED_W07",
  "metadata_only": true,
  "canonical_entity_id": "00000000-0000-4000-8000-000000003001",
  "canonical_code": "CAN-ACC-00003001",
  "entity_type": "ACCOUNT",
  "status": "ACTIVE",
  "field_name_filter": null,
  "current_only": true,
  "total_fields": 2,
  "limit": 50,
  "offset": 0,
  "field_provenance": [
    {
      "canonical_field_id": "00000000-0000-4000-8000-000000005001",
      "field_name": "legal_name",
      "precedence_rule": "HIGHEST_TRUST_SOURCE",
      "is_current": true,
      "review_decision_id": "00000000-0000-4000-8000-000000002001",
      "field_value_redacted": true,
      "competing_values_redacted": true,
      "has_competing_values": true,
      "provenance_sources": [
        {
          "provenance_id": "...",
          "source_record_id": "00000000-0000-4000-8000-000000001001",
          "source_system_code": "CRM_A",
          "source_key": "ACC-1001",
          "source_record_version_id": "...",
          "version_number": 1,
          "source_field_name": "legal_name",
          "provenance_type": "DIRECT_SOURCE"
        }
      ]
    }
  ],
  "membership_lineage": [],
  "review_decisions": [
    {
      "decision_id": "00000000-0000-4000-8000-000000002001",
      "decision_type": "DUPLICATE",
      "status": "APPROVED",
      "snapshot_redacted": true
    }
  ],
  "audit_trail": [
    {
      "audit_event_id": "...",
      "event_type": "DECISION_APPROVED",
      "action": "APPROVE",
      "target_entity_type": "review_decisions",
      "target_entity_id": "00000000-0000-4000-8000-000000002001",
      "payload_redacted": true
    }
  ],
  "consistency_warnings": []
}
```
- **Error codes:** `401`, `403`, `404`, `422`.

---

## 3. Đảm bảo Read-Only & Tương thích Migration `0013` / `0014`

- **SQL Read-Only Proof:** Đã kiểm chứng qua [`test_stage4_incompatible_role_permission_redirect_redaction_depth_and_sql_readonly`](../../tests/test_w07_canonical_registry_api.py) bằng SQLAlchemy `before_cursor_execute` event listener trên tất cả các kịch bản (`200`, `401`, `403`, `404`, `409`, `422`): **0 câu lệnh `INSERT`, `UPDATE`, `DELETE`, `REPLACE`** được thực thi.
- **Tương thích Schema `0013` & `0014 (head)`:**
  - **Đã kiểm thử trên `0014 (head)` (SQLite):** Migration `0014` (PR #24 `4620109`) cưỡng chế trực tiếp `uq_active_canonical_membership`, `chk_canonical_no_self_redirect` và trigger/exclusion temporal non-overlap; toàn bộ 6 endpoint Canonical Registry đọc/truy vấn dữ liệu hợp lệ, historical memberships và kiểm chứng nâng cấp `0013 -> 0014` pass đầy đủ (`IntegrityError` rollback sạch nếu vi phạm).
  - **Đã kiểm thử trên `0013` cô lập:** Hai tình huống dữ liệu lỗi pre-0014 (`SELF_REDIRECT` và duplicate active membership) được kiểm chứng riêng qua DB `sqlite_migrate(..., "0013")` trong `test_pre0014_schema_0013_anomalies_and_readonly_sql`.
  - **PostgreSQL 15:** Chưa kiểm thử thực tế tại local (chờ CI / DevOps).

---

## 4. Explicit Canonical Activation API (`POST /api/canonical/decisions/{decision_id}/activate` — Giai đoạn 3B.2)

> [!IMPORTANT]
> Endpoint chỉ thực thi kích hoạt **tường minh** cho quyết định cặp `DUPLICATE` / `MERGE` đã `APPROVED` qua Maker-Checker; **không** sửa `ReviewDecision.is_active` (giữ `false` theo trigger `0010`), **không** auto-activate singleton, **không** kích hoạt Cluster, Cross-entity Merge (`C1 != C2`), hay `DISTINCT`, và **không** CRM writeback.

### 4.1. Auth, RBAC & Safety Guards
- **Authentication:** `Bearer JWT` (`401`).
- **DB RBAC (`verify_active_db_user`):** Yêu cầu active user mang role `APPROVER` hoặc `ADMINISTRATOR` sở hữu permission tương ứng **trên cùng role**: `CANONICAL_MERGE` (`DUPLICATE`/`MERGE`) hoặc `CANONICAL_SPLIT` (`DISTINCT`). `DATA_STEWARD`, `AUDITOR`, revoked user, stale JWT $\rightarrow$ `403`.
- **Maker-Checker Actor Guard:** Chính `proposed_by` (người gửi proposal) bị chặn gọi activation (`403 PROPOSER_CANNOT_ACTIVATE`). Actor ghi vào `AuditEvent` luôn lấy từ DB `user.username`.
- **`access_label` Fail-Closed:** Khóa và kiểm tra toàn bộ `SourceRecord` thuộc cặp ứng viên **cùng toàn bộ `SourceRecord` đang hoặc từng gắn vào `CanonicalEntity` đích bị ảnh hưởng** (`internal_sales` mới hợp lệ; kể cả `ADMINISTRATOR`/`ADMIN_ALL` bị chặn `403 ACCESS_LABEL_RESTRICTED` trước khi lộ `409`/IDs).
- **Pre-Activation Invariants:** `ReviewDecision(status='APPROVED', is_latest=True)`, `ReviewTask.status='RESOLVED'`, `ApprovedSnapshot`, `PROPOSAL_SUBMITTED -> DECISION_APPROVED` lineage, `build_pair_evidence_snapshot` fingerprint, `evaluate_matching_version_freshness`, `check_pair_duplicate_safety`, entity đích `status == 'ACTIVE'`.

### 4.2. Request & Response Mẫu (`PROPOSED_W07`)
- **Request:**
```http
POST /api/canonical/decisions/00000000-0000-4000-8000-000000002001/activate
Authorization: Bearer <SYNTHETIC_APPROVER_JWT>
Content-Type: application/json

{
  "expected_task_id": "00000000-0000-4000-8000-000000001501",
  "expected_candidate_version": 1,
  "expected_snapshot_fingerprint": "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08"
}
```
*(Body `{}` vẫn kích hoạt đầy đủ server-side validation — không phụ thuộc `expected_*` của client.)*

- **Response `200 OK` (`ACTIVATED` / `REUSED`):**
```json
{
  "contract_status": "PROPOSED_W07",
  "decision_id": "00000000-0000-4000-8000-000000002001",
  "review_task_id": "00000000-0000-4000-8000-000000001501",
  "decision_type": "DUPLICATE",
  "review_decision_is_active": false,
  "activation_status": "ACTIVATED",
  "activated_entities": [
    {
      "canonical_entity_id": "00000000-0000-4000-8000-000000003001",
      "canonical_code": "CAN-ACC-A1B2C3D4",
      "entity_type": "ACCOUNT",
      "status": "ACTIVE",
      "action_taken": "CREATED",
      "member_record_ids": [
        "00000000-0000-4000-8000-000000001001",
        "00000000-0000-4000-8000-000000001002"
      ],
      "membership_ids": [
        "00000000-0000-4000-8000-000000004001",
        "00000000-0000-4000-8000-000000004002"
      ],
      "audit_event_id": "00000000-0000-4000-8000-000000009001"
    }
  ]
}
```
*(Khi retry hợp lệ cùng `decision_id`: `activation_status = "REUSED"`, `action_taken = "REUSED"`, `audit_event_id = null`, không tạo thêm entity/membership/audit.)*

### 4.3. Supported vs Fail-Closed & HTTP Codes
- **Supported:** Pair `DUPLICATE`/`MERGE` (0 record thuộc entity $\rightarrow$ `CREATED`; 1 hoặc cả 2 record thuộc cùng 1 entity `ACTIVE` $\rightarrow$ `REUSED`).
- **Fail-Closed (`409`):** `CLUSTER_ACTIVATION_UNSUPPORTED`, `CROSS_ENTITY_MERGE_REQUIRES_REDIRECT_POLICY`, `CANONICAL_ENTITY_NOT_ACTIVE`, `DISTINCT_SAME_ENTITY_SPLIT_UNSUPPORTED`, `DISTINCT_PERSISTENCE_UNCONFIRMED`, `PARTIAL_ACTIVATION_STATE`, `DECISION_MEMBERSHIP_SUPERSEDED`, `STALE_*`, `MERGE_SAFETY_BLOCKED`, `CONCURRENT_ACTIVATION_CONFLICT`.
- **HTTP Status:** `200`, `401`, `403`, `404`, `409`, `422`.
- **Disabled Endpoints giữ nguyên:** `POST /api/canonical/activate-singletons`, `/resolve-contacts`, `/golden-records`, `/export`, `/downloads`, `/download/*` (`403`), và `POST /api/approve` (`410`).

## Final Review W07 - 2026-12-15

- FIX-01: Registry List redacts restricted redirect target UUID.
- FIX-02: Restricted target access precedes cross-pool anomaly reporting; target ID, code, type and status are redacted.
- FIX-03: Active persisted MUST_NOT_MERGE within prospective membership blocks supported activation and retry before REUSED, HTTP 409 CANONICAL_MEMBERSHIP_CONFLICT. Tests verify no entity, membership or audit mutation on rejection. Not proof of every transitive Matching conflict.
- FIX-04: Blank or whitespace-only Entity List status is equivalent to omitted status. Invalid non-empty status still returns 422. Membership status validation, RBAC and pagination unchanged.

Full SQLite regression: 372 passed. Focused W07: 36 passed. OpenAPI: 26/26 checks passed (45 paths, 46 operations). Original database unchanged. PostgreSQL: BLOCKED (Docker Engine unavailable). FE integration: PARTIAL. QA and formal contract approval: NOT_VERIFIED. Local pytest 9.2.0 differs from pinned 8.3.3.

### FE contract reconciliation

| FE consumer | BE contract | Status |
|---|---|---|
| List status=&limit=200 | Supported after FIX-04 | PASS_LOCAL |
| Detail source_records or members | memberships | PARTIAL |
| source_system / record_version | source_system_code / pinned_version.version_number | PARTIAL |
| Generic /api/canonical/lookup | /api/canonical/entities/by-code/{canonical_code} | PARTIAL |
| Source system + key | source_record_id or source_system_code + entity_type + source_key | PARTIAL |
| Provenance / activation UI | Dedicated endpoints | NOT_VERIFIED |

All six Registry GET operations and explicit Activation POST declare BearerAuth. Activation request permits only optional expected_task_id, expected_candidate_version and expected_snapshot_fingerprint. Empty JSON does not bypass safety checks. No generic lookup endpoint or FE source changes introduced. Deprecated does not necessarily mean disabled; runtime tests establish fail-closed behavior.

## PR #27 Part 1C Integration and PostgreSQL Verification — 2026-12-16

The Registry remains `PROPOSED_W07`; this review is technical integration evidence, not policy approval or Jira acceptance. PM-27-08 through PM-27-19 preserve the BE27-01/02 fixes, the six GET contract, explicit-only pair activation, fail-closed access labels, current placeholder normalization, unsupported activation/write restrictions, pending formal decisions, and the no-real-CRM deployment limit. No Frontend files changed.

The six GET operations remain:

1. `GET /api/canonical/entities`
2. `GET /api/canonical/entities/by-code/{canonical_code}`
3. `GET /api/canonical/entities/{canonical_id}`
4. `GET /api/canonical/mappings`
5. `GET /api/canonical/source-records/{source_record_id}/links`
6. `GET /api/canonical/entities/{canonical_id}/provenance`

There is no `/api/canonical/lookup` alias. Explicit Activation remains a separate `POST /api/canonical/decisions/{decision_id}/activate` after approval; approval alone creates no membership. `ReviewDecision.is_active` remains false. Only the existing approved pair `DUPLICATE`/`MERGE` scenario is supported. Cluster, cross-entity merge/redirect, DISTINCT persistence/split, singleton activation, unsupported golden-record writes, CRM writeback, export/download, and legacy approval remain fail-closed.

The Part 1C runtime OpenAPI check passed: 45 paths, 46 operations, unique operation IDs, BearerAuth for all six GETs and explicit Activation, and matching 403/422 error-envelope declarations. The HTTP 422 and disabled-endpoint retests passed. The focused SQLite suite passed (336 tests); full SQLite passed (372 tests, 260 warnings, 0 failures/skips, 1131.14 seconds). Runtime versions: Python 3.12.10, pytest 8.3.3, FastAPI 0.115.0, Starlette 0.38.6.

The existing PostgreSQL harness now registers PG27-01 through PG27-10, covering populated Registry reads, fresh migration 0014, explicit Maker-Checker activation, same-decision and overlapping-record concurrency, `ACTIVATED`/`REUSED` retries, partial/superseded states, atomic rollback, temporal integrity, pool segregation, self-redirect restrictions, stale evidence/conflicts, RBAC, access labels, metadata redaction, and inherited PostgreSQL regression coverage. Static verification passed; the plan collected 59 test selections and 80 case IDs. It did not execute those tests. Docker is unavailable locally, so status is `POSTGRESQL_RUNTIME_PENDING_CI`; actual PostgreSQL PASS is a mandatory merge gate.

The access-label rule remains temporary `PROPOSED_W07`: only eligible `internal_sales` data may be read or activated; restricted, missing, empty, and unrecognized labels are denied with no administrator bypass. The final access-label matrix and Activation Policy remain unapproved. The existing exact-match placeholder set is unchanged; `NA`, `NONE`, and `UNKNOWN` remain pending Data/AI/BA review. Raw source and source-version records remain immutable.

W08 dependencies: Canonical Detail membership mapping, lookup endpoint reconciliation, source-to-canonical mapping, source-system/source-version field reconciliation, Registry pagination, provenance UI, and explicit Activation UI. End-to-end Frontend acceptance is not claimed. Formal Jira acceptance is `NOT_VERIFIED`; QA and G0 are `PENDING`; Data/API Contract v0.6 and the separate 37 Pending Rules remain pending. Public legacy read endpoints and the unapproved access-label matrix block any real CRM deployment.
