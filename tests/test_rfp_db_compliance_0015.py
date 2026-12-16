"""RFP DB Compliance Hardening Tests (Migration 0015).

Verifies:
1. Full Alembic upgrade (0001 -> 0015) and downgrade (0015 -> 0014 -> 0015) roundtrip.
2. All 8 immutability/append-only/temporal-overlap triggers survive migration 0015 on SQLite.
3. SEC 01: ADMINISTRATOR has no direct production write permissions.
4. SEC 01/02/03: user_security_states and user_access_scopes constraints.
5. DAT 03 & MAT 08: matching_runs HELD + ceiling_breached guard; run_sources single batch per source_system.
6. SEC 05/06 & Annex C: expanded audit_events actions, deletion_erasure_metadata, legal_holds, Annex C retention policies.
"""
from datetime import datetime, timedelta, timezone
import uuid

import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from backend.models import (
    AuditEvent,
    DeletionErasureMetadata,
    DeletionLedger,
    ImportBatch,
    LegalHold,
    MatchingRun,
    RunSource,
    SourceSystem,
    User,
    UserAccessScope,
    UserSecurityState,
)


@pytest.fixture
def migrated_0015_db(tmp_path, sqlite_migrate):
    db_path = tmp_path / "rfp_0015.db"
    sqlite_migrate(db_path, "0015")
    engine = create_engine(f"sqlite:///{db_path.as_posix()}")

    @event.listens_for(engine, "connect")
    def _fk_on(dbapi_conn, _):
        dbapi_conn.execute("PRAGMA foreign_keys = ON")

    Session = sessionmaker(bind=engine)
    session = Session()
    try:
        yield db_path, engine, session
    finally:
        session.close()
        engine.dispose()


def test_0015_upgrade_downgrade_upgrade_and_triggers_preserved(tmp_path, sqlite_migrate):
    db_path = tmp_path / "roundtrip.db"
    sqlite_migrate(db_path, "0015")
    sqlite_migrate(db_path, "0014", downgrade=True)
    sqlite_migrate(db_path, "0015")

    engine = create_engine(f"sqlite:///{db_path.as_posix()}")
    try:
        with engine.connect() as conn:
            triggers = {
                r[0]
                for r in conn.execute(
                    text("SELECT name FROM sqlite_master WHERE type='trigger'")
                )
            }
            expected_triggers = {
                "trg_audit_events_no_delete",
                "trg_audit_events_no_update",
                "trg_review_decisions_no_delete",
                "trg_review_decisions_no_update",
                "trg_source_record_versions_immutable_raw",
                "trg_source_records_immutable_raw",
                "trg_prevent_membership_temporal_overlap_insert",
                "trg_prevent_membership_temporal_overlap_update",
            }
            assert expected_triggers.issubset(triggers)
    finally:
        engine.dispose()


def test_0015_sec01_admin_has_no_direct_production_write_permissions(migrated_0015_db):
    _, _, db = migrated_0015_db
    perms = {
        r[0]
        for r in db.execute(
            text(
                "SELECT p.permission_code FROM role_permissions rp "
                "JOIN roles r ON r.id = rp.role_id "
                "JOIN permissions p ON p.id = rp.permission_id "
                "WHERE r.role_code = 'ADMINISTRATOR'"
            )
        )
    }
    forbidden = {
        "RECORD_EDIT",
        "DECISION_PROPOSE",
        "DECISION_APPROVE",
        "CANONICAL_MERGE",
        "CANONICAL_SPLIT",
    }
    assert perms.isdisjoint(forbidden)
    assert "AUDIT_VIEW" in perms


def test_0015_mat08_matching_run_cannot_complete_when_ceiling_breached(migrated_0015_db):
    _, _, db = migrated_0015_db
    held_run = MatchingRun(
        run_code="RUN-HELD-001",
        entity_pool="ACCOUNT",
        status="HELD",
        ceiling_breached=True,
        total_candidates=200001,
    )
    db.add(held_run)
    db.commit()

    invalid_run = MatchingRun(
        run_code="RUN-BAD-002",
        entity_pool="ACCOUNT",
        status="COMPLETED",
        ceiling_breached=True,
        total_candidates=200001,
    )
    db.add(invalid_run)
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()


def test_0015_dat03_run_sources_single_batch_per_source_system(migrated_0015_db):
    _, _, db = migrated_0015_db
    now = datetime.now(timezone.utc)
    sys_a = SourceSystem(
        source_code="SYS_A_TEST",
        source_name="System A",
        system_type="CRM",
        entity_type="ACCOUNT",
    )
    db.add(sys_a)
    db.flush()

    b1 = ImportBatch(
        batch_code="B1",
        source_system_id=sys_a.id,
        batch_type="FULL",
        file_name="a1.csv",
        file_checksum="1" * 64,
        file_size_bytes=100,
    )
    b2 = ImportBatch(
        batch_code="B2",
        source_system_id=sys_a.id,
        batch_type="INCREMENTAL",
        file_name="a2.csv",
        file_checksum="2" * 64,
        file_size_bytes=100,
    )
    run = MatchingRun(run_code="RUN-SRC-001", entity_pool="ACCOUNT", status="RUNNING")
    db.add_all([b1, b2, run])
    db.flush()

    db.add(
        RunSource(
            matching_run_id=run.id,
            import_batch_id=b1.id,
            source_system_id=sys_a.id,
            snapshot_cutoff=now,
        )
    )
    db.commit()

    db.add(
        RunSource(
            matching_run_id=run.id,
            import_batch_id=b2.id,
            source_system_id=sys_a.id,
            snapshot_cutoff=now,
        )
    )
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()


def test_0015_sec02_03_05_06_scopes_security_audit_deletion_and_legal_holds(migrated_0015_db):
    _, _, db = migrated_0015_db
    now = datetime.now(timezone.utc)
    user = User(
        username="steward_rfp",
        email="steward_rfp@songnhat.vn",
        password_hash="hash",
        full_name="Steward RFP",
    )
    db.add(user)
    db.flush()

    sec_state = UserSecurityState(
        user_id=user.id,
        token_version=2,
        revoked_at=now,
        revocation_reason="offboarded",
    )
    scope = UserAccessScope(
        user_id=user.id,
        entity_type="ACCOUNT",
        access_label="internal_sales",
        can_export=True,
        granted_by=user.id,
    )
    audit = AuditEvent(
        event_type="ACCESS_REVOKED",
        actor_id=user.id,
        actor_username=user.username,
        target_entity_type="User",
        target_entity_id=str(user.id),
        action="REVOKE",
        details_payload={"reason": "offboarded"},
        event_hash="a" * 64,
    )
    hold = LegalHold(
        hold_code="HOLD-2026-001",
        target_table="canonical_entities",
        target_record_id=str(uuid.uuid4()),
        hold_owner_id=user.id,
        hold_reason="Dispute audit",
        review_date=now + timedelta(days=90),
    )
    deletion = DeletionLedger(
        target_table="source_records",
        original_record_id=str(uuid.uuid4()),
        deletion_reason="PDPL request",
        authorized_by=user.id,
        requested_by="data_subject",
    )
    db.add_all([sec_state, scope, audit, hold, deletion])
    db.flush()

    erasure_meta = DeletionErasureMetadata(
        deletion_ledger_id=deletion.id,
        erasure_category="LEGAL_ERASURE",
        reapplied_at=now,
    )
    db.add(erasure_meta)
    db.commit()

    # Invalid erasure_category must fail CHECK constraint
    deletion2 = DeletionLedger(
        target_table="source_records",
        original_record_id=str(uuid.uuid4()),
        deletion_reason="bad",
        authorized_by=user.id,
        requested_by="test",
    )
    db.add(deletion2)
    db.flush()
    db.add(
        DeletionErasureMetadata(
            deletion_ledger_id=deletion2.id,
            erasure_category="UNKNOWN_CAT",
        )
    )
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()

    # Verify Annex C default retention policies seeded
    policy_names = {
        r[0] for r in db.execute(text("SELECT policy_name FROM retention_policies"))
    }
    assert "IMPORT_BATCHES_RAW_RETENTION" in policy_names
    assert "CANONICAL_MEMBERSHIPS_RETENTION" in policy_names
