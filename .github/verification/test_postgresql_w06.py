"""PostgreSQL-only assertions selected by the disposable W06 verifier."""

from concurrent.futures import ThreadPoolExecutor
from queue import Queue
from threading import Event
from time import monotonic, sleep
from uuid import UUID, uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import Text, event, inspect, text
from sqlalchemy.exc import DBAPIError, OperationalError
from sqlalchemy.orm import Session, sessionmaker

from backend.canonical.activation_service import CanonicalActivationService
from backend.canonical.contact_account_resolver import ContactAccountResolver
from backend.canonical.golden_record_service import FieldConsolidationPolicy, GoldenRecordService
from backend.models.canonical import CanonicalEntity, CanonicalField, CanonicalMembership, EntityRelationship
from backend.models.governance import AuditEvent
from backend.models.intake import SourceRecordVersion
from backend.models.review import ReviewDecision, ReviewTask
from backend.review.approval_service import AdjudicationAction
from scripts.verify_postgresql_intake_concurrency import seed_historical_evidence, sqlstate
from scripts.verify_postgresql_triggers import (
    create_fixture, expect_trigger_error, verify_revision, verify_review_workflow, verify_triggers,
)
from test_historical_f2_migration import verify_historical_f2
from test_w06_migration_safety import NEW_FOREIGN_KEYS, seed_w06_history, table_rows
from test_w06_review_persistence import (
    _gold_fixture, _gold_name, _gold_provenance, _pair_version_map, _relationship_candidates,
    _relationship_prior, _snapshot_adjudicate, _snapshot_approve, _snapshot_inputs, _snapshot_intake,
    _snapshot_persist, _snapshot_submit, migrated_db, snapshot_db, snapshot_reviewers,
)

VERSION_TRIGGER = ("source_record_versions", "trg_source_record_versions_immutable_raw", "UPDATE")
VERSION_FUNCTION = "fn_prevent_source_version_raw_update()"


@pytest.fixture
def postgres(request):
    manager = request.config.pluginmanager.get_plugin("w06_postgresql_databases")
    assert manager is not None, "Use the disposable W06 PostgreSQL verifier"
    return manager


def _revision(engine):
    with engine.connect() as connection:
        return MigrationContext.configure(connection).get_current_revision()


def test_historical_f2_upgrade_postgresql(postgres, tmp_path):
    with postgres.database() as engine:
        def migrate(revision):
            postgres.migrate(engine, revision)

        migrate("0012")
        verify_historical_f2(engine, migrate, tmp_path)


def _trigger_events(engine):
    with engine.connect() as connection:
        return set(connection.execute(text("""
            SELECT event_object_table, trigger_name, event_manipulation
            FROM information_schema.triggers
            WHERE trigger_schema = current_schema() AND action_timing = 'BEFORE'
        """)))


def _schema(engine):
    catalog = inspect(engine)
    return {
        table: (
            [(col["name"], str(col["type"]), col["nullable"], col["default"])
             for col in catalog.get_columns(table)],
            catalog.get_pk_constraint(table),
            sorted(catalog.get_foreign_keys(table), key=lambda row: row["name"] or ""),
            sorted(catalog.get_check_constraints(table), key=lambda row: row["name"] or ""),
            sorted(catalog.get_unique_constraints(table), key=lambda row: row["name"] or ""),
            sorted(catalog.get_indexes(table), key=lambda row: row["name"]),
        )
        for table in catalog.get_table_names()
    }


def _w06_constraints(engine):
    catalog = inspect(engine)
    tables = ("candidate_pairs", "canonical_memberships", "canonical_fields", "export_jobs")
    keys = {item["name"]: (item["constrained_columns"][0], item["referred_table"],
                           item["options"].get("ondelete"))
            for table in tables for item in catalog.get_foreign_keys(table)}
    foreign_key_rules = {
        name: (column, table, None if action == "NO ACTION" else action)
        for name, (column, table, action) in NEW_FOREIGN_KEYS.items()
    }
    assert {name: keys[name] for name in foreign_key_rules} == foreign_key_rules
    indexes = {index["name"] for table in tables for index in catalog.get_indexes(table)}
    assert {
        "ix_candidate_pairs_left_source_record_version_id",
        "ix_candidate_pairs_right_source_record_version_id",
        "ix_canonical_memberships_source_record_version_id",
        "ix_canonical_fields_review_decision_id",
        "ix_export_jobs_superseded_by_job_id",
    } <= indexes
    assert "uq_review_task_decision" in {
        item["name"] for item in catalog.get_unique_constraints("review_decisions")
    }
    assert "uq_export_job_item" in {
        item["name"] for item in catalog.get_unique_constraints("export_manifest_items")
    }
    provenance = next(column for column in catalog.get_columns("candidate_pair_evidence")
                      if column["name"] == "provenance")
    assert isinstance(provenance["type"], Text) and not provenance["nullable"]


def _historical_database(postgres, engine):
    postgres.migrate(engine, "0010")
    with engine.begin() as connection:
        pair, versions, evidence = seed_historical_evidence(connection)
    original = table_rows(engine)["candidate_pair_evidence"]
    postgres.migrate(engine, "0011")
    assert table_rows(engine)["candidate_pair_evidence"] == original
    return seed_w06_history(engine, pair, versions, evidence)


def test_fresh_database(postgres):
    graph = ScriptDirectory.from_config(postgres.config())
    heads = graph.get_heads()
    assert len(heads) == 1
    assert graph.get_revision("0013").down_revision == "0012"
    assert {f"{revision:04d}" for revision in range(1, 13)} <= {
        step.revision for step in graph.iterate_revisions(heads[0], "base")
    }
    with postgres.database() as engine:
        assert _revision(engine) is None
        postgres.migrate(engine, heads[0])
        with engine.connect() as db:
            verify_revision(db, graph)
        _w06_constraints(engine)
        triggers = _trigger_events(engine)
        assert len(triggers - {VERSION_TRIGGER}) >= 5
        assert VERSION_TRIGGER in triggers


def test_populated_upgrade_and_reupgrade(postgres):
    with postgres.database() as engine:
        _historical_database(postgres, engine)
        before = table_rows(engine)
        old_schema = _schema(engine)
        triggers = _trigger_events(engine)
        assert len(triggers) >= 5
        assert all(before[name][1] for name in (
            "candidate_pair_evidence", "review_decisions", "canonical_memberships", "canonical_fields",
            "canonical_field_provenance", "entity_relationships", "export_jobs", "export_manifest_items",
        ))
        postgres.migrate(engine, "0012")
        assert _revision(engine) == "0012"
        assert table_rows(engine, before) == before
        _w06_constraints(engine)
        assert _trigger_events(engine) == triggers
        upgraded = table_rows(engine), _schema(engine)

        postgres.migrate(engine, "0011", downgrade=True)
        assert _revision(engine) == "0011"
        assert (table_rows(engine), _schema(engine)) == (before, old_schema)
        assert _trigger_events(engine) == triggers

        postgres.migrate(engine, "0012")
        assert _revision(engine) == "0012"
        assert (table_rows(engine), _schema(engine)) == upgraded
        assert _trigger_events(engine) == triggers

        def verify_source_version_upgrade():
            postgres.migrate(engine, "0013")
            assert _revision(engine) == "0013"
            assert (table_rows(engine), _schema(engine)) == upgraded
            assert _trigger_events(engine) == triggers | {VERSION_TRIGGER}
            with engine.connect() as db:
                assert db.scalar(text("SELECT to_regprocedure(:name)"), {"name": VERSION_FUNCTION})

        verify_source_version_upgrade()
        postgres.migrate(engine, "0012", downgrade=True)
        assert _revision(engine) == "0012"
        assert (table_rows(engine), _schema(engine)) == upgraded
        assert _trigger_events(engine) == triggers
        with engine.connect() as db:
            assert db.scalar(text("SELECT to_regprocedure(:name)"), {"name": VERSION_FUNCTION}) is None
        verify_source_version_upgrade()


def test_downgrade_rejects_w06_history(postgres):
    with postgres.database() as engine:
        history = _historical_database(postgres, engine)
        postgres.migrate(engine, "0012")
        with engine.begin() as connection:
            changed = connection.execute(
                text("UPDATE export_jobs SET permitted_audience = :audience WHERE id = :id"),
                {"audience": "synthetic", "id": history["export_jobs"]},
            )
            assert changed.rowcount == 1
        prior = table_rows(engine), _schema(engine), _trigger_events(engine)
        with pytest.raises(RuntimeError, match="Cannot downgrade revision 0012: export_jobs"):
            postgres.migrate(engine, "0011", downgrade=True)
        assert _revision(engine) == "0012"
        assert (table_rows(engine), _schema(engine), _trigger_events(engine)) == prior


def test_upgrade_ddl_rolls_back(postgres):
    with postgres.database() as engine:
        _historical_database(postgres, engine)
        prior = table_rows(engine), _schema(engine), _trigger_events(engine)

        def fail_after_w06_ddl(connection, cursor, query, params, context, executemany):
            index = "create index ix_candidate_pairs_right_source_record_version_id"
            if index in query.lower().replace('"', ""):
                raise RuntimeError("Injected failure after PostgreSQL W06 DDL")

        event.listen(engine, "after_cursor_execute", fail_after_w06_ddl)
        try:
            with pytest.raises(RuntimeError, match="Injected failure after PostgreSQL W06 DDL"):
                postgres.migrate(engine, "0012")
        finally:
            event.remove(engine, "after_cursor_execute", fail_after_w06_ddl)
        assert _revision(engine) == "0011"
        assert (table_rows(engine), _schema(engine), _trigger_events(engine)) == prior


def test_preserves_pr14_triggers_and_rollback(postgres):
    with postgres.database() as engine:
        postgres.migrate(engine)
        before = table_rows(engine)
        with engine.connect() as connection:
            tx = connection.begin()
            try:
                verify_revision(connection, ScriptDirectory.from_config(postgres.config()))
                with Session(bind=connection, join_transaction_mode="create_savepoint") as session:
                    fixture = create_fixture(session)
                    decision, audit = verify_review_workflow(session, fixture)
                verify_triggers(connection, fixture["record_id"], decision, audit)
                with pytest.raises(DBAPIError) as violation, connection.begin_nested():
                    connection.execute(text(
                        "UPDATE source_records SET source_system_id = :invalid WHERE id = :record_id"
                    ), {"invalid": uuid4(), "record_id": fixture["record_id"]})
                assert sqlstate(violation.value) == "23503"
            finally:
                tx.rollback()
        assert table_rows(engine) == before


def test_historical_source_version_protects_raw_payload(postgres):
    with postgres.database() as engine:
        postgres.migrate(engine, "0012")
        with engine.begin() as connection:
            _, versions, _ = seed_historical_evidence(connection)
            version, json_null_version = versions.values()
            connection.execute(text("""
                UPDATE source_record_versions SET raw_payload = CAST('null' AS JSON) WHERE id = :id
            """), {"id": json_null_version})
        postgres.migrate(engine)
        before = table_rows(engine)["source_record_versions"]
        with engine.connect() as connection:
            tx = connection.begin()
            try:
                column_type = connection.scalar(text("""
                    SELECT CAST(pg_typeof(raw_payload) AS TEXT) FROM source_record_versions WHERE id = :id
                """), {"id": version})
                assert column_type == "json"
                no_op = text("UPDATE source_record_versions SET raw_payload = raw_payload WHERE id = :id")
                for version_id in (version, json_null_version):
                    assert connection.execute(no_op, {"id": version_id}).rowcount == 1
                assert connection.execute(text("""
                    UPDATE source_record_versions
                    SET is_current = FALSE, effective_to = effective_from + INTERVAL '1 second'
                    WHERE id = :id
                """), {"id": version}).rowcount == 1
                expect_trigger_error(connection, """
                    UPDATE source_record_versions SET raw_payload = CAST(:payload AS JSON)
                    WHERE id = :id
                """, {"payload": '{"legal_name":"Synthetic forbidden replacement"}', "id": version},
                    "IMMUTABILITY_VIOLATION")
                expect_trigger_error(connection, """
                    UPDATE source_record_versions SET raw_payload = NULL WHERE id = :id
                """, {"id": json_null_version}, "IMMUTABILITY_VIOLATION")
                with Session(bind=connection, join_transaction_mode="create_savepoint") as session:
                    session.get(SourceRecordVersion, version).raw_payload = {"legal_name": "Forbidden ORM write"}
                    with pytest.raises(DBAPIError, match="IMMUTABILITY_VIOLATION") as violation:
                        session.flush()
                    assert sqlstate(violation.value) == "P0001"
                    session.rollback()
            finally:
                tx.rollback()
        assert table_rows(engine)["source_record_versions"] == before


def _approve_pair(session, reviewers):
    pair = _snapshot_persist(session, *_snapshot_inputs(session))
    return _snapshot_approve(session, pair, reviewers), _pair_version_map(pair)


def _memberships(session):
    return {row.source_record_id: row.source_record_version_id for row in session.query(CanonicalMembership)}


def _backend_pid(session):
    return session.scalar(text("SELECT pg_backend_pid()"))


def _wait_for_lock(engine, waiter, owner):
    deadline = monotonic() + 7
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as observer:
        while monotonic() < deadline:
            blockers = observer.scalar(text("SELECT pg_blocking_pids(:pid)"), {"pid": waiter})
            if owner in blockers:
                return
            sleep(0.04)
    pytest.fail("Expected PostgreSQL row lock was not observed")


def test_intake_serializes_with_forbidden_source_version_update(snapshot_db):
    engine = snapshot_db.bind
    record, old_version = _snapshot_intake(snapshot_db, "CRM_A", "Acme Alpha")
    old = snapshot_db.get(SourceRecordVersion, old_version)
    original = old.raw_payload
    snapshot_db.rollback()
    owner_pids, updater_pids = Queue(), Queue()
    release = Event()

    def intake():
        with Session(engine) as session:
            @event.listens_for(session, "before_commit", once=True)
            def hold_version_row(locked):
                locked.flush()
                owner_pids.put(_backend_pid(locked))
                assert release.wait(12)

            return _snapshot_intake(session, "CRM_A", "Synthetic new current version")

    def rewrite():
        with engine.connect() as connection, connection.begin():
            connection.exec_driver_sql("SET LOCAL statement_timeout = '10s'")
            updater_pids.put(connection.scalar(text("SELECT pg_backend_pid()")))
            expect_trigger_error(connection, """
                UPDATE source_record_versions SET raw_payload = CAST(:payload AS JSON) WHERE id = :id
            """, {"payload": '{"legal_name":"Forbidden concurrent write"}', "id": old_version},
                "IMMUTABILITY_VIOLATION")

    with ThreadPoolExecutor(max_workers=2) as workers:
        writer = workers.submit(intake)
        try:
            owner = owner_pids.get(timeout=7)
            updater = workers.submit(rewrite)
            _wait_for_lock(engine, updater_pids.get(timeout=5), owner)
        finally:
            release.set()
        new_record, new_version = writer.result(timeout=10)
        updater.result(timeout=10)

    assert new_record == record
    old = snapshot_db.get(SourceRecordVersion, old_version)
    current = snapshot_db.query(SourceRecordVersion).filter_by(source_record_id=record, is_current=True).one()
    assert old.raw_payload == original and not old.is_current
    assert current.id == new_version and current.version_number == old.version_number + 1
    assert old.effective_to == current.effective_from
    assert current.raw_payload["legal_name"] == "Synthetic new current version"


def test_source_advances_between_proposal_and_approval(snapshot_db, snapshot_reviewers):
    maker, checker = snapshot_reviewers
    pair = _snapshot_persist(snapshot_db, *_snapshot_inputs(snapshot_db))
    expected = _pair_version_map(pair)
    task = _snapshot_submit(snapshot_db, pair, maker)
    with sessionmaker(bind=snapshot_db.bind)() as intake:
        record, new_version = _snapshot_intake(intake, "CRM_A", "Changed after Maker proposed")
    assert new_version != expected[record]
    with pytest.raises(RuntimeError, match="Stale evidence conflict"):
        _snapshot_adjudicate(snapshot_db, task, checker, AdjudicationAction.APPROVE)
    assert snapshot_db.get(ReviewTask, task).status == "IN_PROGRESS"
    assert snapshot_db.query(ReviewDecision).filter_by(review_task_id=task).count() == 0
    assert snapshot_db.query(AuditEvent).filter_by(event_type="DECISION_APPROVED").count() == 0
    assert _pair_version_map(pair) == expected
    assert not _memberships(snapshot_db)


def test_activation_blocks_intake_until_commit(snapshot_db, snapshot_reviewers):
    decision, expected = _approve_pair(snapshot_db, snapshot_reviewers)
    engine = snapshot_db.bind
    sessions = sessionmaker(bind=engine, autoflush=False)
    waiting = Queue()

    def writer():
        with sessions() as session:
            waiting.put(_backend_pid(session))
            return _snapshot_intake(session, "CRM_A", "Updated after activation released the lock")

    owner = _backend_pid(snapshot_db)
    CanonicalActivationService().activate_from_decision(snapshot_db, decision)
    with ThreadPoolExecutor(max_workers=1) as workers:
        update = workers.submit(writer)
        try:
            _wait_for_lock(engine, waiting.get(timeout=7), owner)
            assert _memberships(snapshot_db) == expected
            snapshot_db.commit()
        finally:
            snapshot_db.rollback()
        record, new_version = update.result(timeout=10)
    assert new_version != expected[record]
    assert _memberships(snapshot_db) == expected


def test_intake_lock_rejects_activation_with_nowait(snapshot_db, snapshot_reviewers):
    decision, expected = _approve_pair(snapshot_db, snapshot_reviewers)
    sessions = sessionmaker(bind=snapshot_db.bind, autoflush=False)
    intake_locked, release = Event(), Event()

    def writer():
        with sessions() as session:
            @event.listens_for(session, "before_commit", once=True)
            def hold_before_commit(locked_session):
                locked_session.flush()
                intake_locked.set()
                assert release.wait(9)

            return _snapshot_intake(session, "CRM_A", "New version holds the source record lock")

    activator = CanonicalActivationService()
    with ThreadPoolExecutor(max_workers=1) as workers:
        update = workers.submit(writer)
        try:
            assert intake_locked.wait(7)
            with pytest.raises(ValueError, match="Source snapshot is busy") as busy:
                activator.activate_from_decision(snapshot_db, decision)
            assert isinstance(busy.value.__cause__, OperationalError)
            assert sqlstate(busy.value.__cause__) == "55P03"
            assert not _memberships(snapshot_db)
        finally:
            release.set()
        record, new_version = update.result(timeout=10)
    assert new_version != expected[record]
    with pytest.raises(ValueError, match="no longer current"):
        activator.activate_from_decision(snapshot_db, decision)
    assert not _memberships(snapshot_db)
    assert snapshot_db.query(CanonicalEntity).count() == 0


def test_two_golden_writers_serialize(snapshot_db):
    records = [(UUID(item.source_record_id), UUID(str(item.version_id))) for item in _snapshot_inputs(snapshot_db)]
    entity = _gold_fixture(snapshot_db, records)
    GoldenRecordService().consolidate_entity(snapshot_db, entity)
    original = _gold_name(snapshot_db, entity)
    original_id = original.id
    original_provenance = _gold_provenance(snapshot_db, original).source_record_version_id
    snapshot_db.commit()

    policy = FieldConsolidationPolicy(field_name="legal_name", source_priority_weights={"CRM_A": 5, "CRM_B": 40})
    engine = snapshot_db.bind
    sessions = sessionmaker(bind=engine, autoflush=False)
    waiting = Queue()
    service = GoldenRecordService(policies={"legal_name": policy})

    def replay():
        with sessions() as session:
            waiting.put(_backend_pid(session))
            result = service.consolidate_entity(session, entity)
            session.commit()
            return result.provenance_records_created

    owner = _backend_pid(snapshot_db)
    assert service.consolidate_entity(snapshot_db, entity).provenance_records_created > 0
    with ThreadPoolExecutor(max_workers=1) as workers:
        second = workers.submit(replay)
        try:
            _wait_for_lock(engine, waiting.get(timeout=7), owner)
            snapshot_db.commit()
        finally:
            snapshot_db.rollback()
        assert second.result(timeout=10) == 0
    current = _gold_name(snapshot_db, entity)
    previous = snapshot_db.get(CanonicalField, original_id)
    assert current.id != previous.id and not previous.is_current
    assert previous.valid_to == current.valid_from
    assert _gold_provenance(snapshot_db, previous).source_record_version_id == original_provenance
    assert _gold_provenance(snapshot_db, current).source_record_version_id != original_provenance


def test_concurrent_held_proposals_do_not_duplicate(snapshot_db):
    contact, source, account_a, _ = _relationship_candidates(snapshot_db)
    active = _relationship_prior(snapshot_db, contact, account_a, source)
    sessions = sessionmaker(bind=snapshot_db.bind, autoflush=False)
    ContactAccountResolver().resolve_contacts(snapshot_db)

    def competing_proposal():
        with sessions() as session:
            with pytest.raises(OperationalError) as locked:
                ContactAccountResolver().resolve_contacts(session)
            return sqlstate(locked.value)

    try:
        with ThreadPoolExecutor(max_workers=1) as workers:
            assert workers.submit(competing_proposal).result(timeout=9) == "55P03"
        snapshot_db.commit()
    finally:
        snapshot_db.rollback()
    with sessions() as session:
        ContactAccountResolver().resolve_contacts(session)
        session.commit()
        assert session.query(EntityRelationship).filter_by(from_canonical_id=contact, status="HELD").count() == 1
        original = session.get(EntityRelationship, active)
        assert original.status == "ACTIVE" and original.valid_to is None
        assert session.query(AuditEvent).filter_by(event_type="RELATIONSHIP_HELD").count() == 1
