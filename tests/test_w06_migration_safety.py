import json
from contextlib import nullcontext
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import MetaData, Table, Text, create_engine, event, inspect, select, text
from sqlalchemy.dialects.postgresql import psycopg2
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import Connection
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from backend.models import Base
from backend.models.intake import SourceRecordVersion
from scripts.verify_postgresql_intake_concurrency import seed_historical_evidence


NEW_COLUMNS = {
    "candidate_pairs": ("left_source_record_version_id", "right_source_record_version_id"),
    "canonical_memberships": ("source_record_version_id",),
    "canonical_fields": ("precedence_rule", "review_decision_id", "competing_values"),
    "export_jobs": ("permitted_audience", "extraction_at", "superseded_by_job_id", "unresolved_count"),
}
CHANGED_CHECKS = {
    "entity_relationships": "chk_rel_status",
    "export_jobs": "chk_export_status",
    "review_tasks": "chk_task_status",
    "review_decisions": "chk_decision_status",
}
NEW_FOREIGN_KEYS = {
    "fk_cand_pair_left_ver": ("left_source_record_version_id", "source_record_versions", "SET NULL"),
    "fk_cand_pair_right_ver": ("right_source_record_version_id", "source_record_versions", "SET NULL"),
    "fk_canon_mem_rec_version": ("source_record_version_id", "source_record_versions", "RESTRICT"),
    "fk_canon_field_decision": ("review_decision_id", "review_decisions", "SET NULL"),
    "fk_export_job_superseded_by": ("superseded_by_job_id", "export_jobs", "SET NULL"),
}


def insert(connection, table_name, **values):
    table = Table(table_name, MetaData(), autoload_with=connection)
    row_id = uuid4()
    if connection.dialect.name == "sqlite":
        row_id = str(row_id)
    connection.execute(table.insert().values(id=row_id, **values))
    return row_id


@pytest.fixture
def populated_0011(tmp_path, sqlite_migrate):
    path = tmp_path / "populated.db"
    sqlite_migrate(path, "0010")
    engine = create_engine(f"sqlite:///{path.as_posix()}")

    @event.listens_for(engine, "connect")
    def enforce_foreign_keys(dbapi_connection, _record):
        dbapi_connection.execute("PRAGMA foreign_keys = ON")

    try:
        with engine.begin() as db:
            pair, records, evidence = seed_historical_evidence(db)
        sqlite_migrate(path, "0011")
        yield path, engine, seed_w06_history(engine, pair, records, evidence)
    finally:
        engine.dispose()


def seed_w06_history(engine, pair, records, evidence):
    """Populate an existing 0011 fixture with review and canonical history."""
    now = datetime.now(timezone.utc)
    with engine.begin() as db:
        left, right = sorted(records)
        users = [
            insert(db, "users", username=f"migration_{role}", email=f"{role}@example.invalid",
                   password_hash="synthetic-only", full_name=f"Synthetic {role}", created_at=now, updated_at=now)
            for role in ("maker", "checker")
        ]
        task = insert(db, "review_tasks", task_code="MIG-REVIEW", task_type="PAIR_REVIEW",
                      candidate_pair_id=pair, status="RESOLVED", created_at=now, updated_at=now)
        decision = insert(db, "review_decisions", review_task_id=task, decision_type="DISTINCT",
                          proposed_by=users[0], approved_by=users[1], proposed_at=now, approved_at=now,
                          status="APPROVED", decision_rationale="Synthetic retained history",
                          evidence_snapshot={"pair": str(pair), "versions": [str(version) for version in records.values()]},
                          created_at=now)
        insert(db, "pair_decision_constraints", source_record_a_id=left, source_record_b_id=right,
               review_decision_id=decision, created_at=now)
        insert(db, "audit_events", event_type="MIGRATION_FIXTURE", actor_id=users[1],
               actor_username="synthetic_checker", target_entity_type="ReviewDecision",
               target_entity_id=decision, action="APPROVE", details_payload={"exact": ["value", 2]},
               event_hash="e" * 64, created_at=now)
        canonical_ids = [
            insert(db, "canonical_entities", canonical_code=f"MIG-CAN-{index}",
                   entity_type="ACCOUNT", created_at=now, updated_at=now)
            for index in (1, 2)
        ]
        canon_a, canon_b = canonical_ids
        member = insert(db, "canonical_memberships", canonical_entity_id=canon_a, source_record_id=left,
                        entity_type="ACCOUNT", valid_from=now, review_decision_id=decision, created_at=now)
        field = insert(db, "canonical_fields", canonical_entity_id=canon_a, field_name="legal_name",
                       field_value="Synthetic Company", valid_from=now, created_at=now)
        insert(db, "canonical_field_provenance", canonical_field_id=field, source_record_id=left,
               source_record_version_id=records[left], source_field_name="legal_name", created_at=now)
        edge = insert(db, "entity_relationships", from_canonical_id=canon_a, to_canonical_id=canon_b,
                      from_source_record_id=left, to_source_record_id=right, review_decision_id=decision,
                      relationship_type="RELATED", valid_from=now, created_at=now)
        export, replacement = [
            insert(db, "export_jobs", job_code=f"MIG-EXPORT-{index}", export_type="REVIEW_EXPORT",
                   status="COMPLETED", filter_criteria={"pool": "ACCOUNT"}, requested_by=users[1],
                   total_items_exported=1, file_checksum="f" * 64, created_at=now)
            for index in (1, 2)
        ]
        insert(db, "export_manifest_items", export_job_id=export, canonical_membership_id=member,
               source_record_id=left, canonical_entity_id=canon_a, created_at=now)
        long_provenance = f"left={records[left]}:right={records[right]}:norm_ver=" + "synthetic-policy-" * 4
        db.execute(text("UPDATE candidate_pair_evidence SET provenance=:provenance WHERE id=:id"),
                   {"provenance": long_provenance, "id": evidence})
    return {
        "candidate_pairs": pair, "review_tasks": task, "review_decisions": decision,
        "canonical_memberships": member, "canonical_fields": field, "entity_relationships": edge,
        "export_jobs": export, "replacement": replacement, "version": records[left],
        "right_version": records[right], "maker": users[0], "checker": users[1],
    }


def test_w06_historical_fixture_preserves_postgresql_uuid_identity(monkeypatch):
    dialect = psycopg2.dialect()
    tables = Base.metadata.tables
    rows = {}
    pair, evidence = uuid4(), uuid4()
    records = {uuid4(): uuid4(), uuid4(): uuid4()}
    left = min(records)

    def capture_insert(statement, parameters=None):
        if parameters is not None:
            assert parameters["id"] == evidence
            return
        rows.setdefault(statement.table.name, []).append(statement.compile(dialect=dialect).params)

    monkeypatch.setitem(globals(), "Table", lambda name, *_args, **_kwargs: tables[name])
    connection = SimpleNamespace(dialect=dialect, execute=capture_insert)
    history = seed_w06_history(SimpleNamespace(begin=lambda: nullcontext(connection)), pair, records, evidence)

    decision, = rows["review_decisions"]
    json_type = tables["review_decisions"].c.evidence_snapshot.type.dialect_impl(dialect)
    bind_snapshot = json_type.bind_processor(dialect)
    assert json.loads(bind_snapshot(decision["evidence_snapshot"])) == {
        "pair": str(pair),
        "versions": [str(version) for version in records.values()],
    }
    assert rows["review_tasks"][0]["candidate_pair_id"] == pair
    assert decision["id"] == history["review_decisions"]
    assert decision["review_task_id"] == history["review_tasks"]
    assert rows["audit_events"][0]["target_entity_id"] == decision["id"]
    assert rows["canonical_memberships"][0]["source_record_id"] == left
    assert rows["canonical_memberships"][0]["review_decision_id"] == decision["id"]
    assert rows["canonical_field_provenance"][0]["source_record_version_id"] == records[left]
    assert isinstance(decision["id"], type(pair))


def table_rows(engine, projection=None):
    with engine.connect() as db:
        tables = set(inspect(db).get_table_names()) - {"alembic_version"}
        if projection is not None:
            assert tables == projection.keys()
        result = {}
        for table in sorted(tables):
            cols = projection[table][0] if projection is not None else ("*",)
            selected = "*" if cols == ("*",) else ", ".join(f'"{col}"' for col in cols)
            rows = db.exec_driver_sql(f'SELECT {selected} FROM "{table}"')
            result[table] = tuple(rows.keys()), sorted(rows.fetchall(), key=repr)
        return result


def db_schema(engine):
    with engine.connect() as db:
        inspector = inspect(db)
        schema = {}
        for table in inspector.get_table_names():
            schema[table] = {
                "columns": {col["name"]: (str(col["type"]), col["nullable"], col["default"])
                            for col in inspector.get_columns(table)},
                "pk": inspector.get_pk_constraint(table),
                "checks": {chk["name"]: chk["sqltext"] for chk in inspector.get_check_constraints(table)},
                "unique": sorted(inspector.get_unique_constraints(table), key=repr),
                "fks": sorted(inspector.get_foreign_keys(table), key=repr),
                "indexes": [
                    {**index, "dialect_options": {
                        name: str(value) for name, value in index.get("dialect_options", {}).items()
                    }}
                    for index in sorted(inspector.get_indexes(table), key=lambda item: item["name"])
                ],
            }
        triggers = db.exec_driver_sql(
            "SELECT name, tbl_name, sql FROM sqlite_master WHERE type='trigger' ORDER BY name",
        ).all()
    return schema, triggers


def assert_db_integrity(engine, revision):
    with engine.connect() as db:
        assert db.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one() == revision
        assert db.exec_driver_sql("PRAGMA integrity_check").scalar_one() == "ok"
        assert db.exec_driver_sql("PRAGMA foreign_key_check").all() == []
        assert db.exec_driver_sql("PRAGMA foreign_keys").scalar_one() == 1


VERSION_TRIGGER = "trg_source_record_versions_immutable_raw"


@pytest.fixture
def populated_0012(populated_0011, sqlite_migrate):
    path, engine, keys = populated_0011
    sqlite_migrate(path, "0012", foreign_keys=True)
    return path, engine, keys


def test_source_version_trigger_preserves_populated_history_on_upgrade_and_downgrade(
    populated_0012, sqlite_migrate,
):
    path, engine, keys = populated_0012
    rows = table_rows(engine)
    schema, triggers = db_schema(engine)

    def verify_upgrade():
        sqlite_migrate(path, "0013", foreign_keys=True)
        assert_db_integrity(engine, "0013")
        assert table_rows(engine) == rows
        new_schema, new_triggers = db_schema(engine)
        assert new_schema == schema
        assert [row[:2] for row in new_triggers if row[0] == VERSION_TRIGGER] == [
            (VERSION_TRIGGER, "source_record_versions"),
        ]
        assert [row for row in new_triggers if row[0] != VERSION_TRIGGER] == triggers

    verify_upgrade()
    sqlite_migrate(path, "0012", downgrade=True, foreign_keys=True)
    assert_db_integrity(engine, "0012")
    assert table_rows(engine) == rows
    assert db_schema(engine) == (schema, triggers)
    verify_upgrade()
    assert_protections(engine, keys)


def test_source_version_rejects_direct_orm_and_upsert_writes(populated_0012, sqlite_migrate):
    path, engine, keys = populated_0012
    sqlite_migrate(path, "head", foreign_keys=True)
    before = table_rows(engine)["source_record_versions"]
    version_id = keys["version"]
    forbidden = {"legal_name": "Synthetic replacement"}
    table = SourceRecordVersion.__table__
    upsert = sqlite_insert(table).from_select(
        table.columns.keys(), select(table).where(table.c.id == version_id),
    ).on_conflict_do_update(index_elements=[table.c.id], set_={"raw_payload": forbidden})

    with engine.begin() as db:
        with pytest.raises(IntegrityError, match="IMMUTABILITY_VIOLATION"), db.begin_nested():
            db.execute(
                text("UPDATE source_record_versions SET raw_payload=:raw WHERE id=:id"),
                {"raw": json.dumps(forbidden), "id": version_id},
            )
        with pytest.raises(IntegrityError, match="IMMUTABILITY_VIOLATION"), db.begin_nested():
            db.execute(upsert)
    with Session(engine) as session:
        version = session.get(SourceRecordVersion, version_id)
        version.raw_payload = forbidden
        with pytest.raises(IntegrityError, match="IMMUTABILITY_VIOLATION"):
            session.flush()
        session.rollback()
    assert table_rows(engine)["source_record_versions"] == before


@pytest.mark.parametrize("raw", ['{"name": " A ", "optional": null}', '[null, " A "]', "null"])
def test_source_version_exact_json_noop_and_null_handling(populated_0012, sqlite_migrate, raw):
    path, engine, keys = populated_0012
    params = {"id": keys["version"], "raw": raw}
    update = text("UPDATE source_record_versions SET raw_payload=:raw WHERE id=:id")
    with engine.begin() as db:
        assert db.execute(update, params).rowcount == 1
    sqlite_migrate(path, "head", foreign_keys=True)
    before = table_rows(engine)["source_record_versions"]
    with engine.begin() as db:
        assert db.execute(update, params).rowcount == 1
        for changed in (None, '{"name": "Changed"}', ' ' + raw):
            with pytest.raises(IntegrityError, match="IMMUTABILITY_VIOLATION"), db.begin_nested():
                db.execute(update, {**params, "raw": changed})
    assert table_rows(engine)["source_record_versions"] == before


def assert_protections(engine, keys, code="MIG-MAKER-CHECKER"):
    with engine.begin() as db:
        mutations = (
            ("UPDATE source_records SET record_payload='{}'", "IMMUTABILITY_VIOLATION"),
            ("UPDATE review_decisions SET decision_rationale='changed'", "APPEND_ONLY_VIOLATION"),
            ("DELETE FROM review_decisions", "APPEND_ONLY_VIOLATION"),
            ("UPDATE audit_events SET actor_username='changed'", "APPEND_ONLY_VIOLATION"),
            ("DELETE FROM audit_events", "APPEND_ONLY_VIOLATION"),
        )
        for sql, error in mutations:
            with pytest.raises(IntegrityError, match=error), db.begin_nested():
                db.exec_driver_sql(sql)

        now = datetime.now(timezone.utc)
        task = insert(db, "review_tasks", task_code=code, task_type="PAIR_REVIEW",
                      candidate_pair_id=keys["candidate_pairs"], created_at=now, updated_at=now)
        metadata = dict(review_task_id=task, decision_type="DISTINCT", proposed_by=keys["maker"],
                        proposed_at=now, status="APPROVED", decision_rationale="Guard probe", created_at=now)
        for checker, approved_at, constraint in (
            (keys["maker"], now, "chk_no_self_approval"),
            (None, None, "chk_approved_requires_approver"),
        ):
            with pytest.raises(IntegrityError, match=constraint), db.begin_nested():
                insert(db, "review_decisions", approved_by=checker, approved_at=approved_at, **metadata)


@pytest.mark.parametrize("foreign_keys", [False, True], ids=["alembic-default", "fk-on"])
def test_populated_w06_upgrade_and_lossless_downgrade(populated_0011, sqlite_migrate, foreign_keys):
    path, engine, keys = populated_0011
    before = table_rows(engine)
    old_schema, old_triggers = db_schema(engine)
    assert len(old_triggers) == 5
    assert len(before["candidate_blocking_paths"][1]) == 1
    assert len(before["export_manifest_items"][1]) == 1

    sqlite_migrate(path, "0012", foreign_keys=foreign_keys)
    assert_db_integrity(engine, "0012")
    assert table_rows(engine, before) == before
    new_schema, new_triggers = db_schema(engine)
    assert new_triggers == old_triggers
    assert set(new_schema) == set(old_schema)
    added_fks = {}
    added_indexes = set()
    for name, old in old_schema.items():
        new = new_schema[name]
        fields = set(NEW_COLUMNS.get(name, ()))
        assert set(new["columns"]) - set(old["columns"]) == fields
        assert {column: details for column, details in new["columns"].items() if column not in fields} == old["columns"]
        assert new["pk"] == old["pk"] and new["unique"] == old["unique"]
        assert [fk for fk in new["fks"] if not fields.intersection(fk["constrained_columns"])] == old["fks"]
        assert [index for index in new["indexes"] if not fields.intersection(index["column_names"])] == old["indexes"]
        for fk in new["fks"]:
            if fields.intersection(fk["constrained_columns"]):
                column, = fk["constrained_columns"]
                assert fk["referred_columns"] == ["id"]
                added_fks[fk["name"]] = (column, fk["referred_table"], fk["options"]["ondelete"])
        for index in new["indexes"]:
            if fields.intersection(index["column_names"]):
                column, = index["column_names"]
                added_indexes.add((name, column))
        changed_check = CHANGED_CHECKS.get(name)
        assert set(new["checks"]) == set(old["checks"])
        assert {key: value for key, value in new["checks"].items() if key != changed_check} == {
            key: value for key, value in old["checks"].items() if key != changed_check
        }
        if changed_check:
            assert new["checks"][changed_check] != old["checks"][changed_check]
    assert added_fks == NEW_FOREIGN_KEYS
    assert added_indexes == {
        ("candidate_pairs", "left_source_record_version_id"),
        ("candidate_pairs", "right_source_record_version_id"),
        ("canonical_memberships", "source_record_version_id"),
        ("canonical_fields", "review_decision_id"),
        ("export_jobs", "superseded_by_job_id"),
    }
    assert_protections(engine, keys)

    with engine.connect() as db:
        provenance = next(column for column in inspect(db).get_columns("candidate_pair_evidence")
                          if column["name"] == "provenance")
        assert isinstance(provenance["type"], Text)
        for table, added in NEW_COLUMNS.items():
            projection = ", ".join(added)
            for row in db.exec_driver_sql(f"SELECT {projection} FROM {table}"):
                assert tuple(row) == tuple(0 if column == "unresolved_count" else None for column in added)
        long_length = db.exec_driver_sql("SELECT MAX(length(provenance)) FROM candidate_pair_evidence").scalar_one()
        assert long_length > 100
    print("Populated upgrade row counts", json.dumps({name: len(rows) for name, (_, rows) in before.items()}),
          "provenance length", long_length)

    # Snapshot after the protection probes, which inserted a separate review task.
    expected = table_rows(engine, before)
    sqlite_migrate(path, "0011", downgrade=True, foreign_keys=foreign_keys)
    assert_db_integrity(engine, "0011")
    assert table_rows(engine) == expected
    assert db_schema(engine) == (old_schema, old_triggers)
    assert_protections(engine, keys, code="MIG-MAKER-CHECKER-AFTER")
    with engine.begin() as db:
        with pytest.raises(IntegrityError, match="chk_rel_status"), db.begin_nested():
            db.exec_driver_sql("UPDATE entity_relationships SET status='HELD'")


@pytest.mark.parametrize(("table", "column", "value"), [
    ("review_tasks", "status", "DEFERRED"),
    ("review_decisions", "status", "DEFERRED"),
    ("entity_relationships", "status", "HELD"),
    ("entity_relationships", "status", "SUPERSEDED"),
    ("export_jobs", "status", "SUPERSEDED"),
    ("candidate_pairs", "left_source_record_version_id", "@version"),
    ("candidate_pairs", "right_source_record_version_id", "@right_version"),
    ("canonical_memberships", "source_record_version_id", "@version"),
    ("canonical_fields", "precedence_rule", "SOURCE_PRIORITY"),
    ("canonical_fields", "review_decision_id", "@review_decisions"),
    ("canonical_fields", "competing_values", '[{"source":"synthetic"}]'),
    ("export_jobs", "permitted_audience", "OPERATIONS"),
    ("export_jobs", "extraction_at", "2026-01-01 00:00:00"),
    ("export_jobs", "superseded_by_job_id", "@replacement"),
    ("export_jobs", "unresolved_count", 2),
], ids=lambda value: str(value))
def test_w06_downgrade_refuses_new_values_before_ddl(populated_0011, sqlite_migrate, table, column, value):
    path, engine, keys = populated_0011
    sqlite_migrate(path, "0012")
    with engine.begin() as db:
        if table == "review_decisions":
            now = datetime.now(timezone.utc)
            task = insert(db, "review_tasks", task_code="MIG-DEFER", task_type="PAIR_REVIEW",
                          candidate_pair_id=keys["candidate_pairs"], created_at=now, updated_at=now)
            insert(db, table, review_task_id=task, decision_type="DISTINCT",
                   status="DEFERRED", proposed_by=keys["maker"], proposed_at=now,
                   decision_rationale="Synthetic deferred case", created_at=now)
        else:
            bound = keys[value[1:]] if isinstance(value, str) and value.startswith("@") else value
            db.exec_driver_sql(f"UPDATE {table} SET {column}=? WHERE id=?", (bound, keys[table]))
    rows = table_rows(engine)
    schema = db_schema(engine)

    with pytest.raises(RuntimeError, match=f"Cannot downgrade revision 0012: {table} contains (a )?W06"):
        sqlite_migrate(path, "0011", downgrade=True, foreign_keys=True)
    assert_db_integrity(engine, "0012")
    assert table_rows(engine) == rows
    assert db_schema(engine) == schema


def test_w06_upgrade_refuses_a_schema_already_containing_w06_columns(populated_0011, sqlite_migrate):
    path, engine, _ = populated_0011
    with engine.begin() as db:
        db.exec_driver_sql("ALTER TABLE canonical_fields ADD COLUMN precedence_rule VARCHAR(100)")
    before = table_rows(engine), db_schema(engine)
    with pytest.raises(RuntimeError, match="expects PR #13 schema 0011"):
        sqlite_migrate(path, "0012", foreign_keys=True)
    assert_db_integrity(engine, "0011")
    assert (table_rows(engine), db_schema(engine)) == before


@pytest.mark.parametrize("foreign_keys", [False, True], ids=["alembic-default", "fk-on"])
def test_w06_failed_post_rebuild_check_rolls_back_ddl(populated_0011, sqlite_migrate, monkeypatch, foreign_keys):
    path, engine, _ = populated_0011
    before = table_rows(engine), db_schema(engine)
    original = Connection.exec_driver_sql
    checks = 0

    def fail_after_rebuild(connection, statement, *args, **kwargs):
        nonlocal checks
        if statement == "PRAGMA foreign_key_check":
            checks += 1
            if checks == 2:
                raise RuntimeError("simulated post-rebuild integrity check failure")
        return original(connection, statement, *args, **kwargs)

    with monkeypatch.context() as failure:
        failure.setattr(Connection, "exec_driver_sql", fail_after_rebuild)
        with pytest.raises(RuntimeError, match="simulated post-rebuild integrity check failure"):
            sqlite_migrate(path, "0012", foreign_keys=foreign_keys)
    assert checks == 2
    assert_db_integrity(engine, "0011")
    assert (table_rows(engine), db_schema(engine)) == before
