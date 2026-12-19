# W08 Frontend ↔ Backend API Contract Mapping (KAN-86)

- **Baseline đối chiếu:** `main` @ `66cb290` (đã gồm PR #27 W07 Canonical Registry & PR #28 DB migration `0014–0015`).
- **Nhánh DB W08 tham chiếu:** `origin/feat/w08-db-temporal-reversal-persistence` (migration `0016`, `docs/database_erd/W08_Temporal_Reversal_Contract.md` — **chưa merge lên `main`**).

## 1. Bảng ánh xạ Endpoint & Trạng thái tích hợp

| Tính năng Frontend W08 | Endpoint / Method | Trạng thái trên `main` (`66cb290`) | Ghi chú tích hợp & Blocker |
|---|---|---|---|
| Hàng đợi đề xuất chờ duyệt | `GET /api/review/proposals/pending?page=1&limit=50` | **Ready (W06)** / **Partial (W08)** | Trả về đề xuất W06 thật kèm RBAC (`401`/`403`). Chưa trả payload W08 (`proposal_type=SPLIT/UNLINK/CORRECTION`, `before_state`, `after_preview`, `is_membership_stale`). |
| Gửi quyết định Approve / Reject / Defer / Request More Evidence | `POST /api/review/tasks/{task_id}/adjudicate` | **Ready (W06)** | FE gửi kèm `action`, `adjudication_notes`, `rejection_reason`, `expected_proposal_id`, `expected_candidate_version`. |
| Hàng đợi Correction Proposal W08 chuyên biệt | `GET /api/review/corrections/pending` *(đề xuất thống nhất với Việt)* | **Blocked (chưa merge)** | Chờ Backend W08 mở API đọc từ DB `0016` (`TemporalCorrectionCommand`, khóa lạc quan `expected_active_membership_id`). FE hiển thị banner `Partial / Blocked`, không tự fallback Mock. |
| Phê duyệt / Từ chối Correction W08 | `POST /api/review/corrections/{proposal_id}/adjudicate` *(đề xuất thống nhất với Việt)* | **Blocked (chưa merge)** | Chờ chốt payload `decision_reason`, `expected_active_membership_id`, `expected_source_record_version_id`. |
| Danh sách Canonical Entities | `GET /api/canonical/entities?limit=200` | **Ready (PR #27)** | Trả `metadata_only: true`, `CanonicalEntityListResponse`. |
| Chi tiết Canonical & Membership History | `GET /api/canonical/entities/{canonical_id}?include_historical=true` | **Ready (PR #27) / Partial (W08)** | Đã trả `memberships` (SCD2 `valid_from`, `valid_to`, `pinned_version`, `status`, `review_decision_id`) và `review_decisions`. Trường `decision_reason` chưa có trong `CanonicalDecisionRef` do `metadata_only`. |
| Lịch sử Canonical đầy đủ W08 | `GET /api/canonical/entities/{canonical_id}/history` *(tương ứng `query_entity_history` ở DB 0016)* | **Blocked (chưa merge)** | FE tự dò `/openapi.json`; khi Backend mở endpoint này kèm `decision_reason` theo quyền truy cập, bảng 9 cột tự map dữ liệu thật. |
| Liên kết theo bản ghi nguồn | `GET /api/canonical/source-records/{source_record_id}/links` | **Ready (PR #27)** | Đã có trên `main`, dùng cho kiểm chứng lịch sử SCD2 ở mức source record. |
| Tách cụm / Gỡ liên kết hiện hữu | `POST /api/review/clusters/{cluster_id}/split`, `POST /api/review/pairs/unlink` | **Ready (W05/W06)** | Endpoint thao tác trực tiếp của W05/W06, không dùng để bỏ qua luồng Maker-Checker W08. |

## 2. Thống nhất ranh giới với Backend (Việt) & Phạm vi W09
- **Không sửa đè source code chung:** Chỉ cập nhật `frontend/index.html`, giữ nguyên toàn bộ `frontend/duplicate_review.html` và các file Backend.
- **Không tự kích hoạt / sinh ID:** Frontend không tự chuyển `is_active = true` và không tự cấp Canonical ID ở bước Preview.
- **Không triển khai W09:** Giữ nguyên phạm vi W08, chưa mở rộng màn hình Lookup tổng thể và Export UI của W09.
- **Nguyên tắc nghiệm thu:** Chế độ Mock chỉ phục vụ minh họa UI và kiểm thử trực quan; **không** được coi là nghiệm thu tích hợp Live cho các endpoint đang ở trạng thái **Blocked**.
