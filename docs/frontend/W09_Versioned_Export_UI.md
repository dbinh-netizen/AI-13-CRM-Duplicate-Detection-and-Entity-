# W09 Versioned Crosswalk Export UI (KAN-94)

- **Branch:** `feature/KAN-94-w09-fe-lookup-crosswalk-export` (base: `main` @ `f0859fe`)
- **Source File:** `frontend/index.html` (`#w09-export-section`, `loadW09ExportManifests`, `requestW09CrosswalkExport`, `renderW09ExportManifests`, `downloadW09ExportCsv`)
- **Trạng thái tích hợp Backend:** **Blocked (Fail-Closed trên `main` @ `f0859fe`)** — `POST /api/canonical/export`, `GET /api/canonical/downloads`, `GET /api/canonical/download/*` và `GET /api/export/crosswalk.csv` đều đang trả `HTTP 403 EXPORT_GOVERNANCE_UNAVAILABLE` chờ Backend W09 triển khai Export Governance & Audience Scope.

## 1. Giao diện yêu cầu & tải Approved Crosswalk CSV
- Cho phép chọn `entity_pool` (`ALL`, `ACCOUNT`, `CONTACT`) và `permitted_audience` (`INTERNAL_SALES`, `GOVERNANCE_AUDIT`, `BI_ANALYTICS`), gửi `POST /api/canonical/export` kèm cờ `approved_only: true`, `exclude_held_and_stale: true` và Bearer JWT hiện tại.
- Tải danh sách manifest qua `GET /api/canonical/downloads` và tải file CSV qua `download_url` do Backend cấp (truyền kèm `Authorization: Bearer <JWT>`).
- **Tuyệt đối không thực hiện CRM Writeback** (chỉ đọc và tải xuống file CSV được Backend phê duyệt).

## 2. Export Manifest (7 nhóm trường theo Contract W09) & Cảnh báo Superseded
Hàm `renderW09ExportManifests()` hiển thị đầy đủ các trường manifest từ Backend:
1. **Export ID** (`export_id`)
2. **Creation Time** (`creation_time`) & **Extraction Time** (`extraction_time`)
3. **Mapping Versions** (`mapping_versions`)
4. **Permitted Audience** (`permitted_audience`)
5. **Source Coverage** (`source_coverage`)
6. **Unresolved Count** trong phạm vi được phép (`unresolved_count`, hiển thị `Ẩn / ngoài phạm vi` nếu Backend ẩn)
7. **Export Status** (`export_status`) & **Superseded Status** (`is_superseded`, `superseded_status`, `superseded_reason`)

Khi phát hiện bất kỳ gói export nào có `is_superseded = true` hoặc `export_status === "SUPERSEDED"`, UI bật banner cảnh báo viền đỏ **`#w09-export-superseded-warning`** thông báo gói export đã hết hiệu lực do Correction hoặc thay đổi mapping và không dùng cho hệ thống đích.

## 3. Ràng buộc an toàn dữ liệu & Fail-Closed
- **Khóa hoàn toàn ở chế độ Mock (`#w09-export-mock-lock`):** Nút yêu cầu Export và tải Manifest bị vô hiệu hóa (`disabled`) khi chuyển sang Mock — **không tự tạo dữ liệu export từ Mock** và không tự tổng hợp mapping chưa phê duyệt / `HELD` / `STALE`.
- **Fail-Closed trên Live API:** Khi gọi vào Backend `f0859fe`, `HTTP 403 EXPORT_GOVERNANCE_UNAVAILABLE` (cũng như `401`, `404`, `409`, lỗi mạng) được hiển thị nguyên văn, không tự fallback sang Mock.
