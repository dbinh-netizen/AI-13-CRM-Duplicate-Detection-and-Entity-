# W07 Frontend Regression Checklist (KAN-80)

- **Ngày kiểm thử:** 2026-12-11 16:02:44 UTC
- **Kiểm tra cú pháp JS (`node --check`):** **PASS (`RC = 0`)**

| STT | Hạng mục kiểm thử | Tiêu chí đạt | Trạng thái | Ghi chú / Bằng chứng |
| :-: | :--- | :--- | :---: | :--- |
| 1 | `BUG-W05-01` Reconciliation | Dashboard & Candidate List khớp `GET /api/v1/source-records` (34) và `GET /api/candidates` (10) / `/summary` | **PASS** | Cùng snapshot Live API, không hardcode |
| 2 | `BUG-W05-03` Live/Mock Isolation | Chỉ hiện 1 badge nguồn; API lỗi/401/403 không tự chuyển Mock | **PASS** | Đã xác minh ở Dashboard, Approver Queue & Canonical Identity |
| 3 | `BUG-02` Evidence Mapping | Hiện đủ `similarity_score`, `POSITIVE (+)`, `NEGATIVE • CONFLICT`, `BLOCKS_SAME_ENTITY` | **PASS** | Dữ liệu lấy trực tiếp từ `evidence` & `matching_evidence` |
| 4 | Contract `NAME_MISSING` | Thiếu `legal_name` hiển thị `NAME_MISSING (NEUTRAL)`, không tạo bằng chứng khớp tên | **PASS** | Tuân thủ Contract `BUG-01` |
| 5 | Approver Queue — Auth 401/403 | Không JWT → `401`; Steward adjudicate → `403` | **PASS** | Báo lỗi rõ, không báo thành công giả |
| 6 | Approver Queue — Pending & Adjudicate | Đọc `/api/review/proposals/pending` (`HTTP 200`), kiểm tra `Invalid State` (`HTTP 409`) | **PASS** | Có đủ Proposal Detail, Evidence Detail, Stale/Conflict |
| 7 | Kết nối Steward Review ↔ Approver | Mở `/duplicate_review.html` truyền `id`, `source_a`, `source_b`, `return_to=approver` | **PASS** | Đã gỡ chặn W05 (`KAN-53`) |
| 8 | Canonical Identity UI & Governance | Kết nối `GET /api/canonical/entities` (`HTTP 200`), phân biệt 5 trạng thái, không tự sinh ID/Active | **PASS** | Blocker Detail & Lookup API đã ghi rõ trên UI và tài liệu |
