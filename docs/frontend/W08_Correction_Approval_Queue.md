# W08 Correction Approval Queue (KAN-86)

- **Jira Ticket:** `KAN-86` (`[W08][FE] Correction Approval Queue, Canonical History & Reversible Resolution Visualization`)
- **Branch:** `feature/KAN-86-w08-fe-correction-history` (base: `main` @ `66cb290`)
- **Source File:** `frontend/index.html`
- **Baseline tích hợp** — main `7e0f341` đã có migration 0016 và persistence. Live chỉ ghi nhận đề xuất W06. Correction W08 đang chờ API và hợp đồng dữ liệu.

## 1. Mở rộng Approver Queue hỗ trợ 3 loại Proposal W08
- Mở rộng màn hình `Approver Queue` thành **Correction & Approver Queue (W08)**, giữ nguyên kiến trúc hiện tại, không thay đổi chồng lấn code với phần Steward Review (`frontend/duplicate_review.html`).
- Bộ lọc và nhãn phân loại hỗ trợ đầy đủ:
  - **`SPLIT`** — Tách cụm Canonical Entity.
  - **`UNLINK`** — Gỡ liên kết Source Record khỏi Canonical Entity.
  - **`CORRECTION`** — Hiệu chỉnh / điều chuyển Canonical Membership (hỗ trợ chuẩn hóa cả `SUPERSEDE`, `HOLD`).
  - Duy trì tương thích ngược với các loại W06 (`DUPLICATE`, `RELATED`, `DISTINCT`, `INSUFFICIENT_EVIDENCE`).
- Thông tin hiển thị trên từng thẻ đề xuất:
  - `proposal_status` (kèm cờ `is_active = false`), trạng thái Stale (`Stale Evidence`, `Stale Membership`), `Conflict Warning`.
  - `decision_reason` (`decision_rationale`), `evidence_summary`.
  - Danh sách **Canonical Entities** và **Source Memberships** bị ảnh hưởng (`source_system:source_key`, `record_version`, `action/status`).

## 2. Trực quan hóa Before / After (`#w08-before-after-panel`)
- **Cột BEFORE:** Hiển thị Canonical Entity hiện tại, trạng thái và toàn bộ Source Memberships bị ảnh hưởng.
- **Cột AFTER (Preview):** Hiển thị dự kiến phân bổ thực thể giữ lại / thực thể đích, dự kiến lưu ràng buộc `MUST_NOT_MERGE` (nếu có) và danh sách **Conflict Warnings**.
- **Phân biệt rõ Preview vs Activation:**
  - Gắn nhãn tường minh **`PREVIEW — Chưa kích hoạt (is_active = false)`**.
  - Khẳng định việc giữ lại hay cấp mới Canonical ID do **Backend xác định theo Business Rules**; Frontend không tự sinh Canonical ID và không tự thay đổi active membership.

## 3. Luồng Approval / Rejection & Governance
- Mở khung xác nhận để xem lại đề xuất, hành động và lý do. Sửa nội dung, thay đổi hành động hoặc tải lại danh sách sẽ làm mất hiệu lực xác nhận. Mỗi lần xác nhận chỉ được gửi một lần.
- REJECT cần lý do từ chối riêng. DEFER và các hành động W08 minh họa khác cần ghi chú. Nội dung từ ô từ chối bị ẩn không được dùng thay lý do hiện tại.
- Live cần phiên có sub, thời hạn còn hiệu lực, vai trò APPROVER và cờ can_current_user_approve từ API. Khóa khi trùng Maker theo ID hoặc username. Backend quyết định quyền cuối cùng. ADMINISTRATOR đơn lẻ không có quyền duyệt.
- Chỉ các đề xuất W06 thuộc DUPLICATE, DISTINCT, RELATED, INSUFFICIENT_EVIDENCE được gửi tới adjudicate. SPLIT, UNLINK, CORRECTION, SUPERSEDE và HOLD chỉ xem trước. Phát hiện đường dẫn trong OpenAPI chưa đủ để mở quyền ghi.
- Với HTTP lỗi hoặc phản hồi không khớp, giữ hộp thoại và không thêm lịch sử thành công. Nếu kết quả chưa rõ, tải lại hàng đợi và đối chiếu Backend trước khi thử lại.

## 4. Stale Decision UI (`#w08-stale-warning-box`)
- Phân biệt rõ 2 nhóm cảnh báo:
  1. **Evidence đã thay đổi** (`is_evidence_stale`).
  2. **Membership / Mapping đã thay đổi** (`is_membership_stale`).
- Tự động **vô hiệu hóa (`disabled`)** lựa chọn `APPROVE` khi có bất kỳ cờ Stale nào.
- Hiển thị thông báo yêu cầu **tạo proposal mới hoặc review lại theo contract**.
- Cung cấp nút **`Tải lại dữ liệu mới nhất`** (`reloadActiveApproverProposal()`) gọi lại API trực tiếp để cập nhật trạng thái mới nhất.
