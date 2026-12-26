"""RESTful API Endpoints for Milestone P2.5 - Canonical Entity & Three-File Pipeline.

Module: backend.api.canonical_routes
Prefix: /canonical
"""

from __future__ import annotations

import os
import re
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional, Union
from uuid import UUID
from fastapi import APIRouter, Body, Depends, HTTPException, Query, UploadFile, File, Form, status
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.orm import Session

from backend.api.canonical_schemas import (
    CanonicalActivationRequest,
    CanonicalActivationResponse,
    CanonicalEntityDetailResponse,
    CanonicalEntityListResponse,
    CanonicalProvenanceResponse,
    RegistryErrorEnvelope,
    RegistryValidationEnvelope,
    SourceRecordLinksResponse,
    SourceToCanonicalMappingResponse,
    W08CorrectionActivationResponse,
    W08EntityHistoryResponse,
)
from backend.canonical.activation_api_service import (
    ActivationAuthError,
    ActivationConflictError,
    ActivationNotFoundError,
    ActivationRevokedError,
    ActivationValidationError,
    CanonicalActivationApiService,
)
from backend.canonical.correction_service import (
    CorrectionAuthError,
    CorrectionConflictError,
    CorrectionNotFoundError,
    CorrectionRevokedError,
    CorrectionValidationError,
    W08CorrectionService,
)
from backend.canonical.export_service import EXPORT_GOVERNANCE_UNAVAILABLE
from backend.canonical.intake_service import IntakeService
from backend.canonical.matching_pipeline_service import CanonicalMatchingPipelineService
from backend.matching.matching_engine import MatchingRunType
from backend.canonical.registry_service import (
    CanonicalRegistryService,
    RegistryAccessDeniedError,
    RegistryConflictError,
    RegistryNotFoundError,
    RegistryValidationError,
)
from backend.database import get_db
from backend.review.evidence_snapshot import verify_active_db_user
from backend.review.security import UserContext, get_current_user

router = APIRouter(prefix="/canonical", tags=["Canonical & Three-File Export API"])
registry_service = CanonicalRegistryService()
activation_api_service = CanonicalActivationApiService()
correction_service = W08CorrectionService()

CANONICAL_ACTIVATION_POLICY_UNAVAILABLE = (
    "Canonical activation is unavailable until the W07 Canonical Activation Policy "
    "and DB Registry guardrails are confirmed by BA/DB."
)
CANONICAL_WRITE_POLICY_UNAVAILABLE = (
    "Canonical relationship and golden-record writes via HTTP are unavailable until "
    "W07 Canonical Policy is confirmed by BA/DB."
)


def _verify_canonical_caller(
    db: Session,
    user: UserContext,
    *,
    required_roles: set[str],
    required_permissions: set[str],
    enforce_configured_permissions: bool = False,
):
    try:
        return verify_active_db_user(
            session=db,
            user_id=user.user_id,
            required_roles=required_roles,
            required_permissions=required_permissions,
            enforce_configured_permissions=enforce_configured_permissions,
        )
    except PermissionError as e:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "FORBIDDEN", "message": str(e)},
        )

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
        return status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, {"code": "ROW_LIMIT_EXCEEDED", "message": clean_msg}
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
    summary="Ingest CSV by server path (authenticated, restricted to safe CSV directories)",
    responses={
        200: {"description": "Ingestion report including batch reconciliation counts"},
        400: {"description": "CSV validation, header, encoding, or restricted path error"},
        401: {"description": "Missing or invalid Bearer JWT"},
        403: {"description": "Inactive/revoked user or missing DATA_STEWARD/ADMINISTRATOR privilege"},
        422: {"description": "Request schema validation error"},
        500: {"description": "Internal error (transaction rolled back)"},
    },
)
def ingest_source_file(
    payload: IngestFileRequest,
    user: UserContext = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Ingest and validate a source CSV file with row-level categorization."""
    db_user, _, _ = _verify_canonical_caller(
        db,
        user,
        required_roles={"DATA_STEWARD", "ADMINISTRATOR"},
        required_permissions={"RECORD_EDIT", "DECISION_PROPOSE"},
    )
    intake = IntakeService()
    try:
        safe_path = _resolve_safe_ingest_path(payload.file_path)
        report = intake.ingest_csv_file(
            session=db,
            file_path_or_bytes=safe_path,
            source_code=payload.source_code,
            entity_pool=payload.entity_pool,
            actor_id=db_user.id,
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
            required_permissions={"RECORD_EDIT", "DECISION_PROPOSE"},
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
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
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



@router.post(
    "/match-all",
    summary="Run sequential 4-step matching: A-A, B-B, A-B, C-C (authenticated)",
    responses={
        401: {"description": "Missing or invalid Bearer JWT"},
        403: {"description": "Inactive/revoked user or missing DATA_STEWARD/ADMINISTRATOR privilege"},
    },
)
def run_all_matching_steps(
    user: UserContext = Depends(get_current_user),
    db: Session = Depends(get_db),
    run_type: MatchingRunType = MatchingRunType.FULL,
):
    """Run sequential 4-step matching: A-A, B-B, A-B, C-C."""
    _verify_canonical_caller(
        db,
        user,
        required_roles={"DATA_STEWARD", "ADMINISTRATOR"},
        required_permissions={"RECORD_EDIT", "DECISION_PROPOSE"},
    )

    matcher = CanonicalMatchingPipelineService()

    try:
        report = matcher.execute_all_matching_steps(db, run_type=run_type)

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



@router.post(
    "/activate-singletons",
    summary="Disabled singleton activation endpoint (fail-closed until W07 Activation Policy)",
    responses={
        401: {"description": "Missing or invalid Bearer JWT"},
        403: {"description": "Fail-closed: Unauthorized or Canonical Activation Policy unavailable"},
    },
)
def activate_singletons(
    payload: ActivateSingletonsRequest,
    user: UserContext = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Fail closed until BA/DB confirm the official W07 Canonical Activation Policy."""
    _verify_canonical_caller(
        db,
        user,
        required_roles={"APPROVER", "ADMINISTRATOR"},
        required_permissions={"CANONICAL_MERGE", "ADMIN_ALL"},
        enforce_configured_permissions=True,
    )
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail={
            "code": "CANONICAL_ACTIVATION_POLICY_UNAVAILABLE",
            "message": CANONICAL_ACTIVATION_POLICY_UNAVAILABLE,
        },
    )


@router.post(
    "/resolve-contacts",
    summary="Disabled contact-account resolution write endpoint (fail-closed until W07 Policy)",
    responses={
        401: {"description": "Missing or invalid Bearer JWT"},
        403: {"description": "Fail-closed: Unauthorized or Canonical Policy unavailable"},
    },
)
def resolve_contacts_to_accounts(
    user: UserContext = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Fail closed until BA/DB confirm Canonical Entity Link & Relationship Policy."""
    _verify_canonical_caller(
        db,
        user,
        required_roles={"APPROVER", "ADMINISTRATOR"},
        required_permissions={"CANONICAL_MERGE", "ADMIN_ALL"},
        enforce_configured_permissions=True,
    )
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail={
            "code": "CANONICAL_WRITE_POLICY_UNAVAILABLE",
            "message": CANONICAL_WRITE_POLICY_UNAVAILABLE,
        },
    )


@router.post(
    "/golden-records",
    summary="Disabled golden record consolidation write endpoint (fail-closed until W07 Policy)",
    responses={
        401: {"description": "Missing or invalid Bearer JWT"},
        403: {"description": "Fail-closed: Unauthorized or Canonical Policy unavailable"},
    },
)
def consolidate_golden_records(
    entity_type: Optional[str] = None,
    user: UserContext = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Fail closed until BA/DB confirm Canonical Survivorship & Golden Record Policy."""
    _verify_canonical_caller(
        db,
        user,
        required_roles={"APPROVER", "ADMINISTRATOR"},
        required_permissions={"CANONICAL_MERGE", "ADMIN_ALL"},
        enforce_configured_permissions=True,
    )
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail={
            "code": "CANONICAL_WRITE_POLICY_UNAVAILABLE",
            "message": CANONICAL_WRITE_POLICY_UNAVAILABLE,
        },
    )


@router.post("/export")
def export_three_files(export_dir: str = "data/export"):
    """Fail closed until an authorized export scope and audience can be resolved."""
    raise HTTPException(status_code=403, detail=EXPORT_GOVERNANCE_UNAVAILABLE)


@router.get("/downloads")
def get_available_downloads(export_dir: str = "data/export"):
    raise HTTPException(status_code=403, detail=EXPORT_GOVERNANCE_UNAVAILABLE)


@router.get("/download/account-crosswalk")
def download_account_crosswalk(export_dir: str = "data/export"):
    raise HTTPException(status_code=403, detail=EXPORT_GOVERNANCE_UNAVAILABLE)


@router.get("/download/contact-account-mapping")
def download_contact_account_mapping(export_dir: str = "data/export"):
    raise HTTPException(status_code=403, detail=EXPORT_GOVERNANCE_UNAVAILABLE)


@router.get("/download/process-report-pdf")
def download_process_report_pdf(export_dir: str = "data/export"):
    raise HTTPException(status_code=403, detail=EXPORT_GOVERNANCE_UNAVAILABLE)


def _handle_registry_exception(exc: Exception) -> HTTPException:
    if isinstance(exc, RegistryAccessDeniedError):
        return HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": exc.code, "message": exc.message},
        )
    if isinstance(exc, RegistryNotFoundError):
        return HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": exc.code, "message": exc.message},
        )
    if isinstance(exc, RegistryConflictError):
        return HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": exc.code,
                "message": exc.message,
                "source_record_id": exc.source_record_id,
                "active_membership_ids": exc.active_membership_ids,
            },
        )
    if isinstance(exc, RegistryValidationError):
        return HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"code": exc.code, "message": exc.message},
        )
    raise exc


def _authorize_canonical_registry_read(db: Session, user: UserContext):
    """Strict DB RBAC for W07 Canonical Registry Read-Only APIs.

    Does NOT fall back from missing/revoked RolePermission to role membership,
    and does NOT grant ADMINISTRATOR / ADMIN_ALL unrestricted CRM access.
    """
    return _verify_canonical_caller(
        db,
        user,
        required_roles={"DATA_STEWARD", "APPROVER", "AUDITOR", "ADMINISTRATOR"},
        required_permissions={"RECORD_VIEW", "AUDIT_VIEW"},
    )


_CANONICAL_READ_RESPONSES = {
    401: {"model": RegistryErrorEnvelope, "description": "Missing or invalid Bearer JWT"},
    403: {"model": RegistryErrorEnvelope, "description": "Inactive/revoked user, missing DB permission, or restricted access_label"},
    404: {"model": RegistryErrorEnvelope, "description": "Canonical entity or source record not found"},
    409: {"model": RegistryErrorEnvelope, "description": "Pre-0014 registry integrity conflict (e.g. multiple active memberships)"},
    422: {"model": RegistryValidationEnvelope, "description": "Invalid identifier, enum filter, or lookup parameter combination"},
}


@router.get(
    "/entities",
    response_model=CanonicalEntityListResponse,
    summary="[PROPOSED_W07] List Canonical Entities metadata (read-only)",
    description=(
        "Contract status: PROPOSED_W07 (pending BA/PM access_label matrix confirmation). "
        "Returns safe CanonicalEntity summary metadata filtered by optional entity_type and status. "
        "Authorization and fail-closed access_label filtering apply before count and pagination "
        "uniformly across all roles including ADMINISTRATOR. Sensitive CRM payloads and field values are omitted."
    ),
    responses={k: v for k, v in _CANONICAL_READ_RESPONSES.items() if k in (401, 403, 422)},
)
def get_canonical_entities(
    entity_type: Optional[str] = Query(default=None, description="Optional entity pool filter: ACCOUNT or CONTACT"),
    status_filter: Optional[str] = Query(
        default=None,
        alias="status",
        description="Optional status filter: ACTIVE, MERGED, SPLIT, ARCHIVED, or RETIRED. Empty or whitespace-only values are treated as omitted.",
    ),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    user: UserContext = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """List Canonical Entities summary metadata without exposing sensitive CRM payloads."""
    _authorize_canonical_registry_read(db, user)
    try:
        return registry_service.list_entities(
            db,
            entity_type=entity_type,
            status_filter=status_filter,
            limit=limit,
            offset=offset,
        )
    except Exception as exc:
        raise _handle_registry_exception(exc)


@router.get(
    "/entities/by-code/{canonical_code}",
    response_model=CanonicalEntityDetailResponse,
    summary="[PROPOSED_W07] Get Canonical Entity metadata by canonical_code (read-only)",
    description=(
        "Contract status: PROPOSED_W07. Looks up CanonicalEntity detail metadata by canonical_code "
        "without auto-following redirects and without exposing sensitive CRM field/payload values. "
        "Fail-closed against restricted/unverified access_label records for all roles including ADMINISTRATOR."
    ),
    responses={k: v for k, v in _CANONICAL_READ_RESPONSES.items() if k in (401, 403, 404, 422)},
)
def get_canonical_entity_by_code(
    canonical_code: str,
    user: UserContext = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Retrieve Canonical Entity detail metadata by opaque canonical_code without auto-redirect."""
    _authorize_canonical_registry_read(db, user)
    try:
        return registry_service.get_entity_by_code(db, canonical_code)
    except Exception as exc:
        raise _handle_registry_exception(exc)


@router.get(
    "/entities/{canonical_id}",
    response_model=CanonicalEntityDetailResponse,
    summary="[PROPOSED_W07] Get Canonical Entity metadata by canonical_id (read-only)",
    description=(
        "Contract status: PROPOSED_W07. Looks up CanonicalEntity detail metadata by UUID "
        "without auto-following redirects and without exposing sensitive CRM payloads."
    ),
    responses={k: v for k, v in _CANONICAL_READ_RESPONSES.items() if k in (401, 403, 404, 422)},
)
def get_canonical_entity_by_id(
    canonical_id: UUID,
    user: UserContext = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Retrieve Canonical Entity detail metadata by UUID without auto-redirect."""
    _authorize_canonical_registry_read(db, user)
    try:
        return registry_service.get_entity_by_id(db, canonical_id)
    except Exception as exc:
        raise _handle_registry_exception(exc)


@router.get(
    "/entities/{canonical_id}/provenance",
    response_model=CanonicalProvenanceResponse,
    summary="[PROPOSED_W07] Get Canonical Entity lineage & field provenance metadata (read-only)",
    description=(
        "Contract status: PROPOSED_W07. Returns CanonicalField provenance structure, "
        "CanonicalMembership lineage, verified ReviewDecision references, and scoped AuditEvent metadata. "
        "Omits field_value, competing_values, raw_payload, reviewed_snapshot, and raw audit details_payload."
    ),
    responses={k: v for k, v in _CANONICAL_READ_RESPONSES.items() if k in (401, 403, 404, 422)},
)
def get_canonical_entity_provenance(
    canonical_id: UUID,
    field_name: Optional[str] = Query(default=None, description="Optional CanonicalField field_name filter"),
    current_only: bool = Query(default=True, description="Filter to is_current=True CanonicalField rows"),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    user: UserContext = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Retrieve Canonical Entity field provenance, membership lineage, and scoped governance metadata."""
    _authorize_canonical_registry_read(db, user)
    try:
        return registry_service.get_entity_provenance(
            db,
            canonical_id,
            field_name=field_name,
            current_only=current_only,
            limit=limit,
            offset=offset,
        )
    except Exception as exc:
        raise _handle_registry_exception(exc)


@router.get(
    "/entities/{canonical_id}/history",
    response_model=W08EntityHistoryResponse,
    summary="[PROPOSED_W08] Get PII-redacted Canonical Entity reversal & membership history",
    description=(
        "Requires valid Bearer JWT, active non-revoked user (user_security_states.revoked_at IS NULL), "
        "DB read permission, and fail-closed UserAccessScope across current, historical, and provenance records. "
        "Returns decision_reason only (no decision_rationale) and redacts field_value, raw_payload, and competing_values."
    ),
    responses={k: v for k, v in _CANONICAL_READ_RESPONSES.items() if k in (401, 403, 404, 422)},
)
def get_canonical_entity_history(
    canonical_id: UUID,
    user: UserContext = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    try:
        return correction_service.get_entity_history_safe(
            db,
            canonical_id=canonical_id,
            caller_user_id=user.user_id,
        )
    except CorrectionRevokedError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"code": exc.code, "message": exc.message},
            headers={"WWW-Authenticate": "Bearer"},
        )
    except CorrectionAuthError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": exc.code, "message": exc.message},
        )
    except CorrectionNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": exc.code, "message": exc.message},
        )
    except (CorrectionConflictError, CorrectionValidationError) as exc:
        status_code = (
            status.HTTP_409_CONFLICT
            if isinstance(exc, CorrectionConflictError)
            else status.HTTP_422_UNPROCESSABLE_ENTITY
        )
        raise HTTPException(
            status_code=status_code,
            detail={"code": exc.code, "message": exc.message},
        )


@router.get(
    "/mappings",
    response_model=SourceToCanonicalMappingResponse,
    summary="[PROPOSED_W07] Lookup source-to-canonical mapping (read-only)",
    description=(
        "Contract status: PROPOSED_W07. Resolves active and optionally historical Canonical mapping "
        "by source_record_id OR full (source_system_code, entity_type, source_key). "
        "Rejects incomplete or conflicting parameters (422) and surfaces 409 Conflict if pre-0014 data "
        "contains multiple active memberships for the source record."
    ),
    responses=_CANONICAL_READ_RESPONSES,
)
def get_canonical_mappings(
    source_record_id: Optional[UUID] = Query(default=None, description="SourceRecord UUID (mutually exclusive with tuple)"),
    source_system_code: Optional[str] = Query(default=None, description="SourceSystem.source_code when querying by tuple"),
    entity_type: Optional[str] = Query(default=None, description="ACCOUNT or CONTACT when querying by tuple"),
    source_key: Optional[str] = Query(default=None, description="SourceRecord.source_key when querying by tuple"),
    include_historical: bool = Query(default=False, description="Include SUPERSEDED/RETRACTED/HELD membership links"),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    user: UserContext = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Resolve source-to-canonical mapping using source_record_id or source natural key tuple."""
    _authorize_canonical_registry_read(db, user)
    try:
        return registry_service.lookup_mappings(
            db,
            source_record_id=source_record_id,
            source_system_code=source_system_code,
            entity_type=entity_type,
            source_key=source_key,
            include_historical=include_historical,
            limit=limit,
            offset=offset,
        )
    except Exception as exc:
        raise _handle_registry_exception(exc)


@router.get(
    "/source-records/{source_record_id}/links",
    response_model=SourceRecordLinksResponse,
    summary="[PROPOSED_W07] Get SourceRecord CanonicalMembership link history (read-only)",
    description=(
        "Contract status: PROPOSED_W07. Returns active link and temporal SCD2 membership history for a "
        "SourceRecord, distinguishing pinned, reviewed, matched, and latest source versions while detecting "
        "stale sources since activation and pre-0014 multi-active anomalies."
    ),
    responses=_CANONICAL_READ_RESPONSES,
)
def get_source_record_canonical_links(
    source_record_id: UUID,
    status_filter: Optional[str] = Query(
        default=None,
        alias="status",
        description="Optional membership status filter: USABLE, HELD, SUPERSEDED, or RETRACTED",
    ),
    include_historical: bool = Query(default=True, description="Include historical non-active memberships"),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    user: UserContext = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Retrieve CanonicalMembership link history and version alignment for a SourceRecord."""
    _authorize_canonical_registry_read(db, user)
    try:
        return registry_service.get_source_record_links(
            db,
            source_record_id,
            status_filter=status_filter,
            include_historical=include_historical,
            limit=limit,
            offset=offset,
        )
    except Exception as exc:
        raise _handle_registry_exception(exc)


@router.post(
    "/decisions/{decision_id}/activate",
    response_model=Union[CanonicalActivationResponse, W08CorrectionActivationResponse],
    summary="[PROPOSED_W07 / PROPOSED_W08] Explicit Canonical Activation for W07 Pair or W08 Correction Decision",
    description=(
        "Mutually exclusive W07/W08 Activation Resolver. Routes W07 Pair decisions (DUPLICATE/MERGE) "
        "to CanonicalActivationApiService and W08 Correction decisions (SPLIT/UNLINK) to W08 Batch "
        "Persistence. Rejects cross-branch payloads (422) and branch corruption (409) without mutating DB."
    ),
    responses={
        401: {"model": RegistryErrorEnvelope, "description": "Missing/invalid JWT or revoked user (SEC 02)"},
        403: {"model": RegistryErrorEnvelope, "description": "Unauthorized role, ADMINISTRATOR write denied, self-activation, or missing UserAccessScope"},
        404: {"model": RegistryErrorEnvelope, "description": "ReviewDecision not found"},
        409: {"model": RegistryErrorEnvelope, "description": "Stale state/version, replay mismatch, branch mismatch, or concurrency conflict"},
        422: {"model": RegistryValidationEnvelope, "description": "Invalid payload, cross-branch payload mismatch, or BA rule violation"},
    },
)
def activate_canonical_from_decision(
    decision_id: UUID,
    raw_body: Dict[str, Any] = Body(default_factory=dict),
    user: UserContext = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Explicitly activate canonical entities/memberships or W08 corrections from an APPROVED decision."""
    try:
        return activation_api_service.resolve_and_activate_decision(
            db,
            decision_id=decision_id,
            caller_user_id=user.user_id,
            raw_body=raw_body,
        )
    except ActivationRevokedError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"code": exc.code, "message": exc.message},
            headers={"WWW-Authenticate": "Bearer"},
        )
    except ActivationAuthError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": exc.code, "message": exc.message},
        )
    except ActivationNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": exc.code, "message": exc.message},
        )
    except ActivationConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": exc.code, "message": exc.message},
        )
    except ActivationValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"code": exc.code, "message": exc.message},
        )
    except Exception:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail={
                "code": "CANONICAL_ACTIVATION_INTERNAL_ERROR",
                "message": "Internal error while activating canonical entity links.",
            },
        )
