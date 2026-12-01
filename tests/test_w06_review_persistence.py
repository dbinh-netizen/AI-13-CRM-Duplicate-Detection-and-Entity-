"""W06 Database Verification, Review Decision Persistence & Constraint Test Suite.

Milestone: [W06][DB] Khắc phục sai lệch phiên bản Database và hoàn thiện Review Decision Persistence
Covers:
1. BLK-PM-02: Fresh Alembic migration from <base> -> 0011 (head), 33 core + 3 legacy tables + 5 SQL triggers.
2. PAIR-002: Same source_key across different SourceSystems remains distinct; uq_source_entity_key & CandidatePair mapping.
3. BLK-02: 3-record cluster fixture with candidate edges, conflict evidence (TAX_ID), and BR-01 enforcement.
4. Review Decision Persistence across simulated application restart (dispose engine & re-query) + raw immutability.
5. Constraints & Concurrency: chk_no_self_approval, chk_approved_requires_approver, uq_review_task_decision race condition,
   and W07 Canonical/Temporal schema readiness (zero premature canonical activation).
6. RFP & Walkthrough Principles Completeness (0011): HELD/SUPERSEDED relationships, SUPERSEDED export_jobs + provenance fields,
   DEFERRED review tasks/decisions, source_record_version_id on canonical_memberships & candidate_pairs, and canonical_fields survivorship metadata.
"""

import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from backend.models.access_control import Role, User, UserRole
from backend.models.canonical import CanonicalEntity, CanonicalField, CanonicalMembership, EntityRelationship
from backend.models.governance import AuditEvent, ExportJob
from backend.models.intake import ImportBatch, MatchingRun, SourceRecord, SourceRecordVersion, SourceSystem
from backend.models.matching import CandidatePair, CandidatePairEvidence
from backend.models.review import (
    CandidateCluster,
    CandidateClusterMember,
    ReviewDecision,
    ReviewTask,
)
from backend.review.approval_service import AdjudicationAction, AdjudicationRequest, ApprovalService
from backend.review.proposal_service import ProposalDecisionType, ProposalService, ProposalSubmissionRequest
from backend.review.queue_service import ReviewQueueService


PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _build_sqlite_engine(db_path: Path):
    eng = create_engine(
        f"sqlite:///{db_path.as_posix()}",
        connect_args={"check_same_thread": False},
    )

    @event.listens_for(eng, "connect")
    def _enable_fk(dbapi_connection, connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    return eng


def _run_alembic_upgrade(db_path: Path) -> None:
    alembic_cfg = Config(str(PROJECT_ROOT / "alembic.ini"))
    alembic_cfg.set_main_option("script_location", str(PROJECT_ROOT / "backend" / "alembic"))
    alembic_cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_path.as_posix()}")
    command.upgrade(alembic_cfg, "head")


@pytest.fixture
def migrated_db(tmp_path):
    """Creates a brand-new SQLite database initialized strictly via Alembic migrations (0001 -> 0010)."""
    db_path = tmp_path / "w06_test.db"
    _run_alembic_upgrade(db_path)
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


def test_w06_01_alembic_fresh_migration_to_0011(migrated_db):
    """BLK-PM-02: Verify DB initializes cleanly from base -> 0011 (head) with 37 tables and 5 triggers."""
    _, eng, session = migrated_db
    insp = inspect(eng)
    tables = set(insp.get_table_names())

    # 33 core + 3 legacy + 1 alembic_version = 37
    assert len(tables) == 37
    assert "alembic_version" in tables
    assert {"legacy_source_records", "legacy_candidate_pairs", "legacy_audit_logs"}.issubset(tables)

    rev = session.execute(text("SELECT version_num FROM alembic_version")).scalar()
    assert rev == "0011"

    triggers = {
        row[0]
        for row in session.execute(text("SELECT name FROM sqlite_master WHERE type='trigger'")).fetchall()
    }
    expected_triggers = {
        "trg_source_records_immutable_raw",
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
    with pytest.raises(ValueError, match="Severe Tax ID Conflict Detected"):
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
    """0011: Verify all 6 RFP & Walkthrough Principles DB requirements."""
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


def test_w06_07_backend_services_persist_0011_fields_to_db(migrated_db, tmp_path):
    """Verify all 6 Backend Services actually persist Migration 0011 fields & states into the DB."""
    from backend.canonical.activation_service import CanonicalActivationService
    from backend.canonical.contact_account_resolver import ContactAccountResolver
    from backend.canonical.export_service import CanonicalExportService
    from backend.canonical.golden_record_service import GoldenRecordService
    from backend.matching.blocking_engine import BlockingCandidatePair, BlockingPath, BlockingStrategy
    from backend.matching.matching_run_service import MatchingRunService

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
    match_svc.persist_candidates_and_evidence(session, run.id, [cand], [])

    persisted_pair = session.query(CandidatePair).filter_by(matching_run_id=run.id).first()
    assert persisted_pair is not None
    assert persisted_pair.left_source_record_version_id == l_ver.id
    assert persisted_pair.right_source_record_version_id == r_ver.id

    # 2. ApprovalService persists DEFERRED status + evidence_snapshot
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
    defer_dec = session.query(ReviewDecision).filter_by(id=uuid.UUID(defer_res.decision_id)).first()
    assert defer_dec.status == "DEFERRED"
    assert defer_dec.evidence_snapshot == {"rule_version": "rules-0.1", "tax_match": True}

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

    # 5. ContactAccountResolver persists HELD and transitions prior edge to SUPERSEDED
    contact_ce = CanonicalEntity(canonical_code="CAN-CON-SVC01", entity_type="CONTACT", status="ACTIVE", created_by=approver.id)
    acc2_ce = CanonicalEntity(canonical_code="CAN-ACC-SVC02", entity_type="ACCOUNT", status="ACTIVE", created_by=approver.id)
    session.add_all([contact_ce, acc2_ce])
    session.flush()

    resolver = ContactAccountResolver()
    t1 = datetime(2026, 12, 1, 10, 0, 0, tzinfo=timezone.utc)
    t2 = datetime(2026, 12, 1, 11, 0, 0, tzinfo=timezone.utc)
    resolver._persist_relationship(session, contact_ce.id, canon_id, "PERSON_WORKS_FOR_COMPANY", t1, status="HELD")
    session.flush()
    resolver._persist_relationship(session, contact_ce.id, acc2_ce.id, "PERSON_WORKS_FOR_COMPANY", t2, status="ACTIVE")
    session.commit()

    rels = session.query(EntityRelationship).filter_by(from_canonical_id=contact_ce.id).all()
    assert {r.status for r in rels} == {"SUPERSEDED", "ACTIVE"}

    # 6. CanonicalExportService persists permitted_audience, extraction_at, unresolved_count, and supersedes prior ExportJob
    exp_svc = CanonicalExportService(export_dir=tmp_path / "exports")
    rep1 = exp_svc.execute_complete_export(session, resolution_results=[], permitted_audience="CRM_OPS_TEAM")
    session.commit()
    rep2 = exp_svc.execute_complete_export(session, resolution_results=[], permitted_audience="CRM_OPS_TEAM")
    session.commit()

    job1 = session.query(ExportJob).filter_by(id=uuid.UUID(rep1.export_job_id)).first()
    job2 = session.query(ExportJob).filter_by(id=uuid.UUID(rep2.export_job_id)).first()
    assert job1.status == "SUPERSEDED"
    assert job1.superseded_by_job_id == job2.id
    assert job2.status == "COMPLETED"
    assert job2.permitted_audience == "CRM_OPS_TEAM"
    assert job2.extraction_at is not None
    assert job2.unresolved_count == 0
