# W08 Correction Approval Queue (KAN-86)

- **Jira Ticket:** `KAN-86` (`[W08][FE] Correction Approval Queue, Canonical History & Reversible Resolution Visualization`)
- **Branch:** `feature/KAN-86-w08-fe-correction-history` (base: `main` @ `66cb290`)
- **Source File:** `frontend/index.html`
- **Trạng thái tích hợp Backend W08:** **Partial / Blocked** *(đã tích hợp Live với W06 Approval API & W07 Canonical Registry PR #27; endpoint hàng đợi Correction chuyên biệt gắn khóa `expected_active_membership_id` từ migration `0016` chưa merge lên `main`)*.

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
- **Confirmation 2 bước (`#adj-confirm-box`):** Bấm `Xác nhận Quyết định Approver` mở khung tổng hợp xác nhận (mã đề xuất, quyết định, Canonical ảnh hưởng, lý do) trước khi bấm `Xác nhận gửi Backend`.
- **Bắt buộc `decision_reason`:** Kiểm tra bắt buộc lý do theo Contract W08 (và `rejection_reason` khi `REJECT`, lý do khi `DEFER`) trước khi cho phép mở khung xác nhận.
- **Chặn Data Steward tự phê duyệt trên UI (`getApproverAuthContext`):** Giải mã JWT hiện tại; nếu thiếu role `APPROVER` (chỉ có `DATA_STEWARD`) hoặc trùng người đề xuất (`Maker == Checker`), giao diện hiện khung cảnh báo `#w08-rbac-lock-box` và vô hiệu hóa toàn bộ nút chọn hành động + nút gửi.
- **Không hiển thị thành công giả khi Backend lỗi:** Khi `POST /api/review/tasks/{task_id}/adjudicate` trả lỗi (ví dụ `401`, `403`, `409`, `422`), Modal giữ nguyên trạng thái mở, tự cuộn tới khung lỗi đỏ `#approver-modal-feedback` hiển thị nguyên văn HTTP status + thông điệp từ Backend.

## 4. Stale Decision UI (`#w08-stale-warning-box`)
- Phân biệt rõ 2 nhóm cảnh báo:
  1. **Evidence đã thay đổi** (`is_evidence_stale`).
  2. **Membership / Mapping đã thay đổi** (`is_membership_stale`).
- Tự động **vô hiệu hóa (`disabled`)** lựa chọn `APPROVE` khi có bất kỳ cờ Stale nào.
- Hiển thị thông báo yêu cầu **tạo proposal mới hoặc review lại theo contract**.
- Cung cấp nút **`Tải lại dữ liệu mới nhất`** (`reloadActiveApproverProposal()`) gọi lại API trực tiếp để cập nhật trạng thái mới nhất.
