"""Week 07 Regression, Snapshot Manifest & Canonical Identity Tests for KAN-76."""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from pathlib import Path
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.canonical.constants import (
    ACCOUNT_CROSSWALK_A_B_HEADERS,
    CONTACT_ACCOUNT_MAPPING_HEADERS,
    GoldenRecordStrategy,
)
from backend.canonical.contact_account_resolver import ContactAccountResolver
from backend.canonical.golden_record_service import DEFAULT_SOURCE_PRIORITY, GoldenRecordService
from backend.models import Base, SourceRecord, SourceRecordVersion
from backend.models.canonical import (
    CanonicalEntity,
    CanonicalField,
    CanonicalFieldProvenance,
    CanonicalMembership,
    EntityRelationship,
)
from backend.services.intake_processor import run_intake_pipeline
from backend.services.run_ingestion import _load_external_manifest
from backend.services.storage_adapter import StorageAdapter

W07_REG_DIR = Path("data/fixtures/w07_csv_regression")
W07_CAN_DIR = Path("data/fixtures/w07_canonical_identity")
W07_REPORT_PATH = Path("docs/test_plans/KAN-76_Data_Reconciliation_Report.md")


def test_w07_csv_regression_manifests_and_db_idempotency(tmp_path):
    db_file = tmp_path / "kan76_w07_regression.db"
    engine = create_engine(f"sqlite:///{db_file}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    TestingSession = sessionmaker(bind=engine)

    cases = [
        ("accounts_w07_regression_a.csv", "ACCOUNT", 8, 5, 3, {"INVALID_ENTITY_TYPE": 1, "CONFLICTING_DUPLICATE_KEY": 2}),
        ("accounts_w07_regression_b.csv", "ACCOUNT", 6, 5, 1, {"EXACT_DUPLICATE_ROW": 1}),
        ("contacts_w07_regression.csv", "CONTACT", 6, 5, 1, {"MISSING_REQUIRED_KEY": 1}),
    ]

    with TestingSession() as session:
        adapter = StorageAdapter(db=session)
        expected_total_records = 0

        for filename, entity_pool, total_rows, valid_rows, quar_rows, expected_reasons in cases:
            csv_path = W07_REG_DIR / filename
            manifest = _load_external_manifest(str(csv_path))
            assert manifest is not None
            assert manifest["is_complete"] is True
            assert manifest["expected_row_count"] == total_rows

            res = run_intake_pipeline(csv_path.read_bytes(), filename, entity_pool, manifest["batch_code"])
            assert res["file_hash"] == manifest["file_sha256"]
            assert res["stats"]["total_received"] == total_rows
            assert res["stats"]["valid_count"] == valid_rows
            assert res["stats"]["quarantine_count"] == quar_rows
            assert res["stats"]["quarantine_reasons"] == expected_reasons

            manifest_check = StorageAdapter.validate_batch_manifest(res["stats"], res["file_hash"], manifest)
            assert manifest_check["is_valid"] is True
            assert manifest_check["is_complete_snapshot"] is True

            save_res = adapter.save_pipeline_result(res, manifest=manifest, require_manifest=True)
            assert save_res["status"] in {"COMPLETED", "IMPORTED", "SUCCESS"}

            recon = adapter.reconcile_batch_with_db(save_res["batch_code"])
            assert recon["counts_balanced"] is True
            assert recon["provenance_intact"] is True

            expected_total_records += valid_rows
            assert session.query(SourceRecord).count() == expected_total_records
            assert session.query(SourceRecordVersion).count() == expected_total_records

            # Replay lần 2 phải bỏ qua idempotent và không tăng số bản ghi DB
            replay_res = run_intake_pipeline(csv_path.read_bytes(), filename, entity_pool, f"{manifest['batch_code']}_REPLAY")
            replay_save = adapter.save_pipeline_result(replay_res, manifest=manifest, require_manifest=True)
            assert replay_save["status"] == "SKIPPED_IDEMPOTENT"
            assert session.query(SourceRecord).count() == expected_total_records


def test_w07_canonical_identity_reconciled_with_intake_and_field_precedence():
    assert len(ACCOUNT_CROSSWALK_A_B_HEADERS) == 18
    assert len(CONTACT_ACCOUNT_MAPPING_HEADERS) == 21

    dataset = json.loads((W07_CAN_DIR / "canonical_identity_dataset.json").read_text(encoding="utf-8"))
    assert dataset["source_priority_rules"]["CRM_A"] == DEFAULT_SOURCE_PRIORITY["CRM_A"]
    assert dataset["source_priority_rules"]["CRM_B"] == DEFAULT_SOURCE_PRIORITY["CRM_B"]

    intake_runs = {
        "accounts_w07_regression_a.csv": run_intake_pipeline(
            (W07_REG_DIR / "accounts_w07_regression_a.csv").read_bytes(),
            "accounts_w07_regression_a.csv",
            "ACCOUNT",
            "BATCH_W07_ACC_A",
        ),
        "accounts_w07_regression_b.csv": run_intake_pipeline(
            (W07_REG_DIR / "accounts_w07_regression_b.csv").read_bytes(),
            "accounts_w07_regression_b.csv",
            "ACCOUNT",
            "BATCH_W07_ACC_B",
        ),
        "contacts_w07_regression.csv": run_intake_pipeline(
            (W07_REG_DIR / "contacts_w07_regression.csv").read_bytes(),
            "contacts_w07_regression.csv",
            "CONTACT",
            "BATCH_W07_CON",
        ),
    }

    norm_index = {}
    raw_index = {}
    for filename, res in intake_runs.items():
        for rec in res["normalized_records"]:
            norm_index[(filename, rec["stable_key"])] = rec
        for rec in res["valid_records"]:
            raw_index[(filename, rec["stable_key"])] = rec

    required_prov_keys = {
        "source_system",
        "entity_type",
        "source_key",
        "record_version",
        "batch_id",
        "source_file",
        "source_row_anchor",
    }

    for entity in dataset["canonical_entities"] + dataset["canonical_contacts"]:
        for member in entity["members"]:
            prov = member["provenance"]
            assert required_prov_keys.issubset(prov.keys())
            lookup = (prov["source_file"], prov["source_key"])
            if lookup in norm_index:
                assert raw_index[lookup]["row_anchor"] == prov["source_row_anchor"]
                for k, v in member["raw_values"].items():
                    assert raw_index[lookup]["raw_payload"][k] == v
                for k, v in member["normalized_values"].items():
                    assert norm_index[lookup][k] == v

    # Kiểm tra Golden Record Field Precedence cho CAN-ACC-W07-001 (CRM_A v2 thắng CRM_B)
    acc1 = dataset["canonical_entities"][0]
    assert acc1["golden_record"]["legal_name"]["value"] == "Cong ty TNHH Logistics Phuong Nam"
    assert acc1["golden_record"]["legal_name"]["winning_source_system"] == "CRM_A"
    assert acc1["golden_record"]["address"]["value"] == "88 Vo Van Kiet, Q1, HCM"

    # Kiểm tra Golden Record Field Precedence cho CAN-ACC-W07-002 (VERIFIED_VALUE & LATEST_VALID_VALUE)
    acc2 = dataset["canonical_entities"][1]
    assert acc2["golden_record"]["tax_code"]["value"] == "0309112233"
    assert acc2["golden_record"]["tax_code"]["strategy"] == GoldenRecordStrategy.VERIFIED_VALUE.value
    assert acc2["golden_record"]["phone"]["value"] == "0903999888"
    assert acc2["golden_record"]["phone"]["winning_source_system"] == "CRM_B"


def test_w07_golden_record_and_contact_resolver_in_database(tmp_path):
    """Chạy trực tiếp GoldenRecordService và ContactAccountResolver trên dữ liệu thật từ Intake."""
    db_file = tmp_path / "kan76_canonical_services.db"
    engine = create_engine(f"sqlite:///{db_file}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    TestingSession = sessionmaker(bind=engine)

    with TestingSession() as session:
        adapter = StorageAdapter(db=session)
        for fname, pool in (
            ("accounts_w07_regression_a.csv", "ACCOUNT"),
            ("accounts_w07_regression_b.csv", "ACCOUNT"),
            ("contacts_w07_regression.csv", "CONTACT"),
        ):
            csv_path = W07_REG_DIR / fname
            manifest = _load_external_manifest(str(csv_path))
            res = run_intake_pipeline(csv_path.read_bytes(), fname, pool, manifest["batch_code"])
            adapter.save_pipeline_result(res, manifest=manifest, require_manifest=True)

        # 1. Kiểm thử GoldenRecordService cho CAN-ACC-W07-002 (ACC-W07-003 + CUS-W07-103)
        rec_a = session.query(SourceRecord).filter(SourceRecord.source_key == "ACC-W07-003").one()
        ver_a = session.query(SourceRecordVersion).filter(SourceRecordVersion.source_record_id == rec_a.id).one()
        rec_b = session.query(SourceRecord).filter(SourceRecord.source_key == "CUS-W07-103").one()
        ver_b = session.query(SourceRecordVersion).filter(SourceRecordVersion.source_record_id == rec_b.id).one()
        ver_a.effective_from = datetime(2026, 10, 1, tzinfo=timezone.utc)
        ver_b.effective_from = datetime(2026, 12, 5, tzinfo=timezone.utc)

        canon_acc2 = CanonicalEntity(
            id=uuid.uuid4(),
            canonical_code="CAN-ACC-W07-002",
            entity_type="ACCOUNT",
            status="ACTIVE",
        )
        session.add(canon_acc2)
        session.flush()
        session.add_all([
            CanonicalMembership(
                id=uuid.uuid4(),
                canonical_entity_id=canon_acc2.id,
                source_record_id=rec_a.id,
                source_record_version_id=ver_a.id,
                entity_type="ACCOUNT",
                status="USABLE",
            ),
            CanonicalMembership(
                id=uuid.uuid4(),
                canonical_entity_id=canon_acc2.id,
                source_record_id=rec_b.id,
                source_record_version_id=ver_b.id,
                entity_type="ACCOUNT",
                status="USABLE",
            ),
        ])
        session.flush()

        summary = GoldenRecordService().consolidate_entity(session, canon_acc2.id)
        assert summary.canonical_code == "CAN-ACC-W07-002"
        assert summary.fields_consolidated["legal_name"] == "Cong ty TNHH Thuong mai Dong A"
        assert summary.fields_consolidated["tax_code"] == "0309112233"
        assert summary.fields_consolidated["phone"] == "0903999888"
        assert summary.provenance_records_created >= 5
        assert session.query(CanonicalField).filter(CanonicalField.canonical_entity_id == canon_acc2.id).count() == 5
        assert session.query(CanonicalFieldProvenance).count() >= 5

        # 2. Kiểm thử ContactAccountResolver liên kết Contact -> Canonical Account (Logistics Phuong Nam)
        rec_pn = session.query(SourceRecord).filter(SourceRecord.source_key == "ACC-W07-001").one()
        ver_pn = session.query(SourceRecordVersion).filter(SourceRecordVersion.source_record_id == rec_pn.id).one()
        canon_acc1 = CanonicalEntity(
            id=uuid.uuid4(),
            canonical_code="CAN-ACC-W07-001",
            entity_type="ACCOUNT",
            status="ACTIVE",
        )
        session.add(canon_acc1)
        session.flush()
        session.add(
            CanonicalMembership(
                id=uuid.uuid4(),
                canonical_entity_id=canon_acc1.id,
                source_record_id=rec_pn.id,
                source_record_version_id=ver_pn.id,
                entity_type="ACCOUNT",
                status="USABLE",
            )
        )

        rec_con = session.query(SourceRecord).filter(SourceRecord.source_key == "PER-W07-003").one()
        ver_con = session.query(SourceRecordVersion).filter(SourceRecordVersion.source_record_id == rec_con.id).one()
        canon_con1 = CanonicalEntity(
            id=uuid.uuid4(),
            canonical_code="CAN-CON-W07-001",
            entity_type="CONTACT",
            status="ACTIVE",
        )
        session.add(canon_con1)
        session.flush()
        session.add(
            CanonicalMembership(
                id=uuid.uuid4(),
                canonical_entity_id=canon_con1.id,
                source_record_id=rec_con.id,
                source_record_version_id=ver_con.id,
                entity_type="CONTACT",
                status="USABLE",
            )
        )
        session.flush()

        resolutions = ContactAccountResolver().resolve_contacts(session)
        resolved_map = {r.contact_source_key: r for r in resolutions}
        assert "PER-W07-003" in resolved_map
        assert resolved_map["PER-W07-003"].resolution_status == "PENDING_REVIEW" and resolved_map["PER-W07-003"].candidate_details[0].canonical_account_code == "CAN-ACC-W07-001"
        assert session.query(EntityRelationship).count() >= 1


def test_w07_reconciliation_report_utf8_and_sections():
    assert W07_REPORT_PATH.exists()
    content = W07_REPORT_PATH.read_text(encoding="utf-8")
    assert "KAN-76 Data Reconciliation Report" in content
    assert "Đối soát Intake & Snapshot Manifest" in content
    assert "CAN-ACC-W07-001" in content
    assert "??" not in content