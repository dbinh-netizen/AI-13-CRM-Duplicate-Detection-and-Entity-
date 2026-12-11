# W07 Canonical Identity UI Specification & Integration Status (KAN-80)

- **Ngày cập nhật:** 2026-12-11 16:02:44 UTC
- **File mã nguồn:** `frontend/index.html` (`#screen-canonical`, `#canonical-detail-modal`)

## 1. Các thành phần giao diện đã hoàn thiện

1. **Danh sách Canonical Entity (`#screen-canonical`):**
   - Kết nối trực tiếp `GET /api/canonical/entities?status=&limit=200` (kết quả thực tế hiện tại: `HTTP 200`, `total = 0`).
   - Hiển thị Canonical ID (`canonical_code` + UUID), `entity_type`, số lượng `source_records` liên kết và thời điểm tạo.
   - Bộ lọc theo từ khóa, nhóm thực thể (`ACCOUNT` / `CONTACT`) và 5 trạng thái Contract: **`ACTIVE`**, **`PROPOSED`**, **`APPROVED`**, **`REJECTED`**, **`HELD / CONFLICT`**.
2. **Tuân thủ Governance & Nguyên tắc an toàn:**
   - Tuyệt đối **không tự sinh Canonical ID** và **không tự cấp quyền approval/activation** trên Frontend.
   - Không hiển thị nhãn `ACTIVE` khi Backend chưa xác nhận kích hoạt (`is_active = false` luôn gắn `PROPOSED` hoặc `APPROVED (Chưa kích hoạt)`).
   - Hiển thị rõ banner cảnh báo **Conflict / Hold** nếu liên kết chưa đủ điều kiện.
3. **Drawer Chi tiết Source Mapping & Provenance (`#canonical-detail-modal`):**
   - Dựng sẵn bảng liệt kê đầy đủ `source_system`, `source_key`, `record_version`, trạng thái liên kết (`USABLE` / `SUPERSEDED`, `CURRENT` / `HISTORICAL`) và `provenance` (`batch_id`, `source_file`, `source_row_anchor`) theo schema `w07-canonical-identity-1.0`.
4. **Canonical Lookup:**
   - Cho phép tra cứu theo Canonical ID/Code hoặc `Source System + Source Key`; tự dò `/openapi.json` để gọi `GET /api/canonical/lookup` ngay khi Backend sẵn sàng.

## 2. Ghi nhận Backend Blocker trên `main` hiện tại

- `GET /api/canonical/entities`: **Sẵn sàng** (`HTTP 200`, trả về bản tóm tắt).
- `GET /api/canonical/entities/{id}` (trả `source_records`, `record_version`, `provenance`): **CHƯA CÓ TRÊN MAIN (Blocker Backend W07)**.
- `GET /api/canonical/lookup` (tra cứu theo Canonical ID hoặc Source System + Source Key): **CHƯA CÓ TRÊN MAIN (Blocker Backend W07)**.
- Khi các endpoint trên chưa mở, giao diện hiển thị rõ thông báo Blocker thay vì tự bịa dữ liệu hoặc fallback sang Mock.
