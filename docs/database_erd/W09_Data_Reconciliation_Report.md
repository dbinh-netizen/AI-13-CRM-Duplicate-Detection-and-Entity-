# Báo cáo Đối chiếu Dữ liệu W09 (KAN-96 Data Reconciliation Report)

**Nhiệm vụ:** `[W09][DATA] Canonical Lookup Dataset, Temporal Crosswalk, Versioned Export Evidence & Data Reconciliation`  
**Ngày tạo:** `2026-12-27T00:00:00Z`  
**Script tái tạo:** `scripts/generate_w09_lookup_crosswalk_export_dataset.py`

---

## 1. Kết quả xử lý tồn đọng W08 (Carryover Closure)

Toàn bộ các mục tồn đọng từ W08 (`KAN-83`) đã được xử lý dứt điểm và đồng bộ vào bộ fixture W09:

| Mã kịch bản W08 | Nội dung tồn đọng ở W08 | Kết quả xử lý & căn cứ nghiệp vụ | Trạng thái W09 |
|---|---|---|---|
| `DATA-W08-03` | Xác nhận quy tắc Partial Split vs Full Split và điều chỉnh mapping (`CORRECTION`) | Đã chốt tại `docs/backend/W08_BA_FINAL_BUSINESS_RULES.md` (`BA-DEC-01`, `BA-DEC-03`): Partial Split giới hạn $1 \le k < n$, đóng membership cũ thành `SUPERSEDED` và mở membership mới `USABLE`. | Đã đóng & kiểm chứng tại `XWK-W09-01`, `XWK-W09-03` |
| `DATA-W08-09` | Chính sách tái tính toán Golden Field (`Field Recompute`) sau `UNLINK` | Đã chốt tại `W08_BA_FINAL_BUSINESS_RULES.md`: giữ fail-closed tự động ghi đè, bảo toàn lịch sử `CanonicalField` (`is_current=false`) và `RETRACTED` membership. | Đã đóng & kiểm chứng tại `LKP-W09-07`, `XWK-W09-02` |
| `DATA-W08-10` | Quy tắc điều hướng `RETIRED` entity (`redirect_to_canonical_id`) và kiểm tra `access_label` | Đã đồng bộ với `W07_Canonical_Registry_API.md` (`FIX-01`, `FIX-02`): chỉ trả về `redirect_info` khi target đạt `access_label = 'internal_sales'`. | Đã đóng & kiểm chứng tại `LKP-W09-08`, `LKP-W09-10` |

---

## 2. Đối chiếu tệp dữ liệu & Mã băm SHA-256 Manifest

| Tệp dữ liệu W09 | Loại tệp | Số bản ghi | Mã băm SHA-256 | Trạng thái |
|---|---|---:|---|---|
| `accounts_w09_shared_fixture.csv` | Shared Source CSV (`ACCOUNT`) | 12 | `491d3df2ae290f919560a5d98a49caab7f85f8787b9f5dc66735ae1728578019` | Đã xác minh |
| `contacts_w09_shared_fixture.csv` | Shared Source CSV (`CONTACT`) | 4 | `cf465780a0af19cabc88277e0187376812e5423b06ed4bcb2255db40b12126e3` | Đã xác minh |
| `account_crosswalk_A_B_w09_expected.csv` | Approved Crosswalk CSV (18 cột) | 5 | `010ac536b5cb527e224e400f8a3b238efa370695a67b8403834ae135df5d99f8` | Đã xác minh |
| `contact_account_mapping_w09_expected.csv` | Approved Contact Mapping CSV (21 cột) | 2 | `f1f2b8a5559d75cfe69d5e42aecf03609ffedbc88a87851511dbdecbed4c4669` | Đã xác minh |
| `W09_Canonical_Lookup_Test_Dataset.json` | Lookup Dataset (10 scenarios) | 10 | `0985c68b5a5d07bc4a43e22abd5f258795e48bfcbcd5ff1dd77cc67100c1d53f` | Đã xác minh |
| `W09_Temporal_Crosswalk_Dataset.json` | Temporal Crosswalk (3 transitions) | 3 | `40ff1ff19f78ca3dbe4d5a967de29e90e7494eda224380d23884cb6bcadf5214` | Đã xác minh |
| `W09_Versioned_Export_Test_Dataset.json` | Versioned Export (6 scenarios) | 6 | `c8ead3b1138e1d2a31d90066c3b546d37dfae9d06b2696baaeaf683c8dd4629e` | Đã xác minh |
| `W09_Expected_Results.json` | Expected Results | 19 | `61e9ebbf2b2e9b1aa94eeb91297eaec8a0c537d17d525254d2acdb42783a0026` | Đã xác minh |

---

## 3. Đối chiếu số lượng thực thể & Phân biệt `Expected Result` vs `Actual Result`

### 3.1. Bảng cân đối số lượng bản ghi (Database – API – Export)

| Chỉ số kiểm toán | Số lượng nguồn (Source Records) | Số lượng Canonical Entities | Active `USABLE` Memberships | Historical (`SUPERSEDED`/`RETRACTED`) | Số dòng xuất Export hợp lệ | Kết luận đối chiếu |
|---|---:|---:|---:|---:|---:|---|
| **Accounts (`ACCOUNT`)** | 12 | 9 (8 `ACTIVE`, 1 `RETIRED`) | 6 (5 `internal_sales`, 1 `restricted_vip`) | 3 (2 `SUPERSEDED`, 1 `RETRACTED`) | 5 | Khớp 100% (loại trừ `HELD`, `stale`, `RETRACTED`, `UNMAPPED`, `restricted_vip`) |
| **Contacts (`CONTACT`)** | 4 | 2 (`ACTIVE`) | 2 (`internal_sales`) | 0 | 2 | Khớp 100% |

### 3.2. Phân biệt `Expected Result` với `Actual Result`

| Hạng mục kiểm thử | `Expected Result` (Kỳ vọng chuẩn W09) | `Actual Result` (Trạng thái runtime hiện tại trên nhánh) | Chênh lệch / Ghi chú tích hợp |
|---|---|---|---|
| **Canonical Registry Lookup (`GET /entities`, `/mappings`, `/links`)** | `200 OK` cho `internal_sales` (`ACTIVE_MAPPED`, `HISTORICAL_ONLY`, `UNMAPPED`, `RETIRED` redirect); `403 ACCESS_LABEL_RESTRICTED` cho `restricted_vip`. | Khớp 100% với `backend/api/canonical_routes.py` và `backend/canonical/registry_service.py` (`PROPOSED_W07`). | Không có sai lệch schema hoặc HTTP status. |
| **Temporal Crosswalk (`SPLIT`, `UNLINK`, `CORRECTION`)** | Đóng membership cũ (`SUPERSEDED`/`RETRACTED`, `valid_to` khác null), mở membership mới (`USABLE`, `valid_to = null`), 0 mất lịch sử. | Khớp 100% với ràng buộc `uq_active_canonical_membership` và `ChangedMappingManifest` trong migration `0014`–`0017`. | Không có sai lệch. |
| **Versioned Export (`POST /api/canonical/export`, `/download/*`)** | Xuất `account_crosswalk_A_B.csv` (18 cột) và `contact_account_mapping.csv` (21 cột) kèm `ExportJob` (`COMPLETED` -> `SUPERSEDED`). | `CanonicalExportService` đã có builder đủ 18 & 21 cột; endpoint HTTP `/api/canonical/export` đang giữ fail-closed `403 EXPORT_GOVERNANCE_UNAVAILABLE` chờ mở cổng Governance W09. | Expected CSV & Manifest W09 đóng vai trò chuẩn nghiệm thu cho PR mở cổng Export của Backend/DB. |

---

## 4. Phối hợp Fixture dùng chung & Bảo toàn Hồi quy W05–W08

- **Đồng bộ liên nhóm (Duy, Việt, Văn Tài, Tuyền):** Sử dụng chung 2 tệp nguồn tổng hợp `accounts_w09_shared_fixture.csv` và `contacts_w09_shared_fixture.csv` (100% dữ liệu tổng hợp an toàn, không chứa PII thật).
- **Bảo toàn hồi quy (Regression Isolation):** Toàn bộ tệp trong `data/fixtures/w06_csv_validation/`, `data/fixtures/w06_source_evidence/`, `data/fixtures/w07_csv_regression/`, `data/fixtures/w07_canonical_identity/`, `data/fixtures/w07_source_evidence/`, và `data/fixtures/w08_reversible_resolution/` được giữ nguyên vẹn 100% về nội dung và mã băm SHA-256.
