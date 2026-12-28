# W09 Frontend <-> Backend API Contract Mapping (KAN-94)

- **Baseline đối chiếu:** `main` @ `f0859fe` (gồm PR #27, #28, #29 migration `0016`, #30 W08 FE `9ad86b6`, #31, #32).
- **Nhánh liên quan chưa merge tại thời điểm bàn giao:**
  - `origin/feat/backend-w08-reversible-resolution` (**PR #33**, CI `4/6`) — chứa W08 Correction API & Entity History API.
  - `origin/feat/w07-fe-steward-review-live-api` (Minh Nhật) — chỉ chỉnh sửa `frontend/duplicate_review.html`; PR W09 chỉ chỉnh sửa `frontend/index.html`, đảm bảo **không chồng lấn source code**.

## 1. Ma trận ánh xạ API & Trạng thái tích hợp

| Nhóm chức năng W09 / Retest W08 | Endpoint & Method | Trạng thái trên `main` (`f0859fe`) | Payload / Query & Xử lý lỗi FE |
|---|---|---|---|
| Danh sách Canonical Entities | `GET /api/canonical/entities?limit=200` | **Ready** | `Authorization: Bearer <JWT>`, `metadata_only=true`. Xử lý `401`, `403`, lỗi mạng. |
| Canonical Lookup theo UUID | `GET /api/canonical/entities/{canonical_id}` | **Ready** | Trả `CanonicalEntityDetailResponse` (kèm `redirect_info`, `retired_at`, `retirement_reason`, `memberships`). Xử lý `401`, `403`, `404`, `422`. |
| Canonical Lookup theo Code | `GET /api/canonical/entities/by-code/{canonical_code}` | **Ready** | Không `auto_follow` redirect; hiển thị banner Redirect/Retirement rõ ràng. |
| Field Provenance & Lineage | `GET /api/canonical/entities/{canonical_id}/provenance?current_only=false` | **Ready** | Trả `CanonicalProvenanceResponse` (`field_value_redacted=true`, `competing_values_redacted=true`). |
| Source-to-Canonical Lookup & Crosswalk | `GET /api/canonical/mappings?source_system_code=&entity_type=&source_key=&include_historical=true` | **Ready (Current/Historical)** / **Partial (`as_of`)** | Hỗ trợ `source_record_id` hoặc tuple 3 trường. Xử lý `401`, `403`, `404`, `409` (`MULTIPLE_ACTIVE_MEMBERSHIPS`), `422`. Tham số `as_of` phía server chưa có trên `main` (FE lọc tạm trên SCD2 history). |
| Link History theo Source Record | `GET /api/canonical/source-records/{source_record_id}/links` | **Ready** | Trả active link + SCD2 links + `has_stale_source_since_activation`. |
| W08 Approver Queue (W06 Live) | `GET /api/review/proposals/pending`, `POST /api/review/tasks/{task_id}/adjudicate` | **Ready (W06)** | Đã retest `14/14 PASSED` trên `f0859fe`. |
| W08 Correction Queue & History API | `GET /api/review/corrections/pending`, `POST /api/review/corrections/{proposal_id}/adjudicate`, `GET /api/canonical/entities/{canonical_id}/history` | **Blocked (chờ merge PR #33)** | Đang mở tại `origin/feat/backend-w08-reversible-resolution` (CI `4/6`). FE giữ cơ chế chặn post nhầm Correction sang W06 và hiển thị rõ trạng thái `Partial / Blocked`. |
| Versioned Crosswalk Export & Manifest | `POST /api/canonical/export`, `GET /api/canonical/downloads`, `GET /api/canonical/download/*` | **Blocked (Fail-Closed 403 trên `main`)** | Backend trả `HTTP 403 EXPORT_GOVERNANCE_UNAVAILABLE` chờ triển khai Export Governance W09. FE gọi API thật, hiển thị lỗi `403`, khóa Export ở chế độ Mock và không tính Mock là nghiệm thu tích hợp. |

## 2. Xác nhận phạm vi & An toàn
- Không có bất kỳ endpoint hay thao tác **CRM Writeback** nào trên Frontend.
- Chuyển đổi qua lại giữa **Live FastAPI** và **Mock Adapter** tự động xóa trắng kết quả Lookup, Crosswalk và Export trước đó (`resetW09TransientStateOnModeChange()`), loại bỏ nguy cơ trộn lẫn dữ liệu Live và Mock.
