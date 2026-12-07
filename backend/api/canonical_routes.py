"""RESTful API Endpoints for Milestone P2.5 - Canonical Entity & Three-File Pipeline.

Module: backend.api.canonical_routes
Prefix: /canonical
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional
from fastapi import APIRouter, Depends, HTTPException, Query, UploadFile, File
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from backend.canonical.activation_service import CanonicalActivationService
from backend.canonical.contact_account_resolver import ContactAccountResolver
from backend.canonical.export_service import EXPORT_GOVERNANCE_UNAVAILABLE
from backend.canonical.golden_record_service import GoldenRecordService
from backend.canonical.intake_service import IntakeService
from backend.canonical.matching_pipeline_service import CanonicalMatchingPipelineService
from backend.database import get_db
from backend.models.canonical import CanonicalEntity, CanonicalMembership

router = APIRouter(prefix="/canonical", tags=["Canonical & Three-File Export API"])


class IngestFileRequest(BaseModel):
    file_path: str
    source_code: str  # CRM_A, CRM_B, CRM_C
    entity_pool: str  # ACCOUNT, CONTACT


class ActivateSingletonsRequest(BaseModel):
    entity_pool: str  # ACCOUNT, CONTACT
    source_system_codes: Optional[List[str]] = None


@router.post("/ingest")
def ingest_source_file(
    payload: IngestFileRequest,
    db: Session = Depends(get_db),
):
    """Ingest and validate a source CSV file with row-level categorization."""
    intake = IntakeService()
    try:
        report = intake.ingest_csv_file(
            session=db,
            file_path_or_bytes=payload.file_path,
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
        raise HTTPException(status_code=400, detail=str(e))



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
