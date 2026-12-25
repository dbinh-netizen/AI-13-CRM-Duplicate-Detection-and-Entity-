# KAN-86 — Đối chiếu API với main 7e0f341

Migration 0016 và lớp lưu trữ thay đổi đã được tích hợp qua PR #29. Giao diện chưa có đường ghi Correction W08.

| Chức năng | Giao diện gọi | Trạng thái |
|---|---|---|
| Hàng đợi W06 | GET `/api/review/proposals/pending?page=1&limit=50` | Live, trang đầu |
| Quyết định W06 | POST `/api/review/tasks/{task_id}/adjudicate` | Live, cần Approver độc lập |
| Registry W07 | GET `/api/canonical/entities?limit=200` | Live, metadata |
| Chi tiết Registry | GET `/api/canonical/entities/{canonical_id}?include_historical=true` | Live, dùng memberships và review_decisions |
| Correction W08 | Chưa có adapter đọc và ghi tương thích | Khóa ghi Live, Mock chỉ minh họa |
| History W08 | Chưa tích hợp endpoint riêng | Ẩn lý do khi Live |

## Hợp đồng W06

Gửi task_id, action, adjudication_notes, rejection_reason khi từ chối, expected_proposal_id và phiên bản ứng viên cùng fingerprint khi có. So khớp task_id, task_code, action_taken, status, decision_type, proposed_by, approved_by, adjudicated_at và hai cờ kích hoạt bằng false. APPROVE/APPROVED và REJECT/REJECTED cần decision_id. DEFER/DEFERRED và REQUEST_MORE_EVIDENCE/ESCALATED trả ID null.

## Cần phối hợp Backend

Việt và BA cần thống nhất API Correction, bằng chứng đã duyệt, membership, phiên bản nguồn, đích, thời điểm hiệu lực, quyền đọc lý do và xử lý dữ liệu cũ. Kiểm chứng theo ràng buộc của PR #29 trước khi mở Live. Không thay thế bằng thao tác split hoặc unlink trực tiếp. Không mở rộng Lookup hoặc Export.
