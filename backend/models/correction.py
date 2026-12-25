"""W08 Reversible Resolution Correction Proposal ORM models (Architecture A).

Links CorrectionProposal <-> ReviewTask (3-way XOR) <-> ReviewDecision without
altering review_decisions or weakening 0010 append-only triggers.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Column,
    ForeignKey,
    Index,
    Integer,
    JSON,
    String,
    Text,
    UniqueConstraint,
)

from backend.models.base import Base, GUIDType, ISOUtcDateTime


class CorrectionProposal(Base):
    """Maker-Checker proposal for W08 SPLIT (batch/single) or UNLINK correction."""

    __tablename__ = "correction_proposals"
    __table_args__ = (
        UniqueConstraint("proposal_code", name="uq_corr_prop_code"),
        UniqueConstraint("review_decision_id", name="uq_corr_prop_review_decision"),
        CheckConstraint("entity_type IN ('ACCOUNT', 'CONTACT')", name="chk_corr_prop_pool"),
        CheckConstraint("change_type IN ('SPLIT', 'UNLINK')", name="chk_corr_prop_type"),
        CheckConstraint(
            "(change_type = 'SPLIT' AND target_mode = 'CREATE_NEW') OR "
            "(change_type = 'UNLINK' AND target_mode = 'NONE')",
            name="chk_corr_prop_target_mode",
        ),
        CheckConstraint("persist_must_not_merge = true", name="chk_corr_prop_must_not_merge"),
        CheckConstraint(
            "status IN ('PENDING_APPROVAL', 'DEFERRED', 'APPROVED', 'REJECTED', 'REQUEST_MORE_EVIDENCE', 'EXECUTED', 'STALE')",
            name="chk_corr_prop_status",
        ),
        CheckConstraint(
            "status <> 'REJECTED' OR (rejection_reason IS NOT NULL AND rejected_by IS NOT NULL AND rejected_at IS NOT NULL AND review_decision_id IS NULL)",
            name="chk_corr_prop_reject_fields",
        ),
        CheckConstraint(
            "status NOT IN ('PENDING_APPROVAL', 'DEFERRED', 'REJECTED', 'REQUEST_MORE_EVIDENCE', 'STALE') OR review_decision_id IS NULL",
            name="chk_corr_prop_non_approve_no_decision",
        ),
        CheckConstraint(
            "status NOT IN ('APPROVED', 'EXECUTED') OR review_decision_id IS NOT NULL",
            name="chk_corr_prop_approve_decision",
        ),
        Index("ix_corr_prop_entity_status", "canonical_entity_id", "status"),
    )

    id = Column(GUIDType, primary_key=True, default=uuid.uuid4)
    proposal_code = Column(String(100), nullable=False)
    canonical_entity_id = Column(
        GUIDType,
        ForeignKey("canonical_entities.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    entity_type = Column(String(50), nullable=False)
    change_type = Column(String(50), nullable=False)
    target_mode = Column(String(50), nullable=False)
    status = Column(String(50), nullable=False, default="PENDING_APPROVAL")
    snapshot_fingerprint = Column(String(64), nullable=False)
    decision_rationale = Column(Text, nullable=False)
    evidence_summary = Column(Text, nullable=True)
    before_state_json = Column(JSON, nullable=False)
    after_preview_json = Column(JSON, nullable=False)
    persist_must_not_merge = Column(Boolean, nullable=False, default=True)

    proposed_by = Column(
        GUIDType,
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    proposed_at = Column(ISOUtcDateTime, nullable=False, default=lambda: datetime.now(timezone.utc))

    adjudication_action = Column(String(50), nullable=True)
    adjudication_request_fingerprint = Column(String(64), nullable=True)
    adjudicated_by = Column(GUIDType, ForeignKey("users.id", ondelete="RESTRICT"), nullable=True)
    adjudicated_at = Column(ISOUtcDateTime, nullable=True)
    decision_reason = Column(Text, nullable=True)

    rejection_reason = Column(Text, nullable=True)
    rejected_by = Column(GUIDType, ForeignKey("users.id", ondelete="RESTRICT"), nullable=True)
    rejected_at = Column(ISOUtcDateTime, nullable=True)

    deferred_reason = Column(Text, nullable=True)
    deferred_by = Column(GUIDType, ForeignKey("users.id", ondelete="RESTRICT"), nullable=True)
    deferred_at = Column(ISOUtcDateTime, nullable=True)

    evidence_requested_reason = Column(Text, nullable=True)
    evidence_requested_by = Column(GUIDType, ForeignKey("users.id", ondelete="RESTRICT"), nullable=True)
    evidence_requested_at = Column(ISOUtcDateTime, nullable=True)

    # Bound & protected by triggers trg_enforce_correction_decision_binding and 0010 no-delete
    # (no DDL circular FK so SQLite Base.metadata.drop_all with PRAGMA foreign_keys=ON drops cleanly).
    review_decision_id = Column(
        GUIDType,
        nullable=True,
        index=True,
    )
    executed_at = Column(ISOUtcDateTime, nullable=True)
    created_at = Column(ISOUtcDateTime, nullable=False, default=lambda: datetime.now(timezone.utc))
    updated_at = Column(
        ISOUtcDateTime,
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )


class CorrectionProposalItem(Base):
    """Individual pinned membership and source version item in a W08 correction proposal."""

    __tablename__ = "correction_proposal_items"
    __table_args__ = (
        UniqueConstraint("correction_proposal_id", "source_record_id", name="uq_corr_item_prop_rec"),
        UniqueConstraint(
            "correction_proposal_id",
            "expected_active_membership_id",
            name="uq_corr_item_prop_mem",
        ),
    )

    id = Column(GUIDType, primary_key=True, default=uuid.uuid4)
    correction_proposal_id = Column(
        GUIDType,
        ForeignKey("correction_proposals.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    source_record_id = Column(
        GUIDType,
        ForeignKey("source_records.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    expected_active_membership_id = Column(
        GUIDType,
        ForeignKey("canonical_memberships.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    expected_source_record_version_id = Column(
        GUIDType,
        ForeignKey("source_record_versions.id", ondelete="RESTRICT"),
        nullable=False,
    )
    source_system_code = Column(String(100), nullable=False)
    source_key = Column(String(255), nullable=False)
    version_number = Column(Integer, nullable=False)
    created_at = Column(ISOUtcDateTime, nullable=False, default=lambda: datetime.now(timezone.utc))
