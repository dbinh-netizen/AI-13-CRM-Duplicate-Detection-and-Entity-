"""Pydantic response and error metadata schemas for W07 Canonical Registry Read-Only API.

All contracts in Stage 3A are read-only metadata views annotated as PROPOSED_W07
until BA/PM formally approves the Canonical Activation Policy and access_label matrix.
Sensitive CRM field values (field_value, competing_values, raw_payload, record_payload,
reviewed_snapshot, evidence_snapshot, raw audit details_payload) are never returned.
"""

from __future__ import annotations

from datetime import datetime
from typing import Dict, List, Literal, Optional, Union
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
