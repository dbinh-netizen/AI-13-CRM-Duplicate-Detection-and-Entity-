"""Enterprise Data Output Pipeline & Export Service for Milestone P2.5.

Sub-milestone: P2.5 - REVISED DELIVERABLES: 2 CSV CROSSWALKS + 1 COMPREHENSIVE PDF REPORT
Module: backend.canonical.export_service

Exports strictly the 3 mandatory enterprise deliverables:
1. File 1: `account_crosswalk_A_B.csv` (18 columns: A↔A, B↔B, A↔B matching, scope, decisions, approvals)
2. File 2: `contact_account_mapping.csv` (21 columns: C↔C contact matching, affiliation resolution, lineage)
3. File 3: `songnhat_full_process_report.pdf` (11 chapters: executive summary to audit manifest)

Artifact builders prepare manifest rows and checksums. The official export
entry point stays closed until the scope, audience and lineage are verified.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import logging
import os
import re
import shutil
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple, Union
from uuid import UUID

from pydantic import BaseModel, Field
from sqlalchemy import select, and_, or_, func, desc, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from backend.canonical.constants import (
    ACCOUNT_CROSSWALK_A_B_HEADERS,
    ACCOUNT_CROSSWALK_HEADERS,
    CONTACT_ACCOUNT_MAPPING_HEADERS,
    CONTACT_CROSSWALK_HEADERS,
    CanonicalStatus,
    ContactAccountResolutionStatus,
    MembershipStatus,
)
from backend.canonical.contact_account_resolver import ContactResolutionResult
from backend.canonical.pdf_report_service import PdfReportService
from backend.canonical.reversal_persistence import (
    ReversalAuthorizationError,
    ReversalConflictError,
    ReversalNotFoundError,
    ReversalValidationError,
    TemporalReversalPersistence,
)
from backend.canonical.snapshot_transactions import reserve_sqlite_writer
from backend.models.access_control import (
    Permission,
    Role,
    RolePermission,
    User,
    UserAccessScope,
    UserRole,
    UserSecurityState,
)
from backend.models.canonical import (
    CanonicalEntity,
    CanonicalField,
    CanonicalFieldProvenance,
    CanonicalMembership,
    EntityRelationship,
)
from backend.models.governance import (
    AuditEvent,
    ChangedMappingManifest,
    ExportJob,
    ExportManifestItem,
)
from backend.models.intake import BatchRowResult, ImportBatch, SourceRecord, SourceRecordVersion, SourceSystem
from backend.models.review import ReviewDecision

logger = logging.getLogger(__name__)

EXPORT_GOVERNANCE_UNAVAILABLE = "Export is unavailable until scope, permitted audience, and lineage are verified."


class ExportFileResult(BaseModel):
    file_name: str
    file_path: str
    row_count: int
    file_size_bytes: int
    file_checksum: str
    headers: List[str]


class CompleteReconciliationReport(BaseModel):
    generated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    # Intake metrics
    source_files_ingested: int = 0
    total_input_rows: int = 0
    total_rows_accepted: int = 0
    total_rows_quarantined: int = 0
    total_rows_rejected: int = 0
    # Canonical metrics
    canonical_accounts_count: int = 0
    canonical_contacts_count: int = 0
    account_memberships_count: int = 0
    contact_memberships_count: int = 0
    golden_fields_count: int = 0
    # Resolution metrics
    contact_resolutions_total: int = 0
    contact_resolutions_matched: int = 0
    contact_resolutions_unresolved: int = 0
    contact_resolutions_ambiguous: int = 0
    contact_resolutions_conflict: int = 0
    contact_resolutions_pending_review: int = 0
    contact_resolutions_no_affiliation: int = 0
    # Export metrics
    account_crosswalk_exported_rows: int = 0
    contact_crosswalk_exported_rows: int = 0
    contact_account_mapping_exported_rows: int = 0
    reconciliation_balanced: bool = True
    discrepancies: List[str] = Field(default_factory=list)


class ThreeFileOutputReport(BaseModel):
    export_job_id: str
    job_code: str
    output_directory: str
    exported_files: List[ExportFileResult] = Field(default_factory=list)
    reconciliation: CompleteReconciliationReport = Field(default_factory=CompleteReconciliationReport)


def _utc(dt: Optional[datetime]) -> Optional[datetime]:
    """Normalize a naive or offset-aware datetime to UTC."""
    if dt is None:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


EXPORT_ALLOWED_PERMISSIONS = {
    "EXPORT_DATA",
    "CANONICAL_MERGE",
    "CANONICAL_SPLIT",
    "DECISION_APPROVE",
    "AUDIT_VIEW",
}
_OPERATIONAL_EXPORT_PERMISSIONS = {
    "EXPORT_DATA",
    "CANONICAL_MERGE",
    "CANONICAL_SPLIT",
    "DECISION_APPROVE",
}
VERIFIED_EXPORT_AUDIENCES = {"INTERNAL_SALES", "GOVERNANCE_AUDIT", "BI_ANALYTICS"}
FORBIDDEN_AUDIENCE_TOKENS = {"", "*", "ALL", "PUBLIC", "UNVERIFIED", "ANY"}
_SAFE_JOB_CODE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{2,79}$")


class SourceCoverageEntry(BaseModel):
    source_system_code: str
    entity_type: str
    batch_ids: List[str] = Field(default_factory=list)
    batch_codes: List[str] = Field(default_factory=list)
    authorized_active_records: int = 0
    exported_usable_records: int = 0
    latest_extraction_at: Optional[datetime] = None


class MappingVersionEntry(BaseModel):
    canonical_membership_id: str
    source_record_id: str
    source_system_code: str
    source_key: str
    source_record_version_id: Optional[str] = None
    version_number: Optional[int] = None
    canonical_entity_id: str
    canonical_code: str
    review_decision_id: Optional[str] = None
    valid_from: datetime
    is_superseded: bool = False


class ExportSupersessionDelta(BaseModel):
    changed_manifest_id: str
    change_type: str
    source_record_id: str
    old_canonical_entity_id: str
    new_canonical_entity_id: Optional[str] = None
    old_membership_id: str
    new_membership_id: Optional[str] = None
    review_decision_id: Optional[str] = None
    reason: str
    created_at: datetime


class VersionedExportManifestView(BaseModel):
    """RFP Annex C Export Manifest representation backed by export_jobs, export_manifest_items, and changed_mapping_manifests."""

    export_job_id: str
    job_code: str
    export_type: str
    entity_pool: str
    status: str
    created_at: datetime
    completed_at: Optional[datetime] = None
    extraction_at: Optional[datetime] = None
    permitted_audience: str
    requested_by: str
    total_items_exported: int
    unresolved_count: int
    held_excluded_count: int = 0
    stale_excluded_count: int = 0
    is_superseded: bool = False
    superseded_by_job_id: Optional[str] = None
    superseded_items_count: int = 0
    source_coverage: List[SourceCoverageEntry] = Field(default_factory=list)
    mapping_versions: List[MappingVersionEntry] = Field(default_factory=list)
    supersession_deltas: List[ExportSupersessionDelta] = Field(default_factory=list)
    artifacts: List[ExportFileResult] = Field(default_factory=list)
    file_path: Optional[str] = None
    file_checksum: Optional[str] = None


class CanonicalExportService:
    """Manages the generation, verification, and audit trail of 2 CSVs + 1 PDF."""

    def __init__(self, export_dir: Union[str, Path] = "data/export"):
        self.export_dir = Path(export_dir)

    def _get_system_code_map(self, session: Session) -> Dict[UUID, str]:
        systems = session.execute(select(SourceSystem)).scalars().all()
        return {s.id: s.source_code for s in systems}

    def _get_latest_version_map(self, session: Session, record_ids: List[UUID]) -> Dict[UUID, SourceRecordVersion]:
        if not record_ids:
            return {}
        versions = session.execute(
            select(SourceRecordVersion)
            .where(SourceRecordVersion.source_record_id.in_(list(set(record_ids))))
            .order_by(
                SourceRecordVersion.is_current.desc(),
                SourceRecordVersion.version_number.desc(),
            )
            .execution_options(populate_existing=True)
        ).scalars().all()
        res: Dict[UUID, SourceRecordVersion] = {}
        for v in versions:
            if v.source_record_id not in res:
                res[v.source_record_id] = v
        return res

    def _get_versions_by_ids(self, session: Session, version_ids: Sequence[UUID]) -> Dict[UUID, SourceRecordVersion]:
        if not version_ids:
            return {}
        rows = session.execute(
            select(SourceRecordVersion)
            .where(SourceRecordVersion.id.in_(list(set(version_ids))))
            .execution_options(populate_existing=True)
        ).scalars().all()
        return {v.id: v for v in rows}

    def _select_usable_export_memberships(
        self,
        session: Session,
        *,
        entity_type: str,
        exclude_stale: bool = True,
        authorized_record_ids: Optional[Set[UUID]] = None,
    ) -> Tuple[
        List[CanonicalMembership],
        Dict[UUID, SourceRecord],
        Dict[UUID, CanonicalEntity],
        Dict[UUID, SourceRecordVersion],
        Dict[UUID, SourceRecordVersion],
    ]:
        """Select strictly USABLE, open, non-HELD, non-stale memberships on ACTIVE records/entities."""
        preds = [
            CanonicalMembership.entity_type == entity_type,
            CanonicalMembership.status == MembershipStatus.USABLE.value,
            CanonicalMembership.valid_to.is_(None),
        ]
        if authorized_record_ids is not None:
            if not authorized_record_ids:
                return [], {}, {}, {}, {}
            preds.append(CanonicalMembership.source_record_id.in_(list(authorized_record_ids)))

        open_memberships = session.execute(
            select(CanonicalMembership)
            .where(and_(*preds))
            .order_by(CanonicalMembership.created_at, CanonicalMembership.id)
            .execution_options(populate_existing=True)
        ).scalars().all()

        if not open_memberships:
            return [], {}, {}, {}, {}

        record_ids = [m.source_record_id for m in open_memberships]
        records = session.execute(
            select(SourceRecord)
            .where(SourceRecord.id.in_(record_ids))
            .execution_options(populate_existing=True)
        ).scalars().all()
        rec_map = {r.id: r for r in records if r.status == "ACTIVE"}

        canon_ids = [m.canonical_entity_id for m in open_memberships]
        canon_entities = session.execute(
            select(CanonicalEntity)
            .where(CanonicalEntity.id.in_(canon_ids))
            .execution_options(populate_existing=True)
        ).scalars().all()
        canon_map = {c.id: c for c in canon_entities if c.status == CanonicalStatus.ACTIVE.value}

        cur_ver_map = self._get_latest_version_map(session, record_ids)
        pinned_ids = [m.source_record_version_id for m in open_memberships if m.source_record_version_id is not None]
        pinned_ver_map = self._get_versions_by_ids(session, pinned_ids)

        usable_memberships: List[CanonicalMembership] = []
        for m in open_memberships:
            if m.source_record_id not in rec_map or m.canonical_entity_id not in canon_map:
                continue
            cver = cur_ver_map.get(m.source_record_id)
            if exclude_stale and cver is not None and m.source_record_version_id != cver.id:
                continue
            usable_memberships.append(m)

        return usable_memberships, rec_map, canon_map, cur_ver_map, pinned_ver_map

    def _ensure_manifest_item(
        self,
        session: Session,
        *,
        export_job_id: UUID,
        membership: CanonicalMembership,
    ) -> None:
        existing = session.execute(
            select(ExportManifestItem.id).where(
                and_(
                    ExportManifestItem.export_job_id == export_job_id,
                    ExportManifestItem.canonical_membership_id == membership.id,
                )
            )
        ).scalar_one_or_none()
        if existing is None:
            session.add(
                ExportManifestItem(
                    id=uuid.uuid4(),
                    export_job_id=export_job_id,
                    canonical_membership_id=membership.id,
                    source_record_id=membership.source_record_id,
                    canonical_entity_id=membership.canonical_entity_id,
                    is_superseded=False,
                )
            )

    def export_account_crosswalk_ab(
        self,
        session: Session,
        export_job_id: UUID,
        *,
        exclude_stale: bool = True,
        authorized_record_ids: Optional[Set[UUID]] = None,
        output_dir: Optional[Union[str, Path]] = None,
    ) -> ExportFileResult:
        """Export File 1: `account_crosswalk_A_B.csv` (18 columns) excluding HELD, closed, and stale links."""
        target_dir = Path(output_dir) if output_dir is not None else self.export_dir
        target_dir.mkdir(parents=True, exist_ok=True)
        file_path = target_dir / "account_crosswalk_A_B.csv"

        memberships, rec_map, canon_entity_map, cur_ver_map, pinned_ver_map = (
            self._select_usable_export_memberships(
                session,
                entity_type="ACCOUNT",
                exclude_stale=exclude_stale,
                authorized_record_ids=authorized_record_ids,
            )
        )
        canon_map = {cid: c.canonical_code for cid, c in canon_entity_map.items()}

        dec_ids = [m.review_decision_id for m in memberships if m.review_decision_id]
        decisions = session.execute(
            select(ReviewDecision).where(ReviewDecision.id.in_(dec_ids))
        ).scalars().all() if dec_ids else []
        dec_map = {d.id: d for d in decisions}

        sys_map = self._get_system_code_map(session)

        # Count active usable members per canonical to determine matching scope
        canon_member_count: Dict[UUID, int] = {}
        canon_member_systems: Dict[UUID, Set[str]] = {}
        for m in memberships:
            rec = rec_map.get(m.source_record_id)
            sys_code = sys_map.get(rec.source_system_id, "CRM_A") if rec else "CRM_A"
            canon_member_count[m.canonical_entity_id] = canon_member_count.get(m.canonical_entity_id, 0) + 1
            if m.canonical_entity_id not in canon_member_systems:
                canon_member_systems[m.canonical_entity_id] = set()
            canon_member_systems[m.canonical_entity_id].add(sys_code)

        rows: List[Dict[str, Any]] = []
        for m in memberships:
            rec = rec_map.get(m.source_record_id)
            if not rec:
                continue

            payload = rec.record_payload or {}
            dec = dec_map.get(m.review_decision_id)
            ver = (
                pinned_ver_map.get(m.source_record_version_id)
                if m.source_record_version_id is not None
                else cur_ver_map.get(rec.id)
            )
            pinned_ver_id = (
                str(m.source_record_version_id)
                if m.source_record_version_id is not None
                else (str(ver.id) if ver else str(rec.id))
            )
            sys_code = sys_map.get(rec.source_system_id, "CRM_A")

            # Determine matching scope (A_A, B_B, A_B, SINGLETON)
            systems = canon_member_systems.get(m.canonical_entity_id, set())
            if len(systems) > 1 and "CRM_A" in systems and "CRM_B" in systems:
                scope = "A_B"
                decision_type = "DUPLICATE"
            elif canon_member_count.get(m.canonical_entity_id, 0) > 1:
                scope = f"{sys_code[-1]}_{sys_code[-1]}"
                decision_type = "DUPLICATE"
            else:
                scope = "SINGLETON"
                decision_type = "SINGLETON"

            row = {
                "canonical_account_id": canon_map.get(m.canonical_entity_id, str(m.canonical_entity_id)),
                "source_system": sys_code,
                "source_record_key": rec.source_key,
                "source_record_version": pinned_ver_id,
                "entity_type": rec.entity_subtype or payload.get("entity_subtype") or "COMPANY",
                "raw_account_name": payload.get("legal_name") or payload.get("company_name") or payload.get("name") or "",
                "tax_code_raw": payload.get("tax_code") or payload.get("tax_id") or "",
                "phone_raw": payload.get("phone") or "",
                "address_raw": payload.get("address") or "",
                "matching_scope": scope,
                "matching_decision": dec.decision_type if dec else decision_type,
                "review_status": "APPROVED" if dec else "AUTOMATIC",
                "approval_status": dec.status if dec else "APPROVED",
                "evidence_reference": dec.decision_rationale if dec else "Single active source entity identity verified.",
                "canonical_membership_id": str(m.id),
                "valid_from": m.valid_from.isoformat() if m.valid_from else "",
                "valid_to": m.valid_to.isoformat() if m.valid_to else "",
                "provenance": f"SourceRecord({rec.source_key}):Version({ver.version_number if ver else 1})",
            }
            rows.append(row)
            self._ensure_manifest_item(session, export_job_id=export_job_id, membership=m)

        # Write primary CSV: account_crosswalk_A_B.csv
        with open(file_path, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=ACCOUNT_CROSSWALK_A_B_HEADERS)
            writer.writeheader()
            for r in rows:
                writer.writerow(r)

        file_bytes = file_path.read_bytes()
        checksum = hashlib.sha256(file_bytes).hexdigest()

        return ExportFileResult(
            file_name="account_crosswalk_A_B.csv",
            file_path=str(file_path.resolve()),
            row_count=len(rows),
            file_size_bytes=len(file_bytes),
            file_checksum=checksum,
            headers=ACCOUNT_CROSSWALK_A_B_HEADERS,
        )

    export_account_crosswalk = export_account_crosswalk_ab

    def export_contact_account_mapping(
        self,
        session: Session,
        resolution_results: List[ContactResolutionResult],
        export_job_id: Optional[UUID] = None,
        *,
        output_dir: Optional[Union[str, Path]] = None,
    ) -> ExportFileResult:
        """Export File 2: `contact_account_mapping.csv` (21 columns)."""
        target_dir = Path(output_dir) if output_dir is not None else self.export_dir
        target_dir.mkdir(parents=True, exist_ok=True)
        file_path = target_dir / "contact_account_mapping.csv"

        contact_ids = [UUID(r.contact_source_record_id) for r in resolution_results if r.contact_source_record_id]
        records = session.execute(
            select(SourceRecord).where(SourceRecord.id.in_(contact_ids))
        ).scalars().all() if contact_ids else []
        rec_map = {str(r.id): r for r in records}

        contact_rec_ids = [r.id for r in records]
        ver_map = self._get_latest_version_map(session, contact_rec_ids) if contact_rec_ids else {}
        sys_map = self._get_system_code_map(session)

        rows: List[Dict[str, Any]] = []

        for res in resolution_results:
            rec = rec_map.get(res.contact_source_record_id)
            sys_code = sys_map.get(rec.source_system_id, "CRM_C") if rec else "CRM_C"
            ver = ver_map.get(rec.id) if rec else None
            payload = rec.record_payload or {} if rec else {}

            # Determine relationship status
            res_status = res.resolution_status
            if res_status == ContactAccountResolutionStatus.MATCHED.value:
                res_status = ContactAccountResolutionStatus.RESOLVED.value

            is_resolved = (res_status == ContactAccountResolutionStatus.RESOLVED.value)
            resolved_valid_from = _utc(res.valid_from).isoformat() if res.valid_from is not None else ""
            resolved_valid_to = _utc(res.valid_to).isoformat() if res.valid_to is not None else ""
            resolved_decision_time = (
                _utc(res.decision_time).isoformat()
                if res.decision_time is not None
                else (resolved_valid_from if is_resolved else "")
            )
            source_contact_ver = (
                res.pinned_source_record_version_id
                or (str(ver.id) if ver else str(rec.id) if rec else "")
            )

            row = {
                "canonical_contact_id": res.canonical_contact_code or res.canonical_contact_id or "",
                "source_contact_system": sys_code,
                "source_contact_key": res.contact_source_key,
                "source_contact_version": source_contact_ver,
                "raw_contact_name": payload.get("full_name") or payload.get("contact_name") or payload.get("name") or "",
                "contact_matching_scope": "C_C",
                "contact_matching_decision": "RESOLVED" if res.canonical_contact_id else "SINGLETON",
                "contact_review_status": "APPROVED",
                "canonical_account_id": res.canonical_account_code or res.canonical_account_id or "",
                "account_source_system": (
                    res.account_source_system
                    if res.account_source_system is not None
                    else ("CRM_A/CRM_B" if is_resolved else "")
                ),
                "account_source_key": res.account_source_key or "",
                "relationship_type": res.relationship_type or "",
                "raw_company_affiliation": res.affiliation_raw or "",
                "relationship_evidence": res.evidence_reference,
                "relationship_resolution_status": res_status,
                "approval_status": "APPROVED" if is_resolved else "PENDING",
                "approver": (
                    res.approver
                    if res.approver is not None
                    else ("system_relationship_engine" if is_resolved else "")
                ),
                "decision_time": resolved_decision_time if is_resolved else "",
                "valid_from": resolved_valid_from if is_resolved else "",
                "valid_to": resolved_valid_to,
                "provenance": f"ContactSource({res.contact_source_key})->AccountCanonical({res.canonical_account_code or ''})",
            }
            rows.append(row)

        # Insert ExportManifestItem for active usable non-stale contact memberships if job provided
        if export_job_id and contact_rec_ids:
            contact_memberships, _, _, _, _ = self._select_usable_export_memberships(
                session,
                entity_type="CONTACT",
                exclude_stale=True,
                authorized_record_ids=set(contact_rec_ids),
            )
            for cm in contact_memberships:
                self._ensure_manifest_item(session, export_job_id=export_job_id, membership=cm)

        # Write CSV
        with open(file_path, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=CONTACT_ACCOUNT_MAPPING_HEADERS)
            writer.writeheader()
            for r in rows:
                writer.writerow(r)

        file_bytes = file_path.read_bytes()
        checksum = hashlib.sha256(file_bytes).hexdigest()

        return ExportFileResult(
            file_name="contact_account_mapping.csv",
            file_path=str(file_path.resolve()),
            row_count=len(rows),
            file_size_bytes=len(file_bytes),
            file_checksum=checksum,
            headers=CONTACT_ACCOUNT_MAPPING_HEADERS,
        )

    def export_contact_crosswalk_legacy(
        self,
        session: Session,
        export_job_id: UUID,
        *,
        exclude_stale: bool = True,
        authorized_record_ids: Optional[Set[UUID]] = None,
        output_dir: Optional[Union[str, Path]] = None,
    ) -> ExportFileResult:
        """Export legacy contact crosswalk alias excluding HELD, closed, and stale memberships."""
        target_dir = Path(output_dir) if output_dir is not None else self.export_dir
        target_dir.mkdir(parents=True, exist_ok=True)
        file_path = target_dir / "contact_crosswalk.csv"

        memberships, rec_map, canon_entity_map, cur_ver_map, pinned_ver_map = (
            self._select_usable_export_memberships(
                session,
                entity_type="CONTACT",
                exclude_stale=exclude_stale,
                authorized_record_ids=authorized_record_ids,
            )
        )
        canon_map = {cid: c.canonical_code for cid, c in canon_entity_map.items()}
        sys_map = self._get_system_code_map(session)

        rows = []
        for m in memberships:
            rec = rec_map.get(m.source_record_id)
            if not rec:
                continue
            payload = rec.record_payload or {}
            ver = (
                pinned_ver_map.get(m.source_record_version_id)
                if m.source_record_version_id is not None
                else cur_ver_map.get(rec.id)
            )
            pinned_ver_id = (
                str(m.source_record_version_id)
                if m.source_record_version_id is not None
                else (str(ver.id) if ver else "")
            )
            row = {
                "canonical_contact_id": canon_map.get(m.canonical_entity_id, str(m.canonical_entity_id)),
                "source_system": sys_map.get(rec.source_system_id, "CRM_C"),
                "source_key": rec.source_key,
                "source_record_id": str(rec.id),
                "source_record_version_id": pinned_ver_id,
                "contact_name_raw": payload.get("full_name") or payload.get("contact_name") or "",
                "phone_raw": payload.get("phone") or "",
                "email_raw": payload.get("email") or "",
                "membership_status": m.status,
                "decision_id": str(m.review_decision_id) if m.review_decision_id else "AUTO_SINGLETON",
                "approval_status": "APPROVED",
                "valid_from": m.valid_from.isoformat() if m.valid_from else "",
                "valid_to": m.valid_to.isoformat() if m.valid_to else "",
                "provenance_reference": f"SourceRecord({rec.source_key}):Version({ver.version_number if ver else 1})",
            }
            rows.append(row)
            self._ensure_manifest_item(session, export_job_id=export_job_id, membership=m)

        with open(file_path, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=CONTACT_CROSSWALK_HEADERS)
            writer.writeheader()
            for r in rows:
                writer.writerow(r)

        file_bytes = file_path.read_bytes()
        return ExportFileResult(
            file_name="contact_crosswalk.csv",
            file_path=str(file_path.resolve()),
            row_count=len(rows),
            file_size_bytes=len(file_bytes),
            file_checksum=hashlib.sha256(file_bytes).hexdigest(),
            headers=CONTACT_CROSSWALK_HEADERS,
        )

    export_contact_crosswalk = export_contact_crosswalk_legacy

    def export_full_process_pdf(
        self,
        session: Session,
        reconciliation_report: CompleteReconciliationReport,
        export_job_id: Optional[str] = None,
    ) -> ExportFileResult:
        """Export Process Audit Report: `songnhat_full_process_report.pdf` (11 Chapters)."""
        pdf_path = PdfReportService(output_dir=self.export_dir).generate_full_process_report(
            session=session,
            reconciliation_data=reconciliation_report.model_dump(),
            export_job_id=export_job_id,
            file_name="songnhat_full_process_report.pdf",
        )
        file_bytes = pdf_path.read_bytes()
        checksum = hashlib.sha256(file_bytes).hexdigest()

        return ExportFileResult(
            file_name="songnhat_full_process_report.pdf",
            file_path=str(pdf_path.resolve()),
            row_count=11,  # 11 chapters
            file_size_bytes=len(file_bytes),
            file_checksum=checksum,
            headers=["Executive Summary", "Validation", "Account Matching", "Contact Matching", "Resolution", "Governance", "Canonical", "Reversal", "Reconciliation", "Quality", "Audit Manifest"],
        )

    def execute_complete_export(
        self,
        session: Session,
        resolution_results: Optional[List[ContactResolutionResult]] = None,
        requested_by_id: Optional[UUID] = None,
        job_code: Optional[str] = None,
        permitted_audience: str = "INTERNAL_OPERATIONS",
    ) -> ThreeFileOutputReport:
        """Block official export before writing jobs or artifacts when governance is unverified."""
        raise PermissionError(EXPORT_GOVERNANCE_UNAVAILABLE)

    def compute_reconciliation(
        self,
        session: Session,
        resolution_results: List[ContactResolutionResult],
        exported_files: List[ExportFileResult],
    ) -> CompleteReconciliationReport:
        """Calculate complete end-to-end reconciliation metrics."""
        batches = session.execute(select(ImportBatch)).scalars().all()
        total_in = sum(b.total_rows_received for b in batches)
        total_val = sum(b.total_rows_valid for b in batches)
        total_quar = sum(b.total_rows_quarantined for b in batches)
        total_rej = sum(b.total_rows_rejected for b in batches)

        canon_acc_count = session.execute(
            select(func.count(CanonicalEntity.id)).where(
                and_(
                    CanonicalEntity.entity_type == "ACCOUNT",
                    CanonicalEntity.status == CanonicalStatus.ACTIVE.value,
                )
            )
        ).scalar() or 0

        canon_con_count = session.execute(
            select(func.count(CanonicalEntity.id)).where(
                and_(
                    CanonicalEntity.entity_type == "CONTACT",
                    CanonicalEntity.status == CanonicalStatus.ACTIVE.value,
                )
            )
        ).scalar() or 0

        acc_usable, _, _, _, _ = self._select_usable_export_memberships(session, entity_type="ACCOUNT")
        con_usable, _, _, _, _ = self._select_usable_export_memberships(session, entity_type="CONTACT")
        acc_mem_count = len(acc_usable)
        con_mem_count = len(con_usable)

        golden_count = session.execute(
            select(func.count(CanonicalField.id)).where(CanonicalField.is_current == True)
        ).scalar() or 0

        res_matched = sum(1 for r in resolution_results if r.resolution_status in (ContactAccountResolutionStatus.RESOLVED.value, "MATCHED"))
        res_unres = sum(1 for r in resolution_results if r.resolution_status == ContactAccountResolutionStatus.UNRESOLVED.value)
        res_ambig = sum(1 for r in resolution_results if r.resolution_status == ContactAccountResolutionStatus.AMBIGUOUS.value)
        res_conf = sum(1 for r in resolution_results if r.resolution_status == ContactAccountResolutionStatus.CONFLICT.value)
        res_pend = sum(1 for r in resolution_results if r.resolution_status == ContactAccountResolutionStatus.PENDING_REVIEW.value)
        res_noaff = sum(1 for r in resolution_results if r.resolution_status == ContactAccountResolutionStatus.NO_AFFILIATION.value)

        f1_rows = next((f.row_count for f in exported_files if "account_crosswalk" in f.file_name), 0)
        f2_rows = con_mem_count
        f3_rows = next((f.row_count for f in exported_files if f.file_name == "contact_account_mapping.csv"), len(resolution_results))

        discrepancies: List[str] = []
        if total_val + total_quar + total_rej != total_in and total_in > 0:
            discrepancies.append(
                f"Row balance mismatch: received({total_in}) != valid({total_val}) + quar({total_quar}) + rej({total_rej})"
            )

        if f1_rows != acc_mem_count:
            discrepancies.append(
                f"Account crosswalk export mismatch: exported {f1_rows} rows vs {acc_mem_count} DB memberships"
            )

        return CompleteReconciliationReport(
            source_files_ingested=len(batches),
            total_input_rows=total_in,
            total_rows_accepted=total_val,
            total_rows_quarantined=total_quar,
            total_rows_rejected=total_rej,
            canonical_accounts_count=canon_acc_count,
            canonical_contacts_count=canon_con_count,
            account_memberships_count=acc_mem_count,
            contact_memberships_count=con_mem_count,
            golden_fields_count=golden_count,
            contact_resolutions_total=len(resolution_results),
            contact_resolutions_matched=res_matched,
            contact_resolutions_unresolved=res_unres,
            contact_resolutions_ambiguous=res_ambig,
            contact_resolutions_conflict=res_conf,
            contact_resolutions_pending_review=res_pend,
            contact_resolutions_no_affiliation=res_noaff,
            account_crosswalk_exported_rows=f1_rows,
            contact_crosswalk_exported_rows=f2_rows,
            contact_account_mapping_exported_rows=f3_rows,
            reconciliation_balanced=(len(discrepancies) == 0),
            discrepancies=discrepancies,
        )

    # -----------------------------------------------------------------------
    # W09 Versioned Export Manifest Persistence & Concurrency Safety (Annex C)
    # -----------------------------------------------------------------------

    @staticmethod
    def _to_uuid(val: Union[UUID, str]) -> UUID:
        return val if isinstance(val, UUID) else UUID(str(val))

    def _verify_export_actor_and_scopes(
        self,
        session: Session,
        *,
        actor_id: UUID,
        entity_pool: str,
    ) -> Tuple[User, Set[str], List[UserAccessScope]]:
        """Enforce SEC 01 (no ADMIN export), SEC 02 (revocation), and SEC 03 (can_export=True scope)."""
        user = session.get(User, actor_id, populate_existing=True)
        if user is None or not user.is_active or user.status != "ACTIVE":
            raise ReversalAuthorizationError(
                "ACTOR_INACTIVE",
                f"Export actor '{actor_id}' does not exist or is not ACTIVE.",
            )

        sec_state = session.get(UserSecurityState, actor_id, populate_existing=True)
        if sec_state is not None and sec_state.revoked_at is not None:
            raise ReversalAuthorizationError(
                "ACTOR_REVOKED",
                f"Export actor '{actor_id}' has been revoked via user_security_states (SEC 02).",
            )

        roles = {
            row[0].upper()
            for row in session.execute(
                select(Role.role_code)
                .join(UserRole, UserRole.role_id == Role.id)
                .where(UserRole.user_id == actor_id)
            ).all()
            if row[0]
        }
        if "ADMINISTRATOR" in roles:
            raise ReversalAuthorizationError(
                "ADMINISTRATOR_EXPORT_FORBIDDEN",
                "SEC 01: ADMINISTRATOR role is prohibited from generating CRM identity/crosswalk exports.",
            )

        perms = {
            row[0].upper()
            for row in session.execute(
                select(Permission.permission_code)
                .join(RolePermission, RolePermission.permission_id == Permission.id)
                .join(UserRole, UserRole.role_id == RolePermission.role_id)
                .where(UserRole.user_id == actor_id)
            ).all()
            if row[0]
        }
        if not (perms & EXPORT_ALLOWED_PERMISSIONS):
            raise ReversalAuthorizationError(
                "INSUFFICIENT_PERMISSION",
                f"Actor '{user.username}' lacks required export/governance DB permission.",
            )

        export_scopes = list(
            session.execute(
                select(UserAccessScope).where(
                    and_(
                        UserAccessScope.user_id == actor_id,
                        UserAccessScope.is_active.is_(True),
                        UserAccessScope.revoked_at.is_(None),
                        UserAccessScope.can_export.is_(True),
                    )
                )
            ).scalars().all()
        )
        matching_pool_scopes = self._scopes_cover_pool(export_scopes, entity_pool)
        if not matching_pool_scopes:
            raise ReversalAuthorizationError(
                "EXPORT_SCOPE_REQUIRED",
                f"Actor '{user.username}' holds no active UserAccessScope(can_export=True) covering pool '{entity_pool}' (SEC 01/SEC 03).",
            )
        return user, perms, matching_pool_scopes

    @staticmethod
    def _scopes_cover_pool(
        export_scopes: Sequence[UserAccessScope],
        entity_pool: str,
    ) -> List[UserAccessScope]:
        """Return matching export scopes covering entity_pool; ALL requires both ACCOUNT and CONTACT coverage."""
        clean_pool = (entity_pool or "ALL").strip().upper()
        if clean_pool in {"ACCOUNT", "CONTACT"}:
            return [
                sc for sc in export_scopes if sc.entity_type is None or sc.entity_type == clean_pool
            ]
        if clean_pool == "ANY":
            return list(export_scopes)
        # clean_pool == "ALL" requires active export coverage for BOTH ACCOUNT and CONTACT.
        covers_account = any(sc.entity_type in (None, "ACCOUNT") for sc in export_scopes)
        covers_contact = any(sc.entity_type in (None, "CONTACT") for sc in export_scopes)
        if not (covers_account and covers_contact):
            return []
        return [
            sc for sc in export_scopes if sc.entity_type in (None, "ACCOUNT", "CONTACT")
        ]

    @staticmethod
    def _verify_export_audience_for_actor(
        *,
        username: str,
        perms: Set[str],
        export_scopes: Sequence[UserAccessScope],
        permitted_audience: str,
        enforce_verified_audience: bool = False,
    ) -> str:
        """Verify permitted_audience against actor DB permissions and active UserAccessScope(can_export=True)."""
        clean_aud = (permitted_audience or "").strip()
        upper_aud = clean_aud.upper()
        lower_aud = clean_aud.lower()
        if upper_aud in FORBIDDEN_AUDIENCE_TOKENS:
            raise ReversalValidationError(
                "INVALID_PERMITTED_AUDIENCE",
                f"permitted_audience '{permitted_audience}' is invalid; explicit verified audience required (Annex C).",
            )

        explicit_label_match = any(
            sc.access_label is not None and sc.access_label.strip().lower() == lower_aud
            for sc in export_scopes
        )
        has_default_or_wildcard_scope = any(
            sc.access_label is None or sc.access_label.strip().lower() == "internal_sales"
            for sc in export_scopes
        )

        if upper_aud == "GOVERNANCE_AUDIT":
            if "AUDIT_VIEW" not in perms:
                raise ReversalAuthorizationError(
                    "AUDIENCE_NOT_AUTHORIZED",
                    f"Actor '{username}' lacks AUDIT_VIEW permission required for audience 'GOVERNANCE_AUDIT'.",
                )
            return clean_aud

        if upper_aud == "INTERNAL_SALES":
            if not (perms & _OPERATIONAL_EXPORT_PERMISSIONS):
                raise ReversalAuthorizationError(
                    "AUDIENCE_NOT_AUTHORIZED",
                    f"Actor '{username}' lacks operational export/approval permission for audience 'INTERNAL_SALES'.",
                )
            if not has_default_or_wildcard_scope:
                raise ReversalAuthorizationError(
                    "AUDIENCE_NOT_AUTHORIZED",
                    f"Actor '{username}' lacks 'internal_sales' UserAccessScope(can_export=True) for audience 'INTERNAL_SALES'.",
                )
            return clean_aud

        if upper_aud == "BI_ANALYTICS":
            if not (perms & _OPERATIONAL_EXPORT_PERMISSIONS):
                raise ReversalAuthorizationError(
                    "AUDIENCE_NOT_AUTHORIZED",
                    f"Actor '{username}' lacks operational export/approval permission for audience 'BI_ANALYTICS'.",
                )
            bi_scope_ok = has_default_or_wildcard_scope or any(
                sc.access_label is not None and sc.access_label.strip().lower() == "bi_analytics"
                for sc in export_scopes
            )
            if not bi_scope_ok:
                raise ReversalAuthorizationError(
                    "AUDIENCE_NOT_AUTHORIZED",
                    f"Actor '{username}' lacks UserAccessScope(can_export=True) covering audience 'BI_ANALYTICS'.",
                )
            return clean_aud

        if explicit_label_match:
            return clean_aud

        if enforce_verified_audience or not has_default_or_wildcard_scope:
            raise ReversalAuthorizationError(
                "AUDIENCE_NOT_AUTHORIZED",
                f"Actor '{username}' is not authorized for permitted_audience '{clean_aud}'.",
            )
        return clean_aud

    @staticmethod
    def _record_matches_export_scopes(rec: SourceRecord, export_scopes: Sequence[UserAccessScope]) -> bool:
        label = (rec.access_label or "").strip().lower()
        return any(
            (sc.source_system_id is None or sc.source_system_id == rec.source_system_id)
            and (sc.entity_type is None or sc.entity_type == rec.entity_type)
            and (sc.access_label is None or sc.access_label.strip().lower() == label)
            for sc in export_scopes
        )

    def _acquire_export_snapshot_locks(
        self,
        session: Session,
        record_ids: Sequence[UUID],
    ) -> None:
        """Serialize Export against concurrent W08/W09 Corrections without deadlocks.

        Uses the exact same deterministic sorted UUID advisory-lock domain
        (`TemporalReversalPersistence._lock_key`) on PostgreSQL 15 and
        `reserve_sqlite_writer` (`BEGIN IMMEDIATE`) on SQLite.
        """
        dialect = session.get_bind().dialect.name
        if dialect == "sqlite":
            reserve_sqlite_writer(session)
            return
        if dialect == "postgresql" and record_ids:
            for rid in sorted(set(record_ids), key=str):
                session.execute(
                    text("SELECT pg_advisory_xact_lock(:key)"),
                    {"key": TemporalReversalPersistence._lock_key(rid)},
                )

    def _append_export_audit_event(
        self,
        session: Session,
        *,
        event_type: str,
        actor_id: UUID,
        actor_username: str,
        export_job_id: UUID,
        details_payload: Dict[str, Any],
    ) -> AuditEvent:
        latest = session.execute(
            select(AuditEvent.event_hash)
            .order_by(desc(AuditEvent.created_at), desc(AuditEvent.id))
            .limit(1)
        ).scalar_one_or_none()
        created_at = datetime.now(timezone.utc)
        canonical_json = json.dumps(
            {
                "event_type": event_type,
                "actor_id": str(actor_id),
                "target_entity_type": "ExportJob",
                "target_entity_id": str(export_job_id),
                "action": "EXPORT",
                "details_payload": details_payload,
                "previous_event_hash": latest,
                "created_at": created_at.isoformat(),
            },
            sort_keys=True,
            default=str,
        )
        audit = AuditEvent(
            id=uuid.uuid4(),
            event_type=event_type,
            actor_id=actor_id,
            actor_username=actor_username,
            target_entity_type="ExportJob",
            target_entity_id=str(export_job_id),
            action="EXPORT",
            details_payload=details_payload,
            previous_event_hash=latest,
            event_hash=hashlib.sha256(canonical_json.encode("utf-8")).hexdigest(),
            created_at=created_at,
        )
        session.add(audit)
        session.flush()
        return audit

    def _build_contact_resolution_results_for_export(
        self,
        session: Session,
        usable_export_pairs: Sequence[Tuple[CanonicalMembership, CanonicalEntity, SourceRecord]],
        export_scopes: Sequence[UserAccessScope],
    ) -> List[ContactResolutionResult]:
        """Build read-only ContactResolutionResult DTOs from committed EntityRelationship & CanonicalEntity rows."""
        contact_pairs = [
            (mem, ce, rec) for mem, ce, rec in usable_export_pairs if rec.entity_type == "CONTACT"
        ]
        if not contact_pairs:
            return []

        contact_cids = list({ce.id for _, ce, _ in contact_pairs})
        active_rels = session.execute(
            select(EntityRelationship)
            .where(
                and_(
                    EntityRelationship.from_canonical_id.in_(contact_cids),
                    EntityRelationship.status == "ACTIVE",
                    EntityRelationship.valid_to.is_(None),
                )
            )
            .order_by(EntityRelationship.created_at.desc(), EntityRelationship.id.asc())
            .execution_options(populate_existing=True)
        ).scalars().all()

        rel_by_contact_cid: Dict[UUID, EntityRelationship] = {}
        target_account_ids: Set[UUID] = set()
        for rel in active_rels:
            if rel.from_canonical_id is not None and rel.from_canonical_id not in rel_by_contact_cid:
                rel_by_contact_cid[rel.from_canonical_id] = rel
            if rel.to_canonical_id is not None:
                target_account_ids.add(rel.to_canonical_id)

        sys_map = self._get_system_code_map(session)
        dec_ids = list({r.review_decision_id for r in active_rels if r.review_decision_id is not None})
        decision_map: Dict[UUID, ReviewDecision] = {}
        approver_user_map: Dict[UUID, User] = {}
        if dec_ids:
            decs = session.execute(
                select(ReviewDecision).where(ReviewDecision.id.in_(dec_ids))
            ).scalars().all()
            decision_map = {d.id: d for d in decs}
            approver_ids = list({d.approved_by for d in decs if d.approved_by is not None})
            if approver_ids:
                users = session.execute(
                    select(User).where(User.id.in_(approver_ids))
                ).scalars().all()
                approver_user_map = {u.id: u for u in users}

        account_map: Dict[UUID, CanonicalEntity] = {}
        peers_by_acc: Dict[UUID, List[SourceRecord]] = {}
        accessible_account_ids: Set[UUID] = set()
        if target_account_ids:
            accounts = session.execute(
                select(CanonicalEntity)
                .where(
                    and_(
                        CanonicalEntity.id.in_(list(target_account_ids)),
                        CanonicalEntity.status == CanonicalStatus.ACTIVE.value,
                    )
                )
                .execution_options(populate_existing=True)
            ).scalars().all()
            account_map = {a.id: a for a in accounts}
            peer_rows = session.execute(
                select(CanonicalMembership.canonical_entity_id, SourceRecord)
                .join(SourceRecord, SourceRecord.id == CanonicalMembership.source_record_id)
                .where(CanonicalMembership.canonical_entity_id.in_(list(account_map.keys())))
                .execution_options(populate_existing=True)
            ).all()
            for cid, srec in peer_rows:
                peers_by_acc.setdefault(cid, []).append(srec)
            accessible_account_ids = {
                cid
                for cid in account_map
                if all(self._record_matches_export_scopes(pr, export_scopes) for pr in peers_by_acc.get(cid, []))
            }

        results: List[ContactResolutionResult] = []
        for mem, ce, rec in contact_pairs:
            payload = rec.record_payload or {}
            affiliation = payload.get("company_affiliation") or payload.get("company_name") or None
            rel = rel_by_contact_cid.get(ce.id)
            target_acc = (
                account_map.get(rel.to_canonical_id)
                if rel is not None and rel.to_canonical_id in accessible_account_ids
                else None
            )
            if rel is not None and target_acc is not None:
                acc_peers = sorted(
                    peers_by_acc.get(target_acc.id, []),
                    key=lambda r: (sys_map.get(r.source_system_id, ""), r.source_key, str(r.id)),
                )
                selected_acc_rec = (
                    next((r for r in acc_peers if rel.to_source_record_id == r.id), None)
                    or (acc_peers[0] if acc_peers else None)
                )
                acc_systems = sorted(
                    {sys_map[r.source_system_id] for r in acc_peers if r.source_system_id in sys_map}
                )
                dec = decision_map.get(rel.review_decision_id) if rel.review_decision_id else None
                approver_name = (
                    approver_user_map[dec.approved_by].username
                    if dec is not None and dec.approved_by in approver_user_map
                    else ("system_relationship_engine" if dec is None else f"decision:{dec.id}")
                )
                dec_time = (
                    _utc(dec.approved_at or dec.created_at)
                    if dec is not None
                    else _utc(rel.created_at or rel.valid_from)
                )
                results.append(
                    ContactResolutionResult(
                        contact_source_record_id=str(rec.id),
                        contact_source_key=rec.source_key,
                        canonical_contact_id=str(ce.id),
                        canonical_contact_code=ce.canonical_code,
                        affiliation_raw=str(affiliation) if affiliation is not None else None,
                        resolution_status=ContactAccountResolutionStatus.RESOLVED.value,
                        canonical_account_id=str(target_acc.id),
                        canonical_account_code=target_acc.canonical_code,
                        relationship_type=rel.relationship_type,
                        confidence_score=1.0,
                        evidence_reference=f"EntityRelationship({rel.id})",
                        pinned_source_record_version_id=(
                            str(mem.source_record_version_id) if mem.source_record_version_id else None
                        ),
                        account_source_system=(
                            ",".join(acc_systems) if acc_systems else "CRM_A/CRM_B"
                        ),
                        account_source_key=selected_acc_rec.source_key if selected_acc_rec else "",
                        approver=approver_name,
                        decision_time=dec_time,
                        valid_from=_utc(rel.valid_from),
                        valid_to=_utc(rel.valid_to) if rel.valid_to else None,
                    )
                )
            else:
                results.append(
                    ContactResolutionResult(
                        contact_source_record_id=str(rec.id),
                        contact_source_key=rec.source_key,
                        canonical_contact_id=str(ce.id),
                        canonical_contact_code=ce.canonical_code,
                        affiliation_raw=str(affiliation) if affiliation is not None else None,
                        resolution_status=(
                            ContactAccountResolutionStatus.UNRESOLVED.value
                            if affiliation
                            else ContactAccountResolutionStatus.NO_AFFILIATION.value
                        ),
                        evidence_reference="Approved contact canonical identity; no active resolved account relationship.",
                        pinned_source_record_version_id=(
                            str(mem.source_record_version_id) if mem.source_record_version_id else None
                        ),
                    )
                )
        return results

    def list_export_manifests_for_actor(
        self,
        session: Session,
        *,
        actor_user_id: Union[UUID, str],
        permitted_audience: Optional[str] = None,
        enforce_verified_audience: bool = False,
        limit: int = 50,
        offset: int = 0,
    ) -> Tuple[int, List[VersionedExportManifestView]]:
        """List ExportJob manifests strictly scoped to caller ownership, audience, permissions & UserAccessScope."""
        actor_uuid = self._to_uuid(actor_user_id)
        user, perms, export_scopes = self._verify_export_actor_and_scopes(
            session,
            actor_id=actor_uuid,
            entity_pool="ANY",
        )
        clean_filter_audience: Optional[str] = None
        if permitted_audience is not None:
            clean_filter_audience = self._verify_export_audience_for_actor(
                username=user.username,
                perms=perms,
                export_scopes=export_scopes,
                permitted_audience=permitted_audience,
                enforce_verified_audience=enforce_verified_audience,
            )

        jobs = session.execute(
            select(ExportJob)
            .where(
                and_(
                    ExportJob.requested_by == actor_uuid,
                    ExportJob.status.in_(["COMPLETED", "SUPERSEDED"]),
                )
            )
            .order_by(ExportJob.created_at.desc(), ExportJob.id.asc())
            .execution_options(populate_existing=True)
        ).scalars().all()

        authorized_jobs: List[ExportJob] = []
        for job in jobs:
            job_aud = (job.permitted_audience or "").strip()
            if clean_filter_audience is not None and job_aud.lower() != clean_filter_audience.lower():
                continue
            try:
                self._verify_export_audience_for_actor(
                    username=user.username,
                    perms=perms,
                    export_scopes=export_scopes,
                    permitted_audience=job_aud,
                    enforce_verified_audience=enforce_verified_audience,
                )
            except ReversalPersistenceError:
                continue

            fc = job.filter_criteria if isinstance(job.filter_criteria, dict) else {}
            pool = str(fc.get("entity_pool", "ALL")).upper()
            if not self._scopes_cover_pool(export_scopes, pool if pool in {"ACCOUNT", "CONTACT", "ALL"} else "ALL"):
                continue

            item_recs = session.execute(
                select(SourceRecord)
                .join(ExportManifestItem, ExportManifestItem.source_record_id == SourceRecord.id)
                .where(ExportManifestItem.export_job_id == job.id)
                .execution_options(populate_existing=True)
            ).scalars().all()
            if any(not self._record_matches_export_scopes(rec, export_scopes) for rec in item_recs):
                continue
            authorized_jobs.append(job)

        total = len(authorized_jobs)
        paged = authorized_jobs[offset : offset + limit]
        return total, [self.get_export_manifest_view(session, j.id) for j in paged]

    def resolve_export_download_artifact(
        self,
        session: Session,
        *,
        actor_user_id: Union[UUID, str],
        export_job_id: Union[UUID, str],
        artifact_kind: str = "primary",
        enforce_verified_audience: bool = False,
    ) -> Tuple[Path, str, str, bool]:
        """Verify caller ownership, audience, export authority, job scope, file containment, and SHA-256 integrity."""
        actor_uuid = self._to_uuid(actor_user_id)
        jid = self._to_uuid(export_job_id)

        # Verify caller export authority and active can_export=True scope BEFORE probing job existence
        user, perms, export_scopes = self._verify_export_actor_and_scopes(
            session,
            actor_id=actor_uuid,
            entity_pool="ANY",
        )

        job = session.get(ExportJob, jid, populate_existing=True)
        if job is None:
            raise ReversalNotFoundError("EXPORT_JOB_NOT_FOUND", f"ExportJob '{jid}' not found.")

        fc = job.filter_criteria if isinstance(job.filter_criteria, dict) else {}
        pool = str(fc.get("entity_pool", "ALL")).upper()
        target_pool = pool if pool in {"ACCOUNT", "CONTACT", "ALL"} else "ALL"
        if not self._scopes_cover_pool(export_scopes, target_pool):
            raise ReversalAuthorizationError(
                "EXPORT_SCOPE_REQUIRED",
                f"Actor '{user.username}' holds no active UserAccessScope(can_export=True) covering pool '{target_pool}' (SEC 01/SEC 03).",
            )
        if job.requested_by != user.id:
            raise ReversalAuthorizationError(
                "EXPORT_JOB_ACCESS_DENIED",
                f"ExportJob '{jid}' belongs to another export actor/audience.",
            )
        self._verify_export_audience_for_actor(
            username=user.username,
            perms=perms,
            export_scopes=export_scopes,
            permitted_audience=job.permitted_audience or "",
            enforce_verified_audience=enforce_verified_audience,
        )
        if job.status not in {"COMPLETED", "SUPERSEDED"}:
            raise ReversalValidationError(
                "EXPORT_JOB_NOT_READY",
                f"ExportJob '{jid}' has status '{job.status}' and is not downloadable.",
            )

        item_recs = session.execute(
            select(SourceRecord)
            .join(ExportManifestItem, ExportManifestItem.source_record_id == SourceRecord.id)
            .where(ExportManifestItem.export_job_id == job.id)
            .execution_options(populate_existing=True)
        ).scalars().all()
        if any(not self._record_matches_export_scopes(rec, export_scopes) for rec in item_recs):
            raise ReversalAuthorizationError(
                "ACCESS_LABEL_RESTRICTED",
                f"ExportJob '{jid}' contains records outside caller's UserAccessScope.",
            )

        raw_artifacts = fc.get("artifacts") if isinstance(fc.get("artifacts"), list) else []
        selected: Optional[Dict[str, Any]] = None
        if raw_artifacts:
            if artifact_kind == "account_crosswalk":
                selected = next((a for a in raw_artifacts if a.get("file_name") == "account_crosswalk_A_B.csv"), None)
            elif artifact_kind == "contact_account_mapping":
                selected = next((a for a in raw_artifacts if a.get("file_name") == "contact_account_mapping.csv"), None)
            else:
                selected = raw_artifacts[0]
        elif job.file_path and artifact_kind in {"primary", "account_crosswalk"}:
            selected = {
                "file_name": Path(job.file_path).name,
                "file_path": job.file_path,
                "file_checksum": job.file_checksum,
            }

        if selected is None or not selected.get("file_path"):
            raise ReversalNotFoundError(
                "EXPORT_ARTIFACT_NOT_FOUND",
                f"Export artifact '{artifact_kind}' not available for ExportJob '{jid}'.",
            )

        resolved_path = Path(str(selected["file_path"])).resolve()
        allowed_root = self.export_dir.resolve()
        if not resolved_path.is_relative_to(allowed_root) or not resolved_path.is_file():
            raise ReversalNotFoundError(
                "EXPORT_ARTIFACT_NOT_FOUND",
                f"Export artifact file for job '{jid}' does not exist inside authorized export directory.",
            )

        expected_sha = selected.get("file_checksum")
        actual_sha = hashlib.sha256(resolved_path.read_bytes()).hexdigest()
        if expected_sha and actual_sha != expected_sha:
            raise ReversalConflictError(
                "EXPORT_ARTIFACT_CHECKSUM_MISMATCH",
                f"Stored export artifact checksum mismatch for ExportJob '{jid}'.",
            )

        view = self.get_export_manifest_view(session, jid)
        return resolved_path, str(selected.get("file_name") or resolved_path.name), actual_sha, view.is_superseded

    def create_versioned_export_snapshot(
        self,
        session: Session,
        *,
        actor_user_id: Union[UUID, str],
        actor_username: str,
        permitted_audience: str,
        entity_pool: str = "ALL",
        job_code: Optional[str] = None,
        export_type: str = "VERSIONED_CROSSWALK_SNAPSHOT",
        supersede_previous_job_id: Optional[Union[UUID, str]] = None,
        write_csv_artifacts: bool = False,
        enforce_verified_audience: bool = False,
    ) -> VersionedExportManifestView:
        """Create an atomic, versioned ExportJob + ExportManifestItem snapshot satisfying RFP Annex C.

        Note: `execute_complete_export` remains closed by design per W06 governance gate until
        full HTTP export routes are opened. Backend W09 versioned export persistence uses this
        explicit scope-verified method directly.
        """
        clean_audience = (permitted_audience or "").strip()
        if clean_audience.upper() in FORBIDDEN_AUDIENCE_TOKENS:
            raise ReversalValidationError(
                "INVALID_PERMITTED_AUDIENCE",
                f"permitted_audience '{permitted_audience}' is invalid; explicit verified audience required (Annex C).",
            )

        clean_pool = (entity_pool or "").strip().upper()
        if clean_pool not in {"ACCOUNT", "CONTACT", "ALL"}:
            raise ReversalValidationError(
                "INVALID_ENTITY_POOL",
                "entity_pool must be 'ACCOUNT', 'CONTACT', or 'ALL'.",
            )

        explicit_job_code: Optional[str] = None
        if job_code is not None and job_code.strip():
            explicit_job_code = job_code.strip()
            if ".." in explicit_job_code or not _SAFE_JOB_CODE_RE.match(explicit_job_code):
                raise ReversalValidationError(
                    "INVALID_JOB_CODE",
                    "job_code must contain 3-80 safe characters [A-Za-z0-9_.-] without '..'.",
                )

        actor_uuid = self._to_uuid(actor_user_id)
        prev_job_uuid = self._to_uuid(supersede_previous_job_id) if supersede_previous_job_id is not None else None

        with session.begin_nested():
            if session.get_bind().dialect.name == "sqlite":
                reserve_sqlite_writer(session)

            user, perms, export_scopes = self._verify_export_actor_and_scopes(
                session,
                actor_id=actor_uuid,
                entity_pool=clean_pool,
            )
            self._verify_export_audience_for_actor(
                username=user.username,
                perms=perms,
                export_scopes=export_scopes,
                permitted_audience=clean_audience,
                enforce_verified_audience=enforce_verified_audience,
            )

            if explicit_job_code is not None:
                existing_job_id = session.execute(
                    select(ExportJob.id).where(ExportJob.job_code == explicit_job_code)
                ).first()
                if existing_job_id is not None:
                    raise ReversalConflictError(
                        "EXPORT_JOB_CODE_ALREADY_EXISTS",
                        f"ExportJob with job_code '{explicit_job_code}' already exists.",
                    )

            prev_job: Optional[ExportJob] = None
            if prev_job_uuid is not None:
                prev_stmt = (
                    select(ExportJob)
                    .where(ExportJob.id == prev_job_uuid)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
                prev_job = session.execute(prev_stmt).scalar_one_or_none()
                if prev_job is None:
                    raise ReversalNotFoundError(
                        "PREVIOUS_EXPORT_NOT_FOUND",
                        f"supersede_previous_job_id '{prev_job_uuid}' not found.",
                    )
                if prev_job.requested_by != user.id:
                    raise ReversalAuthorizationError(
                        "EXPORT_JOB_ACCESS_DENIED",
                        f"supersede_previous_job_id '{prev_job_uuid}' belongs to another export actor.",
                    )
                prev_aud = (prev_job.permitted_audience or "").strip()
                if prev_aud.lower() != clean_audience.lower():
                    raise ReversalAuthorizationError(
                        "EXPORT_JOB_AUDIENCE_MISMATCH",
                        (
                            f"supersede_previous_job_id '{prev_job_uuid}' has audience '{prev_aud}' "
                            f"which does not match requested audience '{clean_audience}'."
                        ),
                    )
                prev_fc = prev_job.filter_criteria if isinstance(prev_job.filter_criteria, dict) else {}
                prev_pool = str(prev_fc.get("entity_pool", "ALL")).upper()
                if not self._scopes_cover_pool(
                    export_scopes, prev_pool if prev_pool in {"ACCOUNT", "CONTACT", "ALL"} else "ALL"
                ):
                    raise ReversalAuthorizationError(
                        "EXPORT_SCOPE_REQUIRED",
                        f"Caller lacks scope coverage for previous ExportJob '{prev_job_uuid}' pool '{prev_pool}'.",
                    )
                prev_recs = session.execute(
                    select(SourceRecord)
                    .join(ExportManifestItem, ExportManifestItem.source_record_id == SourceRecord.id)
                    .where(ExportManifestItem.export_job_id == prev_job.id)
                    .execution_options(populate_existing=True)
                ).scalars().all()
                if any(not self._record_matches_export_scopes(rec, export_scopes) for rec in prev_recs):
                    raise ReversalAuthorizationError(
                        "ACCESS_LABEL_RESTRICTED",
                        f"Previous ExportJob '{prev_job_uuid}' contains records outside caller's UserAccessScope.",
                    )
                if prev_job.superseded_by_job_id is not None:
                    raise ReversalConflictError(
                        "EXPORT_JOB_ALREADY_SUPERSEDED",
                        f"ExportJob '{prev_job_uuid}' has already been superseded by '{prev_job.superseded_by_job_id}'.",
                    )
                if prev_job.status not in {"COMPLETED", "SUPERSEDED"}:
                    raise ReversalValidationError(
                        "INVALID_EXPORT_JOB_STATE",
                        f"ExportJob '{prev_job_uuid}' in status '{prev_job.status}' cannot be superseded; expected COMPLETED.",
                    )

            rec_preds = [SourceRecord.status == "ACTIVE"]
            if clean_pool in {"ACCOUNT", "CONTACT"}:
                rec_preds.append(SourceRecord.entity_type == clean_pool)

            candidate_records = session.execute(
                select(SourceRecord)
                .where(and_(*rec_preds))
                .order_by(SourceRecord.id)
                .execution_options(populate_existing=True)
            ).scalars().all()

            authorized_records = [
                r for r in candidate_records if self._record_matches_export_scopes(r, export_scopes)
            ]
            authorized_ids = [r.id for r in authorized_records]

            # Lock all authorized records in sorted order BEFORE reading post-lock membership state!
            self._acquire_export_snapshot_locks(session, authorized_ids)

            # Re-read post-lock state (`populate_existing=True` ensures fresh READ COMMITTED visibility)
            fresh_records = (
                session.execute(
                    select(SourceRecord)
                    .where(SourceRecord.id.in_(authorized_ids))
                    .order_by(SourceRecord.id)
                    .execution_options(populate_existing=True)
                ).scalars().all()
                if authorized_ids
                else []
            )
            active_auth_map: Dict[UUID, SourceRecord] = {
                r.id: r
                for r in fresh_records
                if r.status == "ACTIVE" and self._record_matches_export_scopes(r, export_scopes)
            }
            active_auth_ids = list(active_auth_map.keys())

            sys_map = self._get_system_code_map(session)
            cur_ver_map = self._get_latest_version_map(session, active_auth_ids)

            open_mems_Stmt = (
                select(CanonicalMembership, CanonicalEntity)
                .join(CanonicalEntity, CanonicalEntity.id == CanonicalMembership.canonical_entity_id)
                .where(
                    and_(
                        CanonicalMembership.source_record_id.in_(active_auth_ids),
                        or_(
                            CanonicalMembership.valid_to.is_(None),
                            CanonicalMembership.status == MembershipStatus.HELD.value,
                        ),
                    )
                )
                .order_by(CanonicalMembership.created_at, CanonicalMembership.id)
                .execution_options(populate_existing=True)
            )
            if session.get_bind().dialect.name == "postgresql" and active_auth_ids:
                open_mems_Stmt = open_mems_Stmt.with_for_update(read=True, of=CanonicalMembership)

            open_mem_rows = session.execute(open_mems_Stmt).all() if active_auth_ids else []

            # SEC 03 combined-representation check: verify every peer member of candidate CanonicalEntities
            candidate_cids = list({ce.id for _, ce in open_mem_rows})
            peer_rows = (
                session.execute(
                    select(CanonicalMembership.canonical_entity_id, SourceRecord)
                    .join(SourceRecord, SourceRecord.id == CanonicalMembership.source_record_id)
                    .where(CanonicalMembership.canonical_entity_id.in_(candidate_cids))
                    .execution_options(populate_existing=True)
                ).all()
                if candidate_cids
                else []
            )
            peers_by_cid: Dict[UUID, List[SourceRecord]] = {}
            for cid, srec in peer_rows:
                peers_by_cid.setdefault(cid, []).append(srec)

            exportable_cids: Set[UUID] = {
                cid
                for cid, peers in peers_by_cid.items()
                if all(self._record_matches_export_scopes(pr, export_scopes) for pr in peers)
            }

            mems_by_rec: Dict[UUID, List[Tuple[CanonicalMembership, CanonicalEntity]]] = {}
            for mem, ce in open_mem_rows:
                mems_by_rec.setdefault(mem.source_record_id, []).append((mem, ce))

            pinned_ids = [
                mem.source_record_version_id
                for mem, _ in open_mem_rows
                if mem.source_record_version_id is not None
            ]
            pinned_ver_map = self._get_versions_by_ids(session, pinned_ids)

            usable_export_pairs: List[Tuple[CanonicalMembership, CanonicalEntity, SourceRecord]] = []
            unresolved_count = 0
            held_excluded_count = 0
            stale_excluded_count = 0

            for rid in sorted(active_auth_ids, key=str):
                rec = active_auth_map[rid]
                rec_mems = mems_by_rec.get(rid, [])
                usable_open = [
                    (m, ce)
                    for m, ce in rec_mems
                    if m.status == MembershipStatus.USABLE.value and m.valid_to is None
                ]
                held_open = [
                    (m, ce) for m, ce in rec_mems if m.status == MembershipStatus.HELD.value
                ]
                if usable_open:
                    mem, ce = usable_open[0]
                    if ce.id not in exportable_cids:
                        # Combined cluster carries a restricted peer label outside caller's export scope
                        continue
                    cver = cur_ver_map.get(rid)
                    is_stale = (
                        (cver is not None and mem.source_record_version_id != cver.id)
                        or ce.status != CanonicalStatus.ACTIVE.value
                    )
                    if is_stale:
                        stale_excluded_count += 1
                        unresolved_count += 1
                    else:
                        usable_export_pairs.append((mem, ce, rec))
                else:
                    if held_open:
                        held_excluded_count += 1
                    unresolved_count += 1

            # Compute source coverage & extraction_at from involved ImportBatches
            batch_ids = list({r.import_batch_id for r in active_auth_map.values() if r.import_batch_id is not None})
            batches = (
                session.execute(
                    select(ImportBatch)
                    .where(ImportBatch.id.in_(batch_ids))
                    .execution_options(populate_existing=True)
                ).scalars().all()
                if batch_ids
                else []
            )
            batch_map = {b.id: b for b in batches}

            extraction_candidates = [
                _utc(b.extraction_at or b.imported_at)
                for b in batches
                if (b.extraction_at or b.imported_at) is not None
            ]
            overall_extraction_at = max(extraction_candidates) if extraction_candidates else datetime.now(timezone.utc)

            exported_rec_ids = {rec.id for _, _, rec in usable_export_pairs}
            cov_grouped: Dict[Tuple[str, str], Dict[str, Any]] = {}
            for rec in active_auth_map.values():
                scode = sys_map.get(rec.source_system_id, "UNKNOWN")
                key = (scode, rec.entity_type)
                entry = cov_grouped.setdefault(
                    key,
                    {
                        "source_system_code": scode,
                        "entity_type": rec.entity_type,
                        "batch_ids": set(),
                        "batch_codes": set(),
                        "authorized_active_records": 0,
                        "exported_usable_records": 0,
                        "latest_extraction_at": None,
                    },
                )
                entry["authorized_active_records"] += 1
                if rec.id in exported_rec_ids:
                    entry["exported_usable_records"] += 1
                b = batch_map.get(rec.import_batch_id)
                if b is not None:
                    entry["batch_ids"].add(str(b.id))
                    entry["batch_codes"].add(b.batch_code)
                    b_ext = _utc(b.extraction_at or b.imported_at)
                    if b_ext is not None and (
                        entry["latest_extraction_at"] is None or b_ext > entry["latest_extraction_at"]
                    ):
                        entry["latest_extraction_at"] = b_ext

            source_coverage_payload = [
                {
                    "source_system_code": v["source_system_code"],
                    "entity_type": v["entity_type"],
                    "batch_ids": sorted(v["batch_ids"]),
                    "batch_codes": sorted(v["batch_codes"]),
                    "authorized_active_records": v["authorized_active_records"],
                    "exported_usable_records": v["exported_usable_records"],
                    "latest_extraction_at": (
                        v["latest_extraction_at"].isoformat() if v["latest_extraction_at"] is not None else None
                    ),
                }
                for _, v in sorted(cov_grouped.items())
            ]

            mapping_versions_payload = []
            for mem, ce, rec in usable_export_pairs:
                pver = (
                    pinned_ver_map.get(mem.source_record_version_id)
                    if mem.source_record_version_id is not None
                    else cur_ver_map.get(rec.id)
                )
                mapping_versions_payload.append(
                    {
                        "canonical_membership_id": str(mem.id),
                        "source_record_id": str(rec.id),
                        "source_system_code": sys_map.get(rec.source_system_id, "UNKNOWN"),
                        "source_key": rec.source_key,
                        "source_record_version_id": (
                            str(mem.source_record_version_id)
                            if mem.source_record_version_id is not None
                            else (str(pver.id) if pver is not None else None)
                        ),
                        "version_number": pver.version_number if pver is not None else None,
                        "canonical_entity_id": str(ce.id),
                        "canonical_code": ce.canonical_code,
                        "review_decision_id": str(mem.review_decision_id) if mem.review_decision_id else None,
                        "valid_from": _utc(mem.valid_from).isoformat(),  # type: ignore[union-attr]
                    }
                )

            now_utc = datetime.now(timezone.utc)
            if explicit_job_code is not None:
                resolved_job_code = explicit_job_code
            else:
                resolved_job_code = (
                    f"EXP-W09-{clean_pool}-{now_utc.strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:8].upper()}"
                )

            job = ExportJob(
                id=uuid.uuid4(),
                job_code=resolved_job_code,
                export_type=export_type,
                status="COMPLETED",
                permitted_audience=clean_audience,
                extraction_at=overall_extraction_at,
                unresolved_count=unresolved_count,
                filter_criteria={
                    "entity_pool": clean_pool,
                    "held_excluded_count": held_excluded_count,
                    "stale_excluded_count": stale_excluded_count,
                    "source_coverage": source_coverage_payload,
                    "mapping_versions": mapping_versions_payload,
                },
                total_items_exported=len(usable_export_pairs),
                requested_by=user.id,
                started_at=now_utc,
                completed_at=now_utc,
                created_at=now_utc,
            )
            session.add(job)
            try:
                session.flush()
            except IntegrityError as exc:
                raise ReversalConflictError(
                    "EXPORT_JOB_CODE_ALREADY_EXISTS",
                    f"ExportJob with job_code '{resolved_job_code}' conflicts with an existing export job.",
                ) from exc

            for mem, ce, rec in usable_export_pairs:
                session.add(
                    ExportManifestItem(
                        id=uuid.uuid4(),
                        export_job_id=job.id,
                        canonical_membership_id=mem.id,
                        source_record_id=rec.id,
                        canonical_entity_id=ce.id,
                        is_superseded=False,
                        created_at=now_utc,
                    )
                )
            session.flush()

            if prev_job is not None:
                prev_job.status = "SUPERSEDED"
                prev_job.superseded_by_job_id = job.id
                session.flush()

            if write_csv_artifacts:
                job_artifact_dir = self.export_dir / "jobs" / resolved_job_code
                exported_files: List[ExportFileResult] = []
                if clean_pool in {"ACCOUNT", "ALL"}:
                    exported_files.append(
                        self.export_account_crosswalk_ab(
                            session,
                            job.id,
                            exclude_stale=True,
                            authorized_record_ids=exported_rec_ids,
                            output_dir=job_artifact_dir,
                        )
                    )
                if clean_pool in {"CONTACT", "ALL"}:
                    contact_resolutions = self._build_contact_resolution_results_for_export(
                        session,
                        usable_export_pairs,
                        export_scopes,
                    )
                    exported_files.append(
                        self.export_contact_account_mapping(
                            session,
                            contact_resolutions,
                            export_job_id=job.id,
                            output_dir=job_artifact_dir,
                        )
                    )
                if exported_files:
                    updated_fc = dict(job.filter_criteria or {})
                    updated_fc["artifacts"] = [f.model_dump() for f in exported_files]
                    job.filter_criteria = updated_fc
                    job.file_path = exported_files[0].file_path
                    combined_hash = hashlib.sha256(
                        "|".join(f.file_checksum for f in exported_files).encode("utf-8")
                    ).hexdigest()
                    job.file_checksum = exported_files[0].file_checksum if len(exported_files) == 1 else combined_hash
                    session.flush()

            self._append_export_audit_event(
                session,
                event_type="VERSIONED_EXPORT_SNAPSHOT_CREATED",
                actor_id=user.id,
                actor_username=actor_username or user.username,
                export_job_id=job.id,
                details_payload={
                    "job_code": job.job_code,
                    "entity_pool": clean_pool,
                    "permitted_audience": clean_audience,
                    "total_items_exported": job.total_items_exported,
                    "unresolved_count": unresolved_count,
                    "held_excluded_count": held_excluded_count,
                    "stale_excluded_count": stale_excluded_count,
                    "superseded_previous_job_id": str(prev_job_uuid) if prev_job_uuid else None,
                },
            )

        return self.get_export_manifest_view(session, job.id)

    def get_export_manifest_view(
        self,
        session: Session,
        export_job_id: Union[UUID, str],
    ) -> VersionedExportManifestView:
        """Reconstruct complete RFP Annex C Export Manifest view including live supersession deltas."""
        jid = self._to_uuid(export_job_id)
        job = session.get(ExportJob, jid, populate_existing=True)
        if job is None:
            raise ReversalNotFoundError("EXPORT_JOB_NOT_FOUND", f"ExportJob '{jid}' not found.")

        items = session.execute(
            select(ExportManifestItem)
            .where(ExportManifestItem.export_job_id == jid)
            .order_by(ExportManifestItem.created_at, ExportManifestItem.id)
            .execution_options(populate_existing=True)
        ).scalars().all()
        item_superseded_map = {str(it.canonical_membership_id): bool(it.is_superseded) for it in items}
        superseded_items_count = sum(1 for it in items if it.is_superseded)

        deltas_rows = session.execute(
            select(ChangedMappingManifest)
            .where(ChangedMappingManifest.affected_export_job_id == jid)
            .order_by(ChangedMappingManifest.created_at, ChangedMappingManifest.id)
            .execution_options(populate_existing=True)
        ).scalars().all()

        fc = job.filter_criteria if isinstance(job.filter_criteria, dict) else {}
        entity_pool = str(fc.get("entity_pool", "ALL"))
        held_excluded = int(fc.get("held_excluded_count", 0))
        stale_excluded = int(fc.get("stale_excluded_count", 0))

        source_coverage = [
            SourceCoverageEntry(**entry)
            for entry in fc.get("source_coverage", [])
            if isinstance(entry, dict)
        ]

        raw_mv = fc.get("mapping_versions", [])
        mapping_versions: List[MappingVersionEntry] = []
        if raw_mv and isinstance(raw_mv, list):
            for entry in raw_mv:
                if isinstance(entry, dict):
                    mem_id_str = str(entry.get("canonical_membership_id", ""))
                    mapping_versions.append(
                        MappingVersionEntry(
                            **entry,
                            is_superseded=item_superseded_map.get(mem_id_str, False),
                        )
                    )
        elif items:
            # Reconstruct mapping versions directly from ExportManifestItem joins for older ExportJobs
            sys_map = self._get_system_code_map(session)
            mem_ids = [it.canonical_membership_id for it in items]
            joined = session.execute(
                select(CanonicalMembership, CanonicalEntity, SourceRecord)
                .join(CanonicalEntity, CanonicalEntity.id == CanonicalMembership.canonical_entity_id)
                .join(SourceRecord, SourceRecord.id == CanonicalMembership.source_record_id)
                .where(CanonicalMembership.id.in_(mem_ids))
            ).all()
            ver_ids = [m.source_record_version_id for m, _, _ in joined if m.source_record_version_id is not None]
            ver_map = self._get_versions_by_ids(session, ver_ids)
            by_mem = {m.id: (m, ce, sr) for m, ce, sr in joined}
            for it in items:
                triple = by_mem.get(it.canonical_membership_id)
                if triple is None:
                    continue
                m, ce, sr = triple
                pver = ver_map.get(m.source_record_version_id) if m.source_record_version_id else None
                mapping_versions.append(
                    MappingVersionEntry(
                        canonical_membership_id=str(m.id),
                        source_record_id=str(sr.id),
                        source_system_code=sys_map.get(sr.source_system_id, "UNKNOWN"),
                        source_key=sr.source_key,
                        source_record_version_id=str(m.source_record_version_id) if m.source_record_version_id else None,
                        version_number=pver.version_number if pver is not None else None,
                        canonical_entity_id=str(ce.id),
                        canonical_code=ce.canonical_code,
                        review_decision_id=str(m.review_decision_id) if m.review_decision_id else None,
                        valid_from=m.valid_from,
                        is_superseded=bool(it.is_superseded),
                    )
                )

        deltas = [
            ExportSupersessionDelta(
                changed_manifest_id=str(d.id),
                change_type=d.change_type,
                source_record_id=str(d.source_record_id),
                old_canonical_entity_id=str(d.old_canonical_entity_id),
                new_canonical_entity_id=str(d.new_canonical_entity_id) if d.new_canonical_entity_id else None,
                old_membership_id=str(d.old_membership_id),
                new_membership_id=str(d.new_membership_id) if d.new_membership_id else None,
                review_decision_id=str(d.review_decision_id) if d.review_decision_id else None,
                reason=d.reason,
                created_at=d.created_at,
            )
            for d in deltas_rows
        ]

        is_superseded = (
            job.status == "SUPERSEDED"
            or job.superseded_by_job_id is not None
            or superseded_items_count > 0
            or len(deltas) > 0
        )

        artifacts = [
            ExportFileResult(**entry)
            for entry in fc.get("artifacts", [])
            if isinstance(entry, dict)
        ]

        return VersionedExportManifestView(
            export_job_id=str(job.id),
            job_code=job.job_code,
            export_type=job.export_type,
            entity_pool=entity_pool,
            status=job.status,
            created_at=job.created_at,
            completed_at=job.completed_at,
            extraction_at=job.extraction_at,
            permitted_audience=job.permitted_audience or "",
            requested_by=str(job.requested_by),
            total_items_exported=job.total_items_exported,
            unresolved_count=job.unresolved_count,
            held_excluded_count=held_excluded,
            stale_excluded_count=stale_excluded,
            is_superseded=is_superseded,
            superseded_by_job_id=str(job.superseded_by_job_id) if job.superseded_by_job_id else None,
            superseded_items_count=superseded_items_count,
            source_coverage=source_coverage,
            mapping_versions=mapping_versions,
            supersession_deltas=deltas,
            artifacts=artifacts,
            file_path=job.file_path,
            file_checksum=job.file_checksum,
        )

    def find_affected_exports(
        self,
        session: Session,
        *,
        canonical_entity_id: Optional[Union[UUID, str]] = None,
        source_record_id: Optional[Union[UUID, str]] = None,
        canonical_membership_id: Optional[Union[UUID, str]] = None,
        only_superseded: bool = False,
    ) -> List[VersionedExportManifestView]:
        """Discover ExportJobs affected by a CanonicalEntity, SourceRecord, or Membership change."""
        item_preds = []
        delta_preds = []

        if canonical_entity_id is not None:
            cid = self._to_uuid(canonical_entity_id)
            item_preds.append(ExportManifestItem.canonical_entity_id == cid)
            delta_preds.append(ChangedMappingManifest.old_canonical_entity_id == cid)
        if source_record_id is not None:
            rid = self._to_uuid(source_record_id)
            item_preds.append(ExportManifestItem.source_record_id == rid)
            delta_preds.append(ChangedMappingManifest.source_record_id == rid)
        if canonical_membership_id is not None:
            mid = self._to_uuid(canonical_membership_id)
            item_preds.append(ExportManifestItem.canonical_membership_id == mid)
            delta_preds.append(ChangedMappingManifest.old_membership_id == mid)

        job_ids: Set[UUID] = set()
        if item_preds or not (canonical_entity_id or source_record_id or canonical_membership_id):
            q_items = select(ExportManifestItem.export_job_id).distinct()
            if item_preds:
                q_items = q_items.where(and_(*item_preds))
            if only_superseded:
                q_items = q_items.where(ExportManifestItem.is_superseded.is_(True))
            job_ids.update(session.execute(q_items).scalars().all())

        if delta_preds or only_superseded:
            q_deltas = select(ChangedMappingManifest.affected_export_job_id).where(
                ChangedMappingManifest.affected_export_job_id.is_not(None)
            ).distinct()
            if delta_preds:
                q_deltas = q_deltas.where(and_(*delta_preds))
            job_ids.update(jid for jid in session.execute(q_deltas).scalars().all() if jid is not None)

        if not job_ids:
            return []

        q_jobs = select(ExportJob.id).where(ExportJob.id.in_(list(job_ids))).order_by(
            ExportJob.created_at.desc(), ExportJob.id.asc()
        )
        if only_superseded:
            q_jobs = q_jobs.where(ExportJob.status == "SUPERSEDED")

        ordered_ids = session.execute(q_jobs).scalars().all()
        return [self.get_export_manifest_view(session, jid) for jid in ordered_ids]
