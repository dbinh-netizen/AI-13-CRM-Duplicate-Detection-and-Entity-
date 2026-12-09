# CANDIDATE API INTEGRATION CONTRACT – W06 (PHASE 2A)

**Dự án:** AI-13 – CRM Duplicate Detection and Entity Resolution
**Phiên bản Backend:** Branch `feat/backend-w06-review-approval` (trên nền `main` `eda948b`, Alembic `0010`)
**Đối tượng áp dụng:** Backend, Frontend (`index.html`, `duplicate_review.html`), BA, QA

---

## 1. Danh sách Endpoint Candidate API

| Method | Endpoint | Auth / Quyền phía Server | Trạng thái |
|---|---|---|---|
| `GET` | `/api/candidates` | Tạm mở để tương thích W05/FE hiện tại (xem Blocker #1) | Hoàn thiện field mới, giữ tương thích ngược |
| `GET` | `/api/candidates/summary` | Bắt buộc Bearer JWT + DB `User` active + `RECORD_VIEW` (`DATA_STEWARD`, `APPROVER`, `AUDITOR`, `ADMINISTRATOR`) | Mới (W06-2A) |
| `GET` | `/api/candidates/{candidate_id}` | Bắt buộc Bearer JWT + DB `User` active + `RECORD_VIEW` | Mới (W06-2A) |
| `GET` | `/api/candidates/{candidate_id}/evidence` | Bắt buộc Bearer JWT + DB `User` active + `RECORD_VIEW` | Mới (W06-2A) |

> **Lưu ý an toàn:** Cả 4 endpoint đều **chỉ đọc (read-only)**; không tạo/sửa `source_records`, `candidate_pairs`, `review_decisions`, `canonical_entities` hoặc `canonical_memberships`.

---

## 2. Quy tắc Phạm vi Dữ liệu & Filter dùng chung (`BUG-W05-01`)

`GET /api/candidates` và `GET /api/candidates/summary` sử dụng **cùng một hàm truy vấn và lọc dữ liệu**:

| Query Parameter | Kiểu | Mặc định | Mô tả |
|---|---|---|---|
| `entity_type` | `ACCOUNT` \| `CONTACT` | `null` | Lọc theo entity pool |
| `matching_run_id` | `UUID` | `null` | Lọc theo một Matching Run cụ thể |
| `review_state` | `UNREVIEWED` \| `OPEN` \| `IN_PROGRESS` \| `RESOLVED` \| `ESCALATED` \| `CANCELLED` | `null` | `UNREVIEWED` = chưa có `ReviewTask`; các giá trị khác lọc theo trạng thái `ReviewTask` mới nhất |
| `same_entity_blocked` | `boolean` | `null` | Lọc theo cờ `candidate_pairs.same_entity_blocked` trong DB |
| `has_conflicts` | `boolean` | `null` | Lọc các cặp có ít nhất 1 conflict evidence (`RULE_CONFLICT_DETECTION` + `NEGATIVE` hoặc `blocks_same_entity=true`) |
| `limit` | `1..200` (chỉ `/api/candidates`) | `50` | Phân trang |
| `offset` | `>= 0` (chỉ `/api/candidates`) | `0` | Vị trí bắt đầu trang |

### Phạm vi mặc định (Tạm thời chờ BA/FE xác nhận)
- Khi không truyền `matching_run_id`, cả `/api/candidates` và `/api/candidates/summary` đều tính trên **toàn bộ các `matching_runs` hiện có** để giữ tương thích W05.
- Nếu pipeline chạy nhiều lần (hoặc bước `A-B` quét trùng lại cặp nội bộ `A-A`), số dòng `total_candidates` có thể lớn hơn `unique_source_record_pairs`. `/api/candidates/summary` trả cả hai chỉ số này để Dashboard đối soát minh bạch mà không tự ý gộp hoặc xóa row giữa các run.

---

## 3. Contract chi tiết từng Endpoint

### 3.1. `GET /api/candidates`
- Giữ nguyên toàn bộ trường W05 (`data_source`, `total_candidates`, `limit`, `offset`, `candidates[].id`, `matching_run_id`, `left_source_record_id`, `right_source_record_id`, `left_source_key`, `right_source_key`, `entity_pool`, `similarity_score`, `decision_tier`, `proposed_category`, `evidence`, `conflicts`, `review_state`, `review_tasks`, `created_at`).
- Bổ sung trên mỗi item trong `candidates`:
  - `left_source_system_code`, `right_source_system_code` (từ `source_systems.source_code`)
  - `left_record_type`, `right_record_type` (từ `source_records.entity_type`: `ACCOUNT`/`CONTACT`)
  - `left_entity_subtype`, `right_entity_subtype` (ví dụ `COMPANY`, `BRANCH`, `PERSON`)
  - `left_entity_level`, `right_entity_level`
  - `same_entity_blocked`, `weak_evidence_only`, `version`
- Bổ sung trên mỗi item trong `evidence` & `conflicts`:
  - `left_raw_value`, `right_raw_value`, `left_normalized_value`, `right_normalized_value`
  - `method`, `sharing`, `blocks_same_entity`, `sufficient_alone`, `explanation`, `explanation_source`, `is_legacy_evidence`, `created_at`
- Bổ sung `matching_evidence` dùng chung cho Review Workspace:
  - `score_components` giữ từng component cùng raw/normalized values, score, weight và direction.
  - `supporting_evidence` và `conflicting_evidence` tách theo hướng evidence.
  - `conflict_flags`, `rule_version`, `candidate_generation_reasons` và `evidence_limitations` lấy từ dữ liệu đã lưu.
  - Mọi candidate chỉ là đề xuất; không endpoint Matching nào phê duyệt hoặc kích hoạt identity link.
- Frontend adapter (`FastApiAdapter`) nên định danh cặp theo `id` (UUID) và định danh bản ghi nguồn theo `left_source_record_id` / `right_source_record_id` kết hợp `source_system_code`, không dựa duy nhất vào `source_key`.

### 3.2. `GET /api/candidates/summary`
- Tính trên **toàn bộ tập đã lọc** (không phụ thuộc `limit`/`offset`).
- Trả về:
  - `total_candidates` (luôn bằng `total_candidates` của `GET /api/candidates` cùng filter)
  - `unique_source_record_pairs`, `distinct_matching_runs`
  - `by_entity_pool` (`ACCOUNT`, `CONTACT`)
  - `by_review_state` (`UNREVIEWED`, `OPEN`, `IN_PROGRESS`, `RESOLVED`, `ESCALATED`, `CANCELLED`)
  - `held_and_conflict_counts` (`same_entity_blocked_count`, `with_conflicts_count`, `escalated_review_count`, `weak_evidence_only_count`)
  - `by_decision_tier`, `by_proposed_category`

### 3.3. `GET /api/candidates/{candidate_id}`
- Trả đầy đủ metadata `CandidatePair`, `matching_run`, `left_record` & `right_record` (kèm `source_system_code`, `source_system_name`, `entity_subtype`, `entity_level`, `record_payload`, `latest_version`), `blocking_paths`, `evidence`, `conflicts`, `active_constraints`, `review_state`, `review_tasks`, và `provenance`.
- Lỗi: `401` (thiếu/sai token), `403` (user bị khóa hoặc không có quyền `RECORD_VIEW`), `404` (`CANDIDATE_NOT_FOUND`), `422` (UUID không hợp lệ).

### 3.4. `GET /api/candidates/{candidate_id}/evidence`
- Trả về `candidate_pair_id`, `matching_run_id`, `entity_pool`, `candidate_version`, thông tin 2 bản ghi nguồn + `left_source_record_version` / `right_source_record_version`, `policy_versions` thực tế từ DB, `blocking_paths`, `evidence_count`, `conflicts_count`, `evidence`, `conflicts`.
- Không tự tạo `evidence_version` giả khi DB chưa có trường này.

---

## 4. Điểm lưu ý cho Frontend & Blocker chờ xác nhận

1. **Auth cho Frontend:** 3 endpoint mới yêu cầu Bearer JWT. Hiện `frontend/index.html` chưa có luồng đăng nhập JWT; `GET /api/candidates` tạm giữ không bắt buộc JWT để không gãy Dashboard hiện tại.
2. **PAIR-002 (`ACC-2010` ↔ `ACC-2015`):** `SimilarityScorer` bảo toàn score component `TAX_ID` nhưng bổ sung `PARENT_BRANCH_RELATIONSHIP` khi tax root chung thuộc COMPANY/BRANCH với full tax identifiers khác nhau. Candidate được lưu với `same_entity_blocked=true`, category `HOLD_CONFLICT`; phải review thủ công, không được DUPLICATE/merge tự động.
3. **Phạm vi multi-run mặc định:** Dashboard cần hiển thị rõ nếu đang tổng hợp nhiều `matching_run_id`, hoặc truyền `matching_run_id` cụ thể để khớp 1-1 với một run.
