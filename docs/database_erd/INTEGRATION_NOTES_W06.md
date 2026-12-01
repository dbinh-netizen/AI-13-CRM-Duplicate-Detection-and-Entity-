# INTEGRATION NOTES – MILESTONE W06 (DATABASE & BACKEND/DATA)

**Dự án:** SongNhat CRM – Duplicate Detection & Entity Resolution  
**Phiên bản Schema chính thức:** Alembic Revision **`0011 (head)`**  
**Ngày cập nhật:** 01/12/2026  

---

## 1. Thống nhất phiên bản Database (`BLK-PM-02`: 0009 vs 0010 vs 0011)

Toàn bộ nhóm (DB, Backend, Data, DevOps) thống nhất sử dụng phiên bản Alembic **`0011 (head)`**:
- **Số lượng bảng không đổi:** 33 bảng nghiệp vụ chính + 3 bảng `legacy_*` + 1 bảng `alembic_version` (tổng 37 bảng).
- **Khác biệt giữa `0009`, `0010` và `0011`:**
  - `0009` hoàn tất cấu trúc 33 bảng nền tảng và seed dữ liệu RBAC/Policy.
  - `0010` bổ sung các cột tương thích `W04_Data_API_Contract_v0.2` & RFP: `entity_level`, `access_label`, `eligibility_status` (`source_records`), `valid_from`/`valid_to`/`verification_status` (`source_identifiers`), `version`/`same_entity_blocked`/`weak_evidence_only` (`candidate_pairs`), `method`/`sharing`/`blocks_same_entity`/`sufficient_alone`/`explanation`/`explanation_source` (`candidate_pair_evidence`), `subject`/`is_active`/`is_latest`/`evidence_snapshot` + nullable `approved_by`/`approved_at` (`review_decisions`), `from_source_record_id`/`to_source_record_id` (`entity_relationships`), `redirect_to_canonical_id`/`retired_at` (`canonical_entities`), và **5 SQL Triggers** chống sửa dữ liệu thô & chống sửa/xóa lịch sử quyết định/audit.
  - `0011` hoàn thiện 100% các yêu cầu kỹ thuật của RFP (`REV 01`, `REV 04`, `REV 06`, `REV 07`, `Annex C`) & Walkthrough Principles: bổ sung `HELD`/`SUPERSEDED` cho `entity_relationships`, `SUPERSEDED` + `permitted_audience`/`extraction_at`/`unresolved_count`/`superseded_by_job_id` cho `export_jobs`, `DEFERRED` cho `review_tasks` & `review_decisions`, `source_record_version_id` cho `canonical_memberships` & `candidate_pairs`, và `precedence_rule`/`review_decision_id`/`competing_values` cho `canonical_fields`.
- **Lệnh đồng bộ DB trên mọi môi trường:**
  ```bash
  alembic upgrade head
  alembic current   # Kỳ vọng: 0011 (head)
  alembic check     # Kỳ vọng: No new upgrade operations detected.
  ```

---

## 2. Phân biệt Định danh Nguồn (`PAIR-002`)

- Bảng `source_records` khóa duy nhất theo bộ 3 **`(source_system_id, entity_type, source_key)`** (`uq_source_entity_key`).
- Cùng một `source_key` (ví dụ `ACC-001`) xuất hiện ở `CRM_A` và `CRM_B` sẽ được cấp 2 `UUID` (`source_records.id`) hoàn toàn độc lập.
- Bảng `candidate_pairs` liên kết trực tiếp qua `left_source_record_id` và `right_source_record_id` (với `left_source_record_id < right_source_record_id` theo `chk_cand_pair_order`) và Composite Foreign Key `(id, entity_type)` bảo đảm `ACCOUNT` và `CONTACT` không bao giờ bị ghép nhầm.

---

## 3. Lưu trữ Review Decision, Conflict Evidence & Audit (`BLK-02` & W06)

- **Tách biệt Đề xuất (Maker/Steward) và Phê duyệt (Checker/Approver):**
  - Steward đề xuất qua `ProposalService.submit_proposal()`: cập nhật `review_tasks.status = 'IN_PROGRESS'`, `assigned_to = proposer_id`, và ghi bản ghi bất biến vào `audit_events` (`action = 'PROPOSE'`, `event_type = 'PROPOSAL_SUBMITTED'`, chứa `evidence_snapshot` + `decision_rationale`).
  - Approver phê duyệt/từ chối qua `ApprovalService.adjudicate()`: tạo bản ghi bất biến trong `review_decisions` (`proposed_by`, `approved_by`, `decision_rationale`, `adjudication_notes`, `evidence_snapshot`, `status`, `is_active = False` khi chưa kích hoạt canonical), kèm `audit_events` (`APPROVE` / `REJECT`) nối chuỗi SHA-256 (`previous_event_hash` $\rightarrow$ `event_hash`).
- **Ràng buộc an toàn & Đồng thời:**
  - `chk_no_self_approval`: `approved_by IS NULL OR proposed_by <> approved_by` (cấm tự duyệt).
  - `chk_approved_requires_approver`: `status = 'APPROVED'` bắt buộc có `approved_by` và `approved_at`.
  - `uq_review_task_decision`: Mỗi `review_task_id` chỉ có duy nhất 1 quyết định cuối cùng trong `review_decisions`, chống race condition khi 2 Approver duyệt đồng thời.
  - **SQL Immutability Triggers:** Cấm `UPDATE` lên `source_records.record_payload` và cấm `UPDATE`/`DELETE` trên `review_decisions`, `audit_events`.

---

## 4. Sẵn sàng cho W07 (Canonical Identity & Temporal Mapping)

Các bảng Canonical (`canonical_entities`, `canonical_memberships`, `canonical_fields`, `canonical_field_provenance`, `entity_relationships`) đã được tạo sẵn với:
- Ràng buộc `uq_active_canonical_membership` (chỉ 1 active canonical membership cho mỗi `source_record_id`),
- `redirect_to_canonical_id`, `retired_at` (`REV 05`),
- `valid_from`, `valid_to` cho ánh xạ thời gian (temporal mapping).
