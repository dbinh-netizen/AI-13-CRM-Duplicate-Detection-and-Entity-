# KAN-86 — Kịch bản bàn giao Approver

Dùng dữ liệu giả và tài khoản kiểm thử. Chưa đối chiếu video hoặc tệp đính kèm Jira. Bằng chứng tự động nằm trong W08_Frontend_Test_Report.md.

1. Mở hàng đợi Live không có JWT. Kiểm tra HTTP 401 và danh sách trống. Không chuyển sang Mock.
2. Dùng đề xuất W06 của Steward và tài khoản Approver khác. Kiểm tra xác nhận hai bước. Sửa ghi chú và xác nhận lại. So sánh quyết định với DB, kiểm tra không kích hoạt identity link.
3. Mở Mock thủ công, chọn SPLIT và xem Before/After, PREVIEW cùng cảnh báo MUST_NOT_MERGE. Thử chuyển từ REJECT sang APPROVE với ghi chú rỗng. Hệ thống phải chặn. Xem UNLINK và CORRECTION có dữ liệu cũ.
4. Mở chi tiết Registry W07 và kiểm tra chín cột. Kiểm tra HELD, thời gian thiếu và việc ẩn lý do.
5. Khi thử Correction ở Live, xác nhận không có POST tới endpoint W06. Migration 0016 đã tích hợp, API Correction và History W08 còn chờ.

Mock không ghi xuống DB. Demo này chưa xác nhận luồng W08 từ đầu đến cuối hoặc nghiệm thu Jira.
