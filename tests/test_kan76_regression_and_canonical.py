"""Week 07 Regression, Snapshot Manifest & Canonical Identity Tests for KAN-76."""
from __future__ import annotations

import csv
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
W07_EVIDENCE_PATH = Path("data/fixtures/w07_source_evidence/source_evidence_dataset.json")
W07_REPORT_PATH = Path("docs/test_plans/KAN-76_Data_Reconciliation_Report.md")


def _source_row_for_provenance(provenance):
    source_file = provenance["source_file"]
    candidates = (
        W07_REG_DIR / Path(source_file).name,
        Path("data/fixtures/w06_source_evidence") / Path(source_file).name,
    )
    source_path = next((path for path in candidates if path.is_file()), None)
    assert source_path is not None, f"Missing source file for provenance: {source_file}"

    with source_path.open(encoding="utf-8-sig", newline="") as stream:
        rows = list(csv.DictReader(stream, strict=True))

    anchor = provenance["source_row_anchor"]
    prefix = f"{source_file}:line_"
    assert anchor.startswith(prefix), f"Unexpected row anchor: {anchor}"
    line_number = int(anchor[len(prefix):])
    assert line_number >= 2 and line_number - 2 < len(rows), f"Row anchor is out of range: {anchor}"
    row = rows[line_number - 2]
    for field in ("source_system", "entity_type", "source_key"):
        assert row[field] == provenance[field], (
            f"Provenance {field} mismatch at {anchor}: {provenance[field]!r} != {row[field]!r}"
        )
    assert isinstance(provenance["record_version"], int) and provenance["record_version"] > 0
    return row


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

            # Replay the batch without increasing the source record or version counts.
            replay_res = run_intake_pipeline(
                csv_path.read_bytes(), filename, entity_pool, f"{manifest['batch_code']}_REPLAY"
            )
            replay_save = adapter.save_pipeline_result(replay_res, manifest=manifest, require_manifest=True)
            assert replay_save["status"] == "SKIPPED_IDEMPOTENT"
            assert session.query(SourceRecord).count() == expected_total_records
            assert session.query(SourceRecordVersion).count() == expected_total_records


def test_w07_csv_row_level_intake_scenarios_match_checked_in_fixtures():
    expected = {
        "accounts_w07_regression_a.csv": (
            "ACCOUNT", "BATCH_W07_ACC_A", [
                (2, "ACC-W07-001", "ACCEPTED", ""),
                (3, "ACC-W07-002", "ACCEPTED", ""),
                (4, "ACC-W07-003", "ACCEPTED", ""),
                (5, "ACC-W07-004", "ACCEPTED", ""),
                (6, "ACC-W07-005", "ACCEPTED", ""),
                (7, "ACC-W07-006", "QUARANTINE", "INVALID_ENTITY_TYPE"),
                (8, "ACC-W07-007", "QUARANTINE", "CONFLICTING_DUPLICATE_KEY"),
                (9, "ACC-W07-007", "QUARANTINE", "CONFLICTING_DUPLICATE_KEY"),
            ],
        ),
        "accounts_w07_regression_b.csv": (
            "ACCOUNT", "BATCH_W07_ACC_B", [
                (2, "CUS-W07-101", "ACCEPTED", ""),
                (3, "CUS-W07-102", "ACCEPTED", ""),
                (4, "CUS-W07-103", "ACCEPTED", ""),
                (5, "CUS-W07-104", "ACCEPTED", ""),
                (6, "CUS-W07-105", "ACCEPTED", ""),
                (7, "CUS-W07-105", "QUARANTINE", "EXACT_DUPLICATE_ROW"),
            ],
        ),
        "contacts_w07_regression.csv": (
            "CONTACT", "BATCH_W07_CON", [
                (2, "PER-W07-001", "ACCEPTED", ""),
                (3, "PER-W07-002", "ACCEPTED", ""),
                (4, "PER-W07-003", "ACCEPTED", ""),
                (5, "PER-W07-004", "ACCEPTED", ""),
                (6, "PER-W07-005", "ACCEPTED", ""),
                (7, "", "QUARANTINE", "MISSING_REQUIRED_KEY"),
            ],
        ),
    }

    for filename, (entity_pool, batch_id, expected_rows) in expected.items():
        path = W07_REG_DIR / filename
        result = run_intake_pipeline(path.read_bytes(), filename, entity_pool, batch_id)
        actual = {}
        for record in result["valid_records"]:
            actual[record["row_anchor"]] = (record["stable_key"], "ACCEPTED", "")
        for record in result["quarantine_records"]:
            actual[record["row_anchor"]] = (
                record["stable_key"] or "", "QUARANTINE", record["reason"]
            )
        expected_by_anchor = {
            f"{filename}:line_{line}": (source_key, status, reason)
            for line, source_key, status, reason in expected_rows
        }
        assert actual == expected_by_anchor


def test_w07_inherited_w06_source_evidence_count_is_reconciled():
    w07 = json.loads(W07_EVIDENCE_PATH.read_text(encoding="utf-8"))
    w06_path = Path(w07["inherited_from"])
    assert w06_path.exists()
    w06 = json.loads(w06_path.read_text(encoding="utf-8"))

    record_identities = set()
    for pair in w06["candidate_pair_evidences"]:
        records = [pair.get("left_record"), pair.get("right_record")]
        records.extend(pair.get("historical_versions", []))
        for record in records:
            if record is None:
                continue
            provenance = record["provenance"]
            record_identities.add(tuple(
                provenance[field]
                for field in ("source_system", "entity_type", "source_key", "record_version")
            ))

    assert w07["w06_evidence_records_count"] == len(record_identities)


def test_w07_source_evidence_provenance_resolves_to_source_rows():
    dataset = json.loads(W07_EVIDENCE_PATH.read_text(encoding="utf-8"))
    required = {"source_system", "entity_type", "source_key", "record_version"}
    for record_group in dataset["w07_regression_evidence"]:
        assert record_group["versions"]
        for version in record_group["versions"]:
            provenance = version["provenance"]
            assert required.issubset(provenance)
            assert provenance["source_system"] == record_group["source_system"]
            assert provenance["source_key"] == record_group["source_key"]
            assert provenance["record_version"] == version["record_version"]
            _source_row_for_provenance(provenance)


def test_w07_canonical_ids_relationships_and_temporal_intervals():
    dataset = json.loads((W07_CAN_DIR / "canonical_identity_dataset.json").read_text(encoding="utf-8"))
    account_ids = [
        entity.get("canonical_account_id") or entity.get("canonical_entity_code")
        for entity in dataset["canonical_entities"]
    ]
    contact_ids = [entity["canonical_contact_id"] for entity in dataset["canonical_contacts"]]
    assert set(account_ids) == {
        "CAN-ACC-W07-001", "CAN-ACC-W07-002", "CAN-ACC-W07-003", "CAN-ACC-W07-004"
    }
    assert all(entity["entity_type"] == "ACCOUNT" for entity in dataset["canonical_entities"])
    assert len(account_ids) == len(set(account_ids))
    assert contact_ids == ["CAN-CON-W07-001"]
    assert all(contact["entity_type"] == "CONTACT" for contact in dataset["canonical_contacts"])
    assert len(contact_ids) == len(set(contact_ids))
    for contact in dataset["canonical_contacts"]:
        assert contact["canonical_account_id"] in account_ids

    no_merge_case = next(
        entity for entity in dataset["canonical_entities"]
        if entity.get("canonical_entity_code") == "CAN-ACC-W07-004"
    )
    assert no_merge_case["resolution_case"] == "SIMILAR_NAME_DISTINCT_ENTITY_NO_MERGE"
    assert no_merge_case["non_merge_against"] == "CAN-ACC-W07-003"

    intervals_by_source = {}
    for entity in dataset["canonical_entities"] + dataset["canonical_contacts"]:
        for member in entity["members"]:
            start = member.get("effective_from")
            end = member.get("effective_to")
            if start is not None:
                start_at = datetime.fromisoformat(start.replace("Z", "+00:00"))
                end_at = datetime.fromisoformat(end.replace("Z", "+00:00")) if end else None
                assert end_at is None or start_at < end_at
                provenance = member["provenance"]
                key = (provenance["source_system"], provenance["source_key"])
                intervals_by_source.setdefault(key, []).append((start_at, end_at))

    for source_key, intervals in intervals_by_source.items():
        ordered = sorted(intervals, key=lambda interval: interval[0])
        for previous, following in zip(ordered, ordered[1:]):
            assert previous[1] is not None and previous[1] <= following[0], (
                f"Overlapping temporal membership intervals for {source_key}"
            )


def test_w07_canonical_members_resolve_to_source_rows():
    dataset = json.loads((W07_CAN_DIR / "canonical_identity_dataset.json").read_text(encoding="utf-8"))
    for entity in dataset["canonical_entities"] + dataset["canonical_contacts"]:
        for member in entity["members"]:
            provenance = member["provenance"]
            assert provenance["record_version"] > 0
            if "record_version" in member:
                assert provenance["record_version"] == member["record_version"]
            source_row = _source_row_for_provenance(provenance)
            for field, value in member["raw_values"].items():
                assert source_row[field] == value, (
                    f"Raw value mismatch for {provenance['source_key']} field {field}"
                )


def test_w07_single_member_golden_fields_match_source_fixture():
    dataset = json.loads((W07_CAN_DIR / "canonical_identity_dataset.json").read_text(encoding="utf-8"))
    for entity in dataset["canonical_entities"]:
        if len(entity["members"]) != 1:
            continue
        member = entity["members"][0]
        source_row = _source_row_for_provenance(member["provenance"])
        for field, golden_field in entity["golden_record"].items():
            if field in source_row:
                assert golden_field["value"] == source_row[field], (
                    f"Golden {field} mismatch for {entity.get('canonical_account_id') or entity.get('canonical_entity_code')}"
                )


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

    # The current CRM_A snapshot is the first verified version and wins over CRM_B.
    acc1 = dataset["canonical_entities"][0]
    assert acc1["scenario"] == "MULTI_SOURCE_MERGE"
    assert next(member for member in acc1["members"] if member["source_key"] == "ACC-W07-001")["record_version"] == 1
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
    canonical_dataset = json.loads((W07_CAN_DIR / "canonical_identity_dataset.json").read_text(encoding="utf-8"))
    contact_fixture = canonical_dataset["canonical_contacts"][0]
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

        # 2. Golden Record for ACC-W07-004 uses the observed tax code and omits its empty legal name.
        no_merge_fixture = next(
            entity for entity in canonical_dataset["canonical_entities"]
            if entity.get("canonical_entity_code") == "CAN-ACC-W07-004"
        )
        rec_004 = session.query(SourceRecord).filter(SourceRecord.source_key == "ACC-W07-004").one()
        ver_004 = session.query(SourceRecordVersion).filter(
            SourceRecordVersion.source_record_id == rec_004.id
        ).one()
        no_merge_entity = CanonicalEntity(
            id=uuid.uuid4(),
            canonical_code="CAN-ACC-W07-004",
            entity_type="ACCOUNT",
            status="ACTIVE",
        )
        session.add(no_merge_entity)
        session.flush()
        session.add(CanonicalMembership(
            id=uuid.uuid4(),
            canonical_entity_id=no_merge_entity.id,
            source_record_id=rec_004.id,
            source_record_version_id=ver_004.id,
            entity_type="ACCOUNT",
            status="USABLE",
        ))
        session.flush()
        assert ver_004.version_number == no_merge_fixture["members"][0]["provenance"]["record_version"]
        no_merge_summary = GoldenRecordService().consolidate_entity(session, no_merge_entity.id)
        assert no_merge_summary.fields_consolidated["tax_code"] == no_merge_fixture["golden_record"]["tax_code"]["value"]
        assert "legal_name" not in no_merge_summary.fields_consolidated

        # 3. ContactAccountResolver links the Contact to the Logistics Phuong Nam candidate.
        rec_pn = session.query(SourceRecord).filter(SourceRecord.source_key == "ACC-W07-001").one()
        ver_pn = session.query(SourceRecordVersion).filter(SourceRecordVersion.source_record_id == rec_pn.id).one()
        assert ver_pn.version_number == next(
            member["record_version"]
            for member in canonical_dataset["canonical_entities"][0]["members"]
            if member["source_key"] == "ACC-W07-001"
        )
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
        result = resolved_map["PER-W07-003"]
        assert result.resolution_status == contact_fixture["relationship_resolution_status"]
        assert result.candidate_details[0].canonical_account_code == contact_fixture["canonical_account_id"]
        assert contact_fixture["approval_status"] == "PENDING"
        assert session.query(EntityRelationship).count() >= 1


def test_w07_reconciliation_report_utf8_and_sections():
    assert W07_REPORT_PATH.exists()
    content = W07_REPORT_PATH.read_text(encoding="utf-8")
    assert "KAN-76 Data Reconciliation Report" in content
    assert "Verified row-level W07 intake" in content
    assert "15 accepted, 5 quarantined, and 0 rejected" in content
    assert "not formal Jira Acceptance Criteria" in content
    assert "Khớp 100%" not in content
    assert "CAN-ACC-W07-001" in content
    assert "ACC-EV-01" in content
    assert "PENDING_REVIEW" in content
    assert "\ufffd" not in content
    assert "??" not in content
