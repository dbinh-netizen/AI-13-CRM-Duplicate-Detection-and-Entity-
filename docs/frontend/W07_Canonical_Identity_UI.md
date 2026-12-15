# W07 Canonical Identity UI Specification & Integration Status (KAN-80)

## Part 1B runtime follow-up (2026-12-15)

- **Implemented:** the Live list uses `GET /api/canonical/entities`; the Dashboard does not synthesize canonical IDs or treat `is_active=false` as active. Missing status is labeled `UNKNOWN`; unrecognized status text is preserved.
- **Runtime verified:** with a migrated, isolated SQLite database containing no canonical rows, the unauthenticated list request returned HTTP 200 and `{ "total": 0, "entities": [] }`. The UI rendered its empty state. The same local runtime confirmed that `limit` is supported; the list route does not expose `offset`.
- **Backend list contract:** query parameters are `entity_type`, `status` (default `ACTIVE`) and `limit` (default `50`). The route returns summary fields `id`, `canonical_code`, `entity_type`, `status`, `membership_count`, and `created_at`; it does not return `is_active`, membership rows, or provenance. The canonical table constraint allows `ACTIVE`, `MERGED`, `SPLIT`, `ARCHIVED`, and `RETIRED`.
- **Backend dependency:** runtime OpenAPI has no `GET /api/canonical/entities/{id}` and no `GET /api/canonical/lookup`. The detail/provenance drawer and lookup are not end-to-end integrated. Their UI remains transparent about the missing routes and does not show fabricated results.
- **Not verified in this run:** non-empty canonical rows, source mapping/provenance, and filters over live canonical records. No canonical runtime records were created for this check.

- **Ngày cập nhật:** 2026-12-11 16:02:44 UTC
- **File mã nguồn:** `frontend/index.html` (`#screen-canonical`, `#canonical-detail-modal`)

## 1. Trạng thái các thành phần giao diện

1. **Danh sách Canonical Entity (`#screen-canonical`):**
   - Kết nối trực tiếp `GET /api/canonical/entities?status=&limit=200` (kết quả thực tế hiện tại: `HTTP 200`, `total = 0`).
   - Hiển thị Canonical ID (`canonical_code` + UUID), `entity_type`, số lượng `source_records` liên kết và thời điểm tạo.
   - Bộ lọc theo từ khóa, nhóm thực thể (`ACCOUNT` / `CONTACT`) và các nhóm hiển thị: **`ACTIVE`**, **`PROPOSED`**, **`APPROVED`**, **`REJECTED`**, **`HELD / CONFLICT`**. Đây là nhóm trình bày của UI, không mở rộng enum trạng thái backend.
2. **Tuân thủ Governance & Nguyên tắc an toàn:**
   - Tuyệt đối **không tự sinh Canonical ID** và **không tự cấp quyền approval/activation** trên Frontend.
   - Không hiển thị nhãn `ACTIVE` khi Backend trả `is_active = false` (gắn `PROPOSED` hoặc `APPROVED (Chưa kích hoạt)` theo trạng thái approval hiện có). Status thiếu hiển thị `UNKNOWN`; giá trị không nhận biết được giữ nguyên, không ép thành `ACTIVE`. `GET /api/canonical/entities` hiện không trả `is_active` hoặc trạng thái approval; canonical list dựa trên trường `status` backend.
   - Hiển thị rõ banner cảnh báo **Conflict / Hold** nếu liên kết chưa đủ điều kiện.
3. **Drawer Chi tiết Source Mapping & Provenance (`#canonical-detail-modal`):**
   - Có giao diện dự kiến cho `source_system`, `source_key`, `record_version` và `provenance`. Chưa được runtime-verify hoặc nối được với backend vì endpoint Detail chưa có.
4. **Canonical Lookup:**
   - Có giao diện tra cứu theo Canonical ID/Code hoặc `Source System + Source Key`; tự dò `/openapi.json`. Runtime hiện không có `GET /api/canonical/lookup`, vì vậy không có kết quả lookup backend để hiển thị.

## 2. Ghi nhận Backend Blocker trên `main` hiện tại

- `GET /api/canonical/entities`: **Sẵn sàng** (`HTTP 200`, trả về bản tóm tắt).
- `GET /api/canonical/entities/{id}` (trả `source_records`, `record_version`, `provenance`): **CHƯA CÓ TRÊN MAIN (Blocker Backend W07)**.
- `GET /api/canonical/lookup` (tra cứu theo Canonical ID hoặc Source System + Source Key): **CHƯA CÓ TRÊN MAIN (Blocker Backend W07)**.
- Khi các endpoint trên chưa mở, giao diện hiển thị rõ thông báo Blocker thay vì tự bịa dữ liệu hoặc fallback sang Mock.
