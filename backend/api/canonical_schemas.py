"""Pydantic response and error metadata schemas for W07 Canonical Registry Read-Only API.

All contracts in Stage 3A are read-only metadata views annotated as PROPOSED_W07
until BA/PM formally approves the Canonical Activation Policy and access_label matrix.
Sensitive CRM field values (field_value, competing_values, raw_payload, record_payload,
reviewed_snapshot, evidence_snapshot, raw audit details_payload) are never returned.
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Dict, List, Literal, Optional, Union
from uuid import UUID
from pydantic import BaseModel, ConfigDict, Field, field_validator


ContractStatus = Literal["PROPOSED_W07"]
EntityPoolLiteral = Literal["ACCOUNT", "CONTACT"]
CanonicalEntityStatusLiteral = Literal["ACTIVE", "MERGED", "SPLIT", "ARCHIVED", "RETIRED"]
MembershipStatusLiteral = Literal["USABLE", "HELD", "SUPERSEDED", "RETRACTED"]


class RegistryErrorDetail(BaseModel):
    code: str
    message: str
    source_record_id: Optional[str] = None
    active_membership_ids: Optional[List[str]] = None


class RegistryValidationIssue(BaseModel):
    loc: List[Union[str, int]]
    msg: str
    type: str


class RegistryErrorEnvelope(BaseModel):
    detail: RegistryErrorDetail


class RegistryValidationEnvelope(BaseModel):
    detail: Union[RegistryErrorDetail, List[RegistryValidationIssue]]


class RegistryWarning(BaseModel):
    code: str
    message: str
    entity_id: Optional[str] = None
    source_record_id: Optional[str] = None
    membership_ids: List[str] = Field(default_factory=list)


class CanonicalVersionRef(BaseModel):
    version_id: Optional[str] = None
    version_number: Optional[int] = None
    import_batch_id: Optional[str] = None
    effective_from: Optional[datetime] = None
    effective_to: Optional[datetime] = None
    is_current: Optional[bool] = None
    belongs_to_source_record: Optional[bool] = None


class CanonicalRedirectInfo(BaseModel):
    has_redirect: bool = False
    redirect_to_canonical_id: Optional[str] = None
    target_canonical_code: Optional[str] = None
    target_entity_type: Optional[str] = None
    target_status: Optional[str] = None
    target_exists: Optional[bool] = None
    target_accessible: Optional[bool] = None
    auto_followed: bool = False
    is_valid: bool = True
    anomaly: Optional[str] = None


class CanonicalMembershipSummary(BaseModel):
    active_membership_count: int = 0
    total_membership_count: int = 0
    status_counts: Dict[str, int] = Field(default_factory=dict)


class CanonicalMembershipLinkView(BaseModel):
    membership_id: str
    canonical_entity_id: str
    canonical_code: Optional[str] = None
    canonical_status: Optional[str] = None
    source_record_id: str
    source_system_code: Optional[str] = None
    source_key: Optional[str] = None
    entity_type: EntityPoolLiteral
    status: MembershipStatusLiteral
    is_active_link: bool
    valid_from: datetime
    valid_to: Optional[datetime] = None
    pinned_source_record_version_id: Optional[str] = None
    pinned_version: Optional[CanonicalVersionRef] = None
    reviewed_version: Optional[CanonicalVersionRef] = None
    matched_version: Optional[CanonicalVersionRef] = None
    latest_version: Optional[CanonicalVersionRef] = None
    has_stale_source_since_activation: bool = False
    review_decision_id: Optional[str] = None
    created_at: datetime


class CanonicalDecisionRef(BaseModel):
    decision_id: str
    review_task_id: str
    decision_type: str
    status: str
    proposed_by: str
    approved_by: Optional[str] = None
    proposed_at: datetime
    approved_at: Optional[datetime] = None
    snapshot_redacted: bool = True


class CanonicalEntityListItem(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "id": "00000000-0000-4000-8000-000000000301",
                "canonical_code": "CAN-ACC-00000301",
                "entity_type": "ACCOUNT",
                "status": "ACTIVE",
                "active_membership_count": 2,
                "total_membership_count": 3,
                "membership_count": 3,
                "redirect_to_canonical_id": None,
                "retired_at": None,
                "created_at": "2026-12-10T10:00:00Z",
                "updated_at": "2026-12-10T10:00:00Z",
            }
        }
    )

    id: str
    canonical_code: str
    entity_type: EntityPoolLiteral
    status: CanonicalEntityStatusLiteral
    active_membership_count: int
    total_membership_count: int
    membership_count: int
    redirect_to_canonical_id: Optional[str] = None
    retired_at: Optional[datetime] = None
    created_at: datetime
    updated_at: datetime


class CanonicalEntityListResponse(BaseModel):
    contract_status: ContractStatus = "PROPOSED_W07"
    metadata_only: bool = True
    total: int
    limit: int
    offset: int
    entities: List[CanonicalEntityListItem] = Field(default_factory=list)


class CanonicalEntityDetailResponse(BaseModel):
    contract_status: ContractStatus = "PROPOSED_W07"
    metadata_only: bool = True
    id: str
    canonical_code: str
    entity_type: EntityPoolLiteral
    status: CanonicalEntityStatusLiteral
    created_by: Optional[str] = None
    created_at: datetime
    updated_at: datetime
    retired_at: Optional[datetime] = None
    retirement_reason: Optional[str] = None
    redirect_info: CanonicalRedirectInfo
    membership_summary: CanonicalMembershipSummary
    memberships: List[CanonicalMembershipLinkView] = Field(default_factory=list)
    review_decisions: List[CanonicalDecisionRef] = Field(default_factory=list)
    consistency_warnings: List[RegistryWarning] = Field(default_factory=list)


class SourceRecordSummaryMetadata(BaseModel):
    source_record_id: str
    source_system_code: str
    entity_type: EntityPoolLiteral
    source_key: str
    eligibility_status: str
    status: str
    latest_version: Optional[CanonicalVersionRef] = None
    created_at: datetime
    updated_at: datetime


class ActiveCanonicalTargetSummary(BaseModel):
    canonical_entity_id: str
    canonical_code: str
    entity_type: EntityPoolLiteral
    status: CanonicalEntityStatusLiteral
    membership_id: str
    valid_from: datetime
    pinned_source_record_version_id: Optional[str] = None
    review_decision_id: Optional[str] = None


class SourceToCanonicalMappingResponse(BaseModel):
    contract_status: ContractStatus = "PROPOSED_W07"
    metadata_only: bool = True
    lookup_mode: Literal["BY_SOURCE_RECORD_ID", "BY_SOURCE_TUPLE"]
    mapping_status: Literal["ACTIVE_MAPPED", "HISTORICAL_ONLY", "UNMAPPED"]
    resolution_state: Optional[
        Literal[
            "USABLE_ACTIVE",
            "HISTORICAL_USABLE",
            "HELD_EXCLUDED",
            "STALE_EXCLUDED",
            "HISTORICAL_ONLY",
            "UNMAPPED",
        ]
    ] = None
    as_of: Optional[datetime] = None
    include_historical: bool
    source_record: SourceRecordSummaryMetadata
    active_canonical_entity: Optional[ActiveCanonicalTargetSummary] = None
    total_links: int
    limit: int
    offset: int
    entity_links: List[CanonicalMembershipLinkView] = Field(default_factory=list)
    consistency_warnings: List[RegistryWarning] = Field(default_factory=list)


class SourceRecordLinksResponse(BaseModel):
    contract_status: ContractStatus = "PROPOSED_W07"
    metadata_only: bool = True
    source_record: SourceRecordSummaryMetadata
    active_link: Optional[CanonicalMembershipLinkView] = None
    has_stale_source_since_activation: bool = False
    include_historical: bool = True
    status_filter: Optional[MembershipStatusLiteral] = None
    total: int
    limit: int
    offset: int
    links: List[CanonicalMembershipLinkView] = Field(default_factory=list)
    consistency_warnings: List[RegistryWarning] = Field(default_factory=list)


class FieldProvenanceSourceView(BaseModel):
    provenance_id: str
    source_record_id: str
    source_system_code: Optional[str] = None
    source_key: Optional[str] = None
    source_record_version_id: str
    version_number: Optional[int] = None
    source_field_name: str
    provenance_type: Literal["DIRECT_SOURCE", "STEWARD_OVERRIDE", "AGGREGATED_RULE"]
    created_at: datetime


class CanonicalFieldProvenanceView(BaseModel):
    canonical_field_id: str
    field_name: str
    precedence_rule: Optional[str] = None
    is_current: bool
    valid_from: datetime
    valid_to: Optional[datetime] = None
    review_decision_id: Optional[str] = None
    field_value_redacted: bool = True
    competing_values_redacted: bool = True
    has_competing_values: bool = False
    created_at: datetime
    provenance_sources: List[FieldProvenanceSourceView] = Field(default_factory=list)


class CanonicalAuditTrailItem(BaseModel):
    audit_event_id: str
    event_type: str
    action: str
    target_entity_type: str
    target_entity_id: str
    actor_username: str
    created_at: datetime
    payload_redacted: bool = True


class CanonicalProvenanceResponse(BaseModel):
    contract_status: ContractStatus = "PROPOSED_W07"
    metadata_only: bool = True
    canonical_entity_id: str
    canonical_code: str
    entity_type: EntityPoolLiteral
    status: CanonicalEntityStatusLiteral
    field_name_filter: Optional[str] = None
    current_only: bool = True
    total_fields: int
    limit: int
    offset: int
    field_provenance: List[CanonicalFieldProvenanceView] = Field(default_factory=list)
    membership_lineage: List[CanonicalMembershipLinkView] = Field(default_factory=list)
    review_decisions: List[CanonicalDecisionRef] = Field(default_factory=list)
    audit_trail: List[CanonicalAuditTrailItem] = Field(default_factory=list)
    consistency_warnings: List[RegistryWarning] = Field(default_factory=list)


class CanonicalActivationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_task_id: Optional[UUID] = None
    expected_candidate_version: Optional[int] = Field(default=None, ge=1)
    expected_snapshot_fingerprint: Optional[str] = Field(default=None, min_length=8, max_length=128)

    @field_validator("expected_snapshot_fingerprint")
    @classmethod
    def _validate_fingerprint(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        cleaned = value.strip()
        if len(cleaned) < 8:
            raise ValueError("expected_snapshot_fingerprint must contain at least 8 non-whitespace characters.")
        return cleaned


class ActivatedCanonicalEntityView(BaseModel):
    canonical_entity_id: str
    canonical_code: str
    entity_type: EntityPoolLiteral
    status: CanonicalEntityStatusLiteral
    action_taken: Literal["CREATED", "REUSED", "SUPERSEDED"]
    member_record_ids: List[str] = Field(default_factory=list)
    membership_ids: List[str] = Field(default_factory=list)
    audit_event_id: Optional[str] = None


class CanonicalActivationResponse(BaseModel):
    contract_status: ContractStatus = "PROPOSED_W07"
    decision_id: str
    review_task_id: str
    decision_type: Literal["DUPLICATE", "MERGE", "DISTINCT"]
    review_decision_is_active: bool = False
    activation_status: Literal["ACTIVATED", "REUSED"]
    activated_entities: List[ActivatedCanonicalEntityView] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# W08 Reversible Resolution & Batch Split Schemas
# ---------------------------------------------------------------------------

W08ContractStatus = Literal["PROPOSED_W08"]
W08ChangeTypeLiteral = Literal["SPLIT", "UNLINK"]
W08AdjudicateActionLiteral = Literal["APPROVE", "REJECT", "DEFER", "REQUEST_MORE_EVIDENCE"]


class W08CorrectionCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    canonical_entity_id: UUID
    change_type: str
    source_record_ids: List[UUID] = Field(min_length=1)
    decision_rationale: str = Field(min_length=1)
    evidence_summary: Optional[str] = None
    persist_must_not_merge: bool = True


class W08CorrectionItemView(BaseModel):
    source_record_id: str
    expected_active_membership_id: str
    expected_source_record_version_id: str
    source_system_code: str
    source_key: str
    version_number: int


class W08CorrectionProposalView(BaseModel):
    contract_status: W08ContractStatus = "PROPOSED_W08"
    metadata_only: bool = True
    proposal_id: str
    proposal_code: str
    task_id: str
    task_code: str
    canonical_entity_id: str
    entity_pool: EntityPoolLiteral
    change_type: W08ChangeTypeLiteral
    target_mode: Literal["CREATE_NEW", "NONE"]
    target_canonical_code: Optional[str] = None
    stored_status: str
    proposal_status: str
    is_terminal: bool
    can_approve: bool
    is_active: bool = False
    membership_mutated: bool = False
    is_evidence_stale: bool = False
    is_membership_stale: bool = False
    stale_reasons: List[str] = Field(default_factory=list)
    snapshot_fingerprint: str
    decision_rationale: str
    evidence_summary: Optional[str] = None
    decision_reason: Optional[str] = None
    rejection_reason: Optional[str] = None
    proposed_by: str
    proposed_at: datetime
    review_decision_id: Optional[str] = None
    items: List[W08CorrectionItemView] = Field(default_factory=list)
    before_state: Dict[str, Any] = Field(default_factory=dict)
    after_preview: Dict[str, Any] = Field(default_factory=dict)


class W08CorrectionQueueResponse(BaseModel):
    contract_status: W08ContractStatus = "PROPOSED_W08"
    metadata_only: bool = True
    total: int
    page: int
    limit: int
    proposals: List[W08CorrectionProposalView] = Field(default_factory=list)


class W08CorrectionAdjudicateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: W08AdjudicateActionLiteral
    decision_reason: Optional[str] = None
    adjudication_notes: Optional[str] = None
    rejection_reason: Optional[str] = None
    expected_snapshot_fingerprint: Optional[str] = Field(default=None, min_length=8, max_length=128)
    expected_active_membership_ids: Optional[List[UUID]] = None
    expected_source_record_version_ids: Optional[List[UUID]] = None


class W08CorrectionAdjudicateResponse(BaseModel):
    contract_status: W08ContractStatus = "PROPOSED_W08"
    proposal_id: str
    task_id: str
    action_taken: W08AdjudicateActionLiteral
    proposal_status: str
    is_terminal: bool
    can_approve: bool
    decision_id: Optional[str] = None
    decision_status: Optional[str] = None
    decision_reason: Optional[str] = None
    rejection_reason: Optional[str] = None
    rejected_by: Optional[str] = None
    rejected_at: Optional[datetime] = None
    is_active: bool = False
    identity_link_activated: bool = False
    ready_for_activation: bool = False
    idempotent_replay: bool = False
    adjudicated_by: str
    adjudicated_at: datetime


class W08CorrectionActivationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_proposal_id: Optional[UUID] = None
    expected_snapshot_fingerprint: Optional[str] = Field(default=None, min_length=8, max_length=128)
    expected_active_membership_ids: Optional[List[UUID]] = None
    expected_source_record_version_ids: Optional[List[UUID]] = None
    persist_must_not_merge: Optional[bool] = None


class W08EntityRefSummary(BaseModel):
    canonical_entity_id: str
    canonical_code: str
    entity_type: EntityPoolLiteral
    status: CanonicalEntityStatusLiteral
    retired_at: Optional[datetime] = None


class W08CorrectionActivationResponse(BaseModel):
    contract_status: W08ContractStatus = "PROPOSED_W08"
    decision_id: str
    proposal_id: str
    decision_type: W08ChangeTypeLiteral
    review_decision_is_active: bool = False
    activation_status: Literal["ACTIVATED", "REUSED"]
    idempotent_replay: bool = False
    batch_effective_at: datetime
    source_canonical_entity: W08EntityRefSummary
    new_canonical_entity: Optional[W08EntityRefSummary] = None
    closed_membership_ids: List[str] = Field(default_factory=list)
    created_membership_ids: List[str] = Field(default_factory=list)
    created_constraint_ids: List[str] = Field(default_factory=list)
    invalidated_canonical_field_ids: List[str] = Field(default_factory=list)
    golden_record_recalculation_required: bool = False
    manifest_ids: List[str] = Field(default_factory=list)
    audit_event_id: Optional[str] = None


class W08HistoryMembershipItem(BaseModel):
    membership_id: str
    canonical_entity_id: str
    canonical_code: str
    source_record_id: str
    source_system_code: Optional[str] = None
    source_key: Optional[str] = None
    record_version_number: Optional[int] = None
    status: MembershipStatusLiteral
    valid_from: datetime
    valid_to: Optional[datetime] = None
    decision_time: Optional[datetime] = None
    decision_reason: Optional[str] = None
    review_decision_id: Optional[str] = None
    approved_by: Optional[str] = None
    has_stale_source_since_activation: bool = False


class W08HistoryFieldMetadataItem(BaseModel):
    canonical_field_id: str
    field_name: str
    precedence_rule: Optional[str] = None
    is_current: bool
    valid_from: datetime
    valid_to: Optional[datetime] = None
    field_value_redacted: bool = True
    competing_values_redacted: bool = True


class W08HistoryManifestItem(BaseModel):
    manifest_id: str
    change_type: str
    source_record_id: str
    old_canonical_entity_id: str
    new_canonical_entity_id: Optional[str] = None
    old_membership_id: Optional[str] = None
    new_membership_id: Optional[str] = None
    review_decision_id: Optional[str] = None
    affected_export_job_id: Optional[str] = None
    decision_reason: str
    created_at: Optional[datetime] = None


class W08EntityHistoryResponse(BaseModel):
    contract_status: W08ContractStatus = "PROPOSED_W08"
    metadata_only: bool = True
    canonical_entity: CanonicalEntityDetailResponse
    membership_history: List[W08HistoryMembershipItem] = Field(default_factory=list)
    canonical_fields_metadata: List[W08HistoryFieldMetadataItem] = Field(default_factory=list)
    entity_relationships: List[Dict[str, Any]] = Field(default_factory=list)
    changed_mapping_manifests: List[W08HistoryManifestItem] = Field(default_factory=list)
    audit_events_metadata: List[CanonicalAuditTrailItem] = Field(default_factory=list)
    consistency_warnings: List[RegistryWarning] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# W09 Operational Lookup & Temporal Crosswalk Schemas
# ---------------------------------------------------------------------------

W09ContractStatus = Literal["PROPOSED_W09"]


class OperationalIdentityLookupResponse(BaseModel):
    contract_status: W09ContractStatus = "PROPOSED_W09"
    metadata_only: bool = True
    lookup_mode: Literal[
        "BY_SOURCE_RECORD_ID",
        "BY_SOURCE_TUPLE",
        "BY_CANONICAL_ID",
        "BY_CANONICAL_CODE",
    ]
    as_of: Optional[datetime] = None
    resolution_state: str
    is_usable: bool
    is_held: bool
    is_stale: bool
    source_record_id: Optional[str] = None
    source_system_code: Optional[str] = None
    entity_type: Optional[EntityPoolLiteral] = None
    source_key: Optional[str] = None
    current_source_record_version_id: Optional[str] = None
    membership_id: Optional[str] = None
    canonical_entity_id: Optional[str] = None
    canonical_code: Optional[str] = None
    canonical_status: Optional[CanonicalEntityStatusLiteral] = None
    pinned_source_record_version_id: Optional[str] = None
    review_decision_id: Optional[str] = None
    valid_from: Optional[datetime] = None
    valid_to: Optional[datetime] = None
    redirect_to_canonical_id: Optional[str] = None
    redirect_to_canonical_code: Optional[str] = None
    retired_at: Optional[datetime] = None
    retirement_reason: Optional[str] = None
    active_usable_member_count: int = 0


class TemporalCrosswalkRowView(BaseModel):
    source_record_id: str
    source_system_code: str
    entity_type: EntityPoolLiteral
    source_key: str
    membership_id: str
    canonical_entity_id: str
    canonical_code: str
    canonical_status: CanonicalEntityStatusLiteral
    membership_status: MembershipStatusLiteral
    pinned_source_record_version_id: Optional[str] = None
    current_source_record_version_id: Optional[str] = None
    review_decision_id: Optional[str] = None
    valid_from: datetime
    valid_to: Optional[datetime] = None


class TemporalCrosswalkResponse(BaseModel):
    contract_status: W09ContractStatus = "PROPOSED_W09"
    metadata_only: bool = True
    as_of: Optional[datetime] = None
    entity_type: Optional[EntityPoolLiteral] = None
    source_system_code: Optional[str] = None
    total_usable_rows: int
    authorized_unresolved_count: int
    held_excluded_count: int = 0
    stale_excluded_count: int = 0
    limit: int
    offset: int
    rows: List[TemporalCrosswalkRowView] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# W09 Versioned Export & FE Adapter Schemas
# ---------------------------------------------------------------------------


_JOB_CODE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{2,79}$")


class VersionedExportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    entity_pool: Literal["ACCOUNT", "CONTACT", "ALL"] = "ALL"
    permitted_audience: str = "INTERNAL_SALES"
    approved_only: bool = True
    exclude_held_and_stale: bool = True
    supersede_previous_job_id: Optional[UUID] = None
    job_code: Optional[str] = None

    @field_validator("job_code")
    @classmethod
    def _validate_job_code(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            return None
        if ".." in cleaned or not _JOB_CODE_RE.match(cleaned):
            raise ValueError("job_code must match ^[A-Za-z0-9][A-Za-z0-9_.-]{2,79}$ without '..'.")
        return cleaned


class VersionedExportArtifactView(BaseModel):
    file_name: str
    row_count: int
    file_size_bytes: int
    file_checksum: str
    headers: List[str] = Field(default_factory=list)


class VersionedExportManifestResponse(BaseModel):
    contract_status: W09ContractStatus = "PROPOSED_W09"
    metadata_only: bool = True
    export_id: str
    id: str
    export_job_id: str
    job_code: str
    export_type: str
    entity_pool: Literal["ACCOUNT", "CONTACT", "ALL"]
    export_status: str
    status: str
    creation_time: datetime
    created_at: datetime
    completed_at: Optional[datetime] = None
    extraction_time: Optional[datetime] = None
    extraction_at: Optional[datetime] = None
    permitted_audience: str
    requested_by: str
    total_items_exported: int
    unresolved_count: int
    held_excluded_count: int = 0
    stale_excluded_count: int = 0
    is_superseded: bool = False
    superseded_status: Literal["ACTIVE", "SUPERSEDED"] = "ACTIVE"
    superseded_by_job_id: Optional[str] = None
    superseded_items_count: int = 0
    superseded_reason: Optional[str] = None
    mapping_versions: List[str] = Field(default_factory=list)
    source_coverage: List[str] = Field(default_factory=list)
    mapping_version_entries: List[Dict[str, Any]] = Field(default_factory=list)
    source_coverage_entries: List[Dict[str, Any]] = Field(default_factory=list)
    supersession_deltas: List[Dict[str, Any]] = Field(default_factory=list)
    artifacts: List[VersionedExportArtifactView] = Field(default_factory=list)
    download_url: Optional[str] = None
    artifact_download_urls: Dict[str, str] = Field(default_factory=dict)
    file_checksum: Optional[str] = None


class VersionedExportListResponse(BaseModel):
    contract_status: W09ContractStatus = "PROPOSED_W09"
    metadata_only: bool = True
    total: int
    limit: int
    offset: int
    manifests: List[VersionedExportManifestResponse] = Field(default_factory=list)
