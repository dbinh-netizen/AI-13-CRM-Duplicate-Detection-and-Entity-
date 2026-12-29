"""Read-only Canonical Registry Query & Consistency Service (W07 Stage 3A).

Responsibilities:
1. Enforce fail-closed access_label checks identically for ALL roles (including ADMINISTRATOR
   and ADMIN_ALL) before running counts or returning pagination totals/records.
2. Expose strictly safe Canonical metadata (entity identifiers, status, redirects,
   temporal membership links, version/decision refs, and field provenance structure)
   without returning sensitive CRM payloads (field_value, competing_values,
   raw_payload, record_payload, reviewed_snapshot, evidence_snapshot, or raw audit details).
3. Detect pre-0014 DB anomalies cleanly (multiple active memberships per source record,
   self/circular/dangling/cross-pool redirects, multiple current source versions,
   cross-record pinned version references) without mutating DB state or silently masking conflicts.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple
from uuid import UUID

from sqlalchemy import and_, exists, false, func, inspect, or_, select
from sqlalchemy.orm import Session

from backend.api.canonical_schemas import (
    ActiveCanonicalTargetSummary,
    CanonicalAuditTrailItem,
    CanonicalDecisionRef,
    CanonicalEntityDetailResponse,
    CanonicalEntityListItem,
    CanonicalEntityListResponse,
    CanonicalFieldProvenanceView,
    CanonicalMembershipLinkView,
    CanonicalMembershipSummary,
    CanonicalProvenanceResponse,
    CanonicalRedirectInfo,
    CanonicalVersionRef,
    FieldProvenanceSourceView,
    RegistryWarning,
    SourceRecordLinksResponse,
    SourceRecordSummaryMetadata,
    SourceToCanonicalMappingResponse,
)
from backend.models.access_control import UserAccessScope
from backend.models.canonical import (
    CanonicalEntity,
    CanonicalField,
    CanonicalFieldProvenance,
    CanonicalMembership,
)
from backend.models.governance import AuditEvent
from backend.models.intake import SourceRecord, SourceRecordVersion, SourceSystem
from backend.models.matching import CandidatePair
from backend.models.review import ReviewDecision, ReviewTask
from backend.review.snapshots import approved_snapshot

VALID_ENTITY_POOLS = {"ACCOUNT", "CONTACT"}
VALID_ENTITY_STATUSES = {"ACTIVE", "MERGED", "SPLIT", "ARCHIVED", "RETIRED"}
VALID_MEMBERSHIP_STATUSES = {"USABLE", "HELD", "SUPERSEDED", "RETRACTED"}
TEMPORARY_PERMITTED_ACCESS_LABELS = {"internal_sales"}


class RegistryAccessDeniedError(PermissionError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class RegistryNotFoundError(LookupError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class RegistryValidationError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class RegistryConflictError(RuntimeError):
    def __init__(
        self,
        code: str,
        message: str,
        *,
        source_record_id: Optional[str] = None,
        active_membership_ids: Optional[List[str]] = None,
    ):
        super().__init__(message)
        self.code = code
        self.message = message
        self.source_record_id = source_record_id
        self.active_membership_ids = active_membership_ids or []


def _is_access_label_permitted(label: Optional[str]) -> bool:
    if not isinstance(label, str):
        return False
    return label.strip().lower() in TEMPORARY_PERMITTED_ACCESS_LABELS


def _load_active_access_scopes(
    session: Session,
    actor_user_id: Optional[UUID],
) -> Optional[List[UserAccessScope]]:
    """Return access scope state for actor_user_id.

    Returns:
        - ``None`` when ``actor_user_id`` is omitted, the table is absent, or the user has
          never been configured with any ``UserAccessScope`` rows (legacy W07 unscoped default).
        - A non-empty ``List[UserAccessScope]`` of active, non-revoked scopes.
        - ``[]`` (explicit empty list) when the user previously had ``UserAccessScope`` rows
          and ALL of them have been revoked or deactivated (fail-closed; no default fallback).
    """
    if actor_user_id is None:
        return None
    bind = session.get_bind()
    if bind is None or not inspect(bind).has_table(UserAccessScope.__tablename__):
        return None
    all_rows = list(
        session.execute(
            select(UserAccessScope).where(UserAccessScope.user_id == actor_user_id)
        ).scalars().all()
    )
    if not all_rows:
        return None
    return [sc for sc in all_rows if sc.is_active and sc.revoked_at is None]


def _record_matches_scopes(
    *,
    access_label: Optional[str],
    source_system_id: Optional[UUID],
    entity_type: Optional[str],
    active_scopes: Optional[Sequence[UserAccessScope]],
) -> bool:
    clean_label = access_label.strip().lower() if isinstance(access_label, str) else ""
    if active_scopes is not None:
        if not active_scopes:
            return False
        return any(
            (sc.source_system_id is None or sc.source_system_id == source_system_id)
            and (sc.entity_type is None or sc.entity_type == entity_type)
            and (sc.access_label is None or sc.access_label.strip().lower() == clean_label)
            for sc in active_scopes
        )
    return bool(clean_label and clean_label in TEMPORARY_PERMITTED_ACCESS_LABELS)


def _sql_record_permitted_clause(active_scopes: Optional[Sequence[UserAccessScope]]):
    if active_scopes is not None:
        if not active_scopes:
            return false()
        scope_clauses = []
        for sc in active_scopes:
            preds = []
            if sc.source_system_id is not None:
                preds.append(SourceRecord.source_system_id == sc.source_system_id)
            if sc.entity_type is not None:
                preds.append(SourceRecord.entity_type == sc.entity_type)
            if sc.access_label is not None:
                preds.append(
                    func.lower(func.coalesce(SourceRecord.access_label, ""))
                    == sc.access_label.strip().lower()
                )
            if preds:
                scope_clauses.append(and_(*preds))
            else:
                return None  # wildcard scope grants all
        return or_(*scope_clauses)
    return func.lower(func.coalesce(SourceRecord.access_label, "")).in_(
        list(TEMPORARY_PERMITTED_ACCESS_LABELS)
    )


def _restricted_entity_exists_clause(active_scopes: Optional[Sequence[UserAccessScope]] = None):
    """Correlated EXISTS detecting any restricted/unverified SourceRecord attached to a CanonicalEntity."""
    permitted_clause = _sql_record_permitted_clause(active_scopes)
    if permitted_clause is None:
        return None
    restricted_via_membership = exists(
        select(CanonicalMembership.id)
        .join(SourceRecord, CanonicalMembership.source_record_id == SourceRecord.id)
        .where(
            CanonicalMembership.canonical_entity_id == CanonicalEntity.id,
            ~permitted_clause,
        )
    )
    restricted_via_provenance = exists(
        select(CanonicalFieldProvenance.id)
        .join(CanonicalField, CanonicalFieldProvenance.canonical_field_id == CanonicalField.id)
        .join(SourceRecord, CanonicalFieldProvenance.source_record_id == SourceRecord.id)
        .where(
            CanonicalField.canonical_entity_id == CanonicalEntity.id,
            ~permitted_clause,
        )
    )
    return or_(restricted_via_membership, restricted_via_provenance)


def _entity_has_restricted_records(
    session: Session,
    canonical_entity_id: UUID,
    active_scopes: Optional[Sequence[UserAccessScope]] = None,
) -> bool:
    """Fail-closed check evaluated consistently for every role, including ADMINISTRATOR."""
    if active_scopes is not None and not active_scopes:
        return True
    mem_rows = session.execute(
        select(SourceRecord.access_label, SourceRecord.source_system_id, SourceRecord.entity_type)
        .join(CanonicalMembership, CanonicalMembership.source_record_id == SourceRecord.id)
        .where(CanonicalMembership.canonical_entity_id == canonical_entity_id)
        .distinct()
    ).all()
    if any(
        not _record_matches_scopes(
            access_label=lbl,
            source_system_id=sys_id,
            entity_type=etype,
            active_scopes=active_scopes,
        )
        for lbl, sys_id, etype in mem_rows
    ):
        return True

    prov_rows = session.execute(
        select(SourceRecord.access_label, SourceRecord.source_system_id, SourceRecord.entity_type)
        .join(CanonicalFieldProvenance, CanonicalFieldProvenance.source_record_id == SourceRecord.id)
        .join(CanonicalField, CanonicalFieldProvenance.canonical_field_id == CanonicalField.id)
        .where(CanonicalField.canonical_entity_id == canonical_entity_id)
        .distinct()
    ).all()
    if any(
        not _record_matches_scopes(
            access_label=lbl,
            source_system_id=sys_id,
            entity_type=etype,
            active_scopes=active_scopes,
        )
        for lbl, sys_id, etype in prov_rows
    ):
        return True

    return False


def _is_active_membership(membership: CanonicalMembership) -> bool:
    return membership.status == "USABLE" and membership.valid_to is None


def _version_to_ref(
    ver: Optional[SourceRecordVersion],
    expected_record_id: Optional[UUID] = None,
) -> Optional[CanonicalVersionRef]:
    if ver is None:
        return None
    belongs = True if expected_record_id is None else (ver.source_record_id == expected_record_id)
    return CanonicalVersionRef(
        version_id=str(ver.id),
        version_number=ver.version_number,
        import_batch_id=str(ver.import_batch_id),
        effective_from=ver.effective_from,
        effective_to=ver.effective_to,
        is_current=ver.is_current,
        belongs_to_source_record=belongs,
    )


class CanonicalRegistryService:
    """Read-only Canonical Registry service implementing Stage 3A lookups and lineage."""

    def list_entities(
        self,
        session: Session,
        *,
        entity_type: Optional[str] = None,
        status_filter: Optional[str] = None,
        actor_user_id: Optional[UUID] = None,
        limit: int = 50,
        offset: int = 0,
    ) -> CanonicalEntityListResponse:
        active_scopes = _load_active_access_scopes(session, actor_user_id)
        if active_scopes is not None and not active_scopes:
            raise RegistryAccessDeniedError(
                "ACCESS_LABEL_RESTRICTED",
                "Access denied: all UserAccessScope grants for this user have been revoked or deactivated.",
            )
        restricted_clause = _restricted_entity_exists_clause(active_scopes)
        conditions = [~restricted_clause] if restricted_clause is not None else []

        if entity_type is not None:
            clean_pool = entity_type.strip().upper()
            if clean_pool not in VALID_ENTITY_POOLS:
                raise RegistryValidationError(
                    "INVALID_ENTITY_TYPE",
                    "entity_type must be ACCOUNT or CONTACT.",
                )
            conditions.append(CanonicalEntity.entity_type == clean_pool)

        # Empty status is equivalent to an omitted optional filter.
        if status_filter is not None and status_filter.strip():
            clean_status = status_filter.strip().upper()
            if clean_status not in VALID_ENTITY_STATUSES:
                raise RegistryValidationError(
                    "INVALID_ENTITY_STATUS",
                    "status must be one of ACTIVE, MERGED, SPLIT, ARCHIVED, RETIRED.",
                )
            conditions.append(CanonicalEntity.status == clean_status)

        where_clause = and_(*conditions) if conditions else True
        total = int(
            session.execute(
                select(func.count(CanonicalEntity.id)).where(where_clause)
            ).scalar_one()
        )

        entities = session.execute(
            select(CanonicalEntity)
            .where(where_clause)
            .order_by(CanonicalEntity.created_at.desc(), CanonicalEntity.id.asc())
            .offset(offset)
            .limit(limit)
        ).scalars().all()

        entity_ids = [e.id for e in entities]
        total_counts: Dict[UUID, int] = defaultdict(int)
        active_counts: Dict[UUID, int] = defaultdict(int)
        if entity_ids:
            count_rows = session.execute(
                select(
                    CanonicalMembership.canonical_entity_id,
                    CanonicalMembership.status,
                    CanonicalMembership.valid_to,
                    func.count(CanonicalMembership.id),
                )
                .where(CanonicalMembership.canonical_entity_id.in_(entity_ids))
                .group_by(
                    CanonicalMembership.canonical_entity_id,
                    CanonicalMembership.status,
                    CanonicalMembership.valid_to,
                )
            ).all()
            for ce_id, m_status, m_valid_to, cnt in count_rows:
                total_counts[ce_id] += int(cnt)
                if m_status == "USABLE" and m_valid_to is None:
                    active_counts[ce_id] += int(cnt)

        items = [
            CanonicalEntityListItem(
                id=str(e.id),
                canonical_code=e.canonical_code,
                entity_type=e.entity_type,
                status=e.status,
                active_membership_count=active_counts[e.id],
                total_membership_count=total_counts[e.id],
                membership_count=total_counts[e.id],
                redirect_to_canonical_id=(
                    str(e.redirect_to_canonical_id)
                    if e.redirect_to_canonical_id
                    and not _entity_has_restricted_records(
                        session, e.redirect_to_canonical_id, active_scopes
                    )
                    else None
                ),
                retired_at=e.retired_at,
                created_at=e.created_at,
                updated_at=e.updated_at,
            )
            for e in entities
        ]
        return CanonicalEntityListResponse(
            total=total,
            limit=limit,
            offset=offset,
            entities=items,
        )

    def get_entity_by_id(
        self,
        session: Session,
        canonical_id: UUID,
        *,
        actor_user_id: Optional[UUID] = None,
    ) -> CanonicalEntityDetailResponse:
        entity = session.get(CanonicalEntity, canonical_id)
        if entity is None:
            raise RegistryNotFoundError(
                "CANONICAL_ENTITY_NOT_FOUND",
                f"Canonical entity '{canonical_id}' not found.",
            )
        active_scopes = _load_active_access_scopes(session, actor_user_id)
        return self._build_entity_detail(session, entity, active_scopes=active_scopes)

    def get_entity_by_code(
        self,
        session: Session,
        canonical_code: str,
        *,
        actor_user_id: Optional[UUID] = None,
    ) -> CanonicalEntityDetailResponse:
        clean_code = canonical_code.strip()
        if not clean_code:
            raise RegistryValidationError(
                "INVALID_CANONICAL_CODE",
                "canonical_code must be a non-empty string.",
            )
        entity = session.execute(
            select(CanonicalEntity).where(CanonicalEntity.canonical_code == clean_code)
        ).scalar_one_or_none()
        if entity is None:
            raise RegistryNotFoundError(
                "CANONICAL_ENTITY_NOT_FOUND",
                f"Canonical entity '{clean_code}' not found.",
            )
        active_scopes = _load_active_access_scopes(session, actor_user_id)
        return self._build_entity_detail(session, entity, active_scopes=active_scopes)

    def lookup_mappings(
        self,
        session: Session,
        *,
        source_record_id: Optional[UUID] = None,
        source_system_code: Optional[str] = None,
        entity_type: Optional[str] = None,
        source_key: Optional[str] = None,
        include_historical: bool = False,
        as_of: Optional[datetime] = None,
        exclude_held_and_stale: bool = False,
        actor_user_id: Optional[UUID] = None,
        limit: int = 50,
        offset: int = 0,
    ) -> SourceToCanonicalMappingResponse:
        clean_sys = source_system_code.strip() if source_system_code is not None else None
        clean_pool = entity_type.strip().upper() if entity_type is not None else None
        clean_key = source_key.strip() if source_key is not None else None

        has_tuple_any = any(v is not None and v != "" for v in (clean_sys, clean_pool, clean_key))
        if source_record_id is not None and has_tuple_any:
            raise RegistryValidationError(
                "CONFLICTING_LOOKUP_PARAMETERS",
                "Provide either source_record_id OR (source_system_code, entity_type, source_key), not both.",
            )

        if source_record_id is not None:
            lookup_mode = "BY_SOURCE_RECORD_ID"
            row = session.execute(
                select(SourceRecord, SourceSystem)
                .join(SourceSystem, SourceRecord.source_system_id == SourceSystem.id)
                .where(SourceRecord.id == source_record_id)
            ).first()
        else:
            if not (clean_sys and clean_pool and clean_key):
                raise RegistryValidationError(
                    "INCOMPLETE_LOOKUP_PARAMETERS",
                    "Provide source_record_id OR the complete tuple (source_system_code, entity_type, source_key).",
                )
            if clean_pool not in VALID_ENTITY_POOLS:
                raise RegistryValidationError(
                    "INVALID_ENTITY_TYPE",
                    "entity_type must be ACCOUNT or CONTACT.",
                )
            lookup_mode = "BY_SOURCE_TUPLE"
            row = session.execute(
                select(SourceRecord, SourceSystem)
                .join(SourceSystem, SourceRecord.source_system_id == SourceSystem.id)
                .where(
                    SourceSystem.source_code == clean_sys,
                    SourceRecord.entity_type == clean_pool,
                    SourceRecord.source_key == clean_key,
                )
            ).first()

        if row is None:
            raise RegistryNotFoundError(
                "SOURCE_RECORD_NOT_FOUND",
                "Source record not found for supplied lookup parameters.",
            )
        src_rec, src_sys = row

        # Fail-closed access_label / UserAccessScope check BEFORE counting or leaking canonical mappings.
        active_scopes = _load_active_access_scopes(session, actor_user_id)
        self._assert_source_and_linked_entities_accessible(session, src_rec, active_scopes=active_scopes)

        all_memberships = session.execute(
            select(CanonicalMembership)
            .where(CanonicalMembership.source_record_id == src_rec.id)
            .order_by(
                CanonicalMembership.valid_from.desc(),
                CanonicalMembership.created_at.desc(),
                CanonicalMembership.id.asc(),
            )
        ).scalars().all()

        active_memberships = [m for m in all_memberships if _is_active_membership(m)]
        if len(active_memberships) > 1:
            raise RegistryConflictError(
                "MULTIPLE_ACTIVE_CANONICAL_MEMBERSHIPS",
                (
                    f"Integrity anomaly detected: SourceRecord '{src_rec.id}' has "
                    f"{len(active_memberships)} active canonical memberships (status='USABLE' and valid_to IS NULL)."
                ),
                source_record_id=str(src_rec.id),
                active_membership_ids=[str(m.id) for m in active_memberships],
            )

        def _norm_utc(dt: datetime) -> datetime:
            return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)

        as_of_utc = _norm_utc(as_of) if as_of is not None else None
        if as_of_utc is not None:
            effective_memberships = [
                m
                for m in all_memberships
                if _norm_utc(m.valid_from) <= as_of_utc
                and (m.valid_to is None or _norm_utc(m.valid_to) > as_of_utc)
                and m.status != "RETRACTED"
                and not (m.status == "HELD" and m.valid_to is None)
            ]
        else:
            effective_memberships = active_memberships

        warnings: List[RegistryWarning] = []
        latest_ver, ver_warnings = self._resolve_latest_version(session, src_rec.id)
        warnings.extend(ver_warnings)

        stale_excluded = False
        if as_of_utc is None and exclude_held_and_stale and effective_memberships:
            am_candidate = effective_memberships[0]
            ce_candidate = session.get(CanonicalEntity, am_candidate.canonical_entity_id)
            is_stale_or_inactive = (
                (latest_ver is not None and am_candidate.source_record_version_id != latest_ver.id)
                or src_rec.status != "ACTIVE"
                or (ce_candidate is not None and ce_candidate.status != "ACTIVE")
            )
            if is_stale_or_inactive:
                stale_excluded = True
                warnings.append(
                    RegistryWarning(
                        code="STALE_ACTIVE_MEMBERSHIP_EXCLUDED",
                        message=(
                            "Active membership is stale relative to current SourceRecordVersion or "
                            "endpoint status and was excluded from usable current identity resolution."
                        ),
                        entity_id=str(am_candidate.canonical_entity_id),
                        source_record_id=str(src_rec.id),
                        membership_ids=[str(am_candidate.id)],
                    )
                )
                effective_memberships = []

        if as_of_utc is not None:
            open_held_at_ts = [
                m
                for m in all_memberships
                if _norm_utc(m.valid_from) <= as_of_utc
                and (m.valid_to is None or _norm_utc(m.valid_to) > as_of_utc)
                and m.status == "HELD"
                and m.valid_to is None
            ]
            held_excluded = bool(open_held_at_ts)
        else:
            held_excluded = bool(
                not effective_memberships
                and not stale_excluded
                and (
                    any(m.status == "HELD" and m.valid_to is None for m in all_memberships)
                    or (all_memberships and all_memberships[0].status == "HELD")
                )
            )

        if held_excluded:
            warnings.append(
                RegistryWarning(
                    code="HELD_MEMBERSHIP_EXCLUDED",
                    message=(
                        "Membership is currently HELD and excluded from usable canonical resolution."
                    ),
                    source_record_id=str(src_rec.id),
                    membership_ids=[
                        str(m.id)
                        for m in all_memberships
                        if m.status == "HELD"
                    ],
                )
            )

        filtered_memberships = all_memberships if include_historical else effective_memberships
        total_links = len(filtered_memberships)
        paged_memberships = filtered_memberships[offset : offset + limit]

        # Build hydrated link views
        links, link_warnings = self._hydrate_membership_links(
            session,
            paged_memberships,
            include_review_and_match_refs=True,
        )
        warnings.extend(link_warnings)

        active_summary: Optional[ActiveCanonicalTargetSummary] = None
        if effective_memberships:
            am = effective_memberships[0]
            ce = session.get(CanonicalEntity, am.canonical_entity_id)
            if ce is not None:
                active_summary = ActiveCanonicalTargetSummary(
                    canonical_entity_id=str(ce.id),
                    canonical_code=ce.canonical_code,
                    entity_type=ce.entity_type,
                    status=ce.status,
                    membership_id=str(am.id),
                    valid_from=am.valid_from,
                    pinned_source_record_version_id=(
                        str(am.source_record_version_id) if am.source_record_version_id else None
                    ),
                    review_decision_id=(
                        str(am.review_decision_id) if am.review_decision_id else None
                    ),
                )
            mapping_status = "ACTIVE_MAPPED"
            resolution_state = "HISTORICAL_USABLE" if as_of_utc is not None else "USABLE_ACTIVE"
        elif stale_excluded:
            mapping_status = "HISTORICAL_ONLY"
            resolution_state = "STALE_EXCLUDED"
        elif held_excluded:
            mapping_status = "UNMAPPED"
            resolution_state = "HELD_EXCLUDED"
        elif all_memberships:
            mapping_status = "HISTORICAL_ONLY"
            resolution_state = "HISTORICAL_ONLY"
        else:
            mapping_status = "UNMAPPED"
            resolution_state = "UNMAPPED"

        return SourceToCanonicalMappingResponse(
            lookup_mode=lookup_mode,
            mapping_status=mapping_status,
            resolution_state=resolution_state,
            as_of=as_of_utc,
            include_historical=include_historical,
            source_record=SourceRecordSummaryMetadata(
                source_record_id=str(src_rec.id),
                source_system_code=src_sys.source_code,
                entity_type=src_rec.entity_type,
                source_key=src_rec.source_key,
                eligibility_status=src_rec.eligibility_status,
                status=src_rec.status,
                latest_version=_version_to_ref(latest_ver, src_rec.id),
                created_at=src_rec.created_at,
                updated_at=src_rec.updated_at,
            ),
            active_canonical_entity=active_summary,
            total_links=total_links,
            limit=limit,
            offset=offset,
            entity_links=links,
            consistency_warnings=warnings,
        )

    def get_source_record_links(
        self,
        session: Session,
        source_record_id: UUID,
        *,
        status_filter: Optional[str] = None,
        include_historical: bool = True,
        actor_user_id: Optional[UUID] = None,
        limit: int = 50,
        offset: int = 0,
    ) -> SourceRecordLinksResponse:
        row = session.execute(
            select(SourceRecord, SourceSystem)
            .join(SourceSystem, SourceRecord.source_system_id == SourceSystem.id)
            .where(SourceRecord.id == source_record_id)
        ).first()
        if row is None:
            raise RegistryNotFoundError(
                "SOURCE_RECORD_NOT_FOUND",
                f"Source record '{source_record_id}' not found.",
            )
        src_rec, src_sys = row

        clean_status: Optional[str] = None
        if status_filter is not None:
            clean_status = status_filter.strip().upper()
            if clean_status not in VALID_MEMBERSHIP_STATUSES:
                raise RegistryValidationError(
                    "INVALID_MEMBERSHIP_STATUS",
                    "status must be one of USABLE, HELD, SUPERSEDED, RETRACTED.",
                )

        # Fail-closed access_label / UserAccessScope check BEFORE counting or paginating link history.
        active_scopes = _load_active_access_scopes(session, actor_user_id)
        self._assert_source_and_linked_entities_accessible(session, src_rec, active_scopes=active_scopes)

        all_memberships = session.execute(
            select(CanonicalMembership)
            .where(CanonicalMembership.source_record_id == src_rec.id)
            .order_by(
                CanonicalMembership.valid_from.asc(),
                CanonicalMembership.created_at.asc(),
                CanonicalMembership.id.asc(),
            )
        ).scalars().all()

        active_memberships = [m for m in all_memberships if _is_active_membership(m)]
        if len(active_memberships) > 1:
            raise RegistryConflictError(
                "MULTIPLE_ACTIVE_CANONICAL_MEMBERSHIPS",
                (
                    f"Integrity anomaly detected: SourceRecord '{src_rec.id}' has "
                    f"{len(active_memberships)} active canonical memberships (status='USABLE' and valid_to IS NULL)."
                ),
                source_record_id=str(src_rec.id),
                active_membership_ids=[str(m.id) for m in active_memberships],
            )

        filtered = all_memberships
        if not include_historical:
            filtered = [m for m in filtered if _is_active_membership(m)]
        if clean_status is not None:
            filtered = [m for m in filtered if m.status == clean_status]

        total = len(filtered)
        paged = filtered[offset : offset + limit]

        warnings: List[RegistryWarning] = []
        latest_ver, ver_warnings = self._resolve_latest_version(session, src_rec.id)
        warnings.extend(ver_warnings)

        hydrated_active: Optional[CanonicalMembershipLinkView] = None
        if active_memberships:
            active_links, active_warnings = self._hydrate_membership_links(
                session,
                active_memberships,
                include_review_and_match_refs=True,
            )
            hydrated_active = active_links[0] if active_links else None
            warnings.extend(active_warnings)

        links, link_warnings = self._hydrate_membership_links(
            session,
            paged,
            include_review_and_match_refs=True,
        )
        # Avoid duplicating identical warnings raised for active_memberships
        seen_warn_keys = {(w.code, w.source_record_id, tuple(w.membership_ids)) for w in warnings}
        for w in link_warnings:
            key = (w.code, w.source_record_id, tuple(w.membership_ids))
            if key not in seen_warn_keys:
                seen_warn_keys.add(key)
                warnings.append(w)

        has_stale = bool(hydrated_active and hydrated_active.has_stale_source_since_activation)

        return SourceRecordLinksResponse(
            source_record=SourceRecordSummaryMetadata(
                source_record_id=str(src_rec.id),
                source_system_code=src_sys.source_code,
                entity_type=src_rec.entity_type,
                source_key=src_rec.source_key,
                eligibility_status=src_rec.eligibility_status,
                status=src_rec.status,
                latest_version=_version_to_ref(latest_ver, src_rec.id),
                created_at=src_rec.created_at,
                updated_at=src_rec.updated_at,
            ),
            active_link=hydrated_active,
            has_stale_source_since_activation=has_stale,
            include_historical=include_historical,
            status_filter=clean_status,  # type: ignore[arg-type]
            total=total,
            limit=limit,
            offset=offset,
            links=links,
            consistency_warnings=warnings,
        )

    def get_entity_provenance(
        self,
        session: Session,
        canonical_id: UUID,
        *,
        field_name: Optional[str] = None,
        current_only: bool = True,
        actor_user_id: Optional[UUID] = None,
        limit: int = 50,
        offset: int = 0,
    ) -> CanonicalProvenanceResponse:
        entity = session.get(CanonicalEntity, canonical_id)
        if entity is None:
            raise RegistryNotFoundError(
                "CANONICAL_ENTITY_NOT_FOUND",
                f"Canonical entity '{canonical_id}' not found.",
            )

        clean_field: Optional[str] = None
        if field_name is not None:
            clean_field = field_name.strip()
            if not clean_field:
                raise RegistryValidationError(
                    "INVALID_FIELD_NAME",
                    "field_name filter must not be blank whitespace.",
                )

        # Fail-closed access_label check BEFORE counting fields or returning provenance/audit.
        active_scopes = _load_active_access_scopes(session, actor_user_id)
        if _entity_has_restricted_records(session, entity.id, active_scopes):
            raise RegistryAccessDeniedError(
                "ACCESS_LABEL_RESTRICTED",
                (
                    "Access denied: Canonical entity references source records with restricted "
                    "or unverified access_label pending BA authorization matrix confirmation."
                ),
            )

        field_conditions = [CanonicalField.canonical_entity_id == entity.id]
        if clean_field is not None:
            field_conditions.append(CanonicalField.field_name == clean_field)
        if current_only:
            field_conditions.append(CanonicalField.is_current.is_(True))

        field_where = and_(*field_conditions)
        total_fields = int(
            session.execute(
                select(func.count(CanonicalField.id)).where(field_where)
            ).scalar_one()
        )
        paged_fields = session.execute(
            select(CanonicalField)
            .where(field_where)
            .order_by(
                CanonicalField.field_name.asc(),
                CanonicalField.is_current.desc(),
                CanonicalField.valid_from.desc(),
                CanonicalField.id.asc(),
            )
            .offset(offset)
            .limit(limit)
        ).scalars().all()

        paged_field_ids = [f.id for f in paged_fields]
        prov_by_field: Dict[UUID, List[FieldProvenanceSourceView]] = defaultdict(list)
        if paged_field_ids:
            prov_rows = session.execute(
                select(
                    CanonicalFieldProvenance,
                    SourceRecord.source_key,
                    SourceSystem.source_code,
                    SourceRecordVersion.version_number,
                )
                .join(SourceRecord, CanonicalFieldProvenance.source_record_id == SourceRecord.id)
                .join(SourceSystem, SourceRecord.source_system_id == SourceSystem.id)
                .join(
                    SourceRecordVersion,
                    CanonicalFieldProvenance.source_record_version_id == SourceRecordVersion.id,
                )
                .where(CanonicalFieldProvenance.canonical_field_id.in_(paged_field_ids))
                .order_by(CanonicalFieldProvenance.created_at.asc(), CanonicalFieldProvenance.id.asc())
            ).all()
            for prov, s_key, s_code, v_num in prov_rows:
                prov_by_field[prov.canonical_field_id].append(
                    FieldProvenanceSourceView(
                        provenance_id=str(prov.id),
                        source_record_id=str(prov.source_record_id),
                        source_system_code=s_code,
                        source_key=s_key,
                        source_record_version_id=str(prov.source_record_version_id),
                        version_number=v_num,
                        source_field_name=prov.source_field_name,
                        provenance_type=prov.provenance_type,
                        created_at=prov.created_at,
                    )
                )

        field_views = [
            CanonicalFieldProvenanceView(
                canonical_field_id=str(f.id),
                field_name=f.field_name,
                precedence_rule=f.precedence_rule,
                is_current=f.is_current,
                valid_from=f.valid_from,
                valid_to=f.valid_to,
                review_decision_id=str(f.review_decision_id) if f.review_decision_id else None,
                field_value_redacted=True,
                competing_values_redacted=True,
                has_competing_values=bool(f.competing_values),
                created_at=f.created_at,
                provenance_sources=prov_by_field[f.id],
            )
            for f in paged_fields
        ]

        memberships = session.execute(
            select(CanonicalMembership)
            .where(CanonicalMembership.canonical_entity_id == entity.id)
            .order_by(
                CanonicalMembership.valid_from.asc(),
                CanonicalMembership.created_at.asc(),
                CanonicalMembership.id.asc(),
            )
        ).scalars().all()
        membership_lineage, warnings = self._hydrate_membership_links(
            session,
            memberships,
            include_review_and_match_refs=True,
        )

        # Collect strictly verified decision IDs from memberships + all entity fields
        all_field_decision_ids = session.execute(
            select(CanonicalField.review_decision_id)
            .where(
                CanonicalField.canonical_entity_id == entity.id,
                CanonicalField.review_decision_id.is_not(None),
            )
            .distinct()
        ).scalars().all()
        decision_id_set: Set[UUID] = {
            m.review_decision_id for m in memberships if m.review_decision_id is not None
        }
        decision_id_set.update(all_field_decision_ids)

        decision_refs = self._fetch_decision_refs(session, decision_id_set)
        audit_items = self._fetch_scoped_audit_trail(
            session,
            entity_id=entity.id,
            membership_ids=[m.id for m in memberships],
            decision_ids=decision_id_set,
        )

        return CanonicalProvenanceResponse(
            canonical_entity_id=str(entity.id),
            canonical_code=entity.canonical_code,
            entity_type=entity.entity_type,
            status=entity.status,
            field_name_filter=clean_field,
            current_only=current_only,
            total_fields=total_fields,
            limit=limit,
            offset=offset,
            field_provenance=field_views,
            membership_lineage=membership_lineage,
            review_decisions=decision_refs,
            audit_trail=audit_items,
            consistency_warnings=warnings,
        )

    # ------------------------------------------------------------------
    # Internal Helpers
    # ------------------------------------------------------------------

    def _assert_source_and_linked_entities_accessible(
        self,
        session: Session,
        src_rec: SourceRecord,
        *,
        active_scopes: Optional[Sequence[UserAccessScope]] = None,
    ) -> None:
        if not _record_matches_scopes(
            access_label=src_rec.access_label,
            source_system_id=src_rec.source_system_id,
            entity_type=src_rec.entity_type,
            active_scopes=active_scopes,
        ):
            raise RegistryAccessDeniedError(
                "ACCESS_LABEL_RESTRICTED",
                (
                    "Access denied: Source record carries a restricted or unverified "
                    "access_label pending BA authorization matrix confirmation."
                ),
            )
        linked_entity_ids = session.execute(
            select(CanonicalMembership.canonical_entity_id)
            .where(CanonicalMembership.source_record_id == src_rec.id)
            .distinct()
        ).scalars().all()
        for ce_id in linked_entity_ids:
            if _entity_has_restricted_records(session, ce_id, active_scopes):
                raise RegistryAccessDeniedError(
                    "ACCESS_LABEL_RESTRICTED",
                    (
                        "Access denied: Linked canonical entity references restricted or "
                        "unverified source records pending BA authorization matrix confirmation."
                    ),
                )

    def _build_entity_detail(
        self,
        session: Session,
        entity: CanonicalEntity,
        *,
        active_scopes: Optional[Sequence[UserAccessScope]] = None,
    ) -> CanonicalEntityDetailResponse:
        if _entity_has_restricted_records(session, entity.id, active_scopes):
            raise RegistryAccessDeniedError(
                "ACCESS_LABEL_RESTRICTED",
                (
                    "Access denied: Canonical entity references source records with restricted "
                    "or unverified access_label pending BA authorization matrix confirmation."
                ),
            )

        warnings: List[RegistryWarning] = []
        redirect_info = self._inspect_redirect(session, entity, warnings, active_scopes=active_scopes)

        memberships = session.execute(
            select(CanonicalMembership)
            .where(CanonicalMembership.canonical_entity_id == entity.id)
            .order_by(
                CanonicalMembership.valid_from.asc(),
                CanonicalMembership.created_at.asc(),
                CanonicalMembership.id.asc(),
            )
        ).scalars().all()

        status_counts: Dict[str, int] = defaultdict(int)
        active_count = 0
        for m in memberships:
            status_counts[m.status] += 1
            if _is_active_membership(m):
                active_count += 1

        # Detect any member source_record having multiple active links across DB (pre-0014 anomaly)
        member_src_ids = sorted({m.source_record_id for m in memberships}, key=str)
        if member_src_ids:
            dup_rows = session.execute(
                select(
                    CanonicalMembership.source_record_id,
                    func.count(CanonicalMembership.id),
                )
                .where(
                    CanonicalMembership.source_record_id.in_(member_src_ids),
                    CanonicalMembership.status == "USABLE",
                    CanonicalMembership.valid_to.is_(None),
                )
                .group_by(CanonicalMembership.source_record_id)
                .having(func.count(CanonicalMembership.id) > 1)
            ).all()
            for dup_src_id, dup_cnt in dup_rows:
                warnings.append(
                    RegistryWarning(
                        code="MULTIPLE_ACTIVE_CANONICAL_MEMBERSHIPS",
                        message=(
                            f"Member SourceRecord '{dup_src_id}' currently holds {dup_cnt} "
                            "active memberships (pre-0014 integrity anomaly)."
                        ),
                        entity_id=str(entity.id),
                        source_record_id=str(dup_src_id),
                    )
                )

        membership_views, link_warnings = self._hydrate_membership_links(
            session,
            memberships,
            include_review_and_match_refs=True,
        )
        warnings.extend(link_warnings)

        decision_ids = {m.review_decision_id for m in memberships if m.review_decision_id is not None}
        decision_refs = self._fetch_decision_refs(session, decision_ids)

        return CanonicalEntityDetailResponse(
            id=str(entity.id),
            canonical_code=entity.canonical_code,
            entity_type=entity.entity_type,
            status=entity.status,
            created_by=str(entity.created_by) if entity.created_by else None,
            created_at=entity.created_at,
            updated_at=entity.updated_at,
            retired_at=entity.retired_at,
            retirement_reason=entity.retirement_reason,
            redirect_info=redirect_info,
            membership_summary=CanonicalMembershipSummary(
                active_membership_count=active_count,
                total_membership_count=len(memberships),
                status_counts=dict(status_counts),
            ),
            memberships=membership_views,
            review_decisions=decision_refs,
            consistency_warnings=warnings,
        )

    def _inspect_redirect(
        self,
        session: Session,
        entity: CanonicalEntity,
        warnings: List[RegistryWarning],
        *,
        active_scopes: Optional[Sequence[UserAccessScope]] = None,
    ) -> CanonicalRedirectInfo:
        if entity.redirect_to_canonical_id is None:
            return CanonicalRedirectInfo(has_redirect=False)

        target_id = entity.redirect_to_canonical_id
        if target_id == entity.id:
            warnings.append(
                RegistryWarning(
                    code="SELF_REDIRECT",
                    message=f"Canonical entity '{entity.id}' points redirect_to_canonical_id to itself.",
                    entity_id=str(entity.id),
                )
            )
            return CanonicalRedirectInfo(
                has_redirect=True,
                redirect_to_canonical_id=str(target_id),
                target_exists=True,
                target_accessible=True,
                auto_followed=False,
                is_valid=False,
                anomaly="SELF_REDIRECT",
            )

        target = session.get(CanonicalEntity, target_id)
        if target is None:
            warnings.append(
                RegistryWarning(
                    code="MISSING_REDIRECT_TARGET",
                    message=f"Redirect target '{target_id}' does not exist.",
                    entity_id=str(entity.id),
                )
            )
            return CanonicalRedirectInfo(
                has_redirect=True,
                redirect_to_canonical_id=str(target_id),
                target_exists=False,
                target_accessible=None,
                auto_followed=False,
                is_valid=False,
                anomaly="MISSING_REDIRECT_TARGET",
            )

        # Detect circular redirect chain or depth overflow without leaking restricted entities
        circular = False
        depth_exceeded = False
        visited: Set[UUID] = {entity.id}
        cursor: Optional[CanonicalEntity] = target
        for _ in range(16):
            if cursor is None:
                break
            if cursor.id in visited:
                circular = True
                break
            visited.add(cursor.id)
            if cursor.redirect_to_canonical_id is None:
                break
            cursor = session.get(CanonicalEntity, cursor.redirect_to_canonical_id)
        else:
            if cursor is not None and cursor.redirect_to_canonical_id is not None:
                if cursor.id in visited:
                    circular = True
                else:
                    depth_exceeded = True

        target_restricted = _entity_has_restricted_records(session, target.id, active_scopes)
        anomaly: Optional[str] = None
        is_valid = True
        if target_restricted:
            anomaly = "REDIRECT_TARGET_ACCESS_RESTRICTED"
            is_valid = False
        elif circular:
            anomaly = "CIRCULAR_REDIRECT"
            is_valid = False
            warnings.append(
                RegistryWarning(
                    code="CIRCULAR_REDIRECT",
                    message=f"Circular redirect chain detected starting at '{entity.id}'.",
                    entity_id=str(entity.id),
                )
            )
        elif depth_exceeded:
            anomaly = "REDIRECT_CHAIN_DEPTH_EXCEEDED"
            is_valid = False
            warnings.append(
                RegistryWarning(
                    code="REDIRECT_CHAIN_DEPTH_EXCEEDED",
                    message=f"Redirect chain depth exceeded verification limit (>16 hops) starting at '{entity.id}'.",
                    entity_id=str(entity.id),
                )
            )
        elif target.entity_type != entity.entity_type:
            anomaly = "CROSS_POOL_REDIRECT"
            is_valid = False
            warnings.append(
                RegistryWarning(
                    code="CROSS_POOL_REDIRECT",
                    message=(
                        f"Redirect target '{target.id}' has entity_type '{target.entity_type}' "
                        f"mismatched with '{entity.entity_type}'."
                    ),
                    entity_id=str(entity.id),
                )
            )
        return CanonicalRedirectInfo(
            has_redirect=True,
            redirect_to_canonical_id=None if target_restricted else str(target.id),
            target_canonical_code=None if target_restricted else target.canonical_code,
            target_entity_type=None if target_restricted else target.entity_type,
            target_status=None if target_restricted else target.status,
            target_exists=True,
            target_accessible=not target_restricted,
            auto_followed=False,
            is_valid=is_valid,
            anomaly=anomaly,
        )

    def _resolve_latest_version(
        self,
        session: Session,
        source_record_id: UUID,
    ) -> Tuple[Optional[SourceRecordVersion], List[RegistryWarning]]:
        current_vers = session.execute(
            select(SourceRecordVersion)
            .where(
                SourceRecordVersion.source_record_id == source_record_id,
                SourceRecordVersion.is_current.is_(True),
            )
            .order_by(SourceRecordVersion.version_number.desc(), SourceRecordVersion.id.asc())
        ).scalars().all()
        warnings: List[RegistryWarning] = []
        if len(current_vers) > 1:
            warnings.append(
                RegistryWarning(
                    code="MULTIPLE_CURRENT_SOURCE_VERSIONS",
                    message=(
                        f"SourceRecord '{source_record_id}' has {len(current_vers)} rows with is_current=True."
                    ),
                    source_record_id=str(source_record_id),
                )
            )
        if current_vers:
            return current_vers[0], warnings

        latest_any = session.execute(
            select(SourceRecordVersion)
            .where(SourceRecordVersion.source_record_id == source_record_id)
            .order_by(SourceRecordVersion.version_number.desc(), SourceRecordVersion.id.asc())
            .limit(1)
        ).scalar_one_or_none()
        return latest_any, warnings

    def _hydrate_membership_links(
        self,
        session: Session,
        memberships: Sequence[CanonicalMembership],
        *,
        include_review_and_match_refs: bool = True,
    ) -> Tuple[List[CanonicalMembershipLinkView], List[RegistryWarning]]:
        if not memberships:
            return [], []

        warnings: List[RegistryWarning] = []
        entity_ids = list({m.canonical_entity_id for m in memberships})
        src_ids = list({m.source_record_id for m in memberships})
        pinned_ver_ids = {m.source_record_version_id for m in memberships if m.source_record_version_id}
        decision_ids = {m.review_decision_id for m in memberships if m.review_decision_id}

        entities_map: Dict[UUID, CanonicalEntity] = {
            ce.id: ce
            for ce in session.execute(
                select(CanonicalEntity).where(CanonicalEntity.id.in_(entity_ids))
            ).scalars().all()
        }

        src_rows = session.execute(
            select(SourceRecord, SourceSystem.source_code)
            .join(SourceSystem, SourceRecord.source_system_id == SourceSystem.id)
            .where(SourceRecord.id.in_(src_ids))
        ).all()
        src_map: Dict[UUID, Tuple[SourceRecord, str]] = {
            sr.id: (sr, scode) for sr, scode in src_rows
        }

        # Latest versions per source_record_id
        latest_versions_rows = session.execute(
            select(SourceRecordVersion)
            .where(
                SourceRecordVersion.source_record_id.in_(src_ids),
                SourceRecordVersion.is_current.is_(True),
            )
            .order_by(SourceRecordVersion.version_number.desc(), SourceRecordVersion.id.asc())
        ).scalars().all()
        latest_by_src: Dict[UUID, SourceRecordVersion] = {}
        current_count_by_src: Dict[UUID, int] = defaultdict(int)
        for v in latest_versions_rows:
            current_count_by_src[v.source_record_id] += 1
            if v.source_record_id not in latest_by_src:
                latest_by_src[v.source_record_id] = v

        reviewed_ver_by_decision: Dict[UUID, Dict[UUID, UUID]] = {}
        matched_pair_by_decision: Dict[UUID, CandidatePair] = {}
        extra_ver_ids: Set[UUID] = set(pinned_ver_ids)

        if include_review_and_match_refs and decision_ids:
            for d_id in decision_ids:
                snap = approved_snapshot(session, d_id)
                if snap is not None:
                    reviewed_ver_by_decision[d_id] = snap.versions
                    extra_ver_ids.update(snap.versions.values())

            task_pair_rows = session.execute(
                select(ReviewDecision.id, CandidatePair)
                .join(ReviewTask, ReviewDecision.review_task_id == ReviewTask.id)
                .join(CandidatePair, ReviewTask.candidate_pair_id == CandidatePair.id)
                .where(ReviewDecision.id.in_(decision_ids))
            ).all()
            for d_id, pair in task_pair_rows:
                matched_pair_by_decision[d_id] = pair
                if pair.left_source_record_version_id:
                    extra_ver_ids.add(pair.left_source_record_version_id)
                if pair.right_source_record_version_id:
                    extra_ver_ids.add(pair.right_source_record_version_id)

        ver_map: Dict[UUID, SourceRecordVersion] = {}
        if extra_ver_ids:
            ver_map = {
                v.id: v
                for v in session.execute(
                    select(SourceRecordVersion).where(SourceRecordVersion.id.in_(extra_ver_ids))
                ).scalars().all()
            }

        views: List[CanonicalMembershipLinkView] = []
        for m in memberships:
            ce = entities_map.get(m.canonical_entity_id)
            src_info = src_map.get(m.source_record_id)
            src_key = src_info[0].source_key if src_info else None
            src_sys_code = src_info[1] if src_info else None

            pinned_ver = ver_map.get(m.source_record_version_id) if m.source_record_version_id else None
            if m.source_record_version_id and pinned_ver is None:
                warnings.append(
                    RegistryWarning(
                        code="MISSING_PINNED_SOURCE_VERSION",
                        message=(
                            f"Membership '{m.id}' references missing source_record_version_id "
                            f"'{m.source_record_version_id}'."
                        ),
                        source_record_id=str(m.source_record_id),
                        membership_ids=[str(m.id)],
                    )
                )
            elif pinned_ver is not None and pinned_ver.source_record_id != m.source_record_id:
                warnings.append(
                    RegistryWarning(
                        code="PINNED_VERSION_RECORD_MISMATCH",
                        message=(
                            f"Membership '{m.id}' references version '{pinned_ver.id}' belonging "
                            f"to another SourceRecord '{pinned_ver.source_record_id}'."
                        ),
                        source_record_id=str(m.source_record_id),
                        membership_ids=[str(m.id)],
                    )
                )

            latest_ver = latest_by_src.get(m.source_record_id)

            reviewed_ref: Optional[CanonicalVersionRef] = None
            matched_ref: Optional[CanonicalVersionRef] = None
            if m.review_decision_id:
                rev_map = reviewed_ver_by_decision.get(m.review_decision_id)
                if rev_map and m.source_record_id in rev_map:
                    rv_id = rev_map[m.source_record_id]
                    reviewed_ref = _version_to_ref(ver_map.get(rv_id), m.source_record_id)
                    if reviewed_ref is None:
                        reviewed_ref = CanonicalVersionRef(version_id=str(rv_id))
                pair = matched_pair_by_decision.get(m.review_decision_id)
                if pair is not None:
                    matched_ver_id: Optional[UUID] = None
                    if pair.left_source_record_id == m.source_record_id:
                        matched_ver_id = pair.left_source_record_version_id
                    elif pair.right_source_record_id == m.source_record_id:
                        matched_ver_id = pair.right_source_record_version_id
                    if matched_ver_id is not None:
                        matched_ref = _version_to_ref(ver_map.get(matched_ver_id), m.source_record_id)
                        if matched_ref is None:
                            matched_ref = CanonicalVersionRef(version_id=str(matched_ver_id))

            is_active = _is_active_membership(m)
            stale_since_activation = bool(
                is_active
                and (
                    (
                        m.source_record_version_id is not None
                        and latest_ver is not None
                        and m.source_record_version_id != latest_ver.id
                    )
                    or (pinned_ver is not None and not pinned_ver.is_current)
                )
            )

            views.append(
                CanonicalMembershipLinkView(
                    membership_id=str(m.id),
                    canonical_entity_id=str(m.canonical_entity_id),
                    canonical_code=ce.canonical_code if ce else None,
                    canonical_status=ce.status if ce else None,
                    source_record_id=str(m.source_record_id),
                    source_system_code=src_sys_code,
                    source_key=src_key,
                    entity_type=m.entity_type,
                    status=m.status,
                    is_active_link=is_active,
                    valid_from=m.valid_from,
                    valid_to=m.valid_to,
                    pinned_source_record_version_id=(
                        str(m.source_record_version_id) if m.source_record_version_id else None
                    ),
                    pinned_version=_version_to_ref(pinned_ver, m.source_record_id),
                    reviewed_version=reviewed_ref,
                    matched_version=matched_ref,
                    latest_version=_version_to_ref(latest_ver, m.source_record_id),
                    has_stale_source_since_activation=stale_since_activation,
                    review_decision_id=(
                        str(m.review_decision_id) if m.review_decision_id else None
                    ),
                    created_at=m.created_at,
                )
            )

        return views, warnings

    @staticmethod
    def _fetch_decision_refs(
        session: Session,
        decision_ids: Iterable[UUID],
    ) -> List[CanonicalDecisionRef]:
        ids_list = sorted(set(decision_ids), key=str)
        if not ids_list:
            return []
        decisions = session.execute(
            select(ReviewDecision)
            .where(ReviewDecision.id.in_(ids_list))
            .order_by(ReviewDecision.created_at.asc(), ReviewDecision.id.asc())
        ).scalars().all()
        return [
            CanonicalDecisionRef(
                decision_id=str(d.id),
                review_task_id=str(d.review_task_id),
                decision_type=d.decision_type,
                status=d.status,
                proposed_by=str(d.proposed_by),
                approved_by=str(d.approved_by) if d.approved_by else None,
                proposed_at=d.proposed_at,
                approved_at=d.approved_at,
                snapshot_redacted=True,
            )
            for d in decisions
        ]

    @staticmethod
    def _fetch_scoped_audit_trail(
        session: Session,
        *,
        entity_id: UUID,
        membership_ids: Iterable[UUID],
        decision_ids: Iterable[UUID],
    ) -> List[CanonicalAuditTrailItem]:
        clauses = [
            and_(
                AuditEvent.target_entity_type.in_(
                    ["CanonicalEntity", "canonical_entities", "CANONICAL_ENTITY", "ACCOUNT", "CONTACT"]
                ),
                AuditEvent.target_entity_id == str(entity_id),
            )
        ]
        m_str_ids = [str(mid) for mid in membership_ids]
        if m_str_ids:
            clauses.append(
                and_(
                    AuditEvent.target_entity_type.in_(["CanonicalMembership", "canonical_memberships"]),
                    AuditEvent.target_entity_id.in_(m_str_ids),
                )
            )
        d_str_ids = [str(did) for did in decision_ids]
        if d_str_ids:
            clauses.append(
                and_(
                    AuditEvent.target_entity_type.in_(["ReviewDecision", "review_decisions"]),
                    AuditEvent.target_entity_id.in_(d_str_ids),
                )
            )

        events = session.execute(
            select(AuditEvent)
            .where(or_(*clauses))
            .order_by(AuditEvent.created_at.asc(), AuditEvent.id.asc())
        ).scalars().all()
        return [
            CanonicalAuditTrailItem(
                audit_event_id=str(ev.id),
                event_type=ev.event_type,
                action=ev.action,
                target_entity_type=ev.target_entity_type,
                target_entity_id=ev.target_entity_id,
                actor_username=ev.actor_username,
                created_at=ev.created_at,
                payload_redacted=True,
            )
            for ev in events
        ]
