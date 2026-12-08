"""Intake Regression Tests & Source Evidence Validation for KAN-66 (Week 06)."""
from __future__ import annotations

import json
from pathlib import Path
import pytest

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


def test_source_evidence_dataset_provenance_and_temporal_states():
    dataset = json.loads((EVIDENCE_DIR / "source_evidence_dataset.json").read_text(encoding="utf-8"))
    pairs = dataset["candidate_pair_evidences"]
    assert len(pairs) == 3

    pair_1 = pairs[0]
    assert pair_1["left_record"]["temporal_status"] == "CURRENT"
    assert pair_1["left_record"]["is_current"] is True
    assert pair_1["left_record"]["record_version"] == 2
    assert pair_1["historical_versions"][0]["temporal_status"] == "HISTORICAL"
    assert pair_1["historical_versions"][0]["is_current"] is False
    assert pair_1["right_record"]["temporal_status"] == "UNKNOWN_TIMESTAMP"
    assert pair_1["right_record"]["effective_from"] is None
