# Báo cáo Đối chiếu Dữ liệu W08 (KAN-83 Data Reconciliation Report)

**Nhiệm vụ:** `[W08][DATA] Reversible Resolution Test Dataset, Temporal Evidence & Source Provenance`  
**Thời điểm sinh dữ liệu (UTC):** `2026-12-20T00:00:00Z`  
**Tổng số kịch bản kiểm thử:** `12` (`APPROVED`: 9, `PROPOSED_W08`: 2, `PENDING_BUSINESS_RULE`: 1)

## 1. Đối chiếu tệp dữ liệu đầu vào và mã băm SHA-256 Manifest

| Tệp dữ liệu | Source System | Entity Pool | Số dòng dữ liệu | Mã băm SHA-256 | Trạng thái |
|---|---|---|---:|---|---|
| `accounts_w08_source_a.csv` | `CRM_A` | `ACCOUNT` | 8 | `9098408054b99c9ebf38dc09a3981d1ba57d52670d095d05e051a6807282647c` | Đã xác minh |
| `accounts_w08_source_a_v2.csv` | `CRM_A` | `ACCOUNT` | 1 | `3add36280580a01b2436253eaa228d556b5125c56d016e2fad324670e5c06b8b` | Đã xác minh |
| `accounts_w08_source_b.csv` | `CRM_B` | `ACCOUNT` | 7 | `d77441d5352ca85cc161a2f7e5f8f285814057f51b091addea8cca1339b9b16a` | Đã xác minh |
| `contacts_w08_source.csv` | `WEB_LEAD` | `CONTACT` | 4 | `bf2c09e747734a0235ed8305f71971da03b94910916b590fbb50a78d74e1b118` | Đã xác minh |

## 2. Đối chiếu số lượng bản ghi trước và sau thao tác (Xác minh Zero Data Loss)

| Scenario ID | Source Records (Trước -> Sau) | Canonical Entities (Trước -> Sau) | Active `USABLE` Memberships (Trước -> Sau) | Historical (`SUPERSEDED`/`RETRACTED`) | Kết luận kiểm toán |
|---|---:|---:|---:|---:|---|
| `DATA-W08-01` (Split) | 2 -> 2 | 1 -> 3 (1 `SPLIT`, 2 `ACTIVE`) | 2 -> 2 | 0 -> 2 (`SUPERSEDED`) | Không mất dữ liệu |
| `DATA-W08-02` (Unlink) | 3 -> 3 | 1 -> 2 (2 `ACTIVE`) | 3 -> 3 | 0 -> 1 (`RETRACTED`) | Không mất dữ liệu |
| `DATA-W08-03` (Correction) | 2 -> 2 | 2 -> 2 (2 `ACTIVE`) | 2 -> 2 | 0 -> 1 (`SUPERSEDED`) | Không mất dữ liệu |
| `DATA-W08-04` (Stale Ver) | 1 -> 1 (v1+v2) | 1 -> 1 | 1 -> 1 | 0 -> 0 | Chặn ghi đè, an toàn |
| `DATA-W08-05` (Stale Mem) | 1 -> 1 | 1 -> 1 | 0 -> 0 | 1 -> 1 | Chặn ghi đè, an toàn |
| `DATA-W08-06` (Concurrent) | 1 -> 1 | 2 -> 2 | 1 -> 1 | 0 -> 1 (`RETRACTED`) | 1 thắng, 1 superseded |
| `DATA-W08-07` (Transitive) | 3 -> 3 | 2 -> 2 | 3 -> 3 | 0 -> 0 | Chặn xung đột, 0 mutate |
| `DATA-W08-08` (Distinct) | 2 -> 2 | 2 -> 2 | 2 -> 2 | 0 -> 0 | Giữ nguyên tách biệt |
| `DATA-W08-09` (Field Recompute) | 2 -> 2 | 1 -> 1 | 2 -> 1 | 0 -> 1 (`RETRACTED`) | Bảo toàn lịch sử field |
| `DATA-W08-10` (Retired) | 2 -> 2 | 2 -> 2 (1 `ACTIVE`, 1 `RETIRED`) | 2 -> 2 (trên `001`) | 0 -> 1 (`SUPERSEDED`) | Redirect hợp lệ |
| `DATA-W08-11` (Temporal) | 1 -> 1 | 2 -> 2 | 1 -> 1 (tại mỗi mốc T) | 1 -> 1 | Bất biến 1 active/T |
| `DATA-W08-12` (Rollback) | 1 -> 1 | 1 -> 1 | 1 -> 1 | 0 -> 0 | Rollback nguyên vẹn 100% |

## 3. Hướng dẫn tái tạo Fixture & Bảo toàn Dữ liệu W06/W07

- **Lệnh tái tạo bộ dữ liệu:** `python scripts/generate_w08_reversible_dataset.py`
- **Lệnh chạy kiểm toán tự động:** `pytest tests/test_kan83_reversible_resolution_dataset.py --noconftest -v`
- **Bảo toàn hồi quy (Regression Isolation):** Toàn bộ tệp trong `data/fixtures/w06_csv_validation/`, `data/fixtures/w06_source_evidence/`, `data/fixtures/w07_csv_regression/`, `data/fixtures/w07_canonical_identity/`, và `data/fixtures/w07_source_evidence/` được giữ nguyên trạng thái và mã băm SHA-256.
