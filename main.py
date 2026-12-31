from pathlib import Path
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from backend.database import Base, engine
from backend.api.routes import router as api_router
from backend.api.source_record_routes import router as source_record_router
from backend.api.auth_routes import router as auth_router
from backend.api.admin_governance_routes import router as admin_governance_router
from backend.api.intake_routes import router as intake_router

Base.metadata.create_all(bind=engine)

app = FastAPI(
    title="CRM Duplicate Detection & Entity Resolution",
    version="1.0.0",
    description=(
        "Backend API cho dự án AI-13 SongNhat CRM (W07).\n\n"
        "- **Base path notice:** Project giữ tương thích `/api/...` (W05/FE) cùng `/api/v1/source-records` — chưa chuyển toàn bộ sang `/api/v1` cho đến khi BA/FE chốt.\n"
        "- **Authentication (`BearerAuth`):** Review, Approval, Candidate Summary/Detail/Evidence, và các endpoint `/api/canonical/*` yêu cầu Bearer JWT + User active trong DB. "
        "`GET /api/candidates` và `GET /api/v1/source-records` tạm giữ không bắt buộc JWT để tương thích Frontend hiện tại.\n"
        "- **Safety Invariant:** Phê duyệt (`status=APPROVED`) chỉ ghi nhận quyết định Maker-Checker với `is_active=False` và `identity_link_activated=False`; "
        "các endpoint kích hoạt Canonical (`/api/canonical/activate-singletons`, `/resolve-contacts`, `/golden-records`) fail-closed đến khi BA/DB chốt Canonical Activation Policy; không tự động gộp bản ghi hay writeback CRM."
    ),
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(api_router)
app.include_router(source_record_router)
app.include_router(auth_router)
app.include_router(admin_governance_router)
app.include_router(intake_router)

@app.get("/")
def serve_dashboard():
    ui_path = Path("frontend/index.html")
    if ui_path.exists():
        return FileResponse(ui_path)
    return {"message": "Server đang chạy. Mở /docs để xem API."}

@app.get("/review")
@app.get("/duplicate_review.html")
def serve_duplicate_review():
    review_path = Path("frontend/duplicate_review.html")
    if review_path.exists() and review_path.stat().st_size > 0:
        return FileResponse(review_path)
    return FileResponse(Path("frontend/index.html"))

@app.get("/index.html")
def serve_dashboard_file():
    return FileResponse(Path("frontend/index.html"))

@app.get("/login")
def serve_login_page():
    return FileResponse(Path("frontend/login.html"))

@app.get("/admin")
def serve_admin_page():
    return FileResponse(Path("frontend/admin.html"))

@app.get("/assets/songnhat-logo.png")
def serve_songnhat_logo():
    return FileResponse(Path("frontend/assets/songnhat-logo.png"))
