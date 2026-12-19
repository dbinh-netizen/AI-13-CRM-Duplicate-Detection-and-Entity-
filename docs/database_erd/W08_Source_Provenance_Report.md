# Báo cáo Truy vết Nguồn gốc Dữ liệu W08 (KAN-83)

**Nhiệm vụ:** `[W08][DATA] Reversible Resolution Test Dataset, Temporal Evidence & Source Provenance`  
**Phiên bản Schema:** `w08-reversible-resolution-1.0`  
**Script tái tạo:** `scripts/generate_w08_reversible_dataset.py`

## 1. Nguyên tắc bảo toàn Source Provenance & Tuân thủ Hợp đồng Dữ liệu

1. **Tuân thủ định dạng CSV chuẩn của `IntakeService` (W07):** 4 tệp CSV đầu vào (`accounts_w08_source_a.csv`, `accounts_w08_source_a_v2.csv`, `accounts_w08_source_b.csv`, `contacts_w08_source.csv`) sử dụng đúng bộ cột của W07 (`source_key,source_system,entity_type,...`), bảo đảm nạp trực tiếp qua pipeline mà không phát sinh lỗi schema.
2. **Bất biến khóa nguồn (`source_system`, `entity_type`, `source_key`, `version_number`):** Mọi bản ghi `CanonicalMembership` và `CanonicalField` đều trỏ trực tiếp về dòng vật lý cụ thể (`source_file:line_N`) trong thư mục `data/fixtures/w08_reversible_resolution/`.
3. **Không ghi đè dữ liệu nguồn khi Split / Unlink / Correction:** Khi tách cụm (`DATA-W08-01`), gỡ liên kết (`DATA-W08-02`), hoặc điều chỉnh ánh xạ (`DATA-W08-03`), bản ghi gốc trong `source_records` và `source_record_versions` giữ nguyên 100% giá trị thô (`raw_payload`).
4. **Phân tách phiên bản nguồn `v1 -> v2` bằng tệp vật lý thực tế (`DATA-W08-04`):** `ACC-W08-104` có bản ghi `v1` tại `accounts_w08_source_a.csv:line_5` và bản ghi cập nhật `v2` tại `accounts_w08_source_a_v2.csv:line_2`.
5. **Cung cấp `competing_values` và khoảng hiệu lực `[valid_from, valid_to)`:** Mỗi trường chuẩn (`CanonicalField`) lưu đầy đủ danh sách giá trị cạnh tranh từ các nguồn, nguồn thắng (`winning_source_key`), quy tắc ưu tiên (`precedence_rule`), và lịch sử hiệu lực theo thời gian.
6. **Phân định thẩm quyền quy tắc (`APPROVED` vs `PROPOSED_W08` vs `PENDING_BUSINESS_RULE`):** Các tình huống mở rộng cho W08 (`DATA-W08-03`, `DATA-W08-10`) được gắn nhãn `PROPOSED_W08` và `DATA-W08-09` được gắn nhãn `PENDING_BUSINESS_RULE` chờ BA/Backend/DB phê duyệt chính thức.

## 2. Bảng truy vết nguồn gốc theo từng kịch bản (Source Provenance Matrix)

| Scenario ID | Tình huống nghiệp vụ | Trạng thái Rule | Source Keys | Version | Tệp & Dòng vật lý (`source_row_anchor`) |
|---|---|---|---|---|---|
| `DATA-W08-01` | Split cluster thành hai thực thể | `APPROVED` | `ACC-W08-101`, `ACC-W08-201` | `v1`, `v1` | `accounts_w08_source_a.csv:line_2`, `accounts_w08_source_b.csv:line_2` |
| `DATA-W08-02` | Unlink một source entity khỏi cluster | `APPROVED` | `ACC-W08-102`, `ACC-W08-202`, `ACC-W08-206` | `v1`, `v1`, `v1` | `accounts_w08_source_a.csv:line_3`, `accounts_w08_source_b.csv:line_3,7` |
| `DATA-W08-03` | Correction canonical mapping sai | `PROPOSED_W08` | `ACC-W08-206`, `ACC-W08-106` | `v1`, `v1` | `accounts_w08_source_b.csv:line_7`, `accounts_w08_source_a.csv:line_7` |
| `DATA-W08-04` | Source Record Version thay đổi sau proposal (`v1 -> v2`) | `APPROVED` | `ACC-W08-104` | `v1 -> v2` | `accounts_w08_source_a.csv:line_5`, `accounts_w08_source_a_v2.csv:line_2` |
| `DATA-W08-05` | Membership thay đổi sau proposal | `APPROVED` | `ACC-W08-203` | `v1` | `accounts_w08_source_b.csv:line_4` |
| `DATA-W08-06` | Hai proposal cùng tác động một membership | `APPROVED` | `ACC-W08-205` | `v1` | `accounts_w08_source_b.csv:line_6` |
| `DATA-W08-07` | Cluster có transitive conflict | `APPROVED` | `ACC-W08-107`, `ACC-W08-207`, `ACC-W08-108` | `v1`, `v1`, `v1` | `accounts_w08_source_a.csv:line_8,9`, `accounts_w08_source_b.csv:line_8` |
| `DATA-W08-08` | Distinct pair bị đề xuất matching lại | `APPROVED` | `ACC-W08-101`, `ACC-W08-201` | `v1`, `v1` | `accounts_w08_source_a.csv:line_2`, `accounts_w08_source_b.csv:line_2` |
| `DATA-W08-09` | Canonical field thay đổi sau Split hoặc Unlink | `PENDING_BUSINESS_RULE` | `ACC-W08-102`, `ACC-W08-202` | `v1`, `v1` | `accounts_w08_source_a.csv:line_3`, `accounts_w08_source_b.csv:line_3` |
| `DATA-W08-10` | Canonical ID retired hoặc redirect | `PROPOSED_W08` | `CON-W08-301`, `CON-W08-302` | `v1`, `v1` | `contacts_w08_source.csv:line_2,3` |
| `DATA-W08-11` | Truy xuất membership tại các thời điểm khác nhau | `APPROVED` | `ACC-W08-206` | `v1` | `accounts_w08_source_b.csv:line_7` |
| `DATA-W08-12` | Correction thất bại và dữ liệu được rollback | `APPROVED` | `ACC-W08-103` | `v1` | `accounts_w08_source_a.csv:line_4` |
