# W10 — Authentication Integration & Demo Guide

## 1. Yêu cầu môi trường & Cài đặt
- Python `>= 3.11`, đã cài đặt các thư viện trong `requirements.txt` (và `playwright` + Chromium nếu chạy browser tests).
- Biến môi trường khuyến nghị khi triển khai ngoài local:
  ```bash
  export JWT_SECRET_KEY="<chuỗi-bí-mật-ngẫu-nhiên-tối-thiểu-32-ký-tự>"
  export DATABASE_URL="postgresql://user:pass@host:5432/songnhat_crm" # mặc định local dùng sqlite:///./data/songnhat_crm.db
  ```

## 2. Chạy Migration & Khởi tạo tài khoản kiểm thử
### Bước 1: Cập nhật Database lên phiên bản mới nhất
```bash
alembic upgrade head
```

### Bước 2: Tạo tài khoản Admin Chính (nếu dùng luồng quản trị)
- **Windows:** nhấp đúp `create_admin.bat` hoặc chạy `python scripts/create_platform_admin.py`
- **macOS / Linux:** `./create_admin.sh`

### Bước 3: Tạo bộ tài khoản kiểm thử W10 (Steward / Approver / Auditor)
```bash
python scripts/seed_w10_test_accounts.py --tenant DEMO_W10 --skip-force-change
```
*(Mật khẩu mạnh được sinh ngẫu nhiên và in 1 lần trên terminal; tuyệt đối không lưu mật khẩu cứng trong mã nguồn.)*

## 3. Khởi động hệ thống & Thực hiện Demo Live
```bash
uvicorn main:app --host 127.0.0.1 --port 8000 --reload
```
1. Mở trình duyệt tới `http://127.0.0.1:8000/` → hệ thống tự chuyển sang `http://127.0.0.1:8000/login`.
2. Đăng nhập bằng tài khoản **Steward** → kiểm tra workspace Steward (`Danh sách Bản ghi`, `Cặp Nghi Trùng`, `Tiếp nhận Dữ liệu`, `Steward Review`), thử `F5` để xác nhận giữ phiên, rồi bấm **Đăng xuất**.
3. Đăng nhập bằng tài khoản **Approver** → kiểm tra hệ thống mở thẳng `Approver Queue` (ẩn các chức năng của Steward), chọn lọc theo **Đợt quét** và thực hiện phê duyệt độc lập (Maker–Checker), rồi bấm **Đăng xuất**.
4. Mở lại `http://127.0.0.1:8000/` hoặc `http://127.0.0.1:8000/duplicate_review.html` → xác nhận hệ thống tự đẩy về `/login`.

## 4. Chạy bộ kiểm thử tự động W10 & Regression
```bash
# Chạy trọn bộ 17 kịch bản W10 Security + Playwright Browser E2E + Multi-tenant RFP
pytest tests/test_w10_auth_security_and_browser.py tests/test_rfp_auth_multitenant.py -v

# Chạy hồi quy W06-W09 + DB Persistence + PostgreSQL Config/Trigger Guard
pytest tests/test_w06_review_approval_api.py tests/test_w07_canonical_registry_api.py tests/test_w07_stage2_security_and_safety.py tests/test_w08_reversible_resolution_api.py tests/test_w08_temporal_reversal_persistence.py tests/test_w08_batch_reversal_persistence.py tests/test_w09_lookup_crosswalk_export_persistence.py tests/test_w06_postgresql_config.py tests/test_postgresql_trigger_revision_guard.py -q
```
