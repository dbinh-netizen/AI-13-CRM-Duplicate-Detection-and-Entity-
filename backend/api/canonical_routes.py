"""RESTful API Endpoints for Milestone P2.5 - Canonical Entity & Three-File Pipeline.

Module: backend.api.canonical_routes
Prefix: /canonical
"""

from __future__ import annotations

import os
import re
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional, Union
from uuid import UUID
from fastapi import APIRouter, Body, Depends, Header, HTTPException, Query, Security, UploadFile, File, Form, status
from fastapi.responses import FileResponse
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import inspect
from sqlalchemy.orm import Session

from backend.api.canonical_schemas import (
    CanonicalActivationRequest,
    CanonicalActivationResponse,
    CanonicalEntityDetailResponse,
    CanonicalEntityListResponse,
    CanonicalProvenanceResponse,
    OperationalIdentityLookupResponse,
    RegistryErrorEnvelope,
    RegistryValidationEnvelope,
    SourceRecordLinksResponse,
    SourceToCanonicalMappingResponse,
    TemporalCrosswalkResponse,
    TemporalCrosswalkRowView,
    VersionedExportArtifactView,
    VersionedExportListResponse,
    VersionedExportManifestResponse,
    VersionedExportRequest,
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
from backend.canonical.export_service import (
    CanonicalExportService,
    EXPORT_ALLOWED_PERMISSIONS,
    EXPORT_GOVERNANCE_UNAVAILABLE,
    FORBIDDEN_AUDIENCE_TOKENS,
    VersionedExportManifestView,
)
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
from backend.canonical.reversal_persistence import (
    ReversalAuthorizationError,
    ReversalConflictError,
    ReversalNotFoundError,
    ReversalValidationError,
    TemporalReversalPersistence,
)
from backend.database import get_db
from backend.models.access_control import UserSecurityState
from backend.review.evidence_snapshot import verify_active_db_user
from backend.review.security import UserContext, bearer_scheme, decode_access_token, get_current_user

router = APIRouter(prefix="/canonical", tags=["Canonical & Three-File Export API"])
registry_service = CanonicalRegistryService()
reversal_persistence = TemporalReversalPersistence()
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
        db_user, roles, perms = verify_active_db_user(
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
    bind = db.get_bind()
    if bind is not None and inspect(bind).has_table(UserSecurityState.__tablename__):
        sec_state = db.get(UserSecurityState, db_user.id, populate_existing=True)
        if sec_state is not None and sec_state.revoked_at is not None:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={
                    "code": "ACTOR_REVOKED",
                    "message": f"Actor user '{db_user.username}' has been revoked via user_security_states (SEC 02).",
                },
            )
    return db_user, roles, perms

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


def _resolve_safe_export_dir(raw_dir: str) -> Path:
    """Restrict export directory to permitted server data directories (and pytest tmp_path in tests)."""
    if not raw_dir or "\x00" in raw_dir:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "EXPORT_GOVERNANCE_UNAVAILABLE", "message": EXPORT_GOVERNANCE_UNAVAILABLE},
        )
    candidate = Path(raw_dir)
    if not candidate.is_absolute():
        candidate = Path(__file__).resolve().parents[2] / candidate
    try:
        resolved = candidate.resolve()
    except (OSError, RuntimeError, ValueError):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "EXPORT_GOVERNANCE_UNAVAILABLE", "message": EXPORT_GOVERNANCE_UNAVAILABLE},
        )

    allowed_roots: List[Path] = [_ALLOWED_DEFAULT_DATA_DIR]
    extra_dirs = os.getenv("EXPORT_ALLOWED_DIRS", "").strip()
    if extra_dirs:
        for raw_item in extra_dirs.split(os.pathsep):
            clean_item = raw_item.strip()
            if clean_item:
                allowed_roots.append(Path(clean_item).resolve())
    if os.getenv("PYTEST_CURRENT_TEST"):
        allowed_roots.append(Path(tempfile.gettempdir()).resolve())

    if not any(resolved.is_relative_to(root) for root in allowed_roots):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "EXPORT_GOVERNANCE_UNAVAILABLE", "message": EXPORT_GOVERNANCE_UNAVAILABLE},
        )
    return resolved


def _authorize_export_caller_403(
    db: Session,
    bearer_creds: Optional[HTTPAuthorizationCredentials],
    authorization: Optional[str],
):
    """Fail-closed export authentication & RBAC helper returning HTTP 403 for unverified/unauthenticated requests."""
    raw_auth = authorization
    if not raw_auth and bearer_creds is not None:
        raw_auth = f"{bearer_creds.scheme} {bearer_creds.credentials}"
    if not raw_auth:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "EXPORT_GOVERNANCE_UNAVAILABLE", "message": EXPORT_GOVERNANCE_UNAVAILABLE},
        )
    scheme, _, token = raw_auth.partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "EXPORT_GOVERNANCE_UNAVAILABLE", "message": EXPORT_GOVERNANCE_UNAVAILABLE},
        )
    try:
        payload = decode_access_token(token)
        user_id = payload["sub"]
    except Exception:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "EXPORT_GOVERNANCE_UNAVAILABLE", "message": EXPORT_GOVERNANCE_UNAVAILABLE},
        )

    try:
        db_user, roles, perms = verify_active_db_user(
            session=db,
            user_id=user_id,
            required_roles={"DATA_STEWARD", "APPROVER", "AUDITOR"},
            required_permissions=EXPORT_ALLOWED_PERMISSIONS,
        )
    except PermissionError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "EXPORT_GOVERNANCE_UNAVAILABLE", "message": str(exc)},
        )
    if "ADMINISTRATOR" in roles:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "ADMINISTRATOR_EXPORT_FORBIDDEN",
                "message": "SEC 01: ADMINISTRATOR role is prohibited from generating or downloading exports.",
            },
        )
    bind = db.get_bind()
    if bind is not None and inspect(bind).has_table(UserSecurityState.__tablename__):
        sec_state = db.get(UserSecurityState, db_user.id, populate_existing=True)
        if sec_state is not None and sec_state.revoked_at is not None:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={
                    "code": "ACTOR_REVOKED",
                    "message": f"Export actor '{db_user.username}' has been revoked via user_security_states (SEC 02).",
                },
            )
    return db_user, roles, perms


def _handle_export_service_exception(exc: Exception) -> HTTPException:
    if isinstance(exc, ReversalAuthorizationError):
        code = "ACCESS_LABEL_RESTRICTED" if exc.code == "RESTRICTED_ACCESS_LABEL" else exc.code
        return HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": code, "message": exc.message},
        )
    if isinstance(exc, ReversalNotFoundError):
        return HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": exc.code, "message": exc.message},
        )
    if isinstance(exc, ReversalConflictError):
        return HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": exc.code, "message": exc.message},
        )
    if isinstance(exc, ReversalValidationError):
        if exc.code == "INVALID_PERMITTED_AUDIENCE":
            return HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={"code": exc.code, "message": exc.message},
            )
        return HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"code": exc.code, "message": exc.message},
        )
    raise exc


def _to_export_manifest_response(view: VersionedExportManifestView) -> VersionedExportManifestResponse:
    """Adapt VersionedExportManifestView to both RFP Annex C and FE KAN-94 response fields."""
    mapping_version_strings = [
        f"{mv.source_system_code}:{mv.source_key}@v{mv.version_number if mv.version_number is not None else '?'}->{mv.canonical_code}"
        for mv in view.mapping_versions
    ]
    source_coverage_strings = [
        f"{sc.source_system_code}({sc.entity_type}: {sc.exported_usable_records}/{sc.authorized_active_records})"
        for sc in view.source_coverage
    ]

    superseded_reason: Optional[str] = None
    if view.supersession_deltas:
        superseded_reason = "; ".join(
            f"{d.change_type}: {d.reason}" for d in view.supersession_deltas
        )
    elif view.is_superseded:
        superseded_reason = (
            f"Superseded by export job {view.superseded_by_job_id}"
            if view.superseded_by_job_id
            else "Superseded by subsequent export or mapping correction"
        )

    artifact_views = [
        VersionedExportArtifactView(
            file_name=a.file_name,
            row_count=a.row_count,
            file_size_bytes=a.file_size_bytes,
            file_checksum=a.file_checksum,
            headers=list(a.headers),
        )
        for a in view.artifacts
    ]

    has_download = bool(artifact_views or view.file_path)
    download_url = f"/api/canonical/download/jobs/{view.export_job_id}" if has_download else None
    artifact_urls: Dict[str, str] = {}
    for a in artifact_views:
        if a.file_name == "account_crosswalk_A_B.csv":
            artifact_urls[a.file_name] = f"/api/canonical/download/jobs/{view.export_job_id}?artifact=account_crosswalk"
        elif a.file_name == "contact_account_mapping.csv":
            artifact_urls[a.file_name] = f"/api/canonical/download/jobs/{view.export_job_id}?artifact=contact_account_mapping"

    return VersionedExportManifestResponse(
        export_id=view.job_code,
        id=view.export_job_id,
        export_job_id=view.export_job_id,
        job_code=view.job_code,
        export_type=view.export_type,
        entity_pool=view.entity_pool,  # type: ignore[arg-type]
        export_status=view.status,
        status=view.status,
        creation_time=view.created_at,
        created_at=view.created_at,
        completed_at=view.completed_at,
        extraction_time=view.extraction_at,
        extraction_at=view.extraction_at,
        permitted_audience=view.permitted_audience,
        requested_by=view.requested_by,
        total_items_exported=view.total_items_exported,
        unresolved_count=view.unresolved_count,
        held_excluded_count=view.held_excluded_count,
        stale_excluded_count=view.stale_excluded_count,
        is_superseded=view.is_superseded,
        superseded_status="SUPERSEDED" if view.is_superseded else "ACTIVE",
        superseded_by_job_id=view.superseded_by_job_id,
        superseded_items_count=view.superseded_items_count,
        superseded_reason=superseded_reason,
        mapping_versions=mapping_version_strings,
        source_coverage=source_coverage_strings,
        mapping_version_entries=[mv.model_dump() for mv in view.mapping_versions],
        source_coverage_entries=[sc.model_dump() for sc in view.source_coverage],
        supersession_deltas=[d.model_dump() for d in view.supersession_deltas],
        artifacts=artifact_views,
        download_url=download_url,
        artifact_download_urls=artifact_urls,
        file_checksum=view.file_checksum,
    )


@router.post(
    "/export",
    response_model=VersionedExportManifestResponse,
    summary="[PROPOSED_W09] Create governed Versioned Crosswalk Export snapshot & artifacts",
    description=(
        "Creates an immutable per-job Versioned ExportJob + ExportManifestItem snapshot + CSV artifacts "
        "(account_crosswalk_A_B.csv / contact_account_mapping.csv) under SEC 01-03 governance. "
        "Fail-closed (403) when unauthenticated, revoked, ADMINISTRATOR, missing UserAccessScope(can_export=True), "
        "or using forbidden/unverified permitted_audience."
    ),
)
def export_three_files(
    payload: Optional[VersionedExportRequest] = Body(default=None),
    export_dir: str = Query(default="data/export"),
    permitted_audience: Optional[str] = Query(default=None),
    bearer_creds: Optional[HTTPAuthorizationCredentials] = Security(bearer_scheme),
    authorization: Optional[str] = Header(None, include_in_schema=False),
    db: Session = Depends(get_db),
):
    """Create a governed versioned export snapshot with per-job immutable CSV artifacts."""
    db_user, _, _ = _authorize_export_caller_403(db, bearer_creds, authorization)
    safe_dir = _resolve_safe_export_dir(export_dir)

    req = payload or VersionedExportRequest()
    if not req.approved_only or not req.exclude_held_and_stale:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "code": "GOVERNED_EXPORT_FILTERS_REQUIRED",
                "message": "Governed export requires approved_only=true and exclude_held_and_stale=true.",
            },
        )

    effective_audience = (
        permitted_audience if permitted_audience is not None else req.permitted_audience
    ).strip()
    if effective_audience.upper() in FORBIDDEN_AUDIENCE_TOKENS:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "EXPORT_GOVERNANCE_UNAVAILABLE",
                "message": EXPORT_GOVERNANCE_UNAVAILABLE,
            },
        )

    svc = CanonicalExportService(export_dir=safe_dir)
    try:
        view = svc.create_versioned_export_snapshot(
            db,
            actor_user_id=db_user.id,
            actor_username=db_user.username,
            permitted_audience=effective_audience,
            entity_pool=req.entity_pool,
            job_code=req.job_code,
            supersede_previous_job_id=req.supersede_previous_job_id,
            write_csv_artifacts=True,
            enforce_verified_audience=True,
        )
        db.commit()
        return _to_export_manifest_response(view)
    except Exception as exc:
        db.rollback()
        raise _handle_export_service_exception(exc)


@router.get(
    "/downloads",
    response_model=VersionedExportListResponse,
    summary="[PROPOSED_W09] List governed Versioned Export Manifests within caller scope",
)
def get_available_downloads(
    export_dir: str = Query(default="data/export"),
    permitted_audience: Optional[str] = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    bearer_creds: Optional[HTTPAuthorizationCredentials] = Security(bearer_scheme),
    authorization: Optional[str] = Header(None, include_in_schema=False),
    db: Session = Depends(get_db),
):
    """List governed ExportJob manifests strictly scoped to caller's UserAccessScope(can_export=True)."""
    db_user, _, _ = _authorize_export_caller_403(db, bearer_creds, authorization)
    if permitted_audience is not None and permitted_audience.strip().upper() in FORBIDDEN_AUDIENCE_TOKENS:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "EXPORT_GOVERNANCE_UNAVAILABLE", "message": EXPORT_GOVERNANCE_UNAVAILABLE},
        )
    safe_dir = _resolve_safe_export_dir(export_dir)
    svc = CanonicalExportService(export_dir=safe_dir)
    try:
        total, views = svc.list_export_manifests_for_actor(
            db,
            actor_user_id=db_user.id,
            permitted_audience=permitted_audience,
            enforce_verified_audience=True,
            limit=limit,
            offset=offset,
        )
        return VersionedExportListResponse(
            total=total,
            limit=limit,
            offset=offset,
            manifests=[_to_export_manifest_response(v) for v in views],
        )
    except Exception as exc:
        raise _handle_export_service_exception(exc)


@router.get(
    "/download/jobs/{export_job_id}",
    summary="[PROPOSED_W09] Download immutable CSV artifact for a specific ExportJob",
)
def download_export_job_artifact(
    export_job_id: UUID,
    artifact: Literal["primary", "account_crosswalk", "contact_account_mapping"] = Query(default="primary"),
    export_dir: str = Query(default="data/export"),
    bearer_creds: Optional[HTTPAuthorizationCredentials] = Security(bearer_scheme),
    authorization: Optional[str] = Header(None, include_in_schema=False),
    db: Session = Depends(get_db),
):
    """Download CSV artifact belonging to a specific ExportJob after scope and checksum verification."""
    db_user, _, _ = _authorize_export_caller_403(db, bearer_creds, authorization)
    safe_dir = _resolve_safe_export_dir(export_dir)
    svc = CanonicalExportService(export_dir=safe_dir)
    try:
        file_path, file_name, checksum, is_superseded = svc.resolve_export_download_artifact(
            db,
            actor_user_id=db_user.id,
            export_job_id=export_job_id,
            artifact_kind=artifact,
            enforce_verified_audience=True,
        )
        return FileResponse(
            path=str(file_path),
            media_type="text/csv; charset=utf-8",
            filename=file_name,
            headers={
                "X-Export-Job-Id": str(export_job_id),
                "X-Export-Checksum-SHA256": checksum,
                "X-Export-Superseded": "true" if is_superseded else "false",
            },
        )
    except Exception as exc:
        raise _handle_export_service_exception(exc)


def _download_latest_governed_csv(
    db: Session,
    *,
    artifact_kind: Literal["account_crosswalk", "contact_account_mapping"],
    export_dir: str,
    permitted_audience: Optional[str],
    bearer_creds: Optional[HTTPAuthorizationCredentials],
    authorization: Optional[str],
):
    db_user, _, _ = _authorize_export_caller_403(db, bearer_creds, authorization)
    if permitted_audience is not None and permitted_audience.strip().upper() in FORBIDDEN_AUDIENCE_TOKENS:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "EXPORT_GOVERNANCE_UNAVAILABLE", "message": EXPORT_GOVERNANCE_UNAVAILABLE},
        )
    safe_dir = _resolve_safe_export_dir(export_dir)
    svc = CanonicalExportService(export_dir=safe_dir)
    try:
        _, views = svc.list_export_manifests_for_actor(
            db,
            actor_user_id=db_user.id,
            permitted_audience=permitted_audience,
            enforce_verified_audience=True,
            limit=50,
            offset=0,
        )
        for v in views:
            if v.status != "COMPLETED" or v.is_superseded:
                continue
            try:
                file_path, file_name, checksum, is_superseded = svc.resolve_export_download_artifact(
                    db,
                    actor_user_id=db_user.id,
                    export_job_id=v.export_job_id,
                    artifact_kind=artifact_kind,
                    enforce_verified_audience=True,
                )
                return FileResponse(
                    path=str(file_path),
                    media_type="text/csv; charset=utf-8",
                    filename=file_name,
                    headers={
                        "X-Export-Job-Id": v.export_job_id,
                        "X-Export-Checksum-SHA256": checksum,
                        "X-Export-Superseded": "true" if is_superseded else "false",
                    },
                )
            except ReversalNotFoundError:
                continue
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "code": "EXPORT_ARTIFACT_NOT_FOUND",
                "message": "No active completed governed export job contains the requested CSV artifact.",
            },
        )
    except HTTPException:
        raise
    except Exception as exc:
        raise _handle_export_service_exception(exc)


@router.get("/download/account-crosswalk")
def download_account_crosswalk(
    export_dir: str = Query(default="data/export"),
    permitted_audience: Optional[str] = Query(default=None),
    bearer_creds: Optional[HTTPAuthorizationCredentials] = Security(bearer_scheme),
    authorization: Optional[str] = Header(None, include_in_schema=False),
    db: Session = Depends(get_db),
):
    return _download_latest_governed_csv(
        db,
        artifact_kind="account_crosswalk",
        export_dir=export_dir,
        permitted_audience=permitted_audience,
        bearer_creds=bearer_creds,
        authorization=authorization,
    )


@router.get("/download/contact-account-mapping")
def download_contact_account_mapping(
    export_dir: str = Query(default="data/export"),
    permitted_audience: Optional[str] = Query(default=None),
    bearer_creds: Optional[HTTPAuthorizationCredentials] = Security(bearer_scheme),
    authorization: Optional[str] = Header(None, include_in_schema=False),
    db: Session = Depends(get_db),
):
    return _download_latest_governed_csv(
        db,
        artifact_kind="contact_account_mapping",
        export_dir=export_dir,
        permitted_audience=permitted_audience,
        bearer_creds=bearer_creds,
        authorization=authorization,
    )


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
    db_user, _, _ = _authorize_canonical_registry_read(db, user)
    try:
        return registry_service.list_entities(
            db,
            entity_type=entity_type,
            status_filter=status_filter,
            actor_user_id=db_user.id,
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
    db_user, _, _ = _authorize_canonical_registry_read(db, user)
    try:
        return registry_service.get_entity_by_code(db, canonical_code, actor_user_id=db_user.id)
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
    db_user, _, _ = _authorize_canonical_registry_read(db, user)
    try:
        return registry_service.get_entity_by_id(db, canonical_id, actor_user_id=db_user.id)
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
    db_user, _, _ = _authorize_canonical_registry_read(db, user)
    try:
        return registry_service.get_entity_provenance(
            db,
            canonical_id,
            field_name=field_name,
            current_only=current_only,
            actor_user_id=db_user.id,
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
    as_of: Optional[datetime] = Query(default=None, description="Optional ISO-8601 UTC timestamp for point-in-time lookup [valid_from, valid_to)"),
    exclude_held_and_stale: bool = Query(default=False, description="Exclude stale SourceRecordVersion or non-ACTIVE endpoints from current usable mapping"),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    user: UserContext = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Resolve source-to-canonical mapping using source_record_id or source natural key tuple."""
    db_user, _, _ = _authorize_canonical_registry_read(db, user)
    try:
        return registry_service.lookup_mappings(
            db,
            source_record_id=source_record_id,
            source_system_code=source_system_code,
            entity_type=entity_type,
            source_key=source_key,
            include_historical=include_historical,
            as_of=as_of,
            exclude_held_and_stale=exclude_held_and_stale,
            actor_user_id=db_user.id,
            limit=limit,
            offset=offset,
        )
    except Exception as exc:
        raise _handle_registry_exception(exc)


@router.get(
    "/lookup",
    response_model=OperationalIdentityLookupResponse,
    summary="[PROPOSED_W09] Operational Identity Lookup (excludes HELD, STALE, and RETRACTED)",
    description=(
        "Resolves usable identity by exactly one selector: source_record_id, "
        "(source_system_code, entity_type, source_key), canonical_entity_id, or canonical_code. "
        "Supports optional as_of UTC timestamp, enforces UserAccessScope (SEC 01-03), excludes HELD and STALE "
        "from current operational resolution, and surfaces RETIRED redirect metadata without auto-following."
    ),
    responses=_CANONICAL_READ_RESPONSES,
)
def lookup_operational_identity(
    source_record_id: Optional[UUID] = Query(default=None),
    source_system_code: Optional[str] = Query(default=None),
    entity_type: Optional[str] = Query(default=None),
    source_key: Optional[str] = Query(default=None),
    canonical_entity_id: Optional[UUID] = Query(default=None),
    canonical_code: Optional[str] = Query(default=None),
    as_of: Optional[datetime] = Query(default=None),
    user: UserContext = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Operational identity lookup backed by TemporalReversalPersistence.resolve_usable_identity."""
    db_user, _, _ = _authorize_canonical_registry_read(db, user)
    try:
        res = reversal_persistence.resolve_usable_identity(
            db,
            source_record_id=source_record_id,
            source_system_code=source_system_code,
            entity_type=entity_type,
            source_key=source_key,
            canonical_entity_id=canonical_entity_id,
            canonical_code=canonical_code,
            as_of=as_of,
            actor_user_id=db_user.id,
            allow_unscoped_default=True,
        )
        return OperationalIdentityLookupResponse(
            lookup_mode=res.lookup_mode,  # type: ignore[arg-type]
            as_of=res.as_of,
            resolution_state=res.resolution_state,
            is_usable=res.is_usable,
            is_held=res.is_held,
            is_stale=res.is_stale,
            source_record_id=res.source_record_id,
            source_system_code=res.source_system_code,
            entity_type=res.entity_type,  # type: ignore[arg-type]
            source_key=res.source_key,
            current_source_record_version_id=res.current_source_record_version_id,
            membership_id=res.membership_id,
            canonical_entity_id=res.canonical_entity_id,
            canonical_code=res.canonical_code,
            canonical_status=res.canonical_status,  # type: ignore[arg-type]
            pinned_source_record_version_id=res.pinned_source_record_version_id,
            review_decision_id=res.review_decision_id,
            valid_from=res.valid_from,
            valid_to=res.valid_to,
            redirect_to_canonical_id=res.redirect_to_canonical_id,
            redirect_to_canonical_code=res.redirect_to_canonical_code,
            retired_at=res.retired_at,
            retirement_reason=res.retirement_reason,
            active_usable_member_count=res.active_usable_member_count,
        )
    except (ReversalAuthorizationError, ReversalValidationError, ReversalNotFoundError, ReversalConflictError) as exc:
        raise _handle_export_service_exception(exc)


@router.get(
    "/crosswalk",
    response_model=TemporalCrosswalkResponse,
    summary="[PROPOSED_W09] Query current or point-in-time (as_of) usable temporal crosswalk",
    description=(
        "Returns paginated usable SourceRecord -> CanonicalEntity crosswalk mappings at current state or as_of "
        "under half-open [valid_from, valid_to) semantics. Enforces UserAccessScope (SEC 01-03) across both rows "
        "and authorized_unresolved_count, and excludes HELD, STALE, and RETRACTED links."
    ),
    responses={k: v for k, v in _CANONICAL_READ_RESPONSES.items() if k in (401, 403, 422)},
)
def get_temporal_crosswalk(
    entity_type: Optional[str] = Query(default=None, description="Optional pool filter: ACCOUNT or CONTACT"),
    source_system_code: Optional[str] = Query(default=None, description="Optional SourceSystem.source_code filter"),
    as_of: Optional[datetime] = Query(default=None, description="Optional ISO-8601 UTC timestamp for point-in-time crosswalk"),
    limit: int = Query(default=200, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    user: UserContext = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Query current or historical temporal crosswalk strictly within caller's UserAccessScope."""
    db_user, _, _ = _authorize_canonical_registry_read(db, user)
    try:
        page = reversal_persistence.query_temporal_crosswalk(
            db,
            entity_type=entity_type,
            source_system_code=source_system_code,
            as_of=as_of,
            actor_user_id=db_user.id,
            allow_unscoped_default=True,
            limit=limit,
            offset=offset,
        )
        return TemporalCrosswalkResponse(
            as_of=page.as_of,
            entity_type=page.entity_type,  # type: ignore[arg-type]
            source_system_code=page.source_system_code,
            total_usable_rows=page.total_usable_rows,
            authorized_unresolved_count=page.authorized_unresolved_count,
            held_excluded_count=page.held_excluded_count,
            stale_excluded_count=page.stale_excluded_count,
            limit=page.limit,
            offset=page.offset,
            rows=[
                TemporalCrosswalkRowView(
                    source_record_id=row.source_record_id,
                    source_system_code=row.source_system_code,
                    entity_type=row.entity_type,  # type: ignore[arg-type]
                    source_key=row.source_key,
                    membership_id=row.membership_id,
                    canonical_entity_id=row.canonical_entity_id,
                    canonical_code=row.canonical_code,
                    canonical_status=row.canonical_status,  # type: ignore[arg-type]
                    membership_status=row.membership_status,  # type: ignore[arg-type]
                    pinned_source_record_version_id=row.pinned_source_record_version_id,
                    current_source_record_version_id=row.current_source_record_version_id,
                    review_decision_id=row.review_decision_id,
                    valid_from=row.valid_from,
                    valid_to=row.valid_to,
                )
                for row in page.rows
            ],
        )
    except (ReversalAuthorizationError, ReversalValidationError, ReversalNotFoundError, ReversalConflictError) as exc:
        raise _handle_export_service_exception(exc)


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
    db_user, _, _ = _authorize_canonical_registry_read(db, user)
    try:
        return registry_service.get_source_record_links(
            db,
            source_record_id,
            status_filter=status_filter,
            include_historical=include_historical,
            actor_user_id=db_user.id,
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
