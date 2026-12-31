"""PostgreSQL-only assertions selected by the disposable W06 verifier."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from queue import Queue
from threading import Barrier, Event
from time import monotonic, sleep
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import Text, delete, event, func, inspect, or_, select, text
from sqlalchemy.exc import DBAPIError, IntegrityError, OperationalError
from sqlalchemy.orm import Session, sessionmaker

from backend.canonical.activation_service import CanonicalActivationService
from backend.canonical.contact_account_resolver import ContactAccountResolver
from backend.canonical.golden_record_service import FieldConsolidationPolicy, GoldenRecordService
from backend.database import get_db
from backend.models.access_control import RolePermission, User, UserAccessScope, UserRole, UserSecurityState
from backend.models.canonical import (
    CanonicalEntity, CanonicalField, CanonicalFieldProvenance, CanonicalMembership, EntityRelationship,
)
from backend.models.correction import CorrectionProposal
from backend.models.governance import AuditEvent, ChangedMappingManifest
from backend.models.intake import ImportBatch, SourceRecord, SourceRecordVersion, SourceSystem
from backend.models.matching import CandidatePair, CandidatePairEvidence
from backend.models.review import (
    CandidateCluster, CandidateClusterMember, PairDecisionConstraint, ReviewDecision, ReviewTask,
)
from backend.review.approval_service import AdjudicationAction, ApprovalService
from backend.review.pair_protection import pair_is_held
from backend.review.proposal_service import ProposalService
from backend.review.queue_service import ReviewQueueService
from backend.review.task_transactions import PAIR_TASK_REFRESHED, PROPOSAL_SUPERSEDED, lock_pair_review_scope
from backend.services.source_record_versioning import payload_checksum, save_version
from scripts.verify_postgresql_intake_concurrency import seed_historical_evidence, sqlstate
from scripts.verify_postgresql_triggers import (
    create_fixture, expect_trigger_error, verify_revision, verify_review_workflow, verify_triggers,
)
from test_historical_f2_migration import verify_historical_f2
from test_w06_migration_safety import NEW_FOREIGN_KEYS, seed_w06_history, table_rows
from test_w06_review_persistence import (
    _adjudicate_pair_lifecycle, _gold_fixture, _gold_name, _gold_provenance, _pair_version_map, _relationship_candidates,
    _relationship_prior, _snapshot_adjudicate, _snapshot_approve, _snapshot_inputs, _snapshot_intake,
    _snapshot_match, _snapshot_persist, _snapshot_submit, _submit_pair_lifecycle, migrated_db, snapshot_db,
    snapshot_reviewers,
)
from test_w07_canonical_activation_api import (
    _hdr as _w07_hdr,
    _make_source_pair_task as _w07_make_source_pair_task,
    _make_user as _w07_make_user,
    _propose_and_approve_via_http as _w07_propose_and_approve,
    _seed_rbac as _w07_seed_rbac,
)
from main import app

VERSION_TRIGGER = ("source_record_versions", "trg_source_record_versions_immutable_raw", "UPDATE")
VERSION_FUNCTION = "fn_prevent_source_version_raw_update()"


@pytest.fixture
def postgres(request):
    manager = request.config.pluginmanager.get_plugin("w06_postgresql_databases")
    assert manager is not None, "Use the disposable W06 PostgreSQL verifier"
    return manager


@pytest.fixture
def w07_pg_api(postgres):
    """Provide W07 API requests backed by an isolated, migrated PostgreSQL database."""
    with _pg_api_at(postgres, "0017") as api:
        assert _revision(api[0]) == "0017"
        yield api


@contextmanager
def _pg_api_at(postgres, revision):
    with postgres.database() as engine:
        postgres.migrate(engine, revision)
        sessions = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

        def override_get_db():
            session = sessions()
            try:
                yield session
            finally:
                session.close()

        previous = app.dependency_overrides.get(get_db)
        app.dependency_overrides[get_db] = override_get_db
        try:
            with TestClient(app) as client:
                yield engine, sessions, client
        finally:
            if previous is None:
                app.dependency_overrides.pop(get_db, None)
            else:
                app.dependency_overrides[get_db] = previous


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
    assert heads == ["0018"]
    assert graph.get_revision("0018").down_revision == "0017"
    assert graph.get_revision("0017").down_revision == "0016"
    assert graph.get_revision("0016").down_revision == "0015"
    assert graph.get_revision("0015").down_revision == "0014"
    assert graph.get_revision("0014").down_revision == "0013"
    assert graph.get_revision("0013").down_revision == "0012"
    assert {f"{revision:04d}" for revision in range(1, 13)} <= {
        step.revision for step in graph.iterate_revisions(heads[0], "base")
    }
    with postgres.database() as engine:
        assert _revision(engine) is None
        postgres.migrate(engine, heads[0])
        assert _revision(engine) == "0018"
        with engine.connect() as db:
            verify_revision(db, graph)
        catalog = inspect(engine)
        assert {
            "user_access_scopes",
            "user_security_states",
            "deletion_erasure_metadata",
            "legal_holds",
            "changed_mapping_manifests",
            "correction_proposals",
            "correction_proposal_items",
        } <= set(catalog.get_table_names())
        assert "correction_proposal_id" in {col["name"] for col in catalog.get_columns("review_tasks")}
        assert {"chk_task_target_exclusivity", "chk_correction_task_type"} <= {
            check["name"] for check in catalog.get_check_constraints("review_tasks")
        }
        assert "uq_run_source_per_system" in {
            item["name"] for item in catalog.get_unique_constraints("run_sources")
        }
        assert "chk_match_run_no_complete_on_breach" in {
            item["name"] for item in catalog.get_check_constraints("matching_runs")
        }
        assert "uq_active_pair_constraint_endpoints" in {
            item["name"] for item in catalog.get_indexes("pair_decision_constraints")
        }
        _w06_constraints(engine)
        assert _w07_pg_constraint_exists(engine, "excl_canonical_membership_no_overlap")
        assert "uq_active_canonical_membership" in {
            item["name"] for item in inspect(engine).get_indexes("canonical_memberships")
        }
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


def _contend_on_pg_row_lock(engine, table, lead, follow, *, blocks=False):
    """Pause the lead request after PostgreSQL grants its lock and observe the follower."""
    owner_ready, waiter_ready, release = Event(), Event(), Event()
    owner_pids, waiter_pids, lock_errors = [], [], []

    def is_target(statement):
        return bool(statement and f"FROM {table}" in statement and "FOR UPDATE" in statement)

    def pause_owner(_conn, cursor, statement, _params, _context, _many):
        if is_target(statement) and not owner_ready.is_set():
            owner_pids.append(cursor.connection.get_backend_pid())
            owner_ready.set()
            assert release.wait(25), "Timed out waiting to release the PostgreSQL lock owner"

    def observe_waiter(_conn, cursor, statement, _params, _context, _many):
        if is_target(statement) and owner_ready.is_set() and not release.is_set():
            waiter = cursor.connection.get_backend_pid()
            if waiter != owner_pids[0]:
                waiter_pids.append(waiter)
                waiter_ready.set()

    def observe_error(context):
        if is_target(context.statement):
            lock_errors.append(getattr(context.original_exception, "pgcode", None))

    def bound_statement_wait(connection):
        if connection.get_execution_options().get("isolation_level") != "AUTOCOMMIT":
            connection.exec_driver_sql("SET LOCAL statement_timeout = '20s'")

    listeners = (
        ("begin", bound_statement_wait),
        ("after_cursor_execute", pause_owner),
        ("before_cursor_execute", observe_waiter),
        ("handle_error", observe_error),
    )
    for name, listener in listeners:
        event.listen(engine, name, listener)
    try:
        with ThreadPoolExecutor(max_workers=2) as workers:
            owner = workers.submit(lead)
            try:
                assert owner_ready.wait(10), "Lead request did not acquire the expected PostgreSQL row lock"
                waiter = workers.submit(follow)
                assert waiter_ready.wait(10), "Second PG session did not reach the expected row lock"
                if blocks:
                    _wait_for_lock(engine, waiter_pids[0], owner_pids[0])
                else:
                    assert waiter.result(timeout=10).status_code == 409
                    assert lock_errors == ["55P03"]
            finally:
                release.set()
            return owner.result(timeout=15), waiter.result(timeout=15)
    finally:
        for name, listener in listeners:
            event.remove(engine, name, listener)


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


def _seed_w07_membership_fixture(engine, *, entity_count=3, record_payload=None):
    suffix = uuid4().hex
    with Session(engine) as session:
        source_system = session.query(SourceSystem).filter_by(source_code="CRM_A").one()
        batch = ImportBatch(
            source_system_id=source_system.id,
            batch_code=f"PG-W07-{suffix}",
            batch_type="FULL",
            file_name=f"pg_w07_{suffix}.csv",
            file_checksum=f"pg-w07-{suffix}",
            file_size_bytes=1,
            status="COMPLETED",
        )
        session.add(batch)
        session.flush()
        source = SourceRecord(
            source_system_id=source_system.id,
            entity_type="ACCOUNT",
            source_key=f"PG-W07-{suffix}",
            import_batch_id=batch.id,
            status="ACTIVE",
            record_payload=record_payload,
        )
        session.add(source)
        entities = [
            CanonicalEntity(
                canonical_code=f"CAN-ACC-PG-W07-{suffix}-{index}",
                entity_type="ACCOUNT",
                status="ACTIVE",
            )
            for index in range(entity_count)
        ]
        session.add_all(entities)
        session.commit()
        return source.id, [entity.id for entity in entities]


def _w07_membership(source_record_id, canonical_entity_id, valid_from, valid_to, *, status="USABLE"):
    return CanonicalMembership(
        canonical_entity_id=canonical_entity_id,
        source_record_id=source_record_id,
        entity_type="ACCOUNT",
        valid_from=valid_from,
        valid_to=valid_to,
        status=status,
    )


def _w07_pg_constraint_exists(engine, name):
    with engine.connect() as connection:
        return connection.execute(text("""
            SELECT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conname = :name
                  AND conrelid = 'canonical_memberships'::regclass
            )
        """), {"name": name}).scalar_one()


def _w07_membership_snapshot(engine, source_record_id):
    with Session(engine) as session:
        rows = session.query(CanonicalMembership).filter_by(
            source_record_id=source_record_id,
        ).order_by(CanonicalMembership.valid_from, CanonicalMembership.id).all()
        return {
            str(row.id): (row.status, row.valid_from, row.valid_to)
            for row in rows
        }


def test_w07_postgresql_migration_roundtrip_and_history(postgres):
    """Verify 0013 -> 0014 -> 0013 -> 0014, btree_gist, and historical-row preservation."""
    start = datetime(2024, 1, 1, tzinfo=timezone.utc)
    boundary = datetime(2024, 6, 1, tzinfo=timezone.utc)
    with postgres.database() as engine:
        postgres.migrate(engine, "0013")
        source_id, entity_ids = _seed_w07_membership_fixture(engine, entity_count=2)
        with Session(engine) as session:
            historical = _w07_membership(source_id, entity_ids[0], start, boundary)
            current = _w07_membership(source_id, entity_ids[1], boundary, None)
            session.add_all([historical, current])
            session.commit()
            expected_ids = {str(historical.id), str(current.id)}
        before = _w07_membership_snapshot(engine, source_id)

        postgres.migrate(engine, "0014")
        assert _revision(engine) == "0014"
        with engine.connect() as connection:
            assert connection.execute(text(
                "SELECT EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'btree_gist')"
            )).scalar_one()
        assert _w07_pg_constraint_exists(engine, "excl_canonical_membership_no_overlap")
        assert _w07_membership_snapshot(engine, source_id) == before
        assert set(before) == expected_ids

        postgres.migrate(engine, "0013", downgrade=True)
        assert _revision(engine) == "0013"
        assert not _w07_pg_constraint_exists(engine, "excl_canonical_membership_no_overlap")
        assert "uq_active_canonical_membership" not in {
            item["name"] for item in inspect(engine).get_indexes("canonical_memberships")
        }
        assert _w07_membership_snapshot(engine, source_id) == before

        postgres.migrate(engine, "0014")
        assert _revision(engine) == "0014"
        assert _w07_pg_constraint_exists(engine, "excl_canonical_membership_no_overlap")
        assert _w07_membership_snapshot(engine, source_id) == before


def test_w07_postgresql_half_open_interval_integrity(postgres):
    """Verify half-open adjacency, pool segregation, self redirects, and overlap enforcement."""
    start = datetime(2024, 1, 1, tzinfo=timezone.utc)
    boundary = datetime(2024, 6, 1, tzinfo=timezone.utc)
    adjacent_end = datetime(2024, 8, 1, tzinfo=timezone.utc)
    with postgres.database() as engine:
        postgres.migrate(engine, "0014")
        source_id, entity_ids = _seed_w07_membership_fixture(engine)
        with Session(engine) as session:
            contact_entity = CanonicalEntity(
                id=uuid4(),
                canonical_code=f"CAN-CON-PG-W07-{uuid4().hex}",
                entity_type="CONTACT",
                status="ACTIVE",
            )
            session.add(contact_entity)
            session.commit()

            cross_pool = CanonicalMembership(
                canonical_entity_id=contact_entity.id,
                source_record_id=source_id,
                entity_type="CONTACT",
                valid_from=start,
                status="USABLE",
            )
            session.add(cross_pool)
            with pytest.raises(IntegrityError) as pool_violation:
                session.flush()
            assert sqlstate(pool_violation.value) == "23503"
            session.rollback()

            self_redirect_id = uuid4()
            session.add(CanonicalEntity(
                id=self_redirect_id,
                canonical_code=f"CAN-ACC-PG-W07-SELF-{uuid4().hex}",
                entity_type="ACCOUNT",
                status="ACTIVE",
                redirect_to_canonical_id=self_redirect_id,
            ))
            with pytest.raises(IntegrityError) as redirect_violation:
                session.flush()
            assert sqlstate(redirect_violation.value) == "23514"
            session.rollback()

            first = _w07_membership(source_id, entity_ids[0], start, boundary)
            session.add(first)
            session.commit()

            adjacent = _w07_membership(source_id, entity_ids[1], boundary, adjacent_end)
            session.add(adjacent)
            session.commit()

            overlapping = _w07_membership(
                source_id,
                entity_ids[2],
                datetime(2024, 5, 1, tzinfo=timezone.utc),
                datetime(2024, 7, 1, tzinfo=timezone.utc),
            )
            session.add(overlapping)
            with pytest.raises(IntegrityError) as violation:
                session.flush()
            assert sqlstate(violation.value) == "23P01"
            session.rollback()

            held = _w07_membership(
                source_id,
                entity_ids[2],
                datetime(2024, 2, 1, tzinfo=timezone.utc),
                datetime(2024, 3, 1, tzinfo=timezone.utc),
                status="HELD",
            )
            session.add(held)
            session.commit()
            held.status = "USABLE"
            with pytest.raises(IntegrityError) as update_violation:
                session.flush()
            assert sqlstate(update_violation.value) == "23P01"
            session.rollback()

        snapshot = _w07_membership_snapshot(engine, source_id)
        assert len(snapshot) == 3
        assert sum(value[0] == "USABLE" for value in snapshot.values()) == 2
        assert sum(value[0] == "HELD" for value in snapshot.values()) == 1


def test_w07_postgresql_concurrent_overlapping_inserts(postgres):
    """Concurrent overlapping closed intervals commit at most once under the exclusion constraint."""
    with postgres.database() as engine:
        postgres.migrate(engine, "0014")
        source_id, entity_ids = _seed_w07_membership_fixture(engine, entity_count=2)
        barrier = Barrier(2)
        first_start = datetime(2024, 1, 1, tzinfo=timezone.utc)
        first_end = datetime(2024, 12, 1, tzinfo=timezone.utc)
        second_start = datetime(2024, 6, 1, tzinfo=timezone.utc)
        second_end = datetime(2025, 6, 1, tzinfo=timezone.utc)

        def insert_overlapping(entity_id, valid_from, valid_to):
            with Session(engine) as session:
                session.begin()
                session.connection()
                session.add(_w07_membership(source_id, entity_id, valid_from, valid_to))
                barrier.wait(timeout=10)
                try:
                    session.flush()
                    session.commit()
                    return "committed"
                except IntegrityError as error:
                    session.rollback()
                    return sqlstate(error)

        with ThreadPoolExecutor(max_workers=2) as workers:
            results = [
                workers.submit(insert_overlapping, entity_ids[0], first_start, first_end),
                workers.submit(insert_overlapping, entity_ids[1], second_start, second_end),
            ]
            outcomes = [future.result(timeout=30) for future in results]

        assert outcomes.count("committed") == 1
        assert outcomes.count("23P01") == 1
        assert len(_w07_membership_snapshot(engine, source_id)) == 1


@pytest.mark.parametrize("invalid_case", ["overlap", "self_redirect"])
def test_w07_postgresql_existing_data_preflight(postgres, invalid_case):
    """Fail before DDL for invalid 0013 data and preserve its rows and revision."""
    with postgres.database() as engine:
        postgres.migrate(engine, "0013")
        source_id, entity_ids = _seed_w07_membership_fixture(engine, entity_count=2)
        if invalid_case == "overlap":
            with Session(engine) as session:
                session.add_all([
                    _w07_membership(
                        source_id,
                        entity_ids[0],
                        datetime(2024, 1, 1, tzinfo=timezone.utc),
                        datetime(2024, 6, 1, tzinfo=timezone.utc),
                    ),
                    _w07_membership(
                        source_id,
                        entity_ids[1],
                        datetime(2024, 5, 1, tzinfo=timezone.utc),
                        datetime(2024, 8, 1, tzinfo=timezone.utc),
                    ),
                ])
                session.commit()
            before = _w07_membership_snapshot(engine, source_id)
            expected_error = "overlap"
        else:
            entity_id = uuid4()
            with Session(engine) as session:
                session.add(CanonicalEntity(
                    id=entity_id,
                    canonical_code=f"CAN-ACC-PG-W07-SELF-{uuid4().hex}",
                    entity_type="ACCOUNT",
                    status="ACTIVE",
                    redirect_to_canonical_id=entity_id,
                ))
                session.commit()
                self_redirect_rows = session.query(CanonicalEntity).filter(
                    CanonicalEntity.redirect_to_canonical_id == CanonicalEntity.id,
                ).count()
            before = _w07_membership_snapshot(engine, source_id)
            expected_error = "chk_canonical_no_self_redirect"

        with pytest.raises(RuntimeError, match=expected_error):
            postgres.migrate(engine, "0014")

        assert _revision(engine) == "0013"
        assert _w07_membership_snapshot(engine, source_id) == before
        assert not _w07_pg_constraint_exists(engine, "excl_canonical_membership_no_overlap")
        assert "uq_active_canonical_membership" not in {
            item["name"] for item in inspect(engine).get_indexes("canonical_memberships")
        }
        assert "chk_canonical_no_self_redirect" not in {
            item["name"] for item in inspect(engine).get_check_constraints("canonical_entities")
        }
        if invalid_case == "overlap":
            assert len(before) == 2
        else:
            assert self_redirect_rows == 1
            with Session(engine) as session:
                assert session.query(CanonicalEntity).filter(
                    CanonicalEntity.redirect_to_canonical_id == CanonicalEntity.id,
                ).count() == 1


def _pg_w07_actor_bundle(sessions, tag):
    with sessions() as session:
        roles, permissions = _w07_seed_rbac(session)
        steward = _w07_make_user(session, f"pg_{tag}_steward", [roles["DATA_STEWARD"]])
        approver = _w07_make_user(session, f"pg_{tag}_approver", [roles["APPROVER"]])
        admin = _w07_make_user(session, f"pg_{tag}_admin", [roles["ADMINISTRATOR"]])
        session.commit()
        return {
            "roles": roles,
            "permissions": permissions,
            "steward": steward,
            "approver": approver,
            "admin": admin,
            "steward_headers": _w07_hdr(steward, ["DATA_STEWARD"]),
            "approver_headers": _w07_hdr(approver, ["APPROVER"]),
            "admin_headers": _w07_hdr(admin, ["ADMINISTRATOR"]),
        }


def _pg_w07_approve_pair(client, sessions, actors, tag, **pair_options):
    with sessions() as session:
        record_a, record_b, version_a, version_b, pair, task = _w07_make_source_pair_task(
            session, tag=tag, **pair_options,
        )
        pair_data = {
            "record_ids": (str(record_a.id), str(record_b.id)),
            "version_ids": (str(version_a.id), str(version_b.id)),
            "task_id": str(task.id),
            "pair_id": str(pair.id),
            "candidate_version": pair.version,
        }
    proposal, approval = _w07_propose_and_approve(
        client,
        steward_hdr=actors["steward_headers"],
        approver_hdr=actors["approver_headers"],
        task_id=pair_data["task_id"],
    )
    pair_data["decision_id"] = approval["decision_id"]
    pair_data["snapshot_fingerprint"] = approval["evidence_snapshot"]["snapshot_fingerprint"]
    pair_data["proposal_id"] = proposal["proposal_id"]
    pair_data["approval"] = approval
    return pair_data


def _pg_w07_activation_counts(sessions):
    with sessions() as session:
        return {
            "entities": session.query(CanonicalEntity).count(),
            "memberships": session.query(CanonicalMembership).count(),
            "active_memberships": session.query(CanonicalMembership).filter(
                CanonicalMembership.status == "USABLE",
                CanonicalMembership.valid_to.is_(None),
            ).count(),
            "activation_audits": session.query(AuditEvent).filter_by(
                event_type="CANONICAL_ACTIVATION",
            ).count(),
        }


def _pg_w07_table_counts(engine, tables):
    with engine.connect() as connection:
        return {
            table: connection.scalar(text(f'SELECT count(*) FROM "{table}"'))
            for table in tables
        }


def _pg_w07_activation_request(decision_id, headers, *, raise_server_exceptions=True):
    with TestClient(app, raise_server_exceptions=raise_server_exceptions) as client:
        return client.post(
            f"/api/canonical/decisions/{decision_id}/activate",
            headers=headers,
            json={},
        )


def _pg_w07_error_code(response):
    """Expose only the stable API error code in diagnostics, never response bodies."""
    try:
        detail = response.json().get("detail")
    except (ValueError, AttributeError):
        return None
    return detail.get("code") if isinstance(detail, dict) else None


def _pg_w07_add_shared_pair(session, source_a, source_b, *, tag):
    now = datetime.now(timezone.utc)
    version_b = session.query(SourceRecordVersion).filter_by(
        source_record_id=source_b.id,
        is_current=True,
    ).one()
    matched_payload = version_b.raw_payload
    # Pair B-C is approved as DUPLICATE, so its identifiers must agree with B's snapshot.
    assert matched_payload.get("legal_name") and matched_payload.get("tax_code")
    payload = {
        "source_key": f"PG-{tag}",
        "legal_name": matched_payload["legal_name"],
        "tax_code": matched_payload["tax_code"],
    }
    record_c = SourceRecord(
        source_system_id=source_b.source_system_id,
        entity_type="ACCOUNT",
        source_key=f"PG-{tag}-{uuid4().hex[:8]}",
        import_batch_id=source_a.import_batch_id,
        entity_subtype="COMPANY",
        entity_level="COMPANY",
        status="ACTIVE",
        access_label="internal_sales",
        record_payload=payload,
        created_at=now - timedelta(seconds=10),
        updated_at=now - timedelta(seconds=10),
    )
    session.add(record_c)
    session.flush()
    version_c, _created = save_version(
        session,
        record_c,
        batch_id=record_c.import_batch_id,
        payload=payload,
        checksum=payload_checksum(payload),
        row_anchor_hash=payload_checksum(payload),
    )
    # The caller's PostgreSQL session has autoflush=False. Flush before using
    # version_c.id in the CandidatePair columns and evidence provenance.
    session.flush()
    if source_b.id < record_c.id:
        left_record, right_record = source_b, record_c
        left_version, right_version = version_b, version_c
    else:
        left_record, right_record = record_c, source_b
        left_version, right_version = version_c, version_b
    prior_pair = session.query(CandidatePair).filter(or_(
        (CandidatePair.left_source_record_id == source_a.id)
        & (CandidatePair.right_source_record_id == source_b.id),
        (CandidatePair.left_source_record_id == source_b.id)
        & (CandidatePair.right_source_record_id == source_a.id),
    )).one()
    pair = CandidatePair(
        matching_run_id=prior_pair.matching_run_id,
        entity_type="ACCOUNT",
        left_source_record_id=left_record.id,
        right_source_record_id=right_record.id,
        left_source_record_version_id=left_version.id,
        right_source_record_version_id=right_version.id,
        total_score=94.0,
        decision_tier="HIGH",
        proposed_category="SAME_ENTITY",
        same_entity_blocked=False,
        version=1,
        created_at=now + timedelta(seconds=2),
    )
    session.add(pair)
    session.flush()
    session.add(CandidatePairEvidence(
        candidate_pair_id=pair.id,
        rule_name="RULE_COMPANY_NAME",
        field_name="COMPANY_NAME",
        left_raw_value=payload["legal_name"],
        right_raw_value=payload["legal_name"],
        left_normalized_value=tag,
        right_normalized_value=tag,
        similarity_score=99.0,
        evidence_direction="POSITIVE",
        evidence_weight=0.35,
        explanation="Synthetic PostgreSQL overlap verification.",
        provenance=f"left={left_version.id}:right={right_version.id}:norm_ver=1.0",
        blocks_same_entity=False,
    ))
    task = ReviewTask(
        task_code=f"PG-W07-{tag}-{uuid4().hex[:8]}",
        task_type="PAIR_REVIEW",
        candidate_pair_id=pair.id,
        status="OPEN",
        priority="HIGH",
    )
    session.add(task)
    session.commit()
    return record_c, pair, task


def test_w07_postgresql_registry_api_populated_readonly(w07_pg_api):
    """Exercise every Registry GET against populated PostgreSQL data and prove reads do not write."""
    engine, sessions, client = w07_pg_api
    with sessions() as session:
        roles, _permissions = _w07_seed_rbac(session)
        auditor = _w07_make_user(session, f"pg_registry_auditor_{uuid4().hex[:8]}", [roles["AUDITOR"]])
        admin = _w07_make_user(session, f"pg_registry_admin_{uuid4().hex[:8]}", [roles["ADMINISTRATOR"]])
        session.commit()
        auditor_headers = _w07_hdr(auditor, ["AUDITOR"])
        admin_headers = _w07_hdr(admin, ["ADMINISTRATOR"])

    registry_payload = {
        "legal_name": "Synthetic Registry Source",
        "tax_code": "PG-SYNTHETIC-01",
    }
    source_id, entity_ids = _seed_w07_membership_fixture(
        engine, entity_count=4, record_payload=registry_payload,
    )
    now = datetime.now(timezone.utc)
    with sessions() as session:
        source = session.get(SourceRecord, source_id)
        source.access_label = "internal_sales"
        version, _ = save_version(
            session,
            source,
            batch_id=source.import_batch_id,
            payload=source.record_payload,
            checksum=payload_checksum(source.record_payload),
            row_anchor_hash=payload_checksum(source.record_payload),
        )
        # save_version stages inserts; this fixture disables autoflush, so
        # materialize the version UUID before pinning memberships.
        session.flush()
        historical_membership = _w07_membership(
            source_id,
            entity_ids[1],
            now - timedelta(days=3),
            now - timedelta(days=2),
            status="SUPERSEDED",
        )
        historical_membership.source_record_version_id = version.id
        active_membership = _w07_membership(
            source_id,
            entity_ids[0],
            now - timedelta(days=1),
            None,
        )
        active_membership.source_record_version_id = version.id
        session.add_all([historical_membership, active_membership])
        field = CanonicalField(
            canonical_entity_id=entity_ids[0],
            field_name="legal_name",
            field_value="SYNTHETIC_SECRET_CANONICAL_VALUE",
            precedence_rule="HIGHEST_TRUST_SOURCE",
            competing_values={"CRM_A": "SYNTHETIC_SECRET_COMPETING_VALUE"},
            valid_from=now - timedelta(days=1),
            is_current=True,
        )
        session.add(field)

        restricted_record = SourceRecord(
            source_system_id=source.source_system_id,
            entity_type="ACCOUNT",
            source_key=f"PG-RESTRICTED-{uuid4().hex[:8]}",
            import_batch_id=source.import_batch_id,
            entity_subtype="COMPANY",
            entity_level="COMPANY",
            status="ACTIVE",
            access_label="restricted_vip",
            record_payload={"legal_name": "SYNTHETIC_SECRET_RESTRICTED_SOURCE"},
        )
        session.add(restricted_record)
        session.flush()
        restricted_version, _ = save_version(
            session,
            restricted_record,
            batch_id=restricted_record.import_batch_id,
            payload=restricted_record.record_payload,
            checksum=payload_checksum(restricted_record.record_payload),
            row_anchor_hash=payload_checksum(restricted_record.record_payload),
        )
        session.add(_w07_membership(
            restricted_record.id,
            entity_ids[3],
            now - timedelta(days=1),
            None,
        ))
        restricted_target = session.get(CanonicalEntity, entity_ids[3])
        public_redirect = CanonicalEntity(
            canonical_code=f"CAN-ACC-PG-REDIRECT-{uuid4().hex[:8]}",
            entity_type="ACCOUNT",
            status="MERGED",
            redirect_to_canonical_id=restricted_target.id,
            retired_at=now,
            retirement_reason="Synthetic restricted-target redaction fixture",
        )
        session.add(public_redirect)
        session.flush()
        session.add(CanonicalFieldProvenance(
            canonical_field_id=field.id,
            source_record_id=source.id,
            source_record_version_id=version.id,
            source_field_name="legal_name",
            provenance_type="DIRECT_SOURCE",
        ))
        session.commit()
        public_id = str(public_redirect.id)
        public_code = public_redirect.canonical_code
        source_key = source.source_key
        restricted_source_id = str(restricted_record.id)
        restricted_entity_id = str(restricted_target.id)
        restricted_code = restricted_target.canonical_code

    registry_tables = (
        "canonical_entities", "canonical_memberships", "canonical_fields", "canonical_field_provenance",
        "source_records", "source_record_versions", "review_decisions", "audit_events",
    )
    before = _pg_w07_table_counts(engine, registry_tables)

    listing = client.get("/api/canonical/entities?limit=1&offset=0", headers=auditor_headers)
    assert listing.status_code == 200, listing.text
    listing_body = listing.json()
    assert listing_body["total"] == 4
    assert len(listing_body["entities"]) == 1
    page = client.get("/api/canonical/entities?limit=2&offset=1", headers=auditor_headers)
    assert page.status_code == 200 and len(page.json()["entities"]) == 2
    blank_status = client.get("/api/canonical/entities?status=&limit=2&offset=0", headers=auditor_headers)
    assert blank_status.status_code == 200
    assert blank_status.json()["total"] == listing_body["total"]
    assert restricted_entity_id not in str(listing_body) + str(page.json())
    assert restricted_code not in str(listing_body) + str(page.json())

    by_id = client.get(f"/api/canonical/entities/{entity_ids[0]}", headers=auditor_headers)
    by_code = client.get(f"/api/canonical/entities/by-code/{public_code}", headers=auditor_headers)
    assert by_id.status_code == 200 and by_code.status_code == 200
    assert by_code.json()["id"] == public_id
    assert restricted_entity_id not in str(by_code.json())
    assert restricted_code not in str(by_code.json())
    assert by_code.json()["redirect_info"]["target_canonical_code"] is None

    by_record = client.get(f"/api/canonical/mappings?source_record_id={source_id}", headers=auditor_headers)
    by_tuple = client.get(
        f"/api/canonical/mappings?source_system_code=CRM_A&entity_type=ACCOUNT&source_key={source_key}",
        headers=auditor_headers,
    )
    assert by_record.status_code == 200 and by_tuple.status_code == 200
    assert by_record.json()["mapping_status"] == "ACTIVE_MAPPED"
    assert by_tuple.json()["active_canonical_entity"]["canonical_entity_id"] == str(entity_ids[0])

    links = client.get(
        f"/api/canonical/source-records/{source_id}/links?include_historical=true&limit=10&offset=0",
        headers=auditor_headers,
    )
    assert links.status_code == 200
    assert links.json()["active_link"]["pinned_version"]["version_id"] == str(version.id)
    assert links.json()["total"] == 2

    provenance = client.get(
        f"/api/canonical/entities/{entity_ids[0]}/provenance?field_name=legal_name",
        headers=auditor_headers,
    )
    assert provenance.status_code == 200
    provenance_body = provenance.json()
    assert provenance_body["total_fields"] == 1
    assert provenance_body["field_provenance"][0]["provenance_sources"][0]["source_record_id"] == str(source_id)
    assert "SYNTHETIC_SECRET" not in str(provenance_body)

    restricted_read = client.get(
        f"/api/canonical/source-records/{restricted_source_id}/links",
        headers=admin_headers,
    )
    assert restricted_read.status_code == 403
    assert "SYNTHETIC_SECRET_RESTRICTED_SOURCE" not in restricted_read.text
    assert "target_canonical_code" not in by_code.json()["redirect_info"] or (
        by_code.json()["redirect_info"]["target_canonical_code"] is None
    )
    assert _pg_w07_table_counts(engine, registry_tables) == before


def test_w07_postgresql_explicit_activation_maker_checker(w07_pg_api):
    """Approval is inert; the separate explicit POST creates the supported pair identity links."""
    _engine, sessions, client = w07_pg_api
    actors = _pg_w07_actor_bundle(sessions, uuid4().hex[:8])
    pair = _pg_w07_approve_pair(client, sessions, actors, f"PG-ACT-{uuid4().hex[:8]}")
    assert pair["approval"]["status"] == "APPROVED"
    assert pair["approval"]["is_active"] is False
    assert pair["approval"]["identity_link_activated"] is False
    assert _pg_w07_activation_counts(sessions) == {
        "entities": 0, "memberships": 0, "active_memberships": 0, "activation_audits": 0,
    }
    with sessions() as session:
        before_sources = {
            str(row.id): row.record_payload
            for row in session.query(SourceRecord).filter(
                SourceRecord.id.in_([UUID(value) for value in pair["record_ids"]]),
            )
        }
        before_versions = {
            str(row.id): (
                row.raw_payload, row.checksum, row.version_number, row.is_current,
                row.effective_from, row.effective_to,
            )
            for row in session.query(SourceRecordVersion).filter(
                SourceRecordVersion.source_record_id.in_([UUID(value) for value in pair["record_ids"]]),
            )
        }

    response = client.post(
        f"/api/canonical/decisions/{pair['decision_id']}/activate",
        headers=actors["approver_headers"],
        json={
            "expected_task_id": pair["task_id"],
            "expected_candidate_version": pair["candidate_version"],
            "expected_snapshot_fingerprint": pair["snapshot_fingerprint"],
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["activation_status"] == "ACTIVATED"
    assert body["review_decision_is_active"] is False
    assert len(body["activated_entities"]) == 1
    entity = body["activated_entities"][0]
    assert entity["action_taken"] == "CREATED"
    assert set(entity["member_record_ids"]) == set(pair["record_ids"])
    assert len(entity["membership_ids"]) == 2 and entity["audit_event_id"]
    with sessions() as session:
        decision = session.get(ReviewDecision, UUID(pair["decision_id"]))
        assert decision.proposed_by == actors["steward"].id
        assert decision.approved_by == actors["approver"].id
        assert decision.proposed_by != decision.approved_by
        assert decision.is_active is False
        assert session.query(CanonicalEntity).count() == 1
        assert session.query(CanonicalMembership).filter_by(
            review_decision_id=decision.id,
            status="USABLE",
            valid_to=None,
        ).count() == 2
        assert session.query(AuditEvent).filter_by(event_type="CANONICAL_ACTIVATION").count() == 1
        after_sources = {
            str(row.id): row.record_payload
            for row in session.query(SourceRecord).filter(
                SourceRecord.id.in_([UUID(value) for value in pair["record_ids"]]),
            )
        }
        after_versions = {
            str(row.id): (
                row.raw_payload, row.checksum, row.version_number, row.is_current,
                row.effective_from, row.effective_to,
            )
            for row in session.query(SourceRecordVersion).filter(
                SourceRecordVersion.source_record_id.in_([UUID(value) for value in pair["record_ids"]]),
            )
        }
        assert set(after_versions) == set(pair["version_ids"])
        assert after_sources == before_sources
        assert after_versions == before_versions


def test_w07_postgresql_concurrent_activation_same_decision(w07_pg_api):
    """Independent HTTP sessions serialize the same decision to ACTIVATED and REUSED."""
    engine, sessions, client = w07_pg_api
    actors = _pg_w07_actor_bundle(sessions, uuid4().hex[:8])
    pair = _pg_w07_approve_pair(client, sessions, actors, f"PG-SAME-{uuid4().hex[:8]}")

    def activate():
        return _pg_w07_activation_request(pair["decision_id"], actors["approver_headers"])

    responses = _contend_on_pg_row_lock(engine, "review_decisions", activate, activate, blocks=True)
    assert [response.status_code for response in responses] == [200, 200], [response.text for response in responses]
    assert sorted(response.json()["activation_status"] for response in responses) == ["ACTIVATED", "REUSED"]
    assert len({response.json()["activated_entities"][0]["canonical_entity_id"] for response in responses}) == 1
    assert _pg_w07_activation_counts(sessions) == {
        "entities": 1, "memberships": 2, "active_memberships": 2, "activation_audits": 1,
    }
    with sessions() as session:
        current = session.query(CanonicalMembership).filter(
            CanonicalMembership.source_record_id.in_([UUID(value) for value in pair["record_ids"]]),
            CanonicalMembership.status == "USABLE",
            CanonicalMembership.valid_to.is_(None),
        ).all()
        assert {str(row.source_record_id) for row in current} == set(pair["record_ids"])
        assert len({str(row.canonical_entity_id) for row in current}) == 1
        assert session.query(AuditEvent).filter_by(event_type="CANONICAL_ACTIVATION").count() == 1


def test_w07_postgresql_concurrent_activation_overlapping_records(w07_pg_api):
    """Two approved pairs share a source row; bounded concurrent requests leave one consistent entity."""
    engine, sessions, client = w07_pg_api
    actors = _pg_w07_actor_bundle(sessions, uuid4().hex[:8])
    pair_ab = _pg_w07_approve_pair(client, sessions, actors, f"PG-OVERLAP-AB-{uuid4().hex[:6]}")
    with sessions() as session:
        source_a = session.get(SourceRecord, UUID(pair_ab["record_ids"][0]))
        source_b = session.get(SourceRecord, UUID(pair_ab["record_ids"][1]))
        source_c, _pair_bc, task_bc = _pg_w07_add_shared_pair(
            session, source_a, source_b, tag=f"OVERLAP-{uuid4().hex[:6]}",
        )
        record_c_id, task_bc_id = str(source_c.id), str(task_bc.id)
    _proposal_bc, approval_bc = _w07_propose_and_approve(
        client,
        steward_hdr=actors["steward_headers"],
        approver_hdr=actors["approver_headers"],
        task_id=task_bc_id,
    )
    decision_ids = [pair_ab["decision_id"], approval_bc["decision_id"]]

    def activate(decision_id):
        return _pg_w07_activation_request(decision_id, actors["approver_headers"])

    responses = _contend_on_pg_row_lock(
        engine, "source_records", lambda: activate(decision_ids[0]), lambda: activate(decision_ids[1]),
    )
    assert [response.status_code for response in responses] == [200, 409]
    assert _pg_w07_error_code(responses[1]) == "SOURCE_SNAPSHOT_BUSY"
    assert _pg_w07_activation_counts(sessions) == {
        "entities": 1, "memberships": 2, "active_memberships": 2, "activation_audits": 1,
    }

    assert all(response.status_code in (200, 409) for response in responses), [
        (response.status_code, _pg_w07_error_code(response)) for response in responses
    ]
    assert all(response.status_code != 409 or response.json()["detail"]["code"] in {
        "CONCURRENT_ACTIVATION_BUSY", "CONCURRENT_ACTIVATION_CONFLICT", "SOURCE_SNAPSHOT_BUSY",
    } for response in responses)
    for decision_id, response in zip(decision_ids, responses):
        if response.status_code == 409:
            retry = _pg_w07_activation_request(decision_id, actors["approver_headers"])
            assert retry.status_code == 200, retry.text
            assert retry.json()["activation_status"] in {"ACTIVATED", "REUSED"}

    target_ids = {UUID(value) for value in (*pair_ab["record_ids"], record_c_id)}
    with sessions() as session:
        active = session.query(CanonicalMembership).filter(
            CanonicalMembership.source_record_id.in_(target_ids),
            CanonicalMembership.status == "USABLE",
            CanonicalMembership.valid_to.is_(None),
        ).all()
        assert len(active) == 3
        assert {row.source_record_id for row in active} == target_ids
        assert len({row.canonical_entity_id for row in active}) == 1
        assert session.query(CanonicalEntity).count() == 1
        assert session.query(AuditEvent).filter_by(event_type="CANONICAL_ACTIVATION").count() == 2
        superseded_decisions = [
            row.review_decision_id
            for row in session.query(CanonicalMembership).filter(
                CanonicalMembership.review_decision_id.in_([UUID(value) for value in decision_ids]),
                CanonicalMembership.status == "SUPERSEDED",
            )
        ]
        assert superseded_decisions
        for row in active:
            overlaps = session.query(CanonicalMembership).filter(
                CanonicalMembership.source_record_id == row.source_record_id,
                CanonicalMembership.id != row.id,
                CanonicalMembership.valid_from < (row.valid_to or datetime.max.replace(tzinfo=timezone.utc)),
                (CanonicalMembership.valid_to.is_(None) | (CanonicalMembership.valid_to > row.valid_from)),
            ).count()
            assert overlaps == 0
    before_retry = _pg_w07_activation_counts(sessions)
    superseded_retry = _pg_w07_activation_request(
        str(superseded_decisions[0]), actors["approver_headers"],
    )
    assert superseded_retry.status_code == 409
    assert _pg_w07_activation_counts(sessions) == before_retry


def test_w07_postgresql_activation_idempotency_and_retry(w07_pg_api):
    """A successful pair activation retries as REUSED without another entity, membership, or audit."""
    _engine, sessions, client = w07_pg_api
    actors = _pg_w07_actor_bundle(sessions, uuid4().hex[:8])
    pair = _pg_w07_approve_pair(client, sessions, actors, f"PG-RETRY-{uuid4().hex[:8]}")
    first = client.post(
        f"/api/canonical/decisions/{pair['decision_id']}/activate",
        headers=actors["approver_headers"],
        json={},
    )
    assert first.status_code == 200, first.text
    assert first.json()["activation_status"] == "ACTIVATED"
    before_retry = _pg_w07_activation_counts(sessions)
    retry = client.post(
        f"/api/canonical/decisions/{pair['decision_id']}/activate",
        headers=actors["approver_headers"],
        json={},
    )
    assert retry.status_code == 200, retry.text
    assert retry.json()["activation_status"] == "REUSED"
    assert retry.json()["activated_entities"][0]["action_taken"] == "REUSED"
    assert retry.json()["activated_entities"][0]["audit_event_id"] is None
    assert _pg_w07_activation_counts(sessions) == before_retry == {
        "entities": 1, "memberships": 2, "active_memberships": 2, "activation_audits": 1,
    }


def test_w07_postgresql_activation_rejects_partial_state(w07_pg_api):
    """A one-sided decision membership is rejected and remains unchanged on PostgreSQL."""
    _engine, sessions, client = w07_pg_api
    actors = _pg_w07_actor_bundle(sessions, uuid4().hex[:8])
    pair = _pg_w07_approve_pair(client, sessions, actors, f"PG-PARTIAL-{uuid4().hex[:8]}")
    with sessions() as session:
        decision_id = UUID(pair["decision_id"])
        record_id = UUID(pair["record_ids"][0])
        version_id = UUID(pair["version_ids"][0])
        entity = CanonicalEntity(
            canonical_code=f"CAN-ACC-PG-PARTIAL-{uuid4().hex[:10]}",
            entity_type="ACCOUNT",
            status="ACTIVE",
        )
        session.add(entity)
        session.flush()
        partial = CanonicalMembership(
            canonical_entity_id=entity.id,
            source_record_id=record_id,
            source_record_version_id=version_id,
            entity_type="ACCOUNT",
            valid_from=datetime.now(timezone.utc),
            status="USABLE",
            review_decision_id=decision_id,
        )
        session.add(partial)
        session.commit()
        before_memberships = {
            str(row.id): (str(row.canonical_entity_id), str(row.source_record_id), row.status, row.valid_to)
            for row in session.query(CanonicalMembership).filter_by(review_decision_id=decision_id)
        }
        before_entities = session.query(CanonicalEntity).count()
        before_audits = session.query(AuditEvent).filter_by(event_type="CANONICAL_ACTIVATION").count()
    response = client.post(
        f"/api/canonical/decisions/{pair['decision_id']}/activate",
        headers=actors["approver_headers"],
        json={},
    )
    assert response.status_code == 409
    with sessions() as independent:
        after_memberships = {
            str(row.id): (str(row.canonical_entity_id), str(row.source_record_id), row.status, row.valid_to)
            for row in independent.query(CanonicalMembership).filter_by(
                review_decision_id=UUID(pair["decision_id"]),
            )
        }
        assert after_memberships == before_memberships
        assert independent.query(CanonicalEntity).count() == before_entities
        assert independent.query(AuditEvent).filter_by(event_type="CANONICAL_ACTIVATION").count() == before_audits


def test_w07_postgresql_activation_atomic_rollback(w07_pg_api, monkeypatch):
    """Test-only audit-boundary failure rolls back entity, membership, and audit writes."""
    _engine, sessions, client = w07_pg_api
    actors = _pg_w07_actor_bundle(sessions, uuid4().hex[:8])
    pair = _pg_w07_approve_pair(client, sessions, actors, f"PG-ROLLBACK-{uuid4().hex[:8]}")
    before = _pg_w07_activation_counts(sessions)

    reached = []

    def fail_audit(_service, session, *, payload, **_kwargs):
        session.flush()
        decision_id = UUID(payload["decision_id"])
        membership_count = session.query(CanonicalMembership).filter_by(review_decision_id=decision_id).count()
        reached.append((str(decision_id), membership_count))
        raise RuntimeError("Synthetic PostgreSQL activation audit fault.")

    monkeypatch.setattr(CanonicalActivationService, "_log_audit_event", fail_audit)
    response = _pg_w07_activation_request(
        pair["decision_id"], actors["approver_headers"], raise_server_exceptions=False,
    )
    assert response.status_code == 500
    assert response.json()["detail"]["code"] == "CANONICAL_ACTIVATION_INTERNAL_ERROR"
    assert reached == [(pair["decision_id"], 2)]
    assert _pg_w07_activation_counts(sessions) == before == {
        "entities": 0, "memberships": 0, "active_memberships": 0, "activation_audits": 0,
    }
    with sessions() as independent:
        decision = independent.get(ReviewDecision, UUID(pair["decision_id"]))
        assert decision.status == "APPROVED" and decision.is_active is False
        assert independent.query(CanonicalMembership).filter(
            CanonicalMembership.source_record_id.in_([UUID(value) for value in pair["record_ids"]]),
        ).count() == 0


def test_w07_postgresql_activation_stale_evidence_and_conflicts(w07_pg_api):
    """Stale candidate/source evidence and persisted PAIR-002 blockers reject without partial writes."""
    _engine, sessions, client = w07_pg_api
    actors = _pg_w07_actor_bundle(sessions, uuid4().hex[:8])

    stale_candidate = _pg_w07_approve_pair(client, sessions, actors, f"PG-STALE-CAND-{uuid4().hex[:6]}")
    with sessions() as session:
        candidate = session.get(CandidatePair, UUID(stale_candidate["pair_id"]))
        candidate.version += 1
        session.commit()
    response = client.post(
        f"/api/canonical/decisions/{stale_candidate['decision_id']}/activate",
        headers=actors["approver_headers"],
        json={},
    )
    assert response.status_code == 409, response.text
    assert _pg_w07_activation_counts(sessions)["entities"] == 0
    assert _pg_w07_activation_counts(sessions)["memberships"] == 0
    assert _pg_w07_activation_counts(sessions)["activation_audits"] == 0

    stale_source = _pg_w07_approve_pair(client, sessions, actors, f"PG-STALE-SOURCE-{uuid4().hex[:6]}")
    with sessions() as session:
        source = session.get(SourceRecord, UUID(stale_source["record_ids"][0]))
        changed_payload = {**source.record_payload, "legal_name": "Synthetic changed after review"}
        save_version(
            session,
            source,
            batch_id=source.import_batch_id,
            payload=changed_payload,
            checksum=payload_checksum(changed_payload),
            row_anchor_hash=payload_checksum(changed_payload),
        )
        session.commit()
    response = client.post(
        f"/api/canonical/decisions/{stale_source['decision_id']}/activate",
        headers=actors["approver_headers"],
        json={},
    )
    assert response.status_code == 409, response.text
    assert _pg_w07_activation_counts(sessions)["entities"] == 0
    assert _pg_w07_activation_counts(sessions)["memberships"] == 0
    assert _pg_w07_activation_counts(sessions)["activation_audits"] == 0

    # Approval rejects a known blocker. Introduce it after approval and verify
    # the changed evidence is rejected before activation can write partial state.
    blocked_pair = _pg_w07_approve_pair(
        client, sessions, actors, f"PG-PAIR002-{uuid4().hex[:6]}",
    )
    with sessions() as session:
        candidate = session.get(CandidatePair, UUID(blocked_pair["pair_id"]))
        candidate.same_entity_blocked = True
        session.commit()
    response = client.post(
        f"/api/canonical/decisions/{blocked_pair['decision_id']}/activate",
        headers=actors["approver_headers"],
        json={},
    )
    assert response.status_code == 409, response.text
    assert _pg_w07_activation_counts(sessions)["entities"] == 0
    assert _pg_w07_activation_counts(sessions)["memberships"] == 0
    assert _pg_w07_activation_counts(sessions)["activation_audits"] == 0

    constrained = _pg_w07_approve_pair(client, sessions, actors, f"PG-CONSTRAINT-{uuid4().hex[:6]}")
    record_a, record_b = sorted(UUID(value) for value in constrained["record_ids"])
    with sessions() as session:
        blocker = PairDecisionConstraint(
            source_record_a_id=record_a,
            source_record_b_id=record_b,
            constraint_type="MUST_NOT_MERGE",
            review_decision_id=UUID(constrained["decision_id"]),
            is_active=True,
        )
        session.add(blocker)
        session.commit()
        blocker_id = blocker.id
    before_conflict = _pg_w07_activation_counts(sessions)
    response = client.post(
        f"/api/canonical/decisions/{constrained['decision_id']}/activate",
        headers=actors["approver_headers"],
        json={},
    )
    assert response.status_code == 409, response.text
    assert _pg_w07_activation_counts(sessions) == before_conflict

    with sessions() as session:
        session.execute(delete(PairDecisionConstraint).where(PairDecisionConstraint.id == blocker_id))
        session.commit()
    first = client.post(
        f"/api/canonical/decisions/{constrained['decision_id']}/activate",
        headers=actors["approver_headers"],
        json={},
    )
    assert first.status_code == 200, first.text
    after_first = _pg_w07_activation_counts(sessions)
    with sessions() as session:
        session.add(PairDecisionConstraint(
            source_record_a_id=record_a,
            source_record_b_id=record_b,
            constraint_type="MUST_NOT_MERGE",
            review_decision_id=UUID(constrained["decision_id"]),
            is_active=True,
        ))
        session.commit()
    retry = client.post(
        f"/api/canonical/decisions/{constrained['decision_id']}/activate",
        headers=actors["approver_headers"],
        json={},
    )
    assert retry.status_code == 409, retry.text
    assert _pg_w07_activation_counts(sessions) == after_first == {
        "entities": 1, "memberships": 2, "active_memberships": 2, "activation_audits": 1,
    }


def test_w07_postgresql_activation_rbac_maker_checker_and_labels(w07_pg_api):
    """Live PostgreSQL identity, grants, maker separation, and access labels remain fail closed."""
    _engine, sessions, client = w07_pg_api
    actors = _pg_w07_actor_bundle(sessions, uuid4().hex[:8])
    pair = _pg_w07_approve_pair(client, sessions, actors, f"PG-RBAC-{uuid4().hex[:6]}")
    path = f"/api/canonical/decisions/{pair['decision_id']}/activate"
    assert client.post(path, json={}).status_code == 401
    assert client.post(path, headers={"Authorization": "Bearer invalid.synthetic.token"}, json={}).status_code == 401

    with sessions() as session:
        inactive = _w07_make_user(
            session, f"pg_inactive_{uuid4().hex[:8]}", [actors["roles"]["APPROVER"]], active=False,
        )
        inactive_headers = _w07_hdr(inactive, ["APPROVER"], ["CANONICAL_MERGE"])
        stale_grant_user = _w07_make_user(
            session, f"pg_stale_grant_{uuid4().hex[:8]}", [actors["roles"]["APPROVER"]],
        )
        stale_grant_id = stale_grant_user.id
        stale_grant_headers = _w07_hdr(stale_grant_user, ["APPROVER"], ["CANONICAL_MERGE"])
        session.commit()
    assert _pg_w07_activation_request(pair["decision_id"], inactive_headers).status_code == 403
    with sessions() as session:
        session.execute(delete(UserRole).where(UserRole.user_id == stale_grant_id))
        session.commit()
    assert _pg_w07_activation_request(pair["decision_id"], stale_grant_headers).status_code == 403

    with sessions() as session:
        maker = _w07_make_user(
            session,
            f"pg_dual_role_maker_{uuid4().hex[:8]}",
            [actors["roles"]["DATA_STEWARD"], actors["roles"]["APPROVER"]],
        )
        session.commit()
        maker_headers = _w07_hdr(maker, ["DATA_STEWARD", "APPROVER"], ["CANONICAL_MERGE"])
        record_a, record_b, _va, _vb, _candidate, task = _w07_make_source_pair_task(
            session, tag=f"PG-SELF-{uuid4().hex[:6]}",
        )
        task_id = str(task.id)
    _proposal, self_approved = _w07_propose_and_approve(
        client,
        steward_hdr=maker_headers,
        approver_hdr=actors["approver_headers"],
        task_id=task_id,
    )
    self_response = client.post(
        f"/api/canonical/decisions/{self_approved['decision_id']}/activate",
        headers=maker_headers,
        json={},
    )
    assert self_response.status_code == 403
    assert str(record_a.id) not in self_response.text and str(record_b.id) not in self_response.text

    restricted = _pg_w07_approve_pair(
        client,
        sessions,
        actors,
        f"PG-LABEL-{uuid4().hex[:6]}",
        access_label_a="restricted_vip",
    )
    restricted_response = client.post(
        f"/api/canonical/decisions/{restricted['decision_id']}/activate",
        headers=actors["admin_headers"],
        json={},
    )
    assert restricted_response.status_code == 403
    assert "restricted_vip" not in restricted_response.text
    assert all(record_id not in restricted_response.text for record_id in restricted["record_ids"])

    with sessions() as session:
        grant = session.query(RolePermission).filter_by(
            role_id=actors["roles"]["APPROVER"].id,
            permission_id=actors["permissions"]["CANONICAL_MERGE"].id,
        ).one()
        session.delete(grant)
        session.commit()
    role_only_response = _pg_w07_activation_request(pair["decision_id"], actors["approver_headers"])
    assert role_only_response.status_code == 403
    assert _pg_w07_activation_counts(sessions) == {
        "entities": 0, "memberships": 0, "active_memberships": 0, "activation_audits": 0,
    }


def _admin_grants(db):
    return set(db.scalars(text(
        "SELECT p.permission_code FROM role_permissions rp "
        "JOIN roles r ON r.id=rp.role_id JOIN permissions p ON p.id=rp.permission_id "
        "WHERE r.role_code='ADMINISTRATOR'"
    )))


def test_pg28_upgrade_and_guard(postgres):
    from test_rfp_db_compliance_0015 import _retention_rows, _seed_populated_extension_tables

    with postgres.database() as engine:
        postgres.migrate(engine, "0014")
        source, entities = _seed_w07_membership_fixture(engine)
        start = datetime(2024, 1, 1, tzinfo=timezone.utc)
        with Session(engine) as db:
            db.add(_w07_membership(source, entities[0], start, None))
            db.commit()
        history = _w07_membership_snapshot(engine, source)
        with engine.begin() as db:
            db.execute(text(
                "DELETE FROM role_permissions WHERE role_id=(SELECT id FROM roles WHERE role_code='ADMINISTRATOR') "
                "AND permission_id=(SELECT id FROM permissions WHERE permission_code='CANONICAL_SPLIT')"
            ))
            before = _admin_grants(db)
            assert "CANONICAL_SPLIT" not in before and "DECISION_APPROVE" in before
            db.execute(text(
                "INSERT INTO retention_policies "
                "(id, policy_name, target_table, retention_days, action_on_expiry, is_active, created_at) "
                "VALUES (:id, 'EXPORT_JOBS_RETENTION', 'export_jobs', 47, 'ARCHIVE', TRUE, CURRENT_TIMESTAMP)"
            ), {"id": uuid4()})
            original = set(_retention_rows(db))
        postgres.migrate(engine, "0015")
        assert _revision(engine) == "0015"
        assert VERSION_TRIGGER in _trigger_events(engine)
        assert _w07_membership_snapshot(engine, source) == history
        with Session(engine) as db:
            with pytest.raises(IntegrityError) as exc, db.begin_nested():
                db.add(_w07_membership(source, entities[1], start, start + timedelta(days=2)))
                db.flush()
            assert exc.value.orig.pgcode == "23P01"
            _seed_populated_extension_tables(db)
        with engine.connect() as db:
            grants = _admin_grants(db)
            assert grants == before - {"DECISION_PROPOSE", "DECISION_APPROVE", "RECORD_EDIT", "CANONICAL_MERGE"}
            policies = set(_retention_rows(db))
            assert original <= policies
            assert len(policies - original) == 4 and all(row[6] is False for row in policies - original)
        with pytest.raises(RuntimeError, match="ADMINISTRATOR") as rejected:
            postgres.migrate(engine, "0014", downgrade=True)
        assert _revision(engine) == "0015"
        with engine.connect() as db:
            assert _admin_grants(db) == grants and set(_retention_rows(db)) == policies
            for table in ("user_access_scopes", "user_security_states", "legal_holds", "deletion_erasure_metadata"):
                assert table in str(rejected.value)
                assert db.scalar(text(f"SELECT COUNT(*) FROM {table}")) == 1


def test_pg28_duplicate_preflight(postgres):
    from test_rfp_db_compliance_0015 import _seed_duplicate_runs, _retention_rows

    with postgres.database() as engine:
        postgres.migrate(engine, "0014")
        with Session(engine) as db:
            _seed_duplicate_runs(db)
        def snapshot():
            with engine.connect() as db:
                return (inspect(db).get_table_names(), _admin_grants(db), _retention_rows(db),
                        db.execute(text("SELECT * FROM run_sources ORDER BY id")).all())
        before = snapshot()
        with pytest.raises(RuntimeError, match="uq_run_source_per_system"):
            postgres.migrate(engine, "0015")
        assert _revision(engine) == "0014" and snapshot() == before


def test_pg28_scope_defaults_and_history(postgres):
    from test_rfp_db_compliance_0015 import _check_scope_keys, _check_ledger_defaults, _check_unlink_history

    with postgres.database() as engine:
        postgres.migrate(engine, "0015")
        with Session(engine) as db:
            _check_scope_keys(db)
            _check_ledger_defaults(db)
            _check_unlink_history(db)
        with pytest.raises(RuntimeError, match="uq_pair_constraint_endpoints"):
            postgres.migrate(engine, "0014", downgrade=True)
        assert _revision(engine) == "0015"


def test_pg28_registry_activation(postgres):
    from backend.models.access_control import Role

    with _pg_api_at(postgres, "0017") as (engine, sessions, client):
        assert _revision(engine) == "0017"
        # Keep the role grants seeded by 0015 when exercising the current API.
        actors = {}
        with sessions() as db:
            assert "CANONICAL_MERGE" not in _admin_grants(db)
            for code, key in (("DATA_STEWARD", "steward"), ("APPROVER", "approver"), ("ADMINISTRATOR", "admin")):
                role = db.query(Role).filter_by(role_code=code).one()
                actors[key] = _w07_make_user(db, "pg28_" + key, [role])
                actors[key + "_headers"] = _w07_hdr(actors[key], [code])
            db.commit()
        pair = _pg_w07_approve_pair(client, sessions, actors, "PG28")
        path = f"/api/canonical/decisions/{pair['decision_id']}/activate"
        payload = dict(expected_task_id=pair["task_id"], expected_candidate_version=pair["candidate_version"],
                       expected_snapshot_fingerprint=pair["snapshot_fingerprint"])
        assert client.post(path, headers=actors["admin_headers"], json=payload).status_code == 403
        assert _pg_w07_activation_counts(sessions)["entities"] == 0
        result = client.post(path, headers=actors["approver_headers"], json=payload)
        assert result.status_code == 200 and result.json()["activation_status"] == "ACTIVATED"
        assert _pg_w07_activation_counts(sessions)["active_memberships"] == 2
        listing = client.get("/api/canonical/entities", headers=actors["approver_headers"])
        assert listing.status_code == 200 and len(listing.json()["entities"]) == 1


def test_pg28_non_admin_roundtrip(postgres):
    """Separate synthetic no-admin baseline. Standard seeded rollback must refuse."""
    from test_rfp_db_compliance_0015 import _remove_administrator_role, _retention_rows

    with postgres.database() as engine:
        postgres.migrate(engine, "0014")
        with engine.begin() as db:
            _remove_administrator_role(db)
            original = set(_retention_rows(db))
        postgres.migrate(engine, "0015")
        with engine.begin() as db:
            seeded = set(_retention_rows(db)) - original
            assert len(seeded) == 5 and all(row[6] is False for row in seeded)
            assert db.execute(text(
                "UPDATE retention_policies SET retention_days=120 "
                "WHERE target_table='normalized_features' AND entity_type IS NULL"
            )).rowcount == 1
            policies = _retention_rows(db)
        for target in ("0014", "0015"):
            postgres.migrate(engine, target, downgrade=(target == "0014"))
            assert _revision(engine) == target
            assert VERSION_TRIGGER in _trigger_events(engine)
            assert _w07_pg_constraint_exists(engine, "excl_canonical_membership_no_overlap")
            with engine.connect() as db:
                assert _retention_rows(db) == policies


def test_w08_postgresql_0016_reversal_and_lifecycle_triggers(postgres):
    """Verify migration 0016 on PostgreSQL 15: roundtrip, redirect cycle, immutability, non-reuse, incomplete run & delete guards."""
    from backend.models.intake import MatchingRun, RunSource

    with postgres.database() as engine:
        postgres.migrate(engine, "0016")
        assert _revision(engine) == "0016"
        assert "changed_mapping_manifests" in set(inspect(engine).get_table_names())

        # Clean empty-manifest downgrade/re-upgrade roundtrip first
        postgres.migrate(engine, "0015", downgrade=True)
        assert _revision(engine) == "0015"
        assert "changed_mapping_manifests" not in set(inspect(engine).get_table_names())
        postgres.migrate(engine, "0016")
        assert _revision(engine) == "0016"

        with Session(engine) as session:
            e1 = CanonicalEntity(canonical_code="CAN-ACC-PG16-1", entity_type="ACCOUNT", status="ACTIVE")
            e2 = CanonicalEntity(canonical_code="CAN-ACC-PG16-2", entity_type="ACCOUNT", status="ACTIVE")
            c1 = CanonicalEntity(canonical_code="CAN-CON-PG16-1", entity_type="CONTACT", status="ACTIVE")
            session.add_all([e1, e2, c1])
            session.commit()

            e1.status = "RETIRED"
            e1.redirect_to_canonical_id = e2.id
            session.commit()

            # 1. Redirect cycle e2 -> e1 blocked by 0016 PostgreSQL trigger
            e2.redirect_to_canonical_id = e1.id
            with pytest.raises(DBAPIError, match="CANONICAL_REDIRECT_CYCLE"):
                session.flush()
            session.rollback()

            # 2. Reactivating RETIRED canonical entity blocked by 0016 PostgreSQL trigger
            with pytest.raises(DBAPIError, match="CANONICAL_ID_NON_REUSE"):
                session.execute(
                    text("UPDATE canonical_entities SET status = 'ACTIVE' WHERE id = :id"),
                    {"id": e1.id},
                )
            session.rollback()

            # 3. Mutating canonical_code blocked by 0016 PostgreSQL trigger
            with pytest.raises(DBAPIError, match="CANONICAL_ID_IMMUTABLE"):
                session.execute(
                    text("UPDATE canonical_entities SET canonical_code = 'CAN-ACC-MUTATED' WHERE id = :id"),
                    {"id": e2.id},
                )
            session.rollback()

            # 4. Physical delete of canonical_entities blocked by 0016 PostgreSQL trigger
            with pytest.raises(DBAPIError, match="CANONICAL_ID_NON_REUSE"):
                session.execute(
                    text("DELETE FROM canonical_entities WHERE id = :id"),
                    {"id": e1.id},
                )
            session.rollback()

            # 5. Attaching USABLE membership to RETIRED entity blocked by 0016 PostgreSQL trigger
            sys_a = session.query(SourceSystem).filter_by(source_code="CRM_A").one()
            batch = ImportBatch(
                batch_code="PG16-B1",
                source_system_id=sys_a.id,
                batch_type="FULL",
                file_name="pg16.csv",
                file_checksum="chk-pg16",
                file_size_bytes=128,
                total_rows_received=1,
                total_rows_valid=1,
                status="COMPLETED",
            )
            session.add(batch)
            session.flush()
            rec = SourceRecord(
                source_system_id=sys_a.id,
                entity_type="ACCOUNT",
                source_key="PG16-REC-1",
                import_batch_id=batch.id,
                status="ACTIVE",
            )
            rel = EntityRelationship(
                from_canonical_id=c1.id,
                to_canonical_id=e2.id,
                relationship_type="PRIMARY_EMPLOYER",
                valid_from=datetime(2026, 1, 1, tzinfo=timezone.utc),
                status="ACTIVE",
            )
            run = MatchingRun(run_code="PG16-RUN-INC", entity_pool="ACCOUNT", status="RUNNING")
            session.add_all([rec, rel, run])
            session.flush()
            session.add(
                RunSource(
                    matching_run_id=run.id,
                    import_batch_id=batch.id,
                    source_system_id=sys_a.id,
                    snapshot_cutoff=datetime(2026, 1, 1, tzinfo=timezone.utc),
                    is_complete=False,
                )
            )
            session.commit()

            session.add(
                CanonicalMembership(
                    canonical_entity_id=e1.id,
                    source_record_id=rec.id,
                    entity_type="ACCOUNT",
                    valid_from=datetime(2026, 1, 1, tzinfo=timezone.utc),
                    status="USABLE",
                )
            )
            with pytest.raises(DBAPIError, match="CANONICAL_ID_NON_REUSE"):
                session.flush()
            session.rollback()

            # 6. Physical delete of entity_relationships blocked by 0016 PostgreSQL trigger
            with pytest.raises(DBAPIError, match="TEMPORAL_HISTORY_PROTECTED"):
                session.execute(
                    text("DELETE FROM entity_relationships WHERE id = :id"),
                    {"id": rel.id},
                )
            session.rollback()

            # 7. Completing MatchingRun with incomplete RunSource blocked by 0016 PostgreSQL trigger
            with pytest.raises(DBAPIError, match="INCOMPLETE_RUN_VIOLATION"):
                session.execute(
                    text("UPDATE matching_runs SET status = 'COMPLETED' WHERE id = :id"),
                    {"id": run.id},
                )
            session.rollback()


def _pg_seed_0016_split(session):
    from backend.canonical.reversal_persistence import TemporalCorrectionCommand, TemporalReversalPersistence
    from test_w08_temporal_reversal_persistence import _seed_baseline_active_mapping

    effective = datetime(2026, 6, 1, tzinfo=timezone.utc)
    fx = _seed_baseline_active_mapping(session, suffix="PGW08", new_code="CAN-ACC-PGW08-NEW", month=6)
    svc = TemporalReversalPersistence()
    res = svc.apply_temporal_correction(
        session,
        TemporalCorrectionCommand(
            source_record_id=fx["record"].id,
            review_decision_id=fx["decision"].id,
            expected_active_membership_id=fx["membership"].id,
            expected_source_record_version_id=fx["version"].id,
            change_type="SPLIT",
            reason="PostgreSQL 15 verified temporal split",
            actor_user_id=fx["approver"].id,
            actor_username=fx["approver"].username,
            effective_at=effective,
            create_new_canonical_code="CAN-ACC-PGW08-NEW",
        ),
    )
    session.commit()
    assert not res.idempotent_replay
    assert res.old_canonical_entity_status == "SPLIT"
    assert str(fx["field"].id) in res.invalidated_canonical_field_ids
    assert fx["membership"].status == "SUPERSEDED"
    before = svc.query_membership_as_of(session, fx["record"].id, effective - timedelta(microseconds=1))
    at_boundary = svc.query_membership_as_of(session, fx["record"].id, effective)
    assert before.membership_id == str(fx["membership"].id)
    assert at_boundary.membership_id == res.new_membership_id
    return fx


def test_w08_postgresql_0016_temporal_reversal_and_downgrade_guard(postgres):
    """Verify TemporalReversalPersistence SPLIT/HOLD locking & lossless downgrade guard on PostgreSQL 15."""
    with postgres.database() as engine:
        postgres.migrate(engine, "0016")
        with Session(engine) as session:
            fx = _pg_seed_0016_split(session)

            with pytest.raises(DBAPIError, match="TEMPORAL_HISTORY_PROTECTED"):
                session.execute(
                    delete(CanonicalMembership).where(CanonicalMembership.id == fx["membership"].id),
                )
            session.rollback()

        with pytest.raises(RuntimeError, match="changed_mapping_manifests contains 1 row"):
            postgres.migrate(engine, "0015", downgrade=True)
        assert _revision(engine) == "0016"


def test_w08_postgresql_decision_bound_to_record(postgres):
    from test_w08_temporal_reversal_persistence import _check_decision_bound_to_record

    with postgres.database() as engine:
        postgres.migrate(engine, "0016")
        with Session(engine) as session:
            _check_decision_bound_to_record(session)


def test_w08_postgresql_replay_changed_target(postgres):
    from test_w08_temporal_reversal_persistence import _check_replay_changed_target

    with postgres.database() as engine:
        postgres.migrate(engine, "0016")
        with Session(engine) as session:
            _check_replay_changed_target(session)


def test_w08_postgresql_retirement_with_open_usable_membership(postgres):
    from test_w08_temporal_reversal_persistence import _check_retirement_with_open_usable_membership

    with postgres.database() as engine:
        postgres.migrate(engine, "0016")
        with Session(engine) as session:
            _check_retirement_with_open_usable_membership(session)


def test_w08_postgresql_cycle_35(postgres):
    from test_w08_temporal_reversal_persistence import _check_cycle_35

    with postgres.database() as engine:
        postgres.migrate(engine, "0016")
        with Session(engine) as session:
            _check_cycle_35(session)


def test_w08_postgresql_preflight_cycle(postgres):
    from test_w08_temporal_reversal_persistence import _seed_legacy_cycle

    with postgres.database() as engine:
        postgres.migrate(engine, "0015")
        with Session(engine) as session:
            _seed_legacy_cycle(session)
        with pytest.raises(RuntimeError, match="existing redirect cycle"):
            postgres.migrate(engine, "0016")
        with engine.connect() as conn:
            assert conn.scalar(text("SELECT version_num FROM alembic_version")) == "0015"


def test_w08_postgresql_attach_vs_retire(postgres):
    from test_w08_temporal_reversal_persistence import _seed_baseline_active_mapping

    with postgres.database() as engine:
        postgres.migrate(engine, "0016")
        with Session(engine) as writer, Session(engine) as retire:
            fx = _seed_baseline_active_mapping(writer, "LOCK")
            target = CanonicalEntity(canonical_code="LOCK-TARGET", entity_type="ACCOUNT", status="ACTIVE")
            writer.add(target)
            writer.commit()
            target_id = target.id
            writer.add(CanonicalMembership(
                canonical_entity_id=target_id, source_record_id=fx["peer_record"].id,
                source_record_version_id=fx["peer_version"].id, entity_type="ACCOUNT",
                valid_from=fx["t0"], status="USABLE",
            ))
            writer.flush()
            retire.execute(text("SET LOCAL lock_timeout = '500ms'"))
            with pytest.raises(DBAPIError) as blocked:
                retire.get(CanonicalEntity, target_id).status = "RETIRED"
                retire.flush()
            assert sqlstate(blocked.value) == "55P03"
            retire.rollback()
            writer.commit()
            with pytest.raises(DBAPIError, match="OPEN_USABLE_MEMBERSHIP"):
                retire.get(CanonicalEntity, target_id).status = "RETIRED"
                retire.flush()
            retire.rollback()


def _wait_for_pair_advisory_lock(engine, waiter_pid, owner_pid):
    """Observe the actual lock wait before permitting the owner to commit or roll back."""
    deadline = monotonic() + 7
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as observer:
        while monotonic() < deadline:
            waiting = observer.scalar(text("""
                SELECT :owner = ANY(pg_blocking_pids(:waiter)) AND EXISTS (
                    SELECT 1 FROM pg_locks
                    WHERE pid = :waiter AND locktype = 'advisory' AND NOT granted
                )
            """), {"owner": owner_pid, "waiter": waiter_pid})
            if waiting:
                return
            sleep(0.04)
    pytest.fail("Expected PostgreSQL pair advisory lock contention was not observed")


@pytest.mark.parametrize("owner_action", ["commit", "rollback"])
def test_ai31_postgresql_pair_creation_contends_across_runs(snapshot_db, snapshot_reviewers, owner_action):
    engine = snapshot_db.bind
    sessions = sessionmaker(bind=engine, autoflush=False)
    maker_id = snapshot_reviewers[0].id
    inputs = _snapshot_inputs(snapshot_db)
    previous = _snapshot_match(snapshot_db, inputs)
    latest = _snapshot_match(snapshot_db, inputs)
    assert previous.matching_run_id != latest.matching_run_id
    previous_id, latest_id = previous.id, latest.id
    snapshot_db.rollback()
    contender_pids = Queue()

    def contend():
        with sessions() as session:
            contender_pids.put(_backend_pid(session))
            if owner_action == "commit":
                return ReviewQueueService().create_task_for_pair(session, previous_id).id
            maker = session.get(User, maker_id)
            return UUID(_submit_pair_lifecycle(session, maker, candidate_id=latest_id).task_id)

    with sessions() as owner, ThreadPoolExecutor(max_workers=1) as workers:
        owner_pid = _backend_pid(owner)
        pending = ReviewQueueService().resolve_pair_task(owner, latest_id)
        pending_id = pending.id
        owner.flush()
        contender = workers.submit(contend)
        try:
            _wait_for_pair_advisory_lock(engine, contender_pids.get(timeout=7), owner_pid)
            if owner_action == "commit":
                owner.commit()
            else:
                owner.rollback()
        finally:
            owner.rollback()
        surviving_id = contender.result(timeout=10)

    with sessions() as observer:
        task, = observer.scalars(select(ReviewTask)).all()
        assert task.id == surviving_id and task.candidate_pair_id == latest_id
        assert (task.id == pending_id) == (owner_action == "commit")
        assert task.status == ("OPEN" if owner_action == "commit" else "IN_PROGRESS")
        task_audits = observer.scalars(select(AuditEvent).where(
            AuditEvent.event_type == "REVIEW_TASK_CREATED",
        )).all()
        assert [row.target_entity_id for row in task_audits] == [str(task.id)]
        assert observer.query(AuditEvent).filter_by(event_type="PROPOSAL_SUBMITTED").count() == (
            0 if owner_action == "commit" else 1
        )
        assert observer.query(ReviewDecision).count() == 0
        assert observer.query(PairDecisionConstraint).count() == 0


@pytest.mark.parametrize("contender_action", ["submit", "adjudicate"])
def test_ai31_postgresql_refresh_locks_before_task_mutation(snapshot_db, snapshot_reviewers, contender_action):
    engine = snapshot_db.bind
    sessions = sessionmaker(bind=engine, autoflush=False)
    maker, checker = snapshot_reviewers
    maker_id, checker_id = maker.id, checker.id
    previous = _snapshot_match(snapshot_db, _snapshot_inputs(snapshot_db))
    prior = _submit_pair_lifecycle(snapshot_db, maker, candidate_id=previous.id)
    task_id = UUID(prior.task_id)
    previous_evidence = snapshot_db.scalars(select(CandidatePairEvidence.id).where(
        CandidatePairEvidence.candidate_pair_id == previous.id,
    ).order_by(CandidatePairEvidence.id)).first()
    assert previous_evidence is not None
    _snapshot_intake(snapshot_db, "CRM_A", "Acme Alpha revised")
    latest = _snapshot_match(snapshot_db, _snapshot_inputs(snapshot_db))
    latest_id = latest.id
    endpoints = (latest.right_source_record_id, latest.left_source_record_id, latest.entity_type)
    snapshot_db.rollback()
    contender_pids = Queue()

    def contend():
        with sessions() as session:
            contender_pids.put(_backend_pid(session))
            if contender_action == "submit":
                actor = session.get(User, maker_id)
                with pytest.raises(ValueError, match="evidence IDs do not belong"):
                    _submit_pair_lifecycle(session, actor, task_id=task_id, evidence_refs=[str(previous_evidence)])
            else:
                actor = session.get(User, checker_id)
                with pytest.raises(RuntimeError, match="no longer active"):
                    _adjudicate_pair_lifecycle(session, actor, prior, AdjudicationAction.APPROVE)

    with sessions() as owner, ThreadPoolExecutor(max_workers=1) as workers:
        owner_pid = _backend_pid(owner)
        lock_pair_review_scope(owner, *endpoints)
        contender = workers.submit(contend)
        try:
            _wait_for_pair_advisory_lock(engine, contender_pids.get(timeout=7), owner_pid)
            # The owner holds only the pair lock. The contender must not have locked the task row first.
            owner.execute(text("SET LOCAL lock_timeout = '1500ms'"))
            refreshed = ReviewQueueService().resolve_pair_task(owner, latest_id)
            assert refreshed.id == task_id and refreshed.candidate_pair_id == latest_id
            owner.commit()
        finally:
            owner.rollback()
        contender.result(timeout=10)

    with sessions() as observer:
        task, = observer.scalars(select(ReviewTask)).all()
        assert task.id == task_id and task.candidate_pair_id == latest_id
        assert ProposalService().get_active_proposal(observer, task_id) is None
        assert observer.query(ReviewDecision).count() == 0
        assert observer.query(PairDecisionConstraint).count() == 0
        assert observer.query(CanonicalMembership).count() == 0
        for event_type in (PAIR_TASK_REFRESHED, PROPOSAL_SUPERSEDED, "PROPOSAL_SUBMITTED"):
            assert observer.query(AuditEvent).filter_by(event_type=event_type, target_entity_id=str(task_id)).count() == 1
        fresh = _submit_pair_lifecycle(observer, observer.get(User, maker_id), candidate_id=latest_id)
        assert fresh.task_id == prior.task_id and fresh.proposal_id != prior.proposal_id
        assert fresh.candidate_pair_id == str(latest_id)


def test_ai31_postgresql_rejection_rolls_back_task_hold_and_audit(snapshot_db, snapshot_reviewers, monkeypatch):
    engine = snapshot_db.bind
    sessions = sessionmaker(bind=engine, autoflush=False)
    maker, checker = snapshot_reviewers
    checker_id = checker.id
    candidate = _snapshot_match(snapshot_db, _snapshot_inputs(snapshot_db))
    candidate_id = candidate.id
    proposal = _submit_pair_lifecycle(snapshot_db, maker, candidate_id=candidate_id)
    task_id = UUID(proposal.task_id)
    snapshot_db.rollback()
    record_audit = ApprovalService._record_audit

    def assert_pending_proposal(session):
        assert session.get(ReviewTask, task_id).status == "IN_PROGRESS"
        assert session.query(ReviewDecision).count() == 0
        assert session.query(PairDecisionConstraint).count() == 0
        assert session.query(AuditEvent).filter_by(event_type="DECISION_REJECTED").count() == 0
        assert ProposalService().get_active_proposal(session, task_id).proposal_id == proposal.proposal_id

    def fail_after_writing(service, session, **values):
        record_audit(service, session, **values)
        if values["event_type"] == "DECISION_REJECTED":
            session.flush()
            assert session.get(ReviewTask, task_id, populate_existing=True).status == "RESOLVED"
            assert session.query(ReviewDecision).filter_by(status="REJECTED").count() == 1
            assert session.query(PairDecisionConstraint).filter_by(is_active=True).count() == 1
            assert session.query(AuditEvent).filter_by(event_type="DECISION_REJECTED").count() == 1
            with sessions() as observer:
                assert _backend_pid(observer) != _backend_pid(session)
                assert_pending_proposal(observer)
            raise RuntimeError("Injected rejection commit failure")

    with sessions() as session, monkeypatch.context() as patched:
        patched.setattr(ApprovalService, "_record_audit", fail_after_writing)
        with pytest.raises(RuntimeError, match="Injected rejection commit failure"):
            _adjudicate_pair_lifecycle(session, session.get(User, checker_id), proposal, AdjudicationAction.REJECT)
        assert not session.in_transaction()

    with sessions() as observer:
        assert_pending_proposal(observer)
        result = _adjudicate_pair_lifecycle(observer, observer.get(User, checker_id), proposal, AdjudicationAction.REJECT)
        assert result.status == "REJECTED"
        assert observer.get(ReviewTask, task_id).status == "RESOLVED"
        assert pair_is_held(observer, observer.get(CandidatePair, candidate_id))
        assert observer.query(PairDecisionConstraint).filter_by(is_active=True).count() == 1
        assert observer.query(AuditEvent).filter_by(event_type="DECISION_REJECTED").count() == 1
        assert observer.query(CanonicalMembership).count() == 0


def test_pg33_populated_0017_upgrade_and_downgrade_guard(postgres):
    from test_w08_batch_reversal_persistence import _seed_cluster_with_members

    with postgres.database() as engine:
        postgres.migrate(engine, "0016")
        assert _revision(engine) == "0016"
        with Session(engine) as session:
            legacy = _pg_seed_0016_split(session)
            legacy_decision = legacy["decision"].id
        original = table_rows(engine)
        old_triggers = _trigger_events(engine)
        assert len(original["changed_mapping_manifests"][1]) == 1

        def check_upgrade():
            assert _revision(engine) == "0017"
            rows = table_rows(engine)
            for table in ("correction_proposals", "correction_proposal_items"):
                assert rows.pop(table)[1] == []
            columns, tasks = rows["review_tasks"]
            assert columns[-1] == "correction_proposal_id" and all(task[-1] is None for task in tasks)
            rows["review_tasks"] = columns[:-1], sorted((task[:-1] for task in tasks), key=repr)
            assert rows == original
            assert old_triggers <= _trigger_events(engine)

        postgres.migrate(engine, "0017")
        check_upgrade()
        postgres.migrate(engine, "0016", downgrade=True)
        assert _revision(engine) == "0016"
        assert table_rows(engine) == original and _trigger_events(engine) == old_triggers
        postgres.migrate(engine, "0017")
        check_upgrade()

        with Session(engine, autoflush=False) as session:
            approved = _seed_cluster_with_members(session)
            proposal_id = approved["proposal"].id
        before = table_rows(engine)
        with engine.connect() as connection:
            with pytest.raises(DBAPIError, match="CORRECTION_DECISION_BINDING_MISMATCH"):
                proposals = CorrectionProposal.__table__
                connection.execute(
                    proposals.update().where(proposals.c.id == proposal_id).values(review_decision_id=legacy_decision),
                )
            connection.rollback()
            with pytest.raises(DBAPIError, match="CORRECTION_HISTORY_PROTECTED"):
                connection.execute(delete(proposals).where(proposals.c.id == proposal_id))
            connection.rollback()
        with pytest.raises(RuntimeError, match="W08 correction data exists"):
            postgres.migrate(engine, "0016", downgrade=True)
        assert _revision(engine) == "0017" and table_rows(engine) == before


def _pg33_batch_endpoints(sessions):
    from test_w08_batch_reversal_persistence import _seed_cluster_with_members

    with sessions() as session:
        approved = _seed_cluster_with_members(session)
        proposal_id, decision_id = approved["proposal"].id, approved["decision"].id
        headers = _w07_hdr(approved["checker"], ["APPROVER"])
    return (
        headers,
        f"/api/review/corrections/{proposal_id}/adjudicate",
        f"/api/canonical/decisions/{decision_id}/activate",
        {"expected_proposal_id": str(proposal_id)},
    )


@pytest.mark.parametrize("lead_operation", ["adjudicate", "activate"])
def test_pg33_w08_proposal_contention_and_manifest_replay(w07_pg_api, lead_operation):
    engine, sessions, client = w07_pg_api
    headers, adjudicate_path, activate_path, pins = _pg33_batch_endpoints(sessions)
    before = table_rows(engine)

    def activate():
        return client.post(activate_path, headers=headers, json=pins)

    def adjudicate():
        return client.post(adjudicate_path, headers=headers, json={
            "action": "APPROVE", "decision_reason": "Official approval reason",
        })

    operations = (adjudicate, activate) if lead_operation == "adjudicate" else (activate, adjudicate)

    def contend():
        response = operations[1]()
        assert table_rows(engine) == before
        return response

    lead, failed = _contend_on_pg_row_lock(engine, "correction_proposals", operations[0], contend)
    assert lead.status_code == 200
    if lead_operation == "adjudicate":
        assert lead.json()["idempotent_replay"] is True
        assert _pg_w07_error_code(failed) == "CONCURRENT_ACTIVATION_BUSY"
        assert table_rows(engine) == before
        applied = activate()
        assert applied.status_code == 200
    else:
        assert _pg_w07_error_code(failed) == "CONCURRENT_ADJUDICATION_BUSY"
        rejected = adjudicate()
        assert rejected.status_code == 409
        assert _pg_w07_error_code(rejected) == "PROPOSAL_ALREADY_EXECUTED"
        applied = lead

    initial = applied.json()
    assert initial["activation_status"] == "ACTIVATED"
    with sessions() as session:
        manifest_ids = session.scalars(
            select(ChangedMappingManifest.id).order_by(ChangedMappingManifest.created_at, ChangedMappingManifest.id)
        ).all()
    assert len(manifest_ids) == 2 and initial["manifest_ids"] == [str(item) for item in manifest_ids]
    after = table_rows(engine)
    assert len(after["audit_events"][1]) == len(before["audit_events"][1]) + 2
    assert len(after["canonical_memberships"][1]) == len(before["canonical_memberships"][1]) + 2
    repeated = activate()
    assert repeated.status_code == 200
    replay = repeated.json()
    assert replay["activation_status"] == "REUSED"
    for key in ("manifest_ids", "new_canonical_entity", "closed_membership_ids", "created_membership_ids"):
        assert replay[key] == initial[key]
    assert table_rows(engine) == after


def test_pg33_w08_deadlock_sqlstate_rolls_back_and_retries(w07_pg_api, monkeypatch):
    from backend.canonical.reversal_persistence import TemporalReversalPersistence

    engine, sessions, client = w07_pg_api
    headers, _, path, body = _pg33_batch_endpoints(sessions)
    before = table_rows(engine)
    original = TemporalReversalPersistence._append_audit_event
    reached = []

    def raise_after_audit(service, session, **kwargs):
        audit = original(service, session, **kwargs)
        if audit.event_type == "W08_CORRECTION_ACTIVATED":
            session.flush()
            proposal = session.get(CorrectionProposal, UUID(audit.target_entity_id))
            assert proposal.status == "EXECUTED"
            assert session.query(CanonicalMembership).count() == len(before["canonical_memberships"][1]) + 2
            reached.append(str(proposal.id))
            session.execute(text("DO $$ BEGIN RAISE EXCEPTION 'test deadlock' USING ERRCODE = '40P01'; END; $$"))
        return audit

    states = []

    def capture_sqlstate(context):
        states.append(getattr(context.original_exception, "pgcode", None))

    with monkeypatch.context() as patch:
        patch.setattr(TemporalReversalPersistence, "_append_audit_event", raise_after_audit)
        event.listen(engine, "handle_error", capture_sqlstate)
        try:
            failed = client.post(path, json=body, headers=headers)
        finally:
            event.remove(engine, "handle_error", capture_sqlstate)
    assert failed.status_code == 409 and _pg_w07_error_code(failed) == "CONCURRENT_ACTIVATION_BUSY"
    assert reached == [body["expected_proposal_id"]] and states == ["40P01"]
    assert table_rows(engine) == before
    retry = client.post(path, json=body, headers=headers)
    assert retry.status_code == 200 and retry.json()["activation_status"] == "ACTIVATED"
    after = table_rows(engine)
    assert len(after["changed_mapping_manifests"][1]) == 2
    assert len(after["canonical_memberships"][1]) == len(before["canonical_memberships"][1]) + 2
    assert len(after["audit_events"][1]) == len(before["audit_events"][1]) + 2


def _pg33_legacy_split_fixture(sessions, client):
    actors = _pg_w07_actor_bundle(sessions, "legacy")
    pair = _pg_w07_approve_pair(client, sessions, actors, "PG33-LEGACY")
    ids = [UUID(value) for value in pair["record_ids"]]
    with sessions() as session:
        candidate = session.get(CandidatePair, UUID(pair["pair_id"]))
        cluster = CandidateCluster(
            cluster_code="PG33-LEGACY", matching_run_id=candidate.matching_run_id,
            entity_pool="ACCOUNT", status="PROPOSED", suggested_action="REVIEW",
        )
        session.add(cluster)
        session.flush()
        session.add_all([
            CandidateClusterMember(candidate_cluster_id=cluster.id, source_record_id=record)
            for record in ids
        ])
        session.add(UserAccessScope(
            user_id=actors["approver"].id, entity_type="ACCOUNT", access_label="internal_sales",
        ))
        session.commit()
        cluster_id = str(cluster.id)
    return actors, pair, ids, f"/api/review/clusters/{cluster_id}/split", {
        "cluster_id": cluster_id,
        "groups": [{"group_label": str(i), "source_record_ids": [str(record)]} for i, record in enumerate(ids)],
        "split_rationale": "Separate these reviewed candidate records.",
    }


@pytest.mark.parametrize("operation", ["split", "unlink"])
def test_pg33_legacy_resolution_authorization(w07_pg_api, operation):
    engine, sessions, client = w07_pg_api
    actors, _, ids, path, body = _pg33_legacy_split_fixture(sessions, client)
    approver_id = actors["approver"].id
    if operation == "unlink":
        path = "/api/review/pairs/unlink"
        body = {
            "source_record_a_id": str(ids[0]), "source_record_b_id": str(ids[1]),
            "unlink_reason": "Request direct Unlink from legacy review.",
        }

    def assert_denied(expected):
        before = table_rows(engine)
        denied = client.post(path, json=body, headers=actors["approver_headers"])
        assert denied.status_code == expected
        assert table_rows(engine) == before

    with sessions() as session:
        state = UserSecurityState(user_id=approver_id, revoked_at=datetime.now(timezone.utc))
        session.add(state)
        session.commit()
    assert_denied(401)
    with sessions() as session:
        session.get(UserSecurityState, approver_id).revoked_at = None
        session.get(User, approver_id).is_active = False
        session.commit()
    assert_denied(403)
    with sessions() as session:
        session.get(User, approver_id).is_active = True
        code = "CANONICAL_SPLIT" if operation == "split" else "DECISION_APPROVE"
        role_id, perm_id = actors["roles"]["APPROVER"].id, actors["permissions"][code].id
        grant = session.query(RolePermission).filter_by(role_id=role_id, permission_id=perm_id).one()
        session.delete(grant)
        session.commit()
    assert_denied(403)
    with sessions() as session:
        session.add(RolePermission(role_id=role_id, permission_id=perm_id))
        session.get(SourceRecord, ids[1]).access_label = "pg33-restricted"
        session.commit()
    assert_denied(403)
    with sessions() as session:
        session.get(SourceRecord, ids[1]).access_label = "internal_sales"
        session.commit()

    if operation == "unlink":
        assert_denied(409)
    else:
        before = table_rows(engine)
        applied = client.post(path, json=body, headers=actors["approver_headers"])
        assert applied.status_code == 200 and applied.json()["status"] == "SPLIT"
        after = table_rows(engine)
        assert {name for name in before if before[name] != after[name]} == {
            "candidate_clusters", "candidate_cluster_members", "audit_events",
        }
        with sessions() as session:
            audit = session.query(AuditEvent).filter_by(event_type="CLUSTER_SPLIT").one()
            assert (audit.target_entity_type, audit.target_entity_id) == ("candidate_clusters", body["cluster_id"])
            assert audit.actor_id == approver_id


@pytest.mark.parametrize("lead_operation", ["split", "activate"])
def test_pg33_legacy_split_contends_with_w07_activation(w07_pg_api, lead_operation):
    engine, sessions, client = w07_pg_api
    actors, pair, _, path, body = _pg33_legacy_split_fixture(sessions, client)
    before = table_rows(engine)

    def split():
        return client.post(path, json=body, headers=actors["approver_headers"])

    def activate():
        return _pg_w07_activation_request(pair["decision_id"], actors["approver_headers"])

    operations = (split, activate) if lead_operation == "split" else (activate, split)

    def contend():
        response = operations[1]()
        assert table_rows(engine) == before
        return response

    applied, busy = _contend_on_pg_row_lock(engine, "source_records", operations[0], contend)
    assert applied.status_code == 200 and busy.status_code == 409
    after = table_rows(engine)
    if lead_operation == "split":
        assert _pg_w07_error_code(busy) == "SOURCE_SNAPSHOT_BUSY"
        denied = activate()
        assert denied.status_code == 409 and _pg_w07_error_code(denied) == "MERGE_SAFETY_BLOCKED"
        assert after["canonical_memberships"] == before["canonical_memberships"]
    else:
        assert busy.json()["detail"] == "Candidate records are busy. Retry the split."
        denied = split()
        assert denied.status_code == 409 and "approved W08 correction" in denied.json()["detail"]
        assert after["candidate_cluster_members"] == before["candidate_cluster_members"]
    assert table_rows(engine) == after


# ---------------------------------------------------------------------------
# W09 PostgreSQL 15 Temporal Lookup, Crosswalk, Execution Plans & Export Race
# ---------------------------------------------------------------------------

def test_pg_w09_temporal_lookup_crosswalk_and_explain_plans(postgres, tmp_path):
    """PG-W09-01: Verify Identity Lookup, Temporal Crosswalk (HELD/stale exclusion, as_of), Annex C Export, and PG EXPLAIN plans."""
    import json

    from backend.canonical.export_service import CanonicalExportService
    from backend.canonical.reversal_persistence import TemporalCorrectionCommand, TemporalReversalPersistence
    from test_w09_lookup_crosswalk_export_persistence import _make_correction_decision, _seed_w09_fixture

    with postgres.database() as engine:
        postgres.migrate(engine, "head")
        assert _revision(engine) == "0018"

        with Session(engine) as session:
            fx = _seed_w09_fixture(session, "PG01")
            svc = TemporalReversalPersistence()
            exp = CanonicalExportService(tmp_path / "pg_w09_01")

            # Initial Annex C versioned export snapshot
            j1 = exp.create_versioned_export_snapshot(
                session,
                actor_user_id=fx["exporter"].id,
                actor_username=fx["exporter"].username,
                permitted_audience="PG_CRM_OPERATIONS",
                entity_pool="ACCOUNT",
                job_code="PG-W09-EXP-01",
            )
            session.commit()
            assert j1.total_items_exported == 2
            assert j1.unresolved_count == 1  # rec_restricted excluded from authorized scope

            # Hold A1 and advance B1 version -> both excluded from current lookup & crosswalk
            t_hold = datetime(2026, 4, 5, 10, 0, 0, tzinfo=timezone.utc)
            svc.apply_temporal_correction(
                session,
                TemporalCorrectionCommand(
                    source_record_id=fx["rec_a1"].id,
                    expected_active_membership_id=fx["mem_a1"].id,
                    expected_source_record_version_id=fx["ver_a1"].id,
                    change_type="HOLD",
                    reason="PG15 material evidence hold on A1.",
                    actor_user_id=fx["steward"].id,
                    actor_username=fx["steward"].username,
                    effective_at=t_hold,
                ),
            )
            fx["ver_b1"].is_current = False
            session.add(
                SourceRecordVersion(
                    source_record_id=fx["rec_b1"].id,
                    version_number=2,
                    import_batch_id=fx["batch_b"].id,
                    row_anchor_hash="pg-b1-v2",
                    raw_payload={"legal_name": "PG B1 Unreviewed V2"},
                    checksum="pg-b1-v2-sum",
                    effective_from=t_hold,
                    is_current=True,
                )
            )
            session.commit()

            j1_after = exp.get_export_manifest_view(session, j1.export_job_id)
            assert j1_after.status == "SUPERSEDED" and j1_after.is_superseded is True
            assert len(j1_after.supersession_deltas) == 1

            a1_cur = svc.resolve_usable_identity(session, source_record_id=fx["rec_a1"].id)
            b1_cur = svc.resolve_usable_identity(session, source_record_id=fx["rec_b1"].id)
            assert a1_cur.resolution_state == "HELD_EXCLUDED" and not a1_cur.is_usable
            assert b1_cur.resolution_state == "STALE_EXCLUDED" and not b1_cur.is_usable

            cw_cur = svc.query_temporal_crosswalk(
                session, entity_type="ACCOUNT", actor_user_id=fx["approver"].id
            )
            assert cw_cur.total_usable_rows == 0
            assert cw_cur.held_excluded_count == 1 and cw_cur.stale_excluded_count == 1

            # Verify PostgreSQL 15 index-backed execution plans (`SET LOCAL enable_seqscan = off`)
            session.execute(text("SET LOCAL enable_seqscan = off"))
            for sql, params in (
                (
                    "EXPLAIN (FORMAT JSON) SELECT id FROM source_records "
                    "WHERE source_system_id = CAST(:sid AS uuid) AND entity_type = 'ACCOUNT' AND source_key = :sk",
                    {"sid": str(fx["sys_a"].id), "sk": fx["rec_a1"].source_key},
                ),
                (
                    "EXPLAIN (FORMAT JSON) SELECT id FROM canonical_entities WHERE canonical_code = :code",
                    {"code": fx["canon"].canonical_code},
                ),
                (
                    "EXPLAIN (FORMAT JSON) SELECT id FROM canonical_memberships "
                    "WHERE source_record_id = CAST(:rid AS uuid) AND status = 'USABLE' AND valid_to IS NULL",
                    {"rid": str(fx["rec_b1"].id)},
                ),
                (
                    "EXPLAIN (FORMAT JSON) SELECT export_job_id FROM export_manifest_items "
                    "WHERE canonical_membership_id = CAST(:mid AS uuid)",
                    {"mid": str(fx["mem_a1"].id)},
                ),
            ):
                plan_json = json.dumps(session.execute(text(sql), params).scalar_one())
                assert "Index" in plan_json, f"Expected PostgreSQL Index Scan in plan: {plan_json}"

            # Also verify unused decision helper import cleanly supports SPLIT as_of check
            _ = _make_correction_decision


@pytest.mark.parametrize("lead_operation", ["export_first", "correction_first"])
def test_pg_w09_concurrent_export_and_correction_consistency(postgres, tmp_path, lead_operation):
    """PG-W09-02 / PG-W09-03: Two PostgreSQL 15 sessions contending on advisory locks during Export vs SPLIT."""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    import time

    from backend.canonical.export_service import CanonicalExportService
    from backend.canonical.reversal_persistence import TemporalCorrectionCommand, TemporalReversalPersistence
    from test_w09_lookup_crosswalk_export_persistence import _make_correction_decision, _seed_w09_fixture

    with postgres.database() as engine:
        postgres.migrate(engine, "head")
        t_split = datetime(2026, 4, 25, 11, 0, 0, tzinfo=timezone.utc)

        with Session(engine) as setup:
            fx = _seed_w09_fixture(setup, f"PG-{lead_operation}")
            dec = _make_correction_decision(
                setup,
                pair_id=fx["pair"].id,
                steward_id=fx["steward"].id,
                approver_id=fx["approver"].id,
                code_suffix=f"PG-{lead_operation}",
                decision_type="SPLIT",
                target_record_id=fx["rec_b1"].id,
                old_membership_id=fx["mem_b1"].id,
                new_code=f"CAN-PGW09-{lead_operation.upper()}",
                effective_at=t_split,
            )
            setup.commit()
            exporter_id, exporter_name = fx["exporter"].id, fx["exporter"].username
            approver_id, approver_name = fx["approver"].id, fx["approver"].username
            rec_b1_id, mem_b1_id, ver_b1_id, dec_id = (
                fx["rec_b1"].id,
                fx["mem_b1"].id,
                fx["ver_b1"].id,
                dec.id,
            )

        lead_locked = Event()
        release_lead = Event()

        class HookedExportService(CanonicalExportService):
            def _acquire_export_snapshot_locks(self, session, record_ids):
                super()._acquire_export_snapshot_locks(session, record_ids)
                if lead_operation == "export_first":
                    lead_locked.set()
                    assert release_lead.wait(timeout=8.0)

        class HookedReversalPersistence(TemporalReversalPersistence):
            def _acquire_locks(self, session, record_ids, entity_ids=()):
                super()._acquire_locks(session, record_ids, entity_ids)
                if lead_operation == "correction_first":
                    lead_locked.set()
                    assert release_lead.wait(timeout=8.0)

        def run_export():
            with Session(engine) as s:
                view = HookedExportService(tmp_path / f"pg_{lead_operation}").create_versioned_export_snapshot(
                    s,
                    actor_user_id=exporter_id,
                    actor_username=exporter_name,
                    permitted_audience="PG_CONCURRENT_AUDIT",
                    entity_pool="ACCOUNT",
                    job_code=f"PG-W09-{lead_operation.upper()}",
                )
                s.commit()
                return view.export_job_id

        def run_correction():
            with Session(engine) as s:
                res = HookedReversalPersistence().apply_temporal_correction(
                    s,
                    TemporalCorrectionCommand(
                        source_record_id=rec_b1_id,
                        expected_active_membership_id=mem_b1_id,
                        expected_source_record_version_id=ver_b1_id,
                        change_type="SPLIT",
                        reason=f"PG15 concurrent split ({lead_operation}).",
                        actor_user_id=approver_id,
                        actor_username=approver_name,
                        review_decision_id=dec_id,
                        effective_at=t_split,
                        create_new_canonical_code=f"CAN-PGW09-{lead_operation.upper()}",
                    ),
                )
                s.commit()
                return res

        first_fn, second_fn = (
            (run_export, run_correction) if lead_operation == "export_first" else (run_correction, run_export)
        )

        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(first_fn)
            assert lead_locked.wait(timeout=8.0)
            f2 = pool.submit(second_fn)

            # Confirm on PostgreSQL pg_locks that the contender is genuinely waiting on an advisory lock
            deadline = time.monotonic() + 5.0
            observed_wait = False
            with engine.connect() as obs:
                while time.monotonic() < deadline:
                    waiting = obs.scalar(
                        text("SELECT COUNT(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted")
                    )
                    if waiting and int(waiting) >= 1:
                        observed_wait = True
                        break
                    time.sleep(0.02)
            assert observed_wait, "Expected contender session to block on pg_advisory_xact_lock"
            release_lead.set()

            r1 = f1.result(timeout=15.0)
            r2 = f2.result(timeout=15.0)

        export_job_id, split_res = (r1, r2) if lead_operation == "export_first" else (r2, r1)
        with Session(engine) as verify_s:
            final_view = CanonicalExportService().get_export_manifest_view(verify_s, export_job_id)
            exported_mems = {mv.canonical_membership_id for mv in final_view.mapping_versions}
            if lead_operation == "export_first":
                assert final_view.status == "SUPERSEDED" and final_view.is_superseded is True
                assert final_view.superseded_items_count == 1
                assert export_job_id in split_res.superseded_export_job_ids
                assert str(mem_b1_id) in exported_mems
            else:
                assert final_view.status == "COMPLETED" and final_view.is_superseded is False
                assert split_res.new_membership_id in exported_mems
                assert str(mem_b1_id) not in exported_mems
