import json
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from backend.models import ImportBatch, SourceRecord, SourceRecordVersion
from backend.services.intake_processor import run_intake_pipeline
from backend.services.storage_adapter import StorageAdapter


def _apply_alembic_0010(db_url: str) -> None:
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
    command.upgrade(cfg, "0010")


@pytest.fixture
def migrated_session(tmp_path):
    db_file = tmp_path / "test_migration_0010.db"
    db_url = f"sqlite:///{db_file}"
    _apply_alembic_0010(db_url)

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