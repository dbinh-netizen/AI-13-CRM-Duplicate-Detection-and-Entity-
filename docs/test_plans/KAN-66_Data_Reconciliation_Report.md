# KAN-66 Data Reconciliation Report & PAIR-002 Investigation

## 1. ??i so?t s? d?ng ??u v?o / ??u ra (Sample CSV)
| File CSV | Total Received | Accepted (Valid) | Quarantined | Quarantine Reasons |
|---|---:|---:|---:|---|
| accounts_source_a.csv | 14 | 11 | 3 | {"INVALID_ENTITY_TYPE": 1, "CONFLICTING_DUPLICATE_KEY": 2} |
| accounts_source_b.csv | 10 | 10 | 0 | {} |
| contacts_source.csv | 15 | 15 | 0 | {} |

## 2. K?t qu? ki?m tra PAIR-002 (source_key = ACC001)
- **Nguy?n nh?n g?c r?:** File `accounts_source_a.csv` c? 2 d?ng tr?ng `source_key = ACC001` trong c?ng ngu?n `CRM_A` nh?ng kh?c th?c th? (*C?ng ty TNHH ?nh D??ng* MST `0312345678` vs *C?ng ty C? ph?n Sao Mai* MST `0399887766`), g?y l?ch c?p ??i so?t `GT-005` (`ACC001` <-> `CUS014`).
- **K?t qu? x? l? Intake:** H? th?ng ph?t hi?n `CONFLICTING_DUPLICATE_KEY` v? c?ch ly c? 2 b?n ghi `ACC001` v?o quarantine, b?o to?n d? li?u g?c kh?ng b? ghi ??.
- **Khuy?n ngh? d? li?u ngu?n:** ??i `source_key` c?a *C?ng ty C? ph?n Sao Mai* th?nh `ACC010` ?? ph?n bi?t th?c th? trong `CRM_A`.

## 3. T?m t?t b? Fixture W06 (BLK-01 & BUG-01)
- `blk01_1_missing_columns.csv`: Thi?u c?t b?t bu?c -> raise ValueError.
- `blk01_2_unparseable_rows.csv`: Sai `entity_type` / thi?u `source_key` -> Quarantine (`INVALID_ENTITY_TYPE`, `MISSING_REQUIRED_KEY`).
- `blk01_3_conflicting_keys.csv`: Tr?ng `source_key` kh?c n?i dung -> Quarantine `CONFLICTING_DUPLICATE_KEY`; tr?ng y h?t -> gi? 1, quarantine `EXACT_DUPLICATE_ROW`.
- `bug01_missing_legal_name.csv`: Thi?u `legal_name` ho?c tr??ng t?y ch?n -> V?n ???c ch?p nh?n (`valid_count = 3`), kh?ng t? ? lo?i b?.
- `blk01_5_incomplete_batch.csv` + `blk01_5_incomplete_batch.manifest.json`: `is_complete=False`, `expected_row_count=5 != 1` -> Phát hiện incomplete batch.
- `blk01_6_idempotent_batch.csv`: Import l?n 2 tr? v? `SKIPPED_IDEMPOTENT`.
