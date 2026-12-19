# W08 Canonical Membership History UI (KAN-86)

- **Branch:** `feature/KAN-86-w08-fe-correction-history` (base: `main` @ `66cb290`)
- **Source File:** `frontend/index.html` (`openCanonicalDetailModal`, `buildCanonicalMembershipHistoryRows`, `renderCanonicalHistoryTable`)
- **Trạng thái tích hợp:** **Ready (PR #27 Metadata) / Partial (W08 History Reason)**

## 1. Kết nối Live API PR #27 trên `main`
- Sửa lỗi truyền Bearer Token (`getApproverToken()`) và tham số truy vấn (`GET /api/canonical/entities?limit=200`).
- Nối trực tiếp endpoint chi tiết đã merge ở PR #27:
  - `GET /api/canonical/entities/{canonical_id}?include_historical=true`
  - Tự dò khả năng endpoint từ `/openapi.json` (`probeCanonicalCapabilities()`), phát hiện `hasDetail`, `hasLookup` (`/api/canonical/mappings`), `hasSourceLinks` (`/api/canonical/source-records/{source_record_id}/links`), và `hasHistory` (`/api/canonical/entities/{id}/history`).
- Giữ ranh giới phạm vi W08: **không** triển khai toàn bộ Lookup và Export UI của W09.

## 2. Bảng Canonical Membership History (9 trường theo Contract W08)
Bảng `#w08-canonical-history-table` trong Drawer chi tiết Canonical Entity hiển thị đầy đủ 9 cột khi Backend cung cấp và người dùng có quyền truy cập:

| Cột hiển thị | Nguồn dữ liệu từ Backend (`CanonicalEntityDetailResponse` / W08 History) |
|---|---|
| **Canonical ID** | `membership.canonical_code` / `detail.canonical_code` |
| **Source Key** | `source_system_code:source_key` (kèm cờ `STALE` nếu `has_stale_source_since_activation = true`) |
| **Record Version** | `pinned_version.version_number` (`v{N}`) |
| **Valid From** | `membership.valid_from` |
| **Valid To** | `membership.valid_to` (`Đang hiệu lực (NULL)` khi còn hiệu lực) |
| **Decision Time** | `decision.approved_at` / `decision.proposed_at` / `membership.created_at` |
| **Decision Reason** | `membership.decision_reason` / `decision.decision_reason` *(hiển thị ghi chú `metadata_only` nếu Backend ẩn hoặc chưa mở W08 History API)* |
| **Membership Status** | `USABLE`, `HELD`, `SUPERSEDED`, `RETRACTED` |
| **Approval Reference** | `review_decision_id` kèm `approved_by` (nếu có) |

## 3. Tuân thủ chính sách bảo vệ dữ liệu nhạy cảm
- Chỉ render metadata được Backend cho phép (`metadata_only: true` từ `backend/api/canonical_schemas.py`).
- Tuyệt đối không hiển thị raw PII (`raw_payload`, `field_value`, `competing_values`, `evidence_snapshot` chưa redact) trên bảng lịch sử Canonical Membership.
- Hiển thị badge xác nhận `metadata_only (ẩn PII nhạy cảm)` cùng cảnh báo nhất quán (`consistency_warnings`) và thông tin chuyển hướng (`redirect_info`) khi có.
