# W08 Canonical Membership History UI (KAN-86)

- **Branch:** `feature/KAN-86-w08-fe-correction-history` (base: `main` @ `66cb290`)
- **Source File:** `frontend/index.html` (`openCanonicalDetailModal`, `buildCanonicalMembershipHistoryRows`, `renderCanonicalHistoryTable`)
- **Trạng thái tích hợp:** **Ready (PR #27 Metadata) / Partial (W08 History Reason)**

## 1. Kết nối Live API PR #27 trên `main`
- Sửa lỗi truyền Bearer Token (`getApproverToken()`) và tham số truy vấn (`GET /api/canonical/entities?limit=200`).
- Nối trực tiếp endpoint chi tiết đã merge ở PR #27:
  - `GET /api/canonical/entities/{canonical_id}?include_historical=true`
  - Tự dò khả năng endpoint từ `/openapi.json` (`probeCanonicalCapabilities()`), phát hiện `hasDetail`, `hasLookup` (`/api/canonical/mappings`), `hasSourceLinks` (`/api/canonical/source-records/{source_record_id}/links`), không tự chuyển sang History W08.
- Giữ ranh giới phạm vi W08: **không** triển khai toàn bộ Lookup và Export UI của W09.

## 2. Bảng Canonical Membership History (9 trường theo Contract W08)
Bảng `#w08-canonical-history-table` trong Drawer chi tiết Canonical Entity hiển thị đầy đủ 9 cột khi Backend cung cấp và người dùng có quyền truy cập:

| Cột hiển thị | Nguồn dữ liệu từ Backend (`CanonicalEntityDetailResponse` / W08 History) |
|---|---|
| **Canonical ID** | `membership.canonical_entity_id` hoặc `detail.id` |
| **Source Key** | `source_system_code:source_key` (kèm cờ `STALE` nếu `has_stale_source_since_activation = true`) |
| **Record Version** | `pinned_version.version_number` (`v{N}`) |
| **Valid From** | `membership.valid_from` |
| **Valid To** | `membership.valid_to` hoặc Tạm giữ nếu HELD. Chỉ ghi đang hiệu lực với USABLE và is_active_link=true khi chưa có ngày kết thúc |
| **Decision Time** | Live dùng `decision.approved_at`. Thiếu giá trị hiển thị — |
| **Decision Reason** | Ẩn khi Live hoặc metadata_only, kể cả khi phản hồi có thêm ghi chú |
| **Membership Status** | `USABLE`, `HELD`, `SUPERSEDED`, `RETRACTED` |
| **Approval Reference** | `review_decision_id` kèm `approved_by` (nếu có) |

## 3. Giới hạn dữ liệu

Registry W07 chỉ hiển thị metadata. Không lấy thời điểm tạo membership làm thời điểm quyết định. Không suy ra quyền sử dụng từ valid_to rỗng. Migration 0016 đã có trên main 7e0f341. API lịch sử W08 và quyền đọc lý do chưa được tích hợp. Bảng chín cột hiện dựa trên chi tiết thực thể W07.
