"""Verify KAN-48 on disposable PostgreSQL 15 using a preloaded local Docker image.

From the repository root, run:
    python -B scripts/verify_postgresql_intake_concurrency.py --run-disposable-docker --merge-gate

The JSON report contains case names, results and SQLSTATE values. Application and
database output is withheld so connection details cannot enter CI logs.
"""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from datetime import timedelta
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
from uuid import UUID, uuid4

IMAGE = "postgres:15-alpine"
PGDATA = "/var/lib/postgresql/data"
LABEL = "ai13.kan48.disposable-verification"
PREVIOUS_REVISION = "0010"
REVISION = "0011"
HEADER = "source_key,source_system,entity_type,legal_name,tax_code,phone,email,address"
CASES = (
    "migration", "historical_evidence_upgrade", "concurrent_update", "concurrent_insert", "inverse_lock_order",
    "manifest_validation", "snapshot_completeness", "mixed_batch_reconciliation",
    "f2_origin", "f2_timestamp", "matching_version_consistency", "f3_policy",
    "f4_cross_writer", "batch_idempotency", "transaction_rollback", "raw_immutability",
)


class VerificationError(RuntimeError):
    pass


class VerificationUnavailable(RuntimeError):
    pass


def require(condition, message):
    if not condition:
        raise VerificationError(message)


def docker(*args, env=None, timeout=30, check=True):
    return subprocess.run(
        ["docker", *args], env=env, timeout=timeout, check=check,
        capture_output=True, text=True,
    )


def local_docker():
    if shutil.which("docker") is None:
        raise VerificationUnavailable("Docker executable is unavailable")
    require(not any(os.getenv(key) for key in ("DOCKER_HOST", "DOCKER_TLS", "DOCKER_TLS_VERIFY")),
            "Docker host and TLS overrides are unsupported")
    context, = json.loads(docker("context", "inspect").stdout)
    endpoint = context["Endpoints"]["docker"]["Host"]
    require(endpoint == "unix:///var/run/docker.sock" or endpoint.lower().startswith("npipe:////./pipe/"),
            "A local Docker socket is required")
    def run(*args, env=None, **options):
        local_env = dict(os.environ if env is None else env)
        local_env.pop("DOCKER_CONTEXT", None)
        return docker("--host", endpoint, *args, env=local_env, **options)

    require(run("info", "--format", "{{.OSType}}").stdout.strip() == "linux",
            "A local Linux Docker engine is required")
    run("image", "inspect", IMAGE)
    return run


def inspect_owned(run, container, token, *, absent_ok=False):
    response = run("inspect", container, check=False)
    if response.returncode and absent_ok and any(
        message in response.stderr for message in ("No such object", "No such container")
    ):
        return None
    response.check_returncode()
    info, = json.loads(response.stdout)
    require(info["Id"] == container and info["Config"]["Labels"].get(LABEL) == token,
            "Unexpected container identity")
    return info


def checked_port(run, container, token):
    info = inspect_owned(run, container, token)
    require(PGDATA in (info["HostConfig"].get("Tmpfs") or {}), "PGDATA must use tmpfs")
    require(not any(m["Type"] in {"bind", "volume"} for m in info["Mounts"]),
            "A bind mount or volume was detected")
    bindings = info["NetworkSettings"]["Ports"].get("5432/tcp") or []
    require(len(bindings) == 1 and bindings[0]["HostIp"] == "127.0.0.1",
            "PostgreSQL must be published only to IPv4 loopback")
    return int(bindings[0]["HostPort"])


def csv_data(*rows, newline="\n"):
    lines = (
        f"{key},CRM_A,{kind},{name},{tax},0901112222,synthetic@example.net,12 Road"
        for key, kind, name, tax in rows
    )
    return (newline.join((HEADER, *lines)) + newline).encode()


def account(key, name, tax="0101234567"):
    return key, "COMPANY", name, tax


def sqlstate(error):
    value = getattr(error.orig, "pgcode", None) or getattr(error.orig, "sqlstate", None)
    return value if isinstance(value, str) and re.fullmatch(r"[A-Z0-9]{5}", value) else "DBAPI_ERROR"


def rolled_back_worker(states, allowed):
    require(len(states) == 2 and states.count(None) >= 1,
            "Expected at least one successful worker")
    for worker, state in enumerate(states):
        if state is not None:
            require(state in allowed, "Unexpected SQLSTATE from worker")
            return worker
    return None


def result(report, case, status="PASS", **details):
    entry = {"case": case, "status": status, **details}
    report["cases"][case] = entry


def current_revision(engine):
    with engine.connect() as conn:
        return conn.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one()


def verify_migrations(report, config, sessions, engine):
    from alembic import command
    from alembic.script import ScriptDirectory
    from sqlalchemy import Text, inspect, select
    from backend.canonical.matching_pipeline_service import CanonicalMatchingPipelineService
    from backend.matching.matching_engine import MatchingRunRequest
    from backend.models.matching import CandidatePairEvidence
    from scripts.verify_postgresql_triggers import verify_revision

    def evidence_snapshot(db):
        return {
            row.id: (row.candidate_pair_id, row.provenance, row.policy_version, row.is_legacy_evidence)
            for row in db.scalars(select(CandidatePairEvidence))
        }

    def evidence_schema():
        inspector = inspect(engine)
        table = CandidatePairEvidence.__tablename__
        column = next(field for field in inspector.get_columns(table) if field["name"] == "provenance")
        with engine.connect() as db:
            default = db.exec_driver_sql(f"SELECT {column['default']}").scalar_one()
        return column, (inspector.get_foreign_keys(table), inspector.get_check_constraints(table),
                        inspector.get_indexes(table), default)

    result(report, "migration", "IN PROGRESS")
    command.upgrade(config, REVISION)
    require(current_revision(engine) == REVISION, "Unexpected migrated database revision")
    with engine.connect() as db:
        verify_revision(db, ScriptDirectory.from_config(config))
    result(report, "migration", revision=REVISION, from_empty=True, revision_guard="PASS")

    result(report, "historical_evidence_upgrade", "IN PROGRESS")
    command.downgrade(config, PREVIOUS_REVISION)
    require(current_revision(engine) == PREVIOUS_REVISION, "Historical fixture needs revision 0010")
    previous_column, previous_objects = evidence_schema()
    require(previous_column["type"].length == 100, "Unexpected revision 0010 provenance type")
    keys = {"PG-HIST-L", "PG-HIST-R"}
    with sessions() as db:
        write(db, csv_data(*(account(key, "Historical Evidence") for key in sorted(keys))), "csv")
        service = CanonicalMatchingPipelineService()
        inputs = [record for record in service._fetch_records_for_systems(db, ["CRM_A"], "ACCOUNT")
                  if record.source_key in keys]
        matched = service.engine.execute_matching_run(
            MatchingRunRequest(run_code="PG-HIST-EVIDENCE", entity_pool="ACCOUNT"),
            records=inputs, session=db,
        )
        require(matched.status == "COMPLETED", "Historical evidence fixture failed to match")
        rows = db.scalars(select(CandidatePairEvidence)).all()
        require(len(rows) > 1, "Historical evidence fixture created too few rows")
        rows[0].is_legacy_evidence = True
        rows[0].provenance = "LEGACY_MIGRATION"
        rows[0].policy_version = None
        db.commit()
        historical = evidence_snapshot(db)

    command.upgrade(config, REVISION)
    require(current_revision(engine) == REVISION, "Historical upgrade did not reach head")
    column, objects = evidence_schema()
    require(isinstance(column["type"], Text) and column["nullable"] == previous_column["nullable"]
            and objects == previous_objects,
            "Historical upgrade changed evidence constraints, index, foreign key or default")
    with sessions() as db:
        require(evidence_snapshot(db) == historical, "Historical upgrade rewrote evidence")
    result(report, "historical_evidence_upgrade", from_revision=PREVIOUS_REVISION,
           revision=REVISION, evidence_rows_preserved=len(historical))


def run_disposable_database(report, repo, port, user, password):
    from alembic.config import Config
    from alembic.script import ScriptDirectory
    from sqlalchemy import create_engine
    from sqlalchemy.engine import URL, make_url

    url = URL.create("postgresql+psycopg2", username=user, password=password,
                     host="127.0.0.1", port=port, database=user)
    identity_engine = create_engine(url, connect_args={"connect_timeout": 5})
    try:
        with identity_engine.connect() as conn:
            identity = conn.exec_driver_sql(
                "SELECT current_database(), current_user, inet_server_port(), "
                "current_setting('data_directory'), current_setting('server_version_num')"
            ).one()
            require(tuple(identity[:4]) == (user, user, 5432, PGDATA) and int(identity[4]) // 10000 == 15,
                    "Unexpected PostgreSQL database identity or version")
            require(not conn.exec_driver_sql(
                "SELECT EXISTS (SELECT 1 FROM pg_tables WHERE schemaname = 'public')"
            ).scalar_one(), "The test database is not empty")
    finally:
        identity_engine.dispose()

    db_url = url.render_as_string(hide_password=False)
    os.environ["DATABASE_URL"] = db_url
    sys.path.insert(0, str(repo))
    from backend.database import SessionLocal, engine

    try:
        require(engine.url == url, "Application engine selected an unexpected database")
        config = Config(str(repo / "alembic.ini"))
        config.set_main_option("script_location", str(repo / "backend" / "alembic"))
        config.set_main_option("sqlalchemy.url", db_url)
        require(make_url(config.get_main_option("sqlalchemy.url")) == url, "Unexpected Alembic URL")
        require(ScriptDirectory.from_config(config).get_heads() == [REVISION], "Review the new migration head")
        # DEV-13 preserves existing loggers. Disable their output for this CI harness.
        previous_logging_level = logging.root.manager.disable
        logging.disable(logging.CRITICAL)
        try:
            verify_migrations(report, config, SessionLocal, engine)
        finally:
            logging.disable(previous_logging_level)
        run_concurrency(report, SessionLocal, engine)
        run_sequential(report, SessionLocal)
        verify_raw_immutability(report, SessionLocal)
    finally:
        engine.dispose()


def write(db, payload, writer, **manifest_options):
    from sqlalchemy import text
    from backend.canonical.intake_service import IntakeService
    from backend.services.intake_processor import run_intake_pipeline
    from backend.services.storage_adapter import StorageAdapter

    if db.get_bind().dialect.name == "postgresql":
        db.execute(text("SET LOCAL statement_timeout = '35s'"))
        db.execute(text("SET LOCAL lock_timeout = '20s'"))
    if writer == "canonical":
        return IntakeService().ingest_csv_file(db, payload, "CRM_A", file_name="fixture.csv")
    pipeline = run_intake_pipeline(payload, "fixture.csv", "ACCOUNT", "PGVER")
    return StorageAdapter(db=db).save_pipeline_result(pipeline, **manifest_options)


def history(db, key, *, original=None):
    from sqlalchemy import select
    from backend.models.intake import SourceRecord, SourceRecordVersion

    record = db.scalars(select(SourceRecord).where(SourceRecord.source_key == key)).one()
    versions = db.scalars(select(SourceRecordVersion).where(
        SourceRecordVersion.source_record_id == record.id,
    ).order_by(SourceRecordVersion.version_number)).all()
    require(bool(versions), "Source record has no version")
    require([v.version_number for v in versions] == list(range(1, len(versions) + 1)),
            "Version numbers are not consecutive")
    require([v.is_current for v in versions] == [False] * (len(versions) - 1) + [True],
            "Expected exactly one latest current version")
    require(versions[-1].effective_to is None
            and all(a.effective_to == b.effective_from for a, b in zip(versions, versions[1:])),
            "Version validity intervals are inconsistent")
    require(versions[0].raw_payload == record.record_payload, "Original raw payload changed")
    if original is not None:
        require(record.record_payload == original, "The pre-race raw payload changed")
    return record, versions


def totals(sessions):
    from sqlalchemy import func, select
    from backend.models.intake import BatchRowResult, ImportBatch, SourceRecord, SourceRecordVersion

    with sessions() as db:
        return tuple(db.scalar(select(func.count()).select_from(model))
                     for model in (ImportBatch, BatchRowResult, SourceRecord, SourceRecordVersion))


def require_delta(sessions, before, *expected):
    require(tuple(n - old for n, old in zip(totals(sessions), before)) == expected,
            "Unexpected batch, row, record or version counts")


def no_partial_batch(sessions, payload):
    from sqlalchemy import func, select
    from backend.models.intake import BatchRowResult, ImportBatch, SourceRecord, SourceRecordVersion

    checksum = hashlib.sha256(payload).hexdigest()
    with sessions() as db:
        require(not db.scalars(select(ImportBatch).where(ImportBatch.file_checksum == checksum)).first(),
                "Rolled-back transaction left a batch")
        for model in (BatchRowResult, SourceRecord, SourceRecordVersion):
            orphans = db.scalar(select(func.count()).select_from(model).outerjoin(
                ImportBatch, ImportBatch.id == model.import_batch_id,
            ).where(ImportBatch.id.is_(None)))
            require(orphans == 0, "Rolled-back transaction left orphan data")

def run_concurrency(report, sessions, engine):
    from sqlalchemy import event, text
    from sqlalchemy.exc import DBAPIError

    local = threading.local()

    def rendezvous_after_first_lock(conn, cursor, statement, params, context, many):
        gate = getattr(local, "gate", None)
        sql = " ".join(statement.lower().split())
        if gate is not None and "from source_records" in sql and "for update" in sql:
            local.gate = None
            try:
                gate.wait(timeout=2)
            except threading.BrokenBarrierError:
                # Ordered locking may serialize both workers before the rendezvous.
                pass

    def concurrent(inputs, *, probe_first_lock=False):
        start = threading.Barrier(2)
        lock_gate = threading.Barrier(2) if probe_first_lock else None

        def worker(item):
            with sessions() as db:
                pid = db.scalar(text("SELECT pg_backend_pid()"))
                try:
                    local.gate = lock_gate
                    start.wait(timeout=8)
                    write(db, *item)
                    return pid, None
                except DBAPIError as exc:
                    db.rollback()
                    return pid, sqlstate(exc)
                finally:
                    local.gate = None

        event.listen(engine, "after_cursor_execute", rendezvous_after_first_lock)
        try:
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(worker, inputs))
        finally:
            event.remove(engine, "after_cursor_execute", rendezvous_after_first_lock)
        require(len({pid for pid, _ in results}) == 2, "Workers did not use independent connections")
        return [state for _, state in results]

    def assert_names(key, original_names, names, *, raw=None):
        with sessions() as db:
            record, versions = history(db, key, original=raw)
            require(record.record_payload["legal_name"] in original_names, "Unexpected original version")
            persisted = [version.raw_payload["legal_name"] for version in versions]
            require(sorted(persisted) == sorted(names), "Expected versions were not preserved")
            return dict(record.record_payload)

    def replay(inputs, worker):
        payload, writer = inputs[worker]
        with sessions() as db:
            write(db, payload, writer)
        before = totals(sessions)
        with sessions() as db:
            write(db, payload, writer)
        require_delta(sessions, before, 0, 0, 0, 0)
        return {"worker": worker + 1, "mode": "manual_in_harness", "replay": "idempotent"}

    result(report, "concurrent_update", "IN PROGRESS")
    with sessions() as db:
        write(db, csv_data(account("PG-UP", "Update V1"), account("PG-A", "A V1"),
                           account("PG-B", "B V1")), "csv")
        original = {key: dict(history(db, f"PG-{key}")[0].record_payload) for key in ("UP", "A", "B")}

    updates = [(csv_data(account("PG-UP", "Update One")), "canonical"),
               (csv_data(account("PG-UP", "Update Two")), "csv")]
    before = totals(sessions)
    states = concurrent(updates)
    result(report, "concurrent_update", "IN PROGRESS", sqlstates=states)
    require(states == [None, None], "Both writers must commit an existing-key update")
    require_delta(sessions, before, 2, 2, 0, 2)
    assert_names("PG-UP", {"Update V1"}, ["Update V1", "Update One", "Update Two"], raw=original["UP"])
    result(report, "concurrent_update", sqlstates=states)

    result(report, "concurrent_insert", "IN PROGRESS")
    insert_names = ["Insert One", "Insert Two"]
    inserts = [(csv_data(account("PG-NEW", name)), writer)
               for name, writer in zip(insert_names, ("canonical", "csv"))]
    before = totals(sessions)
    states = concurrent(inserts)
    result(report, "concurrent_insert", "IN PROGRESS", sqlstates=states)
    loser = rolled_back_worker(states, {"23505", "40001"})
    retry = None
    if loser is None:
        insert_origin = assert_names("PG-NEW", set(insert_names), insert_names)
    else:
        require_delta(sessions, before, 1, 1, 1, 1)
        no_partial_batch(sessions, inserts[loser][0])
        winner_name = insert_names[1 - loser]
        insert_origin = assert_names("PG-NEW", {winner_name}, [winner_name])
        retry = replay(inserts, loser)
    require_delta(sessions, before, 2, 2, 1, 2)
    assert_names("PG-NEW", {insert_origin["legal_name"]}, insert_names, raw=insert_origin)
    result(report, "concurrent_insert", sqlstates=states, rollback_worker=None if loser is None else loser + 1,
           retry=retry, unique_violation="23505" in states)

    result(report, "inverse_lock_order", "IN PROGRESS")
    inverse = [
        (csv_data(account("PG-A", "First A"), account("PG-B", "First B")), "canonical"),
        (csv_data(account("PG-B", "Second B"), account("PG-A", "Second A")), "canonical"),
    ]
    before = totals(sessions)
    states = concurrent(inverse, probe_first_lock=True)
    result(report, "inverse_lock_order", "IN PROGRESS", sqlstates=states)
    loser = rolled_back_worker(states, {"40P01", "40001"})
    retry = None
    if loser is not None:
        require_delta(sessions, before, 1, 2, 0, 2)
        no_partial_batch(sessions, inverse[loser][0])
        for key in ("A", "B"):
            winner_prefix = ("First", "Second")[1 - loser]
            assert_names(f"PG-{key}", {f"{key} V1"}, [f"{key} V1", f"{winner_prefix} {key}"],
                         raw=original[key])
        retry = replay(inverse, loser)
    require_delta(sessions, before, 2, 4, 0, 4)
    for key in ("A", "B"):
        assert_names(f"PG-{key}", {f"{key} V1"}, [f"{key} V1", f"First {key}", f"Second {key}"],
                     raw=original[key])
    result(report, "inverse_lock_order", sqlstates=states, deadlock="40P01" in states,
           rollback_worker=None if loser is None else loser + 1, retry=retry)


def verify_manifest_and_mixed(report, sessions):
    from backend.services.storage_adapter import StorageAdapter

    with sessions() as db:
        adapter = StorageAdapter(db=db)
        for case, key, manifest in (
            ("manifest_validation", "PG-M1", {"is_complete": "false", "expected_row_count": 1}),
            ("snapshot_completeness", "PG-M2", {"is_complete": False, "expected_row_count": 1}),
            ("snapshot_completeness", "PG-M3", {"is_complete": True, "expected_row_count": 2}),
        ):
            result(report, case, "IN PROGRESS")
            data = csv_data(account(key, "Manifest"))
            before = totals(sessions)
            saved = write(db, data, "csv", manifest=manifest, require_manifest=True)
            require_delta(sessions, before, 1, 1, 0, 0)
            batch_code = saved["batch_code"]
            failed = adapter.reconcile_batch_with_db(batch_code)
            require(saved["status"] == "FAILED_INCOMPLETE_BATCH" and failed["batch_status"] == "FAILED"
                    and failed["counts_balanced"] and not failed["provenance_intact"]
                    and (failed["accepted"], failed["rejected"]) == (0, 1),
                    "Invalid manifest did not produce a balanced failure")
            recovered = write(db, data, "csv", manifest={"is_complete": True, "expected_row_count": 1},
                              require_manifest=True)
            fixed = adapter.reconcile_batch_with_db(batch_code)
            require(recovered["batch_code"] == batch_code and fixed["batch_status"] == "COMPLETED"
                    and fixed["counts_balanced"] and fixed["provenance_intact"],
                    "Corrected manifest did not recover the failed batch")
            db.rollback()
            if case == "manifest_validation":
                result(report, case)
        result(report, "snapshot_completeness", checks=["incomplete_flag", "row_count_mismatch"])

        result(report, "mixed_batch_reconciliation", "IN PROGRESS")
        data = csv_data(account("PG-MIX", "Mixed V1"), ("PG-INVALID", "CONTACT", "Bad type", "0101234568"))
        stored = write(db, data, "csv")
        mixed = adapter.reconcile_batch_with_db(stored["batch_code"])
        require(mixed["counts_balanced"] and mixed["provenance_intact"]
                and (mixed["received"], mixed["accepted"], mixed["quarantined"], mixed["rejected"]) == (2, 1, 1, 0)
                and [row["row_status"] for row in mixed["row_provenance"]] == ["VALID", "QUARANTINED"],
                "Mixed batch did not reconcile")
        db.rollback()
        verify_column_quarantine(db, adapter)
        result(report, "mixed_batch_reconciliation", column_count_writers=["csv", "canonical"])
        result(report, "batch_idempotency", "IN PROGRESS")
        before = totals(sessions)
        replayed = write(db, data, "csv")
        require(replayed["status"] == "SKIPPED_IDEMPOTENT"
                and adapter.reconcile_batch_with_db(replayed["batch_code"]) == mixed,
                "Replayed batch changed its persisted reconciliation")
        db.rollback()
        require_delta(sessions, before, 0, 0, 0, 0)
        result(report, "batch_idempotency")


def verify_column_quarantine(db, adapter):
    from sqlalchemy import select
    from backend.models.intake import BatchRowResult, ImportBatch
    from backend.services.intake_processor import CSV_ROW_COLUMN_COUNT_MISMATCH
    from backend.services.source_record_versioning import payload_checksum

    for writer in ("csv", "canonical"):
        valid = csv_data(account(f"PG-B2-{writer}", "Valid Company"))
        invalid = csv_data(account(f"PG-B2-BAD-{writer}", "Invalid Company")).splitlines()[1]
        only_extra = b"," * len(HEADER.split(",")) + b"extra-only"
        data = valid + invalid + b',"quoted, extra",\n' + only_extra + b"\n"
        if writer == "csv":
            response = write(db, data, writer, manifest={"is_complete": True, "expected_row_count": 3},
                             require_manifest=True)
            batch_code = response["batch_code"]
        else:
            batch_code = write(db, data, writer).batch_code
        recon = adapter.reconcile_batch_with_db(batch_code)
        require(recon["counts_balanced"] and recon["provenance_intact"]
                and (recon["received"], recon["accepted"], recon["quarantined"], recon["rejected"]) == (3, 1, 2, 0)
                and recon["db_source_records_count"] == recon["db_versions_count"] == 1,
                "Column-count quarantine failed reconciliation")
        rows = db.scalars(select(BatchRowResult).join(
            ImportBatch, BatchRowResult.import_batch_id == ImportBatch.id,
        ).where(ImportBatch.batch_code == batch_code, BatchRowResult.row_status == "QUARANTINED")
            .order_by(BatchRowResult.row_number)).all()
        require(len(rows) == 2, "Column-count quarantine did not preserve both rows")
        for row, extras in zip(rows, (["quoted, extra", ""], ["extra-only"])):
            require(row.quarantine_reason == CSV_ROW_COLUMN_COUNT_MISMATCH and row.source_record_id is None
                    and row.raw_row_data["extra_fields"] == extras
                    and row.raw_row_hash == payload_checksum(row.raw_row_data),
                    "Column-count quarantine evidence did not survive persistence")
        require(all(row["source_record_version_id"] is None for row in recon["row_provenance"]
                    if row["row_status"] == "QUARANTINED"),
                "Column-count quarantine unexpectedly linked an intake version")
        db.rollback()


def verify_provenance(report, sessions):
    from sqlalchemy import select
    from backend.models.intake import BatchRowResult, ImportBatch
    from backend.services.storage_adapter import StorageAdapter

    result(report, "f2_origin", "IN PROGRESS")
    with sessions() as db:
        adapter = StorageAdapter(db=db)
        initial = csv_data(account("PG-F2", "Historical V1"))
        first = write(db, initial, "csv")
        first_code = first["batch_code"]
        require(adapter.reconcile_batch_with_db(first_code)["provenance_intact"],
                "Initial F2 fixture is not certified")
        _, (v1,) = history(db, "PG-F2")
        v1.raw_payload = {
            **v1.raw_payload,
            "_provenance": {**v1.raw_payload["_provenance"], "source_key": "WRONG-ORIGIN"},
        }
        db.flush()
        invalid = adapter.reconcile_batch_with_db(first_code)
        require(invalid["counts_balanced"] and not invalid["provenance_intact"]
                and invalid["row_provenance"][0]["source_record_version_id"] is None,
                "Conflicting origin was certified")
        db.rollback()
        require(adapter.reconcile_batch_with_db(first_code)["provenance_intact"],
                "Origin rollback did not restore provenance")
        result(report, "f2_origin")

        result(report, "f2_timestamp", "IN PROGRESS")
        write(db, csv_data(account("PG-F2", "Historical V2")), "csv")
        third = write(db, csv_data(account("PG-F2", "Historical V1"), newline="\r\n"), "csv")
        _, (v1, v2, v3) = history(db, "PG-F2")
        require(v1.checksum == v3.checksum != v2.checksum, "Unexpected historical checksum sequence")
        first_row = db.scalars(select(BatchRowResult).join(
            ImportBatch, BatchRowResult.import_batch_id == ImportBatch.id,
        ).where(ImportBatch.batch_code == first_code)).one()
        first_row.created_at = v3.effective_from
        db.flush()
        invalid = adapter.reconcile_batch_with_db(first_code)
        require(invalid["counts_balanced"] and not invalid["provenance_intact"]
                and invalid["row_provenance"][0]["source_record_version_id"] is None
                and adapter.reconcile_batch_with_db(third["batch_code"])["provenance_intact"],
                "Historical batch was incorrectly rebound at a later version boundary")
        db.rollback()
        require(adapter.reconcile_batch_with_db(first_code)["provenance_intact"],
                "Timestamp rollback did not restore provenance")
        result(report, "f2_timestamp")

def verify_matching(report, sessions):
    from sqlalchemy import select
    from backend.canonical.matching_pipeline_service import CanonicalMatchingPipelineService
    from backend.matching.matching_engine import MatchingRunRequest
    from backend.models.matching import CandidatePair, CandidatePairEvidence

    result(report, "matching_version_consistency", "IN PROGRESS")
    keys = {"PG-ML", "PG-MR"}
    previous = {}
    observed = {}
    with sessions() as db:
        service = CanonicalMatchingPipelineService()
        for number, (version, tax, policy) in enumerate((
            (1, "0101234567", "1.0"),
            (2, "0101234568", "123456"),
            (2, "0101234568", "1234567"),
            (2, "0101234568", "normalization-policy-2026-12-04-review"),
        ), 1):
            if number <= 2:
                write(db, csv_data(*(account(key, "Matching Company", tax) for key in sorted(keys))), "csv")
            inputs = [record for record in service._fetch_records_for_systems(db, ["CRM_A"], "ACCOUNT")
                      if record.source_key in keys]
            require(len(inputs) == 2 and all(record.version_number == version for record in inputs),
                    "Matching inputs did not use the latest expected versions")
            matched = service.engine.execute_matching_run(
                MatchingRunRequest(run_code=f"PG-POLICY-{number}", entity_pool="ACCOUNT",
                                   normalization_policy_version=policy),
                records=inputs, session=db,
            )
            require(matched.status == "COMPLETED", "Matching run did not complete")
            pair = db.scalars(select(CandidatePair).where(
                CandidatePair.matching_run_id == UUID(matched.matching_run_id),
            )).one()
            rows = db.scalars(select(CandidatePairEvidence).where(
                CandidatePairEvidence.candidate_pair_id == pair.id,
            )).all()
            require(rows and all(row.policy_version == "1.0-EXPERIMENTAL"
                                 and all(record.version_id in row.provenance for record in inputs)
                                 for row in rows),
                    "Persisted evidence lost version UUID or scoring policy")
            require(any(row.left_normalized_value == tax and row.right_normalized_value == tax for row in rows),
                    "Matching evidence did not use the expected version operands")
            observed[policy] = all(row.provenance.partition(":norm_ver=")[2] == policy for row in rows)
            require(all(db.get(CandidatePairEvidence, pk).provenance == saved for pk, saved in previous.items()),
                    "Historical evidence changed after matching")
            previous.update({row.id: row.provenance for row in rows})
    result(report, "matching_version_consistency")
    result(report, "f3_policy", "PASS" if all(observed.values()) else "FAILED", policy_metadata_preserved=observed)


def verify_cross_writer(report, sessions):
    from backend.canonical.matching_pipeline_service import CanonicalMatchingPipelineService
    from backend.services.storage_adapter import StorageAdapter

    result(report, "f4_cross_writer", "IN PROGRESS")
    details = {}
    with sessions() as db:
        adapter = StorageAdapter(db=db)
        for first, second in (("csv", "canonical"), ("canonical", "csv")):
            for padded in (False, True):
                key = f"PG-F4-{first}-{int(padded)}"
                name = " Padded Name " if padded else "Plain Name"
                payload = account(key, name)
                write(db, csv_data(payload), first)
                record, (original,) = history(db, key)
                raw, original_hash = dict(record.record_payload), original.checksum
                first_id = original.id
                require(raw["legal_name"] == name, "First writer changed raw whitespace")
                db.rollback()
                submitted = csv_data(payload, newline="\r\n")
                response = write(db, submitted, second)
                batch_code = response.batch_code if second == "canonical" else response["batch_code"]
                checked = adapter.reconcile_batch_with_db(batch_code)
                require(checked["counts_balanced"] and checked["provenance_intact"]
                        and checked["db_versions_count"] == 0
                        and checked["row_provenance"][0]["source_record_version_id"] == str(first_id),
                        "Cross-writer reuse could not be reconciled to the existing version")
                record, versions = history(db, key)
                require(len(versions) == 1 and record.record_payload == raw and versions[0].checksum == original_hash,
                        "Same cross-writer raw row created a version or rewrote history")
                matching_input, = [item for item in CanonicalMatchingPipelineService()._fetch_records_for_systems(
                    db, ["CRM_A"], "ACCOUNT",
                ) if item.source_key == key]
                require(matching_input.normalized_name == name.strip().upper()
                        and matching_input.tax_code == "0101234567",
                        "Normalized matching fields changed after cross-writer reuse")
                db.rollback()

                before = totals(sessions)
                write(db, submitted, second)
                db.rollback()
                require_delta(sessions, before, 0, 0, 0, 0)
                changed_names = (name.strip() if padded else " Plain Name ", "Renamed")
                for writer, changed_name in zip((second, first), changed_names):
                    write(db, csv_data(account(key, changed_name)), writer)
                record, versions = history(db, key, original=raw)
                require([row.raw_payload["legal_name"] for row in versions] == [name, *changed_names]
                        and versions[0].checksum == original_hash and len({row.checksum for row in versions}) == 3,
                        "True raw changes did not append exactly V2 and V3")
                details[f"{first}_then_{second}_{'padded' if padded else 'plain'}"] = {
                    "same_row_versions": 1, "after_two_raw_changes": len(versions),
                }
                db.rollback()
    result(report, "f4_cross_writer", versions_by_case=details)


def verify_rollback(report, sessions):
    from sqlalchemy import event

    class ForcedRollback(Exception):
        pass

    result(report, "transaction_rollback", "IN PROGRESS")
    writers = ("canonical", "csv")

    def fail_before_commit(session):
        session.flush()
        raise ForcedRollback

    for writer in writers:
        key = f"PG-ROLL-{writer}"
        data = csv_data(account(key, "Uncommitted"))
        with sessions() as db:
            write(db, csv_data(account(key, "Committed")), writer)
            before = totals(sessions)
            event.listen(db, "before_commit", fail_before_commit, once=True)
            try:
                write(db, data, writer)
            except ForcedRollback:
                require(not db.in_transaction(), "Intake did not roll back the failed transaction")
            else:
                raise VerificationError("Injected rollback did not run")
            require_delta(sessions, before, 0, 0, 0, 0)
            no_partial_batch(sessions, data)
            record, (version,) = history(db, key)
            require(record.record_payload["legal_name"] == version.raw_payload["legal_name"] == "Committed",
                    "Rollback did not restore the committed version")
    result(report, "transaction_rollback", writers=writers)


def run_sequential(report, sessions):
    verify_manifest_and_mixed(report, sessions)
    verify_provenance(report, sessions)
    verify_matching(report, sessions)
    verify_cross_writer(report, sessions)
    verify_rollback(report, sessions)


def verify_raw_immutability(report, sessions):
    from sqlalchemy import update
    from sqlalchemy.exc import DBAPIError
    from backend.models.intake import SourceRecord

    result(report, "raw_immutability", "IN PROGRESS")
    with sessions() as db:
        record, _ = history(db, "PG-ROLL-canonical")
        pk, original = record.id, dict(record.record_payload)
        try:
            db.execute(update(SourceRecord).where(SourceRecord.id == pk).values(
                record_payload={"legal_name": "Forbidden Update"},
            ))
        except DBAPIError as exc:
            require(sqlstate(exc) == "P0001" and "IMMUTABILITY_VIOLATION" in str(exc.orig),
                    "Unexpected error from the raw immutability trigger")
            db.rollback()
        else:
            db.rollback()
            raise VerificationError("PostgreSQL allowed an update of immutable raw payload")
        record, _ = history(db, "PG-ROLL-canonical")
        require(record.record_payload == original, "Raw record changed after rejected update")
    result(report, "raw_immutability")


def run_container(report):
    repo = Path.cwd().resolve()
    require((repo / "backend/database.py").is_file() and (repo / "alembic.ini").is_file(),
            "Run from the repository root")
    run = local_docker()
    token = uuid4().hex
    name = f"kan48_verify_{token[:16]}"
    password = secrets.token_hex(24)
    runtime_env = {**os.environ, "POSTGRES_PASSWORD": password}
    container = run(
        "run", "-d", "--rm", "--pull", "never", "--name", name, "--label", f"{LABEL}={token}",
        "--tmpfs", f"{PGDATA}:rw", "-p", "127.0.0.1::5432", "-e", f"POSTGRES_USER={name}",
        "-e", f"POSTGRES_DB={name}", "-e", "POSTGRES_PASSWORD", IMAGE, env=runtime_env,
    ).stdout.strip()
    require(bool(re.fullmatch(r"[a-f0-9]{64}", container)), "Docker did not return a container ID")
    try:
        port = checked_port(run, container, token)
        for _ in range(60):
            probe = run("exec", container, "pg_isready", "-h", "127.0.0.1", "-U", name, "-d", name,
                        check=False, timeout=5)
            if probe.returncode == 0:
                break
            time.sleep(1)
        else:
            raise VerificationError("PostgreSQL did not become ready")
        require(checked_port(run, container, token) == port, "Container port mapping changed")
        run_disposable_database(report, repo, port, name, password)
    finally:
        if inspect_owned(run, container, token, absent_ok=True) is not None:
            run("stop", "--time", "3", container)


def self_test_outcomes():
    for states, allowed, expected in (
        ([None, None], {"23505"}, None),
        (["23505", None], {"23505"}, 0),
        ([None, "40P01"], {"40P01"}, 1),
        (["40001", None], {"23505", "40001"}, 0),
    ):
        require(rolled_back_worker(states, allowed) == expected, "Unexpected worker classification")
    for states in (["23505", "23505"], [None, "55P03"], [None]):
        try:
            rolled_back_worker(states, {"23505"})
        except VerificationError:
            continue
        raise VerificationError("Invalid worker outcomes were accepted")
    print("PASS outcome classification: 7 assertions")
    complete = {case: {"status": "PASS"} for case in CASES}
    require(merge_gate_status({"cases": complete}) == "PASS", "Complete passing report was rejected")
    for status in ("FAILED", "BLOCKED", "NOT TESTED", "IN PROGRESS"):
        cases = {**complete, CASES[0]: {"status": status}}
        expected = "FAILED" if status == "IN PROGRESS" else status
        require(merge_gate_status({"cases": cases}) == expected, "Incorrect merge gate status")
    incomplete = {case: complete[case] for case in CASES[1:]}
    require(merge_gate_status({"cases": incomplete}) == "NOT TESTED", "Missing case passed the gate")
    require(merge_gate_status({"cases": complete, "error": "cleanup failed"}) == "FAILED",
            "Harness failure passed the gate")
    require(merge_gate_status({"cases": {}, "unavailable": "Docker unavailable"}) == "NOT TESTED",
            "Unavailable database was not reported as untested")
    print("PASS merge gate classification: 8 assertions")


def verify(report):
    try:
        with open(os.devnull, "w", encoding="utf-8") as sink, redirect_stdout(sink), redirect_stderr(sink):
            run_container(report)
    except VerificationUnavailable as exc:
        report["unavailable"] = str(exc)
    except VerificationError as exc:
        report["error"] = str(exc)
    except Exception as exc:
        # Driver and subprocess messages may contain connection details or Docker output.
        report["error"] = type(exc).__name__
    if "error" in report:
        for case in report["cases"].values():
            if case["status"] == "IN PROGRESS":
                case["status"] = "FAILED"


def merge_gate_status(report):
    statuses = {report["cases"].get(case, {}).get("status", "NOT TESTED") for case in CASES}
    if "error" in report or statuses - {"PASS", "BLOCKED", "NOT TESTED"}:
        return "FAILED"
    if "unavailable" in report or "NOT TESTED" in statuses:
        return "NOT TESTED"
    if "BLOCKED" in statuses:
        return "BLOCKED"
    return "PASS"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--run-disposable-docker", action="store_true")
    mode.add_argument("--self-test-outcomes", action="store_true")
    parser.add_argument("--merge-gate", action="store_true")
    parser.add_argument("--report-json", type=Path)
    args = parser.parse_args()
    if args.self_test_outcomes:
        if args.merge_gate or args.report_json:
            parser.error("--merge-gate and --report-json require --run-disposable-docker")
        self_test_outcomes()
        return 0
    if not args.merge_gate:
        parser.error("--run-disposable-docker requires --merge-gate")

    report = {"schema": 1, "image": IMAGE, "mode": "merge-gate", "cases": {}}
    verify(report)
    report["status"] = merge_gate_status(report)
    report["cases"] = [
        report["cases"].get(case, {"case": case, "status": "NOT TESTED"}) for case in CASES
    ]
    serialized = json.dumps(report, indent=2, sort_keys=True)
    if args.report_json:
        with args.report_json.open("x", encoding="utf-8") as output:
            output.write(serialized + "\n")
    print(serialized)
    return 0 if report["status"] == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())
