"""RFP DB Compliance Hardening Tests (Migration 0015).

Verifies:
1. Full Alembic upgrade, guarded downgrade, and safe 0015 re-upgrade behavior.
2. All 8 immutability/append-only/temporal-overlap triggers survive migration 0015 on SQLite.
3. SEC 01: ADMINISTRATOR has no direct production write permissions.
4. SEC 01/02/03: user_security_states and user_access_scopes constraints.
5. DAT 03 & MAT 08: matching_runs HELD + ceiling_breached guard; run_sources single batch per source_system.
6. SEC 05/06 & Annex C: expanded audit_events actions, deletion_erasure_metadata, legal_holds, inactive Annex C retention proposals.
"""
from datetime import datetime, timedelta, timezone
import uuid

import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from backend.models import (
    AuditEvent,
    CandidatePair,
    DeletionErasureMetadata,
    DeletionLedger,
    ImportBatch,
    LegalHold,
    MatchingRun,
    PairDecisionConstraint,
    ReviewDecision,
    ReviewTask,
    RunSource,
    SourceRecord,
    SourceSystem,
    User,
    UserAccessScope,
    UserSecurityState,
)


RETENTION_SEED_TARGETS = {
    "import_batches",
    "normalized_features",
    "canonical_memberships",
    "review_decisions",
    "export_jobs",
}


def _remove_administrator_role(connection):
    admin_id = connection.execute(
        text("SELECT id FROM roles WHERE role_code = 'ADMINISTRATOR'")
    ).scalar_one_or_none()
    if admin_id is not None:
        connection.execute(text("DELETE FROM user_roles WHERE role_id = :role_id"), {"role_id": admin_id})
        connection.execute(text("DELETE FROM role_permissions WHERE role_id = :role_id"), {"role_id": admin_id})
        connection.execute(text("DELETE FROM roles WHERE id = :role_id"), {"role_id": admin_id})


def _retention_rows(connection):
    return tuple(connection.execute(text(
        "SELECT id, policy_name, target_table, entity_type, retention_days, "
        "action_on_expiry, is_active, created_at, created_by "
        "FROM retention_policies ORDER BY id"
    )).all())


def _sqlite_snapshot(engine):
    with engine.connect() as connection:
        revision = connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
        schema = tuple(connection.execute(text(
            "SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY type, name"
        )).all())
        tables = connection.execute(text(
            "SELECT name FROM sqlite_master WHERE type = 'table' "
            "AND name NOT LIKE 'sqlite_%' ORDER BY name"
        )).scalars().all()
        rows = []
        for table in tables:
            quoted = '"' + table.replace('"', '""') + '"'
            table_rows = tuple(connection.exec_driver_sql(f"SELECT * FROM {quoted}").all())
            rows.append((table, tuple(sorted(table_rows, key=repr))))
    return revision, schema, tuple(rows)


def _assert_downgrade_rejected_unchanged(
    db_path, engine, sqlite_migrate, expected_fragments, session=None
):
    if session is not None:
        session.commit()
        session.close()
    before = _sqlite_snapshot(engine)
    engine.dispose()

    with pytest.raises(RuntimeError) as failure:
        sqlite_migrate(db_path, "0014", downgrade=True, foreign_keys=True)
    message = str(failure.value)
    for fragment in expected_fragments:
        assert fragment in message

    verification_engine = create_engine(f"sqlite:///{db_path.as_posix()}")
    try:
        assert _sqlite_snapshot(verification_engine) == before
    finally:
        verification_engine.dispose()
    return message


def _seed_duplicate_pair_constraint_history(db):
    now = datetime.now(timezone.utc)
    user = User(
        username="pair_history_user",
        email="pair_history_user@songnhat.vn",
        password_hash="hash",
        full_name="Pair History User",
    )
    source = SourceSystem(
        source_code="PAIR_HISTORY_SYS",
        source_name="Pair history system",
        system_type="CRM",
        entity_type="ACCOUNT",
    )
    run = MatchingRun(run_code="PAIR_HISTORY_RUN", entity_pool="ACCOUNT", status="RUNNING")
    db.add_all([user, source, run])
    db.flush()
    batch = ImportBatch(
        batch_code="PAIR_HISTORY_BATCH",
        source_system_id=source.id,
        batch_type="FULL",
        file_name="pair_history.csv",
        file_checksum="a" * 64,
        file_size_bytes=1,
    )
    db.add(batch)
    db.flush()
    records = [
        SourceRecord(
            source_system_id=source.id,
            entity_type="ACCOUNT",
            source_key=f"PAIR-HISTORY-{index}",
            import_batch_id=batch.id,
        )
        for index in (1, 2)
    ]
    db.add_all(records)
    db.flush()
    record_ids = sorted((record.id for record in records), key=str)
    candidate = CandidatePair(
        matching_run_id=run.id,
        left_source_record_id=record_ids[0],
        right_source_record_id=record_ids[1],
        entity_type="ACCOUNT",
        decision_tier="LOW",
        proposed_category="MUST_NOT_MERGE",
    )
    db.add(candidate)
    db.flush()
    tasks = [
        ReviewTask(
            task_code=f"PAIR-HISTORY-TASK-{index}",
            task_type="PAIR_REVIEW",
            candidate_pair_id=candidate.id,
        )
        for index in (1, 2)
    ]
    db.add_all(tasks)
    db.flush()
    decisions = [
        ReviewDecision(
            review_task_id=task.id,
            decision_type="MUST_NOT_MERGE",
            proposed_by=user.id,
            decision_rationale=f"Historical constraint fixture {index}",
        )
        for index, task in enumerate(tasks, start=1)
    ]
    db.add_all(decisions)
    db.flush()
    db.add_all([
        PairDecisionConstraint(
            source_record_a_id=record_ids[0],
            source_record_b_id=record_ids[1],
            review_decision_id=decision.id,
            is_active=False,
            created_at=now,
        )
        for decision in decisions
    ])
    db.commit()


def _seed_populated_extension_tables(db):
    now = datetime.now(timezone.utc)
    user = User(
        username="extension_owner",
        email="extension_owner@songnhat.vn",
        password_hash="hash",
        full_name="Extension Owner",
    )
    db.add(user)
    db.flush()
    ledger = DeletionLedger(
        target_table="source_records",
        original_record_id=str(uuid.uuid4()),
        deletion_reason="synthetic extension preflight",
        authorized_by=user.id,
        requested_by="test",
    )
    db.add_all([
        UserAccessScope(
            user_id=user.id,
            access_label="synthetic_scope",
            granted_by=user.id,
            granted_at=now,
        ),
        UserSecurityState(user_id=user.id, token_version=2, updated_at=now),
        ledger,
        LegalHold(
            hold_code="EXTENSION-PREFLIGHT-HOLD",
            target_table="source_records",
            target_record_id=str(uuid.uuid4()),
            hold_owner_id=user.id,
            hold_reason="synthetic rollback protection",
            review_date=now + timedelta(days=30),
        ),
    ])
    db.flush()
    db.add(DeletionErasureMetadata(deletion_ledger_id=ledger.id, reapplied_at=now))
    db.commit()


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
    sqlite_migrate(db_path, "0014")
    engine = create_engine(f"sqlite:///{db_path.as_posix()}")
    preexisting_policy_id = str(uuid.uuid4())
    with engine.begin() as connection:
        # This clean synthetic database has no Administrator role whose removed
        # permission ownership would make exact restoration unknowable.
        _remove_administrator_role(connection)
        connection.execute(
            text(
                "INSERT INTO retention_policies "
                "(id, policy_name, target_table, entity_type, retention_days, "
                "action_on_expiry, is_active, created_at) "
                "VALUES (:id, 'IMPORT_BATCHES_RAW_RETENTION', 'fixture_custom_target', "
                "'ACCOUNT', 44, 'ARCHIVE', 1, :created_at)"
            ),
            {"id": preexisting_policy_id, "created_at": datetime.now(timezone.utc).isoformat()},
        )
        historical_and_custom_policies = _retention_rows(connection)
    engine.dispose()

    sqlite_migrate(db_path, "0015")
    engine = create_engine(f"sqlite:///{db_path.as_posix()}")
    with engine.begin() as connection:
        seed_rows = connection.execute(
            text(
                "SELECT policy_name, target_table, retention_days, action_on_expiry, is_active "
                "FROM retention_policies WHERE target_table IN "
                "('import_batches', 'normalized_features', 'canonical_memberships', "
                "'review_decisions', 'export_jobs') ORDER BY target_table"
            )
        ).all()
        assert {row.target_table for row in seed_rows} == RETENTION_SEED_TARGETS
        assert len(seed_rows) == 5
        assert all(not row.is_active for row in seed_rows)
        assert any(row.id == preexisting_policy_id for row in _retention_rows(connection))

        # A post-upgrade customization must survive downgrade and re-upgrade.
        connection.execute(
            text(
                "UPDATE retention_policies SET retention_days = 120, action_on_expiry = 'ARCHIVE' "
                "WHERE target_table = 'normalized_features' AND entity_type IS NULL"
            )
        )
        customized_policy_rows = _retention_rows(connection)
        customized_by_id = {row[0]: row for row in customized_policy_rows}
        assert all(customized_by_id.get(row[0]) == row for row in historical_and_custom_policies)
        normalized_seed = next(row for row in customized_policy_rows if row[2] == "normalized_features")
        assert normalized_seed[4:7] == (120, "ARCHIVE", 0)
    engine.dispose()

    sqlite_migrate(db_path, "0014", downgrade=True, foreign_keys=True)
    engine = create_engine(f"sqlite:///{db_path.as_posix()}")
    with engine.connect() as connection:
        assert connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == "0014"
        assert _retention_rows(connection) == customized_policy_rows
    engine.dispose()

    sqlite_migrate(db_path, "0015", foreign_keys=True)

    engine = create_engine(f"sqlite:///{db_path.as_posix()}")
    try:
        with engine.connect() as conn:
            assert conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == "0015"
            assert _retention_rows(conn) == customized_policy_rows
            reupgraded_seeds = conn.execute(
                text(
                    "SELECT target_table, is_active FROM retention_policies WHERE target_table IN "
                    "('import_batches', 'normalized_features', 'canonical_memberships', "
                    "'review_decisions', 'export_jobs')"
                )
            ).all()
            assert len(reupgraded_seeds) == 5
            assert all(not row.is_active for row in reupgraded_seeds)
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


def test_0015_deletion_ledger_orm_and_database_defaults_match(migrated_0015_db):
    _, _, db = migrated_0015_db
    _check_ledger_defaults(db)


def _check_ledger_defaults(db):
    user = User(
        username="default_check",
        email="default_check@songnhat.vn",
        password_hash="hash",
        full_name="Default Check",
    )
    db.add(user)
    db.flush()

    orm_entry = DeletionLedger(
        target_table="source_records",
        original_record_id=str(uuid.uuid4()),
        deletion_reason="default comparison",
        authorized_by=user.id,
        requested_by="test",
    )
    db.add(orm_entry)
    db.flush()

    direct_sql_id = str(uuid.uuid4())
    db.execute(
        text(
            "INSERT INTO deletion_ledger "
            "(id, target_table, original_record_id, deletion_reason, authorized_by, requested_by, deleted_at) "
            "VALUES (:id, 'source_records', :record_id, 'default comparison', :authorized_by, 'test', :deleted_at)"
        ),
        {
            "id": direct_sql_id,
            "record_id": str(uuid.uuid4()),
            "authorized_by": str(user.id),
            "deleted_at": datetime.now(timezone.utc).isoformat(),
        },
    )
    db.commit()

    orm_default = db.execute(
        text("SELECT compliance_regulation FROM deletion_ledger WHERE id = :id"),
        {"id": str(orm_entry.id)},
    ).scalar_one()
    sql_default = db.execute(
        text("SELECT compliance_regulation FROM deletion_ledger WHERE id = :id"),
        {"id": direct_sql_id},
    ).scalar_one()
    assert orm_default == sql_default == "GDPR_RTBF"


def test_0015_preflight_rejects_duplicate_run_sources_without_modification(tmp_path, sqlite_migrate):
    db_path = tmp_path / "duplicate_run_sources.db"
    sqlite_migrate(db_path, "0014", foreign_keys=True)
    engine = create_engine(f"sqlite:///{db_path.as_posix()}")

    @event.listens_for(engine, "connect")
    def _fk_on(dbapi_conn, _):
        dbapi_conn.execute("PRAGMA foreign_keys = ON")

    Session = sessionmaker(bind=engine)
    session = Session()
    run, source = _seed_duplicate_runs(session)
    run_id, source_id = str(run.id), str(source.id)
    session.close()

    with engine.connect() as connection:
        schema_before = tuple(connection.execute(text(
            "SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY type, name"
        )).all())
        rows_before = tuple(connection.execute(text(
            "SELECT id, matching_run_id, import_batch_id, source_system_id "
            "FROM run_sources ORDER BY id"
        )).all())
        retention_before = tuple(connection.execute(text(
            "SELECT policy_name, target_table, entity_type, retention_days, action_on_expiry "
            "FROM retention_policies ORDER BY policy_name"
        )).all())
    engine.dispose()

    with pytest.raises(RuntimeError, match="uq_run_source_per_system") as failure:
        sqlite_migrate(db_path, "0015", foreign_keys=True)
    message = str(failure.value)
    assert run_id in message
    assert source_id in message

    engine = create_engine(f"sqlite:///{db_path.as_posix()}")
    try:
        with engine.connect() as connection:
            assert connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == "0014"
            assert tuple(connection.execute(text(
                "SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY type, name"
            )).all()) == schema_before
            assert tuple(connection.execute(text(
                "SELECT id, matching_run_id, import_batch_id, source_system_id "
                "FROM run_sources ORDER BY id"
            )).all()) == rows_before
            assert tuple(connection.execute(text(
                "SELECT policy_name, target_table, entity_type, retention_days, action_on_expiry "
                "FROM retention_policies ORDER BY policy_name"
            )).all()) == retention_before
    finally:
        engine.dispose()


def test_0015_downgrade_refuses_to_guess_administrator_grant_ownership(tmp_path, sqlite_migrate):
    db_path = tmp_path / "custom_admin_grants.db"
    sqlite_migrate(db_path, "0014")
    engine = create_engine(f"sqlite:///{db_path.as_posix()}")
    intended_grants = {"RECORD_EDIT", "CANONICAL_MERGE"}
    revoked_codes = (
        "RECORD_EDIT", "DECISION_PROPOSE", "DECISION_APPROVE", "CANONICAL_MERGE", "CANONICAL_SPLIT"
    )
    with engine.begin() as connection:
        admin_id = connection.execute(
            text("SELECT id FROM roles WHERE role_code = 'ADMINISTRATOR'")
        ).scalar_one()
        permission_rows = connection.execute(
            text("SELECT id, permission_code FROM permissions WHERE permission_code IN "
                 "('RECORD_EDIT', 'DECISION_PROPOSE', 'DECISION_APPROVE', 'CANONICAL_MERGE', 'CANONICAL_SPLIT')")
        ).all()
        permission_ids = {row.permission_code: row.id for row in permission_rows}
        assert intended_grants <= set(permission_ids)
        connection.execute(
            text(
                "DELETE FROM role_permissions WHERE role_id = :role_id AND permission_id IN "
                "(SELECT id FROM permissions WHERE permission_code IN "
                "('RECORD_EDIT', 'DECISION_PROPOSE', 'DECISION_APPROVE', 'CANONICAL_MERGE', 'CANONICAL_SPLIT'))"
            ),
            {"role_id": admin_id},
        )
        for code in intended_grants:
            connection.execute(
                text(
                    "INSERT INTO role_permissions (role_id, permission_id, granted_at) "
                    "VALUES (:role_id, :permission_id, :granted_at)"
                ),
                {
                    "role_id": admin_id,
                    "permission_id": permission_ids[code],
                    "granted_at": datetime.now(timezone.utc).isoformat(),
                },
            )
        before_upgrade = set(connection.execute(
            text(
                "SELECT p.permission_code FROM role_permissions rp "
                "JOIN permissions p ON p.id = rp.permission_id WHERE rp.role_id = :role_id"
            ),
            {"role_id": admin_id},
        ).scalars())
        assert before_upgrade.intersection(revoked_codes) == intended_grants
    engine.dispose()

    sqlite_migrate(db_path, "0015")
    engine = create_engine(f"sqlite:///{db_path.as_posix()}")
    with engine.connect() as connection:
        admin_id = connection.execute(
            text("SELECT id FROM roles WHERE role_code = 'ADMINISTRATOR'")
        ).scalar_one()
        after_upgrade = set(connection.execute(
            text(
                "SELECT p.permission_code FROM role_permissions rp "
                "JOIN permissions p ON p.id = rp.permission_id WHERE rp.role_id = :role_id"
            ),
            {"role_id": admin_id},
        ).scalars())
        assert before_upgrade - after_upgrade == intended_grants
        assert not after_upgrade.intersection(revoked_codes)

    _assert_downgrade_rejected_unchanged(
        db_path,
        engine,
        sqlite_migrate,
        ("role ADMINISTRATOR exists", "exact restoration cannot be established"),
    )
    engine = create_engine(f"sqlite:///{db_path.as_posix()}")
    try:
        with engine.connect() as connection:
            admin_id = connection.execute(
                text("SELECT id FROM roles WHERE role_code = 'ADMINISTRATOR'")
            ).scalar_one()
            after_rejection = set(connection.execute(
                text(
                    "SELECT p.permission_code FROM role_permissions rp "
                    "JOIN permissions p ON p.id = rp.permission_id WHERE rp.role_id = :role_id"
                ),
                {"role_id": admin_id},
            ).scalars())
            assert after_rejection == after_upgrade
    finally:
        engine.dispose()


def test_0015_downgrade_rejects_populated_extension_tables_without_mutation(migrated_0015_db, sqlite_migrate):
    db_path, engine, db = migrated_0015_db
    _remove_administrator_role(db)
    _seed_populated_extension_tables(db)

    _assert_downgrade_rejected_unchanged(
        db_path,
        engine,
        sqlite_migrate,
        (
            "extension table user_access_scopes contains 1 row(s)",
            "extension table user_security_states contains 1 row(s)",
            "extension table deletion_erasure_metadata contains 1 row(s)",
            "extension table legal_holds contains 1 row(s)",
        ),
        session=db,
    )


def test_0015_downgrade_rejects_pair_history_incompatible_with_0014_without_mutation(
    migrated_0015_db, sqlite_migrate
):
    db_path, engine, db = migrated_0015_db
    _remove_administrator_role(db)
    _seed_duplicate_pair_constraint_history(db)

    _assert_downgrade_rejected_unchanged(
        db_path,
        engine,
        sqlite_migrate,
        ("pair_decision_constraints has 1 duplicate endpoint group(s)", "uq_pair_constraint_endpoints"),
        session=db,
    )


def test_0015_downgrade_rejects_held_runs_and_new_audit_actions_without_mutation(
    migrated_0015_db, sqlite_migrate
):
    db_path, engine, db = migrated_0015_db
    _remove_administrator_role(db)
    user = User(
        username="downgrade_audit_actor",
        email="downgrade_audit_actor@songnhat.vn",
        password_hash="hash",
        full_name="Downgrade Audit Actor",
    )
    held_run = MatchingRun(run_code="DOWNGRADE-HELD-RUN", entity_pool="ACCOUNT", status="HELD")
    db.add_all([user, held_run])
    db.flush()
    db.add(AuditEvent(
        event_type="REVIEW_DEFERRED",
        actor_id=user.id,
        actor_username=user.username,
        target_entity_type="MatchingRun",
        target_entity_id=str(held_run.id),
        action="DEFER",
        details_payload={"reason": "synthetic downgrade test"},
        event_hash="c" * 64,
    ))
    db.commit()

    _assert_downgrade_rejected_unchanged(
        db_path,
        engine,
        sqlite_migrate,
        (
            "matching_runs contains 1 HELD row(s)",
            "audit_events contains 1 row(s) with actions unsupported by revision 0014",
        ),
        session=db,
    )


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

    # Verify Annex C proposal rows are present; inactivity is covered by roundtrip tests.
    policy_names = {
        r[0] for r in db.execute(text("SELECT policy_name FROM retention_policies"))
    }
    assert "IMPORT_BATCHES_RAW_RETENTION" in policy_names
    assert "CANONICAL_MEMBERSHIPS_RETENTION" in policy_names


def _check_scope_keys(db):
    from itertools import product

    users = [
        User(username=f"scope{i}", email=f"scope{i}@example.org", password_hash="hash", full_name="Scope")
        for i in range(2)
    ]
    system = SourceSystem(source_code="SCOPE", source_name="Scope", system_type="CRM", entity_type="ACCOUNT")
    db.add_all([*users, system])
    db.flush()
    # Every null pattern, including the empty string distinct from NULL.
    for source, kind, label in product((None, system.id), (None, "ACCOUNT"), (None, "", "sales")):
        key = dict(user_id=users[0].id, source_system_id=source, entity_type=kind, access_label=label)
        db.add(UserAccessScope(**key))
        db.flush()
        with pytest.raises(IntegrityError):
            with db.begin_nested():
                db.add(UserAccessScope(**key, can_export=True))
                db.flush()
    db.add(UserAccessScope(user_id=users[1].id))
    db.flush()
    assert db.query(UserAccessScope).filter(UserAccessScope.user_id.in_([u.id for u in users])).count() == 13


def test_scope_keys(migrated_0015_db):
    _check_scope_keys(migrated_0015_db[2])


def _check_unlink_history(db):
    from backend.models.access_control import Role, UserRole
    from backend.review.resolution_service import LegacyResolutionConflict, ResolutionService, UnlinkPairRequest

    _seed_duplicate_pair_constraint_history(db)
    checker = User(username="checker", email="checker@example.org", password_hash="hash", full_name="Checker")
    db.add(checker)
    db.flush()
    role = db.query(Role).filter_by(role_code="APPROVER").one()
    db.add_all([
        UserRole(user_id=checker.id, role_id=role.id),
        UserAccessScope(user_id=checker.id, entity_type="ACCOUNT", access_label="internal_sales"),
    ])
    db.flush()
    rows = db.query(PairDecisionConstraint)
    history = {row.id: row.review_decision_id for row in rows.filter_by(is_active=False)}
    assert len(history) == 2
    first = db.get(PairDecisionConstraint, next(iter(history)))
    request = UnlinkPairRequest(source_record_a_id=str(first.source_record_b_id),
                                source_record_b_id=str(first.source_record_a_id),
                                unlink_reason="preserve distinct history")
    service = ResolutionService()
    watched = (ReviewDecision, ReviewTask, AuditEvent, CandidatePair)
    counts = {model: db.query(model).count() for model in watched}
    for _ in range(2):
        with pytest.raises(LegacyResolutionConflict, match="approved W06 pair review"):
            service.unlink_pair(db, request, checker.id, checker.username)
    assert rows.filter_by(is_active=True).count() == 0
    assert {model: db.query(model).count() for model in watched} == counts
    assert {row.id: row.review_decision_id for row in rows.filter_by(is_active=False)} == history

    # Exercise the 0015 partial unique index independently of the retired route.
    active = PairDecisionConstraint(
        source_record_a_id=first.source_record_a_id,
        source_record_b_id=first.source_record_b_id,
        constraint_type="MUST_NOT_MERGE",
        review_decision_id=first.review_decision_id,
        is_active=True,
    )
    db.add(active)
    db.flush()
    assert active.is_active and active.id not in history
    assert rows.filter_by(is_active=True).one().id == active.id
    assert {row.id: row.review_decision_id for row in rows.filter_by(is_active=False)} == history
    with pytest.raises(IntegrityError):
        with db.begin_nested():
            first.is_active = True
            db.flush()


def test_unlink_history(migrated_0015_db):
    _check_unlink_history(migrated_0015_db[2])


def _seed_duplicate_runs(session):
    now = datetime.now(timezone.utc)
    source = SourceSystem(
        source_code="PREFLIGHT_SYS",
        source_name="Preflight system",
        system_type="CRM",
        entity_type="ACCOUNT",
    )
    run = MatchingRun(run_code="PREFLIGHT_RUN", entity_pool="ACCOUNT", status="RUNNING")
    session.add_all([source, run])
    session.flush()
    batches = [
        ImportBatch(
            batch_code=f"PREFLIGHT_BATCH_{number}",
            source_system_id=source.id,
            batch_type="FULL",
            file_name=f"preflight_{number}.csv",
            file_checksum=str(number) * 64,
            file_size_bytes=1,
        )
        for number in (1, 2)
    ]
    session.add_all(batches)
    session.flush()
    run_sources = [
        RunSource(
            matching_run_id=run.id,
            import_batch_id=batch.id,
            source_system_id=source.id,
            snapshot_cutoff=now,
        )
        for batch in batches
    ]
    session.add_all(run_sources)
    session.commit()
    return run, source
