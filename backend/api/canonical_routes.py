"""RESTful API Endpoints for Milestone P2.5 - Canonical Entity & Three-File Pipeline.

Module: backend.api.canonical_routes
Prefix: /canonical
"""

from __future__ import annotations

import os
import re
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional
from fastapi import APIRouter, Depends, HTTPException, Query, UploadFile, File, Form, status
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.orm import Session

from backend.canonical.activation_service import CanonicalActivationService
from backend.canonical.contact_account_resolver import ContactAccountResolver
from backend.canonical.export_service import CanonicalExportService
from backend.canonical.golden_record_service import GoldenRecordService
from backend.canonical.intake_service import IntakeService
from backend.canonical.matching_pipeline_service import CanonicalMatchingPipelineService
from backend.database import get_db
from backend.models.canonical import CanonicalEntity, CanonicalMembership
from backend.review.evidence_snapshot import verify_active_db_user
from backend.review.security import UserContext, get_current_user

router = APIRouter(prefix="/canonical", tags=["Canonical & Three-File Export API"])

_SOURCE_CODE_RE = re.compile(r"^[A-Za-z0-9_-]{2,50}$")
_ALLOWED_CSV_CONTENT_TYPES = {
    "text/csv",
    "application/csv",
    "application/vnd.ms-excel",
    "text/plain",
    "application/octet-stream",
    "",
}


def _safe_ingest_error_payload(exc: Exception) -> tuple[int, Dict[str, str]]:
    msg = str(exc)
    for code in (
        "EMPTY_FILE",
        "INVALID_FILE_TYPE",
        "INVALID_ENCODING",
        "INVALID_CSV_HEADER",
        "MALFORMED_CSV",
        "NO_DATA_ROWS",
        "ENTITY_POOL_MISMATCH",
        "INVALID_SOURCE_CODE",
        "INVALID_ENTITY_POOL",
        "PATH_NOT_ALLOWED",
    ):
        if msg.startswith(code):
            clean_msg = msg.split(":", 1)[1].strip() if ":" in msg else msg
            return status.HTTP_400_BAD_REQUEST, {"code": code, "message": clean_msg}
    if msg.startswith("ROW_LIMIT_EXCEEDED"):
        clean_msg = msg.split(":", 1)[1].strip() if ":" in msg else msg
        return status.HTTP_413_CONTENT_TOO_LARGE, {"code": "ROW_LIMIT_EXCEEDED", "message": clean_msg}
    if isinstance(exc, FileNotFoundError):
        return status.HTTP_400_BAD_REQUEST, {
            "code": "FILE_NOT_FOUND",
            "message": "Input CSV file was not found or is inaccessible.",
        }
    if isinstance(exc, ValueError):
        return status.HTTP_400_BAD_REQUEST, {"code": "INGEST_VALIDATION_ERROR", "message": msg}
    return status.HTTP_500_INTERNAL_SERVER_ERROR, {
        "code": "INGEST_INTERNAL_ERROR",
        "message": "Ingestion failed due to an unexpected internal error. Transaction was rolled back.",
    }


class IngestFileRequest(BaseModel):
    file_path: str = Field(min_length=1, description="Đường dẫn file CSV nguồn trên môi trường Backend")
    source_code: str = Field(min_length=1, description="Mã hệ thống nguồn (ví dụ: CRM_A, CRM_B, CRM_C)")
    entity_pool: Literal["ACCOUNT", "CONTACT"]

    @field_validator("file_path", "source_code", mode="before")
    @classmethod
    def _strip_non_empty(cls, v: Any) -> str:
        if not isinstance(v, str) or not v.strip():
            raise ValueError("Giá trị không được để trống hoặc chỉ chứa khoảng trắng.")
        return v.strip()

    @field_validator("entity_pool", mode="before")
    @classmethod
    def _normalize_entity_pool(cls, v: Any) -> str:
        if isinstance(v, str):
            return v.strip().upper()
        return v


class ActivateSingletonsRequest(BaseModel):
    entity_pool: str  # ACCOUNT, CONTACT
    source_system_codes: Optional[List[str]] = None


_ALLOWED_DEFAULT_DATA_DIR = (Path(__file__).resolve().parents[2] / "data").resolve()


def _resolve_safe_ingest_path(raw_path: str) -> Path:
    """Restrict server-side file_path ingestion to .csv files inside permitted directories."""
    if "\x00" in raw_path:
        raise ValueError("PATH_NOT_ALLOWED: Invalid file path.")
    try:
        resolved = Path(raw_path).resolve()
    except (OSError, RuntimeError, ValueError):
        raise ValueError("PATH_NOT_ALLOWED: Invalid file path.")

    if resolved.suffix.lower() != ".csv":
        raise ValueError(
            "INVALID_FILE_TYPE: file_path must point to a .csv file inside an allowed data directory."
        )

    allowed_roots: List[Path] = [_ALLOWED_DEFAULT_DATA_DIR]
    extra_dirs = os.getenv("INGEST_ALLOWED_DIRS", "").strip()
    if extra_dirs:
        for raw_dir in extra_dirs.split(os.pathsep):
            clean_dir = raw_dir.strip()
            if clean_dir:
                allowed_roots.append(Path(clean_dir).resolve())
    if os.getenv("PYTEST_CURRENT_TEST"):
        allowed_roots.append(Path(tempfile.gettempdir()).resolve())

    if not any(resolved.is_relative_to(root) for root in allowed_roots):
        raise ValueError(
            "PATH_NOT_ALLOWED: file_path is outside permitted CSV data directories. "
            "Use POST /api/canonical/ingest/upload for client CSV uploads."
        )
    return resolved


@router.post(
    "/ingest",
    summary="Ingest CSV by server path (W05 compatible, restricted to safe CSV directories)",
    responses={
        200: {"description": "Ingestion report including batch reconciliation counts"},
        400: {"description": "CSV validation, header, encoding, or restricted path error"},
        422: {"description": "Request schema validation error"},
        500: {"description": "Internal error (transaction rolled back)"},
    },
)
def ingest_source_file(
    payload: IngestFileRequest,
    db: Session = Depends(get_db),
):
    """Ingest and validate a source CSV file with row-level categorization."""
    intake = IntakeService()
    try:
        safe_path = _resolve_safe_ingest_path(payload.file_path)
        report = intake.ingest_csv_file(
            session=db,
            file_path_or_bytes=safe_path,
            source_code=payload.source_code,
            entity_pool=payload.entity_pool,
        )
        db.commit()
        return {
            "status": "SUCCESS",
            "report": report.model_dump(),
        }
    except Exception as e:
        db.rollback()
        http_code, err_detail = _safe_ingest_error_payload(e)
        raise HTTPException(status_code=http_code, detail=err_detail)


@router.post(
    "/ingest/upload",
    summary="[Proposed W06] Upload & validate CSV multipart for QA / Client ingestion",
    description=(
        "Proposed W06 endpoint (pending BA/FE confirmation on upload limits and mandatory column policy). "
        "Authenticates caller via Bearer JWT + DB active DATA_STEWARD/ADMINISTRATOR check, validates CSV "
        "file format, UTF-8 encoding, headers, malformed syntax, configurable size/row safety limits, "
        "and reuses IntakeService without storing arbitrary server file paths."
    ),
    responses={
        200: {"description": "Ingestion completed with batch reconciliation report"},
        400: {"description": "Empty file, invalid type/encoding/header, malformed CSV, or pool mismatch"},
        401: {"description": "Missing or invalid Bearer JWT"},
        403: {"description": "Inactive/revoked user or missing DATA_STEWARD/ADMINISTRATOR privilege"},
        413: {"description": "File size or row count exceeds configured safety limit"},
        422: {"description": "Missing multipart form fields"},
        500: {"description": "Internal error with full DB transaction rollback"},
    },
)
async def upload_and_ingest_csv(
    file: UploadFile = File(..., description="UTF-8 CSV file (.csv extension required)"),
    source_code: str = Form(..., description="Source system code (e.g. CRM_A, CRM_B, CRM_C)"),
    entity_pool: str = Form(..., description="Entity pool: ACCOUNT or CONTACT"),
    user: UserContext = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """[Proposed W06] Authenticated multipart CSV upload reusing IntakeService validation & persistence."""
    try:
        db_user, _, _ = verify_active_db_user(
            session=db,
            user_id=user.user_id,
            required_roles={"DATA_STEWARD", "ADMINISTRATOR"},
            required_permissions={"RECORD_EDIT", "ADMIN_ALL"},
        )
    except PermissionError as e:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail={"code": "FORBIDDEN", "message": str(e)})

    clean_source_code = (source_code or "").strip()
    if not _SOURCE_CODE_RE.match(clean_source_code):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "INVALID_SOURCE_CODE",
                "message": "source_code must be 2-50 characters matching [A-Za-z0-9_-].",
            },
        )

    clean_pool = (entity_pool or "").strip().upper()
    if clean_pool not in ("ACCOUNT", "CONTACT"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "INVALID_ENTITY_POOL", "message": "entity_pool must be ACCOUNT or CONTACT."},
        )

    safe_filename = Path(file.filename or "").name
    if not safe_filename.lower().endswith(".csv"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "INVALID_FILE_TYPE", "message": "Only .csv files are accepted."},
        )

    content_type = (file.content_type or "").split(";")[0].strip().lower()
    if content_type and content_type not in _ALLOWED_CSV_CONTENT_TYPES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "INVALID_FILE_TYPE", "message": f"Unsupported Content-Type '{content_type}' for CSV."},
        )

    max_bytes = int(os.getenv("INGEST_MAX_CSV_BYTES", str(5 * 1024 * 1024)))
    max_rows = int(os.getenv("INGEST_MAX_CSV_ROWS", "10000"))

    raw_bytes = await file.read(max_bytes + 1)
    if len(raw_bytes) > max_bytes:
        raise HTTPException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            detail={
                "code": "FILE_TOO_LARGE",
                "message": f"Uploaded CSV exceeds configured safety limit ({max_bytes} bytes).",
            },
        )
    if not raw_bytes or not raw_bytes.strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "EMPTY_FILE", "message": "Uploaded CSV file is empty."},
        )

    intake = IntakeService()
    try:
        report = intake.ingest_csv_file(
            session=db,
            file_path_or_bytes=raw_bytes,
            source_code=clean_source_code,
            entity_pool=clean_pool,
            file_name=safe_filename,
            actor_id=db_user.id,
            strict_header=True,
            require_non_empty_rows=True,
            max_rows=max_rows,
        )
        db.commit()
        return {
            "status": "SUCCESS",
            "contract_status": "PROPOSED_W06",
            "report": report.model_dump(),
        }
    except Exception as e:
        db.rollback()
        http_code, err_detail = _safe_ingest_error_payload(e)
        raise HTTPException(status_code=http_code, detail=err_detail)



@router.post("/match-all")
def run_all_matching_steps(
    db: Session = Depends(get_db),
):
    """Run sequential 4-step matching: A-A, B-B, A-B, C-C."""

    matcher = CanonicalMatchingPipelineService()

    try:
        report = matcher.execute_all_matching_steps(db)

        steps = [
            report.account_internal_a,
            report.account_internal_b,
            report.account_cross_ab,
            report.contact_internal_c,
        ]

        statuses = [
            step.status if step is not None else "MISSING"
            for step in steps
        ]

        allowed_statuses = {
            "COMPLETED",
            "FAILED",
            "HELD_CEILING_BREACH",
        }

        if (
            "FAILED" in statuses
            or any(
                status not in allowed_statuses
                for status in statuses
            )
        ):
            pipeline_status = "FAILED"

        elif "HELD_CEILING_BREACH" in statuses:
            pipeline_status = "HELD_CEILING_BREACH"

        else:
            pipeline_status = "SUCCESS"

        db.commit()

        return {
            "status": pipeline_status,
            "report": report.model_dump(),
        }

    except Exception as e:
        db.rollback()
        raise HTTPException(
            status_code=500,
            detail=str(e),
        )



@router.post("/activate-singletons")
def activate_singletons(
    payload: ActivateSingletonsRequest,
    db: Session = Depends(get_db),
):
    """Auto-activate distinct/singleton records into 1-to-1 Canonical Entities."""
    activator = CanonicalActivationService()
    try:
        res = activator.activate_singletons(
            session=db,
            entity_type=payload.entity_pool,
            source_system_codes=payload.source_system_codes,
        )
        db.commit()
        return {
            "status": "SUCCESS",
            "summary": res.model_dump(),
        }
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/resolve-contacts")
def resolve_contacts_to_accounts(
    db: Session = Depends(get_db),
):
    """Resolve all contacts' company affiliations against approved Canonical Accounts."""
    resolver = ContactAccountResolver()
    try:
        results = resolver.resolve_contacts(db)
        db.commit()
        return {
            "status": "SUCCESS",
            "total_contacts_resolved": len(results),
            "results": [r.model_dump() for r in results],
        }
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/golden-records")
def consolidate_golden_records(
    entity_type: Optional[str] = None,
    db: Session = Depends(get_db),
):
    """Execute field-level survivorship to build Golden Records."""
    golden_svc = GoldenRecordService()
    try:
        summaries = golden_svc.consolidate_all_entities(db, entity_type=entity_type)
        db.commit()
        return {
            "status": "SUCCESS",
            "entities_consolidated": len(summaries),
            "summaries": [s.model_dump() for s in summaries],
        }
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/export")
def export_three_files(
    export_dir: str = "data/export",
    db: Session = Depends(get_db),
):
    """Produce the 3 mandatory output files and reconciliation report."""
    export_svc = CanonicalExportService(export_dir=export_dir)
    try:
        report = export_svc.execute_complete_export(db)
        db.commit()
        return {
            "status": "SUCCESS",
            "export_job_id": report.export_job_id,
            "job_code": report.job_code,
            "output_directory": report.output_directory,
            "files": [f.model_dump() for f in report.exported_files],
            "reconciliation": report.reconciliation.model_dump(),
        }
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/downloads")
def get_available_downloads(export_dir: str = "data/export"):
    """Returns downloadable metadata and API URLs for the 3 frontend download buttons."""
    exp_path = Path(export_dir)
    f1_path = exp_path / "account_crosswalk_A_B.csv"
    f2_path = exp_path / "contact_account_mapping.csv"
    f3_path = exp_path / "songnhat_full_process_report.pdf"

    return {
        "status": "SUCCESS",
        "description": "3 nút tải xuống kết quả đầu ra chính thức theo yêu cầu RFP SongNhat CRM",
        "buttons": [
            {
                "button_id": "btn_download_account_crosswalk",
                "label": "Tải xuống Account Crosswalk (CSV)",
                "file_name": "account_crosswalk_A_B.csv",
                "download_url": "/api/canonical/download/account-crosswalk",
                "format": "CSV",
                "columns": 18,
                "exists": f1_path.exists(),
                "size_bytes": f1_path.stat().st_size if f1_path.exists() else 0,
                "description": "Ánh xạ toàn bộ Doanh nghiệp CRM_A & CRM_B sang Canonical Account ID (18 cột)",
            },
            {
                "button_id": "btn_download_contact_mapping",
                "label": "Tải xuống Contact Account Mapping (CSV)",
                "file_name": "contact_account_mapping.csv",
                "download_url": "/api/canonical/download/contact-account-mapping",
                "format": "CSV",
                "columns": 21,
                "exists": f2_path.exists(),
                "size_bytes": f2_path.stat().st_size if f2_path.exists() else 0,
                "description": "Kết quả trùng Contact C↔C & Liên kết nơi công tác sang Canonical Account ID (21 cột)",
            },
            {
                "button_id": "btn_download_process_pdf",
                "label": "Tải xuống Hồ sơ Hợp nhất & Bằng chứng (PDF)",
                "file_name": "songnhat_full_process_report.pdf",
                "download_url": "/api/canonical/download/process-report-pdf",
                "format": "PDF",
                "chapters": 11,
                "exists": f3_path.exists(),
                "size_bytes": f3_path.stat().st_size if f3_path.exists() else 0,
                "description": "Hồ sơ thẩm định toàn diện quá trình hợp nhất thực thể & dữ liệu vàng (11 Chương)",
            },
        ],
    }


@router.get("/download/account-crosswalk")
def download_account_crosswalk(export_dir: str = "data/export"):
    """Nút 1: Tải xuống file account_crosswalk_A_B.csv."""
    path = Path(export_dir) / "account_crosswalk_A_B.csv"
    if not path.exists():
        raise HTTPException(status_code=404, detail="File account_crosswalk_A_B.csv chưa được xuất. Hãy chạy /canonical/export trước.")
    return FileResponse(
        path=str(path.resolve()),
        filename="account_crosswalk_A_B.csv",
        media_type="text/csv",
    )


@router.get("/download/contact-account-mapping")
def download_contact_account_mapping(export_dir: str = "data/export"):
    """Nút 2: Tải xuống file contact_account_mapping.csv."""
    path = Path(export_dir) / "contact_account_mapping.csv"
    if not path.exists():
        raise HTTPException(status_code=404, detail="File contact_account_mapping.csv chưa được xuất. Hãy chạy /canonical/export trước.")
    return FileResponse(
        path=str(path.resolve()),
        filename="contact_account_mapping.csv",
        media_type="text/csv",
    )


@router.get("/download/process-report-pdf")
def download_process_report_pdf(export_dir: str = "data/export"):
    """Nút 3: Tải xuống file songnhat_full_process_report.pdf."""
    path = Path(export_dir) / "songnhat_full_process_report.pdf"
    if not path.exists():
        raise HTTPException(status_code=404, detail="File songnhat_full_process_report.pdf chưa được xuất. Hãy chạy /canonical/export trước.")
    return FileResponse(
        path=str(path.resolve()),
        filename="songnhat_full_process_report.pdf",
        media_type="application/pdf",
    )


@router.get("/entities")
def get_canonical_entities(
    entity_type: Optional[str] = None,
    status: Optional[str] = "ACTIVE",
    limit: int = 50,
    db: Session = Depends(get_db),
):
    """List Canonical Entities with their membership count."""
    query = db.query(CanonicalEntity)
    if entity_type:
        query = query.filter(CanonicalEntity.entity_type == entity_type)
    if status:
        query = query.filter(CanonicalEntity.status == status)

    entities = query.limit(limit).all()
    results = []
    for e in entities:
        mem_count = (
            db.query(CanonicalMembership)
            .filter(CanonicalMembership.canonical_entity_id == e.id)
            .count()
        )
        results.append({
            "id": str(e.id),
            "canonical_code": e.canonical_code,
            "entity_type": e.entity_type,
            "status": e.status,
            "membership_count": mem_count,
            "created_at": e.created_at.isoformat() if e.created_at else None,
        })
    return {"total": len(results), "entities": results}
