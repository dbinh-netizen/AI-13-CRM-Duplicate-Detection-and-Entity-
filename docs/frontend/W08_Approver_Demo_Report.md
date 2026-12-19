# W08 Approver Demo Report (KAN-86)

- **Branch / PR:** `feature/KAN-86-w08-fe-correction-history` → `main` (`66cb290`)
- **Minh chứng đính kèm tại Jira `KAN-86`:** Video Demo + Ảnh chụp màn hình (Attachments).
- **Trạng thái nghiệm thu tích hợp:** **Partial / Blocked (W08 Backend Correction & History API chưa merge vào `main`)** — mọi cảnh quay ở chế độ Mock được dán nhãn rõ **Mock Minh họa**, không tính là nghiệm thu tích hợp Live.

## Kịch bản Demo đã thực hiện

1. **Live FastAPI — Xác thực & Trạng thái Partial/Blocked:**
   - Mở `Approver Queue` khi chưa có JWT → hệ thống gọi API thật và khóa màn hình `HTTP 401 Unauthorized` (không fallback sang Mock).
   - Gắn `APPROVER JWT` → tải `GET /api/review/proposals/pending`, hiển thị rõ banner **Trạng thái tích hợp W08 (Partial / Blocked)** do Backend chưa mở API Correction DB `0016`.
   - Thử gắn `DATA_STEWARD JWT` → xác nhận giao diện chặn tự phê duyệt.
2. **Correction Approval Queue & Before/After Visualization (Mock Minh họa W08):**
   - Chuyển thủ công sang **Mock Adapter** → hiển thị đủ 3 loại `SPLIT`, `UNLINK`, `CORRECTION` với bộ lọc, trạng thái `is_active = false`, `decision_reason`, `evidence_summary` và affected Canonical/Memberships.
   - Mở `COR-W08-SPLIT-001` → trình bày khung **Before / After Visualization** gắn nhãn **`PREVIEW — Chưa kích hoạt`**, ghi rõ Backend quyết định Canonical ID và Conflict Warnings (`MUST_NOT_MERGE`).
   - Thử gửi khi để trống `decision_reason` → UI chặn và báo bắt buộc; nhập lý do → hiện hộp thoại **Confirmation 2 bước** trước khi gửi.
3. **Stale Decision UI:**
   - Mở `COR-W08-FIX-003` (`STALE_REVIEW_REQUIRED`) → hiển thị đầy đủ cảnh báo **Evidence đã thay đổi** + **Membership/Mapping đã thay đổi**, radio **`APPROVE` bị vô hiệu hóa**, hiện thông báo yêu cầu tạo proposal mới/review lại và bấm **`Tải lại dữ liệu mới nhất`**.
4. **Canonical Membership History (9 cột & Bảo vệ PII):**
   - Chuyển sang tab **Canonical Identity** ở Live Mode (ghi nhận kết nối PR #27 `metadata_only=true` + trạng thái `Partial` chờ `/history`) và mở chi tiết ở Mock Mode → trình bày đủ **9 cột lịch sử Canonical Membership** (`Canonical ID`, `Source Key`, `Record Version`, `Valid From`, `Valid To`, `Decision Time`, `Decision Reason`, `Membership Status`, `Approval Reference`) không hiển thị raw PII.
