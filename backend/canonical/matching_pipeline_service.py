"""Multi-step Matching Pipeline Service for Milestone P2.5.

Sub-milestone: P2.5 - STEP 2 & STEP 3 MATCHING ORCHESTRATION
Module: backend.canonical.matching_pipeline_service

Coordinates the 4 discrete matching runs across the 3 ingested data sources:
1. Account Internal A (A ↔ A): Detect duplicates strictly within CRM_A.
2. Account Internal B (B ↔ B): Detect duplicates strictly within CRM_B.
3. Account Cross-Source (A ↔ B): Detect duplicates between CRM_A and CRM_B.
4. Contact Internal C (C ↔ C): Detect duplicates strictly within CRM_C.

Pool segregation:
- ACCOUNT pool (CRM_A, CRM_B) and CONTACT pool (CRM_C) are NEVER mixed in duplicate detection.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Set, Tuple, Union

from pydantic import BaseModel, Field
from sqlalchemy import select, and_
from sqlalchemy.orm import Session

from backend.canonical.name_utils import first_valid_name
from backend.matching.blocking_engine import (
    EntityPool,
    IdentifierItem,
    SourceRecordInput,
    clean_address_tokens,
    clean_email_address,
    clean_phone_number,
    clean_tax_id,
    clean_vietnamese_company_name,
    extract_tax_root,
    remove_vietnamese_accents,
)
from backend.matching.matching_engine import (
    MatchingEngine,
    MatchingPipelineResult,
    MatchingRunRequest,
    MatchingRunType,
)
from backend.models.intake import (
    ImportBatch,
    SourceRecord,
    SourceRecordVersion,
    SourceSystem,
)
from backend.services.intake_processor import canonical_csv_validation_view

logger = logging.getLogger(__name__)


def build_source_record_input(
    record: SourceRecord,
    system_code: str,
    latest_version: Optional[SourceRecordVersion] = None,
    *,
    canonical_csv: bool = False,
) -> SourceRecordInput:
    """Transform a database SourceRecord into a normalized SourceRecordInput."""
    if latest_version is not None and latest_version.source_record_id != record.id:
        raise ValueError("Source version does not belong to the matching record")
    # Use the selected snapshot for the same existing normalization and scoring path.
    raw_payload = (latest_version.raw_payload if latest_version is not None else record.record_payload) or {}
    payload = raw_payload
    if canonical_csv:
        payload = canonical_csv_validation_view(payload)
    pool = record.entity_type.upper()

    identifiers: List[IdentifierItem] = []

    if pool == "ACCOUNT":
        raw_name = first_valid_name(
            payload.get("legal_name"),
            payload.get("company_name"),
            payload.get("primary_name"),
            payload.get("name"),
        )
        tax_code_raw = payload.get("tax_code") or payload.get("tax_id") or ""
        cleaned_tax = clean_tax_id(tax_code_raw)
        tax_root = extract_tax_root(cleaned_tax)
        if cleaned_tax:
            identifiers.append(
                IdentifierItem(
                    identifier_type="TAX_ID",
                    identifier_value=cleaned_tax,
                    is_primary=True,
                    entity_level=payload.get("entity_subtype") or payload.get("entity_type") or "COMPANY",
                )
            )

        phone_raw = payload.get("phone") or payload.get("phone_number") or ""
        clean_phone = clean_phone_number(phone_raw)
        if clean_phone:
            identifiers.append(
                IdentifierItem(
                    identifier_type="PHONE",
                    identifier_value=clean_phone,
                    is_primary=False,
                )
            )

        email_raw = payload.get("email") or payload.get("contact_email") or ""
        clean_email = clean_email_address(email_raw)
        if clean_email:
            identifiers.append(
                IdentifierItem(
                    identifier_type="EMAIL",
                    identifier_value=clean_email,
                    is_primary=False,
                )
            )

        address_raw = payload.get("address") or payload.get("street_address") or ""
        address_clean = clean_address_tokens(address_raw)
        normalized_name = clean_vietnamese_company_name(raw_name)

        return SourceRecordInput(
            source_record_id=str(record.id),
            source_system_code=system_code,
            entity_type="ACCOUNT",
            entity_subtype=record.entity_subtype,
            entity_level=record.entity_level,
            source_key=record.source_key,
            version_id=str(latest_version.id) if latest_version else None,
            version_number=latest_version.version_number if latest_version else 1,
            raw_payload=raw_payload,
            identifiers=identifiers,
            tax_code=cleaned_tax if cleaned_tax else None,
            tax_code_root=tax_root if tax_root else None,
            primary_name=raw_name,
            normalized_name=normalized_name,
            name_tokens=normalized_name.split() if normalized_name else [],
            phone_clean=clean_phone if clean_phone else None,
            phones_clean=[clean_phone] if clean_phone else [],
            email_clean=clean_email if clean_email else None,
            emails_clean=[clean_email] if clean_email else [],
            address_normalized=address_clean if address_clean else None,
            province_city=payload.get("province_city"),
            district=payload.get("district"),
            street_ward=payload.get("street_ward"),
        )
    else:
        # CONTACT pool
        raw_name = first_valid_name(
            payload.get("full_name"),
            payload.get("contact_name"),
            payload.get("name"),
        )
        norm_name = remove_vietnamese_accents(raw_name).strip().upper()

        phone_raw = payload.get("phone") or payload.get("phone_number") or ""
        clean_phone = clean_phone_number(phone_raw)
        if clean_phone:
            identifiers.append(
                IdentifierItem(
                    identifier_type="PHONE",
                    identifier_value=clean_phone,
                    is_primary=True,
                )
            )

        email_raw = payload.get("email") or payload.get("contact_email") or ""
        clean_email = clean_email_address(email_raw)
        if clean_email:
            identifiers.append(
                IdentifierItem(
                    identifier_type="EMAIL",
                    identifier_value=clean_email,
                    is_primary=False,
                )
            )

        return SourceRecordInput(
            source_record_id=str(record.id),
            source_system_code=system_code,
            entity_type="CONTACT",
            entity_subtype=record.entity_subtype,
            entity_level=record.entity_level,
            source_key=record.source_key,
            version_id=str(latest_version.id) if latest_version else None,
            version_number=latest_version.version_number if latest_version else 1,
            raw_payload=raw_payload,
            identifiers=identifiers,
            primary_name=raw_name,
            normalized_name=norm_name,
            name_tokens=norm_name.split() if norm_name else [],
            phone_clean=clean_phone if clean_phone else None,
            phones_clean=[clean_phone] if clean_phone else [],
            email_clean=clean_email if clean_email else None,
            emails_clean=[clean_email] if clean_email else [],
        )


class StepMatchingSummary(BaseModel):
    step_name: str
    run_id: str
    run_code: str
    entity_pool: str
    records_scanned: int
    candidate_pairs_found: int
    duration_seconds: float
    status: str
    run_type: MatchingRunType = MatchingRunType.FULL
    delta_records_count: int = 0
    lost_blocker_count: int = 0


class FullPipelineMatchingReport(BaseModel):
    run_type: MatchingRunType = MatchingRunType.FULL
    pipeline_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    started_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    completed_at: Optional[datetime] = None
    account_internal_a: Optional[StepMatchingSummary] = None
    account_internal_b: Optional[StepMatchingSummary] = None
    account_cross_ab: Optional[StepMatchingSummary] = None
    contact_internal_c: Optional[StepMatchingSummary] = None
    total_candidate_pairs: int = 0
    total_duration_seconds: float = 0.0


class CanonicalMatchingPipelineService:
    """Coordinates the 4 discrete matching runs across CRM_A, CRM_B, and CRM_C."""

    def __init__(self, engine: Optional[MatchingEngine] = None):
        self.engine = engine or MatchingEngine()

    def _fetch_records_for_systems(
        self,
        session: Session,
        system_codes: List[str],
        entity_type: str,
        *,
        current_only: bool = False,
    ) -> List[SourceRecordInput]:
        """Fetch active source records for given system codes and pool."""
        # Query systems
        systems = session.execute(
            select(SourceSystem).where(SourceSystem.source_code.in_(system_codes))
        ).scalars().all()
        if not systems:
            return []

        sys_id_map = {s.id: s.source_code for s in systems}

        records = session.execute(
            select(SourceRecord).where(
                and_(
                    SourceRecord.source_system_id.in_(list(sys_id_map.keys())),
                    SourceRecord.entity_type == entity_type,
                    SourceRecord.status == "ACTIVE",
                )
            )
        ).scalars().all()

        record_inputs: List[SourceRecordInput] = []
        for r in records:
            sys_code = sys_id_map.get(r.source_system_id, "UNKNOWN")
            query = (
                select(SourceRecordVersion, ImportBatch.batch_type)
                .outerjoin(ImportBatch, ImportBatch.id == SourceRecordVersion.import_batch_id)
                .where(SourceRecordVersion.source_record_id == r.id)
            )
            if current_only:
                query = query.where(SourceRecordVersion.is_current.is_(True))
            snapshot = session.execute(query.order_by(SourceRecordVersion.version_number.desc()).limit(1)).first()

            latest_version, batch_type = snapshot if snapshot is not None else (None, None)
            inp = build_source_record_input(r, sys_code, latest_version, canonical_csv=batch_type == "FULL")
            record_inputs.append(inp)

        return record_inputs

    def _run_step(
        self, session: Session, *, scope: str, pool: str, systems: list[str],
        actor_username: str, run_type: MatchingRunType,
    ) -> MatchingPipelineResult:
        incremental = run_type == MatchingRunType.INCREMENTAL
        records = self._fetch_records_for_systems(session, systems, pool, current_only=incremental)
        request = MatchingRunRequest(
            run_code=f"RUN-CANON-{scope}-{uuid.uuid4().hex}",
            entity_pool=pool,
            run_type=run_type,
            source_system_codes=systems,
            actor_username=actor_username,
            canonical_scope=scope,
        )
        if not incremental:
            return self.engine.execute_matching_run(request, records=records, session=session)

        previous_versions = self.engine.service.last_canonical_versions(session, scope)
        changed, unchanged = [], []
        for record in records:
            if record.version_id is not None and previous_versions.get(record.source_record_id) != record.version_id:
                changed.append(record)
            else:
                unchanged.append(record)
        return self.engine.execute_matching_run(
            request, delta_records=changed, existing_records=unchanged, session=session,
        )

    def run_account_internal_a(
        self, session: Session, actor_username: str = "system_canonical_pipeline",
        *, run_type: MatchingRunType = MatchingRunType.FULL,
    ) -> MatchingPipelineResult:
        return self._run_step(session, scope="A-A", pool="ACCOUNT", systems=["CRM_A"],
                              actor_username=actor_username, run_type=run_type)

    def run_account_internal_b(
        self, session: Session, actor_username: str = "system_canonical_pipeline",
        *, run_type: MatchingRunType = MatchingRunType.FULL,
    ) -> MatchingPipelineResult:
        return self._run_step(session, scope="B-B", pool="ACCOUNT", systems=["CRM_B"],
                              actor_username=actor_username, run_type=run_type)

    def run_account_cross_source_ab(
        self, session: Session, actor_username: str = "system_canonical_pipeline",
        *, run_type: MatchingRunType = MatchingRunType.FULL,
    ) -> MatchingPipelineResult:
        return self._run_step(session, scope="A-B", pool="ACCOUNT", systems=["CRM_A", "CRM_B"],
                              actor_username=actor_username, run_type=run_type)

    def run_contact_internal_c(
        self, session: Session, actor_username: str = "system_canonical_pipeline",
        *, run_type: MatchingRunType = MatchingRunType.FULL,
    ) -> MatchingPipelineResult:
        return self._run_step(session, scope="C-C", pool="CONTACT", systems=["CRM_C"],
                              actor_username=actor_username, run_type=run_type)

    def execute_all_matching_steps(
        self,
        session: Session,
        actor_username: str = "system_canonical_pipeline",
        *,
        run_type: MatchingRunType = MatchingRunType.FULL,
    ) -> FullPipelineMatchingReport:
        """Execute all 4 steps in sequential order."""
        report = FullPipelineMatchingReport(run_type=run_type)
        t0 = datetime.now(timezone.utc)

        # 1. A ↔ A
        res_a = self.run_account_internal_a(session, actor_username, run_type=run_type)
        report.account_internal_a = StepMatchingSummary(
            step_name="Account Internal CRM_A (A ↔ A)",
            run_id=res_a.matching_run_id,
            run_code=res_a.run_code,
            entity_pool="ACCOUNT",
            records_scanned=res_a.reconciliation.records_scanned,
            candidate_pairs_found=res_a.total_candidates,
            duration_seconds=res_a.total_duration_seconds,
            status=res_a.status,
            run_type=res_a.run_type,
            delta_records_count=res_a.reconciliation.delta_records_count,
            lost_blocker_count=res_a.reconciliation.lost_blocker_pairs,
        )

        # 2. B ↔ B
        res_b = self.run_account_internal_b(session, actor_username, run_type=run_type)
        report.account_internal_b = StepMatchingSummary(
            step_name="Account Internal CRM_B (B ↔ B)",
            run_id=res_b.matching_run_id,
            run_code=res_b.run_code,
            entity_pool="ACCOUNT",
            records_scanned=res_b.reconciliation.records_scanned,
            candidate_pairs_found=res_b.total_candidates,
            duration_seconds=res_b.total_duration_seconds,
            status=res_b.status,
            run_type=res_b.run_type,
            delta_records_count=res_b.reconciliation.delta_records_count,
            lost_blocker_count=res_b.reconciliation.lost_blocker_pairs,
        )

        # 3. A ↔ B
        res_ab = self.run_account_cross_source_ab(session, actor_username, run_type=run_type)
        report.account_cross_ab = StepMatchingSummary(
            step_name="Account Cross-Source (A ↔ B)",
            run_id=res_ab.matching_run_id,
            run_code=res_ab.run_code,
            entity_pool="ACCOUNT",
            records_scanned=res_ab.reconciliation.records_scanned,
            candidate_pairs_found=res_ab.total_candidates,
            duration_seconds=res_ab.total_duration_seconds,
            status=res_ab.status,
            run_type=res_ab.run_type,
            delta_records_count=res_ab.reconciliation.delta_records_count,
            lost_blocker_count=res_ab.reconciliation.lost_blocker_pairs,
        )

        # 4. C ↔ C
        res_c = self.run_contact_internal_c(session, actor_username, run_type=run_type)
        report.contact_internal_c = StepMatchingSummary(
            step_name="Contact Internal CRM_C (C ↔ C)",
            run_id=res_c.matching_run_id,
            run_code=res_c.run_code,
            entity_pool="CONTACT",
            records_scanned=res_c.reconciliation.records_scanned,
            candidate_pairs_found=res_c.total_candidates,
            duration_seconds=res_c.total_duration_seconds,
            status=res_c.status,
            run_type=res_c.run_type,
            delta_records_count=res_c.reconciliation.delta_records_count,
            lost_blocker_count=res_c.reconciliation.lost_blocker_pairs,
        )

        report.completed_at = datetime.now(timezone.utc)
        report.total_candidate_pairs = (
            res_a.total_candidates
            + res_b.total_candidates
            + res_ab.total_candidates
            + res_c.total_candidates
        )
        report.total_duration_seconds = (report.completed_at - t0).total_seconds()
        return report
