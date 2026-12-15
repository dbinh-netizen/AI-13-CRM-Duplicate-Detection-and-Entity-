"""Intake Regression Tests & Source Evidence Validation for KAN-66 / KAN-76."""
from __future__ import annotations

import json
from pathlib import Path
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.models import Base, SourceRecord, SourceRecordVersion
from backend.services.intake_processor import run_intake_pipeline
from backend.services.run_ingestion import _load_external_manifest
from backend.services.storage_adapter import StorageAdapter

VAL_DIR = Path("data/fixtures/w06_csv_validation")
EVIDENCE_DIR = Path("data/fixtures/w06_source_evidence")
REPORT_PATH = Path("docs/test_plans/KAN-66_Data_Reconciliation_Report.md")


def test_blk01_1_missing_required_columns_raises():
    csv_bytes = (VAL_DIR / "blk01_1_missing_columns.csv").read_bytes()
    with pytest.raises(ValueError, match="sai cấu trúc schema"):
        run_intake_pipeline(csv_bytes, "blk01_1_missing_columns.csv", "ACCOUNT", "BATCH_T1")


def test_blk01_2_unparseable_and_invalid_rows_quarantined():
    csv_bytes = (VAL_DIR / "blk01_2_unparseable_rows.csv").read_bytes()
    res = run_intake_pipeline(csv_bytes, "blk01_2_unparseable_rows.csv", "ACCOUNT", "BATCH_T2")

    assert res["stats"]["total_received"] == 3
    assert res["stats"]["valid_count"] == 1
    assert res["stats"]["quarantine_count"] == 2
    reasons = res["stats"]["quarantine_reasons"]
    assert reasons["INVALID_ENTITY_TYPE"] == 1
    assert reasons["MISSING_REQUIRED_KEY"] == 1


def test_blk01_3_conflicting_and_exact_duplicate_keys():
    csv_bytes = (VAL_DIR / "blk01_3_conflicting_keys.csv").read_bytes()
    res = run_intake_pipeline(csv_bytes, "blk01_3_conflicting_keys.csv", "ACCOUNT", "BATCH_T3")

    assert res["stats"]["total_received"] == 4
    assert res["stats"]["valid_count"] == 1
    assert res["stats"]["quarantine_count"] == 3
    reasons = res["stats"]["quarantine_reasons"]
    assert reasons["CONFLICTING_DUPLICATE_KEY"] == 2
    assert reasons["EXACT_DUPLICATE_ROW"] == 1


def test_bug01_missing_legal_name_and_optional_fields_not_rejected():
    csv_bytes = (VAL_DIR / "bug01_missing_legal_name.csv").read_bytes()
    res = run_intake_pipeline(csv_bytes, "bug01_missing_legal_name.csv", "ACCOUNT", "BATCH_T4")

    assert res["stats"]["total_received"] == 3
    assert res["stats"]["valid_count"] == 3
    assert res["stats"]["quarantine_count"] == 0

    by_key = {r["stable_key"]: r for r in res["valid_records"]}
    assert "ACC-BUG01-01" in by_key
    assert by_key["ACC-BUG01-01"]["raw_payload"]["legal_name"] == ""
    assert "INVALID_PHONE" in by_key["ACC-OPT-03"]["field_quality_flags"]
    assert "INVALID_EMAIL" in by_key["ACC-OPT-03"]["field_quality_flags"]


def test_blk01_5_incomplete_batch_manifest_detection():
    csv_path = VAL_DIR / "blk01_5_incomplete_batch.csv"
    manifest = _load_external_manifest(str(csv_path))
    assert manifest is not None
    result = run_intake_pipeline(csv_path.read_bytes(), csv_path.name, "ACCOUNT", manifest["batch_code"])
    report = StorageAdapter.validate_batch_manifest(result["stats"], result["file_hash"], manifest)

    assert report["is_valid"] is False
    assert report["is_complete_snapshot"] is False
    assert report["expected_row_count"] == 5
    assert report["actual_row_count"] == 1
    assert {error.split(":", 1)[0] for error in report["errors"]} == {
        "INCOMPLETE_BATCH",
        "INCOMPLETE_SNAPSHOT",
    }


def test_blk01_6_idempotent_reimport_skipped():
    csv_bytes = (VAL_DIR / "blk01_6_idempotent_batch.csv").read_bytes()
    seen: set[str] = set()

    first = run_intake_pipeline(csv_bytes, "blk01_6_idempotent_batch.csv", "ACCOUNT", "BATCH_T6", seen)
    assert first["status"] == "SUCCESS"
    seen.add(first["file_hash"])

    second = run_intake_pipeline(csv_bytes, "blk01_6_idempotent_batch.csv", "ACCOUNT", "BATCH_T6", seen)
    assert second["status"] == "SKIPPED_IDEMPOTENT"
    assert second["stats"]["valid_count"] == 0


def test_pair002_acc001_conflict_reconciliation():
    sample_a = Path("data/sample_csv/accounts_source_a.csv").read_bytes()
    res = run_intake_pipeline(sample_a, "accounts_source_a.csv", "ACCOUNT", "BATCH_RECON_A")

    acc001_quarantined = [q for q in res["quarantine_records"] if q["stable_key"] == "ACC001"]
    assert len(acc001_quarantined) == 2
    assert all(q["reason"] == "CONFLICTING_DUPLICATE_KEY" for q in acc001_quarantined)
    assert REPORT_PATH.exists()


def test_reconciliation_report_valid_utf8_without_corruption():
    content = REPORT_PATH.read_text(encoding="utf-8")
    assert "Đối soát số dòng đầu vào / đầu ra" in content
    assert "Nguyên nhân gốc rễ" in content
    assert "Công ty TNHH Ánh Dương" in content
    assert "??" not in content


def test_source_evidence_dataset_provenance_and_temporal_states():
    dataset = json.loads((EVIDENCE_DIR / "source_evidence_dataset.json").read_text(encoding="utf-8"))
    pairs = dataset["candidate_pair_evidences"]
    assert len(pairs) == 3

    required_prov_keys = {
        "source_system",
        "entity_type",
        "source_key",
        "record_version",
        "batch_id",
        "source_file",
        "source_row_anchor",
    }

    for pair in pairs:
        for side in ("left_record", "right_record"):
            rec = pair.get(side)
            if rec is None:
                continue
            assert required_prov_keys.issubset(rec.get("provenance", {}).keys())
        for hist in pair.get("historical_versions", []):
            assert required_prov_keys.issubset(hist.get("provenance", {}).keys())

    pair_1 = pairs[0]
    assert pair_1["left_record"]["temporal_status"] == "CURRENT"
    assert pair_1["left_record"]["is_current"] is True
    assert pair_1["left_record"]["record_version"] == 2
    assert pair_1["historical_versions"][0]["temporal_status"] == "HISTORICAL"
    assert pair_1["historical_versions"][0]["is_current"] is False
    assert pair_1["right_record"]["temporal_status"] == "UNKNOWN_TIMESTAMP"
    assert pair_1["right_record"]["effective_from"] is None


def test_source_evidence_reconciled_with_actual_intake_pipeline():
    """Đối chiếu trực tiếp Source Evidence dataset với đầu ra thực tế từ run_intake_pipeline."""
    dataset = json.loads((EVIDENCE_DIR / "source_evidence_dataset.json").read_text(encoding="utf-8"))

    intake_runs = {
        "accounts_evidence_v1.csv": run_intake_pipeline(
            (EVIDENCE_DIR / "accounts_evidence_v1.csv").read_bytes(),
            "accounts_evidence_v1.csv",
            "ACCOUNT",
            "BATCH_W06_EV_V1",
        ),
        "accounts_evidence_v2.csv": run_intake_pipeline(
            (EVIDENCE_DIR / "accounts_evidence_v2.csv").read_bytes(),
            "accounts_evidence_v2.csv",
            "ACCOUNT",
            "BATCH_W06_EV_V2",
        ),
        "contacts_shared_evidence.csv": run_intake_pipeline(
            (EVIDENCE_DIR / "contacts_shared_evidence.csv").read_bytes(),
            "contacts_shared_evidence.csv",
            "CONTACT",
            "BATCH_W06_EV_CON",
        ),
    }

    norm_index = {}
    raw_index = {}
    for filename, res in intake_runs.items():
        for rec in res["normalized_records"]:
            norm_index[(filename, rec["stable_key"])] = rec
        for rec in res["valid_records"]:
            raw_index[(filename, rec["stable_key"])] = rec

    for pair in dataset["candidate_pair_evidences"]:
        records = [
            *(pair.get(k) for k in ("left_record", "right_record") if pair.get(k) is not None),
            *pair.get("historical_versions", []),
        ]
        for rec in records:
            prov = rec["provenance"]
            lookup_key = (prov["source_file"], prov["source_key"])
            assert lookup_key in norm_index, f"Thiếu bản ghi intake cho {lookup_key}"

            actual_norm = norm_index[lookup_key]
            actual_raw = raw_index[lookup_key]

            assert actual_raw["row_anchor"] == prov["source_row_anchor"]
            assert actual_raw["source_system"] == prov["source_system"]
            assert actual_raw["entity_type"] == prov["entity_type"]

            for field, expected_val in rec["raw_values"].items():
                assert actual_raw["raw_payload"][field] == expected_val

            for norm_field, expected_norm_val in rec["normalized_values"].items():
                assert actual_norm[norm_field] == expected_norm_val, (
                    f"Sai lệch {norm_field} tại {lookup_key}: "
                    f"dataset={expected_norm_val!r} != intake={actual_norm[norm_field]!r}"
                )


def test_database_idempotent_replay_and_reconciliation(tmp_path):
    """Kiểm thử coverage replay qua database thực tế (save_pipeline_result + reconcile_batch_with_db)."""
    db_file = tmp_path / "kan66_replay_test.db"
    engine = create_engine(f"sqlite:///{db_file}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    TestingSession = sessionmaker(bind=engine)

    csv_path = VAL_DIR / "blk01_6_idempotent_batch.csv"
    csv_bytes = csv_path.read_bytes()

    with TestingSession() as session:
        adapter = StorageAdapter(db=session)

        # Lần 1: Chạy intake và lưu vào DB
        res_first = run_intake_pipeline(csv_bytes, csv_path.name, "ACCOUNT", "BATCH_DB_REPLAY_01")
        save_first = adapter.save_pipeline_result(res_first, manifest=None, require_manifest=False)
        assert save_first["status"] in {"COMPLETED", "IMPORTED", "SUCCESS", "COMMITTED"}

        recon_first = adapter.reconcile_batch_with_db(save_first["batch_code"])
        assert recon_first["counts_balanced"] is True
        assert recon_first["provenance_intact"] is True
        assert recon_first["received"] == res_first["stats"]["total_received"]
        assert recon_first["accepted"] == res_first["stats"]["valid_count"]

        record_count_after_first = session.query(SourceRecord).count()
        version_count_after_first = session.query(SourceRecordVersion).count()
        assert record_count_after_first == res_first["stats"]["valid_count"]
        assert version_count_after_first == res_first["stats"]["valid_count"]

        # Lần 2: Replay chính file CSV đó qua DB
        res_second = run_intake_pipeline(csv_bytes, csv_path.name, "ACCOUNT", "BATCH_DB_REPLAY_02")
        save_second = adapter.save_pipeline_result(res_second, manifest=None, require_manifest=False)
        assert save_second["status"] == "SKIPPED_IDEMPOTENT"

        # Đảm bảo DB không bị nhân đôi bản ghi sau replay
        assert session.query(SourceRecord).count() == record_count_after_first
        assert session.query(SourceRecordVersion).count() == version_count_after_first