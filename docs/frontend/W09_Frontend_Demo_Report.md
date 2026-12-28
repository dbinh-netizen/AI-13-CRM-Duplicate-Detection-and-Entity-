# W09 Frontend Demo Report (KAN-94)

- **Branch / Baseline:** `feature/KAN-94-w09-fe-lookup-crosswalk-export` trên `main` @ `f0859fe`
- **Minh chứng đính kèm tại Jira `KAN-94`:** Video Demo (~2 phút) + 5 Ảnh chụp màn hình (Attachments).
- **Trạng thái tích hợp (Minh bạch theo AC):**
  - **Ready:** Canonical Lookup (`/entities`, `/by-code`, `/mappings`, `/provenance`, `/links`) & W06 Approver Queue (`14/14` retest W08).
  - **Partial:** Lọc `as_of` trên Temporal Crosswalk đang chạy trên lịch sử SCD2 đã tải từ API do Backend chưa mở query param `as_of`.
  - **Blocked:** W08 Correction Live API (`PR #33` chưa merge) và Versioned Crosswalk Export Governance (`POST /api/canonical/export`, `GET /api/canonical/downloads` đang trả `403 EXPORT_GOVERNANCE_UNAVAILABLE`). Mock chỉ dùng minh họa UI, **không** dùng để nghiệm thu tích hợp Live và **bị khóa** đối với Export CSV.

## Kịch bản Demo đã thực hiện

1. **Live FastAPI — Bảo mật & Trạng thái W09 (`401` & `403 Fail-Closed`):**
   - Vào màn hình **Canonical Lookup, Temporal Crosswalk & Versioned Export (W09)** ở chế độ `Live FastAPI` khi chưa gắn JWT -> thử tra cứu `CAN-ACC-00000301` -> Backend thật trả `401 Unauthorized` (không fallback Mock).
   - Kéo xuống khu vực **Versioned Crosswalk Export** bấm `Yêu cầu Approved Crosswalk Export` và `Tải Export Manifests` -> Backend thật trả `403 EXPORT_GOVERNANCE_UNAVAILABLE` (fail-closed đúng thiết kế bảo mật).
2. **Live FastAPI — Đã gắn JWT Approver (`Canonical Lookup` & `404` / Validation):**
   - Sang `Approver Queue` gắn `APPROVER JWT` -> quay lại `Canonical Identity` xác nhận pill JWT hiển thị role `[APPROVER]` và banner nêu rõ trạng thái `Ready` (Lookup PR #27) vs `Partial/Blocked` (PR #33, `as_of`, Export 403).
   - Thử tra cứu bộ tuple thiếu trường -> UI báo cần đủ 3 trường (`Source System + Entity Type + Source Key`); thử tra cứu mã chưa có -> nhận `404` rõ ràng từ Backend thật.
3. **Mock Minh họa — Lookup, Temporal Crosswalk (`Current` vs `Historical/HELD`) & Khóa Export:**
   - Chuyển thủ công sang **Dữ liệu minh họa (Mock)** -> cho thấy khung **Chặn Export ở chế độ Mock** vô hiệu hóa hoàn toàn 2 nút Export/Manifest (cấm tự tạo CSV từ Mock).
   - Tra cứu `CAN-ACC-W07-001` -> bảng **Temporal Crosswalk Visualization** tách rạch ròi **Current Usable Crosswalk** (`USABLE`, `ACTIVE`) và **Historical / Non-Usable Mappings** (`SUPERSEDED` bị tách riêng); thử chọn mốc `as_of` rồi bấm `Hiện tại`.
   - Chuyển lại về **`Live FastAPI`** -> chứng minh toàn bộ dữ liệu Mock ở Lookup/Crosswalk bị xóa trắng ngay lập tức, không trộn lẫn Live và Mock.
4. **Minh chứng Kiểm thử Tự động (22/22 PASSED):**
   - Hiển thị kết quả chạy `pytest` đạt **14/14 W08 Retest + 8/8 W09 Browser Tests = 22/22 PASSED**.
