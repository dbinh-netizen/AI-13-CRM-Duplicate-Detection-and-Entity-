# KAN-76 Data Reconciliation Report & Canonical Identity Validation (Week 07)

## 1. Đối soát Intake & Snapshot Manifest (W07 CSV Regression)
| Batch Code | File CSV | Total Received | Accepted (Valid) | Quarantined | Quarantine Reasons | Manifest SHA-256 |
|---|---|---:|---:|---:|---|---|
| BATCH_W07_ACC_A | accounts_w07_regression_a.csv | 8 | 5 | 3 | {"INVALID_ENTITY_TYPE": 1, "CONFLICTING_DUPLICATE_KEY": 2} | Khớp 100% |
| BATCH_W07_ACC_B | accounts_w07_regression_b.csv | 6 | 5 | 1 | {"EXACT_DUPLICATE_ROW": 1} | Khớp 100% |
| BATCH_W07_CON | contacts_w07_regression.csv | 6 | 5 | 1 | {"MISSING_REQUIRED_KEY": 1} | Khớp 100% |

## 2. Đối soát Source-to-Canonical Mapping & Field Precedence
- **Quy tắc độ ưu tiên nguồn (`SOURCE_PRIORITY`):** `CRM_A (100) > CRM_B (80) > CRM_C (60) > WEB_LEAD (40) > ZALO_LEAD (30)`.
- **Quy tắc sống còn cấp trường (`Field Survivorship`):**
  - `legal_name`, `address`, `contact_name`: Áp dụng `SOURCE_PRIORITY` (`CRM_A` thắng `CRM_B`).
  - `tax_code`: Áp dụng `VERIFIED_VALUE` (loại bỏ `INVALID_TAX` từ `CRM_B`, giữ MST hợp lệ 10 chữ số `0309112233` từ `CRM_A`).
  - `phone`, `email`: Áp dụng `LATEST_VALID_VALUE` (cập nhật giá trị mới nhất hợp lệ từ bản ghi có `effective_from` gần nhất).
- **Xác minh thực thi Engine Canonical (`GoldenRecordService` & `ContactAccountResolver`):**
  - `GoldenRecordService.consolidate_entity()` sinh đủ 5 `CanonicalField` và `CanonicalFieldProvenance` trong DB cho `CAN-ACC-W07-002`.
  - `ContactAccountResolver.resolve_contacts()` phân giải chính xác `PER-W07-003` (`CAN-CON-W07-001`) vào `CAN-ACC-W07-001` (`PERSON_WORKS_FOR_COMPANY`).

| Canonical ID | Source Members | Temporal & Membership State | Golden Record Survivorship Result |
|---|---|---|---|
| CAN-ACC-W07-001 | `CRM_A:ACC-W07-001` (v1 -> v2), `CRM_B:CUS-W07-101` (v1) | v1 -> `HISTORICAL` / `SUPERSEDED`; v2 & `CUS-W07-101` -> `CURRENT` / `USABLE` | `legal_name`: *Cong ty TNHH Logistics Phuong Nam* (`CRM_A` v2); `address`: *88 Vo Van Kiet, Q1, HCM* (`CRM_A` v2) |
| CAN-ACC-W07-002 | `CRM_A:ACC-W07-003` (v1), `CRM_B:CUS-W07-103` (v1) | Cả 2 `CURRENT` / `USABLE` | `tax_code`: `0309112233` (`VERIFIED_VALUE` từ `CRM_A`); `phone`: `0903999888` (`LATEST_VALID_VALUE` từ `CRM_B`) |
| CAN-ACC-W07-003 | `CRM_B:CUS-W07-104` (v1) | `SINGLETON` / `CURRENT` / `USABLE` | `legal_name`: *Cong ty Co phan Minh Phat*; `tax_code`: `0316665544` |
| CAN-ACC-W07-004 | `CRM_A:ACC-W07-004` (v1) | `DISTINCT_ENTITY` (Kh?ng g?p v?i `CAN-ACC-W07-003` do kh?c MST `0108887766` vs `0316665544`) | `legal_name`: *Cong ty TNHH Minh Phat Ha Noi*; `tax_code`: `0108887766` |
| CAN-CON-W07-001 | `WEB_LEAD:PER-W07-003` (v1), `WEB_LEAD:PER-W07-004` (v1) | Liên kết `CAN-ACC-W07-001` (`PERSON_WORKS_FOR_COMPANY`) | `contact_name`: *Le Thi Mai Anh*; `phone`: `0918999000` (`LATEST_VALID_VALUE`) |

## 3. Xác nhận Idempotent Replay & Khắc phục tồn đọng W06
- **Idempotent Replay:** Chạy lại import các batch `BATCH_W07_ACC_A`, `BATCH_W07_ACC_B`, `BATCH_W07_CON` lần 2 trả về `SKIPPED_IDEMPOTENT`, tổng số bản ghi trong `source_records` và `source_record_versions` không đổi.
- **Tồn đọng PR #19 (KAN-66):** Toàn bộ 11/11 test hồi quy W06 (`test_kan66_intake_and_evidence.py`) đã pass, xác nhận chuẩn hóa địa chỉ, provenance 7 trường, UTF-8 tiếng Việt và đối chiếu Intake-DB hoàn chỉnh.