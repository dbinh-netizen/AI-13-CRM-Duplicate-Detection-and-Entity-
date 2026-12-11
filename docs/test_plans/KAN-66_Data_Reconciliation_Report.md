# KAN-66 Data Reconciliation Report & PAIR-002 Investigation

## 1. Đối soát số dòng đầu vào / đầu ra (Sample CSV)
| File CSV | Total Received | Accepted (Valid) | Quarantined | Quarantine Reasons |
|---|---:|---:|---:|---|
| accounts_source_a.csv | 14 | 11 | 3 | {"INVALID_ENTITY_TYPE": 1, "CONFLICTING_DUPLICATE_KEY": 2} |
| accounts_source_b.csv | 10 | 10 | 0 | {} |
| contacts_source.csv | 15 | 15 | 0 | {} |

## 2. Kết quả kiểm tra PAIR-002 (source_key = ACC001)
- **Nguyên nhân gốc rễ:** File `accounts_source_a.csv` có 2 dòng trùng `source_key = ACC001` trong cùng nguồn `CRM_A` nhưng khác thực thể (*Công ty TNHH Ánh Dương* MST `0312345678` vs *Công ty Cổ phần Sao Mai* MST `0399887766`), gây lệch cặp đối soát `GT-005` (`ACC001` <-> `CUS014`).
- **Kết quả xử lý Intake:** Hệ thống phát hiện `CONFLICTING_DUPLICATE_KEY` và cách ly cả 2 bản ghi `ACC001` vào quarantine, bảo toàn dữ liệu gốc không bị ghi đè.
- **Khuyến nghị dữ liệu nguồn:** Đổi `source_key` của *Công ty Cổ phần Sao Mai* thành `ACC010` để phân biệt thực thể trong `CRM_A`.

## 3. Tóm tắt bộ Fixture W06 (BLK-01 & BUG-01)
- `blk01_1_missing_columns.csv`: Thiếu cột bắt buộc -> raise `ValueError`.
- `blk01_2_unparseable_rows.csv`: Sai `entity_type` / thiếu `source_key` -> Quarantine (`INVALID_ENTITY_TYPE`, `MISSING_REQUIRED_KEY`).
- `blk01_3_conflicting_keys.csv`: Trùng `source_key` khác nội dung -> Quarantine `CONFLICTING_DUPLICATE_KEY`; trùng y hệt -> giữ 1, quarantine `EXACT_DUPLICATE_ROW`.
- `bug01_missing_legal_name.csv`: Thiếu `legal_name` hoặc trường tùy chọn -> Vẫn được chấp nhận (`valid_count = 3`), không tự ý loại bỏ.
- `blk01_5_incomplete_batch.csv` + `blk01_5_incomplete_batch.manifest.json`: `is_complete=False`, `expected_row_count=5 != 1` -> Phát hiện incomplete batch.
- `blk01_6_idempotent_batch.csv`: Import lần 2 trả về `SKIPPED_IDEMPOTENT`.