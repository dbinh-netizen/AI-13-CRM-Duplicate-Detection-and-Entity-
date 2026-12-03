from fastapi import APIRouter, HTTPException
from fastapi.responses import PlainTextResponse
from backend.schemas import ReviewDecisionRequest
from backend.services.intake import load_all_csv_records
from backend.services.matcher import generate_candidates
from backend.services.resolver import verify_independent_approver
from backend.services.exporter import export_crosswalk_csv
from backend.api.review_routes import router as review_router
from backend.api.canonical_routes import router as canonical_router
from backend.api.candidate_routes import router as candidate_router

router = APIRouter(prefix="/api", tags=["CRM Entity Resolution API"])
router.include_router(review_router)
router.include_router(canonical_router)
router.include_router(candidate_router)

@router.get(
    "/records",
    deprecated=True,
    summary="Legacy CSV-backed source records list (use GET /api/v1/source-records)",
)
def get_all_source_records():
    records = load_all_csv_records()
    return {"total": len(records), "records": records}


@router.get(
    "/candidates/exact",
    deprecated=True,
    summary="Legacy CSV-backed exact matcher (use Database GET /api/candidates)",
)
def get_exact_duplicate_candidates():
    records = load_all_csv_records()
    return generate_candidates(records)


@router.post(
    "/approve",
    deprecated=True,
    summary="Disabled legacy approval endpoint (returns HTTP 410 Gone)",
    description=(
        "Breaking change (W06): Legacy unauthenticated /api/approve is disabled. "
        "Use authenticated Maker-Checker POST /api/review/tasks/{task_id}/adjudicate instead."
    ),
)
def approve_decision(payload: ReviewDecisionRequest):
    raise HTTPException(
        status_code=410,
        detail={
            "code": "LEGACY_APPROVE_DISABLED",
            "message": (
                "Endpoint /api/approve đã bị vô hiệu hóa vì không xác thực JWT và không qua luồng Maker-Checker. "
                "Vui lòng chuyển sang POST /api/review/tasks/{task_id}/adjudicate."
            ),
            "replacement_endpoint": "/api/review/tasks/{task_id}/adjudicate",
        },
    )


@router.get(
    "/export/crosswalk.csv",
    response_class=PlainTextResponse,
    deprecated=True,
    summary="Legacy CSV crosswalk export (use POST /api/canonical/export)",
)
def download_crosswalk_csv():
    records = load_all_csv_records()
    result = generate_candidates(records)
    return export_crosswalk_csv(result["candidates"])
