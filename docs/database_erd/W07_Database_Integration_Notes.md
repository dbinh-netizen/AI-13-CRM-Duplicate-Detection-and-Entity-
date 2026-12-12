# W07 DATABASE INTEGRATION NOTES
## SongNhat CRM – Canonical Entity Registry & Baseline Verification

**Phiên bản Schema chính thức:** Alembic Revision **`0014 (head)`**
**Nhánh phát triển:** `feat/w07-db-canonical-entity-registry`
**Ngày cập nhật:** 10/12/2026

---

## 1. Thống nhất phiên bản Migration & Môi trường (`BLK-PM-02`)

Chuỗi migration chuẩn từ đầu đến hiện tại gồm **14 revisions** (`<base>` $\rightarrow$ `0014 (head)`), giữ nguyên **37 bảng** (33 bảng nghiệp vụ + 3 bảng `legacy_*` + `alembic_version`), **6 SQL Immutability Triggers**, và **2 temporal membership triggers** trên SQLite:
- `0001` $\rightarrow$ `0010`: Kiến trúc 33 bảng nền tảng, dữ liệu seed RBAC/Policy, Contract alignment & 5 SQL triggers.
- `0011`: Mở rộng provenance trên `candidate_pair_evidence`.
- `0012`: Hoàn thiện các cột/trạng thái RFP & Walkthrough W06 (`DEFERRED`, `HELD`/`SUPERSEDED`, `source_record_version_id`, `competing_values`, `export_jobs` supersession).
- `0013`: Trigger bất biến `trg_source_record_versions_immutable_raw` bảo vệ `source_record_versions.raw_payload`.
- **`0014` (Mới ở W07 – Constraints downgrade to `0013`; shared `btree_gist` extension is retained):**
  1. Bổ sung Partial Unique Index **`uq_active_canonical_membership`** trên `canonical_memberships(source_record_id)` `WHERE status = 'USABLE' AND valid_to IS NULL` (hỗ trợ cả SQLite 3.8+ và PostgreSQL 15+).
  2. Bổ sung Check Constraint **`chk_canonical_no_self_redirect`** trên `canonical_entities` (`redirect_to_canonical_id IS NULL OR redirect_to_canonical_id <> id`).
  3. Enforces non-overlapping half-open `USABLE` intervals through two SQLite triggers or PostgreSQL exclusion constraint `excl_canonical_membership_no_overlap`; preflight refuses existing self-redirects or overlapping intervals without repairing rows. PostgreSQL verification after the Part 1 remediation remains a Part 2 gate.

**Lệnh đồng bộ DB cho DevOps / Backend / AI / QA:**
```bash
python -m alembic upgrade head
python -m alembic current   # Kỳ vọng: 0014 (head)
python -m alembic check     # Kỳ vọng: No new upgrade operations detected.
```

---

## 2. Hướng dẫn tích hợp cho Backend (`CanonicalActivationService`)

1. **Điều kiện bắt buộc trước khi kích hoạt Canonical (`activate_from_decision`):**
   - `ReviewDecision.status == 'APPROVED'` và `proposed_by != approved_by` (Dual Control).
   - Phiên bản `source_record_version_id` của bản ghi nguồn phải còn là bản `is_current = True` khớp với `approved_snapshot` trong `AuditEvent` (`DECISION_APPROVED`); nếu bản ghi nguồn đã cập nhật phiên bản mới (stale evidence) $\rightarrow$ **chặn kích hoạt**.
   - **Guard mới W07 (`_enforce_no_merge_blockers`):** Chặn kích hoạt `DUPLICATE`/`MERGE` nếu tồn tại:
     - `PairDecisionConstraint(constraint_type='MUST_NOT_MERGE', is_active=True)` giữa bất kỳ cặp nào trong tập hợp gộp.
     - `CandidatePair.same_entity_blocked == True` hoặc `CandidatePairEvidence.blocks_same_entity == True`.
2. **Tính nguyên tử & Rollback kỹ thuật:**
   - Toàn bộ quá trình tạo `CanonicalEntity`, cập nhật `CanonicalMembership` (`SUPERSEDED` bản cũ $\rightarrow$ `USABLE` bản mới) và ghi `AuditEvent` được bọc trong `session.begin_nested()` (Savepoint).
   - Nếu có bất kỳ lỗi nào xảy ra giữa chừng (ví dụ vi phạm ràng buộc, lỗi audit, lỗi DB), toàn bộ savepoint tự động rollback $\rightarrow$ **0 bản ghi mồ côi**.
3. **Truy xuất lịch sử liên kết & quyết định:**
   - Truy vấn tất cả bản ghi `CanonicalMembership` theo `source_record_id` sắp theo `valid_from ASC` để xem đầy đủ lịch sử `USABLE` / `SUPERSEDED` / `RETRACTED`, liên kết tới `source_record_version_id` và `review_decision_id`.

---

## 3. Khắc phục lỗi môi trường test trên Windows (`tests/conftest.py`)

- **Lỗi phát hiện:** Trên Windows, `sa.URL.create("sqlite", database="C:/...")` mã hóa dấu `:` thành `%3A`, khiến `configparser.BasicInterpolation` của Alembic báo `ValueError: invalid interpolation syntax` trên 155 bài test khi chạy local Windows.
- **Cách khắc phục:** Escape `%` $\rightarrow$ `%%` khi truyền `sqlalchemy.url` vào `alembic.config.Config.set_main_option()` trong `tests/conftest.py` (tương thích 100% cả Windows và Linux CI).
