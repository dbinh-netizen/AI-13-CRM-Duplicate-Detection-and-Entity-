import json
from datetime import timedelta
from pathlib import Path
from uuid import UUID

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import String, Text, create_engine, event, func, inspect, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from backend.models import BatchRowResult, ImportBatch, SourceRecord, SourceRecordVersion
from backend.services.intake_processor import CSV_ROW_COLUMN_COUNT_MISMATCH, run_intake_pipeline
from backend.services.source_record_versioning import payload_checksum
from backend.services.storage_adapter import StorageAdapter
from backend.canonical.intake_service import IntakeService
from backend.canonical.matching_pipeline_service import CanonicalMatchingPipelineService
from backend.database import get_db
from backend.matching.matching_engine import MatchingRunRequest
from backend.models.matching import CandidatePair, CandidatePairEvidence, NormalizationPolicy, NormalizedFeature
from backend.services import run_ingestion
from main import app


def _migration_config(db_url: str) -> Config:
    repo_root = Path(__file__).resolve().parents[1]
    ini_candidates = [
        repo_root / "alembic.ini",
        repo_root / "backend" / "alembic.ini",
    ]
    ini_path = next((p for p in ini_candidates if p.exists()), None)

    cfg = Config(str(ini_path)) if ini_path else Config()
    if ini_path is None:
        cfg.config_file_name = None
    cfg.set_main_option("script_location", str(repo_root / "backend" / "alembic"))
    cfg.set_main_option("sqlalchemy.url", db_url)
    return cfg


@pytest.fixture
def migrated_session(tmp_path):
    db_file = tmp_path / "test_migration_0010.db"
    db_url = f"sqlite:///{db_file}"
    command.upgrade(_migration_config(db_url), "0011")

    engine = create_engine(db_url, connect_args={"check_same_thread": False})
    SessionLocal = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


def test_immutability_trigger_0010_and_source_record_versioning(migrated_session):
    db = migrated_session
    adapter = StorageAdapter(db=db)

    csv_v1 = (
        "source_key,source_system,entity_type,legal_name,tax_code,phone,email,address\n"
        "ACC-001,CRM_A,COMPANY,Acme Corp Ltd,0101234567,0901112222,alice@acme.com,123 Le Loi Q1 HCM\n"
    ).encode("utf-8")

    res_v1 = run_intake_pipeline(
        file_bytes=csv_v1,
        filename="accounts_v1.csv",
        dataset_type="ACCOUNT",
        batch_id="BATCH_TEST_01",
    )
    out_v1 = adapter.save_pipeline_result(
        res_v1,
        manifest={"is_complete": True, "expected_row_count": 1},
        require_manifest=True,
    )
    assert out_v1["status"] == "COMPLETED"
    assert out_v1["inserted"] == 1

    src_row = db.execute(
        select(SourceRecord).where(SourceRecord.source_key == "ACC-001")
    ).scalar_one()
    initial_payload = json.loads(json.dumps(src_row.record_payload))

    # 1. Immutability Trigger 0010: cập nhật trực tiếp record_payload trên source_records phải bị DB chặn
    with pytest.raises(IntegrityError):
        db.execute(
            text(
                "UPDATE source_records SET record_payload = :new_payload WHERE id = :rec_id"
            ),
            {
                "new_payload": json.dumps({"tampered": True}),
                "rec_id": str(src_row.id),
            },
        )
        db.commit()
    db.rollback()

    # 2. Nạp lại cùng source_key ACC-001 với dữ liệu mới -> append vào SourceRecordVersion, giữ nguyên SourceRecord gốc
    csv_v2 = (
        "source_key,source_system,entity_type,legal_name,tax_code,phone,email,address\n"
        "ACC-001,CRM_A,COMPANY,Acme Corporation Updated,0101234567,0909998888,alice.new@acme.com,456 Nguyen Hue Q1 HCM\n"
    ).encode("utf-8")

    res_v2 = run_intake_pipeline(
        file_bytes=csv_v2,
        filename="accounts_v2.csv",
        dataset_type="ACCOUNT",
        batch_id="BATCH_TEST_02",
    )
    out_v2 = adapter.save_pipeline_result(
        res_v2,
        manifest={"is_complete": True, "expected_row_count": 1},
        require_manifest=True,
    )
    assert out_v2["status"] == "COMPLETED"
    assert out_v2["updated"] == 1

    src_row_after = db.execute(
        select(SourceRecord).where(SourceRecord.id == src_row.id)
    ).scalar_one()
    assert src_row_after.record_payload == initial_payload

    versions = (
        db.execute(
            select(SourceRecordVersion)
            .where(SourceRecordVersion.source_record_id == src_row.id)
            .order_by(SourceRecordVersion.version_number.asc())
        )
        .scalars()
        .all()
    )
    assert len(versions) == 2
    assert versions[-1].version_number == 2
    assert versions[-1].is_current is True
    assert versions[-1].raw_payload["legal_name"] == "Acme Corporation Updated"
    assert versions[-1].raw_payload["_provenance"]["batch_code"] == out_v2["batch_code"]


def test_manifest_type_validation_and_failed_batch_reconciliation(migrated_session):
    db = migrated_session
    adapter = StorageAdapter(db=db)

    csv_bytes = (
        "source_key,source_system,entity_type,legal_name,tax_code,phone,email,address\n"
        "ACC-999,CRM_A,COMPANY,Beta Trading Co,0309876543,0912345678,bob@beta.com,789 Tran Hung Dao Q5 HCM\n"
    ).encode("utf-8")

    res = run_intake_pipeline(
        file_bytes=csv_bytes,
        filename="accounts_bad_manifest.csv",
        dataset_type="ACCOUNT",
        batch_id="BATCH_TEST_BAD",
    )

    # Manifest sai kiểu dữ liệu (is_complete là chuỗi "false", expected_row_count âm) -> từ chối batch
    out_bad = adapter.save_pipeline_result(
        res,
        manifest={"is_complete": "false", "expected_row_count": -5},
        require_manifest=True,
    )
    assert out_bad["status"] == "FAILED_INCOMPLETE_BATCH"
    assert out_bad["rejected"] == 1

    # Đối soát batch FAILED: tổng hàng khớp nhưng không có source_records -> provenance_intact phải là False
    recon = adapter.reconcile_batch_with_db(out_bad["batch_code"])
    assert recon["batch_status"] == "FAILED"
    assert recon["counts_balanced"] is True
    assert recon["provenance_intact"] is False


ACCOUNT_HEADER = "source_key,source_system,entity_type,legal_name,tax_code,phone,email,address"
CONTACT_HEADER = "source_key,source_system,entity_type,full_name,phone,email"
LEFT = "A1,CRM_A,COMPANY,Acme Ltd,0101234567,0901112222,acme@example.com,12 Road"
RIGHT = "A2,CRM_A,COMPANY,Acme Ltd,0101234567,0901112222,acme@example.com,12 Road"
BAD_TYPE = "Q1,CRM_A,CONTACT,Other,0101234568,0901222333,other@example.com,14 Road"
MISSING_KEY = ",CRM_A,COMPANY,Missing,0101234568,0901222333,other@example.com,14 Road"


def account_csv(*rows, newline="\n"):
    return (newline.join((ACCOUNT_HEADER, *rows)) + newline).encode()


def ingest(session, data, *, pool="ACCOUNT"):
    return IntakeService().ingest_csv_file(
        session, data, "CRM_A" if pool == "ACCOUNT" else "CRM_C",
        entity_type=pool, file_name="canonical.csv",
    )


def record_for(session, key):
    return session.scalars(select(SourceRecord).where(SourceRecord.source_key == key)).one()


def history(session, record):
    return session.scalars(
        select(SourceRecordVersion)
        .where(SourceRecordVersion.source_record_id == record.id)
        .order_by(SourceRecordVersion.version_number)
    ).all()


def test_canonical_keeps_raw_and_versions_on_migrated_database(migrated_session):
    session = migrated_session
    first = ingest(session, account_csv(LEFT))
    record = record_for(session, "A1")
    original = dict(record.record_payload)
    first_batch = record.import_batch_id
    assert history(session, record)[0].raw_payload == original

    same_batch = ingest(session, account_csv(LEFT))
    unchanged = ingest(session, account_csv(LEFT, newline="\r\n"))
    assert same_batch.batch_id == first.batch_id != unchanged.batch_id
    assert len(history(session, record)) == 1

    second = ingest(session, account_csv(LEFT.replace("Acme Ltd", "Acme Second")))
    third = ingest(session, account_csv(LEFT.replace("Acme Ltd", "Acme Third")))
    versions = history(session, record)
    assert record.record_payload == original
    assert record.import_batch_id == first_batch
    assert [v.version_number for v in versions] == [1, 2, 3]
    assert [v.is_current for v in versions] == [False, False, True]
    assert [v.raw_payload["legal_name"] for v in versions] == [
        original["legal_name"], "Acme Second", "Acme Third",
    ]
    assert [str(v.import_batch_id) for v in versions] == [first.batch_id, second.batch_id, third.batch_id]
    assert [v.effective_to for v in versions] == [versions[1].effective_from, versions[2].effective_from, None]
    assert all(row.source_record_id == str(record.id) for row in third.row_results)

    with pytest.raises(IntegrityError):
        session.execute(
            update(SourceRecord).where(SourceRecord.id == record.id)
            .values(record_payload={"illegal": "mutation"})
        )
    session.rollback()
    assert record_for(session, "A1").record_payload == original


@pytest.mark.parametrize("writer", ["canonical", "csv"])
def test_writer_rolls_back_version_transition_and_batch(migrated_session, writer):
    session = migrated_session
    write = ingest if writer == "canonical" else lambda db, data: store(StorageAdapter(db=db), data)
    write(session, account_csv(LEFT))
    batch_count = session.scalar(select(func.count()).select_from(ImportBatch))
    row_count = session.scalar(select(func.count()).select_from(BatchRowResult))

    def fail_after_flush(db):
        db.flush()
        raise RuntimeError("simulated failure after writing the new version")

    event.listen(session, "before_commit", fail_after_flush, once=True)
    with pytest.raises(RuntimeError, match="simulated failure"):
        write(session, account_csv(LEFT.replace("Acme Ltd", "Uncommitted")))
    assert not session.in_transaction()
    assert session.scalar(select(func.count()).select_from(ImportBatch)) == batch_count
    assert session.scalar(select(func.count()).select_from(BatchRowResult)) == row_count
    restored = history(session, record_for(session, "A1"))
    assert len(restored) == 1
    assert restored[0].is_current and restored[0].effective_to is None


def test_canonical_mixed_batch_replay_returns_persisted_row_errors(migrated_session):
    first = ingest(migrated_session, account_csv(LEFT, LEFT, MISSING_KEY))
    replay = ingest(migrated_session, account_csv(LEFT, LEFT, MISSING_KEY))
    assert first == replay
    assert [r.row_status for r in replay.row_results] == ["VALID", "QUARANTINED", "REJECTED"]
    assert [r.row_number for r in replay.row_results] == [1, 2, 3]
    assert replay.row_results[1].validation_errors and replay.row_results[2].validation_errors


def csv_pipeline(data):
    return run_intake_pipeline(
        file_bytes=data, filename="business.csv", dataset_type="ACCOUNT", batch_id="BUSINESS",
    )


def store(adapter, data, **kwargs):
    saved = adapter.save_pipeline_result(csv_pipeline(data), **kwargs)
    return saved, adapter.reconcile_batch_with_db(saved["batch_code"])


def write_column_fixture(session, data, writer):
    adapter = StorageAdapter(db=session)
    if writer == "canonical":
        saved = ingest(session, data)
        return saved, adapter.reconcile_batch_with_db(saved.batch_code)
    return store(adapter, data)


@pytest.mark.parametrize("writer", ["canonical", "csv"])
@pytest.mark.parametrize("newline", ["\n", "\r\n"], ids=["lf", "crlf"])
def test_overflow_quarantine_preserves_evidence_and_matching(migrated_session, writer, newline):
    session = migrated_session
    columns = ACCOUNT_HEADER.split(",")
    extra_key = RIGHT.replace("A2,", "EXTRA,")
    cases = [
        (LEFT, [" wrong data "]),
        (extra_key, ["value, with comma", "", "last"]),
        (",".join([""] * len(columns)), ["only extra"]),
        (extra_key, [""]),
    ]
    data = account_csv(
        LEFT + ", wrong data ",
        extra_key + ',"value, with comma",,last',
        "," * len(columns) + "only extra",
        extra_key + ",",
        LEFT, RIGHT,
        newline=newline,
    )
    saved, report = write_column_fixture(session, data, writer)
    assert (report["received"], report["accepted"], report["quarantined"], report["rejected"]) == (6, 2, 4, 0)
    assert report["counts_balanced"] and report["provenance_intact"]
    assert report["db_versions_count"] == 2
    batch = session.scalars(select(ImportBatch).where(ImportBatch.batch_code == report["batch_code"])).one()
    rows = session.scalars(select(BatchRowResult).where(
        BatchRowResult.import_batch_id == batch.id,
    ).order_by(BatchRowResult.row_number)).all()
    assert [row.row_status for row in rows] == ["QUARANTINED"] * 4 + ["VALID"] * 2
    for row, (named, extras) in zip(rows[:4], cases):
        evidence = {"named_fields": dict(zip(columns, named.split(","))), "extra_fields": extras}
        assert row.raw_row_data == evidence and row.raw_row_hash == payload_checksum(evidence)
        assert row.quarantine_reason == CSV_ROW_COLUMN_COUNT_MISMATCH and row.source_record_id is None
    assert all(row["source_record_version_id"] is None for row in report["row_provenance"][:4])
    if writer == "canonical":
        assert [row.raw_data for row in saved.row_results[:4]] == [row.raw_row_data for row in rows[:4]]
    else:
        quarantine = saved["quarantine_report"]
        assert quarantine["reasons_breakdown"] == {CSV_ROW_COLUMN_COUNT_MISMATCH: 4}
        assert [item["raw_payload"] for item in quarantine["items"]] == [row.raw_row_data for row in rows[:4]]

    records = CanonicalMatchingPipelineService()._fetch_records_for_systems(session, ["CRM_A"], "ACCOUNT")
    assert {record.source_key for record in records} == {"A1", "A2"}
    service = CanonicalMatchingPipelineService()
    matching = service.engine.execute_matching_run(
        MatchingRunRequest(run_code="B2-QUARANTINE-MATCHING", entity_pool="ACCOUNT"),
        records=records, session=session,
    )
    assert matching.status == "COMPLETED"
    pair = session.scalars(select(CandidatePair)).one()
    assert {pair.left_source_record_id, pair.right_source_record_id} == {rows[4].source_record_id, rows[5].source_record_id}
    assert session.scalar(select(func.count()).select_from(SourceRecord)) == 2

    replay, replay_report = write_column_fixture(session, data, writer)
    assert replay_report == report
    assert session.scalar(select(func.count()).select_from(SourceRecordVersion)) == 2
    if writer == "canonical":
        assert replay == saved
    else:
        assert replay["status"] == "SKIPPED_IDEMPOTENT"


@pytest.mark.parametrize("writer", ["canonical", "csv"])
def test_all_overflow_rows_are_received_and_preserve_existing_raw(migrated_session, writer):
    session = migrated_session
    write_column_fixture(session, account_csv(LEFT), writer)
    original = dict(record_for(session, "A1").record_payload)
    v1, = history(session, record_for(session, "A1"))
    before = v1.id, v1.checksum

    data = account_csv(LEFT.replace("Acme Ltd", "Must not update") + ",", "," * 8 + "only extra")
    _, report = write_column_fixture(session, data, writer)
    assert report["counts_balanced"] and not report["provenance_intact"]
    assert (report["received"], report["accepted"], report["quarantined"], report["rejected"]) == (2, 0, 2, 0)
    assert report["db_versions_count"] == report["db_source_records_count"] == 0
    record = record_for(session, "A1")
    v1, = history(session, record)
    assert record.record_payload == original and (v1.id, v1.checksum) == before
    assert v1.is_current


@pytest.mark.parametrize("manifest", [
    {"is_complete": True, "expected_row_count": 1},
    {"is_complete": False, "expected_row_count": 2},
], ids=["wrong-received", "incomplete-snapshot"])
def test_overflow_is_in_manifest_counts_and_evidence_survives_retry(migrated_session, manifest):
    session = migrated_session
    adapter = StorageAdapter(db=session)
    data = account_csv(LEFT, "," * 8 + "extra")
    saved, failed = store(adapter, data, manifest=manifest, require_manifest=True)
    assert saved["status"] == "FAILED_INCOMPLETE_BATCH"
    assert (failed["received"], failed["accepted"], failed["quarantined"], failed["rejected"]) == (2, 0, 0, 2)
    assert failed["counts_balanced"] and failed["db_versions_count"] == 0
    row = session.scalars(select(BatchRowResult).where(BatchRowResult.row_number == 3)).one()
    evidence = row.raw_row_data
    assert evidence["extra_fields"] == ["extra"]
    assert row.validation_errors == {"errors": [CSV_ROW_COLUMN_COUNT_MISMATCH]}

    saved, completed = store(adapter, data, manifest={"is_complete": True, "expected_row_count": 2},
                             require_manifest=True)
    assert saved["batch_code"] == failed["batch_code"]
    assert (completed["received"], completed["accepted"], completed["quarantined"], completed["rejected"]) == (2, 1, 1, 0)
    assert completed["counts_balanced"] and completed["provenance_intact"]
    row = session.scalars(select(BatchRowResult).where(BatchRowResult.row_status == "QUARANTINED")).one()
    assert row.quarantine_reason == CSV_ROW_COLUMN_COUNT_MISMATCH and row.raw_row_data == evidence


@pytest.mark.parametrize("writer", ["canonical", "csv"])
def test_overflow_evidence_rolls_back_with_batch(migrated_session, writer):
    session = migrated_session
    write_column_fixture(session, account_csv(LEFT), writer)
    batch_count = session.scalar(select(func.count()).select_from(ImportBatch))
    row_count = session.scalar(select(func.count()).select_from(BatchRowResult))

    def fail_after_flush(db):
        db.flush()
        evidence = db.scalars(select(BatchRowResult).where(BatchRowResult.row_status == "QUARANTINED")).one()
        assert evidence.raw_row_data["extra_fields"] == ["rollback"]
        raise RuntimeError("abort batch after flush")

    event.listen(session, "before_commit", fail_after_flush, once=True)
    data = account_csv(LEFT.replace("Acme Ltd", "Uncommitted"), RIGHT + ",rollback")
    with pytest.raises(RuntimeError, match="abort batch after flush"):
        write_column_fixture(session, data, writer)
    assert not session.in_transaction()
    assert session.scalar(select(func.count()).select_from(ImportBatch)) == batch_count
    assert session.scalar(select(func.count()).select_from(BatchRowResult)) == row_count
    original, = history(session, record_for(session, "A1"))
    assert original.is_current and original.effective_to is None


def test_csv_column_validation_keeps_existing_header_and_key_rules():
    with pytest.raises(ValueError):
        csv_pipeline(account_csv(LEFT).replace(b"source_key,", b" source_key ,", 1))
    repeated_header = account_csv(LEFT).replace(b"email,address\n", b"email,address,legal_name\n", 1)
    repeated_header = repeated_header.rstrip(b"\n") + b",Second Name\n"
    assert csv_pipeline(repeated_header)["valid_records"][0]["raw_payload"]["legal_name"] == "Second Name"
    assert csv_pipeline(account_csv(MISSING_KEY))["quarantine_records"][0]["reason"] == "MISSING_REQUIRED_KEY"


@pytest.mark.parametrize("trailing", [1, 3], ids=["address", "phone-email-address"])
def test_csv_short_row_keeps_raw_null_for_omitted_optional_values(trailing):
    parsed = csv_pipeline(account_csv(LEFT.rsplit(",", trailing)[0]))
    valid, = parsed["valid_records"]
    assert valid["raw_payload"]["address"] is None
    assert parsed["stats"]["quarantine_count"] == 0
    if trailing == 3:
        assert valid["raw_payload"]["phone"] is None and valid["raw_payload"]["email"] is None
        features = parsed["normalized_records"][0]
        assert features["norm_phone"] == features["norm_email"] == ""


def test_csv_row_provenance_uses_observed_version_after_later_changes(migrated_session):
    session = migrated_session
    adapter = StorageAdapter(db=session)
    _, first = store(adapter, account_csv(LEFT))
    _, unchanged = store(adapter, account_csv(LEFT, newline="\r\n"))
    _, changed = store(adapter, account_csv(LEFT.replace("Acme Ltd", "Acme Second")))
    data = account_csv(LEFT.replace("Acme Ltd", "Acme Third"), RIGHT, BAD_TYPE, MISSING_KEY)
    saved, mixed = store(adapter, data)
    replay, replay_report = store(adapter, data)

    assert replay["status"] == "SKIPPED_IDEMPOTENT"
    assert replay_report == mixed
    assert all(report["counts_balanced"] and report["provenance_intact"]
               for report in (first, unchanged, changed, mixed))
    assert unchanged["db_versions_count"] == 0
    assert (mixed["received"], mixed["accepted"], mixed["quarantined"], mixed["rejected"]) == (4, 2, 2, 0)
    assert [row["row_status"] for row in mixed["row_provenance"]] == [
        "VALID", "VALID", "QUARANTINED", "QUARANTINED",
    ]
    assert saved["updated"] == saved["inserted"] == 1
    versions = history(session, record_for(session, "A1"))
    assert len(versions) == 3
    assert [v.is_current for v in versions] == [False, False, True]
    assert [v.raw_payload["_normalized"]["norm_name_exact"] for v in versions] == [
        "acme ltd", "acme second", "acme third",
    ]
    assert [v.effective_to for v in versions] == [versions[1].effective_from, versions[2].effective_from, None]
    reread = adapter.reconcile_batch_with_db(unchanged["batch_code"])["row_provenance"][0]
    assert reread["source_record_version_id"] == str(versions[0].id)
    assert reread["version_batch_id"] == str(versions[0].import_batch_id)
    assert reread == unchanged["row_provenance"][0]


@pytest.mark.parametrize("manifest", [
    {"is_complete": "false", "expected_row_count": 1},
    {"is_complete": False, "expected_row_count": 1},
    {"is_complete": True, "expected_row_count": 2},
])
def test_failed_manifest_rows_and_successful_retry(migrated_session, manifest):
    adapter = StorageAdapter(db=migrated_session)
    saved, rejected = store(
        adapter, account_csv(LEFT), manifest=manifest, require_manifest=True,
    )
    assert saved["status"] == "FAILED_INCOMPLETE_BATCH"
    assert rejected["batch_status"] == "FAILED"
    assert rejected["counts_balanced"] and not rejected["provenance_intact"]
    assert (rejected["accepted"], rejected["quarantined"], rejected["rejected"]) == (0, 0, 1)
    assert rejected["row_provenance"][0]["source_record_version_id"] is None

    # The alternative Canonical endpoint must not report a failed batch as a replay success.
    with pytest.raises(ValueError, match="has not completed"):
        ingest(migrated_session, account_csv(LEFT))
    assert adapter.reconcile_batch_with_db(saved["batch_code"]) == rejected

    _, recovered = store(
        adapter, account_csv(LEFT),
        manifest={"is_complete": True, "expected_row_count": 1}, require_manifest=True,
    )
    assert recovered["batch_code"] == rejected["batch_code"]
    assert recovered["batch_status"] == "COMPLETED"
    assert recovered["counts_balanced"] and recovered["provenance_intact"]
    assert len(recovered["row_provenance"]) == 1
    assert recovered["row_provenance"][0]["row_status"] == "VALID"


def test_reconciliation_does_not_invent_version_for_unproven_row(migrated_session):
    session = migrated_session
    adapter = StorageAdapter(db=session)
    saved, report = store(adapter, account_csv(LEFT))
    assert report["provenance_intact"]
    row = session.scalars(
        select(BatchRowResult).where(BatchRowResult.source_key == "A1")
    ).one()
    row.created_at -= timedelta(days=1)
    session.commit()
    report = adapter.reconcile_batch_with_db(saved["batch_code"])
    assert report["counts_balanced"]
    assert not report["provenance_intact"]
    assert report["missing_provenance_keys"] == ["A1"]
    assert report["row_provenance"][0]["source_record_version_id"] is None


def test_ingestion_cli_reports_persisted_outcome_and_historical_version(
    migrated_session, tmp_path, monkeypatch, capsys,
):
    session = migrated_session
    work = tmp_path / "data" / "sample_csv"
    work.mkdir(parents=True)
    input_path = work / "accounts_source_a.csv"
    input_path.write_bytes(account_csv(LEFT))
    manifest_path = input_path.with_suffix(".manifest.json")
    manifest_path.write_text('{"is_complete": false, "expected_row_count": 1}', encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(run_ingestion, "engine", session.get_bind())
    monkeypatch.setattr(run_ingestion, "SessionLocal", sessionmaker(bind=session.get_bind()))

    run_ingestion.run_full_ingestion()
    failure = capsys.readouterr().out
    assert "Status=FAILED Operation=FAILED_INCOMPLETE_BATCH" in failure
    assert "Received=1 | Accepted=0 | Quarantined=0 | Rejected=1" in failure

    manifest_path.write_text('{"is_complete": true, "expected_row_count": 1}', encoding="utf-8")
    run_ingestion.run_full_ingestion()
    success = capsys.readouterr().out
    assert "Status=COMPLETED Operation=COMPLETED" in success
    assert "Received=1 | Accepted=1 | Quarantined=0 | Rejected=0" in success
    v1 = history(session, record_for(session, "A1"))[0]

    input_path.write_bytes(account_csv(LEFT.replace("Acme Ltd", "Acme Updated")))
    run_ingestion.run_full_ingestion()
    update_output = capsys.readouterr().out
    v2 = history(session, record_for(session, "A1"))[-1]
    assert v2.id != v1.id
    assert f"Version={v2.id}" in update_output

    input_path.write_bytes(account_csv(LEFT))
    run_ingestion.run_full_ingestion()
    replay = capsys.readouterr().out
    assert "Operation=SKIPPED_IDEMPOTENT" in replay
    assert f"Version={v1.id}" in replay and f"Version={v2.id}" not in replay


@pytest.mark.parametrize(
    ("pool", "base", "changed", "old_value", "new_value"),
    [
        ("ACCOUNT", account_csv(LEFT, RIGHT),
         account_csv(LEFT, RIGHT).replace(b"0101234567", b"0101234568"),
         "0101234567", "0101234568"),
        ("CONTACT",
         (CONTACT_HEADER + "\nC1,CRM_C,CONTACT,Test Person,0901112222,c@example.com\n"
          "C2,CRM_C,CONTACT,Test Person,0901112222,c@example.com\n").encode(),
         (CONTACT_HEADER + "\nC1,CRM_C,CONTACT,Test Person,0903334444,c@example.com\n"
          "C2,CRM_C,CONTACT,Test Person,0903334444,c@example.com\n").encode(),
         "0901112222", "0903334444"),
    ],
)
def test_matching_versions_and_persisted_evidence(
    migrated_session, pool, base, changed, old_value, new_value,
):
    session = migrated_session
    service = CanonicalMatchingPipelineService()
    previous = None
    for version_no, (data, expected) in enumerate(((base, old_value), (changed, new_value)), 1):
        ingest(session, data, pool=pool)
        source = "CRM_A" if pool == "ACCOUNT" else "CRM_C"
        inputs = service._fetch_records_for_systems(session, [source], pool)
        assert len(inputs) == 2 and {r.version_number for r in inputs} == {version_no}
        field = "tax_code" if pool == "ACCOUNT" else "phone"
        assert all(record.raw_payload[field] == expected for record in inputs)
        result = service.engine.execute_matching_run(
            MatchingRunRequest(run_code=f"BUSINESS-{pool}-{version_no}", entity_pool=pool),
            records=inputs, session=session,
        )
        assert result.status == "COMPLETED"
        pair = session.scalars(select(CandidatePair).where(
            CandidatePair.matching_run_id == UUID(result.matching_run_id)
        )).one()
        evidence = session.scalars(select(CandidatePairEvidence).where(
            CandidatePairEvidence.candidate_pair_id == pair.id,
        )).all()
        assert evidence
        by_id = {record.source_record_id: record.version_id for record in inputs}
        for item in evidence:
            assert by_id[str(pair.left_source_record_id)] in item.provenance
            assert by_id[str(pair.right_source_record_id)] in item.provenance
        assert any(item.left_normalized_value == expected and item.right_normalized_value == expected
                   for item in evidence)
        if previous is None:
            previous = [(row.id, row.provenance) for row in evidence]
    for evidence_id, provenance in previous:
        assert session.get(CandidatePairEvidence, evidence_id).provenance == provenance


def test_source_records_get_preserves_kan52_original_and_versioned_detail(migrated_session):
    session = migrated_session
    ingest(session, account_csv(LEFT, RIGHT))
    ingest(session, account_csv(LEFT.replace("Acme Ltd", "Acme Second")))
    ingest(session, account_csv(LEFT.replace("Acme Ltd", "Acme Third")))
    ingest(session, (CONTACT_HEADER + "\nC1,CRM_C,CONTACT,Test Person,0903334444,c@example.com\n").encode(), pool="CONTACT")
    record = record_for(session, "A1")
    other = record_for(session, "A2")
    versions = history(session, record)
    policy = NormalizationPolicy(policy_name="Business fixture", version_number=1, config_payload={})
    session.add(policy)
    session.flush()
    for version, value in ((versions[0], "OLD"), (versions[-1], "CURRENT")):
        session.add(NormalizedFeature(
            source_record_version_id=version.id, policy_id=policy.id,
            feature_name="legal_name", normalized_value=value,
        ))
    session.add(SourceRecord(
        source_system_id=other.source_system_id, entity_type="ACCOUNT", source_key="NO_VERSION",
        import_batch_id=other.import_batch_id, record_payload={"legal_name": "Legacy"},
    ))
    session.commit()
    record_id, original_batch, latest_id = str(record.id), str(record.import_batch_id), str(versions[-1].id)
    legacy_id = str(record_for(session, "NO_VERSION").id)
    matcher = CanonicalMatchingPipelineService()
    match = matcher.engine.execute_matching_run(
        MatchingRunRequest(run_code="BUSINESS-API", entity_pool="ACCOUNT"),
        records=matcher._fetch_records_for_systems(session, ["CRM_A"], "ACCOUNT"),
        session=session,
    )
    assert match.status == "COMPLETED"

    app.dependency_overrides[get_db] = lambda: session
    try:
        with TestClient(app) as client:
            pages = [client.get(f"/api/v1/source-records?entity_type=ACCOUNT&limit=1&offset={offset}")
                     for offset in range(3)]
            assert all(response.status_code == 200 for response in pages)
            pages = [response.json() for response in pages]
            assert all(page["total"] == 3 and page["limit"] == 1 for page in pages)
            assert [page["offset"] for page in pages] == [0, 1, 2]
            assert len({page["records"][0]["id"] for page in pages}) == 3
            original = next(page["records"][0] for page in pages if page["records"][0]["id"] == record_id)
            assert original["source_key"] == "A1" and original["import_batch_id"] == original_batch
            assert original["record_payload"]["legal_name"] == "Acme Ltd"
            detail = client.get(f"/api/v1/source-records/{record_id}")
            assert detail.status_code == 200
            detail = detail.json()
            assert detail["record"] == original
            assert detail["source_system"]["source_code"] == "CRM_A"
            assert detail["version"]["id"] == latest_id and detail["version"]["version_number"] == 3
            assert detail["version"]["is_current"] is True
            assert detail["version"]["raw_payload"]["legal_name"] == "Acme Third"
            assert [field["normalized_value"] for field in detail["normalized_fields"]] == ["CURRENT"]
            legacy = client.get(f"/api/v1/source-records/{legacy_id}").json()
            assert legacy["version"] is None and legacy["normalized_fields"] == []
            contacts = client.get("/api/v1/source-records?entity_type=CONTACT").json()
            assert contacts["total"] == 1 and contacts["records"][0]["source_key"] == "C1"
            candidates = client.get("/api/candidates").json()
            assert candidates["data_source"] == "DATABASE" and candidates["total_candidates"] == 1
            pair = candidates["candidates"][0]
            record_ids = {page["records"][0]["id"] for page in pages}
            assert {pair["left_source_record_id"], pair["right_source_record_id"]} <= record_ids
            assert record_id in {pair["left_source_record_id"], pair["right_source_record_id"]}
            assert any(latest_id in item["provenance"] for item in pair["evidence"])
    finally:
        app.dependency_overrides.pop(get_db, None)


@pytest.mark.parametrize("conflict", ["source_system", "batch_code", "source_key", "row_anchor", "anchor_hash"])
def test_reconciliation_rejects_conflicting_origin_metadata(migrated_session, conflict):
    session = migrated_session
    adapter = StorageAdapter(db=session)
    saved, report = store(adapter, account_csv(LEFT))
    assert report["provenance_intact"]
    version = history(session, record_for(session, "A1"))[0]
    # Corrupt only the isolated version fixture, leaving the raw record immutable.
    if conflict == "anchor_hash":
        version.row_anchor_hash = "f" * 64
    else:
        version.raw_payload = {
            **version.raw_payload,
            "_provenance": {**version.raw_payload["_provenance"], conflict: "conflicting-origin"},
        }
    session.flush()
    result = adapter.reconcile_batch_with_db(saved["batch_code"])
    assert result["counts_balanced"]
    assert not result["provenance_intact"]
    assert result["row_provenance"][0]["source_record_version_id"] is None
    assert result["missing_provenance_keys"] == ["A1"]
    session.rollback()


@pytest.mark.parametrize("historical_row", ["origin", "reuse"])
def test_reconciliation_does_not_rebind_repeated_hash_at_a_later_boundary(
    migrated_session, historical_row,
):
    session = migrated_session
    adapter = StorageAdapter(db=session)
    first, _ = store(adapter, account_csv(LEFT))
    reuse, reused_report = store(adapter, b"\xef\xbb\xbf" + account_csv(LEFT))
    store(adapter, account_csv(LEFT.replace("Acme Ltd", "Acme Second")))
    third, third_report = store(adapter, account_csv(LEFT, newline="\r\n"))
    v1, v2, v3 = history(session, record_for(session, "A1"))
    assert v1.checksum == v3.checksum != v2.checksum
    assert reused_report["row_provenance"][0]["source_record_version_id"] == str(v1.id)
    assert third_report["row_provenance"][0]["source_record_version_id"] == str(v3.id)

    historical = first if historical_row == "origin" else reuse
    batch = session.scalars(
        select(ImportBatch).where(ImportBatch.batch_code == historical["batch_code"])
    ).one()
    row = session.scalars(select(BatchRowResult).where(BatchRowResult.import_batch_id == batch.id)).one()
    row.created_at = v3.effective_from
    session.flush()
    report = adapter.reconcile_batch_with_db(batch.batch_code)
    assert report["counts_balanced"] and not report["provenance_intact"]
    assert report["row_provenance"][0]["source_record_version_id"] is None
    assert adapter.reconcile_batch_with_db(third["batch_code"])["provenance_intact"]
    session.rollback()


def test_reconciliation_rejects_overlapping_observation_windows(migrated_session):
    session = migrated_session
    adapter = StorageAdapter(db=session)
    first, _ = store(adapter, account_csv(LEFT))
    store(adapter, account_csv(LEFT.replace("Acme Ltd", "Acme Second")))
    store(adapter, account_csv(LEFT, newline="\r\n"))
    v1, _, v3 = history(session, record_for(session, "A1"))
    v3.effective_from = v1.effective_from
    session.flush()
    report = adapter.reconcile_batch_with_db(first["batch_code"])
    assert not report["provenance_intact"]
    assert report["row_provenance"][0]["source_record_version_id"] is None
    session.rollback()


def test_reconciliation_verifies_canonical_origin_and_cross_writer_reuse(migrated_session):
    session = migrated_session
    adapter = StorageAdapter(db=session)
    original = ingest(session, account_csv(LEFT))
    v1, = history(session, record_for(session, "A1"))
    _, reused = store(adapter, account_csv(LEFT, newline="\r\n"))
    assert reused["db_versions_count"] == 0
    assert reused["provenance_intact"]
    assert reused["row_provenance"][0]["version_batch_id"] == original.batch_id
    assert reused["row_provenance"][0]["source_record_version_id"] == str(v1.id)


def test_reconciliation_rejects_raw_source_conflicting_with_canonical_batch(migrated_session):
    session = migrated_session
    saved = ingest(session, account_csv(LEFT.replace("CRM_A", "CRM_B")))
    report = StorageAdapter(db=session).reconcile_batch_with_db(saved.batch_code)
    assert report["counts_balanced"]
    assert not report["provenance_intact"]
    assert report["row_provenance"][0]["source_record_version_id"] is None


@pytest.mark.parametrize("normalization_policy", [
    "1.0",
    "123456",
    "1234567",
    "normalization-policy-2026-12-04-review",
])
def test_evidence_provenance_preserves_normalization_policy(migrated_session, normalization_policy):
    from uuid import uuid4
    from backend.matching.evidence_builder import EvidenceBuilder
    from backend.matching.similarity_scorer import SimilarityScorer

    ingest(migrated_session, account_csv(LEFT, RIGHT))
    service = CanonicalMatchingPipelineService()
    left, right = service._fetch_records_for_systems(migrated_session, ["CRM_A"], "ACCOUNT")
    scoring = SimilarityScorer().score_candidate_pair(left, right)
    evidence = EvidenceBuilder(normalization_policy_version=normalization_policy).build_evidence(
        uuid4(), left, right, scoring,
    ).evidence_items[0]
    assert evidence.provenance == f"left={left.version_id}:right={right.version_id}:norm_ver={normalization_policy}"
    assert evidence.policy_version == "1.0-EXPERIMENTAL"


def test_evidence_provenance_omits_missing_version_and_policy(migrated_session):
    from uuid import uuid4
    from backend.matching.evidence_builder import EvidenceBuilder
    from backend.matching.similarity_scorer import SimilarityScorer

    ingest(migrated_session, account_csv(LEFT, RIGHT))
    service = CanonicalMatchingPipelineService()
    left, right = service._fetch_records_for_systems(migrated_session, ["CRM_A"], "ACCOUNT")
    left = left.model_copy(update={"version_id": None})
    scoring = SimilarityScorer().score_candidate_pair(left, right)
    evidence = EvidenceBuilder(normalization_policy_version="").build_evidence(uuid4(), left, right, scoring)
    assert {item.provenance for item in evidence.evidence_items} == {f"right={right.version_id}"}


@pytest.mark.parametrize("first_writer", ["csv", "canonical"])
@pytest.mark.parametrize("padded", [False, True])
def test_cross_writer_whitespace_checksum(migrated_session, first_writer, padded):
    session = migrated_session
    adapter = StorageAdapter(db=session)
    raw = LEFT.replace("Acme Ltd", " Acme Ltd ") if padded else LEFT
    if first_writer == "csv":
        _, first = store(adapter, account_csv(raw))
        second_batch = ingest(session, account_csv(raw, newline="\r\n"))
        second = adapter.reconcile_batch_with_db(second_batch.batch_code)
    else:
        first_batch = ingest(session, account_csv(raw))
        first = adapter.reconcile_batch_with_db(first_batch.batch_code)
        _, second = store(adapter, account_csv(raw, newline="\r\n"))

    record = record_for(session, "A1")
    original, = history(session, record)
    expected_original = " Acme Ltd " if padded else "Acme Ltd"
    assert record.record_payload["legal_name"] == expected_original
    assert original.raw_payload["legal_name"] == expected_original
    assert original.is_current and original.effective_to is None
    assert first["counts_balanced"] and first["provenance_intact"]
    assert second["counts_balanced"] and second["provenance_intact"]
    assert second["db_versions_count"] == 0
    assert second["row_provenance"][0]["source_record_version_id"] == str(original.id)
    inputs = CanonicalMatchingPipelineService()._fetch_records_for_systems(session, ["CRM_A"], "ACCOUNT")
    assert len(inputs) == 1
    assert (inputs[0].normalized_name, inputs[0].tax_code, inputs[0].email_clean) == (
        "ACME LTD", "0101234567", "acme@example.com",
    )


def test_policy_persistence_and_candidate_api(migrated_session):
    session = migrated_session
    ingest(session, account_csv(LEFT, RIGHT))
    service = CanonicalMatchingPipelineService()
    records = service._fetch_records_for_systems(session, ["CRM_A"], "ACCOUNT")
    versions = {record.version_id for record in records}
    expected = {}
    policies = (None, "123456", "1234567", "normalization-policy-2026-12-04-review")
    for number, policy in enumerate(policies, 1):
        options = {} if policy is None else {"normalization_policy_version": policy}
        result = service.engine.execute_matching_run(
            MatchingRunRequest(run_code=f"POLICY-BASELINE-{number}", entity_pool="ACCOUNT", **options),
            records=records, session=session,
        )
        assert result.status == "COMPLETED"
        pair = session.scalars(select(CandidatePair).where(
            CandidatePair.matching_run_id == UUID(result.matching_run_id),
        )).one()
        evidence = session.scalars(select(CandidatePairEvidence).where(
            CandidatePairEvidence.candidate_pair_id == pair.id,
        )).all()
        assert evidence
        for item in evidence:
            assert all(version in item.provenance for version in versions)
            assert item.provenance.partition(":norm_ver=")[2] == (policy or "1.0")
            assert item.policy_version == "1.0-EXPERIMENTAL"
        expected[result.matching_run_id] = {
            str(item.id): (item.provenance, item.policy_version) for item in evidence
        }

    app.dependency_overrides[get_db] = lambda: session
    try:
        with TestClient(app) as client:
            for run_id, baseline in expected.items():
                response = client.get("/api/candidates", params={"matching_run_id": run_id})
                assert response.status_code == 200
                pair, = response.json()["candidates"]
                items = pair["evidence"] + pair["conflicts"]
                assert {item["id"]: (item["provenance"], item["policy_version"])
                        for item in items} == baseline
    finally:
        app.dependency_overrides.pop(get_db, None)


def test_cross_writer_replay_after_legacy_trim(migrated_session, monkeypatch):
    from backend.canonical import intake_service
    from backend.services.intake_processor import canonical_csv_validation_view, csv_row_payload

    session = migrated_session
    adapter = StorageAdapter(db=session)
    padded = LEFT.replace("Acme Ltd", " Acme Ltd ")
    # Produce the exact persisted row and hash used by Canonical before F4.
    with monkeypatch.context() as legacy_writer:
        legacy_writer.setattr(intake_service, "csv_row_payload",
                              lambda row: canonical_csv_validation_view(csv_row_payload(row)))
        legacy = ingest(session, account_csv(padded))
    csv_data = account_csv(padded, newline="\r\n")
    original = record_for(session, "A1")
    v1, = history(session, original)
    original_payload, original_checksum = dict(original.record_payload), v1.checksum
    _, report = store(adapter, csv_data)
    replay, replay_report = store(adapter, csv_data)
    assert replay["status"] == "SKIPPED_IDEMPOTENT" and replay_report == report
    assert report["counts_balanced"] and report["provenance_intact"]
    assert ingest(session, account_csv(padded)).batch_id == legacy.batch_id

    updated = account_csv(LEFT.replace("Acme Ltd", "Acme Renamed"))
    _, changed = store(adapter, updated)
    assert changed["provenance_intact"]
    versions = history(session, original)
    assert [v.version_number for v in versions] == [1, 2, 3]
    assert [v.is_current for v in versions] == [False, False, True]
    assert [v.effective_to for v in versions] == [versions[1].effective_from, versions[2].effective_from, None]
    assert [v.raw_payload["legal_name"] for v in versions] == ["Acme Ltd", " Acme Ltd ", "Acme Renamed"]
    assert original.record_payload == original_payload and versions[0].checksum == original_checksum
    assert report["row_provenance"][0]["source_record_version_id"] == str(versions[1].id)
    assert changed["row_provenance"][0]["source_record_version_id"] == str(versions[-1].id)


def test_canonical_raw_payload_keeps_padded_headers_and_stable_key_fallback(migrated_session):
    data = b" source_key , id , source_system , legal_name \n , A1 , CRM_A , Acme Ltd \n"
    session = migrated_session
    batch = ingest(session, data)
    record = record_for(session, "A1")
    original, = history(session, record)
    expected = {" source_key ": " ", " id ": " A1 ", " source_system ": " CRM_A ", " legal_name ": " Acme Ltd "}
    assert batch.row_results[0].raw_data == record.record_payload == original.raw_payload == expected
    report = StorageAdapter(db=session).reconcile_batch_with_db(batch.batch_code)
    assert report["counts_balanced"] and report["provenance_intact"]
    inputs = CanonicalMatchingPipelineService()._fetch_records_for_systems(session, ["CRM_A"], "ACCOUNT")
    assert len(inputs) == 1 and inputs[0].primary_name == "Acme Ltd"


def test_migration_0011_preserves_evidence_and_guards_downgrade(tmp_path):
    url = f"sqlite:///{tmp_path / 'evidence_history.db'}"
    config = _migration_config(url)
    command.upgrade(config, "0010")
    engine = create_engine(url)
    table = CandidatePairEvidence.__tablename__

    def schema():
        inspector = inspect(engine)
        with engine.connect() as connection:
            triggers = connection.exec_driver_sql(
                "SELECT name, sql FROM sqlite_master WHERE type = 'trigger' ORDER BY name",
            ).all()
        fields = {column["name"]: column for column in inspector.get_columns(table)}
        return fields["provenance"], (
            inspector.get_foreign_keys(table), inspector.get_check_constraints(table),
            inspector.get_indexes(table), triggers,
        )

    try:
        with sessionmaker(bind=engine, autoflush=False)() as session:
            ingest(session, account_csv(LEFT, RIGHT))
            service = CanonicalMatchingPipelineService()
            result = service.engine.execute_matching_run(
                MatchingRunRequest(run_code="MIGRATION-EVIDENCE", entity_pool="ACCOUNT"),
                records=service._fetch_records_for_systems(session, ["CRM_A"], "ACCOUNT"),
                session=session,
            )
            assert result.status == "COMPLETED"
            rows = session.scalars(select(CandidatePairEvidence)).all()
            assert len(rows) > 1
            rows[0].is_legacy_evidence = True
            rows[0].provenance = "LEGACY_MIGRATION"
            rows[0].policy_version = None
            session.flush()
            before = {row.id: (row.provenance, row.policy_version, row.is_legacy_evidence) for row in rows}
            session.commit()

        type_before, schema_before = schema()
        assert isinstance(type_before["type"], String) and type_before["type"].length == 100
        fk, checks, indexes, triggers = schema_before
        assert fk and checks and indexes and triggers
        command.upgrade(config, "0011")
        column, schema_after = schema()
        assert isinstance(column["type"], Text)
        assert column["nullable"] == type_before["nullable"] and column["default"] == type_before["default"]
        assert schema_after == schema_before
        with sessionmaker(bind=engine)() as session:
            assert {row.id: (row.provenance, row.policy_version, row.is_legacy_evidence)
                    for row in session.scalars(select(CandidatePairEvidence))} == before

        command.downgrade(config, "0010")
        assert schema()[0]["type"].length == 100 and schema()[1] == schema_before
        command.upgrade(config, "0011")
        with engine.begin() as connection:
            connection.execute(update(CandidatePairEvidence).values(provenance="p" * 101))
        with pytest.raises(RuntimeError, match="provenance exceeds 100"):
            command.downgrade(config, "0010")
        with engine.connect() as connection:
            assert connection.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one() == "0011"
            assert set(connection.scalars(select(CandidatePairEvidence.provenance))) == {"p" * 101}
    finally:
        engine.dispose()
