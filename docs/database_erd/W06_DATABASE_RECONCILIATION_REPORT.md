# W06 MIGRATION VERIFICATION & DATABASE RECONCILIATION REPORT

**Dự án:** SongNhat CRM – Duplicate Detection & Entity Resolution  
**Ticket Jira:** `[W06][DB] Khắc phục sai lệch phiên bản Database và hoàn thiện Review Decision Persistence`  
**Phiên bản Schema chính thức:** Alembic Revision **`0011 (head)`**  
**Ngày kiểm chứng:** 01/12/2026  

---

## 1. MIGRATION VERIFICATION REPORT (`BLK-PM-02`: 0009 vs 0010 vs 0011)

### 1.1. Trạng thái Migration thực tế trên Repository & Môi trường Tích hợp
- **Alembic Current:** `0011 (head)` (`backend/alembic/versions/0001` $\rightarrow$ `0011`).
- **Schema Drift Check (`alembic check`):** `No new upgrade operations detected.` (Khớp 100% giữa SQLAlchemy ORM Models và Database thực tế).
- **Tổng số bảng:** 33 bảng nghiệp vụ chính + 3 bảng `legacy_*` + 1 bảng `alembic_version` = **37 bảng**.
- **Khởi tạo DB mới từ đầu (`<base> -> 0011`):** Đã kiểm chứng tự động qua `test_w06_01_alembic_fresh_migration_to_0011` (PASS).

### 1.2. Đối chiếu khác biệt giữa Revision `0009` và Revision `0010`

| Bảng | Trạng thái ở `0009` | Bổ sung ở `0010 (head)` | Mục đích |
| :--- | :--- | :--- | :--- |
| `source_records` | `entity_type`, `entity_subtype`, `record_payload` | `entity_level`, `access_label`, `eligibility_status` + `chk_source_rec_eligibility` | Hỗ trợ phân cấp (company/branch/site), lọc quyền dòng (D-10), trạng thái đủ điều kiện (MAT 02). |
| `source_identifiers` | `identifier_type`, `identifier_value`, `issuer`, `jurisdiction` | `verification_status`, `valid_from`, `valid_to` + `chk_ident_temporal_validity` | Lưu ngày hiệu lực và trạng thái xác minh định danh (DAT 06, Annex C). |
| `candidate_pairs` | `total_score` (NOT NULL) | `total_score` (nullable), `version`, `same_entity_blocked`, `weak_evidence_only` | Hỗ trợ ranking nullable (S-11), optimistic locking (`version`) và cờ chặn xung đột (MAT 05). |
| `candidate_pair_evidence` | `rule_name`, `field_name`, `similarity_score`, `evidence_direction` | `method`, `sharing`, `blocks_same_entity`, `sufficient_alone`, `explanation`, `explanation_source` | Đáp ứng giải thích bằng chứng và chia sẻ kênh liên hệ (S-10, CH-02, CH-03). |
| `review_decisions` | `approved_by` / `approved_at` (NOT NULL) | `subject`, `is_active`, `is_latest`, `evidence_snapshot`, nullable `approved_by`/`approved_at`, `chk_approved_requires_approver` | Hỗ trợ lưu đề xuất W05 và ảnh chụp bằng chứng (D-07, REV 01, REV 03). |
| `entity_relationships` | `from_canonical_id` / `to_canonical_id` (NOT NULL) | Nullable canonical IDs + `from_source_record_id`, `to_source_record_id`, `affiliation_id` | Lưu đề xuất quan hệ trước khi cấp Canonical ID (S-08, DB-7). |
| `canonical_entities` | `canonical_code`, `entity_type`, `status` | `redirect_to_canonical_id`, `retired_at`, `retirement_reason` + `RETIRED` | Sẵn sàng chuyển hướng khi tách/gộp cụm ở W07 (REV 05). |
| **SQL Triggers** | Chưa có trigger khóa ghi | 5 triggers: `trg_source_records_immutable_raw`, `trg_review_decisions_no_update`/`_no_delete`, `trg_audit_events_no_update`/`_no_delete` | Chặn UPDATE raw payload & UPDATE/DELETE bảng quyết định/audit ở tầng DB (CL-03, D-06). |

### 1.3. Bổ sung hoàn thiện RFP & Walkthrough Principles ở Revision `0011 (head)`

| Bảng | Bổ sung ở `0011 (head)` | Cơ sở nghiệp vụ (RFP / Walkthrough HTML) |
| :--- | :--- | :--- |
| `entity_relationships` | Thêm trạng thái `'HELD'`, `'SUPERSEDED'` vào `chk_rel_status` | HTML Bước 5, RFP REV 06 (tách cụm / thay thế quan hệ không xóa lịch sử). |
| `export_jobs` | Thêm `'SUPERSEDED'` vào `chk_export_status` + `permitted_audience`, `extraction_at`, `unresolved_count`, `superseded_by_job_id` | HTML Bước 5, RFP REV 07, Annex C (đánh dấu bản export cũ bị thay thế). |
| `canonical_memberships` | Thêm `source_record_version_id` FK $\rightarrow$ `source_record_versions.id` | Annex C, RFP REV 06 (truy vết chính xác phiên bản bản ghi nguồn). |
| `review_tasks` & `review_decisions` | Thêm `'DEFERRED'` vào `chk_task_status` & `chk_decision_status` | HTML Bước 3, RFP REV 01 (tạm hoãn review khi chưa đủ chứng cứ). |
| `canonical_fields` | Thêm `precedence_rule`, `review_decision_id` FK, `competing_values` (JSON) | RFP REV 04, Annex C (lưu quy tắc chọn giá trị sống sót & các giá trị cạnh tranh). |
| `candidate_pairs` | Thêm `left_source_record_version_id`, `right_source_record_version_id` FKs | Annex C (cố định phiên bản nguồn tại thời điểm chấm điểm). |

---

## 2. XÁC MINH `PAIR-002` & `BLK-02`

### 2.1. Định danh bản ghi nguồn (`PAIR-002`)
- Ràng buộc `uq_source_entity_key` khóa duy nhất trên `(source_system_id, entity_type, source_key)`.
- Kiểm chứng thực tế (`test_w06_02_pair_002_source_key_distinction_across_sources`): Cùng `source_key = "ACC-001"` tại `CRM_A` và `CRM_B` sinh ra 2 `UUID` độc lập; cố tình nạp trùng trong cùng hệ thống sẽ bị chặn bởi `IntegrityError`; `CandidatePair` ánh xạ chính xác `left_source_record_id < right_source_record_id`.

### 2.2. Cluster 3 bản ghi, Conflict Evidence & Review Persistence (`BLK-02`)
- Kiểm chứng thực tế (`test_w06_03_blk_02_three_record_cluster_and_conflict_evidence`):
  - Khởi tạo thành công `CandidateCluster` 3 thành viên (`BLK-A`, `BLK-B`, `BLK-C`), lưu `CandidatePair` có xung đột mã số thuế (`TAX_ID`: `0300000111` vs `0300000222`) với `blocks_same_entity = True`, `same_entity_blocked = True`.
  - Xác nhận quy tắc nghiệp vụ `BR-01` chặn thành công đề xuất `DUPLICATE` khi tồn tại xung đột `TAX_ID`.
- Kiểm chứng bền vững qua khởi động lại ứng dụng (`test_w06_04_review_persistence_across_app_restart_and_immutability`):
  - Lưu đề xuất Steward (`ProposalService`) và quyết định Approver (`ApprovalService`) vào DB.
  - Đóng `Session`, hủy `Engine` cũ và tạo lại kết nối mới tới file SQLite vật lý (mô phỏng restart ứng dụng).
  - Truy vấn lại đầy đủ `ReviewTask` (`RESOLVED`), `ReviewDecision` (`APPROVED`, `proposed_by`, `approved_by`, `decision_rationale`, `adjudication_notes`), và chuỗi `AuditEvent` (`CREATE`, `PROPOSE`, `APPROVE`).
  - Xác nhận `SourceRecord.record_payload` không hề thay đổi, bảng `CanonicalEntity`/`CanonicalMembership` vẫn trống (`0` bản ghi), và SQL Triggers chặn mọi lệnh `UPDATE` trực tiếp.

---

## 3. KIỂM THỬ RÀNG BUỘC & ĐỒNG THỜI (`CONSTRAINTS & CONCURRENCY`)

- `chk_no_self_approval`: Chặn thành công Steward tự duyệt đề xuất của mình ở tầng DB (`IntegrityError`).
- `chk_approved_requires_approver`: Chặn thành công bản ghi `status = 'APPROVED'` thiếu `approved_by` hoặc `approved_at`.
- `uq_review_task_decision` & Concurrent Adjudication (`test_w06_05_constraints_and_concurrent_adjudication`): Khi 2 Approver xử lý đồng thời 1 `ReviewTask`, Approver thứ hai bị chặn với `RuntimeError: Concurrent modification conflict`.

---

## 4. TỔNG HỢP KẾT QUẢ KIỂM THỬ (TEST EXECUTION SUMMARY)

- **Lệnh thực thi:** `pytest -v`
- **Tổng số test cases:** **69 passed, 0 failed, 0 skipped** (bao gồm 62 tests nền tảng/API/safety + **7 tests chuyên sâu W06, RFP `0011` & 6 Backend Services** tại `tests/test_w06_review_persistence.py`).
- **Tài liệu cập nhật:**
  - ERD: `docs/database_erd/erd.mmd`
  - Migration Docs: `docs/database_erd/DATABASE_MIGRATION.md`
  - Integration Notes: `docs/database_erd/INTEGRATION_NOTES_W06.md`
  - Reconciliation & Migration Report: `docs/database_erd/W06_DATABASE_RECONCILIATION_REPORT.md`
