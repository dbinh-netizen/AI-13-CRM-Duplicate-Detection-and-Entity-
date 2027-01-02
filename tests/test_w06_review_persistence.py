"""W06 Database Verification, Review Decision Persistence & Constraint Test Suite.

Milestone: [W06][DB] Khắc phục sai lệch phiên bản Database và hoàn thiện Review Decision Persistence
Covers:
1. BLK-PM-02: Fresh Alembic migration from <base> to current head 0015, 37 core + 3 legacy + alembic_version tables (41 total), and immutability triggers.
2. PAIR-002: Same source_key across different SourceSystems remains distinct; uq_source_entity_key & CandidatePair mapping.
3. BLK-02: 3-record cluster fixture with candidate edges, conflict evidence (TAX_ID), and BR-01 enforcement.
4. Review Decision Persistence across simulated application restart (dispose engine & re-query) + raw immutability.
5. Constraints & Concurrency: chk_no_self_approval, chk_approved_requires_approver, uq_review_task_decision race condition,
   and W07 Canonical/Temporal schema readiness (zero premature canonical activation).
6. W06 Review Persistence (0012): HELD/SUPERSEDED relationships, SUPERSEDED export_jobs + provenance fields,
   DEFERRED review tasks/decisions, source_record_version_id on canonical_memberships & candidate_pairs, and canonical_fields survivorship metadata.
"""

import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from threading import Barrier, Event, local

import pytest
from alembic.script import ScriptDirectory
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.exc import IntegrityError, InternalError, MultipleResultsFound, OperationalError
from sqlalchemy.orm import sessionmaker

from backend.canonical.activation_service import CanonicalActivationService
from backend.canonical.contact_account_resolver import ContactAccountResolver
from backend.canonical.export_service import CanonicalExportService
from backend.canonical.golden_record_service import (
    FieldConsolidationPolicy, GoldenRecordService, GoldenRecordStrategy,
)
from backend.canonical.intake_service import IntakeService
from backend.canonical.matching_pipeline_service import CanonicalMatchingPipelineService
from backend.matching.blocking_engine import BlockingCandidatePair, BlockingPath, BlockingStrategy
from backend.matching.evidence_builder import EvidenceBuilder
from backend.matching.matching_engine import MatchingEngine, MatchingRunRequest, MatchingRunType
from backend.matching.matching_run_service import MatchingRunService
from backend.matching.similarity_scorer import SimilarityScorer
from backend.models.access_control import Role, User, UserAccessScope, UserRole
from backend.models.canonical import (
    CanonicalEntity, CanonicalField, CanonicalFieldProvenance, CanonicalMembership, EntityRelationship,
)
from backend.models.governance import AuditEvent, ExportJob, ExportManifestItem
from backend.models.intake import ImportBatch, MatchingRun, SourceRecord, SourceRecordVersion, SourceSystem
from backend.models.matching import CandidateBlockingPath, CandidatePair, CandidatePairEvidence
from backend.models.review import (
    CandidateCluster,
    CandidateClusterMember,
    PairDecisionConstraint,
    ReviewDecision,
    ReviewTask,
)
from backend.review.approval_service import AdjudicationAction, AdjudicationRequest, ApprovalService
from backend.review.cluster_service import ClusterService
from backend.review.evidence_snapshot import build_pair_evidence_snapshot
from backend.review.proposal_service import (
    CandidateProposalRequest, ProposalDecisionType, ProposalService, ProposalSubmissionRequest,
)
from backend.review.queue_service import ReviewQueueService, TaskFilterParams
from backend.review.snapshots import approved_snapshot, capture_review_snapshot
from backend.review.task_transactions import ACTIVE_PAIR_REVIEW_STATUSES, PROPOSAL_SUPERSEDED, TASK_SUPERSEDED


def _build_sqlite_engine(db_path: Path, *, timeout: float = 5):
    eng = create_engine(
        f"sqlite:///{db_path.as_posix()}",
        connect_args={"check_same_thread": False, "timeout": timeout},
    )

    @event.listens_for(eng, "connect")
    def _enable_fk(dbapi_connection, connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    return eng


@pytest.fixture
def migrated_db(tmp_path, request):
    """Use SQLite by default or a database from the verified PostgreSQL runner."""
    yield from _migrated_database(tmp_path, request, "head")


@pytest.fixture
def migrated_0016_db(tmp_path, request):
    yield from _migrated_database(tmp_path, request, "0016")


def _migrated_database(tmp_path, request, target):
    postgres = request.config.pluginmanager.get_plugin("w06_postgresql_databases")
    if postgres is not None:
        with postgres.database() as engine:
            postgres.migrate(engine, target)
            with sessionmaker(autocommit=False, autoflush=False, bind=engine)() as session:
                yield None, engine, session
        return

    db_path = tmp_path / "w06_test.db"
    request.getfixturevalue("sqlite_migrate")(db_path, target)
    eng = _build_sqlite_engine(db_path)
    Session = sessionmaker(autocommit=False, autoflush=False, bind=eng)
    session = Session()
    try:
        yield db_path, eng, session
    finally:
        session.close()
        eng.dispose()


def _seed_steward_and_approver(session):
    """Helper to fetch or create distinct Steward and Approver users with RBAC roles."""
    steward_role = session.query(Role).filter_by(role_code="DATA_STEWARD").first()
    approver_role = session.query(Role).filter_by(role_code="APPROVER").first()
    if not steward_role:
        steward_role = Role(role_code="DATA_STEWARD", role_name="Data Steward")
        session.add(steward_role)
    if not approver_role:
        approver_role = Role(role_code="APPROVER", role_name="Approver")
        session.add(approver_role)
    session.flush()

    steward = User(
        username="steward_w06",
        email="steward_w06@songnhat.vn",
        password_hash="hashed_pw",
        full_name="Steward W06",
        is_active=True,
    )
    approver = User(
        username="approver_w06",
        email="approver_w06@songnhat.vn",
        password_hash="hashed_pw",
        full_name="Approver W06",
        is_active=True,
    )
    approver2 = User(
        username="approver2_w06",
        email="approver2_w06@songnhat.vn",
        password_hash="hashed_pw",
        full_name="Approver 2 W06",
        is_active=True,
    )
    session.add_all([steward, approver, approver2])
    session.flush()

    session.add_all([
        UserRole(user_id=steward.id, role_id=steward_role.id),
        UserRole(user_id=approver.id, role_id=approver_role.id),
        UserRole(user_id=approver2.id, role_id=approver_role.id),
    ])
    session.flush()
    return steward, approver, approver2


def test_w06_01_alembic_fresh_migration_to_head(migrated_db):
    """BLK-PM-02: Verify the fresh schema and immutability triggers."""
    _, eng, session = migrated_db
    insp = inspect(eng)
    tables = set(insp.get_table_names())

    # 40 core (incl. 0015, 0016 & 0017 tables) + 3 legacy + 1 alembic_version = 44
    assert len(tables) == 44
    assert "alembic_version" in tables
    assert {"legacy_source_records", "legacy_candidate_pairs", "legacy_audit_logs"}.issubset(tables)

    rev = session.execute(text("SELECT version_num FROM alembic_version")).scalar()
    graph = ScriptDirectory(str(Path(__file__).resolve().parents[1] / "backend" / "alembic"))
    assert graph.get_heads() == [rev]
    assert graph.get_revision("0013").down_revision == "0012"

    triggers = {
        row[0]
        for row in session.execute(text("SELECT name FROM sqlite_master WHERE type='trigger'")).fetchall()
    }
    expected_triggers = {
        "trg_source_records_immutable_raw",
        "trg_source_record_versions_immutable_raw",
        "trg_review_decisions_no_update",
        "trg_review_decisions_no_delete",
        "trg_audit_events_no_update",
        "trg_audit_events_no_delete",
    }
    assert expected_triggers.issubset(triggers)


def test_w06_02_pair_002_source_key_distinction_across_sources(migrated_db):
    """PAIR-002: Identical source_key across CRM_A and CRM_B must stay distinct and map cleanly in CandidatePair."""
    _, _, session = migrated_db

    sys_a = SourceSystem(source_code="W06_CRM_A", source_name="CRM A", system_type="CRM", entity_type="ACCOUNT")
    sys_b = SourceSystem(source_code="W06_CRM_B", source_name="CRM B", system_type="CRM", entity_type="ACCOUNT")
    session.add_all([sys_a, sys_b])
    session.flush()

    batch_a = ImportBatch(
        source_system_id=sys_a.id,
        batch_code="W06-BATCH-A",
        batch_type="FULL",
        file_name="a.csv",
        file_checksum="chk-w06-a",
        file_size_bytes=512,
        total_rows_received=1,
        total_rows_valid=1,
        total_rows_quarantined=0,
        total_rows_rejected=0,
        status="COMPLETED",
    )
    batch_b = ImportBatch(
        source_system_id=sys_b.id,
        batch_code="W06-BATCH-B",
        batch_type="FULL",
        file_name="b.csv",
        file_checksum="chk-w06-b",
        file_size_bytes=512,
        total_rows_received=1,
        total_rows_valid=1,
        total_rows_quarantined=0,
        total_rows_rejected=0,
        status="COMPLETED",
    )
    session.add_all([batch_a, batch_b])
    session.flush()

    # Same source_key "ACC-001" in two different systems -> allowed and distinct!
    rec_a = SourceRecord(
        source_system_id=sys_a.id,
        entity_type="ACCOUNT",
        source_key="ACC-001",
        import_batch_id=batch_a.id,
        entity_level="company",
        record_payload={"legal_name": "Cong ty A", "tax_id": "0311111111"},
        status="VALID",
    )
    rec_b = SourceRecord(
        source_system_id=sys_b.id,
        entity_type="ACCOUNT",
        source_key="ACC-001",
        import_batch_id=batch_b.id,
        entity_level="company",
        record_payload={"legal_name": "Cong ty B", "tax_id": "0311111111"},
        status="VALID",
    )
    session.add_all([rec_a, rec_b])
    session.commit()

    assert rec_a.id != rec_b.id

    # Same source_key in the SAME system + entity_type must fail uq_source_entity_key
    dup_in_a = SourceRecord(
        source_system_id=sys_a.id,
        entity_type="ACCOUNT",
        source_key="ACC-001",
        import_batch_id=batch_a.id,
        record_payload={"legal_name": "Duplicate Key"},
        status="VALID",
    )
    session.add(dup_in_a)
    with pytest.raises(IntegrityError):
        session.flush()
    session.rollback()

    # Map candidate pair accurately between rec_a and rec_b
    run = MatchingRun(run_code="W06-RUN-PAIR002", entity_pool="ACCOUNT", status="COMPLETED", total_candidates=1)
    session.add(run)
    session.flush()

    left_id, right_id = sorted([rec_a.id, rec_b.id])
    pair = CandidatePair(
        matching_run_id=run.id,
        left_source_record_id=left_id,
        right_source_record_id=right_id,
        entity_type="ACCOUNT",
        total_score=92.0,
        decision_tier="REVIEW_REQUIRED",
        proposed_category="SUSPECTED_DUPLICATE",
    )
    session.add(pair)
    session.commit()

    queried_pair = session.query(CandidatePair).filter_by(id=pair.id).first()
    assert queried_pair.left_source_record_id < queried_pair.right_source_record_id
    assert {queried_pair.left_source_record_id, queried_pair.right_source_record_id} == {rec_a.id, rec_b.id}


def test_w06_03_blk_02_three_record_cluster_and_conflict_evidence(migrated_db):
    """BLK-02: 3-record cluster fixture with candidate edges, conflict evidence (TAX_ID), and BR-01."""
    _, _, session = migrated_db
    steward, _, _ = _seed_steward_and_approver(session)

    sys_a = SourceSystem(source_code="BLK02_CRM_A", source_name="CRM A", system_type="CRM", entity_type="ACCOUNT")
    session.add(sys_a)
    session.flush()

    batch = ImportBatch(
        source_system_id=sys_a.id,
        batch_code="BLK02-BATCH",
        batch_type="FULL",
        file_name="blk02.csv",
        file_checksum="chk-blk02",
        file_size_bytes=1024,
        total_rows_received=3,
        total_rows_valid=3,
        total_rows_quarantined=0,
        total_rows_rejected=0,
        status="COMPLETED",
    )
    session.add(batch)
    session.flush()

    rec_a = SourceRecord(
        source_system_id=sys_a.id,
        entity_type="ACCOUNT",
        source_key="BLK-A",
        import_batch_id=batch.id,
        record_payload={"legal_name": "Cong ty Co khi A Chau", "tax_id": "0300000111"},
        status="VALID",
    )
    rec_b = SourceRecord(
        source_system_id=sys_a.id,
        entity_type="ACCOUNT",
        source_key="BLK-B",
        import_batch_id=batch.id,
        record_payload={"legal_name": "Cty Co khi A Chau", "phone": "02838889999"},
        status="VALID",
    )
    rec_c = SourceRecord(
        source_system_id=sys_a.id,
        entity_type="ACCOUNT",
        source_key="BLK-C",
        import_batch_id=batch.id,
        record_payload={"legal_name": "Cong ty Co khi A Chau", "tax_id": "0300000222"},
        status="VALID",
    )
    session.add_all([rec_a, rec_b, rec_c])
    session.flush()

    run = MatchingRun(run_code="BLK02-RUN", entity_pool="ACCOUNT", status="COMPLETED", total_candidates=3)
    session.add(run)
    session.flush()

    # Create 3-record cluster
    cluster = CandidateCluster(
        cluster_code="CLU-BLK02-01",
        matching_run_id=run.id,
        entity_pool="ACCOUNT",
        status="PROPOSED",
        suggested_action="MANUAL_REVIEW",
    )
    session.add(cluster)
    session.flush()

    for r in [rec_a, rec_b, rec_c]:
        session.add(
            CandidateClusterMember(
                candidate_cluster_id=cluster.id,
                source_record_id=r.id,
                membership_role="MEMBER",
                status="ACTIVE",
            )
        )

    # Create edge (rec_a, rec_c) with severe TAX_ID conflict evidence
    l_ac, r_ac = sorted([rec_a.id, rec_c.id])
    pair_ac = CandidatePair(
        matching_run_id=run.id,
        left_source_record_id=l_ac,
        right_source_record_id=r_ac,
        entity_type="ACCOUNT",
        total_score=52.0,
        decision_tier="REVIEW_REQUIRED",
        proposed_category="CONFLICTING",
        same_entity_blocked=True,
    )
    session.add(pair_ac)
    session.flush()

    conflict_ev = CandidatePairEvidence(
        candidate_pair_id=pair_ac.id,
        rule_name="EXACT_TAX_ID_CONFLICT",
        field_name="TAX_ID",
        left_raw_value="0300000111",
        right_raw_value="0300000222",
        left_normalized_value="0300000111",
        right_normalized_value="0300000222",
        similarity_score=0.0,
        evidence_direction="NEGATIVE",
        evidence_weight=1.0,
        method="exact",
        blocks_same_entity=True,
        sufficient_alone=False,
        explanation="Hai ma so thue xung dot cung vai tro.",
        explanation_source="rule_template",
        policy_version="rules-0.1",
    )
    session.add(conflict_ev)
    session.commit()

    # Create ReviewTask for pair_ac & test BR-01 prevents DUPLICATE proposal
    queue_svc = ReviewQueueService()
    task_ac = queue_svc.create_task_for_pair(session, pair_ac.id)
    session.commit()

    prop_svc = ProposalService()
    with pytest.raises(RuntimeError, match="Negative TAX_ID conflict detected"):
        prop_svc.submit_proposal(
            session=session,
            request=ProposalSubmissionRequest(
                task_id=str(task_ac.id),
                decision_type=ProposalDecisionType.DUPLICATE,
                decision_rationale="Attempt duplicate despite tax conflict",
                evidence_snapshot={"rule_version": "rules-0.1"},
            ),
            proposer_user_id=str(steward.id),
            actor_username=steward.username,
        )


def test_w06_04_review_persistence_across_app_restart_and_immutability(migrated_db):
    """BLK-02 & W06 B: Persist proposal + approval decision to DB, restart engine, re-query & verify immutability."""
    db_path, _, session = migrated_db
    steward, approver, _ = _seed_steward_and_approver(session)

    sys_a = SourceSystem(source_code="PERSIST_A", source_name="CRM A", system_type="CRM", entity_type="ACCOUNT")
    sys_b = SourceSystem(source_code="PERSIST_B", source_name="CRM B", system_type="CRM", entity_type="ACCOUNT")
    session.add_all([sys_a, sys_b])
    session.flush()

    batch_a = ImportBatch(
        source_system_id=sys_a.id,
        batch_code="PERSIST-BA",
        batch_type="FULL",
        file_name="pa.csv",
        file_checksum="chk-pa",
        file_size_bytes=256,
        total_rows_received=1,
        total_rows_valid=1,
        total_rows_quarantined=0,
        total_rows_rejected=0,
        status="COMPLETED",
    )
    batch_b = ImportBatch(
        source_system_id=sys_b.id,
        batch_code="PERSIST-BB",
        batch_type="FULL",
        file_name="pb.csv",
        file_checksum="chk-pb",
        file_size_bytes=256,
        total_rows_received=1,
        total_rows_valid=1,
        total_rows_quarantined=0,
        total_rows_rejected=0,
        status="COMPLETED",
    )
    session.add_all([batch_a, batch_b])
    session.flush()

    raw_a = {"legal_name": "Cong ty TNHH Nhua Tan Phu", "tax_id": "0301234567"}
    raw_b = {"legal_name": "Cong ty TNHH Nhua Tan Phu", "tax_id": "0301234567"}
    rec_a = SourceRecord(
        source_system_id=sys_a.id,
        entity_type="ACCOUNT",
        source_key="P-A1",
        import_batch_id=batch_a.id,
        record_payload=raw_a,
        status="VALID",
    )
    rec_b = SourceRecord(
        source_system_id=sys_b.id,
        entity_type="ACCOUNT",
        source_key="P-B1",
        import_batch_id=batch_b.id,
        record_payload=raw_b,
        status="VALID",
    )
    session.add_all([rec_a, rec_b])
    session.flush()

    run = MatchingRun(run_code="PERSIST-RUN", entity_pool="ACCOUNT", status="COMPLETED", total_candidates=1)
    session.add(run)
    session.flush()

    l_id, r_id = sorted([rec_a.id, rec_b.id])
    pair = CandidatePair(
        matching_run_id=run.id,
        left_source_record_id=l_id,
        right_source_record_id=r_id,
        entity_type="ACCOUNT",
        total_score=96.0,
        decision_tier="HIGH_CONFIDENCE",
        proposed_category="DUPLICATE",
    )
    session.add(pair)
    session.flush()

    queue_svc = ReviewQueueService()
    task = queue_svc.create_task_for_pair(session, pair.id)
    session.commit()

    # 1. Steward submits proposal
    prop_svc = ProposalService()
    prop_view = prop_svc.submit_proposal(
        session=session,
        request=ProposalSubmissionRequest(
            task_id=str(task.id),
            decision_type=ProposalDecisionType.DUPLICATE,
            decision_rationale="Trung ma so thue 0301234567 va ten phap ly.",
            evidence_snapshot={"rule_version": "rules-0.1", "normalization_version": "norm-0.1"},
        ),
        proposer_user_id=str(steward.id),
        actor_username=steward.username,
    )
    assert prop_view.proposal_id is not None
    session.refresh(task)
    assert task.status == "IN_PROGRESS"

    # 2. Approver adjudicates
    app_svc = ApprovalService()
    adj_res = app_svc.adjudicate_task(
        session=session,
        request=AdjudicationRequest(
            task_id=str(task.id),
            action=AdjudicationAction.APPROVE,
            adjudication_notes="Da doi chieu doc lap va xac nhan hop le.",
        ),
        approver_user_id=str(approver.id),
        actor_username=approver.username,
    )
    assert adj_res.decision_id is not None
    session.refresh(task)
    assert task.status == "RESOLVED"
    task_id_saved = task.id
    decision_id_saved = uuid.UUID(adj_res.decision_id)
    steward_id_saved = steward.id
    approver_id_saved = approver.id
    rec_a_id_saved = rec_a.id
    rec_b_id_saved = rec_b.id

    # 3. SIMULATE APP RESTART: Close session, dispose engine, open brand-new engine + session
    session.close()
    restarted_engine = _build_sqlite_engine(db_path)
    RestartedSession = sessionmaker(autocommit=False, autoflush=False, bind=restarted_engine)
    fresh_session = RestartedSession()

    try:
        reloaded_task = fresh_session.query(ReviewTask).filter_by(id=task_id_saved).first()
        reloaded_decision = fresh_session.query(ReviewDecision).filter_by(id=decision_id_saved).first()
        reloaded_audits = (
            fresh_session.query(AuditEvent)
            .filter(AuditEvent.target_entity_id.in_([str(task_id_saved), str(decision_id_saved)]))
            .order_by(AuditEvent.created_at.asc())
            .all()
        )

        assert reloaded_task is not None and reloaded_task.status == "RESOLVED"
        assert reloaded_decision is not None
        assert reloaded_decision.proposed_by == steward_id_saved
        assert reloaded_decision.approved_by == approver_id_saved
        assert reloaded_decision.decision_rationale == "Trung ma so thue 0301234567 va ten phap ly."
        assert reloaded_decision.adjudication_notes == "Da doi chieu doc lap va xac nhan hop le."
        assert reloaded_decision.status == "APPROVED"

        # Audit trail contains both PROPOSE and APPROVE events
        actions = [a.action for a in reloaded_audits]
        assert "PROPOSE" in actions
        assert "APPROVE" in actions

        # Source records remain untouched
        fresh_rec_a = fresh_session.query(SourceRecord).filter_by(id=rec_a_id_saved).first()
        fresh_rec_b = fresh_session.query(SourceRecord).filter_by(id=rec_b_id_saved).first()
        assert fresh_rec_a.record_payload == raw_a
        assert fresh_rec_b.record_payload == raw_b

        # W07 readiness: Zero premature canonical activation during W06 Review
        assert fresh_session.query(CanonicalEntity).count() == 0
        assert fresh_session.query(CanonicalMembership).count() == 0

        # SQL Immutability Triggers block mutation on raw payload and review_decisions
        with pytest.raises(IntegrityError):
            fresh_session.execute(text("UPDATE source_records SET record_payload = '{\"hack\": true}'"))
        fresh_session.rollback()

        with pytest.raises(IntegrityError):
            fresh_session.execute(text("UPDATE review_decisions SET status = 'REJECTED'"))
        fresh_session.rollback()
    finally:
        fresh_session.close()
        restarted_engine.dispose()


def test_w06_05_constraints_and_concurrent_adjudication(migrated_db):
    """W06 B: Verify chk_no_self_approval, chk_approved_requires_approver, and concurrent adjudication block."""
    _, _, session = migrated_db
    steward, approver1, approver2 = _seed_steward_and_approver(session)

    sys_a = SourceSystem(source_code="CONC_A", source_name="CRM A", system_type="CRM", entity_type="ACCOUNT")
    session.add(sys_a)
    session.flush()

    batch = ImportBatch(
        source_system_id=sys_a.id,
        batch_code="CONC-B",
        batch_type="FULL",
        file_name="conc.csv",
        file_checksum="chk-conc",
        file_size_bytes=256,
        total_rows_received=2,
        total_rows_valid=2,
        total_rows_quarantined=0,
        total_rows_rejected=0,
        status="COMPLETED",
    )
    session.add(batch)
    session.flush()

    rec1 = SourceRecord(source_system_id=sys_a.id, entity_type="ACCOUNT", source_key="C-1", import_batch_id=batch.id, record_payload={"name": "C1"}, status="VALID")
    rec2 = SourceRecord(source_system_id=sys_a.id, entity_type="ACCOUNT", source_key="C-2", import_batch_id=batch.id, record_payload={"name": "C2"}, status="VALID")
    session.add_all([rec1, rec2])
    session.flush()

    run = MatchingRun(run_code="CONC-RUN", entity_pool="ACCOUNT", status="COMPLETED", total_candidates=1)
    session.add(run)
    session.flush()

    l_id, r_id = sorted([rec1.id, rec2.id])
    pair = CandidatePair(matching_run_id=run.id, left_source_record_id=l_id, right_source_record_id=r_id, entity_type="ACCOUNT", total_score=88.0, decision_tier="REVIEW_REQUIRED", proposed_category="DUPLICATE")
    session.add(pair)
    session.flush()

    task = ReviewQueueService().create_task_for_pair(session, pair.id)
    session.commit()

    # 1. Self-approval must be blocked at DB constraint level
    self_dec = ReviewDecision(
        review_task_id=task.id,
        decision_type="DUPLICATE",
        proposed_by=steward.id,
        approved_by=steward.id,
        status="APPROVED",
        decision_rationale="Self approve attempt",
    )
    session.add(self_dec)
    with pytest.raises(IntegrityError):
        session.flush()
    session.rollback()

    # 2. APPROVED without approved_by must be blocked by chk_approved_requires_approver
    no_approver_dec = ReviewDecision(
        review_task_id=task.id,
        decision_type="DUPLICATE",
        proposed_by=steward.id,
        approved_by=None,
        approved_at=None,
        status="APPROVED",
        decision_rationale="Missing approver",
    )
    session.add(no_approver_dec)
    with pytest.raises(IntegrityError):
        session.flush()
    session.rollback()

    # 3. Concurrent adjudication race condition: Approver 1 succeeds, Approver 2 is blocked
    ProposalService().submit_proposal(
        session=session,
        request=ProposalSubmissionRequest(
            task_id=str(task.id),
            decision_type=ProposalDecisionType.DUPLICATE,
            decision_rationale="Valid duplicate",
        ),
        proposer_user_id=str(steward.id),
        actor_username=steward.username,
    )
    app_svc = ApprovalService()
    req = AdjudicationRequest(
        task_id=str(task.id),
        action=AdjudicationAction.APPROVE,
        adjudication_notes="Approved by Approver 1",
    )
    app_svc.adjudicate_task(session, req, approver_user_id=str(approver1.id), actor_username=approver1.username)

    with pytest.raises(RuntimeError, match="Concurrent modification conflict"):
        app_svc.adjudicate_task(session, req, approver_user_id=str(approver2.id), actor_username=approver2.username)


def test_w06_06_rfp_walkthrough_principles_completeness(migrated_db):
    """Verify the six W06 persistence areas added in 0012."""
    _, _, session = migrated_db
    steward, approver, _ = _seed_steward_and_approver(session)

    sys_a = SourceSystem(source_code="RFP_A", source_name="CRM A", system_type="CRM", entity_type="ACCOUNT")
    session.add(sys_a)
    session.flush()

    batch = ImportBatch(
        source_system_id=sys_a.id,
        batch_code="RFP-BATCH-01",
        batch_type="FULL",
        file_name="rfp.csv",
        file_checksum="chk-rfp-01",
        file_size_bytes=512,
        total_rows_received=2,
        total_rows_valid=2,
        total_rows_quarantined=0,
        total_rows_rejected=0,
        status="COMPLETED",
    )
    session.add(batch)
    session.flush()

    rec1 = SourceRecord(
        source_system_id=sys_a.id,
        entity_type="ACCOUNT",
        source_key="RFP-01",
        import_batch_id=batch.id,
        record_payload={"legal_name": "Cong ty A", "tax_id": "0312345678"},
        status="VALID",
    )
    rec2 = SourceRecord(
        source_system_id=sys_a.id,
        entity_type="ACCOUNT",
        source_key="RFP-02",
        import_batch_id=batch.id,
        record_payload={"legal_name": "Cong ty A - CN", "tax_id": "0312345678-001"},
        status="VALID",
    )
    session.add_all([rec1, rec2])
    session.flush()

    ver1 = SourceRecordVersion(
        source_record_id=rec1.id,
        version_number=1,
        import_batch_id=batch.id,
        row_anchor_hash="anchor-rfp-v1",
        raw_payload=rec1.record_payload,
        checksum="hash-rfp-v1",
    )
    ver2 = SourceRecordVersion(
        source_record_id=rec2.id,
        version_number=1,
        import_batch_id=batch.id,
        row_anchor_hash="anchor-rfp-v2",
        raw_payload=rec2.record_payload,
        checksum="hash-rfp-v2",
    )
    session.add_all([ver1, ver2])
    session.flush()

    run = MatchingRun(run_code="RFP-RUN-01", entity_pool="ACCOUNT", status="COMPLETED", total_candidates=1)
    session.add(run)
    session.flush()

    # 1. candidate_pairs stores left/right source_record_version_id (Annex C)
    if rec1.id < rec2.id:
        l_rec, r_rec, l_ver, r_ver = rec1, rec2, ver1, ver2
    else:
        l_rec, r_rec, l_ver, r_ver = rec2, rec1, ver2, ver1

    pair = CandidatePair(
        matching_run_id=run.id,
        left_source_record_id=l_rec.id,
        right_source_record_id=r_rec.id,
        left_source_record_version_id=l_ver.id,
        right_source_record_version_id=r_ver.id,
        entity_type="ACCOUNT",
        total_score=74.5,
        decision_tier="REVIEW_REQUIRED",
        proposed_category="RELATED_DIFFERENT",
    )
    session.add(pair)
    session.flush()
    assert pair.left_source_record_version_id == l_ver.id
    assert pair.right_source_record_version_id == r_ver.id

    # 2. review_tasks & review_decisions accept DEFERRED (HTML Step 3, RFP REV 01)
    task = ReviewTask(
        task_code="TASK-DEFER-01",
        candidate_pair_id=pair.id,
        task_type="PAIR_REVIEW",
        priority="MEDIUM",
        status="DEFERRED",
    )
    session.add(task)
    session.flush()

    dec = ReviewDecision(
        review_task_id=task.id,
        decision_type="DEFERRED",
        decision_rationale="Can them chung tu xac minh chi nhanh.",
        proposed_by=steward.id,
        status="DEFERRED",
    )
    session.add(dec)
    session.flush()
    assert task.status == "DEFERRED"
    assert dec.status == "DEFERRED"

    # 3. entity_relationships accepts HELD and SUPERSEDED (HTML Step 5, RFP REV 06)
    rel_held = EntityRelationship(
        from_source_record_id=rec1.id,
        to_source_record_id=rec2.id,
        affiliation_id="AFF-HOLD-01",
        relationship_type="PARENT_BRANCH",
        valid_from=datetime.now(timezone.utc),
        status="HELD",
        review_decision_id=dec.id,
    )
    rel_sup = EntityRelationship(
        from_source_record_id=rec1.id,
        to_source_record_id=rec2.id,
        affiliation_id="AFF-SUP-01",
        relationship_type="PARENT_BRANCH",
        valid_from=datetime.now(timezone.utc),
        status="SUPERSEDED",
        review_decision_id=dec.id,
    )
    session.add_all([rel_held, rel_sup])
    session.flush()
    assert rel_held.status == "HELD"
    assert rel_sup.status == "SUPERSEDED"

    # 4. canonical_memberships stores source_record_version_id (Annex C, RFP REV 06)
    # 5. canonical_fields stores precedence_rule, review_decision_id, competing_values (RFP REV 04)
    ce = CanonicalEntity(
        canonical_code="CAN-RFP-01",
        entity_type="ACCOUNT",
        status="ACTIVE",
        created_by=approver.id,
    )
    session.add(ce)
    session.flush()

    cm = CanonicalMembership(
        canonical_entity_id=ce.id,
        source_record_id=rec1.id,
        source_record_version_id=ver1.id,
        entity_type="ACCOUNT",
        valid_from=datetime.now(timezone.utc),
        status="USABLE",
        review_decision_id=dec.id,
    )
    cf = CanonicalField(
        canonical_entity_id=ce.id,
        field_name="legal_name",
        field_value="Cong ty A",
        precedence_rule="MOST_TRUSTED_SOURCE_CRM_A",
        review_decision_id=dec.id,
        competing_values=[
            {"source_record_id": str(rec1.id), "value": "Cong ty A"},
            {"source_record_id": str(rec2.id), "value": "Cong ty A - CN"},
        ],
        valid_from=datetime.now(timezone.utc),
        is_current=True,
    )
    session.add_all([cm, cf])
    session.flush()
    assert cm.source_record_version_id == ver1.id
    assert cf.precedence_rule == "MOST_TRUSTED_SOURCE_CRM_A"
    assert cf.review_decision_id == dec.id
    assert len(cf.competing_values) == 2

    # 6. export_jobs accepts SUPERSEDED & stores permitted_audience, extraction_at, unresolved_count, superseded_by_job_id
    job_v2 = ExportJob(
        job_code="EXP-RFP-V2",
        export_type="CANONICAL_CROSSWALK",
        permitted_audience="CRM_OPERATIONS",
        extraction_at=datetime.now(timezone.utc),
        unresolved_count=0,
        status="COMPLETED",
        requested_by=approver.id,
    )
    session.add(job_v2)
    session.flush()

    job_v1 = ExportJob(
        job_code="EXP-RFP-V1",
        export_type="CANONICAL_CROSSWALK",
        permitted_audience="CRM_OPERATIONS",
        extraction_at=datetime.now(timezone.utc),
        unresolved_count=2,
        status="SUPERSEDED",
        superseded_by_job_id=job_v2.id,
        requested_by=approver.id,
    )
    session.add(job_v1)
    session.commit()

    assert job_v1.status == "SUPERSEDED"
    assert job_v1.superseded_by_job_id == job_v2.id
    assert job_v1.unresolved_count == 2
    assert job_v1.permitted_audience == "CRM_OPERATIONS"


def test_w06_07_backend_services_persist_0012_fields_to_db(migrated_db, tmp_path):
    """Verify the six backend services persist migration 0012 fields and states."""
    from backend.canonical.contact_account_resolver import ContactAccountResolver
    from backend.canonical.export_service import CanonicalExportService
    from backend.canonical.matching_pipeline_service import build_source_record_input

    _, _, session = migrated_db
    steward, approver, _ = _seed_steward_and_approver(session)

    sys_a = SourceSystem(source_code="SVC_CRM_A", source_name="CRM A", system_type="CRM", entity_type="ACCOUNT")
    sys_b = SourceSystem(source_code="SVC_CRM_B", source_name="CRM B", system_type="CRM", entity_type="ACCOUNT")
    session.add_all([sys_a, sys_b])
    session.flush()

    batch_a = ImportBatch(
        source_system_id=sys_a.id,
        batch_code="SVC-BA",
        batch_type="FULL",
        file_name="a.csv",
        file_checksum="chk-svc-a",
        file_size_bytes=256,
        total_rows_received=1,
        total_rows_valid=1,
        total_rows_quarantined=0,
        total_rows_rejected=0,
        status="COMPLETED",
    )
    batch_b = ImportBatch(
        source_system_id=sys_b.id,
        batch_code="SVC-BB",
        batch_type="FULL",
        file_name="b.csv",
        file_checksum="chk-svc-b",
        file_size_bytes=256,
        total_rows_received=1,
        total_rows_valid=1,
        total_rows_quarantined=0,
        total_rows_rejected=0,
        status="COMPLETED",
    )
    session.add_all([batch_a, batch_b])
    session.flush()

    rec_a = SourceRecord(
        source_system_id=sys_a.id,
        entity_type="ACCOUNT",
        source_key="SVC-A1",
        import_batch_id=batch_a.id,
        record_payload={"legal_name": "Cong ty TNHH Song Nhat", "tax_code": "0312345678", "phone": "02838881111"},
        status="ACTIVE",
    )
    rec_b = SourceRecord(
        source_system_id=sys_b.id,
        entity_type="ACCOUNT",
        source_key="SVC-B1",
        import_batch_id=batch_b.id,
        record_payload={"legal_name": "Cty Song Nhat VN", "tax_code": "0312345678", "phone": "02838882222"},
        status="ACTIVE",
    )
    session.add_all([rec_a, rec_b])
    session.flush()

    ver_a = SourceRecordVersion(
        source_record_id=rec_a.id,
        version_number=1,
        import_batch_id=batch_a.id,
        row_anchor_hash="svc-anchor-a",
        raw_payload=rec_a.record_payload,
        checksum="svc-chk-a",
        is_current=True,
    )
    ver_b = SourceRecordVersion(
        source_record_id=rec_b.id,
        version_number=1,
        import_batch_id=batch_b.id,
        row_anchor_hash="svc-anchor-b",
        raw_payload=rec_b.record_payload,
        checksum="svc-chk-b",
        is_current=True,
    )
    session.add_all([ver_a, ver_b])
    session.commit()

    # 1. MatchingRunService persists left/right source_record_version_id
    match_svc = MatchingRunService()
    run = match_svc.create_matching_run(session, run_code="SVC-RUN-01", entity_pool="ACCOUNT")
    if rec_a.id < rec_b.id:
        l_rec, r_rec, l_ver, r_ver = rec_a, rec_b, ver_a, ver_b
    else:
        l_rec, r_rec, l_ver, r_ver = rec_b, rec_a, ver_b, ver_a

    cand = BlockingCandidatePair(
        left_source_record_id=str(l_rec.id),
        right_source_record_id=str(r_rec.id),
        entity_type="ACCOUNT",
        blocking_paths=[
            BlockingPath(
                strategy=BlockingStrategy.TAX_ID,
                blocking_key_name="TAX_EXACT",
                blocking_value="0312345678",
            )
        ],
    )
    system_codes = {sys_a.id: sys_a.source_code, sys_b.id: sys_b.source_code}
    left = build_source_record_input(l_rec, system_codes[l_rec.source_system_id], l_ver)
    right = build_source_record_input(r_rec, system_codes[r_rec.source_system_id], r_ver)
    score = SimilarityScorer().score_candidate_pair(left, right)
    evidence = EvidenceBuilder().build_evidence(uuid.uuid4(), left, right, score)
    match_svc.persist_candidates_and_evidence(session, run.id, [cand], [evidence])

    persisted_pair = session.query(CandidatePair).filter_by(matching_run_id=run.id).first()
    assert persisted_pair is not None
    assert persisted_pair.left_source_record_version_id == l_ver.id
    assert persisted_pair.right_source_record_version_id == r_ver.id

    # 2. ApprovalService persists DEFERRED task state and the server snapshot in audit.
    queue_svc = ReviewQueueService()
    defer_task = queue_svc.create_task_for_pair(session, persisted_pair.id)
    session.commit()

    ProposalService().submit_proposal(
        session=session,
        request=ProposalSubmissionRequest(
            task_id=str(defer_task.id),
            decision_type=ProposalDecisionType.DUPLICATE,
            decision_rationale="Can them chung tu xac nhan.",
            evidence_snapshot={"rule_version": "rules-0.1", "tax_match": True},
        ),
        proposer_user_id=str(steward.id),
        actor_username=steward.username,
    )
    defer_res = ApprovalService().adjudicate_task(
        session=session,
        request=AdjudicationRequest(
            task_id=str(defer_task.id),
            action=AdjudicationAction.DEFER,
            adjudication_notes="Tam hoan cho them giay phep kinh doanh.",
        ),
        approver_user_id=str(approver.id),
        actor_username=approver.username,
    )
    assert defer_res.status == "DEFERRED"
    session.refresh(defer_task)
    assert defer_task.status == "DEFERRED"
    assert defer_res.decision_id is None
    assert session.query(ReviewDecision).filter_by(review_task_id=defer_task.id).count() == 0
    defer_audit = session.query(AuditEvent).filter_by(
        event_type="REVIEW_DEFERRED", target_entity_id=str(defer_task.id),
    ).one()
    assert defer_audit.actor_id == approver.id
    assert defer_audit.details_payload["reviewed_snapshot"]["versions"] == {
        str(l_rec.id): str(l_ver.id), str(r_rec.id): str(r_ver.id),
    }
    proposal_audit = session.query(AuditEvent).filter_by(
        event_type="PROPOSAL_SUBMITTED", target_entity_id=str(defer_task.id),
    ).one()
    evidence_snapshot = proposal_audit.details_payload["evidence_snapshot"]
    assert evidence_snapshot["candidate_pair_id"] == str(persisted_pair.id)
    assert evidence_snapshot["snapshot_fingerprint"]
    assert "tax_match" not in evidence_snapshot

    # 3 & 4. CanonicalActivationService persists source_record_version_id; GoldenRecordService persists precedence_rule & competing_values
    app_task = ReviewTask(
        task_code="TSK-SVC-APPROVE-01",
        candidate_pair_id=persisted_pair.id,
        task_type="PAIR_REVIEW",
        priority="HIGH",
        status="OPEN",
    )
    session.add(app_task)
    session.commit()
    ProposalService().submit_proposal(
        session=session,
        request=ProposalSubmissionRequest(
            task_id=str(app_task.id),
            decision_type=ProposalDecisionType.DUPLICATE,
            decision_rationale="Da bo sung GPKD, xac nhan trung.",
            evidence_snapshot={"rule_version": "rules-0.1"},
        ),
        proposer_user_id=str(steward.id),
        actor_username=steward.username,
    )
    app_res = ApprovalService().adjudicate_task(
        session=session,
        request=AdjudicationRequest(
            task_id=str(app_task.id),
            action=AdjudicationAction.APPROVE,
            adjudication_notes="Hop le.",
        ),
        approver_user_id=str(approver.id),
        actor_username=approver.username,
    )

    act_results = CanonicalActivationService().activate_from_decision(session, app_res.decision_id)
    session.commit()
    assert len(act_results) == 1
    canon_id = uuid.UUID(act_results[0].canonical_entity_id)

    memberships = session.query(CanonicalMembership).filter_by(canonical_entity_id=canon_id).all()
    assert len(memberships) == 2
    assert {m.source_record_version_id for m in memberships} == {ver_a.id, ver_b.id}

    GoldenRecordService().consolidate_entity(session, canon_id)
    session.commit()
    legal_field = session.query(CanonicalField).filter_by(canonical_entity_id=canon_id, field_name="legal_name", is_current=True).first()
    assert legal_field is not None
    assert legal_field.precedence_rule == "SOURCE_PRIORITY"
    assert legal_field.review_decision_id == uuid.UUID(app_res.decision_id)
    assert isinstance(legal_field.competing_values, list) and len(legal_field.competing_values) == 2

    # 5. The resolver persists HELD without replacing the historical ACTIVE edge.
    contact_ce = CanonicalEntity(canonical_code="CAN-CON-SVC01", entity_type="CONTACT", status="ACTIVE", created_by=approver.id)
    acc2_ce = CanonicalEntity(canonical_code="CAN-ACC-SVC02", entity_type="ACCOUNT", status="ACTIVE", created_by=approver.id)
    session.add_all([contact_ce, acc2_ce])
    session.flush()

    intake = IntakeService().ingest_csv_file(
        session, b"source_key,entity_type,full_name\nSVC-REL,CONTACT,Synthetic Person\n",
        "CRM_C", entity_type="CONTACT",
    )
    contact_source_id = uuid.UUID(intake.row_results[0].source_record_id)
    t1 = datetime(2026, 12, 1, 10, 0, 0, tzinfo=timezone.utc)
    t2 = datetime(2026, 12, 1, 11, 0, 0, tzinfo=timezone.utc)
    active = EntityRelationship(
        from_canonical_id=contact_ce.id, to_canonical_id=canon_id, from_source_record_id=contact_source_id,
        relationship_type="PERSON_WORKS_FOR_COMPANY", valid_from=t1, status="ACTIVE",
    )
    session.add(active)
    session.flush()
    ContactAccountResolver()._persist_held_relationship(
        session, contact_ce.id, acc2_ce.id, "PERSON_WORKS_FOR_COMPANY", t2, contact_source_id, "system_contact_resolver",
    )
    session.commit()

    rels = session.query(EntityRelationship).filter_by(from_canonical_id=contact_ce.id).all()
    assert {r.status for r in rels} == {"ACTIVE", "HELD"}
    assert active.valid_from == t1 and active.valid_to is None

    # 6. Unverified export is rejected and historical export metadata is preserved.
    job1 = ExportJob(
        job_code="SVC-EXPORT-HISTORY", export_type="OFFICIAL_P2_5_DELIVERABLES", status="COMPLETED",
        requested_by=approver.id, permitted_audience="CRM_OPS_TEAM", extraction_at=t1, unresolved_count=2,
    )
    session.add(job1)
    session.commit()
    exp_svc = CanonicalExportService(export_dir=tmp_path / "exports")
    with pytest.raises(PermissionError, match="scope, permitted audience, and lineage"):
        exp_svc.execute_complete_export(session, resolution_results=[], permitted_audience="CRM_OPS_TEAM")
    session.refresh(job1)
    assert session.query(ExportJob).count() == 1
    assert job1.status == "COMPLETED" and job1.superseded_by_job_id is None
    assert job1.permitted_audience == "CRM_OPS_TEAM" and job1.extraction_at == t1 and job1.unresolved_count == 2
    assert not exp_svc.export_dir.exists()


def _snapshot_intake(session, source, name, *, key="shared", phone="02838881111", tax_code="0312345678"):
    """Write through the CSV intake path and return the actual current version."""
    content = (
        "source_key,source_system,entity_type,legal_name,tax_code,phone,email,address\n"
        f"{key},{source},ACCOUNT,{name},{tax_code},{phone},crm@example.com,Main Street\n"
    ).encode()
    result = IntakeService().ingest_csv_file(session, content, source)
    assert result.total_rows_valid == 1
    record_id = uuid.UUID(result.row_results[0].source_record_id)
    version = session.query(SourceRecordVersion).filter_by(source_record_id=record_id, is_current=True).one()
    return record_id, version.id


def _snapshot_inputs(session):
    return sorted(
        CanonicalMatchingPipelineService()._fetch_records_for_systems(
            session, ["CRM_A", "CRM_B", "SNAP_C"], "ACCOUNT",
        ), key=lambda item: item.source_record_id,
    )


def _snapshot_version_map(inputs):
    return {uuid.UUID(item.source_record_id): uuid.UUID(str(item.version_id)) for item in inputs}


def _pair_version_map(pair):
    return {pair.left_source_record_id: pair.left_source_record_version_id,
            pair.right_source_record_id: pair.right_source_record_version_id}


def _snapshot_package(left, right, normalization="normalized-v1"):
    candidate = BlockingCandidatePair(
        left_source_record_id=left.source_record_id, right_source_record_id=right.source_record_id,
        entity_type="ACCOUNT",
        blocking_paths=[BlockingPath(strategy=BlockingStrategy.TAX_ID,
                                     blocking_key_name="TAX_EXACT", blocking_value="0312345678")],
    )
    scorer = SimilarityScorer()
    score = scorer.score_candidate_pair(left, right)
    evidence = EvidenceBuilder(
        normalization_policy_version=normalization, scoring_policy_version=scorer.policy.version,
    ).build_evidence(uuid.uuid4(), left, right, score)
    return candidate, evidence


def _snapshot_persist(session, left, right, *, run=None, normalization="normalized-v1"):
    service = MatchingRunService()
    if run is None:
        run = service.create_matching_run(session, f"SNAP-{uuid.uuid4().hex}", "ACCOUNT")
    candidate, evidence = _snapshot_package(left, right, normalization)
    service.persist_candidates_and_evidence(session, run.id, [candidate], [evidence])
    return session.query(CandidatePair).filter_by(
        matching_run_id=run.id,
        left_source_record_id=uuid.UUID(min(left.source_record_id, right.source_record_id)),
        right_source_record_id=uuid.UUID(max(left.source_record_id, right.source_record_id)),
    ).one()


def _snapshot_match(session, inputs, *, before_persist=None, request=None):
    class HookedPersistence(MatchingRunService):
        def persist_candidates_and_evidence(self, session, matching_run_id, candidates, evidence_packages, **kwargs):
            assert candidates and evidence_packages and evidence_packages[0].evidence_items
            before_persist(evidence_packages)
            return super().persist_candidates_and_evidence(
                session, matching_run_id, candidates, evidence_packages, **kwargs,
            )

    service = HookedPersistence() if before_persist else MatchingRunService()
    result = MatchingEngine(service=service).execute_matching_run(
        request or MatchingRunRequest(run_code=f"SNAP-{uuid.uuid4().hex}"),
        records=inputs, session=session,
    )
    assert result.status == "COMPLETED", result.error_message
    return session.query(CandidatePair).filter_by(matching_run_id=uuid.UUID(result.matching_run_id)).one()


@pytest.fixture
def snapshot_db(migrated_db):
    _, _, session = migrated_db
    _snapshot_intake(session, "CRM_A", "Acme Alpha")
    _snapshot_intake(session, "CRM_B", "Acme Beta")
    return session


def test_match_snap_01(snapshot_db):
    inputs = _snapshot_inputs(snapshot_db)
    pair = _snapshot_match(snapshot_db, inputs)
    assert _pair_version_map(pair) == _snapshot_version_map(inputs)
    assert pair.total_score is not None


def test_match_snap_02(snapshot_db):
    inputs = _snapshot_inputs(snapshot_db)
    old = _snapshot_version_map(inputs)

    def advance_after_scoring(packages):
        assert packages[0].left_source_record_version_id in old.values()
        with sessionmaker(bind=snapshot_db.bind)() as writer:
            record, version = _snapshot_intake(writer, "CRM_A", "Acme V2 before persist")
            assert old[record] != version

    pair = _snapshot_match(snapshot_db, inputs, before_persist=advance_after_scoring)
    assert _pair_version_map(pair) == old
    assert _snapshot_version_map(_snapshot_inputs(snapshot_db)) != old


def test_match_snap_03(snapshot_db):
    left, right = _snapshot_inputs(snapshot_db)
    _, reversed_package = _snapshot_package(right, left)
    pair = _snapshot_persist(snapshot_db, right, left)
    assert _pair_version_map(pair) == _snapshot_version_map([left, right])
    rows = snapshot_db.query(CandidatePairEvidence).filter_by(candidate_pair_id=pair.id).all()
    original = {(row.rule_name, row.field_name): row for row in reversed_package.evidence_items}
    assert any(item.left_raw_value != item.right_raw_value for item in original.values())
    for row in rows:
        item = original[(row.rule_name, row.field_name)]
        assert (row.left_raw_value, row.right_raw_value) == (item.right_raw_value, item.left_raw_value)
        assert (row.left_normalized_value, row.right_normalized_value) == (
            item.right_normalized_value, item.left_normalized_value,
        )
        assert row.provenance == f"left={left.version_id}:right={right.version_id}:norm_ver=normalized-v1"


@pytest.mark.parametrize("missing", [False, True], ids=["MATCH-SNAP-04", "MATCH-SNAP-05"])
def test_match_snap_reject_invalid_version(snapshot_db, missing):
    left, right = _snapshot_inputs(snapshot_db)
    corrupt = left.model_copy(update={"version_id": uuid.uuid4() if missing else right.version_id})
    with pytest.raises(ValueError, match="does not exist or belongs to another record"):
        _snapshot_persist(snapshot_db, corrupt, right)
    assert snapshot_db.query(CandidatePair).count() == 0
    assert snapshot_db.query(CandidatePairEvidence).count() == 0


def test_match_snap_06(snapshot_db):
    left, right = _snapshot_inputs(snapshot_db)
    pair = _snapshot_persist(snapshot_db, left.model_copy(update={"version_id": None}), right)
    assert pair.left_source_record_version_id is None
    assert str(pair.right_source_record_version_id) == str(right.version_id)
    assert any(event.details_payload.get("candidates_missing_snapshot_lineage") == 1
               for event in snapshot_db.query(AuditEvent))


def test_match_snap_07(snapshot_db):
    inputs = _snapshot_inputs(snapshot_db)
    assert inputs[0].source_key == inputs[1].source_key == "shared"
    assert inputs[0].source_system_code != inputs[1].source_system_code
    pair = _snapshot_match(snapshot_db, inputs)
    assert _pair_version_map(pair) == _snapshot_version_map(inputs)
    assert pair.left_source_record_id != pair.right_source_record_id


def test_match_snap_08(snapshot_db):
    normalization = "normalization-" + "x" * 110
    policy = SimilarityScorer().policy.model_copy(update={"version": "scoring-custom"})
    pair = _snapshot_match(snapshot_db, _snapshot_inputs(snapshot_db), request=MatchingRunRequest(
        normalization_policy_version=normalization,
        scoring_policy_version="separate-request-label", scoring_policy=policy,
    ))
    items = snapshot_db.query(CandidatePairEvidence).filter_by(candidate_pair_id=pair.id).all()
    assert items
    for item in items:
        assert len(item.provenance) > 100
        assert item.provenance.endswith(f":norm_ver={normalization}")
        assert item.policy_version == "scoring-custom"


def test_match_snap_09(snapshot_db):
    left, right = _snapshot_inputs(snapshot_db)
    pair = _snapshot_persist(snapshot_db, left, right)
    counts = [snapshot_db.query(model).count()
              for model in (CandidatePair, CandidatePairEvidence, CandidateBlockingPath)]
    replay = _snapshot_persist(snapshot_db, right, left, run=snapshot_db.get(MatchingRun, pair.matching_run_id))
    assert replay.id == pair.id
    assert counts == [snapshot_db.query(model).count()
                      for model in (CandidatePair, CandidatePairEvidence, CandidateBlockingPath)]


def test_match_snap_10(snapshot_db, monkeypatch):
    insert = snapshot_db.bulk_insert_mappings

    def fail_evidence(model, *args, **kwargs):
        if model is CandidatePairEvidence:
            raise RuntimeError("injected matching evidence error")
        return insert(model, *args, **kwargs)

    monkeypatch.setattr(snapshot_db, "bulk_insert_mappings", fail_evidence)
    with pytest.raises(RuntimeError, match="injected matching evidence error"):
        _snapshot_persist(snapshot_db, *_snapshot_inputs(snapshot_db))
    for model in (CandidatePair, CandidatePairEvidence, CandidateBlockingPath):
        assert snapshot_db.query(model).count() == 0


def test_match_snap_11(snapshot_db):
    original = _snapshot_persist(snapshot_db, *_snapshot_inputs(snapshot_db))
    old = _pair_version_map(original)
    saved = {item.id: item.provenance for item in snapshot_db.query(CandidatePairEvidence)}
    _snapshot_intake(snapshot_db, "CRM_A", "Acme after the first run")
    run = snapshot_db.get(MatchingRun, original.matching_run_id)
    with pytest.raises(ValueError, match="different snapshot"):
        _snapshot_persist(snapshot_db, *_snapshot_inputs(snapshot_db), run=run)
    assert _pair_version_map(snapshot_db.get(CandidatePair, original.id)) == old
    assert {item.id: item.provenance for item in snapshot_db.query(CandidatePairEvidence)} == saved


@pytest.fixture
def snapshot_reviewers(snapshot_db):
    maker, checker, _ = _seed_steward_and_approver(snapshot_db)
    snapshot_db.commit()
    return maker, checker


def _snapshot_submit(session, target, maker):
    queue = ReviewQueueService()
    if isinstance(target, CandidatePair):
        task = queue.create_task_for_pair(session, target.id)
    else:
        task = queue.create_task_for_cluster(session, target.id)
    session.commit()
    ProposalService().submit_proposal(
        session, ProposalSubmissionRequest(
            task_id=str(task.id), decision_type=ProposalDecisionType.DUPLICATE,
            decision_rationale="Verified evidence from both source systems.",
            evidence_snapshot={"reviewed_snapshot": {"untrusted_client_hint": True}},
        ), str(maker.id), maker.username,
    )
    return task.id


def _snapshot_adjudicate(session, task_id, actor, action):
    result = ApprovalService().adjudicate_task(
        session, AdjudicationRequest(
            task_id=str(task_id), action=action, adjudication_notes="Reviewed.",
            rejection_reason="Evidence is insufficient to substantiate a duplicate."
            if action == AdjudicationAction.REJECT else None,
        ),
        str(actor.id), actor.username,
    )
    return uuid.UUID(result.decision_id)


def _snapshot_approve(session, target, reviewers):
    maker, checker = reviewers
    task_id = _snapshot_submit(session, target, maker)
    return _snapshot_adjudicate(session, task_id, checker, AdjudicationAction.APPROVE)


def _assert_no_activation(session):
    assert session.query(CanonicalEntity).count() == 0
    assert session.query(CanonicalMembership).count() == 0


def _seed_historical_snapshot_approval(session, target, reviewers):
    """Seed an approval from before the duplicate-proposal freshness guard."""
    maker, checker = reviewers
    queue = ReviewQueueService()
    if isinstance(target, CandidatePair):
        task = queue.create_task_for_pair(session, target.id)
    else:
        task = queue.create_task_for_cluster(session, target.id)
        target.status = "APPROVED"
    snapshot = capture_review_snapshot(session, task)
    task.status = "RESOLVED"
    now = datetime.now(timezone.utc)
    decision = ReviewDecision(
        id=uuid.uuid4(),
        review_task_id=task.id,
        decision_type="DUPLICATE",
        status="APPROVED",
        proposed_by=maker.id,
        approved_by=checker.id,
        proposed_at=now,
        approved_at=now,
        decision_rationale="Historical approval fixture.",
        is_active=False,
    )
    session.add(decision)
    details = {"reviewed_snapshot": snapshot.model_dump(mode="json")} if snapshot else {}
    ApprovalService()._record_audit(
        session=session, action="APPROVE", event_type="DECISION_APPROVED",
        target_id=str(decision.id), actor=checker.username, actor_id=checker.id, details=details,
    )
    session.commit()
    return decision.id


def _grant_approver_role(session, maker):
    approver_role = session.query(Role).filter_by(role_code="APPROVER").one()
    session.add(UserRole(user_id=maker.id, role_id=approver_role.id))
    session.commit()


def test_act_snap_01(snapshot_db, snapshot_reviewers):
    pair = _snapshot_persist(snapshot_db, *_snapshot_inputs(snapshot_db))
    decision = _snapshot_approve(snapshot_db, pair, snapshot_reviewers)
    results = CanonicalActivationService().activate_from_decision(snapshot_db, decision)
    memberships = snapshot_db.query(CanonicalMembership).all()
    assert len(results) == 1
    assert {member.source_record_id: member.source_record_version_id for member in memberships} == _pair_version_map(pair)
    assert {member.review_decision_id for member in memberships} == {decision}
    audit = snapshot_db.get(AuditEvent, uuid.UUID(results[0].audit_event_id))
    assert audit.details_payload["source_versions"] == {str(a): str(b) for a, b in _pair_version_map(pair).items()}
    decision_evidence = snapshot_db.get(ReviewDecision, decision).evidence_snapshot
    assert decision_evidence["snapshot_fingerprint"]
    assert decision_evidence["candidate_pair_id"] == str(pair.id)
    assert "reviewed_snapshot" not in decision_evidence
    assert set(approved_snapshot(snapshot_db, decision).model_dump(mode="json")) == {"target", "target_id", "versions"}


def test_act_snap_02(snapshot_db, snapshot_reviewers):
    pair = _snapshot_persist(snapshot_db, *_snapshot_inputs(snapshot_db))
    decision = _snapshot_approve(snapshot_db, pair, snapshot_reviewers)
    _snapshot_intake(snapshot_db, "CRM_A", "Changed after approval")
    with pytest.raises(ValueError, match="no longer current"):
        CanonicalActivationService().activate_from_decision(snapshot_db, decision)
    assert snapshot_db.get(ReviewDecision, decision).status == "APPROVED"
    assert snapshot_db.query(ReviewTask).count() == 1
    _assert_no_activation(snapshot_db)


def test_act_snap_approval_uses_corrected_tax_id_without_overwriting_original(snapshot_db, snapshot_reviewers):
    key = "corrected-tax"
    record_id, _ = _snapshot_intake(
        snapshot_db, "CRM_A", "Acme Tax", key=key, tax_code="0311111111",
    )
    _snapshot_intake(snapshot_db, "CRM_A", "Acme Tax", key=key)
    _snapshot_intake(snapshot_db, "CRM_B", "Acme Tax", key=key)
    pair = _snapshot_persist(snapshot_db, *(item for item in _snapshot_inputs(snapshot_db) if item.source_key == key))

    decision = _snapshot_approve(snapshot_db, pair, snapshot_reviewers)
    assert snapshot_db.get(ReviewDecision, decision).status == "APPROVED"
    assert snapshot_db.get(SourceRecord, record_id).record_payload["tax_code"] == "0311111111"
    _assert_no_activation(snapshot_db)


@pytest.mark.parametrize("missing", [False, True], ids=["ACT-SNAP-03", "ACT-SNAP-04"])
def test_act_snap_reject_invalid_version(snapshot_db, snapshot_reviewers, missing):
    pair = _snapshot_persist(snapshot_db, *_snapshot_inputs(snapshot_db))
    pair_id, left, right = pair.id, pair.left_source_record_version_id, pair.right_source_record_version_id
    corrupt = uuid.uuid4() if missing else right
    snapshot_db.commit()
    # Seed corrupt historical lineage only in this fixture. Maker and Checker still use their services.
    with snapshot_db.bind.connect() as fixture_connection:
        fixture_connection.exec_driver_sql("PRAGMA foreign_keys=OFF")
        try:
            fixture_connection.execute(text("UPDATE candidate_pairs SET left_source_record_version_id=:version WHERE id=:id"),
                                       {"version": str(corrupt), "id": str(pair_id)})
            fixture_connection.execute(text(
                "UPDATE candidate_pair_evidence SET provenance=replace(provenance, :old, :new) WHERE candidate_pair_id=:id"
            ), {"old": str(left), "new": str(corrupt), "id": str(pair_id)})
            fixture_connection.commit()
        finally:
            fixture_connection.rollback()
            fixture_connection.exec_driver_sql("PRAGMA foreign_keys=ON")
    snapshot_db.expire_all()
    pair = snapshot_db.get(CandidatePair, pair_id)
    with pytest.raises(RuntimeError, match="SourceRecordVersion changed after Matching"):
        _snapshot_submit(snapshot_db, pair, snapshot_reviewers[0])
    decision = _seed_historical_snapshot_approval(snapshot_db, pair, snapshot_reviewers)
    with pytest.raises(ValueError, match="missing or belongs to another record"):
        CanonicalActivationService().activate_from_decision(snapshot_db, decision)
    _assert_no_activation(snapshot_db)


def test_act_snap_05(snapshot_db, snapshot_reviewers):
    left, right = _snapshot_inputs(snapshot_db)
    pair = _snapshot_persist(snapshot_db, left.model_copy(update={"version_id": None}), right)
    with pytest.raises(RuntimeError, match="Cannot verify both matching-time SourceRecordVersions"):
        _snapshot_submit(snapshot_db, pair, snapshot_reviewers[0])
    decision = _seed_historical_snapshot_approval(snapshot_db, pair, snapshot_reviewers)
    assert snapshot_db.get(ReviewDecision, decision).status == "APPROVED"
    with pytest.raises(ValueError, match="missing trustworthy snapshot lineage"):
        CanonicalActivationService().activate_from_decision(snapshot_db, decision)
    _assert_no_activation(snapshot_db)


def test_act_snap_06(snapshot_db, snapshot_reviewers):
    pair = _snapshot_persist(snapshot_db, *_snapshot_inputs(snapshot_db))
    maker, checker = snapshot_reviewers
    task_id = _snapshot_submit(snapshot_db, pair, maker)
    decision = _snapshot_adjudicate(snapshot_db, task_id, checker, AdjudicationAction.REJECT)
    with pytest.raises(ValueError, match="must be 'APPROVED'"):
        CanonicalActivationService().activate_from_decision(snapshot_db, decision)
    _assert_no_activation(snapshot_db)


def test_act_snap_07(snapshot_db, snapshot_reviewers):
    pair = _snapshot_persist(snapshot_db, *_snapshot_inputs(snapshot_db))
    maker, _ = snapshot_reviewers
    _grant_approver_role(snapshot_db, maker)
    task = _snapshot_submit(snapshot_db, pair, maker)
    with pytest.raises(PermissionError, match="Self-approval"):
        _snapshot_adjudicate(snapshot_db, task, maker, AdjudicationAction.APPROVE)
    assert snapshot_db.query(ReviewDecision).count() == 0
    _assert_no_activation(snapshot_db)


def _snapshot_cluster(session, *, incomplete=False, missing_edge=False):
    _snapshot_intake(session, "SNAP_C", "Acme Gamma")
    _snapshot_intake(session, "SNAP_C", "Acme Gamma V2")
    first, second, third = _snapshot_inputs(session)
    pair = _snapshot_persist(session, first, second)
    run = session.get(MatchingRun, pair.matching_run_id)
    endpoint = third.model_copy(update={"version_id": None}) if incomplete else third
    _snapshot_persist(session, second, endpoint, run=run)
    if not missing_edge:
        _snapshot_persist(session, first, third, run=run)
    cluster = CandidateCluster(cluster_code="CLUSTER-SNAPSHOT", entity_pool="ACCOUNT",
                               matching_run_id=run.id, suggested_action="MERGE")
    session.add(cluster)
    session.flush()
    session.add_all(CandidateClusterMember(candidate_cluster_id=cluster.id,
                                          source_record_id=uuid.UUID(item.source_record_id))
                    for item in (first, second, third))
    session.commit()
    return cluster


def test_act_snap_08(snapshot_db, snapshot_reviewers):
    cluster = _snapshot_cluster(snapshot_db)
    decision = _snapshot_approve(snapshot_db, cluster, snapshot_reviewers)
    decision_evidence = snapshot_db.get(ReviewDecision, decision).evidence_snapshot
    assert decision_evidence["matching_run_id"] == str(cluster.matching_run_id)
    assert approved_snapshot(snapshot_db, decision).cluster_evidence_fingerprint == (
        decision_evidence["cluster_evidence_fingerprint"]
    )
    assert {edge["candidate_pair_id"] for edge in decision_evidence["candidate_edges"]} == {
        str(pair.id) for pair in snapshot_db.query(CandidatePair).filter_by(matching_run_id=cluster.matching_run_id)
    }
    assert all(set(edge) == {"candidate_pair_id", "content_fingerprint"} for edge in decision_evidence["candidate_edges"])
    service = CanonicalActivationService()
    result = service.activate_from_decision(snapshot_db, decision)[0]
    snapshot_db.commit()
    versions = {member.source_record_id: member.source_record_version_id
                for member in snapshot_db.query(CanonicalMembership)}
    assert len(versions) == 3
    assert versions == _snapshot_version_map(_snapshot_inputs(snapshot_db))
    assert {row.version_number for row in snapshot_db.query(SourceRecordVersion)
            .filter(SourceRecordVersion.id.in_(versions.values()))} == {1, 2}
    replay = service.activate_from_decision(snapshot_db, decision)[0]
    assert replay.membership_ids == result.membership_ids
    assert snapshot_db.query(CanonicalEntity).count() == 1


def test_act_snap_09(snapshot_db, snapshot_reviewers):
    cluster = _snapshot_cluster(snapshot_db, incomplete=True)
    validation = ClusterService().validate_cluster_transitive_consistency(snapshot_db, cluster.id)
    assert not validation.is_valid
    assert any("Unverifiable evidence" in reason for reason in validation.reasons)
    with pytest.raises(RuntimeError, match="reviewed matching run is unverifiable"):
        _snapshot_submit(snapshot_db, cluster, snapshot_reviewers[0])
    assert snapshot_db.query(ReviewDecision).count() == 0
    decision = _seed_historical_snapshot_approval(snapshot_db, cluster, snapshot_reviewers)
    with pytest.raises(ValueError, match="missing trustworthy snapshot lineage"):
        CanonicalActivationService().activate_from_decision(snapshot_db, decision)
    _assert_no_activation(snapshot_db)


@pytest.mark.parametrize("other_run", [False, True], ids=["missing-edge", "support-from-another-run"])
def test_ai31_01_missing_edge_holds_cluster_review(snapshot_db, snapshot_reviewers, other_run):
    cluster = _snapshot_cluster(snapshot_db, missing_edge=True)
    if other_run:
        first, _, third = _snapshot_inputs(snapshot_db)
        foreign = _snapshot_persist(snapshot_db, first, third)
        assert foreign.matching_run_id != cluster.matching_run_id
        assert not foreign.same_entity_blocked
    validation = ClusterService().validate_cluster_transitive_consistency(snapshot_db, cluster.id)
    assert not validation.is_valid
    assert any("Missing direct candidate evidence" in reason for reason in validation.reasons)
    with pytest.raises(RuntimeError, match="reviewed matching run is incomplete"):
        _snapshot_submit(snapshot_db, cluster, snapshot_reviewers[0])
    assert snapshot_db.query(ReviewDecision).count() == 0
    _assert_no_activation(snapshot_db)


def _cluster_name_evidence(session, cluster):
    return session.query(CandidatePairEvidence).join(CandidatePair).filter(
        CandidatePair.matching_run_id == cluster.matching_run_id,
        CandidatePairEvidence.field_name == "company_name",
    ).order_by(CandidatePairEvidence.id).first()


@pytest.mark.parametrize("stage", ["approval", "activation"])
def test_ai31_01_foreign_conflict_still_blocks_cluster(snapshot_db, snapshot_reviewers, stage):
    cluster = _snapshot_cluster(snapshot_db)
    maker, checker = snapshot_reviewers
    task_id = _snapshot_submit(snapshot_db, cluster, maker)
    if stage == "activation":
        decision_id = _snapshot_adjudicate(snapshot_db, task_id, checker, AdjudicationAction.APPROVE)

    first, _, third = _snapshot_inputs(snapshot_db)
    foreign = _snapshot_persist(snapshot_db, first, third)
    assert foreign.matching_run_id != cluster.matching_run_id
    item = snapshot_db.query(CandidatePairEvidence).filter_by(
        candidate_pair_id=foreign.id, field_name="company_name",
    ).one()
    item.blocks_same_entity = True
    snapshot_db.commit()

    if stage == "approval":
        with pytest.raises(RuntimeError, match="Unresolved identity conflict"):
            _snapshot_adjudicate(snapshot_db, task_id, checker, AdjudicationAction.APPROVE)
        assert snapshot_db.query(ReviewDecision).count() == 0
    else:
        with pytest.raises(ValueError, match="blocking identifier conflict evidence"):
            CanonicalActivationService().activate_from_decision(snapshot_db, decision_id)
    _assert_no_activation(snapshot_db)


@pytest.mark.parametrize("stage", ["approval", "activation"])
@pytest.mark.parametrize("field", ["explanation", "left_raw_value"])
def test_ai31_01_evidence_edits_invalidate_cluster_binding(snapshot_db, snapshot_reviewers, stage, field):
    cluster = _snapshot_cluster(snapshot_db)
    maker, checker = snapshot_reviewers
    task_id = _snapshot_submit(snapshot_db, cluster, maker)
    if stage == "activation":
        decision_id = _snapshot_adjudicate(snapshot_db, task_id, checker, AdjudicationAction.APPROVE)

    evidence = _cluster_name_evidence(snapshot_db, cluster)
    changed_value = "Sensitive fixture value changed during review"
    setattr(evidence, field, changed_value)
    snapshot_db.commit()

    if stage == "approval":
        with pytest.raises(RuntimeError, match="Stale evidence conflict") as error:
            _snapshot_adjudicate(snapshot_db, task_id, checker, AdjudicationAction.APPROVE)
        assert snapshot_db.query(ReviewDecision).count() == 0
    else:
        with pytest.raises(ValueError, match="cluster evidence has changed or is unverifiable") as error:
            CanonicalActivationService().activate_from_decision(snapshot_db, decision_id)
    assert changed_value not in str(error.value)
    _assert_no_activation(snapshot_db)


@pytest.mark.parametrize("stage", ["approval", "activation"])
def test_ai31_01_source_version_changes_block_cluster(snapshot_db, snapshot_reviewers, stage):
    cluster = _snapshot_cluster(snapshot_db)
    maker, checker = snapshot_reviewers
    task_id = _snapshot_submit(snapshot_db, cluster, maker)
    if stage == "activation":
        decision_id = _snapshot_adjudicate(snapshot_db, task_id, checker, AdjudicationAction.APPROVE)
    _snapshot_intake(snapshot_db, "CRM_A", "Alpha updated after review")

    if stage == "approval":
        with pytest.raises(RuntimeError, match="Stale evidence conflict"):
            _snapshot_adjudicate(snapshot_db, task_id, checker, AdjudicationAction.APPROVE)
        assert snapshot_db.query(ReviewDecision).count() == 0
    else:
        with pytest.raises(ValueError, match="no longer current"):
            CanonicalActivationService().activate_from_decision(snapshot_db, decision_id)
    _assert_no_activation(snapshot_db)


def test_ai31_01_cluster_self_approval_stays_blocked(snapshot_db, snapshot_reviewers):
    cluster = _snapshot_cluster(snapshot_db)
    maker, _ = snapshot_reviewers
    _grant_approver_role(snapshot_db, maker)
    task_id = _snapshot_submit(snapshot_db, cluster, maker)
    with pytest.raises(PermissionError, match="Self-approval"):
        _snapshot_adjudicate(snapshot_db, task_id, maker, AdjudicationAction.APPROVE)
    assert snapshot_db.query(ReviewDecision).count() == 0
    _assert_no_activation(snapshot_db)


def test_ai31_01_replacing_candidate_edge_invalidates_activation(snapshot_db, snapshot_reviewers):
    cluster = _snapshot_cluster(snapshot_db)
    decision = _snapshot_approve(snapshot_db, cluster, snapshot_reviewers)
    first, _, third = _snapshot_inputs(snapshot_db)
    run = snapshot_db.get(MatchingRun, cluster.matching_run_id)
    pair = snapshot_db.query(CandidatePair).filter_by(
        matching_run_id=run.id, left_source_record_id=first.source_record_id, right_source_record_id=third.source_record_id,
    ).one()
    original_pair_id = pair.id
    snapshot_db.delete(pair)
    snapshot_db.commit()
    replacement = _snapshot_persist(snapshot_db, first, third, run=run)
    assert replacement.id != original_pair_id
    assert ClusterService().validate_cluster_transitive_consistency(snapshot_db, cluster.id).is_valid
    with pytest.raises(ValueError, match="cluster evidence has changed or is unverifiable"):
        CanonicalActivationService().activate_from_decision(snapshot_db, decision)
    _assert_no_activation(snapshot_db)


def _submit_pair_lifecycle(
    session, maker, *, task_id=None, candidate_id=None, decision_type="DUPLICATE", evidence_refs=None,
):
    fields = {"decision_type": decision_type, "decision_rationale": "Reviewed the current matching evidence."}
    if evidence_refs is not None:
        fields["evidence_refs"] = evidence_refs
    service = ProposalService()
    if candidate_id is not None:
        return service.submit_proposal_for_candidate(
            session, candidate_id, CandidateProposalRequest(**fields), maker.id, maker.username,
        )
    return service.submit_proposal(
        session, ProposalSubmissionRequest(task_id=str(task_id), **fields), maker.id, maker.username,
    )


def _adjudicate_pair_lifecycle(session, checker, proposal, action):
    request = AdjudicationRequest(
        task_id=proposal.task_id, action=action, expected_proposal_id=proposal.proposal_id,
        rejection_reason="Independent rejection of this match." if action == AdjudicationAction.REJECT else None,
    )
    return ApprovalService().adjudicate_task(session, request, checker.id, checker.username)


def _active_pair_review_tasks(session):
    return session.query(ReviewTask).filter(ReviewTask.status.in_(ACTIVE_PAIR_REVIEW_STATUSES)).all()


def test_ai31_03_match_all_tracks_incremental_versions_and_lost_blockers(
    snapshot_db, snapshot_reviewers, governance_http,
):
    session = snapshot_db
    maker, checker = snapshot_reviewers
    headers = _governance_token(maker, "DATA_STEWARD")
    graph = ScriptDirectory(str(Path(__file__).resolve().parents[1] / "backend" / "alembic"))
    assert session.scalar(text("SELECT version_num FROM alembic_version")) == graph.get_current_head()

    def run(mode=None):
        params = {"run_type": mode} if mode else {}
        response = governance_http.post("/api/canonical/match-all", headers=headers, params=params)
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["status"] == "SUCCESS", body
        report = body["report"]
        session.expire_all()
        assert report["run_type"] == (mode or "FULL")
        for step in ("account_internal_a", "account_internal_b", "account_cross_ab", "contact_internal_c"):
            assert report[step]["run_type"] == report["run_type"]
        return report

    def cross_pair(report):
        run_id = uuid.UUID(report["account_cross_ab"]["run_id"])
        return session.query(CandidatePair).filter_by(matching_run_id=run_id).one()

    initial = cross_pair(run())
    first_proposal = _submit_pair_lifecycle(session, maker, candidate_id=initial.id)
    task_id = uuid.UUID(first_proposal.task_id)
    record_id, changed_version = _snapshot_intake(session, "CRM_A", "Acme Alpha amended")
    assert _pair_version_map(initial)[record_id] != changed_version

    incremental = run("INCREMENTAL")
    assert incremental["account_cross_ab"]["delta_records_count"] == 1
    assert incremental["account_internal_a"]["delta_records_count"] == 1
    assert incremental["account_internal_b"]["delta_records_count"] == 0
    reassessed = cross_pair(incremental)
    assert reassessed.id != initial.id
    assert _pair_version_map(reassessed) == {**_pair_version_map(initial), record_id: changed_version}
    assert reassessed.proposed_category == "MERGE_CANDIDATE"
    assert session.get(ReviewTask, task_id).candidate_pair_id == reassessed.id
    superseded = session.query(AuditEvent).filter_by(
        event_type="PROPOSAL_SUPERSEDED", target_entity_id=str(task_id),
    ).one()
    assert superseded.details_payload["proposal_id"] == first_proposal.proposal_id
    new_proposal = _submit_pair_lifecycle(session, maker, candidate_id=reassessed.id)
    assert new_proposal.task_id == first_proposal.task_id
    assert new_proposal.proposal_id != first_proposal.proposal_id

    assert _snapshot_intake(session, "CRM_A", "Acme Alpha amended") == (record_id, changed_version)
    unchanged = run("INCREMENTAL")
    assert unchanged["account_cross_ab"]["delta_records_count"] == 0
    assert unchanged["total_candidate_pairs"] == 0
    assert [task.id for task in _active_pair_review_tasks(session)] == [task_id]

    payload = (
        "source_key,source_system,entity_type,legal_name,tax_code,phone,email,address\n"
        "shared,CRM_A,ACCOUNT,Other Harbor,0498765432,02437779999,harbor@example.test,74 Harbor Avenue\n"
    )
    result = IntakeService().ingest_csv_file(session, payload.encode(), "CRM_A")
    assert result.total_rows_valid == 1
    version = session.query(SourceRecordVersion).filter_by(source_record_id=record_id, is_current=True).one()
    lost = run("INCREMENTAL")
    assert lost["account_cross_ab"]["lost_blocker_count"] == 1
    assessment = cross_pair(lost)
    assert assessment.proposed_category == "HOLD_LOST_BLOCKER"
    assert assessment.decision_tier == "REVIEW_REQUIRED"
    assert _pair_version_map(assessment) == {**_pair_version_map(initial), record_id: version.id}
    assert session.query(CandidateBlockingPath).filter_by(candidate_pair_id=assessment.id).count() == 0
    worklist = governance_http.get("/api/candidates").json()["candidates"]
    current, = worklist
    assert current["id"] == str(assessment.id)
    assert current["is_current_assessment"] is True and current["is_actionable"] is False
    assert current["evidence_is_stale"] is False
    assert "lost_blocking_key" in current["matching_evidence"]["conflict_flags"]
    evidence_response = governance_http.get(f"/api/candidates/{assessment.id}/evidence", headers=headers)
    assert evidence_response.status_code == 200, evidence_response.text
    assert evidence_response.json()["hold_reasons"] == current["hold_reasons"]
    assert evidence_response.json()["proposed_category"] == "HOLD_LOST_BLOCKER"
    assert session.get(ReviewTask, task_id).status == "CANCELLED"
    assert session.query(AuditEvent).filter_by(
        event_type="REVIEW_TASK_SUPERSEDED", target_entity_id=str(task_id),
    ).one().details_payload["replacement_candidate_pair_id"] == str(assessment.id)
    with pytest.raises(RuntimeError, match="blocking key"):
        _submit_pair_lifecycle(session, maker, candidate_id=assessment.id)
    with pytest.raises(RuntimeError):
        _adjudicate_pair_lifecycle(session, checker, new_proposal, AdjudicationAction.APPROVE)
    assert session.query(ReviewDecision).count() == 0
    assert session.query(PairDecisionConstraint).count() == 0
    assert session.get(CandidatePair, initial.id) is not None
    assert session.get(CandidatePair, reassessed.id) is not None
    repeated = run("INCREMENTAL")
    assert repeated["total_candidate_pairs"] == 0
    assert repeated["account_cross_ab"]["lost_blocker_count"] == 0
    assert session.query(ReviewTask).count() == 1
    assert _active_pair_review_tasks(session) == []
    _assert_no_activation(session)


def test_ai31_03_failed_incremental_run_preserves_checkpoint_and_review(snapshot_db, snapshot_reviewers, monkeypatch):
    session = snapshot_db
    maker, _ = snapshot_reviewers
    pipeline = CanonicalMatchingPipelineService()
    full = pipeline.run_account_cross_source_ab(session)
    assert full.status == "COMPLETED"
    pair = session.query(CandidatePair).filter_by(matching_run_id=uuid.UUID(full.matching_run_id)).one()
    proposal = _submit_pair_lifecycle(session, maker, candidate_id=pair.id)
    task_id = uuid.UUID(proposal.task_id)
    source_id, version_id = _snapshot_intake(session, "CRM_A", "Acme Alpha corrected")
    checkpoint = pipeline.engine.service.last_canonical_versions(session, "A-B")
    assert checkpoint[str(source_id)] != str(version_id)

    def fail_completion(*_args, **_kwargs):
        raise RuntimeError("Simulated matching completion failure")

    with monkeypatch.context() as patched:
        patched.setattr(pipeline.engine.service, "complete_matching_run", fail_completion)
        with pytest.raises(RuntimeError, match="Simulated matching completion failure"):
            pipeline.run_account_cross_source_ab(session, run_type=MatchingRunType.INCREMENTAL)

    failed = session.query(MatchingRun).filter_by(status="FAILED").one()
    assert session.query(CandidatePair).filter_by(matching_run_id=failed.id).count() == 0
    assert pipeline.engine.service.last_canonical_versions(session, "A-B") == checkpoint
    assert session.get(ReviewTask, task_id).candidate_pair_id == pair.id
    assert session.query(AuditEvent).filter_by(event_type="PROPOSAL_SUPERSEDED").count() == 0
    started = session.query(AuditEvent).filter_by(
        target_entity_id=str(failed.id), event_type="MATCHING_RUN_STARTED",
    ).one()
    failed_event = session.query(AuditEvent).filter_by(
        target_entity_id=str(failed.id), event_type="MATCHING_RUN_FAILED",
    ).one()
    assert failed_event.previous_event_hash == started.event_hash
    retry = pipeline.run_account_cross_source_ab(session, run_type=MatchingRunType.INCREMENTAL)
    assert retry.status == "COMPLETED" and retry.reconciliation.delta_records_count == 1
    reassessed = session.query(CandidatePair).filter_by(matching_run_id=uuid.UUID(retry.matching_run_id)).one()
    assert _pair_version_map(reassessed)[source_id] == version_id
    assert session.get(ReviewTask, task_id).candidate_pair_id == reassessed.id
    assert session.query(AuditEvent).filter_by(event_type="PROPOSAL_SUPERSEDED").count() == 1
    _assert_no_activation(session)


@pytest.mark.parametrize("action", ["SPLIT", "UNLINK"])
@pytest.mark.parametrize("explicit_constraint", [False, True])
def test_ai31_04_temporal_separation_holds_only_former_peers(
    migrated_0016_db, action, explicit_constraint,
):
    from dataclasses import replace
    from datetime import timedelta

    from backend.canonical.reversal_persistence import (
        ReversalAuthorizationError,
        ReversalValidationError,
        TemporalCorrectionCommand,
        TemporalReversalPersistence,
    )
    from backend.models.governance import ChangedMappingManifest

    _, _, session = migrated_0016_db
    assert session.scalar(text("SELECT version_num FROM alembic_version")) == "0016"
    _snapshot_intake(session, "CRM_A", "Acme Alpha")
    _snapshot_intake(session, "CRM_B", "Acme Beta")
    maker, checker, _ = _seed_steward_and_approver(session)
    snapshot_reviewers = maker, checker
    session.commit()
    inputs = _snapshot_inputs(session)
    origin = _snapshot_match(session, inputs)
    original_decision = _snapshot_approve(session, origin, snapshot_reviewers)
    activation = CanonicalActivationService()
    activation.activate_from_decision(session, original_decision)
    session.commit()

    former_record = next(item for item in inputs if item.source_system_code == "CRM_A")
    peer_record = next(item for item in inputs if item.source_system_code == "CRM_B")
    former_id, peer_id = (uuid.UUID(item.source_record_id) for item in (former_record, peer_record))
    old = session.query(CanonicalMembership).filter_by(source_record_id=former_id, valid_to=None).one()
    peer = session.query(CanonicalMembership).filter_by(source_record_id=peer_id, valid_to=None).one()
    assert peer.canonical_entity_id == old.canonical_entity_id
    old_canonical, old_id, old_version = old.canonical_entity_id, old.id, old.source_record_version_id
    effective = datetime.now(timezone.utc)
    new_code = f"CAN-ACCOUNT-AI31-{uuid.uuid4().hex[:10]}" if action == "SPLIT" else None
    # Live W08 correction submission is guarded. Seed the independently approved,
    # bound decision consumed by the supported 0016 persistence service.
    correction_task = ReviewTask(
        task_code=f"CORRECTION-{uuid.uuid4().hex}", task_type="PAIR_REVIEW",
        candidate_pair_id=origin.id, status="RESOLVED",
    )
    session.add(correction_task)
    session.flush()
    decision = ReviewDecision(
        review_task_id=correction_task.id, decision_type=action, status="APPROVED",
        proposed_by=maker.id, approved_by=checker.id, proposed_at=effective - timedelta(seconds=2),
        approved_at=effective - timedelta(seconds=1), decision_rationale="Independently approved correction.",
        evidence_snapshot={"correction": {
            "source_record_id": str(former_id), "membership_id": str(old_id),
            "version_id": str(old_version), "new_code": new_code, "target_id": None,
            "persist_must_not_merge": explicit_constraint, "effective_at": effective.isoformat(),
        }},
    )
    session.add(decision)
    session.commit()
    command = TemporalCorrectionCommand(
        source_record_id=former_id, expected_active_membership_id=old_id,
        expected_source_record_version_id=old_version, change_type=action,
        reason="Apply the approved correction.", actor_user_id=checker.id, actor_username=checker.username,
        review_decision_id=decision.id, effective_at=effective,
        create_new_canonical_code=new_code, persist_must_not_merge=explicit_constraint,
    )
    reversal = TemporalReversalPersistence()
    with pytest.raises(ReversalAuthorizationError) as self_execution:
        reversal.apply_temporal_correction(session, replace(
            command, actor_user_id=maker.id, actor_username=maker.username,
        ))
    assert self_execution.value.code == "SELF_EXECUTION_BLOCKED"
    with pytest.raises(ReversalValidationError) as unbound:
        reversal.apply_temporal_correction(session, replace(command, persist_must_not_merge=not explicit_constraint))
    assert unbound.value.code == "DECISION_SCOPE_MISMATCH"
    assert session.query(ChangedMappingManifest).count() == 0
    result = reversal.apply_temporal_correction(session, command)
    session.commit()
    just_before = effective - timedelta(microseconds=1)
    before = reversal.query_membership_as_of(session, former_id, just_before, usable_only=False)
    usable_before = reversal.query_membership_as_of(session, former_id, just_before)
    assert usable_before.membership_id == (str(old_id) if action == "SPLIT" else None)
    after = reversal.query_membership_as_of(session, former_id, effective)
    assert before.membership_id == str(old_id)
    assert after.canonical_entity_id == result.new_canonical_entity_id
    assert bool(after.membership_id) == (action == "SPLIT")
    assert session.get(CanonicalMembership, old_id).status == (
        "SUPERSEDED" if action == "SPLIT" else "RETRACTED"
    )
    assert session.get(CanonicalEntity, old_canonical).status == "ACTIVE"
    assert session.query(ChangedMappingManifest).filter_by(review_decision_id=decision.id).count() == 1
    assert session.get(AuditEvent, uuid.UUID(result.audit_event_id)).event_type == f"TEMPORAL_REVERSAL_{action}"
    assert len(result.created_constraint_ids) == int(explicit_constraint)

    def usable_memberships():
        return {
            row.source_record_id: (row.id, row.canonical_entity_id)
            for row in session.query(CanonicalMembership).filter_by(status="USABLE", valid_to=None)
        }

    expected = usable_memberships()
    history_count = session.query(CanonicalMembership).count()
    fresh = _snapshot_match(session, _snapshot_inputs(session))
    assert fresh.id != origin.id and fresh.total_score == origin.total_score
    assert fresh.proposed_category == "HOLD_CONFLICT" and fresh.same_entity_blocked
    assert ClusterService().create_clusters_from_pairs(session, fresh.matching_run_id, "ACCOUNT") == []
    with pytest.raises(RuntimeError, match="MUST_NOT_MERGE"):
        ReviewQueueService().create_task_for_pair(session, fresh.id)
    with pytest.raises(RuntimeError, match="MUST_NOT_MERGE"):
        _submit_pair_lifecycle(session, maker, candidate_id=fresh.id)
    with pytest.raises(ValueError, match="MUST_NOT_MERGE"):
        activation.activate_from_decision(session, original_decision)
    assert session.query(ReviewTask).filter_by(candidate_pair_id=fresh.id).count() == 0
    assert session.query(PairDecisionConstraint).filter_by(is_active=True).count() == int(explicit_constraint)
    assert usable_memberships() == expected

    third_id, _ = _snapshot_intake(session, "CRM_A", "Acme Alpha", key="unrelated-third")
    third_pair = _snapshot_match(session, [
        record for record in _snapshot_inputs(session) if record.source_record_id in {str(former_id), str(third_id)}
    ])
    assert third_pair.proposed_category == "MERGE_CANDIDATE" and not third_pair.same_entity_blocked
    assert len(ClusterService().create_clusters_from_pairs(session, third_pair.matching_run_id, "ACCOUNT")) == 1
    assert _submit_pair_lifecycle(session, maker, candidate_id=third_pair.id).task_id
    assert usable_memberships() == expected
    assert session.query(CanonicalMembership).count() == history_count

    if action == "UNLINK" and not explicit_constraint:
        # A valid third-record pair must not indirectly put the former peers back in one identity.
        bridge = _snapshot_match(session, [
            record for record in _snapshot_inputs(session) if record.source_record_id in {str(peer_id), str(third_id)}
        ])
        bridge_decision = _snapshot_approve(session, bridge, snapshot_reviewers)
        activation.activate_from_decision(session, bridge_decision)
        session.commit()
        expected_with_bridge = usable_memberships()
        new_history_count = session.query(CanonicalMembership).count()
        third_decision = _snapshot_adjudicate(
            session, session.query(ReviewTask).filter_by(candidate_pair_id=third_pair.id).one().id,
            checker, AdjudicationAction.APPROVE,
        )
        with pytest.raises(ValueError, match="persisted separation"):
            activation.activate_from_decision(session, third_decision)
        assert usable_memberships() == expected_with_bridge
        assert session.query(CanonicalMembership).count() == new_history_count


def test_ai31_04_audited_candidate_split_does_not_veto_unrelated_pair(snapshot_db, snapshot_reviewers):
    from backend.review.resolution_service import ResolutionService, SplitClusterRequest

    session = snapshot_db
    maker, checker = snapshot_reviewers
    session.add(UserAccessScope(user_id=checker.id, entity_type="ACCOUNT", access_label="internal_sales"))
    session.commit()
    inputs = _snapshot_inputs(session)
    origin = _snapshot_match(session, inputs)
    cluster, = ClusterService().create_clusters_from_pairs(session, origin.matching_run_id, "ACCOUNT")
    request = SplitClusterRequest(
        cluster_id=str(cluster.id), split_rationale="Separate the verified candidate partitions.",
        groups=[{"group_label": f"group {i}", "source_record_ids": [record.source_record_id]}
                for i, record in enumerate(inputs)],
    )
    with pytest.raises(PermissionError):
        ResolutionService().split_cluster(session, request, maker.id, maker.username)
    assert ResolutionService().split_cluster(session, request, checker.id, checker.username).status == "SPLIT"
    assert session.query(PairDecisionConstraint).count() == 0
    former_pair = _snapshot_match(session, inputs)
    assert former_pair.proposed_category == "HOLD_CONFLICT"
    assert ClusterService().create_clusters_from_pairs(session, former_pair.matching_run_id, "ACCOUNT") == []

    third_id, _ = _snapshot_intake(session, "CRM_A", "Acme Alpha", key="third")
    third = next(record for record in _snapshot_inputs(session) if record.source_record_id == str(third_id))
    shared_run = MatchingRunService().create_matching_run(session, f"SNAP-{uuid.uuid4().hex}", "ACCOUNT")
    separation = _snapshot_persist(session, *inputs, run=shared_run)
    unrelated = _snapshot_persist(session, inputs[0], third, run=shared_run)
    assert separation.proposed_category == "HOLD_CONFLICT" and separation.total_score >= 60
    assert unrelated.proposed_category == "MERGE_CANDIDATE"
    eligible, = ClusterService().create_clusters_from_pairs(session, shared_run.id, "ACCOUNT")
    assert {str(member.source_record_id) for member in session.query(CandidateClusterMember).filter_by(
        candidate_cluster_id=eligible.id, status="ACTIVE",
    )} == {inputs[0].source_record_id, str(third_id)}
    _assert_no_activation(session)


def test_ai31_06_current_assessment_history_and_constraint_filters(snapshot_db, snapshot_reviewers, governance_http):
    session = snapshot_db
    maker, checker = snapshot_reviewers
    headers = _governance_token(maker, "DATA_STEWARD")
    _snapshot_intake(session, "CRM_A", "Acme Integration")
    _snapshot_intake(session, "CRM_B", "Acme Integration")
    prior = _snapshot_match(session, _snapshot_inputs(session))
    assert prior.total_score == 100.0
    update_csv = (
        "source_key,source_system,entity_type,legal_name,tax_code,phone,email,address\n"
        "shared,CRM_A,ACCOUNT,Acme Integration,0312345678,02435559999,changed@example.test,Main Street\n"
    )
    intake = IntakeService().ingest_csv_file(session, update_csv.encode(), "CRM_A")
    assert intake.total_rows_valid == 1
    updated_id = uuid.UUID(intake.row_results[0].source_record_id)
    current = _snapshot_match(session, _snapshot_inputs(session))
    assert current.total_score == 75.0
    assert _pair_version_map(prior)[updated_id] != _pair_version_map(current)[updated_id]

    def list_rows(**params):
        response = governance_http.get("/api/candidates", params=params)
        assert response.status_code == 200, response.text
        return response.json()

    def summary(**params):
        response = governance_http.get("/api/candidates/summary", params=params, headers=headers)
        assert response.status_code == 200, response.text
        return response.json()

    row, = list_rows()["candidates"]
    assert row["id"] == str(current.id) and row["similarity_score"] == 75.0
    assert row["evidence_freshness_status"] == "VERIFIED_FRESH"
    assert row["is_actionable"] and row["is_current_assessment"]
    assert str(_pair_version_map(current)[updated_id]) in row["matching_evidence"]["source_versions"]["matching"].values()
    history = list_rows(include_history=True)["candidates"]
    assert [item["id"] for item in history] == [str(current.id), str(prior.id)]
    old, = list_rows(matching_run_id=str(prior.matching_run_id))["candidates"]
    assert old["evidence_is_stale"] and old["similarity_score"] == 100.0
    assert not old["is_current_assessment"] and not old["is_actionable"]
    assert old["evidence"]
    old_evidence = governance_http.get(f"/api/candidates/{prior.id}/evidence", headers=headers).json()
    list_matching_evidence = old["matching_evidence"]
    detail_matching_evidence = old_evidence["matching_evidence"]
    assert list_matching_evidence["evidence_snapshot"] is None
    assert {**detail_matching_evidence, "evidence_snapshot": None} == list_matching_evidence
    assert old_evidence["evidence_is_stale"] is True
    expected_snapshot = build_pair_evidence_snapshot(session, prior.id)
    detail_snapshot = detail_matching_evidence["evidence_snapshot"]
    assert detail_snapshot == {
        "candidate_pair_id": expected_snapshot["candidate_pair_id"],
        "candidate_version": expected_snapshot["candidate_version"],
        "matching_run_id": expected_snapshot["matching_run_id"],
        "entity_pool": expected_snapshot["entity_pool"],
        "source_record_ids": [str(prior.left_source_record_id), str(prior.right_source_record_id)],
        "matching_source_record_versions": expected_snapshot["matching_source_record_versions"],
        "matching_evidence_freshness": {
            "status": expected_snapshot["matching_evidence_freshness"]["status"],
            "is_fresh": expected_snapshot["matching_evidence_freshness"]["is_fresh"],
        },
        "evidence_ids": expected_snapshot["evidence_ids"],
        "policy_versions": expected_snapshot["policy_versions"],
        "snapshot_fingerprint": expected_snapshot["snapshot_fingerprint"],
    }
    assert detail_snapshot["matching_evidence_freshness"] == {
        "status": "STALE_SOURCE_UPDATED_SINCE_MATCHING",
        "is_fresh": False,
    }
    old_version = next(old_evidence[f"{side}_source_record_version"] for side in ("left", "right")
                       if old_evidence[f"{side}_source_record_id"] == str(updated_id))
    assert old_version["id"] == str(_pair_version_map(prior)[updated_id])
    assert old_version["is_current"] is False

    proposal = _submit_pair_lifecycle(session, maker, candidate_id=current.id, decision_type="DISTINCT")
    _adjudicate_pair_lifecycle(session, checker, proposal, AdjudicationAction.APPROVE)
    third_id, _ = _snapshot_intake(session, "CRM_A", "Acme Integration", key="third")
    unrelated = _snapshot_match(session, [
        item for item in _snapshot_inputs(session)
        if item.source_record_id == str(third_id) or item.source_system_code == "CRM_B"
    ])
    assert unrelated.total_score == 100.0
    page_one = list_rows(limit=1, offset=0)
    page_two = list_rows(limit=1, offset=1)
    assert page_one["total_candidates"] == page_two["total_candidates"] == summary()["total_candidates"] == 2
    assert [page["candidates"][0]["id"] for page in (page_one, page_two)] == [str(unrelated.id), str(current.id)]

    held, = list_rows(has_conflicts=True, same_entity_blocked=False, limit=1)["candidates"]
    assert held["id"] == str(current.id)
    assert held["evidence_freshness_status"] == "VERIFIED_FRESH"
    assert held["has_conflicts"] and not held["same_entity_blocked"] and not held["is_actionable"]
    assert held["conflicts"] == []
    assert "active_pair_decision_constraint" in held["matching_evidence"]["conflict_flags"]
    assert summary(has_conflicts=True)["held_and_conflict_counts"]["with_conflicts_count"] == 1
    assert list_rows(has_conflicts=True, offset=1)["candidates"] == []
    assert list_rows(has_conflicts=False)["candidates"][0]["id"] == str(unrelated.id)
    current_snapshot = build_pair_evidence_snapshot(session, current.id)
    for suffix in ("", "/evidence"):
        response = governance_http.get(f"/api/candidates/{current.id}{suffix}", headers=headers)
        assert response.status_code == 200, response.text
        for field in ("matching_evidence", "hold_reasons", "has_conflicts", "is_actionable"):
            response_field = response.json()[field]
            if field == "matching_evidence":
                assert {**response_field, "evidence_snapshot": None} == held[field]
                detail_snapshot = response_field["evidence_snapshot"]
                assert detail_snapshot["candidate_pair_id"] == str(current.id)
                assert detail_snapshot["matching_evidence_freshness"] == {
                    "status": "VERIFIED_FRESH",
                    "is_fresh": True,
                }
                assert detail_snapshot["snapshot_fingerprint"] == current_snapshot["snapshot_fingerprint"]
            else:
                assert response_field == held[field]
    assert governance_http.get("/api/candidates/summary").status_code == 401
    assert governance_http.get(f"/api/candidates/{current.id}/evidence").status_code == 401


@pytest.mark.parametrize("variant,pair_score", [("missing-side", 90.0), ("province-only", 92.0)])
def test_ai31_07_raw_address_evidence_from_intake(migrated_db, variant, pair_score):
    _, _, session = migrated_db
    header = "source_key,source_system,entity_type,legal_name,tax_code,phone,email,address,province_city\n"
    if variant == "missing-side":
        addresses, provinces = ("  12 Example Street  ", ""), ("", "")
        expected_raw = {addresses[0], None}
        expected_normalized = {":12 EXAMPLE STREET", None}
        expected_similarity = None
    else:
        addresses, provinces = ("", ""), ("  Ho Chi Minh  ", "Ho Chi Minh")
        expected_raw = set(provinces)
        expected_normalized = {"HO CHI MINH"}
        expected_similarity = 20.0
    for system, address, province in zip(("CRM_A", "CRM_B"), addresses, provinces):
        row = f"record,{system},ACCOUNT,Acme Integration,0312345678,02838881111,match@example.com,{address},{province}\n"
        intake = IntakeService().ingest_csv_file(session, (header + row).encode(), system)
        assert intake.total_rows_valid == 1
        version = session.query(SourceRecordVersion).filter_by(
            source_record_id=uuid.UUID(intake.row_results[0].source_record_id), is_current=True,
        ).one()
        assert version.raw_payload["address"] == address and version.raw_payload["province_city"] == province
    result = CanonicalMatchingPipelineService().run_account_cross_source_ab(session)
    assert result.status == "COMPLETED"
    pair = session.query(CandidatePair).filter_by(matching_run_id=uuid.UUID(result.matching_run_id)).one()
    item = session.query(CandidatePairEvidence).filter_by(candidate_pair_id=pair.id, field_name="address").one()
    assert pair.total_score == pair_score
    assert item.similarity_score == expected_similarity
    assert item.evidence_weight == 0.1 and item.evidence_direction == "NEUTRAL"
    assert {item.left_raw_value, item.right_raw_value} == expected_raw
    assert {item.left_normalized_value, item.right_normalized_value} == expected_normalized


@pytest.mark.parametrize("affiliation_field", ["company_name", "account_name"])
def test_ai31_07_contact_affiliation_uses_trimmed_csv_header(migrated_db, affiliation_field):
    _, _, session = migrated_db
    content = (
        f"source_key,source_system,entity_type,full_name,phone,email,  {affiliation_field}  \n"
        "contact-1,CRM_C,CONTACT,Integration Contact,0901234567,match@example.com,  Acme Integration  \n"
        "contact-2,CRM_C,CONTACT,Integration Contact,0901234567,match@example.com,  Acme Integration  \n"
    )
    intake = IntakeService().ingest_csv_file(
        session, content.encode(), "CRM_C", entity_pool="CONTACT", strict_header=True,
    )
    assert intake.total_rows_valid == 2
    versions = session.query(SourceRecordVersion).all()
    assert len(versions) == 2
    for version in versions:
        assert version.raw_payload[f"  {affiliation_field}  "] == "  Acme Integration  "
        assert affiliation_field not in version.raw_payload
    result = CanonicalMatchingPipelineService().run_contact_internal_c(session)
    assert result.status == "COMPLETED"
    pair = session.query(CandidatePair).one()
    item = session.query(CandidatePairEvidence).filter_by(candidate_pair_id=pair.id, field_name="company_affiliation").one()
    assert pair.total_score == 100.0
    assert item.similarity_score == 100.0 and item.evidence_weight == 0.1
    assert item.left_raw_value == item.right_raw_value == "  Acme Integration  "
    assert item.left_normalized_value == item.right_normalized_value == "ACME INTEGRATION"
    assert "RELATIONAL_ONLY" in item.explanation


def test_ai31_07_restricted_address_values_are_redacted(snapshot_db, snapshot_reviewers, governance_http):
    session = snapshot_db
    maker, _ = snapshot_reviewers
    headers = _governance_token(maker, "DATA_STEWARD")
    address = "17 Restricted Avenue"
    content = (
        "source_key,source_system,entity_type,legal_name,tax_code,phone,email,address\n"
        f"shared,CRM_A,ACCOUNT,Acme Alpha,0312345678,02838881111,crm@example.com,{address}\n"
    )
    intake = IntakeService().ingest_csv_file(session, content.encode(), "CRM_A")
    record = session.get(SourceRecord, uuid.UUID(intake.row_results[0].source_record_id))
    record.access_label = "restricted"
    session.commit()
    pair = _snapshot_match(session, _snapshot_inputs(session))
    item = session.query(CandidatePairEvidence).filter_by(candidate_pair_id=pair.id, field_name="address").one()
    assert address in (item.left_raw_value, item.right_raw_value)
    for path in ("/api/candidates", f"/api/candidates/{pair.id}", f"/api/candidates/{pair.id}/evidence"):
        response = governance_http.get(path, headers={} if path == "/api/candidates" else headers)
        assert response.status_code == 200, response.text
        assert address.casefold() not in response.text.casefold()
        body = response.json()
        evidence = body["candidates"][0]["evidence"] if path == "/api/candidates" else body["evidence"]
        returned = next(row for row in evidence if row["field_name"] == "address")
        assert returned["left_raw_value"] is None and returned["right_raw_value"] is None
        assert returned["left_normalized_value"] is None and returned["right_normalized_value"] is None
    session.refresh(item)
    assert address in (item.left_raw_value, item.right_raw_value)


def test_ai31_02_reuses_task_and_ignores_late_older_run(snapshot_db, snapshot_reviewers):
    session = snapshot_db
    maker, _ = snapshot_reviewers
    pair_inputs = _snapshot_inputs(session)
    original = _snapshot_persist(session, *pair_inputs)
    queue = ReviewQueueService()
    original_task_id = queue.create_task_for_pair(session, original.id).id
    late_run = MatchingRunService().create_matching_run(session, f"LATE-{uuid.uuid4().hex}", "ACCOUNT")
    current = _snapshot_persist(session, *pair_inputs)
    updated = queue.create_task_for_pair(session, current.id)
    assert updated.id == original_task_id and updated.candidate_pair_id == current.id

    late_pair = _snapshot_persist(session, *pair_inputs, run=late_run)
    assert late_pair.created_at > current.created_at
    MatchingRunService().start_matching_run(session, late_run.id)
    assert late_run.started_at > current.created_at
    for assessment in (original, late_pair, current):
        task = queue.create_task_for_pair(session, assessment.id)
        assert task.id == original_task_id
        assert task.candidate_pair_id == current.id
    with pytest.raises(RuntimeError, match="newer matching assessment"):
        _submit_pair_lifecycle(session, maker, candidate_id=late_pair.id)
    assert _submit_pair_lifecycle(session, maker, candidate_id=current.id).task_id == str(original_task_id)
    assert len(_active_pair_review_tasks(session)) == session.query(ReviewTask).count() == 1


def test_ai31_02_supersedes_stale_proposal_without_a_rejection(snapshot_db, snapshot_reviewers):
    session = snapshot_db
    maker, checker = snapshot_reviewers
    old_pair = _snapshot_persist(session, *_snapshot_inputs(session))
    old_proposal = _submit_pair_lifecycle(session, maker, candidate_id=old_pair.id)
    _snapshot_intake(session, "CRM_A", "Acme Alpha updated")
    with pytest.raises(RuntimeError, match="Stale evidence conflict"):
        _adjudicate_pair_lifecycle(session, checker, old_proposal, AdjudicationAction.REJECT)
    assert session.query(ReviewDecision).count() == session.query(PairDecisionConstraint).count() == 0

    new_pair = _snapshot_match(session, _snapshot_inputs(session))
    task = ReviewQueueService().create_task_for_pair(session, new_pair.id)
    assert str(task.id) == old_proposal.task_id
    assert task.candidate_pair_id == new_pair.id and task.assigned_to == maker.id
    assert ProposalService().get_active_proposal(session, task.id) is None
    history = session.query(AuditEvent).filter_by(target_entity_id=str(task.id)).order_by(AuditEvent.created_at).all()
    proposal_event = next(item for item in history if item.event_type == "PROPOSAL_SUBMITTED")
    supersession = next(item for item in history if item.event_type == PROPOSAL_SUPERSEDED)
    assert proposal_event.details_payload["candidate_pair_id"] == str(old_pair.id)
    assert supersession.details_payload["proposal_id"] == old_proposal.proposal_id
    assert supersession.previous_event_hash == proposal_event.event_hash
    assert session.query(ReviewDecision).count() == session.query(PairDecisionConstraint).count() == 0

    with pytest.raises(RuntimeError, match="Review the refreshed assessment"):
        _submit_pair_lifecycle(session, maker, task_id=task.id)
    new_evidence = session.query(CandidatePairEvidence).filter_by(candidate_pair_id=new_pair.id).first()
    fresh = _submit_pair_lifecycle(session, maker, task_id=task.id, evidence_refs=[str(new_evidence.id)])
    assert fresh.task_id == old_proposal.task_id
    assert fresh.candidate_pair_id == str(new_pair.id)
    with pytest.raises(RuntimeError, match="reviewed proposal has changed"):
        _adjudicate_pair_lifecycle(session, checker, old_proposal, AdjudicationAction.APPROVE)
    _grant_approver_role(session, maker)
    with pytest.raises(PermissionError, match="Self-approval"):
        _adjudicate_pair_lifecycle(session, maker, fresh, AdjudicationAction.APPROVE)
    assert _adjudicate_pair_lifecycle(session, checker, fresh, AdjudicationAction.APPROVE).status == "APPROVED"
    assert session.query(ReviewTask).count() == 1
    _assert_no_activation(session)


@pytest.mark.parametrize(("decision_type", "action"), [
    ("DUPLICATE", AdjudicationAction.REJECT),
    ("DISTINCT", AdjudicationAction.APPROVE),
])
def test_ai31_05_matching_and_review_keep_terminal_pair_on_hold(snapshot_db, snapshot_reviewers, decision_type, action):
    session = snapshot_db
    maker, checker = snapshot_reviewers
    original = _snapshot_match(session, _snapshot_inputs(session))
    proposal = _submit_pair_lifecycle(session, maker, candidate_id=original.id, decision_type=decision_type)
    result = _adjudicate_pair_lifecycle(session, checker, proposal, action)
    constraint = session.query(PairDecisionConstraint).filter_by(is_active=True).one()
    assert str(constraint.review_decision_id) == result.decision_id
    assert constraint.constraint_type == "MUST_NOT_MERGE"
    if action == AdjudicationAction.APPROVE:
        assert result.evidence_snapshot["snapshot_fingerprint"] == (
            build_pair_evidence_snapshot(session, original.id)["snapshot_fingerprint"]
        )

    _snapshot_intake(session, "CRM_A", "Acme Alpha updated after adjudication")
    rerun = _snapshot_match(session, _snapshot_inputs(session))
    assert rerun.id != original.id
    assert rerun.same_entity_blocked and rerun.proposed_category == "HOLD_CONFLICT"
    held = ReviewQueueService().create_task_for_pair(session, rerun.id)
    assert str(held.id) == proposal.task_id and held.status == "RESOLVED"
    for decision in ("DUPLICATE", "INSUFFICIENT_EVIDENCE"):
        with pytest.raises(RuntimeError, match="MUST_NOT_MERGE"):
            _submit_pair_lifecycle(session, maker, candidate_id=rerun.id, decision_type=decision)
    assert not _active_pair_review_tasks(session)
    assert session.query(ReviewTask).count() == session.query(ReviewDecision).count() == 1
    assert session.query(ReviewDecision).one().status == result.status
    _assert_no_activation(session)


def test_ai31_05_legacy_distinct_is_held_even_with_an_already_open_task(snapshot_db, snapshot_reviewers):
    session = snapshot_db
    maker, checker = snapshot_reviewers
    origin = _snapshot_persist(session, *_snapshot_inputs(session))
    original_task = ReviewQueueService().create_task_for_pair(session, origin.id)
    original_task.status = "RESOLVED"
    now = datetime.now(timezone.utc)
    history = ReviewDecision(
        review_task_id=original_task.id, decision_type="DISTINCT", status="APPROVED",
        proposed_by=maker.id, approved_by=checker.id, proposed_at=now, approved_at=now,
        decision_rationale="Legacy distinct decision before explicit pair holds.",
    )
    other = _snapshot_persist(session, *_snapshot_inputs(session))
    legacy_open = ReviewTask(task_code="LEGACY-OPEN", task_type="PAIR_REVIEW", candidate_pair_id=other.id)
    session.add_all([history, legacy_open])
    session.commit()

    rerun = _snapshot_match(session, _snapshot_inputs(session))
    assert rerun.proposed_category == "HOLD_CONFLICT"
    assert ReviewQueueService().get_queue(session, TaskFilterParams(status="OPEN")).total_count == 0
    assert ReviewQueueService().create_task_for_pair(session, rerun.id).id == original_task.id
    with pytest.raises(RuntimeError, match="MUST_NOT_MERGE"):
        _submit_pair_lifecycle(session, maker, task_id=legacy_open.id, decision_type="INSUFFICIENT_EVIDENCE")
    assert history.status == "APPROVED"
    assert session.query(PairDecisionConstraint).count() == 0
    assert session.query(ReviewTask).count() == 2


@pytest.mark.parametrize("revision", ["0014", "0015"])
def test_ai31_pre_w08_application_verification_preserves_pair_guards(tmp_path, sqlite_migrate, revision):
    path = tmp_path / "historical-w08-compatibility.db"
    sqlite_migrate(path, revision)
    engine = _build_sqlite_engine(path)
    try:
        with sessionmaker(bind=engine, autoflush=False)() as session:
            assert session.scalar(text("SELECT version_num FROM alembic_version")) == revision
            assert not inspect(engine).has_table("changed_mapping_manifests")
            maker, checker, _ = _seed_steward_and_approver(session)
            session.commit()
            _snapshot_intake(session, "CRM_A", "Acme Integration")
            _snapshot_intake(session, "CRM_B", "Acme Integration")
            original = _snapshot_match(session, _snapshot_inputs(session))
            proposal = _submit_pair_lifecycle(session, maker, candidate_id=original.id, decision_type="DISTINCT")
            assert _adjudicate_pair_lifecycle(session, checker, proposal, AdjudicationAction.APPROVE).status == "APPROVED"
            refresh = _snapshot_match(session, _snapshot_inputs(session))
            assert refresh.proposed_category == "HOLD_CONFLICT"
            assert ReviewQueueService().get_queue(session, TaskFilterParams(status="OPEN")).total_count == 0
            with pytest.raises(RuntimeError, match="MUST_NOT_MERGE"):
                _submit_pair_lifecycle(session, maker, candidate_id=refresh.id)
            _assert_no_activation(session)

            third_id, _ = _snapshot_intake(session, "CRM_A", "Acme Integration", key="unrelated-legacy")
            eligible = _snapshot_match(session, [
                item for item in _snapshot_inputs(session)
                if item.source_record_id == str(third_id) or item.source_system_code == "CRM_B"
            ])
            decision_id = _snapshot_approve(session, eligible, (maker, checker))
            CanonicalActivationService().activate_from_decision(session, decision_id)
            session.commit()
            assert session.query(CanonicalMembership).filter_by(status="USABLE", valid_to=None).count() == 2
    finally:
        engine.dispose()


def test_ai31_05_new_hold_preserves_superseded_history(snapshot_db, snapshot_reviewers):
    session = snapshot_db
    maker, checker = snapshot_reviewers
    original = _snapshot_persist(session, *_snapshot_inputs(session))
    old_task = ReviewQueueService().create_task_for_pair(session, original.id)
    old_task.status = "RESOLVED"
    now = datetime.now(timezone.utc)
    historical_decision = ReviewDecision(
        review_task_id=old_task.id, decision_type="DISTINCT", status="SUPERSEDED", is_latest=False,
        proposed_by=maker.id, approved_by=checker.id, proposed_at=now, approved_at=now,
        decision_rationale="Historical superseded decision.",
    )
    session.add(historical_decision)
    session.flush()
    historical_hold = PairDecisionConstraint(
        source_record_a_id=original.left_source_record_id, source_record_b_id=original.right_source_record_id,
        review_decision_id=historical_decision.id, is_active=False,
    )
    session.add(historical_hold)
    session.commit()

    current = _snapshot_match(session, _snapshot_inputs(session))
    assert current.proposed_category == "MERGE_CANDIDATE"
    proposal = _submit_pair_lifecycle(session, maker, candidate_id=current.id, decision_type="DISTINCT")
    result = _adjudicate_pair_lifecycle(session, checker, proposal, AdjudicationAction.APPROVE)
    assert historical_decision.status == "SUPERSEDED" and not historical_decision.is_latest
    assert not historical_hold.is_active and historical_hold.review_decision_id == historical_decision.id
    active = session.query(PairDecisionConstraint).filter_by(is_active=True).one()
    assert active.id != historical_hold.id and str(active.review_decision_id) == result.decision_id
    assert session.query(PairDecisionConstraint).count() == 2
    _assert_no_activation(session)


def test_ai31_02_retires_legacy_duplicate_tasks_without_rewriting_history(snapshot_db, snapshot_reviewers):
    session = snapshot_db
    maker, _ = snapshot_reviewers
    previous_pair = _snapshot_persist(session, *_snapshot_inputs(session))
    previous_proposal = _submit_pair_lifecycle(session, maker, candidate_id=previous_pair.id)
    current_pair = _snapshot_persist(session, *_snapshot_inputs(session))
    duplicate = ReviewTask(task_code="DUPLICATE-TASK", task_type="PAIR_REVIEW", candidate_pair_id=current_pair.id)
    session.add(duplicate)
    session.commit()

    resolved = ReviewQueueService().create_task_for_pair(session, previous_pair.id)
    assert resolved.id == duplicate.id and resolved.candidate_pair_id == current_pair.id
    old_task = session.get(ReviewTask, previous_proposal.task_id)
    assert old_task.status == "CANCELLED" and old_task.candidate_pair_id == previous_pair.id
    assert ProposalService().get_active_proposal(session, old_task.id) is None
    events = session.query(AuditEvent).filter_by(target_entity_id=str(old_task.id)).all()
    assert any(item.event_type == "PROPOSAL_SUBMITTED" for item in events)
    assert any(item.event_type == TASK_SUPERSEDED for item in events)
    assert len(_active_pair_review_tasks(session)) == 1
    assert session.query(ReviewDecision).count() == 0


def _interleave_sqlite_writers(engine, first, second, paused, release):
    """Attempt the second SQLite writer while the first is paused before commit."""
    second_attempt = Event()
    thread_state = local()

    def observe_writer(_conn, _cursor, statement, _parameters, _context, _executemany):
        if getattr(thread_state, "second", False) and statement == "BEGIN IMMEDIATE":
            second_attempt.set()

    def second_writer():
        thread_state.second = True
        return second()

    event.listen(engine, "before_cursor_execute", observe_writer)
    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            first_result = executor.submit(first)
            try:
                assert paused.wait(10)
                second_result = executor.submit(second_writer)
                assert second_attempt.wait(10)
                assert not second_result.done()
            finally:
                release.set()
            return first_result.result(timeout=10), second_result.result(timeout=10)
    finally:
        event.remove(engine, "before_cursor_execute", observe_writer)


@pytest.mark.parametrize("entrypoint", ["older-queue-retry", "candidate-proposal"])
def test_ai31_02_concurrent_task_creation_serializes_across_runs(snapshot_db, snapshot_reviewers, monkeypatch, entrypoint):
    session = snapshot_db
    maker, _ = snapshot_reviewers
    maker_id = maker.id
    older_id = _snapshot_persist(session, *_snapshot_inputs(session)).id
    candidate_id = _snapshot_persist(session, *_snapshot_inputs(session)).id
    sessions = sessionmaker(bind=session.get_bind(), autoflush=False)
    paused, release = Event(), Event()
    original_audit = ReviewQueueService._record_audit

    def hold_create(service, session, **values):
        if values["event_type"] == "REVIEW_TASK_CREATED" and values["actor"] == "first worker":
            paused.set()
            assert release.wait(10)
        return original_audit(service, session, **values)

    monkeypatch.setattr(ReviewQueueService, "_record_audit", hold_create)

    def queue_first():
        with sessions() as tx:
            return str(ReviewQueueService().create_task_for_pair(tx, candidate_id, actor_username="first worker").id)

    def retry():
        with sessions() as tx:
            if entrypoint == "older-queue-retry":
                return str(ReviewQueueService().create_task_for_pair(tx, older_id).id)
            return _submit_pair_lifecycle(tx, tx.get(type(maker), maker_id), candidate_id=candidate_id).task_id

    ids = _interleave_sqlite_writers(session.get_bind(), queue_first, retry, paused, release)
    assert ids[0] == ids[1]
    task, = _active_pair_review_tasks(session)
    assert task.candidate_pair_id == candidate_id
    assert session.query(ReviewTask).count() == 1


def test_ai31_02_concurrent_refresh_supersedes_previous_proposal(snapshot_db, snapshot_reviewers, monkeypatch):
    session = snapshot_db
    maker, checker = snapshot_reviewers
    maker_id = maker.id
    original_id = _snapshot_persist(session, *_snapshot_inputs(session)).id
    task_id = ReviewQueueService().create_task_for_pair(session, original_id).id
    current_id = _snapshot_persist(session, *_snapshot_inputs(session)).id
    sessions = sessionmaker(bind=session.get_bind(), autoflush=False)
    paused, release = Event(), Event()
    original_audit = ProposalService._record_audit

    def hold_submission(service, session, **values):
        if values["event_type"] == "PROPOSAL_SUBMITTED":
            paused.set()
            assert release.wait(10)
        return original_audit(service, session, **values)

    monkeypatch.setattr(ProposalService, "_record_audit", hold_submission)

    def submit_old():
        with sessions() as tx:
            return _submit_pair_lifecycle(tx, tx.get(type(maker), maker_id), task_id=task_id)

    def refresh():
        with sessions() as tx:
            return ReviewQueueService().create_task_for_pair(tx, current_id).id

    old, refreshed_id = _interleave_sqlite_writers(session.get_bind(), submit_old, refresh, paused, release)
    assert refreshed_id == task_id
    assert old.candidate_pair_id == str(original_id)
    assert ProposalService().get_active_proposal(session, task_id) is None
    with pytest.raises(RuntimeError, match="no longer active"):
        _adjudicate_pair_lifecycle(session, checker, old, AdjudicationAction.APPROVE)
    fresh = _submit_pair_lifecycle(session, maker, candidate_id=current_id)
    assert fresh.task_id == old.task_id and fresh.candidate_pair_id == str(current_id)
    assert len(_active_pair_review_tasks(session)) == 1
    assert session.query(ReviewDecision).count() == 0
    _assert_no_activation(session)


def test_act_snap_10(snapshot_db):
    _snapshot_intake(snapshot_db, "CRM_A", "Acme Singleton V2")
    activator = CanonicalActivationService()
    assert activator.activate_singletons(snapshot_db, "ACCOUNT").total_singletons_activated == 2
    snapshot_db.commit()
    expected = _snapshot_version_map(_snapshot_inputs(snapshot_db))
    assert {row.source_record_id: row.source_record_version_id
            for row in snapshot_db.query(CanonicalMembership)} == expected
    assert all(row.review_decision_id is None for row in snapshot_db.query(CanonicalMembership))
    assert activator.activate_singletons(snapshot_db, "ACCOUNT").total_singletons_activated == 0


def test_act_snap_11(snapshot_db, snapshot_reviewers):
    pair = _snapshot_persist(snapshot_db, *_snapshot_inputs(snapshot_db))
    decision = _snapshot_approve(snapshot_db, pair, snapshot_reviewers)
    service = CanonicalActivationService()
    first = service.activate_from_decision(snapshot_db, decision)[0]
    snapshot_db.commit()
    count = snapshot_db.query(AuditEvent).count()
    replay = service.activate_from_decision(snapshot_db, decision)[0]
    assert first.membership_ids == replay.membership_ids
    assert first.canonical_entity_id == replay.canonical_entity_id
    assert snapshot_db.query(AuditEvent).count() == count
    assert snapshot_db.query(CanonicalMembership).count() == 2


def test_act_snap_12(snapshot_db, snapshot_reviewers, monkeypatch):
    pair = _snapshot_persist(snapshot_db, *_snapshot_inputs(snapshot_db))
    decision = _snapshot_approve(snapshot_db, pair, snapshot_reviewers)
    service = CanonicalActivationService()
    count = snapshot_db.query(AuditEvent).count()

    def fail_after_memberships(**kwargs):
        kwargs["session"].flush()
        assert kwargs["session"].query(CanonicalMembership).count() == 2
        raise RuntimeError("injected activation audit error")

    monkeypatch.setattr(service, "_log_audit_event", fail_after_memberships)
    with pytest.raises(RuntimeError, match="injected activation audit error"):
        service.activate_from_decision(snapshot_db, decision)
    snapshot_db.commit()
    _assert_no_activation(snapshot_db)
    assert snapshot_db.query(AuditEvent).count() == count


def test_act_snap_13(snapshot_db, snapshot_reviewers, monkeypatch, migrated_db):
    db_path, _, _ = migrated_db
    pair = _snapshot_persist(snapshot_db, *_snapshot_inputs(snapshot_db))
    decision = _snapshot_approve(snapshot_db, pair, snapshot_reviewers)
    service = CanonicalActivationService()
    old_versions = _pair_version_map(pair)
    validate = service._validate_reviewed_versions
    writer_engine = _build_sqlite_engine(db_path, timeout=0.05)
    attempted = []

    def attempt_update_after_validation(session, versions, entity_type):
        validate(session, versions, entity_type)
        with sessionmaker(bind=writer_engine)() as writer:
            with pytest.raises(OperationalError, match="database is locked"):
                _snapshot_intake(writer, "CRM_A", "Racing V2")
            attempted.append(True)

    try:
        monkeypatch.setattr(service, "_validate_reviewed_versions", attempt_update_after_validation)
        service.activate_from_decision(snapshot_db, decision)
        snapshot_db.commit()
        with sessionmaker(bind=writer_engine)() as writer:
            changed_record, new_version = _snapshot_intake(writer, "CRM_A", "Racing V2")
        assert attempted == [True]
        assert new_version != old_versions[changed_record]
        assert {row.source_record_id: row.source_record_version_id
                for row in snapshot_db.query(CanonicalMembership)} == old_versions
    finally:
        writer_engine.dispose()


def _gold_fixture(session, sources):
    """Set up a membership-scoped Golden Record test without an approval dependency."""
    entity = CanonicalEntity(canonical_code=f"GOLD-{uuid.uuid4().hex}", entity_type="ACCOUNT")
    session.add(entity)
    session.flush()
    session.add_all(CanonicalMembership(
        canonical_entity_id=entity.id, source_record_id=record, source_record_version_id=version,
        entity_type="ACCOUNT", status="USABLE",
    ) for record, version in sources)
    session.commit()
    return entity.id


def _gold_name(session, entity_id, *, current=True):
    return session.query(CanonicalField).filter_by(
        canonical_entity_id=entity_id, field_name="legal_name", is_current=current,
    ).one()


def _gold_provenance(session, value):
    return session.query(CanonicalFieldProvenance).filter_by(canonical_field_id=value.id).one()


def test_gold_snap_01(snapshot_db):
    source = _snapshot_intake(snapshot_db, "CRM_A", "Acme Alpha")
    entity = _gold_fixture(snapshot_db, [source])
    summary = GoldenRecordService().consolidate_entity(snapshot_db, entity)
    name = _gold_name(snapshot_db, entity)
    proof = _gold_provenance(snapshot_db, name)
    assert summary.fields_consolidated["legal_name"] == name.field_value == "Acme Alpha"
    assert (proof.source_record_id, proof.source_record_version_id, proof.source_field_name) == (*source, "legal_name")
    assert name.review_decision_id is None


def test_gold_snap_02(snapshot_db):
    record, v1 = _snapshot_intake(snapshot_db, "CRM_A", "Acme Alpha")
    entity = _gold_fixture(snapshot_db, [(record, v1)])
    _, v2 = _snapshot_intake(snapshot_db, "CRM_A", "Acme Live V2")
    GoldenRecordService().consolidate_entity(snapshot_db, entity)
    name = _gold_name(snapshot_db, entity)
    assert v2 != v1
    assert name.field_value == "Acme Alpha"
    assert _gold_provenance(snapshot_db, name).source_record_version_id == v1


def test_gold_snap_03(snapshot_db):
    source_a = _snapshot_intake(snapshot_db, "CRM_A", "Acme Alpha")
    source_b = _snapshot_intake(snapshot_db, "CRM_B", "Acme Beta")
    entity = _gold_fixture(snapshot_db, [source_a, source_b])
    GoldenRecordService().consolidate_entity(snapshot_db, entity)
    name = _gold_name(snapshot_db, entity)
    assert name.field_value == "Acme Alpha"
    assert {item["source_system"]: (item["value"], item["source_record_version_id"], item["source_field_name"])
            for item in name.competing_values} == {
        "CRM_A": ("Acme Alpha", str(source_a[1]), "legal_name"),
        "CRM_B": ("Acme Beta", str(source_b[1]), "legal_name"),
    }


def test_gold_snap_04(snapshot_db):
    source_a = _snapshot_intake(snapshot_db, "CRM_A", "Acme Alpha")
    source_b = _snapshot_intake(snapshot_db, "CRM_B", "Acme Alpha")
    entity = _gold_fixture(snapshot_db, [source_a, source_b])
    GoldenRecordService().consolidate_entity(snapshot_db, entity)
    previous = _gold_name(snapshot_db, entity)
    old_provenance = _gold_provenance(snapshot_db, previous).id
    snapshot_db.commit()
    priority = FieldConsolidationPolicy(field_name="legal_name", source_priority_weights={"CRM_A": 10, "CRM_B": 20})
    GoldenRecordService(policies={"legal_name": priority}).consolidate_entity(snapshot_db, entity)
    current = _gold_name(snapshot_db, entity)
    assert not previous.is_current and previous.id != current.id
    assert previous.field_value == current.field_value == "Acme Alpha"
    assert snapshot_db.get(CanonicalFieldProvenance, old_provenance).source_record_id == source_a[0]
    assert _gold_provenance(snapshot_db, current).source_record_id == source_b[0]
    assert previous.valid_to == current.valid_from


def test_gold_snap_05(snapshot_db):
    first = _snapshot_intake(snapshot_db, "CRM_A", "Acme Alpha")
    entity = _gold_fixture(snapshot_db, [first])
    service = GoldenRecordService()
    service.consolidate_entity(snapshot_db, entity)
    old_field = _gold_name(snapshot_db, entity)
    snapshot_db.commit()
    record, v2 = _snapshot_intake(snapshot_db, "CRM_A", "Acme Alpha", phone="02838882222")
    old_member = snapshot_db.query(CanonicalMembership).filter_by(canonical_entity_id=entity).one()
    old_member.valid_to = datetime.now(timezone.utc)
    old_member.status = "SUPERSEDED"
    snapshot_db.flush()
    snapshot_db.add(CanonicalMembership(canonical_entity_id=entity, source_record_id=record,
                                        source_record_version_id=v2, entity_type="ACCOUNT"))
    snapshot_db.commit()
    service.consolidate_entity(snapshot_db, entity)
    new_field = _gold_name(snapshot_db, entity)
    assert new_field.id != old_field.id
    assert new_field.field_value == old_field.field_value
    assert _gold_provenance(snapshot_db, old_field).source_record_version_id == first[1]
    assert _gold_provenance(snapshot_db, new_field).source_record_version_id == v2 != first[1]


def test_gold_snap_06(snapshot_db):
    source = _snapshot_intake(snapshot_db, "CRM_A", "Acme Alpha")
    entity = _gold_fixture(snapshot_db, [source])
    GoldenRecordService().consolidate_entity(snapshot_db, entity)
    original = _gold_name(snapshot_db, entity)
    snapshot_db.commit()
    latest = FieldConsolidationPolicy(field_name="legal_name", strategy=GoldenRecordStrategy.LATEST_VALID_VALUE)
    GoldenRecordService(policies={"legal_name": latest}).consolidate_entity(snapshot_db, entity)
    assert original.precedence_rule == "SOURCE_PRIORITY"
    assert not original.is_current
    assert _gold_name(snapshot_db, entity).precedence_rule == "LATEST_VALID_VALUE"
    tax = snapshot_db.query(CanonicalField).filter_by(canonical_entity_id=entity, field_name="tax_code", is_current=True).one()
    assert tax.precedence_rule == "SOURCE_PRIORITY"
    assert tax.field_value == "0312345678"


@pytest.mark.parametrize("wrong_owner", [False, True], ids=["GOLD-SNAP-07", "GOLD-SNAP-08"])
def test_gold_snap_skip_unverified_membership(snapshot_db, wrong_owner, caplog):
    a, _ = _snapshot_intake(snapshot_db, "CRM_A", "Acme Alpha")
    _, v_b = _snapshot_intake(snapshot_db, "CRM_B", "Acme Beta")
    entity = _gold_fixture(snapshot_db, [(a, v_b if wrong_owner else None)])
    summary = GoldenRecordService().consolidate_entity(snapshot_db, entity)
    assert summary.fields_consolidated == {}
    assert snapshot_db.query(CanonicalField).count() == 0
    assert snapshot_db.query(CanonicalFieldProvenance).count() == 0
    assert "missing or mismatched source snapshot" in caplog.text


def test_gold_snap_09(snapshot_db):
    source = _snapshot_intake(snapshot_db, "CRM_A", "Acme Alpha")
    entity = _gold_fixture(snapshot_db, [source])
    service = GoldenRecordService()
    first = service.consolidate_entity(snapshot_db, entity)
    saved_id = _gold_name(snapshot_db, entity).id
    snapshot_db.commit()
    counts = [snapshot_db.query(model).count() for model in (CanonicalField, CanonicalFieldProvenance, AuditEvent)]
    second = service.consolidate_entity(snapshot_db, entity)
    assert second.fields_consolidated == first.fields_consolidated
    assert second.provenance_records_created == 0
    assert _gold_name(snapshot_db, entity).id == saved_id
    assert counts == [snapshot_db.query(model).count() for model in (CanonicalField, CanonicalFieldProvenance, AuditEvent)]


def test_gold_snap_10(snapshot_db):
    source = _snapshot_intake(snapshot_db, "CRM_A", "Acme Alpha")
    entity = _gold_fixture(snapshot_db, [source])
    service = GoldenRecordService()
    service.consolidate_entity(snapshot_db, entity)
    snapshot_db.commit()
    snapshot_db.add(CanonicalField(
        canonical_entity_id=entity, field_name="legal_name", field_value="Historical duplicate", is_current=True,
    ))
    snapshot_db.commit()
    with pytest.raises(MultipleResultsFound):
        service.consolidate_entity(snapshot_db, entity)
    assert snapshot_db.query(CanonicalField).filter_by(
        canonical_entity_id=entity, field_name="legal_name", is_current=True,
    ).count() == 2
    assert snapshot_db.query(AuditEvent).filter_by(event_type="GOLDEN_FIELD_REVISION").count() == 1


def test_gold_snap_11(snapshot_db):
    source_a = _snapshot_intake(snapshot_db, "CRM_A", "Acme Alpha")
    source_b = _snapshot_intake(snapshot_db, "CRM_B", "Acme Beta")
    entity = _gold_fixture(snapshot_db, [source_a, source_b])
    GoldenRecordService().consolidate_entity(snapshot_db, entity)
    old_id = _gold_name(snapshot_db, entity).id
    snapshot_db.commit()
    counts = [snapshot_db.query(model).count() for model in (CanonicalField, CanonicalFieldProvenance, AuditEvent)]

    def fail_provenance(session, flush_context, instances):
        if any(isinstance(model, CanonicalFieldProvenance) for model in session.new):
            raise RuntimeError("injected Golden provenance error")

    event.listen(snapshot_db, "before_flush", fail_provenance)
    try:
        priority = FieldConsolidationPolicy(field_name="legal_name", source_priority_weights={"CRM_A": 20, "CRM_B": 50})
        with pytest.raises(RuntimeError, match="injected Golden provenance error"):
            GoldenRecordService(policies={"legal_name": priority}).consolidate_entity(snapshot_db, entity)
        snapshot_db.commit()
    finally:
        event.remove(snapshot_db, "before_flush", fail_provenance)
    name = _gold_name(snapshot_db, entity)
    assert name.id == old_id and name.valid_to is None
    assert _gold_provenance(snapshot_db, name).source_record_version_id == source_a[1]
    assert counts == [snapshot_db.query(model).count() for model in (CanonicalField, CanonicalFieldProvenance, AuditEvent)]


def test_end_to_end_snapshot_lineage(snapshot_db, snapshot_reviewers):
    original = _snapshot_inputs(snapshot_db)
    v1 = _snapshot_version_map(original)

    def advance_a_during_matching(packages):
        assert packages[0].left_source_record_version_id in v1.values()
        with sessionmaker(bind=snapshot_db.bind)() as intake_session:
            record, new_version = _snapshot_intake(intake_session, "CRM_A", "Acme Alpha V2")
            assert new_version != v1[record]

    stale = _snapshot_match(snapshot_db, original, before_persist=advance_a_during_matching)
    stored_evidence = {row.id: (row.provenance, row.left_raw_value, row.right_raw_value)
                       for row in snapshot_db.query(CandidatePairEvidence).filter_by(candidate_pair_id=stale.id)}
    assert _pair_version_map(stale) == v1
    with pytest.raises(RuntimeError, match="SourceRecordVersion changed after Matching"):
        _snapshot_submit(snapshot_db, stale, snapshot_reviewers[0])
    stale_task = snapshot_db.query(ReviewTask).filter_by(candidate_pair_id=stale.id).one()
    assert stale_task.status == "OPEN"
    assert snapshot_db.query(AuditEvent).filter_by(event_type="PROPOSAL_SUBMITTED").count() == 0
    assert snapshot_db.query(ReviewDecision).count() == 0

    # A historical approval persisted before the freshness guard must still fail activation.
    stale_decision = _seed_historical_snapshot_approval(snapshot_db, stale, snapshot_reviewers)
    activation = CanonicalActivationService()
    with pytest.raises(ValueError, match="no longer current"):
        activation.activate_from_decision(snapshot_db, stale_decision)
    _assert_no_activation(snapshot_db)
    snapshot_db.rollback()

    fresh_inputs = _snapshot_inputs(snapshot_db)
    fresh = _snapshot_match(snapshot_db, fresh_inputs)
    version_a = next(uuid.UUID(str(item.version_id)) for item in fresh_inputs if item.source_system_code == "CRM_A")
    fresh_decision = _snapshot_approve(snapshot_db, fresh, snapshot_reviewers)
    entity = activation.activate_from_decision(snapshot_db, fresh_decision)[0].canonical_entity_id
    entity = uuid.UUID(entity)
    snapshot_db.commit()
    assert {row.source_record_id: row.source_record_version_id
            for row in snapshot_db.query(CanonicalMembership)} == _snapshot_version_map(fresh_inputs)
    gold = GoldenRecordService()
    gold.consolidate_entity(snapshot_db, entity)
    golden = _gold_name(snapshot_db, entity)
    provenance = _gold_provenance(snapshot_db, golden)
    golden_id, proof_id = golden.id, provenance.id
    assert golden.field_value == "Acme Alpha V2"
    assert golden.review_decision_id == fresh_decision
    assert provenance.source_record_version_id == version_a
    snapshot_db.commit()

    scored_raw = snapshot_db.get(SourceRecordVersion, version_a).raw_payload.copy()
    reviewed = approved_snapshot(snapshot_db, fresh_decision)
    assert reviewed.versions == _pair_version_map(fresh)
    is_postgresql = snapshot_db.get_bind().dialect.name == "postgresql"
    error_type = InternalError if is_postgresql else IntegrityError
    with pytest.raises(error_type) as rejected, snapshot_db.begin_nested():
        snapshot_db.get(SourceRecordVersion, version_a).raw_payload = {"legal_name": "Forbidden"}
        snapshot_db.flush()
    assert "IMMUTABILITY_VIOLATION: source_record_versions.raw_payload cannot be changed" in str(rejected.value.orig)
    if is_postgresql:
        assert rejected.value.orig.pgcode == "P0001"
    persisted_version = snapshot_db.get(SourceRecordVersion, version_a)
    assert persisted_version.id == version_a and persisted_version.raw_payload == scored_raw
    assert approved_snapshot(snapshot_db, fresh_decision) == reviewed
    assert _pair_version_map(fresh) == reviewed.versions

    record_a, v3 = _snapshot_intake(snapshot_db, "CRM_A", "Acme Alpha V3")
    assert v3 != version_a
    assert {row.raw_payload["legal_name"] for row in snapshot_db.query(SourceRecordVersion)
            .filter_by(source_record_id=record_a)} == {"Acme Alpha", "Acme Alpha V2", "Acme Alpha V3"}
    assert gold.consolidate_entity(snapshot_db, entity).provenance_records_created == 0
    assert _gold_name(snapshot_db, entity).id == golden_id
    assert snapshot_db.get(CanonicalFieldProvenance, proof_id).source_record_version_id == version_a
    assert _pair_version_map(stale) == v1
    assert {row.id: (row.provenance, row.left_raw_value, row.right_raw_value)
            for row in snapshot_db.query(CandidatePairEvidence).filter_by(candidate_pair_id=stale.id)} == stored_evidence
    assert snapshot_db.get(ReviewDecision, stale_decision).status == "APPROVED"


def _defer_action(session, task, actor, action=AdjudicationAction.DEFER, proposal=None, reason="Need supporting evidence."):
    return ApprovalService().adjudicate_task(session, AdjudicationRequest(
        task_id=str(task), action=action, adjudication_notes=reason,
        rejection_reason="Insufficient evidence of duplicate identity." if action == AdjudicationAction.REJECT else None,
    ), str(actor.id), actor.username, expected_proposal_id=proposal)


def _resume_task(session, task, maker, rationale="Reviewed the additional evidence."):
    return ProposalService().submit_proposal(session, ProposalSubmissionRequest(
        task_id=str(task), decision_type=ProposalDecisionType.DUPLICATE, decision_rationale=rationale,
        evidence_snapshot={"submitted_by_client": True},
    ), str(maker.id), maker.username)


@pytest.fixture
def review_in_progress(snapshot_db, snapshot_reviewers):
    pair = _snapshot_persist(snapshot_db, *_snapshot_inputs(snapshot_db))
    maker, checker = snapshot_reviewers
    task = _snapshot_submit(snapshot_db, pair, maker)
    return task, maker, checker


def _defer_events(session, task):
    return session.query(AuditEvent).filter_by(
        target_entity_type="review_tasks", target_entity_id=str(task), event_type="REVIEW_DEFERRED",
    ).order_by(AuditEvent.created_at).all()


def test_def_01_02_03_audit_and_no_final_decision(snapshot_db, review_in_progress):
    task, maker, checker = review_in_progress
    original = ProposalService().get_active_proposal(snapshot_db, task)
    assert _defer_action(snapshot_db, task, checker).decision_id is None
    audit, = _defer_events(snapshot_db, task)
    assert audit.actor_id == checker.id and audit.previous_event_hash
    assert audit.details_payload == {
        "task_id": str(task), "task_code": original.task_code, "proposal_id": original.proposal_id,
        "proposed_by": str(maker.id), "reason": "Need supporting evidence.",
        "deferred_at": snapshot_db.get(ReviewTask, task).updated_at.isoformat(),
        "previous_status": "IN_PROGRESS", "status": "DEFERRED",
        "reviewed_snapshot": original.reviewed_snapshot.model_dump(mode="json"),
    }
    assert snapshot_db.query(ReviewDecision).count() == 0
    assert ProposalService().get_active_proposal(snapshot_db, task) is None
    _assert_no_activation(snapshot_db)


def test_def_04_requires_reason(snapshot_db, review_in_progress):
    task, _, checker = review_in_progress
    with pytest.raises(ValueError, match="reason"):
        _defer_action(snapshot_db, task, checker, reason="   ")
    assert snapshot_db.get(ReviewTask, task).status == "IN_PROGRESS"
    assert _defer_events(snapshot_db, task) == []


def test_def_05_06_enforces_roles_and_independent_checker(snapshot_db, review_in_progress):
    task, maker, checker = review_in_progress
    outsider = User(username="no_review_role", email="no_role@example.com", password_hash="fixture",
                    full_name="Synthetic Reader", is_active=True)
    snapshot_db.add(outsider)
    snapshot_db.commit()
    with pytest.raises(PermissionError, match="lacks required role"):
        _defer_action(snapshot_db, task, outsider)
    _grant_approver_role(snapshot_db, maker)
    with pytest.raises(PermissionError, match="Self-approval"):
        _defer_action(snapshot_db, task, maker)
    _defer_action(snapshot_db, task, checker)
    with pytest.raises(PermissionError, match="lacks required role"):
        _resume_task(snapshot_db, task, outsider)
    snapshot_db.rollback()
    assert snapshot_db.get(ReviewTask, task).status == "DEFERRED"


def test_def_07_08_09_resume_new_proposal_approve(snapshot_db, review_in_progress):
    task, maker, checker = review_in_progress
    old = ProposalService().get_active_proposal(snapshot_db, task)
    _defer_action(snapshot_db, task, checker)
    queued = ReviewQueueService()
    with pytest.raises(RuntimeError, match="updated proposal"):
        queued.assign_task(snapshot_db, task, maker.id, maker.username)
    with pytest.raises(RuntimeError, match="updated proposal"):
        queued.release_task(snapshot_db, task, maker.username, actor_user_id=maker.id)
    snapshot_db.rollback()
    new = _resume_task(snapshot_db, task, maker)
    assert new.proposal_id != old.proposal_id
    assert snapshot_db.get(ReviewTask, task).status == "IN_PROGRESS"
    _assert_no_activation(snapshot_db)
    result = _defer_action(snapshot_db, task, checker, AdjudicationAction.APPROVE, new.proposal_id)
    decision = snapshot_db.get(ReviewDecision, uuid.UUID(result.decision_id))
    assert "submitted_by_client" not in decision.evidence_snapshot
    assert decision.evidence_snapshot["snapshot_fingerprint"] == new.evidence_snapshot["snapshot_fingerprint"]
    assert decision.approved_by == checker.id and decision.proposed_by == maker.id
    approval = snapshot_db.query(AuditEvent).filter_by(
        event_type="DECISION_APPROVED", target_entity_id=result.decision_id,
    ).one()
    assert approval.details_payload["proposal_id"] == new.proposal_id
    assert approval.details_payload["reviewed_snapshot"] == old.reviewed_snapshot.model_dump(mode="json")
    _assert_no_activation(snapshot_db)


def test_def_10_reject_after_resume(snapshot_db, review_in_progress):
    task, maker, checker = review_in_progress
    _defer_action(snapshot_db, task, checker)
    proposal = _resume_task(snapshot_db, task, maker)
    result = _defer_action(snapshot_db, task, checker, AdjudicationAction.REJECT, proposal.proposal_id)
    assert result.status == "REJECTED"
    assert snapshot_db.query(ReviewDecision).filter_by(review_task_id=task).count() == 1
    _assert_no_activation(snapshot_db)


def test_def_11_multiple_deferrals_preserve_audit(snapshot_db, review_in_progress):
    task, maker, checker = review_in_progress
    old_id = ProposalService().get_active_proposal(snapshot_db, task).proposal_id
    _defer_action(snapshot_db, task, checker)
    first_event = _defer_events(snapshot_db, task)[0]
    first_hash = first_event.event_hash
    new = _resume_task(snapshot_db, task, maker)
    _defer_action(snapshot_db, task, checker, proposal=new.proposal_id, reason="Need independent verification.")
    history = _defer_events(snapshot_db, task)
    assert [(row.details_payload["proposal_id"], row.details_payload["reason"]) for row in history] == [
        (old_id, "Need supporting evidence."), (new.proposal_id, "Need independent verification."),
    ]
    assert history[0].event_hash == first_hash
    assert snapshot_db.query(ReviewDecision).count() == 0


def test_def_12_rejects_stale_resume(snapshot_db, review_in_progress):
    task, maker, checker = review_in_progress
    _defer_action(snapshot_db, task, checker)
    _snapshot_intake(snapshot_db, "CRM_A", "Changed while review was deferred")
    with pytest.raises(RuntimeError, match="SourceRecordVersion changed after Matching"):
        _resume_task(snapshot_db, task, maker)
    assert snapshot_db.get(ReviewTask, task).status == "DEFERRED"
    assert snapshot_db.query(ReviewDecision).count() == 0
    _assert_no_activation(snapshot_db)


def test_def_13_cannot_adjudicate_old_proposal(snapshot_db, review_in_progress):
    task, maker, checker = review_in_progress
    old_id = ProposalService().get_active_proposal(snapshot_db, task).proposal_id
    _defer_action(snapshot_db, task, checker)
    _resume_task(snapshot_db, task, maker)
    with pytest.raises(RuntimeError, match="proposal has changed"):
        _defer_action(snapshot_db, task, checker, AdjudicationAction.APPROVE, old_id)
    with pytest.raises(RuntimeError, match="requires the ID"):
        _defer_action(snapshot_db, task, checker, AdjudicationAction.APPROVE)
    assert snapshot_db.query(ReviewDecision).count() == 0


def test_def_14_15_final_and_defer_replay_have_no_extra_effect(snapshot_db, review_in_progress):
    task, maker, checker = review_in_progress
    _defer_action(snapshot_db, task, checker)
    with pytest.raises(RuntimeError, match="must submit a new proposal"):
        _defer_action(snapshot_db, task, checker)
    assert len(_defer_events(snapshot_db, task)) == 1
    new = _resume_task(snapshot_db, task, maker)
    _defer_action(snapshot_db, task, checker, AdjudicationAction.APPROVE, new.proposal_id)
    with pytest.raises(RuntimeError, match="already been resolved"):
        _defer_action(snapshot_db, task, checker, AdjudicationAction.REJECT, new.proposal_id)
    assert snapshot_db.query(ReviewDecision).count() == 1


def test_def_16_concurrent_adjudication(snapshot_db, review_in_progress):
    task, _, checker = review_in_progress
    checker_id = checker.id
    barrier = Barrier(2)
    sessions = sessionmaker(bind=snapshot_db.bind)

    def adjudicate(action):
        with sessions() as session:
            actor = session.get(User, checker_id)
            barrier.wait(timeout=10)
            try:
                return _defer_action(session, task, actor, action).status
            except RuntimeError:
                return "CONFLICT"

    with ThreadPoolExecutor(max_workers=2) as workers:
        results = list(workers.map(adjudicate, (AdjudicationAction.DEFER, AdjudicationAction.APPROVE)))
    assert results.count("CONFLICT") == 1
    assert snapshot_db.query(ReviewDecision).count() + len(_defer_events(snapshot_db, task)) == 1


def test_def_17_defer_rolls_back_on_audit_error(snapshot_db, review_in_progress, monkeypatch):
    task, _, checker = review_in_progress

    def fail_after_state_update(self, session, **values):
        session.flush()
        assert session.get(ReviewTask, task).status == "DEFERRED"
        raise RuntimeError("audit unavailable")

    monkeypatch.setattr(ApprovalService, "_record_audit", fail_after_state_update)
    with pytest.raises(RuntimeError, match="audit unavailable"):
        _defer_action(snapshot_db, task, checker)
    assert snapshot_db.get(ReviewTask, task).status == "IN_PROGRESS"
    assert _defer_events(snapshot_db, task) == []
    assert snapshot_db.query(ReviewDecision).count() == 0


def test_def_18_historical_deferred_decision_is_immutable(snapshot_db, review_in_progress):
    task, maker, checker = review_in_progress
    historic = ReviewDecision(review_task_id=task, decision_type="DUPLICATE", status="DEFERRED",
                              proposed_by=maker.id, approved_by=checker.id,
                              decision_rationale="Legacy defer.", evidence_snapshot={"legacy": True})
    snapshot_db.get(ReviewTask, task).status = "DEFERRED"
    snapshot_db.add(historic)
    snapshot_db.commit()
    legacy_id = historic.id
    with pytest.raises(ValueError, match="historical deferred decision"):
        _resume_task(snapshot_db, task, maker)
    snapshot_db.rollback()
    unchanged = snapshot_db.get(ReviewDecision, legacy_id)
    assert unchanged.status == "DEFERRED" and unchanged.evidence_snapshot == {"legacy": True}
    assert snapshot_db.query(ReviewDecision).count() == 1


@pytest.fixture
def governance_http(snapshot_db):
    from backend.database import get_db
    from main import app

    def session_for_request():
        with sessionmaker(bind=snapshot_db.bind, autoflush=False)() as session:
            yield session

    app.dependency_overrides[get_db] = session_for_request
    try:
        with TestClient(app) as client:
            yield client
    finally:
        app.dependency_overrides.pop(get_db)


def _governance_token(user, role):
    from backend.review.security import create_access_token

    return {"Authorization": "Bearer " + create_access_token(user.id, user.username, roles=[role])}


def _new_http_review_task(session, *, distinct_pair=False):
    if distinct_pair:
        left_id, _ = _snapshot_intake(
            session, "CRM_A", f"HTTP review left {uuid.uuid4().hex}", key=f"http-left-{uuid.uuid4().hex}",
        )
        right_id, _ = _snapshot_intake(
            session, "CRM_B", f"HTTP review right {uuid.uuid4().hex}", key=f"http-right-{uuid.uuid4().hex}",
        )
        inputs = _snapshot_inputs(session)
        left = next(item for item in inputs if item.source_record_id == str(left_id))
        right = next(item for item in inputs if item.source_record_id == str(right_id))
        pair = _snapshot_persist(session, left, right)
    else:
        pair = _snapshot_persist(session, *_snapshot_inputs(session))
    task = ReviewQueueService().create_task_for_pair(session, pair.id)
    session.commit()
    return task.id


@pytest.fixture
def http_review(snapshot_db, snapshot_reviewers):
    maker, checker = snapshot_reviewers
    return (
        _new_http_review_task(snapshot_db),
        _governance_token(maker, "DATA_STEWARD"),
        _governance_token(checker, "APPROVER"),
    )


def _http_submit_proposal(client, task, token, rationale):
    response = client.post(f"/api/review/tasks/{task}/proposal", headers=token, json={
        "task_id": str(task), "decision_type": "DUPLICATE", "decision_rationale": rationale,
    })
    assert response.status_code == 200, response.text
    body = response.json()
    assert str(uuid.UUID(body["proposal_id"])) == body["proposal_id"]
    assert "reviewed_snapshot" not in body
    return body["proposal_id"]


def _http_adjudicate(client, task, token, action, proposal_id=None, **notes):
    body = {"task_id": str(task), "action": action, **notes}
    if proposal_id is not None:
        body["expected_proposal_id"] = proposal_id
    return client.post(f"/api/review/tasks/{task}/adjudicate", headers=token, json=body)


@pytest.fixture
def resumed_http_review(governance_http, http_review):
    task, maker, checker = http_review
    p1 = _http_submit_proposal(governance_http, task, maker, "Evidence reviewed before deferral.")
    deferred = _http_adjudicate(governance_http, task, checker, "DEFER", p1, adjudication_notes="Need evidence.")
    assert deferred.status_code == 200 and deferred.json()["decision_id"] is None
    p2 = _http_submit_proposal(governance_http, task, maker, "Reviewed the additional evidence.")
    return p1, p2


def test_def_19_authenticated_http_compatibility(snapshot_db, http_review, governance_http):
    task, maker, checker = http_review
    url = f"/api/review/tasks/{task}/proposal"
    p1 = _http_submit_proposal(governance_http, task, maker, "Reviewed the initial evidence.")
    assert governance_http.get(url, headers=checker).json()["proposal_id"] == p1
    self_approval = _http_adjudicate(governance_http, task, maker, "DEFER", p1, adjudication_notes="Need evidence.")
    assert self_approval.status_code == 403
    deferred = _http_adjudicate(governance_http, task, checker, "DEFER", p1, adjudication_notes="Need evidence.")
    assert deferred.status_code == 200 and deferred.json()["decision_id"] is None
    assert deferred.json()["status"] == "DEFERRED"
    assert governance_http.get(url, headers=checker).json() is None
    assert snapshot_db.query(ReviewDecision).count() == 0
    _assert_no_activation(snapshot_db)

    p2 = _http_submit_proposal(governance_http, task, maker, "Reviewed the additional evidence.")
    assert p2 != p1
    response = governance_http.get(url, headers=checker)
    assert response.status_code == 200
    assert response.json()["proposal_id"] == p2 and "reviewed_snapshot" not in response.json()
    result = _http_adjudicate(governance_http, task, checker, "APPROVE", p2.upper())
    assert result.status_code == 200 and result.json()["status"] == "APPROVED"
    assert "expected_proposal_id" not in result.json()
    decision = snapshot_db.query(ReviewDecision).filter_by(review_task_id=task).one()
    assert str(decision.id) == result.json()["decision_id"]
    assert decision.proposed_by != decision.approved_by

    pair = snapshot_db.get(CandidatePair, snapshot_db.get(ReviewTask, task).candidate_pair_id)
    approval = snapshot_db.query(AuditEvent).filter_by(
        event_type="DECISION_APPROVED", target_entity_id=str(decision.id),
    ).one()
    assert approval.details_payload["proposal_id"] == p2
    assert approval.details_payload["reviewed_snapshot"] == {
        "target": "pair", "target_id": str(pair.id),
        "versions": {str(record): str(version) for record, version in _pair_version_map(pair).items()},
    }
    defer_audit, = _defer_events(snapshot_db, task)
    assert defer_audit.details_payload["proposal_id"] == p1
    _assert_no_activation(snapshot_db)


def test_http_def_08_16_reject_resumed_proposal_once(snapshot_db, http_review, resumed_http_review, governance_http):
    task, _, checker = http_review
    _, p2 = resumed_http_review
    result = _http_adjudicate(governance_http, task, checker, "REJECT", p2,
                              rejection_reason="The records refer to different entities.")
    assert result.status_code == 200 and result.json()["status"] == "REJECTED"
    replay = _http_adjudicate(governance_http, task, checker, "APPROVE", p2)
    assert replay.status_code == 409
    decision = snapshot_db.query(ReviewDecision).filter_by(review_task_id=task).one()
    assert str(decision.id) == result.json()["decision_id"]
    audit = snapshot_db.query(AuditEvent).filter_by(event_type="DECISION_REJECTED", target_entity_id=str(decision.id)).one()
    assert audit.details_payload["proposal_id"] == p2
    assert snapshot_db.query(AuditEvent).filter_by(event_type="DECISION_APPROVED").count() == 0
    _assert_no_activation(snapshot_db)


@pytest.mark.parametrize("selection", ["deferred", "missing", "other-task", "malformed"],
                         ids=["HTTP-DEF-09", "HTTP-DEF-10", "HTTP-DEF-11", "HTTP-DEF-12"])
def test_http_def_rejects_unbound_proposal(snapshot_db, http_review, resumed_http_review, governance_http, selection):
    task, maker, checker = http_review
    p1, _ = resumed_http_review
    proposal_ids = {"deferred": p1, "missing": None, "malformed": "not-a-uuid"}
    if selection == "other-task":
        other = _new_http_review_task(snapshot_db, distinct_pair=True)
        proposal_ids["other-task"] = _http_submit_proposal(governance_http, other, maker, "Reviewed another task.")
    response = _http_adjudicate(governance_http, task, checker, "APPROVE", proposal_ids[selection])
    if selection == "malformed":
        assert response.status_code == 422
        assert any(item["loc"] == ["body", "expected_proposal_id"] for item in response.json()["detail"])
    else:
        assert response.status_code == 409
        assert ("requires the ID" if selection == "missing" else "proposal has changed") in response.json()["detail"]
    assert snapshot_db.query(ReviewDecision).count() == 0
    assert snapshot_db.query(AuditEvent).filter_by(event_type="DECISION_APPROVED").count() == 0
    _assert_no_activation(snapshot_db)


def test_http_def_13_14_rejects_unauthorized_approval(
    snapshot_db, http_review, resumed_http_review, governance_http, snapshot_reviewers,
):
    task, maker, _ = http_review
    _, p2 = resumed_http_review
    outsider = User(username="http_review_reader", full_name="Synthetic Reader", email="http_reader@example.com",
                    password_hash="fixture", is_active=True)
    snapshot_db.add(outsider)
    snapshot_db.commit()
    _grant_approver_role(snapshot_db, snapshot_reviewers[0])
    response = _http_adjudicate(governance_http, task, maker, "APPROVE", p2)
    assert response.status_code == 403 and "Self-approval" in response.json()["detail"]
    response = _http_adjudicate(governance_http, task, _governance_token(outsider, "VIEWER"), "APPROVE", p2)
    assert response.status_code == 403 and "lacks required role" in response.json()["detail"]
    assert _http_adjudicate(governance_http, task, {}, "APPROVE", p2).status_code == 401
    assert snapshot_db.query(ReviewDecision).count() == 0


def test_http_def_15_legacy_request_on_task_without_deferral(snapshot_db, http_review, governance_http):
    task, maker, checker = http_review
    _http_submit_proposal(governance_http, task, maker, "Reviewed without a deferral.")
    result = _http_adjudicate(governance_http, task, checker, "APPROVE")
    assert result.status_code == 200 and result.json()["status"] == "APPROVED"
    assert snapshot_db.query(ReviewDecision).filter_by(review_task_id=task).count() == 1


def test_http_def_17_concurrent_proposal_replacement(snapshot_db, http_review, governance_http, monkeypatch):
    import backend.review.approval_service as approval_module

    task, maker, checker = http_review
    url = f"/api/review/tasks/{task}/proposal"
    p1 = _http_submit_proposal(governance_http, task, maker, "Reviewed the first proposal.")
    assert governance_http.get(url, headers=checker).json()["proposal_id"] == p1
    replacement_reason = "Replaced while the Checker reviewed the first proposal."
    replacement_written, checker_attempted, finish_replacement = Event(), Event(), Event()
    record_proposal_audit = ProposalService._record_audit
    lock_review_task = approval_module.lock_review_task

    def pause_before_proposal_commit(self, session, **kwargs):
        audit = record_proposal_audit(self, session, **kwargs)
        if kwargs["details"]["decision_rationale"] == replacement_reason:
            replacement_written.set()
            assert finish_replacement.wait(10)
        return audit

    def signal_lock_attempt(session, task_id):
        checker_attempted.set()
        return lock_review_task(session, task_id)

    monkeypatch.setattr(ProposalService, "_record_audit", pause_before_proposal_commit)
    monkeypatch.setattr(approval_module, "lock_review_task", signal_lock_attempt)
    with ThreadPoolExecutor(max_workers=2) as workers:
        maker_request = workers.submit(_http_submit_proposal, governance_http, task, maker, replacement_reason)
        try:
            assert replacement_written.wait(10)
            checker_request = workers.submit(_http_adjudicate, governance_http, task, checker, "APPROVE", p1)
            assert checker_attempted.wait(10)
        finally:
            finish_replacement.set()
        p2 = maker_request.result(timeout=10)
        response = checker_request.result(timeout=10)
    assert p2 != p1 and response.status_code == 409
    assert "proposal has changed" in response.json()["detail"]
    assert governance_http.get(url, headers=checker).json()["proposal_id"] == p2
    assert snapshot_db.query(ReviewDecision).count() == 0
    assert snapshot_db.query(AuditEvent).filter_by(event_type="DECISION_APPROVED").count() == 0
    _assert_no_activation(snapshot_db)


def test_http_def_concurrent_defer_approve_reject(snapshot_db, http_review, resumed_http_review, governance_http):
    task, _, checker = http_review
    p1, p2 = resumed_http_review
    barrier = Barrier(3)

    def adjudicate(action):
        barrier.wait(timeout=10)
        return _http_adjudicate(governance_http, task, checker, action, p2, adjudication_notes="Need evidence.",
                                rejection_reason="The records refer to different entities.")

    with ThreadPoolExecutor(max_workers=3) as workers:
        responses = list(workers.map(adjudicate, ("DEFER", "APPROVE", "REJECT")))
    assert sorted(result.status_code for result in responses) == [200, 409, 409]
    winner = next(result.json() for result in responses if result.status_code == 200)
    events = _defer_events(snapshot_db, task)
    assert events[0].details_payload["proposal_id"] == p1
    assert len(events) == (2 if winner["status"] == "DEFERRED" else 1)
    decisions = snapshot_db.query(ReviewDecision).filter_by(review_task_id=task).all()
    if winner["status"] == "DEFERRED":
        assert not decisions and events[1].details_payload["proposal_id"] == p2
    else:
        assert len(decisions) == 1 and str(decisions[0].id) == winner["decision_id"]
        audit = snapshot_db.query(AuditEvent).filter_by(target_entity_id=winner["decision_id"]).one()
        assert audit.details_payload["proposal_id"] == p2
    _assert_no_activation(snapshot_db)


def test_http_def_18_activation_rejects_snapshot_that_became_stale(snapshot_db, http_review,
                                                                    resumed_http_review, governance_http):
    task, _, checker = http_review
    _, p2 = resumed_http_review
    result = _http_adjudicate(governance_http, task, checker, "APPROVE", p2)
    assert result.status_code == 200
    decision_id = uuid.UUID(result.json()["decision_id"])
    _snapshot_intake(snapshot_db, "CRM_A", "Changed after HTTP approval.")
    with pytest.raises(ValueError, match="no longer current"):
        CanonicalActivationService().activate_from_decision(snapshot_db, decision_id)
    assert snapshot_db.get(ReviewDecision, decision_id).status == "APPROVED"
    _assert_no_activation(snapshot_db)


def test_http_def_20_rolls_back_failed_approval_audit(snapshot_db, http_review, resumed_http_review,
                                                       governance_http, monkeypatch):
    task, _, checker = http_review
    _, p2 = resumed_http_review
    record_audit = ApprovalService._record_audit

    def fail_after_flush(self, session, **kwargs):
        result = record_audit(self, session, **kwargs)
        if kwargs["event_type"] == "DECISION_APPROVED":
            assert session.query(ReviewDecision).filter_by(review_task_id=task).count() == 1
            assert session.query(AuditEvent).filter_by(event_type="DECISION_APPROVED").count() == 1
            raise RuntimeError("Injected approval audit failure")
        return result

    monkeypatch.setattr(ApprovalService, "_record_audit", fail_after_flush)
    response = _http_adjudicate(governance_http, task, checker, "APPROVE", p2)
    assert response.status_code == 409 and response.json()["detail"] == "Injected approval audit failure"
    assert snapshot_db.get(ReviewTask, task).status == "IN_PROGRESS"
    assert snapshot_db.query(ReviewDecision).count() == 0
    assert snapshot_db.query(AuditEvent).filter_by(event_type="DECISION_APPROVED").count() == 0
    assert len(_defer_events(snapshot_db, task)) == 1
    _assert_no_activation(snapshot_db)


def _relationship_candidates(session, contact_company="Acme Beta"):
    contact_report = IntakeService().ingest_csv_file(
        session,
        ("source_key,entity_type,full_name,company_name,phone\n"
         f"REL-C,CONTACT,Synthetic Person,{contact_company},02838881111\n").encode(),
        "CRM_C", entity_type="CONTACT",
    )
    contact = uuid.UUID(contact_report.row_results[0].source_record_id)
    activator = CanonicalActivationService()
    activator.activate_singletons(session, "CONTACT")
    activator.activate_singletons(session, "ACCOUNT")
    session.commit()
    contact_entity = session.query(CanonicalMembership).filter_by(source_record_id=contact).one().canonical_entity_id
    source_accounts = {item.source_system_code: uuid.UUID(item.source_record_id) for item in _snapshot_inputs(session)}
    account_a = session.query(CanonicalMembership).filter_by(source_record_id=source_accounts["CRM_A"]).one()
    account_b = session.query(CanonicalMembership).filter_by(source_record_id=source_accounts["CRM_B"]).one()
    return contact_entity, contact, account_a.canonical_entity_id, account_b.canonical_entity_id


def _relationship_prior(session, from_id, to_id, contact_record, *, rel_type="PERSON_WORKS_FOR_COMPANY",
                        status="ACTIVE", valid_to=None):
    relationship = EntityRelationship(
        from_canonical_id=from_id, to_canonical_id=to_id, from_source_record_id=contact_record,
        relationship_type=rel_type, status=status,
        valid_from=datetime(2026, 12, 1, 8, tzinfo=timezone.utc), valid_to=valid_to,
    )
    session.add(relationship)
    session.commit()
    return relationship.id


def test_rel_01_03_moderate_evidence_is_held(snapshot_db):
    contact, _, _, _ = _relationship_candidates(snapshot_db, "Unrelated organization")
    result, = ContactAccountResolver().resolve_contacts(snapshot_db)
    assert result.resolution_status == "PENDING_REVIEW"
    assert 0.35 <= result.confidence_score < 0.65
    edge = snapshot_db.query(EntityRelationship).filter_by(from_canonical_id=contact).one()
    assert edge.status == "HELD" and edge.review_decision_id is None


def test_rel_02_04_07_08_11_15_preserve_existing_relationships(snapshot_db):
    contact, source, a, b = _relationship_candidates(snapshot_db)
    first = _relationship_prior(snapshot_db, contact, a, source)
    another_type = _relationship_prior(snapshot_db, contact, a, source, rel_type="PERSON_CONTACTS_BRANCH")
    historic = _relationship_prior(snapshot_db, contact, b, source, status="SUPERSEDED",
                                   valid_to=datetime(2026, 12, 2, 8, tzinfo=timezone.utc))
    result, = ContactAccountResolver().resolve_contacts(snapshot_db)
    assert result.confidence_score >= 0.65 and result.resolution_status == "PENDING_REVIEW"
    edges = {row.id: row for row in snapshot_db.query(EntityRelationship)}
    assert len(edges) == 4 and edges[first].status == edges[another_type].status == "ACTIVE"
    assert edges[first].valid_to is None and edges[another_type].valid_to is None
    assert edges[historic].status == "SUPERSEDED"
    assert edges[historic].valid_to == datetime(2026, 12, 2, 8, tzinfo=timezone.utc)
    new = next(row for row in edges.values() if row.status == "HELD")
    assert new.to_canonical_id == b and new.from_canonical_id == contact
    audit = snapshot_db.query(AuditEvent).filter_by(event_type="RELATIONSHIP_HELD", target_entity_id=str(new.id)).one()
    assert audit.details_payload["valid_from"] == new.valid_from.isoformat()
    assert audit.details_payload["from_source_record_id"] == str(source)


def test_rel_12_replay_does_not_duplicate_edges_or_audit(snapshot_db):
    _relationship_candidates(snapshot_db)
    resolver = ContactAccountResolver()
    resolver.resolve_contacts(snapshot_db)
    snapshot_db.commit()
    resolver.resolve_contacts(snapshot_db)
    assert snapshot_db.query(EntityRelationship).count() == 1
    assert snapshot_db.query(AuditEvent).filter_by(event_type="RELATIONSHIP_HELD").count() == 1


def test_rel_13_concurrent_held_proposals_are_idempotent(snapshot_db):
    _relationship_candidates(snapshot_db)
    barrier = Barrier(2)
    sessions = sessionmaker(bind=snapshot_db.bind, autoflush=False)

    def resolve(_):
        with sessions() as session:
            barrier.wait(timeout=10)
            result, = ContactAccountResolver().resolve_contacts(session)
            session.commit()
            return result.resolution_status

    with ThreadPoolExecutor(max_workers=2) as workers:
        assert list(workers.map(resolve, range(2))) == ["PENDING_REVIEW", "PENDING_REVIEW"]
    assert snapshot_db.query(EntityRelationship).filter_by(status="HELD").count() == 1
    assert snapshot_db.query(AuditEvent).filter_by(event_type="RELATIONSHIP_HELD").count() == 1


def test_rel_14_audit_failure_rolls_back_new_held_edge(snapshot_db, monkeypatch):
    contact, source, a, _ = _relationship_candidates(snapshot_db)
    prior = _relationship_prior(snapshot_db, contact, a, source)

    def fail_after_insert(session, relationship, actor_username):
        session.flush()
        assert session.query(EntityRelationship).filter_by(status="HELD").count() == 1
        raise RuntimeError("relationship audit failed")

    monkeypatch.setattr(ContactAccountResolver, "_record_held_audit", staticmethod(fail_after_insert))
    with pytest.raises(RuntimeError, match="relationship audit failed"):
        ContactAccountResolver().resolve_contacts(snapshot_db)
    snapshot_db.commit()
    relationship = snapshot_db.query(EntityRelationship).one()
    assert relationship.id == prior and relationship.status == "ACTIVE" and relationship.valid_to is None
    assert snapshot_db.query(AuditEvent).filter_by(event_type="RELATIONSHIP_HELD").count() == 0


@pytest.mark.parametrize("verb,path", [
    ("POST", "/api/canonical/export"),
    ("GET", "/api/canonical/downloads"),
    ("GET", "/api/canonical/download/account-crosswalk"),
    ("GET", "/api/canonical/download/contact-account-mapping"),
    ("GET", "/api/canonical/download/process-report-pdf"),
    ("GET", "/api/export/crosswalk.csv"),
])
def test_exp_http_is_closed_to_unverified_audiences(governance_http, snapshot_db, snapshot_reviewers, tmp_path, verb, path):
    export_path = tmp_path / "existing-exports"
    export_path.mkdir()
    artifact = export_path / "account_crosswalk_A_B.csv"
    artifact.write_text("synthetic historical file", encoding="utf-8")
    _, checker = snapshot_reviewers
    for headers in ({}, _governance_token(checker, "APPROVER")):
        result = governance_http.request(verb, path, headers=headers, params={
            "export_dir": str(export_path), "permitted_audience": "UNVERIFIED",
        })
        assert result.status_code == 403
        assert "synthetic historical file" not in result.text
    assert artifact.read_text(encoding="utf-8") == "synthetic historical file"
    assert snapshot_db.query(ExportJob).count() == snapshot_db.query(ExportManifestItem).count() == 0


def test_exp_unverified_attempts_leave_jobs_and_artifacts_intact(snapshot_db, snapshot_reviewers, tmp_path):
    _, checker = snapshot_reviewers
    export_dir = tmp_path / "existing-exports"
    export_dir.mkdir()
    artifact = export_dir / "account_crosswalk_A_B.csv"
    artifact.write_bytes(b"historical fixture bytes")
    expected_statuses = {
        "account_ops": ("COMPLETED", "ACCOUNT", "OPS"),
        "contact_ops": ("COMPLETED", "CONTACT", "OPS"),
        "account_qa": ("COMPLETED", "ACCOUNT", "QA"),
        "failed": ("FAILED", "ACCOUNT", "OPS"),
        "pending": ("PROCESSING", "ACCOUNT", "OPS"),
        "historical": ("SUPERSEDED", "ACCOUNT", "OPS"),
    }
    session = snapshot_db
    jobs = {}
    for code, (status, pool, audience) in expected_statuses.items():
        jobs[code] = ExportJob(export_type="OFFICIAL_P2_5_DELIVERABLES", job_code=code, status=status,
                               permitted_audience=audience, filter_criteria={"entity_pool": pool},
                               requested_by=checker.id, unresolved_count=3, file_path=str(artifact))
    session.add_all(jobs.values())
    session.flush()
    jobs["historical"].superseded_by_job_id = jobs["account_ops"].id
    session.commit()
    svc = CanonicalExportService(export_dir)
    for audience in ("OPS", "QA", "*"):
        with pytest.raises(PermissionError, match="permitted audience"):
            svc.execute_complete_export(session, resolution_results=[], job_code="account_ops",
                                        requested_by_id=checker.id, permitted_audience=audience)
    session.expire_all()
    assert session.query(ExportJob).count() == len(expected_statuses)
    assert session.query(ExportManifestItem).count() == 0
    for code, (status, pool, audience) in expected_statuses.items():
        job = jobs[code]
        assert (job.status, job.filter_criteria["entity_pool"], job.permitted_audience) == (status, pool, audience)
        assert job.unresolved_count == 3
        expected_link = jobs["account_ops"].id if code == "historical" else None
        assert job.superseded_by_job_id == expected_link
    assert list(export_dir.iterdir()) == [artifact]
    assert artifact.read_bytes() == b"historical fixture bytes"


def test_end_to_end_governance_services(snapshot_db, review_in_progress, tmp_path):
    task, maker, checker = review_in_progress
    deferral = _defer_action(snapshot_db, task, checker)
    assert deferral.decision_id is None
    _assert_no_activation(snapshot_db)
    fresh = _resume_task(snapshot_db, task, maker)
    decision = _defer_action(snapshot_db, task, checker, AdjudicationAction.APPROVE, fresh.proposal_id)
    activation, = CanonicalActivationService().activate_from_decision(snapshot_db, decision.decision_id)
    entity = uuid.UUID(activation.canonical_entity_id)
    GoldenRecordService().consolidate_entity(snapshot_db, entity)
    field = _gold_name(snapshot_db, entity)
    source = _gold_provenance(snapshot_db, field)
    assert str(field.review_decision_id) == decision.decision_id
    assert snapshot_db.get(SourceRecordVersion, source.source_record_version_id).raw_payload["legal_name"] == field.field_value

    _snapshot_intake(snapshot_db, "CRM_A", "Independent Holdings", key="independent")
    contact, record, _, _ = _relationship_candidates(snapshot_db)
    other = snapshot_db.query(CanonicalMembership).filter(
        CanonicalMembership.canonical_entity_id != entity, CanonicalMembership.entity_type == "ACCOUNT",
    ).one().canonical_entity_id
    active = _relationship_prior(snapshot_db, contact, other, record)
    resolver = ContactAccountResolver()
    resolver.resolve_contacts(snapshot_db)
    resolver.resolve_contacts(snapshot_db)
    assert snapshot_db.get(EntityRelationship, active).status == "ACTIVE"
    assert snapshot_db.query(EntityRelationship).filter_by(from_canonical_id=contact, status="HELD").count() == 1
    with pytest.raises(PermissionError):
        CanonicalExportService(tmp_path / "official").execute_complete_export(snapshot_db)
    snapshot_db.rollback()
    assert snapshot_db.get(EntityRelationship, active).status == "ACTIVE"
    assert snapshot_db.query(EntityRelationship).filter_by(from_canonical_id=contact, status="HELD").count() == 0
    assert snapshot_db.query(ExportJob).count() == 0
    assert len(_defer_events(snapshot_db, task)) == 1
