from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, Field


class CandidateEvidenceResponse(BaseModel):
    id: UUID
    rule_name: str
    field_name: str | None
    left_raw_value: str | None = None
    right_raw_value: str | None = None
    left_normalized_value: str | None = None
    right_normalized_value: str | None = None
    similarity_score: float | None
    weighted_score: float | None = None
    evidence_direction: str | None
    evidence_weight: float | None
    method: str | None = None
    sharing: str | None = None
    blocks_same_entity: bool | None = None
    sufficient_alone: bool | None = None
    explanation: str | None = None
    explanation_source: str | None = None
    is_legacy_evidence: bool | None = None
    provenance: Any = None
    policy_version: str | None
    created_at: datetime | None = None


class MatchingSourceVersionProvenance(BaseModel):
    source: str
    left_version_id: UUID | None = None
    right_version_id: UUID | None = None
    left_complete: bool
    right_complete: bool
    provenance_truncated: bool


class MatchingEvidenceFreshnessOutput(BaseModel):
    status: str
    is_fresh: bool


class MatchingEvidenceSnapshotOutput(BaseModel):
    candidate_pair_id: UUID
    candidate_version: int
    matching_run_id: UUID
    entity_pool: str
    source_record_ids: list[UUID]
    matching_source_record_versions: MatchingSourceVersionProvenance
    matching_evidence_freshness: MatchingEvidenceFreshnessOutput
    evidence_ids: list[UUID] = Field(default_factory=list)
    policy_versions: list[str] = Field(default_factory=list)
    snapshot_fingerprint: str


class MatchingEvidenceOutput(BaseModel):
    rule_version: list[str] = Field(default_factory=list)
    score_components: list[CandidateEvidenceResponse] = Field(default_factory=list)
    supporting_evidence: list[CandidateEvidenceResponse] = Field(default_factory=list)
    conflicting_evidence: list[CandidateEvidenceResponse] = Field(default_factory=list)
    conflict_flags: list[str] = Field(default_factory=list)
    candidate_generation_reasons: list[str] = Field(default_factory=list)
    evidence_limitations: list[str] = Field(default_factory=list)
    freshness_status: str | None = None
    hold_reasons: list[str] = Field(default_factory=list)
    source_versions: dict[str, Any] = Field(default_factory=dict)
    evidence_snapshot: MatchingEvidenceSnapshotOutput | None = None


class CandidateReviewTaskResponse(BaseModel):
    task_id: UUID
    task_code: str
    status: str
    priority: str | None


class CandidateReviewTaskDetailResponse(BaseModel):
    task_id: UUID
    task_code: str
    task_type: str
    status: str
    priority: str | None
    assigned_to: UUID | None = None
    created_at: datetime
    updated_at: datetime


class CandidateAssessmentStatus(BaseModel):
    is_current_assessment: bool
    is_actionable: bool
    has_conflicts: bool
    evidence_is_stale: bool = False
    evidence_freshness_status: str | None = None
    hold_reasons: list[str] = Field(default_factory=list)


class CandidatePairResponse(CandidateAssessmentStatus):
    id: UUID
    matching_run_id: UUID

    left_source_record_id: UUID
    right_source_record_id: UUID

    left_source_key: str
    right_source_key: str

    left_source_system_code: str
    right_source_system_code: str

    left_record_type: str
    right_record_type: str

    left_entity_subtype: str | None = None
    right_entity_subtype: str | None = None
    left_entity_level: str | None = None
    right_entity_level: str | None = None

    entity_pool: str
    similarity_score: float | None
    decision_tier: str | None
    proposed_category: str | None

    same_entity_blocked: bool | None = None
    weak_evidence_only: bool | None = None
    version: int

    evidence: list[CandidateEvidenceResponse]
    conflicts: list[CandidateEvidenceResponse]
    matching_evidence: MatchingEvidenceOutput | None = None

    review_state: str | None
    review_tasks: list[CandidateReviewTaskResponse]

    created_at: datetime


class CandidateListResponse(BaseModel):
    data_source: str
    total_candidates: int
    limit: int
    offset: int
    scope_note: str
    candidates: list[CandidatePairResponse]


class CandidateSourceRecordVersionResponse(BaseModel):
    id: UUID
    version_number: int
    checksum: str
    is_current: bool
    effective_from: datetime | None = None


class CandidateSourceRecordDetailResponse(BaseModel):
    id: UUID
    source_key: str
    source_system_id: UUID
    source_system_code: str
    source_system_name: str | None = None
    entity_type: str
    entity_subtype: str | None = None
    entity_level: str | None = None
    status: str
    import_batch_id: UUID
    record_payload: dict[str, Any] | None = None
    latest_version: CandidateSourceRecordVersionResponse | None = None


class CandidateMatchingRunResponse(BaseModel):
    id: UUID
    run_code: str
    entity_pool: str
    status: str
    policy_id: UUID | None = None
    total_candidates: int


class CandidateBlockingPathResponse(BaseModel):
    id: UUID
    blocking_key_name: str
    blocking_value: str


class CandidateConstraintResponse(BaseModel):
    id: UUID
    constraint_type: str
    source_record_a_id: UUID
    source_record_b_id: UUID
    review_decision_id: UUID
    is_active: bool
    created_at: datetime


class CandidateDetailResponse(CandidateAssessmentStatus):
    data_source: str
    id: UUID
    matching_run_id: UUID
    matching_run: CandidateMatchingRunResponse | None = None
    entity_pool: str
    similarity_score: float | None
    decision_tier: str | None
    proposed_category: str | None
    same_entity_blocked: bool | None = None
    weak_evidence_only: bool | None = None
    version: int
    left_record: CandidateSourceRecordDetailResponse
    right_record: CandidateSourceRecordDetailResponse
    blocking_paths: list[CandidateBlockingPathResponse] = Field(default_factory=list)
    evidence: list[CandidateEvidenceResponse] = Field(default_factory=list)
    conflicts: list[CandidateEvidenceResponse] = Field(default_factory=list)
    matching_evidence: MatchingEvidenceOutput | None = None
    active_constraints: list[CandidateConstraintResponse] = Field(default_factory=list)
    review_state: str | None = None
    review_tasks: list[CandidateReviewTaskDetailResponse] = Field(default_factory=list)
    provenance: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime


class CandidateEvidenceDetailResponse(CandidateAssessmentStatus):
    data_source: str
    candidate_pair_id: UUID
    matching_run_id: UUID
    entity_pool: str
    candidate_version: int
    left_source_record_id: UUID
    right_source_record_id: UUID
    left_source_system_code: str
    right_source_system_code: str
    left_source_key: str
    right_source_key: str
    left_source_record_version: CandidateSourceRecordVersionResponse | None = None
    right_source_record_version: CandidateSourceRecordVersionResponse | None = None
    total_score: float | None
    proposed_category: str | None = None
    same_entity_blocked: bool | None = None
    weak_evidence_only: bool | None = None
    policy_versions: list[str] = Field(default_factory=list)
    blocking_paths: list[CandidateBlockingPathResponse] = Field(default_factory=list)
    evidence_count: int
    conflicts_count: int
    evidence: list[CandidateEvidenceResponse] = Field(default_factory=list)
    conflicts: list[CandidateEvidenceResponse] = Field(default_factory=list)
    matching_evidence: MatchingEvidenceOutput | None = None


class CandidateSummaryScopeResponse(BaseModel):
    entity_type: str | None = None
    matching_run_id: UUID | None = None
    review_state: str | None = None
    same_entity_blocked: bool | None = None
    has_conflicts: bool | None = None
    includes_all_runs_by_default: bool = False
    include_history: bool = False
    note: str


class CandidateSummaryResponse(BaseModel):
    data_source: str
    scope: CandidateSummaryScopeResponse
    total_candidates: int
    unique_source_record_pairs: int
    distinct_matching_runs: int
    by_entity_pool: dict[str, int]
    by_review_state: dict[str, int]
    held_and_conflict_counts: dict[str, int]
    by_decision_tier: dict[str, int]
    by_proposed_category: dict[str, int]
