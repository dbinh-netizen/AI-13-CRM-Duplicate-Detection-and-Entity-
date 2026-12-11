# W07 Frontend Reconciliation Report (KAN-80)

- **Ngày kiểm thử:** 2026-12-11 16:02:44 UTC
- **Baseline:** `main` (`2ae53a7`, Alembic `0013`) + Branch `feature/KAN-80-w07-fe-canonical-identity`
- **Phạm vi:** Retest `BUG-W05-01`, `BUG-W05-03`, `BUG-02` (Evidence Mapping & `NAME_MISSING`)

## 1. Đối soát số liệu trên cùng Snapshot Live API (`BUG-W05-01`)

| Chỉ số đối soát | `GET /api/v1/source-records` | `GET /api/candidates` | `GET /api/candidates/summary` | Khớp UI (`frontend/index.html`) | Trạng thái |
| :--- | :---: | :---: | :---: | :---: | :---: |
| Tổng Source Records | 34 | — | — | 34 | **PASS** |
| Account Pool Records | 22 | — | — | 22 | **PASS** |
| Contact Pool Records | 12 | — | — | 12 | **PASS** |
| Tổng Candidate Pairs | — | 10 | 10 | 10 | **PASS** |
| Candidate Pool: ACCOUNT | — | 9 | 9 | 9 | **PASS** |
| Candidate Pool: CONTACT | — | 1 | 1 | 1 | **PASS** |
| Tổng Evidence Items | — | 54 | — | 54 | **PASS** |

- `GET /api/candidates/summary` không có JWT trả về `HTTP 401` (fail-closed theo Contract W06-2A); có JWT `APPROVER` trả về `HTTP 200`.
- Dashboard, Sidebar, bộ lọc và phân trang trên `frontend/index.html` cùng đọc từ một snapshot Live API duy nhất, không hardcode số đếm.

## 2. Retest tách bạch nhãn Live / Mock (`BUG-W05-03`)

- Chế độ `Live FastAPI` chỉ hiển thị duy nhất nhãn `Live FastAPI`; chế độ `Mock Adapter` chỉ bật khi người dùng chọn thủ công.
- Khi Live API lỗi mạng, `401 Unauthorized` hoặc `403 Forbidden`, giao diện hiển thị rõ màn hình lỗi tương ứng và **không tự fallback ngầm sang dữ liệu Mock**.

## 3. Kiểm tra `BUG-02` — Evidence Mapping & Contract `NAME_MISSING`

- API `GET /api/candidates` đã cung cấp đầy đủ trường `matching_evidence` (`score_components`, `supporting_evidence`, `conflicting_evidence`, `conflict_flags`): **True**.
- Frontend (`renderEvidenceCard` & `FastApiAdapter.adapt`) hiển thị rõ:
  - Điểm so khớp (`similarity_score`), phân tách badge **`POSITIVE (+)`**, **`NEGATIVE • CONFLICT`**, **`NEUTRAL`** và cờ **`BLOCKS_SAME_ENTITY`**.
  - Trường hợp **`NAME_MISSING`** (theo Contract `BUG-01`): khi bản ghi thiếu `legal_name` hoặc giá trị rỗng/khoảng trắng, giao diện gắn nhãn **`NAME_MISSING (NEUTRAL)`** và thông báo không tạo bằng chứng khớp tên (không hiển thị như khớp hoặc tự điền dữ liệu giả).
