# INTEGRATION NOTES – MILESTONE W06 (DATABASE & BACKEND/DATA)

**Dự án:** SongNhat CRM – Duplicate Detection & Entity Resolution  
**Schema tích hợp:** Alembic Revision **`0012 (head)`**

**Ngày cập nhật:** 06/12/2026

---

## 1. Thống nhất phiên bản Database (BLK-PM-02)

Chuỗi tích hợp dùng `0010 → 0011 → 0012`.
- **Số lượng bảng không đổi:** 33 bảng nghiệp vụ chính + 3 bảng `legacy_*` + 1 bảng `alembic_version` (tổng 37 bảng).
- **Các mốc schema**
  - `0009` hoàn tất cấu trúc 33 bảng nền tảng và seed dữ liệu RBAC/Policy.
  - `0010` bổ sung các cột tương thích `W04_Data_API_Contract_v0.2` & RFP: `entity_level`, `access_label`, `eligibility_status` (`source_records`), `valid_from`/`valid_to`/`verification_status` (`source_identifiers`), `version`/`same_entity_blocked`/`weak_evidence_only` (`candidate_pairs`), `method`/`sharing`/`blocks_same_entity`/`sufficient_alone`/`explanation`/`explanation_source` (`candidate_pair_evidence`), `subject`/`is_active`/`is_latest`/`evidence_snapshot` + nullable `approved_by`/`approved_at` (`review_decisions`), `from_source_record_id`/`to_source_record_id` (`entity_relationships`), `redirect_to_canonical_id`/`retired_at` (`canonical_entities`), và **5 SQL Triggers** chống sửa dữ liệu thô & chống sửa/xóa lịch sử quyết định/audit.
  - `0011` là Evidence Provenance của PR #13, tăng kiểu `candidate_pair_evidence.provenance` lên `TEXT`.
  - `0012` là Review Persistence của PR #18. Thêm `HELD`/`SUPERSEDED` cho `entity_relationships`, `SUPERSEDED` và metadata cho `export_jobs`, `DEFERRED` cho `review_tasks` và `review_decisions`, liên kết version cho `canonical_memberships` và `candidate_pairs`, cùng `precedence_rule`/`review_decision_id`/`competing_values` cho `canonical_fields`.
- **Kiểm tra sau khi xác minh đích thử nghiệm**
  ```bash
  alembic upgrade head
  alembic current   # Kỳ vọng: 0012 (head)
  ```

Downgrade `0012 → 0011` từ chối nếu có trạng thái hoặc metadata W06 cần giữ. Một DB chạy bản feature cũ dưới nhãn `0011` cần được xác minh schema thực và lập phương án chuyển tiếp riêng. Giai đoạn tích hợp này xác minh schema, còn vòng đời nghiệp vụ W06 và việc đối chiếu RFP gốc, Annex C cùng Walkthrough Principles cần xác nhận riêng.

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

## 5. Snapshot và truy xuất nguồn gốc ở giai đoạn 3

- Matching giữ UUID của `SourceRecordVersion` đã dùng để tính điểm. Persistence kiểm tra version thuộc đúng source record, giữ cùng thứ tự A/B cho UUID và evidence, đồng thời bảo toàn chuỗi normalization policy trong `provenance` và scoring policy ở `policy_version`. Cùng run có thể lưu lại cùng snapshot. Snapshot khác cần một matching run mới.
- Maker ghi snapshot do server xác minh từ CandidatePair và evidence trong audit `PROPOSAL_SUBMITTED`. Với cluster, các cạnh trong cùng run phải nối toàn bộ thành viên và nhất quán về version của mỗi bản ghi. Audit `DECISION_APPROVED` giữ lại snapshot Maker đã gửi để Checker duyệt. Dữ liệu `evidence_snapshot` người dùng gửi vẫn được lưu theo hợp đồng hiện có.
- Canonical Activation giữ khóa SourceRecord theo thứ tự UUID cho tới khi transaction của caller kết thúc. Snapshot được duyệt phải còn current và đúng chủ sở hữu. Nếu thiếu bằng chứng hoặc version đã cũ thì cần review lại. Với singleton, Activation lấy version current trong cùng transaction và membership có `review_decision_id` rỗng.
- Golden Record lấy giá trị và thời điểm hiệu lực từ `raw_payload` và `effective_from` của version membership tham chiếu. Nếu thiếu version hợp lệ hoặc quyết định không xác nhận version đó, nguồn bị bỏ qua và service ghi cảnh báo. Field và provenance mới được ghi cùng transaction. Khi nguồn thắng, version, precedence hoặc quyết định đổi, field cũ kết thúc hiệu lực và giữ nguyên metadata cùng provenance đã lưu.
- PostgreSQL dùng cùng khóa hàng SourceRecord mà Intake sử dụng. Activation lấy khóa theo UUID với `NOWAIT` để tránh vòng chờ khi Intake xử lý theo thứ tự dòng CSV. Golden Record tuần tự hóa ghi theo khóa CanonicalEntity. SQLite sử dụng write reservation. Kiểm thử race PostgreSQL cần hai session độc lập trên database cô lập.

## 6. Giới hạn governance ở giai đoạn 4

- DEFER cập nhật trạng thái task và ghi sự kiện bất biến tham chiếu đúng proposal, lý do và snapshot đã xác minh. `decision_id` trả null theo schema hiện tại. Steward tiếp tục bằng proposal mới trên cùng task. Giai đoạn 4B cho Checker gửi `expected_proposal_id` lấy từ GET proposal và bắt buộc trường này sau resume. Server trả 409 nếu ID thiếu hoặc proposal không còn active. Decision DEFERRED lịch sử vẫn chiếm unique constraint của task và cần phương án chuyển tiếp riêng.
- Resolver chỉ ghi đề xuất HELD theo phạm vi có hướng `(from_canonical_id, to_canonical_id, relationship_type)`. Đề xuất trùng giữ nguyên hiệu lực và audit đã lưu. Điểm Matching không cấp quyền ghi ACTIVE. Quan hệ đã tồn tại giữ nguyên. Transition cần contract chỉ rõ decision độc lập, hai endpoint, snapshot và edge bị thay thế.
- Tạo, liệt kê và tải export chính thức tạm trả HTTP 403. Cần xác nhận scope, quyền actor gắn với audience, lineage đủ điều kiện, công thức unresolved count và quy trình công bố artifact trước khi mở lại. Không dùng export type làm căn cứ riêng để supersede và không sửa job hay artifact lịch sử.

### Chuyển tiếp cho Review Decision DEFERRED lịch sử

1. Kiểm kê task đang bị chặn bởi một Review Decision DEFERRED lịch sử. Ghi task, decision, target và các tham chiếu audit liên quan.
2. PM/BA duyệt tiêu chí đủ điều kiện và phạm vi tạo successor task. Khi được duyệt, ghi liên kết tới task và decision lịch sử trong audit của successor.
3. Giữ nguyên decision và audit lịch sử. Maker gửi proposal mới có snapshot được xác minh và Checker độc lập adjudicate theo quy trình bình thường. Việc tạo successor không tự APPROVE hoặc activate.
