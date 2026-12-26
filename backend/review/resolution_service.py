"""Split, Unlink & Conflict Resolution Service for SongNhat CRM Review Workflow.

Sub-milestone: P2.4.6 - Reject, Split, Unlink & Conflict Resolution
Module: backend.review.resolution_service

Key Responsibilities:
1. Cluster Split Management (FR-RES-04 / REV 07):
   - Partitions a mixed/inconsistent cluster into 2 or more independent homogenous clusters.
   - Updates old cluster status to `SPLIT`, marks old memberships `REMOVED`.
   - Creates new candidate clusters with new codes and active members.
   - Enforces pool homogeneity (ACCOUNT vs CONTACT separation).
2. Legacy Unlink Guard:
   - Requires approved W06 pair review or W08 canonical correction for production writes.
3. Conflict Detection & Audit Logging:
   - Identifies transitive contradictions, conflicting constraints, and multi-membership anomalies.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, NoReturn, Optional, Set, Union
from uuid import UUID

from pydantic import BaseModel, Field
from sqlalchemy import select, and_, desc
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from backend.canonical.reversal_persistence import is_retryable_lock_error
from backend.canonical.snapshot_transactions import reserve_sqlite_writer
from backend.models.canonical import CanonicalMembership
from backend.models.governance import AuditEvent
from backend.models.intake import SourceRecord
from backend.models.review import (
    CandidateCluster,
    CandidateClusterMember,
    PairDecisionConstraint,
)
from backend.review.evidence_snapshot import (
    verify_active_db_user_with_security_state,
    verify_entity_full_access_scope,
)

logger = logging.getLogger(__name__)


class SplitGroupDefinition(BaseModel):
    """Specification of member source record IDs assigned to a new cluster partition."""

    group_label: str
    source_record_ids: List[str] = Field(min_length=1)


class SplitClusterRequest(BaseModel):
    """Request contract for executing a cluster split."""

    cluster_id: str
    groups: List[SplitGroupDefinition] = Field(min_length=2, description="At least 2 groups required to split")
    split_rationale: str = Field(min_length=5, description="Mandatory business reason for split")


class SplitClusterResult(BaseModel):
    """Output summary of completed cluster split."""

    original_cluster_id: str
    original_cluster_code: str
    status: str  # SPLIT
    new_clusters_created: List[Dict[str, Any]] = Field(default_factory=list)
    split_at: datetime
    performed_by: str


class UnlinkPairRequest(BaseModel):
    """Request contract for decoupling two previously linked records."""

    source_record_a_id: str
    source_record_b_id: str
    unlink_reason: str = Field(min_length=5, description="Mandatory business reason for unlink")


class ConflictItem(BaseModel):
    """Diagnostic detail of a detected conflict or anomaly."""

    conflict_type: str
    severity: str  # CRITICAL, HIGH, MEDIUM
    entity_a_id: str
    entity_b_id: Optional[str] = None
    cluster_id: Optional[str] = None
    explanation: str


# ---------------------------------------------------------------------------
# Resolution Service Implementation
# ---------------------------------------------------------------------------

class LegacyResolutionConflict(Exception):
    """The requested change requires a different approved workflow."""


class ResolutionService:
    """Service orchestrating Cluster Split, Pair Unlink, and Conflict Detection."""

    def split_cluster(
        self,
        session: Session,
        request: SplitClusterRequest,
        approver_user_id: Union[str, UUID],
        actor_username: str,
    ) -> SplitClusterResult:
        """
        Split a candidate cluster into 2 or more smaller coherent clusters.
        Only users with APPROVER or ADMINISTRATOR role are authorized.
        """
        c_uuid = UUID(str(request.cluster_id))
        a_uuid = UUID(str(approver_user_id))

        approver_user, _, _ = verify_active_db_user_with_security_state(
            session=session,
            user_id=a_uuid,
            required_roles={"APPROVER", "ADMINISTRATOR"},
            required_permissions={"CANONICAL_SPLIT"},
            forbid_admin=False,
        )

        reserve_sqlite_writer(session)
        cluster = session.scalar(
            select(CandidateCluster).where(CandidateCluster.id == c_uuid)
            .with_for_update().execution_options(populate_existing=True)
        )
        if cluster is None:
            raise LookupError(f"CandidateCluster '{request.cluster_id}' not found.")

        existing_members = session.scalars(
            select(CandidateClusterMember).where(
                CandidateClusterMember.candidate_cluster_id == c_uuid,
                CandidateClusterMember.status == "ACTIVE",
            ).order_by(CandidateClusterMember.source_record_id)
            .with_for_update().execution_options(populate_existing=True)
        ).all()
        record_ids = [member.source_record_id for member in existing_members]
        try:
            locked_ids = session.scalars(
                select(SourceRecord.id).where(SourceRecord.id.in_(record_ids))
                .order_by(SourceRecord.id).with_for_update(nowait=True)
            ).all()
        except OperationalError as exc:
            if not is_retryable_lock_error(exc):
                raise
            session.rollback()
            raise LegacyResolutionConflict("Candidate records are busy. Retry the split.") from exc

        self._require_record_scope(session, a_uuid, record_ids, known_ids=set(locked_ids))
        if session.scalar(select(CanonicalMembership.id).where(
            CanonicalMembership.source_record_id.in_(record_ids),
            CanonicalMembership.valid_to.is_(None),
        ).limit(1)) is not None:
            raise LegacyResolutionConflict(
                "This cluster has current canonical memberships. Use an approved W08 correction."
            )

        existing_member_ids = {str(record_id) for record_id in record_ids}

        # Validate that all requested group members exist in the original cluster
        requested_ids: Set[str] = set()
        for g in request.groups:
            for s_id in g.source_record_ids:
                if s_id in requested_ids:
                    raise ValueError(f"Duplicate record '{s_id}' specified across multiple split groups.")
                if s_id not in existing_member_ids:
                    raise ValueError(
                        f"Record '{s_id}' in group '{g.group_label}' is not an active member of cluster '{cluster.cluster_code}'."
                    )
                requested_ids.add(s_id)
        if requested_ids != existing_member_ids:
            raise ValueError("Split groups must include every active member of the candidate cluster.")

        now_dt = datetime.now(timezone.utc)

        # 1. Update old cluster status to SPLIT
        cluster.status = "SPLIT"
        cluster.updated_at = now_dt

        # Mark all old members as REMOVED
        for m in existing_members:
            m.status = "REMOVED"
            m.removed_at = now_dt

        # 2. Create new clusters for each split group with >= 2 members
        new_clusters_info: List[Dict[str, Any]] = []

        for g in request.groups:
            # If group has only 1 member, it stands as independent (no cluster required)
            if len(g.source_record_ids) < 2:
                new_clusters_info.append(
                    {
                        "group_label": g.group_label,
                        "cluster_id": None,
                        "cluster_code": "STANDALONE_RECORD",
                        "member_count": len(g.source_record_ids),
                        "source_record_ids": g.source_record_ids,
                    }
                )
                continue

            new_c_id = uuid.uuid4()
            new_c_code = f"CLUS-SPLIT-{cluster.entity_pool[:3]}-{now_dt.strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:6]}"

            new_cluster = CandidateCluster(
                id=new_c_id,
                cluster_code=new_c_code,
                matching_run_id=cluster.matching_run_id,
                entity_pool=cluster.entity_pool,
                status="PROPOSED",
                suggested_action="SPLIT_RESOLVED",
                created_at=now_dt,
                updated_at=now_dt,
            )
            session.add(new_cluster)
            session.flush()

            # Attach active members to new cluster
            for s_id in g.source_record_ids:
                new_member = CandidateClusterMember(
                    id=uuid.uuid4(),
                    candidate_cluster_id=new_c_id,
                    source_record_id=UUID(s_id),
                    membership_role="MEMBER",
                    status="ACTIVE",
                    confidence_score=None,
                    added_at=now_dt,
                )
                session.add(new_member)

            new_clusters_info.append(
                {
                    "group_label": g.group_label,
                    "cluster_id": str(new_c_id),
                    "cluster_code": new_c_code,
                    "member_count": len(g.source_record_ids),
                    "source_record_ids": g.source_record_ids,
                }
            )

        # 3. Log CLUSTER_SPLIT audit event with SHA-256 hash chaining
        self._record_audit(
            session=session,
            action="SPLIT",
            event_type="CLUSTER_SPLIT",
            target_type=CandidateCluster.__tablename__,
            target_id=str(cluster.id),
            actor=approver_user.username,
            actor_id=approver_user.id,
            details={
                "original_cluster_code": cluster.cluster_code,
                "split_rationale": request.split_rationale,
                "groups_count": len(request.groups),
                "performed_by": str(a_uuid),
                "new_clusters": new_clusters_info,
            },
        )

        session.commit()

        return SplitClusterResult(
            original_cluster_id=str(cluster.id),
            original_cluster_code=cluster.cluster_code,
            status="SPLIT",
            new_clusters_created=new_clusters_info,
            split_at=now_dt,
            performed_by=approver_user.username,
        )

    def unlink_pair(
        self,
        session: Session,
        request: UnlinkPairRequest,
        approver_user_id: Union[str, UUID],
        actor_username: str,
    ) -> NoReturn:
        """Require approved review for production pair protection."""
        actor_id = UUID(str(approver_user_id))
        verify_active_db_user_with_security_state(
            session=session,
            user_id=actor_id,
            required_roles={"APPROVER", "ADMINISTRATOR"},
            required_permissions={"DECISION_APPROVE"},
            forbid_admin=False,
        )
        id_a = UUID(request.source_record_a_id)
        id_b = UUID(request.source_record_b_id)
        if id_a == id_b:
            raise ValueError("Cannot unlink a record from itself.")

        record_ids = [id_a, id_b]
        known_ids = set(session.scalars(select(SourceRecord.id).where(SourceRecord.id.in_(record_ids))))
        self._require_record_scope(session, actor_id, record_ids, known_ids=known_ids)
        raise LegacyResolutionConflict(
            "Direct unlink requires an approved W06 pair review or W08 canonical correction."
        )

    @staticmethod
    def _require_record_scope(
        session: Session, actor_id: UUID, record_ids: List[UUID], *, known_ids: Set[UUID],
    ) -> None:
        if set(record_ids) != known_ids:
            raise PermissionError("Access denied: Unable to verify scope for every affected record.")
        verify_entity_full_access_scope(session, actor_id, None, extra_record_ids=record_ids)

    def detect_conflicts(
        self,
        session: Session,
        cluster_id: Optional[Union[str, UUID]] = None,
    ) -> List[ConflictItem]:
        """Scan and detect contradictions (MUST_NOT_MERGE within clusters, contradictory decisions)."""
        conflicts: List[ConflictItem] = []

        cl_query = select(CandidateCluster)
        if cluster_id:
            cl_query = cl_query.where(CandidateCluster.id == UUID(str(cluster_id)))

        clusters = session.execute(cl_query).scalars().all()

        for c in clusters:
            members = session.execute(
                select(CandidateClusterMember.source_record_id)
                .where(
                    and_(
                        CandidateClusterMember.candidate_cluster_id == c.id,
                        CandidateClusterMember.status == "ACTIVE",
                    )
                )
            ).scalars().all()

            if len(members) < 2:
                continue

            # Check if any pair in this cluster has an active MUST_NOT_MERGE constraint
            constraints = session.execute(
                select(PairDecisionConstraint)
                .where(
                    and_(
                        PairDecisionConstraint.is_active == True,
                        PairDecisionConstraint.constraint_type == "MUST_NOT_MERGE",
                        PairDecisionConstraint.source_record_a_id.in_(members),
                        PairDecisionConstraint.source_record_b_id.in_(members),
                    )
                )
            ).scalars().all()

            for con in constraints:
                conflicts.append(
                    ConflictItem(
                        conflict_type="TRANSITIVE_MUST_NOT_MERGE_CONTRADICTION",
                        severity="CRITICAL",
                        entity_a_id=str(con.source_record_a_id),
                        entity_b_id=str(con.source_record_b_id),
                        cluster_id=str(c.id),
                        explanation=(
                            f"Cluster '{c.cluster_code}' contains pair ({con.source_record_a_id}, {con.source_record_b_id}) "
                            f"which has an active MUST_NOT_MERGE constraint."
                        ),
                    )
                )

        return conflicts

    def _record_audit(
        self,
        session: Session,
        action: str,
        event_type: str,
        target_type: str,
        target_id: str,
        actor: str,
        details: Dict[str, Any],
        actor_id: Optional[Union[str, UUID]] = None,
    ) -> AuditEvent:
        """Append an auditable event with cryptographic hash chaining."""
        from backend.matching.matching_run_service import generate_event_hash

        now_dt = datetime.now(timezone.utc)
        last_row = session.execute(
            select(AuditEvent.event_hash, AuditEvent.created_at)
            .where(
                AuditEvent.target_entity_type == target_type,
                AuditEvent.target_entity_id == target_id,
            )
            .order_by(desc(AuditEvent.created_at), desc(AuditEvent.id))
            .limit(1)
        ).first()
        last_event = last_row[0] if last_row else None
        if last_row and last_row[1] is not None:
            last_ts = last_row[1] if last_row[1].tzinfo else last_row[1].replace(tzinfo=timezone.utc)
            if now_dt <= last_ts:
                now_dt = last_ts + timedelta(microseconds=1)

        evt_hash = generate_event_hash(
            previous_hash=last_event,
            event_type=event_type,
            action=action,
            target_type=target_type,
            target_id=target_id,
            timestamp_str=now_dt.isoformat(),
            payload=details,
        )

        audit_rec = AuditEvent(
            id=uuid.uuid4(),
            event_type=event_type,
            actor_id=UUID(str(actor_id)) if actor_id else None,
            actor_username=actor,
            target_entity_type=target_type,
            target_entity_id=target_id,
            action=action,
            details_payload=details,
            previous_event_hash=last_event,
            event_hash=evt_hash,
            created_at=now_dt,
        )
        session.add(audit_rec)
        session.flush()
        return audit_rec
