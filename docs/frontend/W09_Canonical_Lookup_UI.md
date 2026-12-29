# W09 Canonical Identity Lookup UI (KAN-94)

- **Jira Ticket:** `KAN-94` (`[W09][FE] Canonical Identity Lookup, Temporal Crosswalk Visualization & Versioned Export UI`)
- **Branch:** `feature/KAN-94-w09-fe-lookup-crosswalk-export` (base: `main` @ `f0859fe`, sau PR #30 `9ad86b6`, PR #29, #31, #32)
- **Source File:** `frontend/index.html` (`#w09-lookup-box`, `runCanonicalLookup`, `classifyMembershipUsability`, `renderW09RedirectRetirementBanner`, `renderW09ProvenancePanel`)
- **Trạng thái tích hợp Live API:** **Ready** trên `main` (`f0859fe`) với cụm endpoint Canonical Registry (`metadata_only = true`).

## 1. Phạm vi tra cứu & Endpoint Live thực tế
- **Tra cứu theo Canonical ID (UUID) hoặc Canonical Code:**
  - Nếu đầu vào là UUID hợp lệ: gọi `GET /api/canonical/entities/{canonical_id}`.
  - Nếu đầu vào là `canonical_code` (vd: `CAN-ACC-00000301`): gọi `GET /api/canonical/entities/by-code/{canonical_code}`.
  - Tự động gọi kèm `GET /api/canonical/entities/{canonical_id}/provenance?current_only=false` để hiển thị cấu trúc field provenance (`field_name`, `precedence_rule`, `source_system_code:source_key`, `version_number`, `provenance_type`, `review_decision_id`) mà không lộ giá trị nhạy cảm (`field_value_redacted = true`).
- **Tra cứu theo bộ khóa nguồn (Source System + Entity Type + Source Key) hoặc Source Record UUID:**
  - Gọi `GET /api/canonical/mappings?source_system_code=...&entity_type=...&source_key=...&include_historical=true|false` (hoặc `?source_record_id=...`).
  - Kiểm tra hợp lệ đầu vào ngay trên UI (yêu cầu đủ 3 trường tuple khi không nhập UUID) trước khi gọi API để khớp rule `422` của Backend.

## 2. Phân biệt trạng thái hiệu lực & Bảo vệ Identity hiện tại
Hàm `classifyMembershipUsability()` phân tách rõ các trạng thái từ Backend:
- **Identity đang hiệu lực (`ACTIVE_USABLE`):** Chỉ khi `status === "USABLE"`, `is_active_link === true`, `valid_to === null`, `has_stale_source_since_activation === false`, và Canonical Entity ở trạng thái `ACTIVE`.
- **Không coi là identity hiện tại:** Mọi liên kết thuộc **`UNRESOLVED` / `UNMAPPED`**, **`HELD`**, **`STALE`** (`has_stale_source_since_activation = true`), **`SUPERSEDED`**, **`RETRACTED`**, hoặc thuộc thực thể đã **`RETIRED` / `MERGED` / `SPLIT` / `ARCHIVED`** đều hiển thị cảnh báo rõ ràng (*Không có identity hiện tại khả dụng*) và tách xuống khu vực lịch sử.

## 3. Redirect / Retirement & Bảo mật hiển thị
- Hiển thị khung **`#w09-redirect-retirement-banner`** khi Backend trả về `redirect_info.has_redirect = true`, `retired_at`, `retirement_reason` hoặc trạng thái `RETIRED`/`MERGED`/`SPLIT` (thể hiện rõ `auto_followed = false`, `target_canonical_code`, `target_status`, `target_accessible`, `anomaly`).
- Xử lý đầy đủ `loading`, `empty`, `401`, `403`, `404`, `409`, `422` và lỗi kết nối qua `renderW09HttpErrorBox()` — **không tự fallback sang Mock**, không hiển thị dữ liệu ngoài phạm vi quyền.
