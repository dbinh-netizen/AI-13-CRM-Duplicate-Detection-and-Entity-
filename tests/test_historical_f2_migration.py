"""Verify populated 0012 → 0013 with conflicting source evidence before upgrade."""

from dataclasses import dataclass
from datetime import timedelta
from hashlib import sha256
import json
from pathlib import Path
from uuid import UUID

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from backend.canonical.activation_service import CanonicalActivationService
from backend.canonical.intake_service import IntakeService
from backend.canonical.golden_record_service import GoldenRecordService
from backend.models.intake import BatchRowResult, ImportBatch, SourceRecord, SourceRecordVersion
from backend.models.matching import CandidatePair, NormalizationPolicy, NormalizedFeature
from backend.review.snapshots import approved_snapshot
from backend.services.storage_adapter import StorageAdapter
from scripts.verify_postgresql_intake_concurrency import (
    account, csv_data, sqlstate, synthetic_version_origin_conflict, write,
)
from test_w06_review_persistence import (
    _gold_name, _gold_provenance, _pair_version_map, _seed_steward_and_approver,
    _snapshot_approve, _snapshot_inputs, _snapshot_persist,
)

TRIGGER = "trg_source_record_versions_immutable_raw"
IMMUTABILITY_ERROR = "IMMUTABILITY_VIOLATION: source_record_versions.raw_payload cannot be changed"
EVIDENCE_TABLES = (
    ("source_systems", "id"), ("import_batches", "id"), ("batch_row_results", "id"),
    ("source_records", "id"), ("source_record_versions", "id"),
    ("normalization_policies", "id"), ("normalized_features", "id"), ("matching_runs", "id"),
    ("candidate_pairs", "id"), ("candidate_blocking_paths", "id"), ("candidate_pair_evidence", "id"),
    ("review_tasks", "id"), ("review_decisions", "id"), ("audit_events", "id"),
    ("canonical_memberships", "id"), ("canonical_fields", "id"), ("canonical_field_provenance", "id"),
)


@dataclass(frozen=True)
class Batch:
    data: bytes
    writer: str
    source: str = "CRM_A"

    def ingest(self, session, *, writer=None):
        writer = writer or self.writer
        if writer == "canonical":
            result = IntakeService().ingest_csv_file(session, self.data, self.source, file_name="fixture.csv")
            assert result.total_rows_valid == 1 and result.file_checksum == sha256(self.data).hexdigest()
            return result.batch_code
        assert self.source == "CRM_A"
        result = write(
            session, self.data, writer, require_manifest=True,
            manifest={
                "is_complete": True, "expected_row_count": 1,
                "expected_checksum": sha256(self.data).hexdigest(),
                "snapshot_cutoff": "2026-01-01T00:00:00+00:00",
            },
        )
        assert result["status"] in ("COMPLETED", "SKIPPED_IDEMPOTENT")
        return result["batch_code"]


def batch(key, name, writer="csv", *, source="CRM_A", newline="\n"):
    data = csv_data(account(key, name), newline=newline).replace(
        b",CRM_A,", f",{source},".encode(), 1,
    )
    return Batch(data, writer, source)


def versions(session, record_id):
    return list(session.scalars(
        sa.select(SourceRecordVersion).where(SourceRecordVersion.source_record_id == record_id)
        .order_by(SourceRecordVersion.version_number)
    ))


def row_for(session, batch_code):
    return session.scalars(
        sa.select(BatchRowResult).join(ImportBatch, ImportBatch.id == BatchRowResult.import_batch_id)
        .where(ImportBatch.batch_code == batch_code)
    ).one()


def seed_lineage(session):
    primary = batch("F2-HISTORY", "Synthetic F2 Alpha", "canonical")
    primary_code = primary.ingest(session)
    batch("F2-HISTORY-PEER", "Synthetic F2 Beta", "canonical", source="CRM_B").ingest(session)
    owner = row_for(session, primary_code).source_record_id
    original, = versions(session, owner)
    original_id = original.id
    policy = NormalizationPolicy(policy_name="Synthetic F2", version_number=1, status="ACTIVE", config_payload={})
    session.add(policy)
    session.flush()
    session.add(NormalizedFeature(
        source_record_version_id=original_id, policy_id=policy.id, feature_name="legal_name",
        raw_value="Synthetic F2 Alpha", normalized_value="synthetic f2 alpha",
    ))
    pair = _snapshot_persist(session, *_snapshot_inputs(session), normalization="f2-historical-v1")
    expected_pins = _pair_version_map(pair)
    assert expected_pins[owner] == original_id
    maker, checker, _ = _seed_steward_and_approver(session)
    session.commit()
    decision = _snapshot_approve(session, pair, (maker, checker))
    entity = UUID(CanonicalActivationService().activate_from_decision(session, decision)[0].canonical_entity_id)
    GoldenRecordService().consolidate_entity(session, entity)
    assert _gold_name(session, entity).field_value == "Synthetic F2 Alpha"
    assert _gold_provenance(session, _gold_name(session, entity)).source_record_version_id == original_id
    pair_id = pair.id
    session.commit()

    batch("F2-HISTORY", "Synthetic F2 Alpha V2").ingest(session)
    v1, v2 = versions(session, owner)
    assert v1.id == original_id and not v1.is_current and v2.is_current
    assert v1.effective_to == v2.effective_from and v2.effective_to is None
    lineage = (owner, original_id, pair_id, expected_pins, decision, entity)
    return (primary, primary_code, original_id), lineage


def seed_conflicts(session):
    # All conflicts keep actual foreign keys valid on 0012.
    owner = batch("F2-OWNER", "Synthetic owner", "canonical")
    code = owner.ingest(session)
    wrong_source = batch("F2-OWNER", "Synthetic owner", "canonical", source="CRM_B").ingest(session)
    row = row_for(session, code)
    real_owner = row.source_record_id
    row.source_record_id = row_for(session, wrong_source).source_record_id
    assert row.source_record_id != real_owner
    assert session.get(SourceRecord, row.source_record_id).source_system_id != (
        session.get(SourceRecord, real_owner).source_system_id
    )
    session.commit()
    examples = {"F2-H02": (owner, code, None)}

    for case, conflict in (("F2-H03", "source_key"), ("F2-H05", "anchor_hash")):
        upload = batch(case, "Synthetic metadata conflict")
        with synthetic_version_origin_conflict(session, conflict):
            code = upload.ingest(session)
        row = row_for(session, code)
        version, = versions(session, row.source_record_id)
        if conflict == "source_key":
            assert version.raw_payload["_provenance"]["source_key"] != row.source_key
        else:
            assert version.row_anchor_hash != sha256(b"fixture.csv:line_1").hexdigest()
        examples[case] = (upload, code, None)
        session.rollback()

    origin = batch("F2-ORIGIN", "Synthetic origin conflict")
    code = origin.ingest(session)
    original_row = row_for(session, code)
    version, = versions(session, original_row.source_record_id)
    version.import_batch_id = row_for(session, wrong_source).import_batch_id
    assert version.import_batch_id != original_row.import_batch_id
    session.commit()
    examples["F2-H04"] = (origin, code, None)

    timestamp = batch("F2-TIMESTAMP", "Synthetic observed time")
    code = timestamp.ingest(session)
    row = row_for(session, code)
    revision, = versions(session, row.source_record_id)
    row.created_at = min(revision.effective_from, session.get(ImportBatch, row.import_batch_id).created_at) - timedelta(seconds=1)
    session.commit()
    examples["F2-H06"] = (timestamp, code, None)

    first = batch("F2-CHECKSUM", "Synthetic repeated checksum")
    first_code = first.ingest(session)
    batch("F2-CHECKSUM", "Synthetic changed checksum").ingest(session)
    later = batch("F2-CHECKSUM", "Synthetic repeated checksum", newline="\r\n")
    later_code = later.ingest(session)
    row = row_for(session, first_code)
    v1, v2, v3 = versions(session, row.source_record_id)
    assert v1.checksum == v3.checksum == row.raw_row_hash != v2.checksum
    assert v1.id != v3.id and v1.import_batch_id != v3.import_batch_id
    row.created_at = v3.effective_from
    later_id = v3.id
    session.commit()
    examples["F2-H07"] = (first, first_code, None)
    examples["F2-H07-control"] = (later, later_code, later_id)
    return examples


def capture(engine, revision):
    with engine.connect() as connection:
        assert MigrationContext.configure(connection).get_current_revision() == revision
        catalog = sa.inspect(connection)
        counts = {
            name: connection.exec_driver_sql(
                f"SELECT COUNT(*) FROM {connection.dialect.identifier_preparer.quote(name)}"
            ).scalar_one()
            for name in catalog.get_table_names()
        }
        rows = {
            name: [dict(r) for r in connection.exec_driver_sql(
                f"SELECT * FROM {name} ORDER BY {order}"
            ).mappings()]
            for name, order in EVIDENCE_TABLES
        }
        raw_hashes = {
            str(row.id): sha256(row.raw_text.encode("utf-8")).hexdigest()
            for row in connection.exec_driver_sql(
                "SELECT id, CAST(raw_payload AS TEXT) AS raw_text FROM source_record_versions"
            )
        }
        schema = {
            name: {
                "indexes": [
                    {**index, "dialect_options": {
                        key: str(value) if isinstance(value, sa.sql.ClauseElement) else value
                        for key, value in index.get("dialect_options", {}).items()
                    }}
                    for index in sorted(catalog.get_indexes(name), key=lambda item: item["name"])
                ],
                "foreign_keys": sorted(catalog.get_foreign_keys(name), key=lambda item: item["name"] or ""),
                "uniques": sorted(catalog.get_unique_constraints(name), key=lambda item: item["name"] or ""),
            }
            for name in counts
        }
        if engine.dialect.name == "sqlite":
            assert connection.exec_driver_sql("PRAGMA foreign_keys").scalar_one() == 1
            assert connection.exec_driver_sql("PRAGMA integrity_check").scalar_one() == "ok"
            assert connection.exec_driver_sql("PRAGMA foreign_key_check").all() == []
            triggers = [list(row) for row in connection.exec_driver_sql(
                "SELECT name, tbl_name, sql FROM sqlite_master WHERE type = 'trigger' ORDER BY name"
            )]
        else:
            assert engine.dialect.name == "postgresql"
            assert connection.exec_driver_sql("""
                SELECT COUNT(*) FROM pg_constraint
                WHERE connamespace = current_schema()::regnamespace AND contype = 'f' AND NOT convalidated
            """).scalar_one() == 0
            triggers = [list(row) for row in connection.exec_driver_sql("""
                SELECT trigger_name, event_object_table, action_statement
                FROM information_schema.triggers WHERE trigger_schema = current_schema()
                ORDER BY trigger_name, event_object_table, event_manipulation
            """)]
    return {"counts": counts, "rows": rows, "raw_hashes": raw_hashes, "schema": schema, "triggers": triggers}


def save_evidence(directory, phase, revision, **payload):
    with (directory / f"f2-{phase}.json").open("w", encoding="utf-8") as output:
        json.dump({"revision": revision, **payload}, output, indent=2, default=str)
        output.write("\n")


def reconcile(engine, cases):
    with Session(engine) as session:
        adapter = StorageAdapter(db=session)
        return {case: adapter.reconcile_batch_with_db(code) for case, (_, code, _) in cases.items()}


def check_proof(cases, outcomes):
    for case, (_, code, version_id) in cases.items():
        result = outcomes[case]
        assert result["batch_code"] == code and result["batch_status"] == "COMPLETED", case
        assert result["counts_balanced"] and result["db_batch_row_results_total"] == 1, case
        assert (result["received"], result["accepted"], result["quarantined"], result["rejected"]) == (1, 1, 0, 0), case
        row, = result["row_provenance"]
        assert row["row_status"] == "VALID"
        if version_id is None:
            assert not result["provenance_intact"], case
            assert result["missing_provenance_keys"] == [row["source_key"]], case
            assert row["source_record_version_id"] is row["version_number"] is row["version_batch_id"] is None, case
        else:
            assert result["provenance_intact"] and not result["missing_provenance_keys"], case
            assert row["source_record_version_id"] == str(version_id), case
            assert row["version_batch_id"] and row["version_number"], case


def check_raw_guard(engine, version_id):
    version = SourceRecordVersion.__table__
    change = version.update().where(version.c.id == version_id)
    payload = {"legal_name": "Changed synthetic raw payload"}
    with pytest.raises(DBAPIError) as direct_error, engine.begin() as connection:
        connection.execute(change.values(raw_payload=payload))
    with pytest.raises(DBAPIError) as orm_error, Session(engine) as session, session.begin():
        session.get(SourceRecordVersion, version_id).raw_payload = payload
        session.flush()

    errors = {}
    for path, failure in (("direct_sql", direct_error), ("orm", orm_error)):
        error = failure.value.orig
        assert IMMUTABILITY_ERROR in str(error)
        if engine.dialect.name == "postgresql":
            assert sqlstate(failure.value) == "P0001"
            errors[path] = {"sqlstate": sqlstate(failure.value)}
        else:
            assert error.sqlite_errorname == "SQLITE_CONSTRAINT_TRIGGER"
            errors[path] = {"sqlite_errorname": error.sqlite_errorname}
    with engine.begin() as connection:
        assert connection.execute(change.values(raw_payload=version.c.raw_payload)).rowcount == 1
    return {**errors, "no_op_rowcount": 1}


def replay(engine, cases):
    for case, (upload, code, _) in cases.items():
        writers = ("canonical", "csv") if upload.source == "CRM_A" else (upload.writer,)
        for writer in writers:
            with Session(engine) as session:
                assert upload.ingest(session, writer=writer) == code, (case, writer)


def check_lineage(session, lineage):
    owner, original, pair_id, pins, decision, entity = lineage
    assert _pair_version_map(session.get(CandidatePair, pair_id)) == pins
    snapshot = approved_snapshot(session, decision)
    assert snapshot.versions == pins
    for source_id, version_id in pins.items():
        assert session.get(SourceRecordVersion, version_id).source_record_id == source_id
    features = session.scalars(sa.select(NormalizedFeature).where(
        NormalizedFeature.source_record_version_id == original,
    )).all()
    feature, = features
    assert feature.normalized_value == "synthetic f2 alpha"
    name = _gold_name(session, entity)
    assert name.field_value == session.get(SourceRecordVersion, original).raw_payload["legal_name"]
    proof = _gold_provenance(session, name)
    assert proof.source_record_id == owner and proof.source_record_version_id == original


def advance_with_rollback(engine, owner, writer, directory):
    upload = batch("F2-HISTORY", f"Synthetic F2 retry {writer}", writer)

    def fail_after_flush(session):
        session.flush()
        pending = versions(session, owner)
        assert len(pending) == version_count + 1 and pending[-1].is_current
        assert pending[-1].raw_payload["legal_name"] == f"Synthetic F2 retry {writer}"
        assert pending[-2].effective_to == pending[-1].effective_from
        raise RuntimeError("Historical F2 injected write failure")

    before = capture(engine, "0013")
    with Session(engine) as session:
        prior = versions(session, owner)
        version_count = len(prior)
        current_id = prior[-1].id
        session.rollback()
        sa.event.listen(session, "before_commit", fail_after_flush, once=True)
        with pytest.raises(RuntimeError, match="Historical F2 injected write failure"):
            upload.ingest(session)
        assert not session.in_transaction()
    rolled_back = capture(engine, "0013")
    assert rolled_back == before

    with Session(engine) as session:
        result_code = upload.ingest(session)
        rows = versions(session, owner)
        assert len(rows) == version_count + 1
        assert [row.version_number for row in rows] == list(range(1, len(rows) + 1))
        assert [row.is_current for row in rows] == [False] * version_count + [True]
        assert rows[-2].id == current_id and rows[-1].effective_to is None
        assert all(old.effective_to == new.effective_from and old.effective_from < new.effective_from
                   for old, new in zip(rows, rows[1:]))
        new_version_id = rows[-1].id
        assert rows[-1].raw_payload["legal_name"] == f"Synthetic F2 retry {writer}"
    cases = {writer: (upload, result_code, new_version_id)}
    verified = reconcile(engine, cases)
    check_proof(cases, verified)
    after = capture(engine, "0013")
    replay(engine, cases)
    assert capture(engine, "0013") == after
    assert reconcile(engine, cases) == verified
    save_evidence(directory, f"retry-{writer}", "0013",
                  failed_write_rolled_back=True, before_counts=before["counts"],
                  after_counts=after["counts"], result=verified[writer])


def verify_historical_f2(engine, migrate, tmp_path):
    """Seed conflicting rows while 0012 is actually installed, then test the same data on 0013."""
    with engine.connect() as connection:
        assert MigrationContext.configure(connection).get_current_revision() == "0012"
    with Session(engine) as session:
        historical, lineage = seed_lineage(session)
        cases = {"F2-H01": historical, **seed_conflicts(session)}
        check_lineage(session, lineage)

    before = capture(engine, "0012")
    assert TRIGGER not in {trigger[0] for trigger in before["triggers"]}
    before_proof = reconcile(engine, cases)
    save_evidence(
        tmp_path, "before", "0012", snapshot=before, reconciliation=before_proof,
        batches={case: {"code": code, "file_sha256": sha256(upload.data).hexdigest(), "writer": upload.writer}
                 for case, (upload, code, _) in cases.items()},
    )
    check_proof(cases, before_proof)

    migrate("0013")
    migrated = capture(engine, "0013")
    after_proof = reconcile(engine, cases)
    save_evidence(tmp_path, "migrated", "0013", snapshot=migrated, reconciliation=after_proof)
    for category in ("counts", "rows", "raw_hashes", "schema"):
        assert migrated[category] == before[category], category
    old_triggers = [row for row in migrated["triggers"] if row[0] != TRIGGER]
    new_triggers = [row for row in migrated["triggers"] if row[0] == TRIGGER]
    assert old_triggers == before["triggers"] and len(new_triggers) == 1
    assert new_triggers[0][1] == "source_record_versions"
    check_proof(cases, after_proof)
    assert after_proof == before_proof
    early_guard = check_raw_guard(engine, lineage[1])
    replay(engine, cases)
    assert reconcile(engine, cases) == before_proof
    assert capture(engine, "0013") == migrated

    for writer in ("canonical", "csv"):
        advance_with_rollback(engine, lineage[0], writer, tmp_path)
    with Session(engine) as session:
        check_lineage(session, lineage)
        recomputed = GoldenRecordService().consolidate_entity(session, lineage[-1])
        assert recomputed.provenance_records_created == 0
        session.commit()
        check_lineage(session, lineage)
    assert reconcile(engine, cases) == before_proof
    late_guard = check_raw_guard(engine, lineage[1])
    final = capture(engine, "0013")
    assert all(final["raw_hashes"][key] == value for key, value in before["raw_hashes"].items())
    for table in (
        "normalized_features", "matching_runs", "candidate_pairs", "candidate_pair_evidence",
        "candidate_blocking_paths", "review_tasks", "review_decisions", "audit_events",
        "canonical_memberships", "canonical_fields", "canonical_field_provenance",
    ):
        assert final["rows"][table] == before["rows"][table], table
    assert len(final["rows"]["source_record_versions"]) == len(before["rows"]["source_record_versions"]) + 2
    save_evidence(tmp_path, "final", "0013", snapshot=final, reconciliation=before_proof,
                  raw_guard_after_upgrade=early_guard, raw_guard_after_replay=late_guard,
                  checks=[f"F2-H{i:02d}" for i in range(1, 21)])


def test_historical_f2_upgrade_sqlite(tmp_path, sqlite_migrate):
    path = tmp_path / "historical-f2.db"
    url = sa.URL.create("sqlite", database=path.as_posix())

    def migrate(revision):
        sqlite_migrate(path, revision, foreign_keys=True)

    migrate("0012")
    engine = sa.create_engine(url, poolclass=sa.pool.NullPool)

    @sa.event.listens_for(engine, "connect")
    def verify_fixture(dbapi_connection, _record):
        databases = dbapi_connection.execute("PRAGMA database_list").fetchall()
        assert Path(next(item[2] for item in databases if item[1] == "main")).resolve() == path.resolve()
        dbapi_connection.execute("PRAGMA foreign_keys=ON")

    try:
        verify_historical_f2(engine, migrate, tmp_path)
    finally:
        engine.dispose()
