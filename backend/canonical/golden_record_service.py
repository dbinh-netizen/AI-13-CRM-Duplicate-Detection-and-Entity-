"""Golden Record Consolidation Engine for Milestone P2.5.

Sub-milestone: P2.5 - STEP 5: GOLDEN RECORD CONSOLIDATION
Module: backend.canonical.golden_record_service

Key Responsibilities:
1. Field-level survivorship strategies:
   - SOURCE_PRIORITY: e.g., CRM_A > CRM_B > CRM_C
   - LATEST_VALID_VALUE: latest timestamped non-empty value
   - VERIFIED_VALUE: standardized format (e.g., valid 10/13-digit tax code)
   - MANUAL_OVERRIDE: human steward input
   - CONFLICT_REVIEW: unresolved competing values
2. Populate `canonical_fields`:
   - canonical_entity_id, field_name, field_value, valid_from, valid_to, is_current
3. Populate `canonical_field_provenance`:
   - canonical_field_id, source_record_id, source_record_version_id, source_field_name, provenance_type
4. Temporal integrity:
   - Updating a canonical field deactivates previous version (is_current=False, valid_to=now).
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple, Union
from uuid import UUID

from pydantic import BaseModel, Field
from sqlalchemy import select, and_
from sqlalchemy.orm import Session

from backend.canonical.constants import (
    GoldenRecordStrategy,
    MembershipStatus,
    ProvenanceTypeEnum,
)
from backend.canonical.snapshot_transactions import reserve_sqlite_writer
from backend.matching.matching_run_service import generate_event_hash
from backend.models.canonical import (
    CanonicalEntity,
    CanonicalField,
    CanonicalFieldProvenance,
    CanonicalMembership,
)
from backend.models.intake import SourceRecord, SourceRecordVersion, SourceSystem
from backend.models.governance import AuditEvent
from backend.models.review import ReviewDecision
from backend.review.snapshots import approved_snapshot

logger = logging.getLogger(__name__)

DEFAULT_SOURCE_PRIORITY: Dict[str, int] = {
    "CRM_A": 100,
    "ERP_NORTH": 100,
    "CRM_B": 80,
    "CRM_SOUTH": 80,
    "CRM_C": 60,
    "WEB_LEAD": 40,
    "ZALO_LEAD": 30,
}


class FieldConsolidationPolicy(BaseModel):
    field_name: str
    strategy: GoldenRecordStrategy = GoldenRecordStrategy.SOURCE_PRIORITY
    source_priority_weights: Dict[str, int] = Field(default_factory=lambda: DEFAULT_SOURCE_PRIORITY)
    require_verified_format: bool = False


class GoldenRecordSummary(BaseModel):
    canonical_entity_id: str
    canonical_code: str
    fields_consolidated: Dict[str, Any] = Field(default_factory=dict)
    provenance_records_created: int = 0


class GoldenRecordService:
    """Service producing consolidated Golden Records with field-level survivorship and provenance."""

    def __init__(
        self,
        policies: Optional[Dict[str, FieldConsolidationPolicy]] = None,
    ):
        self.policies = policies or self._get_default_policies()

    @staticmethod
    def _get_default_policies() -> Dict[str, FieldConsolidationPolicy]:
        return {
            "legal_name": FieldConsolidationPolicy(
                field_name="legal_name",
                strategy=GoldenRecordStrategy.SOURCE_PRIORITY,
            ),
            "tax_code": FieldConsolidationPolicy(
                field_name="tax_code",
                strategy=GoldenRecordStrategy.VERIFIED_VALUE,
                require_verified_format=True,
            ),
            "phone": FieldConsolidationPolicy(
                field_name="phone",
                strategy=GoldenRecordStrategy.LATEST_VALID_VALUE,
            ),
            "email": FieldConsolidationPolicy(
                field_name="email",
                strategy=GoldenRecordStrategy.LATEST_VALID_VALUE,
            ),
            "address": FieldConsolidationPolicy(
                field_name="address",
                strategy=GoldenRecordStrategy.SOURCE_PRIORITY,
            ),
            "contact_name": FieldConsolidationPolicy(
                field_name="contact_name",
                strategy=GoldenRecordStrategy.SOURCE_PRIORITY,
            ),
        }

    def consolidate_entity(
        self,
        session: Session,
        canonical_entity_id: Union[UUID, str],
        now_dt: Optional[datetime] = None,
    ) -> GoldenRecordSummary:
        """Consolidate fields for a single CanonicalEntity."""
        reserve_sqlite_writer(session)
        with session.begin_nested():
            return self._consolidate_entity(session, canonical_entity_id, now_dt)

    def _consolidate_entity(
        self, session: Session, canonical_entity_id: Union[UUID, str], now_dt: Optional[datetime],
    ) -> GoldenRecordSummary:
        now_dt = now_dt or datetime.now(timezone.utc)
        c_uuid = UUID(str(canonical_entity_id))

        canon_entity = session.execute(
            select(CanonicalEntity).where(CanonicalEntity.id == c_uuid).with_for_update()
        ).scalar_one_or_none()
        if not canon_entity:
            raise ValueError(f"CanonicalEntity '{canonical_entity_id}' not found.")

        # Fetch active members
        memberships = session.execute(
            select(CanonicalMembership).where(
                and_(
                    CanonicalMembership.canonical_entity_id == c_uuid,
                    CanonicalMembership.status == MembershipStatus.USABLE.value,
                    CanonicalMembership.valid_to.is_(None),
                )
            ).order_by(CanonicalMembership.source_record_id).execution_options(populate_existing=True)
        ).scalars().all()

        if not memberships:
            return GoldenRecordSummary(
                canonical_entity_id=str(c_uuid),
                canonical_code=canon_entity.canonical_code,
            )

        # Source records supply source-system identity only. Values and
        # precedence timestamps come from the recorded membership snapshots.
        source_rec_ids = [m.source_record_id for m in memberships]
        source_records = session.execute(
            select(SourceRecord).where(SourceRecord.id.in_(source_rec_ids))
        ).scalars().all()

        rec_map = {r.id: r for r in source_records}

        # Fetch source systems
        sys_ids = list({r.source_system_id for r in source_records})
        systems = session.execute(
            select(SourceSystem).where(SourceSystem.id.in_(sys_ids))
        ).scalars().all()
        sys_code_map = {s.id: s.source_code for s in systems}

        version_ids = {membership.source_record_version_id for membership in memberships
                       if membership.source_record_version_id is not None}
        versions = session.execute(
            select(SourceRecordVersion)
            .where(SourceRecordVersion.id.in_(version_ids))
        ).scalars().all()
        versions_by_id = {version.id: version for version in versions}
        trusted_members = []
        review_bindings = {}
        for membership in memberships:
            record = rec_map.get(membership.source_record_id)
            version = versions_by_id.get(membership.source_record_version_id)
            if not record or not version or version.source_record_id != record.id:
                logger.warning("Skipping canonical membership %s: missing or mismatched source snapshot", membership.id)
                continue
            decision_id = membership.review_decision_id
            if decision_id is not None:
                if decision_id not in review_bindings:
                    decision = session.get(ReviewDecision, decision_id)
                    review_bindings[decision_id] = (
                        approved_snapshot(session, decision_id)
                        if decision and decision.status == "APPROVED" and decision.approved_by is not None
                        and decision.approved_by != decision.proposed_by else None
                    )
                snapshot = review_bindings[decision_id]
                if snapshot is None or snapshot.versions.get(record.id) != version.id:
                    logger.warning("Skipping canonical membership %s: decision does not endorse its snapshot", membership.id)
                    continue
            trusted_members.append((membership, record, version))

        # Determine target fields based on entity pool
        if canon_entity.entity_type == "ACCOUNT":
            target_fields = ["legal_name", "tax_code", "phone", "email", "address"]
        else:
            target_fields = ["contact_name", "phone", "email"]

        consolidated_result: Dict[str, Any] = {}
        provenance_count = 0
        revisions = []

        for field_name in target_fields:
            policy = self.policies.get(
                field_name,
                FieldConsolidationPolicy(field_name=field_name),
            )

            # Candidate values across member records
            candidate_values: List[Dict[str, Any]] = []

            aliases = {
                "legal_name": ("legal_name", "company_name", "primary_name"),
                "contact_name": ("contact_name", "full_name", "name"),
            }.get(field_name, (field_name,))
            for member, record, version in trusted_members:
                payload = version.raw_payload or {}
                source_field = next((alias for alias in aliases if payload.get(alias)), field_name)
                raw_val = payload.get(source_field)

                if raw_val is not None and str(raw_val).strip() != "":
                    sys_code = sys_code_map.get(record.source_system_id)
                    if sys_code is None:
                        logger.warning("Skipping canonical membership %s: source system is missing", member.id)
                        continue
                    candidate_values.append({
                        "value": str(raw_val).strip(),
                        "source_record_id": record.id,
                        "source_system_code": sys_code,
                        "source_field_name": source_field,
                        "priority_weight": policy.source_priority_weights.get(sys_code, 10),
                        "updated_at": version.effective_from,
                        "version": version,
                        "review_decision_id": member.review_decision_id,
                    })

            if not candidate_values:
                continue

            # Apply survivorship rule
            chosen, applied_rule = self._select_winning_value(candidate_values, policy)
            if not chosen:
                continue

            winning_val = chosen["value"]
            winning_rec_id = chosen["source_record_id"]
            winning_ver = chosen["version"]

            winning_decision_id = chosen["review_decision_id"]
            competing_payload = [
                {
                    "source_record_id": str(c["source_record_id"]),
                    "source_record_version_id": str(c["version"].id),
                    "source_system": c["source_system_code"],
                    "source_field_name": c["source_field_name"],
                    "value": c["value"],
                    "priority_weight": c["priority_weight"],
                }
                for c in sorted(candidate_values, key=lambda value: value["source_record_id"])
            ]

            # Save to canonical_fields
            # Supersede old current field
            existing_field = session.execute(
                select(CanonicalField).where(
                    and_(
                        CanonicalField.canonical_entity_id == c_uuid,
                        CanonicalField.field_name == field_name,
                        CanonicalField.is_current == True,
                    )
                ).execution_options(populate_existing=True)
            ).scalar_one_or_none()

            effective_from = now_dt
            if existing_field:
                provenance = session.scalars(select(CanonicalFieldProvenance).where(
                    CanonicalFieldProvenance.canonical_field_id == existing_field.id,
                )).all()
                if (existing_field.field_value == winning_val and existing_field.precedence_rule == applied_rule.value
                        and existing_field.review_decision_id == winning_decision_id
                        and existing_field.competing_values == competing_payload and len(provenance) == 1
                        and provenance[0].source_record_id == winning_rec_id
                        and provenance[0].source_record_version_id == winning_ver.id
                        and provenance[0].source_field_name == chosen["source_field_name"]
                        and provenance[0].provenance_type == ProvenanceTypeEnum.DIRECT_SOURCE.value):
                    consolidated_result[field_name] = winning_val
                    continue
                effective_from = max(now_dt, existing_field.valid_from + timedelta(microseconds=1))
                existing_field.is_current = False
                existing_field.valid_to = effective_from
                session.flush()

            field_id = uuid.uuid4()
            cf = CanonicalField(
                id=field_id,
                canonical_entity_id=c_uuid,
                field_name=field_name,
                field_value=winning_val,
                precedence_rule=applied_rule.value,
                review_decision_id=winning_decision_id,
                competing_values=competing_payload,
                valid_from=effective_from,
                valid_to=None,
                is_current=True,
                created_at=now_dt,
            )
            session.add(cf)
            session.flush()

            # Save to canonical_field_provenance
            session.add(CanonicalFieldProvenance(
                id=uuid.uuid4(), canonical_field_id=field_id, source_record_id=winning_rec_id,
                source_record_version_id=winning_ver.id, source_field_name=chosen["source_field_name"],
                provenance_type=ProvenanceTypeEnum.DIRECT_SOURCE.value, created_at=now_dt,
            ))
            provenance_count += 1
            revisions.append({
                "field": field_name, "canonical_field_id": str(field_id),
                "source_record_version_id": str(winning_ver.id),
                "review_decision_id": str(winning_decision_id) if winning_decision_id else None,
                "precedence_rule": applied_rule.value,
            })

            consolidated_result[field_name] = winning_val

        if revisions:
            target, event_type, action = str(c_uuid), "GOLDEN_FIELD_REVISION", "UPDATE"
            previous = session.scalar(select(AuditEvent.event_hash).where(
                AuditEvent.target_entity_type == "canonical_entities", AuditEvent.target_entity_id == target,
            ).order_by(AuditEvent.created_at.desc(), AuditEvent.id.desc()).limit(1))
            details = {"revisions": revisions}
            timestamp = datetime.now(timezone.utc)
            session.add(AuditEvent(
                event_type=event_type, action=action, actor_username="system_golden_record",
                target_entity_type="canonical_entities", target_entity_id=target, details_payload=details,
                previous_event_hash=previous, created_at=timestamp,
                event_hash=generate_event_hash(previous, event_type, action, "canonical_entities",
                                               target, timestamp.isoformat(), details),
            ))
        session.flush()
        return GoldenRecordSummary(
            canonical_entity_id=str(c_uuid),
            canonical_code=canon_entity.canonical_code,
            fields_consolidated=consolidated_result,
            provenance_records_created=provenance_count,
        )

    def _select_winning_value(
        self,
        candidates: List[Dict[str, Any]],
        policy: FieldConsolidationPolicy,
    ) -> Tuple[Optional[Dict[str, Any]], GoldenRecordStrategy]:
        """Choose winning candidate value based on strategy."""
        if not candidates:
            return None, policy.strategy

        if policy.strategy == GoldenRecordStrategy.VERIFIED_VALUE:
            # Prefer 10-digit clean tax code or strictly validated format
            for c in candidates:
                val = str(c["value"]).strip()
                if val.isdigit() and len(val) in (10, 13):
                    return c, GoldenRecordStrategy.VERIFIED_VALUE
            # Fallback to source priority
            candidates.sort(key=lambda x: x["priority_weight"], reverse=True)
            return candidates[0], GoldenRecordStrategy.SOURCE_PRIORITY

        elif policy.strategy == GoldenRecordStrategy.LATEST_VALID_VALUE:
            # Sort by updated_at descending
            candidates.sort(key=lambda x: x["updated_at"] or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
            return candidates[0], GoldenRecordStrategy.LATEST_VALID_VALUE

        else:
            # Default to SOURCE_PRIORITY
            candidates.sort(key=lambda x: x["priority_weight"], reverse=True)
            return candidates[0], GoldenRecordStrategy.SOURCE_PRIORITY

    def consolidate_all_entities(
        self,
        session: Session,
        entity_type: Optional[str] = None,
    ) -> List[GoldenRecordSummary]:
        """Consolidate golden records for all active Canonical Entities."""
        stmt = select(CanonicalEntity).where(CanonicalEntity.status == "ACTIVE")
        if entity_type:
            stmt = stmt.where(CanonicalEntity.entity_type == entity_type)

        entities = session.scalars(stmt.order_by(CanonicalEntity.id)).all()
        summaries = []
        for e in entities:
            s = self.consolidate_entity(session, e.id)
            summaries.append(s)
        return summaries
