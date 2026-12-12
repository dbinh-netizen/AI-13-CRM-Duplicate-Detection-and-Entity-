"""W07 Canonical Entity Registry, Temporal Entity Link & DB/API Reconciliation Test Suite.

Milestone: [W07][DB] Xác minh nền tảng Database & phát triển Canonical Entity Registry
1. Fresh migration <base> -> 0014 (head), 37 tables, 8 total triggers,
   uq_active_canonical_membership partial unique index, chk_canonical_no_self_redirect,
   and 0014 -> 0013 -> 0014 reversibility.
2. Canonical ID stability (independent of mutable attributes) + Entity Link temporal history,
   provenance (source_record_key, source_record_version_id, review_decision_id),
   DB-level single-active membership uniqueness, self-redirect block, and pool isolation.
3. Distinctness (MUST_NOT_MERGE) & Conflicting Identifiers (same_entity_blocked / blocks_same_entity)
   blocking DUPLICATE/MERGE activation.
4. Unauthorized activation (non-APPROVED / self-approval) & stale evidence blocking.
5. Atomic transaction & technical rollback (zero orphan CanonicalEntity/CanonicalMembership on mid-tx failure).
6. DB vs API snapshot reconciliation (source_records, candidate_pairs, evidence, review_tasks/proposals/decisions)
   + restart persistence + raw source immutability triggers (source_records & source_record_versions).
"""

import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from backend.canonical.activation_service import CanonicalActivationService
from backend.database import get_db
from backend.models.access_control import Role, User, UserRole
from backend.models.canonical import CanonicalEntity, CanonicalMembership
from backend.models.governance import AuditEvent
from backend.models.intake import ImportBatch, MatchingRun, SourceRecord, SourceRecordVersion, SourceSystem
from backend.models.matching import CandidatePair, CandidatePairEvidence
from backend.models.review import PairDecisionConstraint, ReviewDecision, ReviewTask
from backend.review.approval_service import AdjudicationAction, AdjudicationRequest, ApprovalService
from backend.review.proposal_service import ProposalDecisionType, ProposalService, ProposalSubmissionRequest
from backend.review.queue_service import ReviewQueueService
from backend.review.security import create_access_token
from main import app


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


@pytest.fixture
def w07_db(tmp_path, sqlite_migrate):
    db_path = tmp_path / "w07_canonical_registry.db"
    sqlite_migrate(db_path, "head", foreign_keys=True)
    eng = _build_sqlite_engine(db_path)
    Session = sessionmaker(autocommit=False, autoflush=False, bind=eng)
    session = Session()
    try:
        yield db_path, eng, session
    finally:
        session.close()
        eng.dispose()


def _seed_users(session):
    steward_role = session.query(Role).filter_by(role_code="DATA_STEWARD").first()
    approver_role = session.query(Role).filter_by(role_code="APPROVER").first()
    steward = User(
        username="steward_w07",
        email="steward_w07@songnhat.vn",
        password_hash="hashed_pw",
        full_name="Steward W07",
        status="ACTIVE",
        is_active=True,
    )
    approver = User(
        username="approver_w07",
        email="approver_w07@songnhat.vn",
        password_hash="hashed_pw",
        full_name="Approver W07",
        status="ACTIVE",
        is_active=True,
    )
    session.add_all([steward, approver])
    session.flush()
    session.add_all([
        UserRole(user_id=steward.id, role_id=steward_role.id),
        UserRole(user_id=approver.id, role_id=approver_role.id),
    ])
    session.flush()
    return steward, approver


def _seed_account_pair_with_versions(session, suffix="01"):
    sys_a = session.query(SourceSystem).filter_by(source_code="CRM_A").first()
    sys_b = session.query(SourceSystem).filter_by(source_code="CRM_B").first()
    batch_a = ImportBatch(
        source_system_id=sys_a.id,
        batch_code=f"W07-BA-{suffix}",
        batch_type="FULL",
        file_name=f"a_{suffix}.csv",
        file_checksum=f"chk-w07-a-{suffix}",
        file_size_bytes=512,
        total_rows_received=1,
        total_rows_valid=1,
        total_rows_quarantined=0,
        total_rows_rejected=0,
        status="COMPLETED",
    )
    batch_b = ImportBatch(
        source_system_id=sys_b.id,
        batch_code=f"W07-BB-{suffix}",
        batch_type="FULL",
        file_name=f"b_{suffix}.csv",
        file_checksum=f"chk-w07-b-{suffix}",
        file_size_bytes=512,
        total_rows_received=1,
        total_rows_valid=1,
        total_rows_quarantined=0,
        total_rows_rejected=0,
        status="COMPLETED",
    )
    session.add_all([batch_a, batch_b])
    session.flush()

    raw_a = {"legal_name": f"Cong ty Song Nhat {suffix}", "tax_id": f"03100000{suffix}", "phone": "02838881111"}
    raw_b = {"legal_name": f"Cty Song Nhat {suffix}", "tax_id": f"03100000{suffix}", "phone": "02838882222"}
    rec_a = SourceRecord(
        source_system_id=sys_a.id,
        entity_type="ACCOUNT",
        source_key=f"W07-A-{suffix}",
        import_batch_id=batch_a.id,
        entity_level="company",
        record_payload=raw_a,
        status="ACTIVE",
    )
    rec_b = SourceRecord(
        source_system_id=sys_b.id,
        entity_type="ACCOUNT",
        source_key=f"W07-B-{suffix}",
        import_batch_id=batch_b.id,
        entity_level="company",
        record_payload=raw_b,
        status="ACTIVE",
    )
    session.add_all([rec_a, rec_b])
    session.flush()

    ver_a = SourceRecordVersion(
        source_record_id=rec_a.id,
        version_number=1,
        import_batch_id=batch_a.id,
        row_anchor_hash=f"w07-anchor-a-{suffix}",
        raw_payload=raw_a,
        checksum=f"w07-sum-a-{suffix}",
        is_current=True,
    )
    ver_b = SourceRecordVersion(
        source_record_id=rec_b.id,
        version_number=1,
        import_batch_id=batch_b.id,
        row_anchor_hash=f"w07-anchor-b-{suffix}",
        raw_payload=raw_b,
        checksum=f"w07-sum-b-{suffix}",
        is_current=True,
    )
    session.add_all([ver_a, ver_b])
    session.flush()

    run = MatchingRun(run_code=f"W07-RUN-{suffix}", entity_pool="ACCOUNT", status="COMPLETED", total_candidates=1)
    session.add(run)
    session.flush()

    if rec_a.id < rec_b.id:
        l_rec, r_rec, l_ver, r_ver = rec_a, rec_b, ver_a, ver_b
    else:
        l_rec, r_rec, l_ver, r_ver = rec_b, rec_a, ver_b, ver_a

    pair = CandidatePair(
        matching_run_id=run.id,
        left_source_record_id=l_rec.id,
        right_source_record_id=r_rec.id,
        left_source_record_version_id=l_ver.id,
        right_source_record_version_id=r_ver.id,
        entity_type="ACCOUNT",
        total_score=95.0,
        decision_tier="HIGH_CONFIDENCE",
        proposed_category="DUPLICATE",
    )
    session.add(pair)
    session.flush()

    ev_prov = f"left={l_ver.id}:right={r_ver.id}"
    ev1 = CandidatePairEvidence(
        candidate_pair_id=pair.id,
        rule_name="EXACT_TAX_ID",
        field_name="TAX_ID",
        left_raw_value=f"03100000{suffix}",
        right_raw_value=f"03100000{suffix}",
        left_normalized_value=f"03100000{suffix}",
        right_normalized_value=f"03100000{suffix}",
        similarity_score=1.0,
        evidence_direction="POSITIVE",
        evidence_weight=0.7,
        method="exact",
        blocks_same_entity=False,
        sufficient_alone=True,
        explanation="Exact 10-digit tax code match.",
        explanation_source="rule_template",
        provenance=ev_prov,
        policy_version="rules-0.1",
    )
    ev2 = CandidatePairEvidence(
        candidate_pair_id=pair.id,
        rule_name="NAME_SIMILARITY",
        field_name="LEGAL_NAME",
        left_raw_value=raw_a["legal_name"],
        right_raw_value=raw_b["legal_name"],
        left_normalized_value=f"song nhat {suffix}",
        right_normalized_value=f"song nhat {suffix}",
        similarity_score=0.92,
        evidence_direction="POSITIVE",
        evidence_weight=0.3,
        method="fuzzy",
        blocks_same_entity=False,
        sufficient_alone=False,
        explanation="High legal name similarity.",
        explanation_source="rule_template",
        provenance=ev_prov,
        policy_version="rules-0.1",
    )
    session.add_all([ev1, ev2])
    session.commit()
    return batch_a, rec_a, rec_b, ver_a, ver_b, pair


def _propose_and_approve(session, steward, approver, pair, decision_type=ProposalDecisionType.DUPLICATE):
    task = ReviewQueueService().create_task_for_pair(session, pair.id)
    session.commit()
    ProposalService().submit_proposal(
        session=session,
        request=ProposalSubmissionRequest(
            task_id=str(task.id),
            decision_type=decision_type,
            decision_rationale="Verified matching tax code and legal name.",
        ),
        proposer_user_id=str(steward.id),
        actor_username=steward.username,
    )
    adj = ApprovalService().adjudicate_task(
        session=session,
        request=AdjudicationRequest(
            task_id=str(task.id),
            action=AdjudicationAction.APPROVE,
            adjudication_notes="Independent approval verified.",
        ),
        approver_user_id=str(approver.id),
        actor_username=approver.username,
    )
    return task, adj


def test_w07_01_fresh_migration_0014_and_reversibility(tmp_path, sqlite_migrate):
    """Verify <base> -> 0014 (head), 37 tables, 8 triggers, constraints & downgrade/upgrade."""
    db_path = tmp_path / "w07_mig.db"
    sqlite_migrate(db_path, "head", foreign_keys=True)
    eng = _build_sqlite_engine(db_path)
    try:
        insp = inspect(eng)
        tables = set(insp.get_table_names())
        assert len(tables) == 37
        assert "canonical_entities" in tables and "canonical_memberships" in tables

        indexes = {idx["name"] for idx in insp.get_indexes("canonical_memberships")}
        assert "uq_active_canonical_membership" in indexes

        with eng.connect() as conn:
            rev = conn.execute(text("SELECT version_num FROM alembic_version")).scalar()
            assert rev == "0014"
            triggers = {
                r[0] for r in conn.execute(text("SELECT name FROM sqlite_master WHERE type='trigger'")).fetchall()
            }
            assert {
                "trg_source_records_immutable_raw",
                "trg_source_record_versions_immutable_raw",
                "trg_review_decisions_no_update",
                "trg_review_decisions_no_delete",
                "trg_audit_events_no_update",
                "trg_audit_events_no_delete",
            "trg_prevent_membership_temporal_overlap_insert",
            "trg_prevent_membership_temporal_overlap_update",
            }.issubset(triggers)
        assert len(triggers) == 8
    finally:
        eng.dispose()

    # Verify reversibility 0014 -> 0013 -> 0014
    sqlite_migrate(db_path, "0013", downgrade=True, foreign_keys=True)
    eng2 = _build_sqlite_engine(db_path)
    try:
        assert "uq_active_canonical_membership" not in {
            idx["name"] for idx in inspect(eng2).get_indexes("canonical_memberships")
        }
        with eng2.connect() as conn:
            assert not {
                "trg_prevent_membership_temporal_overlap_insert",
                "trg_prevent_membership_temporal_overlap_update",
            } & {row[0] for row in conn.execute(text("SELECT name FROM sqlite_master WHERE type='trigger'"))}
    finally:
        eng2.dispose()

    sqlite_migrate(db_path, "head", foreign_keys=True)
    eng3 = _build_sqlite_engine(db_path)
    try:
        assert "uq_active_canonical_membership" in {
            idx["name"] for idx in inspect(eng3).get_indexes("canonical_memberships")
        }
    finally:
        eng3.dispose()


def test_w07_02_canonical_id_stability_and_temporal_entity_link_provenance(w07_db):
    """Verify Canonical ID stability, Entity Link provenance, DB partial unique index, and self-redirect block."""
    _, _, session = w07_db
    steward, approver = _seed_users(session)
    batch_a, rec_a, rec_b, ver_a, ver_b, pair = _seed_account_pair_with_versions(session, suffix="02")
    _, adj = _propose_and_approve(session, steward, approver, pair)

    results = CanonicalActivationService().activate_from_decision(session, adj.decision_id)
    session.commit()
    assert len(results) == 1
    canon_id = uuid.UUID(results[0].canonical_entity_id)
    canon_code = results[0].canonical_code

    # CanonicalEntity ID & code are opaque UUID / CAN-ACC-... (independent of mutable attributes)
    canon = session.get(CanonicalEntity, canon_id)
    assert canon is not None
    assert canon.canonical_code == canon_code
    assert canon.canonical_code.startswith("CAN-ACC-")

    # Entity Link preserves source_record_id, source_record_version_id, review_decision_id, valid_from, status
    links = session.query(CanonicalMembership).filter_by(canonical_entity_id=canon_id).all()
    assert len(links) == 2
    assert {l.source_record_id for l in links} == {rec_a.id, rec_b.id}
    assert {l.source_record_version_id for l in links} == {ver_a.id, ver_b.id}
    assert all(l.review_decision_id == uuid.UUID(adj.decision_id) for l in links)
    assert all(l.status == "USABLE" and l.valid_from is not None and l.valid_to is None for l in links)

    # DB constraint: uq_active_canonical_membership blocks a 2nd simultaneous USABLE active link for rec_a
    second_canon = CanonicalEntity(canonical_code="CAN-ACC-DUPTEST", entity_type="ACCOUNT", status="ACTIVE")
    session.add(second_canon)
    session.flush()
    dup_link = CanonicalMembership(
        canonical_entity_id=second_canon.id,
        source_record_id=rec_a.id,
        source_record_version_id=ver_a.id,
        entity_type="ACCOUNT",
        valid_from=datetime.now(timezone.utc),
        valid_to=None,
        status="USABLE",
    )
    session.add(dup_link)
    with pytest.raises(IntegrityError):
        session.flush()
    session.rollback()

    # DB constraint: chk_canonical_no_self_redirect blocks self-redirect
    canon = session.get(CanonicalEntity, canon_id)
    canon.redirect_to_canonical_id = canon.id
    with pytest.raises(IntegrityError):
        session.flush()
    session.rollback()

    # DB constraint: pool isolation blocks linking ACCOUNT source_record to CONTACT canonical entity
    contact_canon = CanonicalEntity(canonical_code="CAN-CON-ISO01", entity_type="CONTACT", status="ACTIVE")
    session.add(contact_canon)
    session.flush()
    cross_pool_link = CanonicalMembership(
        canonical_entity_id=contact_canon.id,
        source_record_id=rec_a.id,
        source_record_version_id=ver_a.id,
        entity_type="CONTACT",
        valid_from=datetime.now(timezone.utc),
        status="HELD",
    )
    session.add(cross_pool_link)
    with pytest.raises(IntegrityError):
        session.flush()
    session.rollback()

    # Stability: adding a new version of rec_a with changed mutable attributes does NOT change canon_id/canon_code
    ver_a_v2 = SourceRecordVersion(
        source_record_id=rec_a.id,
        version_number=2,
        import_batch_id=batch_a.id,
        row_anchor_hash="w07-anchor-a-02-v2",
        raw_payload={"legal_name": "Cong ty Song Nhat Renamed", "phone": "0999888777"},
        checksum="w07-sum-a-02-v2",
        is_current=True,
    )
    ver_a_old = session.get(SourceRecordVersion, ver_a.id)
    ver_a_old.is_current = False
    session.add(ver_a_v2)
    session.commit()

    canon_after = session.get(CanonicalEntity, canon_id)
    assert canon_after.id == canon_id
    assert canon_after.canonical_code == canon_code


def test_w07_03_distinctness_and_conflicting_identifiers_block_activation(w07_db):
    """Verify MUST_NOT_MERGE constraint and same_entity_blocked/blocks_same_entity block DUPLICATE activation."""
    _, _, session = w07_db
    steward, approver = _seed_users(session)

    # Case A: Active MUST_NOT_MERGE inserted after approval blocks activation
    _, rec_a, rec_b, _, _, pair_a = _seed_account_pair_with_versions(session, suffix="03A")
    _, adj_a = _propose_and_approve(session, steward, approver, pair_a)
    src_1, src_2 = sorted([rec_a.id, rec_b.id])
    session.add(
        PairDecisionConstraint(
            source_record_a_id=src_1,
            source_record_b_id=src_2,
            constraint_type="MUST_NOT_MERGE",
            review_decision_id=uuid.UUID(adj_a.decision_id),
            is_active=True,
        )
    )
    session.commit()

    with pytest.raises(ValueError, match="MUST_NOT_MERGE"):
        CanonicalActivationService().activate_from_decision(session, adj_a.decision_id)
    assert session.query(CanonicalEntity).count() == 0

    # Case B: Conflicting identifier flag (same_entity_blocked=True) blocks activation
    _, _, _, _, _, pair_b = _seed_account_pair_with_versions(session, suffix="03B")
    _, adj_b = _propose_and_approve(session, steward, approver, pair_b)
    pair_b.same_entity_blocked = True
    session.commit()

    with pytest.raises(ValueError, match="same_entity_blocked"):
        CanonicalActivationService().activate_from_decision(session, adj_b.decision_id)
    assert session.query(CanonicalEntity).count() == 0

    # Case C: Blocking evidence also prevents activation even when the pair-level flag is unset.
    _, _, _, _, _, pair_c = _seed_account_pair_with_versions(session, suffix="03C")
    _, adj_c = _propose_and_approve(session, steward, approver, pair_c)
    blocking_evidence = session.query(CandidatePairEvidence).filter_by(candidate_pair_id=pair_c.id).first()
    blocking_evidence.blocks_same_entity = True
    session.commit()

    with pytest.raises(ValueError, match="blocks_same_entity"):
        CanonicalActivationService().activate_from_decision(session, adj_c.decision_id)
    assert session.query(CanonicalEntity).count() == 0


def test_w07_07_migration_0013_preserves_historical_memberships(tmp_path, sqlite_migrate):
    """Verify 0013 -> 0014 -> 0013 -> 0014 preserves adjacent historical/current membership rows."""
    db_path = tmp_path / "w07_mig_existing_data.db"
    sqlite_migrate(db_path, "0013", foreign_keys=True)
    eng = _build_sqlite_engine(db_path)
    Session = sessionmaker(autocommit=False, autoflush=False, bind=eng)
    session = Session()
    try:
        _, source_record, _, source_version, _, _ = _seed_account_pair_with_versions(session, suffix="07M")
        canonical = CanonicalEntity(
            canonical_code="CAN-ACC-W07-MIG",
            entity_type="ACCOUNT",
            status="ACTIVE",
        )
        session.add(canonical)
        session.flush()
        first = CanonicalMembership(
            canonical_entity_id=canonical.id,
            source_record_id=source_record.id,
            source_record_version_id=source_version.id,
            entity_type="ACCOUNT",
            valid_from=datetime(2026, 1, 1, tzinfo=timezone.utc),
            valid_to=datetime(2026, 6, 1, tzinfo=timezone.utc),
            status="USABLE",
        )
        current = CanonicalMembership(
            canonical_entity_id=canonical.id,
            source_record_id=source_record.id,
            source_record_version_id=source_version.id,
            entity_type="ACCOUNT",
            valid_from=datetime(2026, 6, 1, tzinfo=timezone.utc),
            valid_to=None,
            status="USABLE",
        )
        session.add_all([first, current])
        session.commit()
        membership_ids = {str(first.id), str(current.id)}
    finally:
        session.close()
        eng.dispose()

    for target, downgrade in (("head", False), ("0013", True), ("head", False)):
        sqlite_migrate(db_path, target, downgrade=downgrade, foreign_keys=True)
        check_engine = _build_sqlite_engine(db_path)
        try:
            with check_engine.connect() as conn:
                expected_revision = "0013" if downgrade else "0014"
                assert conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == expected_revision
                preserved_ids = {
                    row[0] for row in conn.execute(text("SELECT id FROM canonical_memberships")).fetchall()
                }
                assert preserved_ids == membership_ids
                assert conn.execute(
                    text("SELECT COUNT(*) FROM canonical_memberships WHERE status = 'USABLE'")
                ).scalar_one() == 2
        finally:
            check_engine.dispose()


def test_w07_08_migration_refuses_existing_overlapping_memberships(tmp_path, sqlite_migrate):
    """A conflicting legacy state stops migration without changing the DB or its business rows."""
    db_path = tmp_path / "w07_mig_overlap.db"
    sqlite_migrate(db_path, "0013", foreign_keys=True)
    eng = _build_sqlite_engine(db_path)
    Session = sessionmaker(autocommit=False, autoflush=False, bind=eng)
    session = Session()
    try:
        _, source_record, _, source_version, _, _ = _seed_account_pair_with_versions(session, suffix="08M")
        canonical_a = CanonicalEntity(canonical_code="CAN-ACC-W07-08A", entity_type="ACCOUNT", status="ACTIVE")
        canonical_b = CanonicalEntity(canonical_code="CAN-ACC-W07-08B", entity_type="ACCOUNT", status="ACTIVE")
        session.add_all([canonical_a, canonical_b])
        session.flush()
        session.add_all([
            CanonicalMembership(
                canonical_entity_id=canonical_a.id,
                source_record_id=source_record.id,
                source_record_version_id=source_version.id,
                entity_type="ACCOUNT",
                valid_from=datetime(2026, 1, 1, tzinfo=timezone.utc),
                valid_to=datetime(2026, 6, 1, tzinfo=timezone.utc),
                status="USABLE",
            ),
            CanonicalMembership(
                canonical_entity_id=canonical_b.id,
                source_record_id=source_record.id,
                source_record_version_id=source_version.id,
                entity_type="ACCOUNT",
                valid_from=datetime(2026, 5, 1, tzinfo=timezone.utc),
                valid_to=datetime(2026, 8, 1, tzinfo=timezone.utc),
                status="USABLE",
            ),
        ])
        session.commit()
    finally:
        session.close()
        eng.dispose()

    with pytest.raises(RuntimeError, match="existing rows .* overlap"):
        sqlite_migrate(db_path, "head", foreign_keys=True)

    verify = _build_sqlite_engine(db_path)
    try:
        with verify.connect() as conn:
            assert conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == "0013"
            assert conn.execute(text("SELECT COUNT(*) FROM canonical_memberships")).scalar_one() == 2
            assert "uq_active_canonical_membership" not in {
                idx["name"] for idx in inspect(verify).get_indexes("canonical_memberships")
            }
    finally:
        verify.dispose()


def test_w07_09_migration_refuses_existing_self_redirect(tmp_path, sqlite_migrate):
    """The new self-redirect check fails before DDL and leaves existing rows untouched."""
    db_path = tmp_path / "w07_mig_self_redirect.db"
    sqlite_migrate(db_path, "0013", foreign_keys=True)
    eng = _build_sqlite_engine(db_path)
    Session = sessionmaker(autocommit=False, autoflush=False, bind=eng)
    session = Session()
    try:
        entity_id = uuid.uuid4()
        entity = CanonicalEntity(
            id=entity_id,
            canonical_code="CAN-ACC-W07-SELF",
            entity_type="ACCOUNT",
            status="ACTIVE",
            redirect_to_canonical_id=entity_id,
        )
        session.add(entity)
        session.commit()
    finally:
        session.close()
        eng.dispose()

    with pytest.raises(RuntimeError, match="cannot enforce chk_canonical_no_self_redirect"):
        sqlite_migrate(db_path, "head", foreign_keys=True)

    verify = _build_sqlite_engine(db_path)
    try:
        with verify.connect() as conn:
            assert conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == "0013"
            assert conn.execute(
                text("SELECT redirect_to_canonical_id = id FROM canonical_entities")
            ).scalar_one() == 1
            assert "chk_canonical_no_self_redirect" not in {
                ck["name"] for ck in inspect(verify).get_check_constraints("canonical_entities")
            }
    finally:
        verify.dispose()


def test_w07_10_sqlite_enforces_half_open_membership_temporal_non_overlap(w07_db):
    """SQLite rejects overlapping USABLE intervals while permitting adjacent half-open intervals."""
    _, _, session = w07_db
    _, source_record, _, source_version, _, _ = _seed_account_pair_with_versions(session, suffix="09")
    canonical_a = CanonicalEntity(canonical_code="CAN-ACC-W07-09A", entity_type="ACCOUNT", status="ACTIVE")
    canonical_b = CanonicalEntity(canonical_code="CAN-ACC-W07-09B", entity_type="ACCOUNT", status="ACTIVE")
    canonical_c = CanonicalEntity(canonical_code="CAN-ACC-W07-09C", entity_type="ACCOUNT", status="ACTIVE")
    session.add_all([canonical_a, canonical_b, canonical_c])
    session.flush()

    first = CanonicalMembership(
        canonical_entity_id=canonical_a.id,
        source_record_id=source_record.id,
        source_record_version_id=source_version.id,
        entity_type="ACCOUNT",
        valid_from=datetime(2026, 1, 1, tzinfo=timezone.utc),
        valid_to=datetime(2026, 6, 1, tzinfo=timezone.utc),
        status="USABLE",
    )
    session.add(first)
    session.commit()

    adjacent = CanonicalMembership(
        canonical_entity_id=canonical_b.id,
        source_record_id=source_record.id,
        source_record_version_id=source_version.id,
        entity_type="ACCOUNT",
        valid_from=datetime(2026, 6, 1, tzinfo=timezone.utc),
        valid_to=None,
        status="USABLE",
    )
    session.add(adjacent)
    session.commit()

    held_overlap = CanonicalMembership(
        canonical_entity_id=canonical_c.id,
        source_record_id=source_record.id,
        source_record_version_id=source_version.id,
        entity_type="ACCOUNT",
        valid_from=datetime(2026, 2, 1, tzinfo=timezone.utc),
        valid_to=datetime(2026, 3, 1, tzinfo=timezone.utc),
        status="HELD",
    )
    session.add(held_overlap)
    session.commit()

    # A status change into USABLE must be checked, including intervals that are not open-ended.
    held_overlap.status = "USABLE"
    with pytest.raises(IntegrityError, match="Overlapping USABLE canonical membership interval"):
        session.flush()
    session.rollback()

    # Closed intervals can overlap too; this is the gap the open-ended partial index cannot cover.
    session.add(CanonicalMembership(
        canonical_entity_id=canonical_c.id,
        source_record_id=source_record.id,
        source_record_version_id=source_version.id,
        entity_type="ACCOUNT",
        valid_from=datetime(2026, 2, 1, tzinfo=timezone.utc),
        valid_to=datetime(2026, 3, 1, tzinfo=timezone.utc),
        status="USABLE",
    ))
    with pytest.raises(IntegrityError, match="Overlapping USABLE canonical membership interval"):
        session.flush()
    session.rollback()

    memberships = session.query(CanonicalMembership).filter_by(source_record_id=source_record.id).all()
    assert len(memberships) == 3
    assert sum(m.status == "USABLE" for m in memberships) == 2
    assert sum(m.status == "HELD" for m in memberships) == 1


def test_w07_04_unauthorized_activation_and_stale_evidence_blocked(w07_db):
    """Verify non-APPROVED decisions and stale source versions cannot activate canonical entities."""
    _, _, session = w07_db
    steward, approver = _seed_users(session)
    batch_a, rec_a, _, ver_a, _, pair = _seed_account_pair_with_versions(session, suffix="04")

    # 1. REJECTED decision cannot activate
    task_rej = ReviewQueueService().create_task_for_pair(session, pair.id)
    session.commit()
    ProposalService().submit_proposal(
        session=session,
        request=ProposalSubmissionRequest(
            task_id=str(task_rej.id),
            decision_type=ProposalDecisionType.DUPLICATE,
            decision_rationale="Test rejection block",
        ),
        proposer_user_id=str(steward.id),
        actor_username=steward.username,
    )
    rej = ApprovalService().adjudicate_task(
        session=session,
        request=AdjudicationRequest(
            task_id=str(task_rej.id),
            action=AdjudicationAction.REJECT,
            rejection_reason="Different legal entities verified.",
        ),
        approver_user_id=str(approver.id),
        actor_username=approver.username,
    )
    with pytest.raises(ValueError, match="must be 'APPROVED'"):
        CanonicalActivationService().activate_from_decision(session, rej.decision_id)

    # 2. Stale evidence (source version advances after approval) blocks activation
    _, rec_a2, _, ver_a2, _, pair2 = _seed_account_pair_with_versions(session, suffix="04B")
    _, adj2 = _propose_and_approve(session, steward, approver, pair2)

    old_v = session.get(SourceRecordVersion, ver_a2.id)
    old_v.is_current = False
    session.add(
        SourceRecordVersion(
            source_record_id=rec_a2.id,
            version_number=2,
            import_batch_id=batch_a.id,
            row_anchor_hash="w07-stale-v2",
            raw_payload={"legal_name": "Changed After Approval"},
            checksum="w07-stale-sum-v2",
            is_current=True,
        )
    )
    session.commit()

    with pytest.raises(ValueError, match="no longer current"):
        CanonicalActivationService().activate_from_decision(session, adj2.decision_id)
    assert session.query(CanonicalEntity).count() == 0


def test_w07_05_atomic_transaction_and_technical_rollback(w07_db, monkeypatch):
    """Verify technical rollback leaves 0 orphan CanonicalEntity / CanonicalMembership when mid-tx failure occurs."""
    _, _, session = w07_db
    steward, approver = _seed_users(session)
    _, _, _, _, _, pair = _seed_account_pair_with_versions(session, suffix="05")
    _, adj = _propose_and_approve(session, steward, approver, pair)

    audits_before = session.query(AuditEvent).count()
    svc = CanonicalActivationService()

    def _boom(*args, **kwargs):
        raise RuntimeError("Simulated mid-transaction persistence failure")

    monkeypatch.setattr(svc, "_log_audit_event", _boom)

    with pytest.raises(RuntimeError, match="Simulated mid-transaction persistence failure"):
        svc.activate_from_decision(session, adj.decision_id)

    # Savepoint rolled back cleanly: 0 canonical entities, 0 memberships, no extra audit events
    assert session.query(CanonicalEntity).count() == 0
    assert session.query(CanonicalMembership).count() == 0
    assert session.query(AuditEvent).count() == audits_before


def test_w07_06_db_api_snapshot_reconciliation_and_raw_immutability(w07_db):
    """Verify 100% DB vs API count parity on same snapshot, restart persistence, and raw immutability."""
    db_path, _, session = w07_db
    steward, approver = _seed_users(session)
    _, rec_a, rec_b, ver_a, _, pair = _seed_account_pair_with_versions(session, suffix="06")
    raw_a_before = dict(rec_a.record_payload)
    task, adj = _propose_and_approve(session, steward, approver, pair)

    # Count in DB
    db_source_count = session.query(SourceRecord).count()
    db_pair_count = session.query(CandidatePair).count()
    db_ev_count = session.query(CandidatePairEvidence).count()
    db_task_count = session.query(ReviewTask).count()
    db_decision_count = session.query(ReviewDecision).count()

    assert db_source_count == 2
    assert db_pair_count == 1
    assert db_ev_count == 2
    assert db_task_count == 1
    assert db_decision_count == 1

    # Query APIs against the EXACT same DB snapshot
    token = create_access_token(
        user_id=approver.id,
        username=approver.username,
        roles=["APPROVER"],
        permissions=["RECORD_VIEW", "TASK_REVIEW", "DECISION_APPROVE"],
    )
    headers = {"Authorization": f"Bearer {token}"}

    def _override_get_db():
        yield session

    app.dependency_overrides[get_db] = _override_get_db
    try:
        client = TestClient(app)

        resp_src = client.get("/api/v1/source-records", headers=headers)
        assert resp_src.status_code == 200
        assert resp_src.json()["total"] == db_source_count

        resp_cand = client.get("/api/candidates", headers=headers)
        assert resp_cand.status_code == 200
        cand_data = resp_cand.json()
        assert cand_data["total_candidates"] == db_pair_count
        assert len(cand_data["candidates"][0]["evidence"]) == db_ev_count

        resp_queue = client.get("/api/review/queue", headers=headers)
        assert resp_queue.status_code == 200
        assert resp_queue.json()["total_count"] == db_task_count
    finally:
        app.dependency_overrides.pop(get_db, None)

    # Restart persistence + raw immutability check
    saved_task_id = task.id
    saved_dec_id = uuid.UUID(adj.decision_id)
    saved_rec_a_id = rec_a.id
    saved_ver_a_id = ver_a.id
    session.close()

    fresh_eng = _build_sqlite_engine(db_path)
    FreshSession = sessionmaker(autocommit=False, autoflush=False, bind=fresh_eng)
    fresh = FreshSession()
    try:
        assert fresh.get(ReviewTask, saved_task_id).status == "RESOLVED"
        assert fresh.get(ReviewDecision, saved_dec_id).status == "APPROVED"
        assert fresh.get(SourceRecord, saved_rec_a_id).record_payload == raw_a_before
        assert fresh.get(SourceRecordVersion, saved_ver_a_id).raw_payload == raw_a_before

        # SQL triggers block raw mutation on both source_records and source_record_versions
        with pytest.raises(IntegrityError):
            fresh.execute(text("UPDATE source_records SET record_payload = '{\"tampered\": true}'"))
        fresh.rollback()

        with pytest.raises(IntegrityError):
            fresh.execute(text("UPDATE source_record_versions SET raw_payload = '{\"tampered\": true}'"))
        fresh.rollback()
    finally:
        fresh.close()
        fresh_eng.dispose()
