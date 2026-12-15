# W07 Frontend Regression Checklist (KAN-80)

- **Bằng chứng lịch sử:** 2026-12-11 16:02:44 UTC (bảng cũ bên dưới; không dùng làm bằng chứng cho Part 1B).
- **Part 1B retest:** 2026-12-15, trên nhánh tích hợp PR #26, ứng dụng loopback và SQLite cô lập.
- **Kiểm tra cú pháp Part 1B:** Chrome V8 parse **4 inline scripts** trong `frontend/index.html` và `frontend/duplicate_review.html`; tất cả PASS. Node.js/npm không có trong PATH hoặc các vị trí cài đặt đã kiểm tra.

## Part 1B — Kết quả retest

| Hạng mục | Kết quả mới | Bằng chứng / giới hạn |
| :--- | :---: | :--- |
| Dashboard Steward Review button | **PASS** | Mở đúng candidate UUID và `source_a`/`source_b`; URL có `mode=live`, `return_to=approver`. |
| Live review detail & evidence | **PASS** | Detail API trả `DATABASE`; bearer cần thiết. Positive, negative và neutral evidence được hiển thị. |
| CONTACT / `NAME_MISSING` | **PASS** | CONTACT giữ đúng pool; thiếu tên được hiển thị là neutral, không tự điền. |
| `BLOCKS_SAME_ENTITY` | **PASS** | Cờ backend hiển thị; lựa chọn `same` bị vô hiệu hóa. |
| Existing PAIR-002 | **PASS — explicit mock** | Demo vẫn giữ `RELATED_BUT_DISTINCT`, hiển thị tax branch/entity-type conflict và không gợi ý gộp. |
| Mismatch / API load failure | **PASS** | ID và source keys không khớp sẽ đóng detail; lỗi mạng tạo hàng đợi live rỗng, không fallback mock. |
| Explicit demo | **PASS** | Chỉ `mode=mock` hiển thị demo và nêu rõ không gửi backend. |
| Maker proposal → Approver Queue | **PASS — handoff only** | Một RELATED proposal được backend chấp nhận; khi quay lại `?screen=approver`, queue hiển thị 1 mục. Không adjudicate trong browser run. |
| Canonical list | **PASS — empty response** | Runtime `GET /api/canonical/entities` trả `200`, `total=0`; không tạo canonical fixture. |
| Canonical Detail / Lookup | **PENDING — backend dependency** | Cả hai route không có trong runtime OpenAPI; không thể xác minh detail, lookup, source mapping hoặc canonical provenance. |
| Live source snapshot reconciliation (34/10/54) | **PENDING** | Các số trong bảng lịch sử chưa được tái xác nhận trên database cô lập của Part 1B. |
| Full SQLite regression | **PASS** | `346 passed, 254 warnings in 359.08s`; isolated `TEMP`/`TMP` and `--basetemp`, with `-p no:cacheprovider`. |
| Previous ingestion failures | **PASS** | Both named tests passed on the verified main baseline and integration with the same controlled temp settings. |
| PostgreSQL runtime | **PENDING — unavailable locally** | No `docker`, `psql`, `postgres`, or `pg_ctl` command/service was present; loopback port 5432 was closed. |

Browser runtime ghi nhận không có JavaScript console exception. Bằng chứng Part 1B kiểm tra luồng ứng dụng thật với API và test fixtures cục bộ; các test fixture không tạo canonical entities.

The sandboxed pytest process could not enumerate its own Windows `--basetemp` directory. Running the same existing suite with elevated local process access and an isolated temp root resolved that environment failure; no tests or path policies were changed.

## Historical checklist (2026-12-11)

Các trạng thái bên dưới là kết quả lịch sử của lần kiểm tra 2026-12-11, không phải retest Part 1B.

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
