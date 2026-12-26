# KAN-86 — Kết quả kiểm thử lại Part 1D

Kiểm thử bản sao main 7e0f341 kết hợp feature c020432 và bản sửa. File `tests/test_w08_frontend_browser.py` được viết bổ sung. Sáu ca tác giả báo cáo trước đây không có mã nguồn trong gói PR ban đầu.

## Cách chạy

Dùng Python 3.12 cùng phụ thuộc dự án, pytest và Playwright. Chỉ định CHROME_PATH tới Chromium hoặc dùng trình duyệt đã cài qua Playwright. Chạy từ thư mục gốc trong môi trường test với DATABASE_URL=sqlite:///:memory:.

    python -B -m pytest -q -p no:cacheprovider tests/test_w08_frontend_browser.py

## Kết quả bản sao

Chromium 131, Playwright 1.62.0, FastAPI và SQLite tạm ở 0016. 13 ca đạt. 64 ca Backend tập trung đạt riêng. Không sử dụng dữ liệu CRM thật.

| Nhóm | Số ca | Bằng chứng |
|---|---:|---|
| HTTP 401 và phê duyệt W06 | 2 | API thật. Tạo đề xuất bằng API, duyệt với trình duyệt bằng người khác và đọc lại DB. Không kích hoạt liên kết |
| Mock, stale và phân quyền | 3 | Ba loại đề xuất mẫu, Preview, đổi lý do, quyền thiếu, trùng Maker và dữ liệu cũ |
| Khóa Correction Live, metadata, thay đổi xác nhận | 3 | Dữ liệu tổng hợp và kiểm tra DOM, không dùng danh tính thật |
| Bốn hành động W06 và phản hồi lỗi | 5 | Intercept phản hồi, gồm 409 và 200 sai nội dung |

Không tải CDN trong kiểm thử. Chưa nghiệm thu bố cục CSS, demo Jira hoặc W08 Live. Workflow hiện hành không cấp Playwright nên có thể bỏ qua module này khi thiếu dependency. Runner checkpoint bắt buộc chạy đủ 13 ca, không cho phép skip. Kết quả 402 ca toàn repo cần lấy từ worktree đầy đủ.
