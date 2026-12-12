# W07 DATABASE & API SNAPSHOT RECONCILIATION REPORT
## SongNhat CRM Duplicate Detection & Entity Resolution System

**Milestone:** `[W07][DB]` Đối soát Database/API trên cùng Snapshot & Conservation of Records  
**Phiên bản Schema:** Alembic Revision **`0014 (head)`**  
**Ngày đối soát:** 10/12/2026  

---

## 1. Đối soát Số lượng giữa Database và REST API trên cùng Snapshot

Được kiểm chứng tự động qua `tests/test_w07_canonical_entity_registry.py::test_w07_06_db_api_snapshot_reconciliation_and_raw_immutability` (FastAPI `TestClient` gắn trực tiếp vào cùng `Session` DB vừa khởi tạo từ migration `0014` với JWT xác thực hợp lệ):

| Thực thể đối soát | Bảng Database | Endpoint API đối chiếu | Số lượng DB | Số lượng API | Sai lệch | Trạng thái |
| :--- | :--- | :--- | :---: | :---: | :---: | :---: |
| **Source Records** | `source_records` | `GET /api/v1/source-records` (`total`) | 2 | 2 | 0 | **MATCH (100%)** |
| **Candidate Pairs** | `candidate_pairs` | `GET /api/candidates` (`total_candidates`) | 1 | 1 | 0 | **MATCH (100%)** |
| **Candidate Evidence** | `candidate_pair_evidence` | `GET /api/candidates` (`candidates[0].evidence`) | 2 | 2 | 0 | **MATCH (100%)** |
| **Review Tasks** | `review_tasks` | `GET /api/review/queue` (`total_count`) | 1 | 1 | 0 | **MATCH (100%)** |
| **Proposals & Decisions** | `audit_events` (`PROPOSE`) / `review_decisions` (`APPROVED`) | Persistence reload sau khi đóng Session & hủy Engine | 1 / 1 | 1 / 1 | 0 | **MATCH (100%)** |

---

## 2. Đối soát Toàn vẹn Dữ liệu Nguồn & Bất biến (Raw Immutability)

- **Trước và sau toàn bộ quy trình Review $\rightarrow$ Approval $\rightarrow$ Canonical Activation:**
  - `source_records.record_payload`: **0 byte thay đổi** (khớp 100% payload ban đầu).
  - `source_record_versions.raw_payload`: **0 byte thay đổi** (khớp 100% snapshot ban đầu).
- **Kiểm tra cưỡng chế tầng DB (SQL Triggers):**
  - Thử `UPDATE source_records SET record_payload = ...` $\rightarrow$ Bị chặn bởi `trg_source_records_immutable_raw` (`IntegrityError`).
  - Thử `UPDATE source_record_versions SET raw_payload = ...` $\rightarrow$ Bị chặn bởi `trg_source_record_versions_immutable_raw` (`IntegrityError`).
  - Thử `UPDATE`/`DELETE` trên `review_decisions` và `audit_events` $\rightarrow$ Bị chặn bởi 4 triggers bất biến (`IntegrityError`).

---

## 3. Đối soát Tính Nguyên tử & Rollback Kỹ thuật (Canonical Activation)

- Khi mô phỏng lỗi xảy ra giữa chừng trong transaction kích hoạt Canonical (`test_w07_05_atomic_transaction_and_technical_rollback`):
  - `canonical_entities` trước lỗi = `0` $\rightarrow$ sau rollback = **`0`** (0 bản ghi mồ côi).
  - `canonical_memberships` trước lỗi = `0` $\rightarrow$ sau rollback = **`0`** (0 liên kết mồ côi).
  - `audit_events` trước lỗi = không tăng thêm sau rollback.
- Khi kích hoạt hợp lệ (`test_w07_02`):
  - 2 `source_records` $\rightarrow$ 1 `canonical_entities` (`CAN-ACC-...`) + 2 `canonical_memberships` (`status = 'USABLE'`, `valid_to IS NULL`, gắn đúng `source_record_version_id` và `review_decision_id`).
  - Thử chèn thêm `CanonicalMembership` thứ 2 cùng `source_record_id` ở trạng thái `USABLE` $\rightarrow$ Bị chặn ngay bởi `uq_active_canonical_membership` (`IntegrityError`).
