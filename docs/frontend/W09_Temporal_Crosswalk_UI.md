# W09 Temporal Crosswalk Visualization UI (KAN-94)

- **Branch:** `feature/KAN-94-w09-fe-lookup-crosswalk-export` (base: `main` @ `f0859fe`)
- **Source File:** `frontend/index.html` (`#w09-crosswalk-section`, `buildW09CrosswalkRowsFromLinks`, `renderW09TemporalCrosswalk`, `renderW09CrosswalkTable`, `applyW09CrosswalkAsOf`)
- **Trạng thái tích hợp:** **Ready (Current & Historical SCD2)** / **Partial (Server-side `as_of` query parameter)**.

## 1. Tách biệt Current Usable Crosswalk và Historical / Non-Usable Mappings
Màn hình Temporal Crosswalk chia thành 2 bảng độc lập:
1. **`#w09-crosswalk-current-table` (Current Usable Crosswalk):** Chỉ hiển thị các dòng `USABLE`, `is_active_link = true`, `valid_to = null`, không `HELD` và không `STALE`.
2. **`#w09-crosswalk-history-table` (Historical & Non-Usable Mappings):** Hiển thị toàn bộ các dòng `SUPERSEDED`, `RETRACTED`, `HELD`, `STALE`, hoặc thực thể đã đóng (`RETIRED`/`SPLIT`/`MERGED`) kèm lý do không được dùng làm identity hiện tại.

## 2. Truy xuất nguồn gốc & Thông tin trên từng dòng Crosswalk
Mỗi dòng đối chiếu **Source Record -> Canonical Entity** hiển thị đầy đủ 7 cột:
- **Source Record (System:Key & ID):** `source_system_code:source_key`, `entity_type`, và `source_record_id`.
- **Source Version (Traceability):** `pinned_version.version_number` (`v{N}`), cảnh báo nếu khác `latest_version.version_number`, và `pinned_source_record_version_id`.
- **Canonical Entity:** `canonical_code` và `canonical_entity_id`.
- **Mapping Version:** `mapping_version` (hoặc định danh phiên bản membership ổn định `M-{membership_id[:8]}`).
- **Valid From -> Valid To:** Khoảng hiệu lực nửa mở `[valid_from, valid_to)`.
- **Trạng thái:** Badge trạng thái (`USABLE`, `HELD`, `SUPERSEDED`, `RETRACTED`, `STALE`) + giải thích nếu bị loại khỏi Current Crosswalk.
- **Approval Reference:** `review_decision_id`.

## 3. Tra cứu theo thời điểm (`as_of`) & Ghi nhận Partial
- UI tự dò `/openapi.json` để kiểm tra `GET /api/canonical/mappings` đã mở tham số `as_of` phía server hay chưa (`canonicalCapabilities.hasAsOfParam`).
- Trên baseline `f0859fe`, Backend chưa mở query param `as_of`; UI gắn nhãn **`Partial (W09)`** và cho phép lọc theo khoảng `[valid_from, valid_to)` trên lịch sử SCD2 đã tải từ Backend (loại trừ `HELD`, `RETRACTED`, `STALE` theo Annex C).
