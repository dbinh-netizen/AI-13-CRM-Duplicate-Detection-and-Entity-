# W06 Integration Environment & Access Control Specification

## 1. Baseline & Versioning (BLK-PM-02)
- **Integration Branch:** `main` (hoặc branch `feat/w06-integration-rbac` trước khi tạo PR vào `main`)
- **Target Schema / Migration:** Alembic head `0013_source_version_immutability` (verified current main after PR #23).
- **Python Version:** 3.11+
- **Database:** PostgreSQL 15 (`postgres:15-alpine` qua Docker Compose) cho môi trường Integration/QA; SQLite chỉ dùng cho unit test nhanh trong CI (`sqlite:///${{ runner.temp }}/ai13_ci_test.db`).

## 2. Cấu hình môi trường & API Base URL
- **Backend API Base URL:** `http://localhost:8000`
- **Swagger / OpenAPI Docs:** `http://localhost:8000/docs`
- **Frontend:** `frontend/index.html` và `frontend/duplicate_review.html` (trỏ API base URL về `http://localhost:8000`).
- **Biến môi trường bắt buộc (`.env`):**
  - `APP_ENV=integration`
  - `DATABASE_URL=postgresql+psycopg2://crm_user:<password>@localhost:5432/songnhat_crm_db`
  - `SECRET_KEY=<random-secret-key>` (không commit secret thật lên Git)
  - `JWT_SECRET_KEY=<random-jwt-secret>`
  - `ALGORITHM=HS256`
  - `ACCESS_TOKEN_EXPIRE_MINUTES=480`

## 3. Phân biệt Mock Adapter vs Live API
| Môi trường | Database | Storage / Adapter | API Mode |
| :--- | :--- | :--- | :--- |
| **Local Unit Test (`pytest`)** | SQLite (in-memory / temp file) | Mock / Local temp storage | `TestClient` (FastAPI) |
| **Integration / QA** | PostgreSQL 15 (Docker) | `storage_adapter.py` (PostgreSQL) | Live FastAPI (`uvicorn main:app`) |
| **CI Pipeline** | PostgreSQL 15 service and disposable Docker databases; SQLite | Migration and trigger checks, concurrency and governance verifiers, pytest regression and RBAC suites |

## 4. Dữ liệu Synthetic & Snapshot dùng chung cho QA
- **Seed Script:** `python -m scripts.seed_synthetic_data`
- **Sample CSVs:**
  - `data/sample_csv/accounts_source_a.csv`
  - `data/sample_csv/accounts_source_b.csv`
  - `data/sample_csv/contacts_source.csv`
  - `data/sample_csv/ground_truth_pairs.csv`

## 5. Tài khoản thử nghiệm RBAC (W06)
| Vai trò (`role`) | Username đề xuất | Quyền hạn chính | Hạn chế |
| :--- | :--- | :--- | :--- |
| **Steward** | `steward_w06` | Xem queue, xem source records & evidence, tạo proposal | Không được tự approve proposal của chính mình (Maker-Checker) |
| **Approver** | `approver_w06` | Xem queue, approve/reject proposal từ Steward khác | Không được tự approve proposal do mình tạo |
| **Admin** | `admin_w06` | Quản trị hệ thống, quản lý user/role | Không được bypass quy trình nghiệp vụ bằng thao tác ghi trực tiếp trái phép vào bảng canonical/review |

## Local integration notes

The quick start runs FastAPI on the host. Set `DATABASE_URL` to use `localhost`; the `postgres` hostname in `.env.example` is for containers on the Compose network. Keep the database URL password aligned with `POSTGRES_PASSWORD`.

The seed script adds synthetic source and matching records, not RBAC users. The existing RBAC test modules create their own test users and roles.
