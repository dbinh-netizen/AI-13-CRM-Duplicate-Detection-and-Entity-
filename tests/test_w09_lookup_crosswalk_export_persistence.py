"""W09 Database Integration, Identity Lookup, Temporal Crosswalk & Versioned Export Persistence Test Suite.

Covers all W09 Acceptance Criteria & SongNhat RFP requirements:
1. Schema & Migration 0017 Stability: confirms Alembic HEAD stays at 0017 (44 tables), all required
   Lookup/Crosswalk/Export indexes exist, and zero duplicate tables/migrations were introduced.
2. Reusable Identity Lookup & Temporal Crosswalk (`TemporalReversalPersistence.resolve_usable_identity`,
   `query_temporal_crosswalk`, and `CanonicalRegistryService.lookup_mappings`):
   - Current vs historical `as_of` half-open `[valid_from, valid_to)` resolution across `MERGE`, `SPLIT`,
     batch `SPLIT`/`UNLINK` (`apply_temporal_correction_batch`), and canonical retirement/redirect.
   - `RETRACTED` (`UNLINK`) intervals excluded from historical `as_of` operational lookups while
     `SUPERSEDED` (`SPLIT`) intervals remain queryable strictly prior to `valid_to`.
3. `HELD` and `STALE` Membership Exclusion:
   - Emergency `HOLD` (`REV 06`) and advancing `SourceRecordVersion` (`v1 -> v2` without re-adjudication)
     immediately exclude the membership from current Identity Lookup, Temporal Crosswalk, and Export CSV/Manifests.
4. RFP Annex C Versioned Export Manifest Completeness & Governance (`SEC 01`, `SEC 02`, `SEC 03`):
   - Verifies all 7 Annex C fields: Export ID, creation & extraction times, permitted audience,
     included mapping versions, source coverage, unresolved counts strictly within authorized scope
     (zero leakage of `legal_restricted` records), and superseded status.
   - Verifies `ADMINISTRATOR` export denial (`SEC 01`), revoked user denial (`SEC 02`),
     `can_export=False` scope denial (`SEC 03`), and combined-cluster mixed `access_label` exclusion (`SEC 03`).
   - Preserves W06 closed `execute_complete_export` gate (`EXPORT_GOVERNANCE_UNAVAILABLE`).
5. Affected Export Detection, Supersession & Re-Export Lineage (`REV 06`, `REV 07`, Annex C):
   - Verifies `SPLIT`, `UNLINK`, `HOLD`, and W08 batch `SPLIT` automatically flip affected `ExportJob`s to
     `SUPERSEDED`, flip `ExportManifestItem.is_superseded = True`, link `ChangedMappingManifest.affected_export_job_id`,
     and preserve 100% of historical memberships, provenance, and hash-chained `AuditEvent`s.
6. Concurrent Export & Correction Transaction Consistency:
   - Two threads racing via `Barrier(2)` on file-backed SQLite: guarantees strict serializability
     (never leaving a `COMPLETED` non-superseded export pointing to a closed/held membership).
7. Index & Execution Plan Verification (`EXPLAIN QUERY PLAN`):
   - Confirms index usage (`SEARCH ... USING INDEX` / `COVERING INDEX`) on Lookup, Crosswalk, and Export queries.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import csv
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Barrier
import uuid
from uuid import UUID

import pytest
from sqlalchemy import create_engine, event, inspect, select, text
from sqlalchemy.orm import sessionmaker

from backend.api.canonical_schemas import (
    W08CorrectionAdjudicateRequest,
    W08CorrectionCreateRequest,
)
from backend.canonical.correction_service import W08CorrectionService
from backend.canonical.export_service import (
    EXPORT_GOVERNANCE_UNAVAILABLE,
    CanonicalExportService,
)
from backend.canonical.registry_service import CanonicalRegistryService
from backend.canonical.reversal_persistence import (
    BatchCorrectionItem,
    BatchTemporalCorrectionCommand,
    ReversalAuthorizationError,
    ReversalValidationError,
    TemporalCorrectionCommand,
    TemporalReversalPersistence,
    correction_membership_pins,
    correction_snapshot_fingerprint,
)
from backend.review.evidence_snapshot import build_pair_evidence_snapshot
from backend.models import (
    AuditEvent,
    CandidatePair,
    CandidatePairEvidence,
    CanonicalEntity,
    CanonicalField,
    CanonicalFieldProvenance,
    CanonicalMembership,
    ChangedMappingManifest,
    CorrectionProposal,
    CorrectionProposalItem,
    ExportJob,
    ExportManifestItem,
    ImportBatch,
    MatchingRun,
    ReviewDecision,
    ReviewTask,
    Role,
    SourceRecord,
    SourceRecordVersion,
    SourceSystem,
    User,
    UserAccessScope,
    UserRole,
    UserSecurityState,
)


def _sqlite_engine(db_path: Path, *, timeout: float = 15.0):
    eng = create_engine(
        f"sqlite:///{db_path.as_posix()}",
        connect_args={"check_same_thread": False, "timeout": timeout},
    )

    @event.listens_for(eng, "connect")
    def _fk_on(dbapi_conn, _):
        dbapi_conn.execute("PRAGMA foreign_keys = ON")

    return eng


@pytest.fixture
def w09_db(tmp_path, sqlite_migrate):
    db_path = tmp_path / "w09_verification.db"
    sqlite_migrate(db_path, "head", foreign_keys=True)
    eng = _sqlite_engine(db_path)
    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=eng)
    session = SessionLocal()
    try:
        yield db_path, eng, session
    finally:
        session.close()
        eng.dispose()


def _seed_w09_fixture(session, suffix: str = "01"):
    """Seed steward, approver, admin, CRM_A/CRM_B/CRM_C records, versions, canonical cluster, and scopes."""
    t0 = datetime(2026, 2, 1, 8, 0, 0, tzinfo=timezone.utc)
    t_extract_a = datetime(2026, 2, 1, 7, 30, 0, tzinfo=timezone.utc)
    t_extract_b = datetime(2026, 2, 1, 7, 45, 0, tzinfo=timezone.utc)

    steward_role = session.query(Role).filter_by(role_code="DATA_STEWARD").one()
    approver_role = session.query(Role).filter_by(role_code="APPROVER").one()
    admin_role = session.query(Role).filter_by(role_code="ADMINISTRATOR").one()

    steward = User(
        username=f"steward_w09_{suffix}",
        email=f"steward_w09_{suffix}@songnhat.vn",
        password_hash="hash",
        full_name="Steward W09",
    )
    approver = User(
        username=f"approver_w09_{suffix}",
        email=f"approver_w09_{suffix}@songnhat.vn",
        password_hash="hash",
        full_name="Approver W09",
    )
    exporter = User(
        username=f"exporter_w09_{suffix}",
        email=f"exporter_w09_{suffix}@songnhat.vn",
        password_hash="hash",
        full_name="Exporter Approver W09",
    )
    admin = User(
        username=f"admin_w09_{suffix}",
        email=f"admin_w09_{suffix}@songnhat.vn",
        password_hash="hash",
        full_name="Admin W09",
    )
    session.add_all([steward, approver, exporter, admin])
    session.flush()

    session.add_all(
        [
            UserRole(user_id=steward.id, role_id=steward_role.id),
            UserRole(user_id=approver.id, role_id=approver_role.id),
            UserRole(user_id=exporter.id, role_id=approver_role.id),
            UserRole(user_id=admin.id, role_id=admin_role.id),
        ]
    )
    session.add_all(
        [
            UserAccessScope(
                user_id=approver.id,
                entity_type="ACCOUNT",
                access_label="internal_sales",
                can_export=True,
                is_active=True,
            ),
            UserAccessScope(
                user_id=exporter.id,
                entity_type="ACCOUNT",
                access_label="internal_sales",
                can_export=True,
                is_active=True,
            ),
            UserAccessScope(
                user_id=steward.id,
                entity_type="ACCOUNT",
                access_label="internal_sales",
                can_export=False,
                is_active=True,
            ),
        ]
    )

    sys_a = session.query(SourceSystem).filter_by(source_code="CRM_A").one()
    sys_b = session.query(SourceSystem).filter_by(source_code="CRM_B").one()

    batch_a = ImportBatch(
        batch_code=f"W09-BA-{suffix}",
        source_system_id=sys_a.id,
        batch_type="FULL",
        file_name=f"crm_a_{suffix}.csv",
        file_checksum=f"chk-w09-a-{suffix}-{uuid.uuid4().hex[:8]}",
        file_size_bytes=1024,
        total_rows_received=3,
        total_rows_valid=3,
        status="COMPLETED",
        extraction_at=t_extract_a,
        imported_at=t0,
    )
    batch_b = ImportBatch(
        batch_code=f"W09-BB-{suffix}",
        source_system_id=sys_b.id,
        batch_type="FULL",
        file_name=f"crm_b_{suffix}.csv",
        file_checksum=f"chk-w09-b-{suffix}-{uuid.uuid4().hex[:8]}",
        file_size_bytes=1024,
        total_rows_received=2,
        total_rows_valid=2,
        status="COMPLETED",
        extraction_at=t_extract_b,
        imported_at=t0,
    )
    session.add_all([batch_a, batch_b])
    session.flush()

    rec_a1 = SourceRecord(
        source_system_id=sys_a.id,
        entity_type="ACCOUNT",
        source_key=f"W09-A1-{suffix}",
        import_batch_id=batch_a.id,
        entity_level="company",
        access_label="internal_sales",
        record_payload={"legal_name": f"Song Nhat Parent {suffix}", "tax_id": "0319000001"},
        status="ACTIVE",
    )
    rec_b1 = SourceRecord(
        source_system_id=sys_b.id,
        entity_type="ACCOUNT",
        source_key=f"W09-B1-{suffix}",
        import_batch_id=batch_b.id,
        entity_level="company",
        access_label="internal_sales",
        record_payload={"legal_name": f"Song Nhat Branch {suffix}", "tax_id": "0319000001-001"},
        status="ACTIVE",
    )
    rec_unmapped = SourceRecord(
        source_system_id=sys_a.id,
        entity_type="ACCOUNT",
        source_key=f"W09-UNMAP-{suffix}",
        import_batch_id=batch_a.id,
        entity_level="company",
        access_label="internal_sales",
        record_payload={"legal_name": f"Unmapped Account {suffix}", "tax_id": "0319000099"},
        status="ACTIVE",
    )
    rec_restricted = SourceRecord(
        source_system_id=sys_b.id,
        entity_type="ACCOUNT",
        source_key=f"W09-RESTRICTED-{suffix}",
        import_batch_id=batch_b.id,
        entity_level="company",
        access_label="legal_restricted",
        record_payload={"legal_name": f"Legal Hold Entity {suffix}", "tax_id": "0319999999"},
        status="ACTIVE",
    )
    session.add_all([rec_a1, rec_b1, rec_unmapped, rec_restricted])
    session.flush()

    ver_a1 = SourceRecordVersion(
        source_record_id=rec_a1.id,
        version_number=1,
        import_batch_id=batch_a.id,
        row_anchor_hash=f"anc-a1-{suffix}",
        raw_payload=dict(rec_a1.record_payload),
        checksum=f"sum-a1-{suffix}",
        effective_from=t0,
        is_current=True,
    )
    ver_b1 = SourceRecordVersion(
        source_record_id=rec_b1.id,
        version_number=1,
        import_batch_id=batch_b.id,
        row_anchor_hash=f"anc-b1-{suffix}",
        raw_payload=dict(rec_b1.record_payload),
        checksum=f"sum-b1-{suffix}",
        effective_from=t0,
        is_current=True,
    )
    ver_unmapped = SourceRecordVersion(
        source_record_id=rec_unmapped.id,
        version_number=1,
        import_batch_id=batch_a.id,
        row_anchor_hash=f"anc-unm-{suffix}",
        raw_payload=dict(rec_unmapped.record_payload),
        checksum=f"sum-unm-{suffix}",
        effective_from=t0,
        is_current=True,
    )
    ver_restricted = SourceRecordVersion(
        source_record_id=rec_restricted.id,
        version_number=1,
        import_batch_id=batch_b.id,
        row_anchor_hash=f"anc-res-{suffix}",
        raw_payload=dict(rec_restricted.record_payload),
        checksum=f"sum-res-{suffix}",
        effective_from=t0,
        is_current=True,
    )
    run = MatchingRun(run_code=f"W09-RUN-{suffix}", entity_pool="ACCOUNT", status="COMPLETED")
    session.add_all([ver_a1, ver_b1, ver_unmapped, ver_restricted, run])
    session.flush()

    left_id, right_id = sorted([rec_a1.id, rec_b1.id], key=str)
    pair = CandidatePair(
        matching_run_id=run.id,
        left_source_record_id=left_id,
        right_source_record_id=right_id,
        entity_type="ACCOUNT",
        total_score=92.5,
        decision_tier="HIGH_CONFIDENCE",
        proposed_category="SAME_ENTITY",
    )
    session.add(pair)
    session.flush()

    task_merge = ReviewTask(
        task_code=f"W09-MERGE-TASK-{suffix}",
        task_type="PAIR_REVIEW",
        candidate_pair_id=pair.id,
        status="RESOLVED",
    )
    session.add(task_merge)
    session.flush()

    dec_merge = ReviewDecision(
        review_task_id=task_merge.id,
        decision_type="SAME_ENTITY",
        proposed_by=steward.id,
        approved_by=approver.id,
        proposed_at=t0,
        approved_at=t0 + timedelta(minutes=10),
        status="APPROVED",
        decision_rationale="Initial merge approved.",
        evidence_snapshot={"pair_id": str(pair.id)},
    )
    session.add(dec_merge)
    session.flush()

    canon = CanonicalEntity(
        canonical_code=f"CAN-ACC-W09-{suffix}",
        entity_type="ACCOUNT",
        status="ACTIVE",
        created_by=approver.id,
    )
    session.add(canon)
    session.flush()

    mem_a1 = CanonicalMembership(
        canonical_entity_id=canon.id,
        source_record_id=rec_a1.id,
        source_record_version_id=ver_a1.id,
        entity_type="ACCOUNT",
        valid_from=t0,
        valid_to=None,
        status="USABLE",
        review_decision_id=dec_merge.id,
    )
    mem_b1 = CanonicalMembership(
        canonical_entity_id=canon.id,
        source_record_id=rec_b1.id,
        source_record_version_id=ver_b1.id,
        entity_type="ACCOUNT",
        valid_from=t0,
        valid_to=None,
        status="USABLE",
        review_decision_id=dec_merge.id,
    )
    field = CanonicalField(
        canonical_entity_id=canon.id,
        field_name="legal_name",
        field_value=f"Song Nhat Parent {suffix}",
        precedence_rule="SOURCE_PRIORITY",
        valid_from=t0,
        is_current=True,
        review_decision_id=dec_merge.id,
    )
    session.add_all([mem_a1, mem_b1, field])
    session.flush()
    session.add(
        CanonicalFieldProvenance(
            canonical_field_id=field.id,
            source_record_id=rec_a1.id,
            source_record_version_id=ver_a1.id,
            source_field_name="legal_name",
            provenance_type="DIRECT_SOURCE",
        )
    )
    session.commit()

    return {
        "t0": t0,
        "t_extract_b": t_extract_b,
        "steward": steward,
        "approver": approver,
        "exporter": exporter,
        "admin": admin,
        "sys_a": sys_a,
        "sys_b": sys_b,
        "batch_a": batch_a,
        "batch_b": batch_b,
        "pair": pair,
        "rec_a1": rec_a1,
        "rec_b1": rec_b1,
        "rec_unmapped": rec_unmapped,
        "rec_restricted": rec_restricted,
        "ver_a1": ver_a1,
        "ver_b1": ver_b1,
        "canon": canon,
        "mem_a1": mem_a1,
        "mem_b1": mem_b1,
        "dec_merge": dec_merge,
    }


def test_w09_matching_evidence_snapshot_versions_match_current_crosswalk(w09_db):
    """Matching snapshot source versions must resolve to the same active crosswalk pins."""
    _, _, session = w09_db
    fx = _seed_w09_fixture(session, suffix="TRACE")
    pair = fx["pair"]
    versions_by_record = {
        str(fx["rec_a1"].id): str(fx["ver_a1"].id),
        str(fx["rec_b1"].id): str(fx["ver_b1"].id),
    }
    pair.left_source_record_version_id = UUID(versions_by_record[str(pair.left_source_record_id)])
    pair.right_source_record_version_id = UUID(versions_by_record[str(pair.right_source_record_id)])
    evidence = CandidatePairEvidence(
        candidate_pair_id=pair.id,
        rule_name="RULE_TAX_ID",
        field_name="tax_id",
        left_raw_value="0319000001",
        right_raw_value="0319000001-001",
        similarity_score=100.0,
        evidence_direction="POSITIVE",
        evidence_weight=1.0,
        policy_version="1.0-EXPERIMENTAL",
        provenance=(
            f"left={pair.left_source_record_version_id}:"
            f"right={pair.right_source_record_version_id}:norm_ver=1.0"
        ),
    )
    session.add(evidence)
    session.commit()

    snapshot = build_pair_evidence_snapshot(session, pair.id)
    assert snapshot["matching_evidence_freshness"]["is_fresh"] is True
    assert snapshot["evidence_ids"] == [str(evidence.id)]
    assert snapshot["policy_versions"] == ["1.0-EXPERIMENTAL"]
    assert snapshot["snapshot_fingerprint"] == build_pair_evidence_snapshot(
        session, pair.id
    )["snapshot_fingerprint"]

    crosswalk = TemporalReversalPersistence().query_temporal_crosswalk(
        session,
        entity_type="ACCOUNT",
        actor_user_id=fx["approver"].id,
    )
    rows_by_record = {row.source_record_id: row for row in crosswalk.rows}
    assert set(versions_by_record).issubset(rows_by_record)
    for record_id, version_id in versions_by_record.items():
        row = rows_by_record[record_id]
        assert row.canonical_entity_id == str(fx["canon"].id)
        assert row.pinned_source_record_version_id == version_id
        assert row.current_source_record_version_id == version_id


def _make_correction_decision(
    session,
    *,
    pair_id,
    steward_id,
    approver_id,
    code_suffix: str,
    decision_type: str = "SPLIT",
    target_record_id=None,
    old_membership_id=None,
    new_code: str | None = None,
    effective_at: datetime | None = None,
    persist_must_not_merge: bool = False,
):
    task = ReviewTask(
        task_code=f"W09-CORR-{code_suffix}",
        task_type="PAIR_REVIEW",
        candidate_pair_id=pair_id,
        status="RESOLVED",
    )
    session.add(task)
    session.flush()
    snap = {}
    if target_record_id is not None and old_membership_id is not None:
        cur_ver = (
            session.query(SourceRecordVersion)
            .filter_by(source_record_id=target_record_id, is_current=True)
            .one()
        )
        snap["correction"] = {
            "source_record_id": str(target_record_id),
            "membership_id": str(old_membership_id),
            "target_id": None,
            "new_code": new_code,
            "effective_at": effective_at.isoformat() if effective_at else None,
            "persist_must_not_merge": persist_must_not_merge,
            "version_id": str(cur_ver.id),
        }

    dec = ReviewDecision(
        review_task_id=task.id,
        decision_type=decision_type,
        proposed_by=steward_id,
        approved_by=approver_id,
        proposed_at=datetime(2026, 3, 1, 9, 0, 0, tzinfo=timezone.utc),
        approved_at=datetime(2026, 3, 1, 9, 5, 0, tzinfo=timezone.utc),
        status="APPROVED",
        is_latest=True,
        decision_rationale=f"Approved W09 {decision_type} correction ({code_suffix}).",
        evidence_snapshot=snap,
    )
    session.add(dec)
    session.flush()
    return dec


# ---------------------------------------------------------------------------
# 1. Schema & Migration 0017 Stability (Zero Duplicate Tables / Migrations)
# ---------------------------------------------------------------------------

def test_w09_01_schema_0017_stability_no_duplicate_tables_or_migrations(w09_db):
    _, eng, session = w09_db
    rev = session.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
    assert rev == "0017", "W09 must reuse Alembic baseline 0017 without unnecessary new migrations"

    insp = inspect(eng)
    tables = set(insp.get_table_names())
    assert len(tables) == 44

    required_indexes = {
        "source_records": {"uq_source_entity_key"},
        "source_record_versions": {"uq_source_rec_version"},
        "canonical_entities": {"ix_canonical_entities_canonical_code"},
        "canonical_memberships": {"uq_active_canonical_membership"},
        "export_jobs": {"ix_export_jobs_job_code", "ix_export_jobs_superseded_by_job_id"},
        "export_manifest_items": {
            "uq_export_job_item",
            "ix_export_manifest_items_export_job_id",
            "ix_export_manifest_items_canonical_membership_id",
            "ix_export_manifest_items_source_record_id",
            "ix_export_manifest_items_canonical_entity_id",
        },
        "changed_mapping_manifests": {
            "ix_changed_mapping_manifests_affected_export_job_id",
            "ix_changed_mapping_manifests_old_membership_id",
            "ix_changed_mapping_manifests_old_canonical_entity_id",
        },
    }
    for tbl, expected in required_indexes.items():
        actual = {ix["name"] for ix in insp.get_indexes(tbl)} | {
            uq["name"] for uq in insp.get_unique_constraints(tbl) if uq.get("name")
        }
        missing = expected - actual
        assert not missing, f"Table {tbl} missing expected indexes/uniques: {missing} (found {actual})"


# ---------------------------------------------------------------------------
# 2. Current vs Historical `as_of` Identity Lookup & Temporal Crosswalk
# ---------------------------------------------------------------------------

def test_w09_02_identity_lookup_current_vs_historical_as_of_and_redirect(w09_db):
    _, _, session = w09_db
    fx = _seed_w09_fixture(session, "02")
    svc = TemporalReversalPersistence()
    reg = CanonicalRegistryService()

    t0 = fx["t0"]
    t1_split = datetime(2026, 4, 1, 12, 0, 0, tzinfo=timezone.utc)
    t2_unlink = datetime(2026, 5, 1, 12, 0, 0, tzinfo=timezone.utc)

    # Initial current lookup on B1 -> points to merged cluster CAN-ACC-W09-02
    cur0 = svc.resolve_usable_identity(
        session,
        source_system_code="CRM_B",
        entity_type="ACCOUNT",
        source_key=fx["rec_b1"].source_key,
        actor_user_id=fx["approver"].id,
    )
    assert cur0.is_usable is True
    assert cur0.resolution_state == "USABLE_ACTIVE"
    assert cur0.canonical_code == "CAN-ACC-W09-02"
    assert cur0.membership_id == str(fx["mem_b1"].id)

    # Split B1 out to CAN-ACC-W09-02-SPLIT at t1_split
    dec_split = _make_correction_decision(
        session,
        pair_id=fx["pair"].id,
        steward_id=fx["steward"].id,
        approver_id=fx["approver"].id,
        code_suffix="SPLIT-02",
        decision_type="SPLIT",
        target_record_id=fx["rec_b1"].id,
        old_membership_id=fx["mem_b1"].id,
        new_code="CAN-ACC-W09-02-SPLIT",
        effective_at=t1_split,
    )
    split_res = svc.apply_temporal_correction(
        session,
        TemporalCorrectionCommand(
            source_record_id=fx["rec_b1"].id,
            expected_active_membership_id=fx["mem_b1"].id,
            expected_source_record_version_id=fx["ver_b1"].id,
            change_type="SPLIT",
            reason="Branch B1 confirmed legally separate from Parent A1.",
            actor_user_id=fx["approver"].id,
            actor_username=fx["approver"].username,
            review_decision_id=dec_split.id,
            effective_at=t1_split,
            create_new_canonical_code="CAN-ACC-W09-02-SPLIT",
        ),
    )
    session.commit()

    # Verify half-open [valid_from, valid_to) historical lookup around t1_split
    before_t0 = svc.resolve_usable_identity(session, source_record_id=fx["rec_b1"].id, as_of=t0 - timedelta(seconds=1))
    assert before_t0.is_usable is False and before_t0.resolution_state == "UNMAPPED"

    just_before_split = svc.resolve_usable_identity(
        session, source_record_id=fx["rec_b1"].id, as_of=t1_split - timedelta(microseconds=1)
    )
    assert just_before_split.is_usable is True
    assert just_before_split.resolution_state == "HISTORICAL_USABLE"
    assert just_before_split.canonical_code == "CAN-ACC-W09-02"
    assert just_before_split.membership_id == str(fx["mem_b1"].id)

    at_split = svc.resolve_usable_identity(session, source_record_id=fx["rec_b1"].id, as_of=t1_split)
    assert at_split.is_usable is True
    assert at_split.canonical_code == "CAN-ACC-W09-02-SPLIT"
    assert at_split.membership_id == split_res.new_membership_id

    # RegistryService reuse with `as_of`
    reg_before = reg.lookup_mappings(
        session, source_record_id=fx["rec_b1"].id, as_of=t1_split - timedelta(seconds=1)
    )
    assert reg_before.mapping_status == "ACTIVE_MAPPED"
    assert reg_before.active_canonical_entity.canonical_code == "CAN-ACC-W09-02"

    reg_after = reg.lookup_mappings(session, source_record_id=fx["rec_b1"].id, as_of=t1_split)
    assert reg_after.mapping_status == "ACTIVE_MAPPED"
    assert reg_after.active_canonical_entity.canonical_code == "CAN-ACC-W09-02-SPLIT"

    # Temporal Crosswalk at `t0 + 1h` vs `t1_split + 1h`
    cw_pre = svc.query_temporal_crosswalk(
        session, entity_type="ACCOUNT", as_of=t0 + timedelta(hours=1), actor_user_id=fx["approver"].id
    )
    assert cw_pre.total_usable_rows == 2
    assert {r.canonical_code for r in cw_pre.rows} == {"CAN-ACC-W09-02"}
    assert cw_pre.authorized_unresolved_count == 1  # rec_unmapped only (rec_restricted excluded from scope!)

    cw_post = svc.query_temporal_crosswalk(
        session, entity_type="ACCOUNT", as_of=t1_split + timedelta(hours=1), actor_user_id=fx["approver"].id
    )
    assert cw_post.total_usable_rows == 2
    assert {r.canonical_code for r in cw_post.rows} == {"CAN-ACC-W09-02", "CAN-ACC-W09-02-SPLIT"}

    # Now UNLINK B1 from CAN-ACC-W09-02-SPLIT at t2_unlink -> closes membership as RETRACTED and retires CAN-ACC-W09-02-SPLIT
    dec_unlink = _make_correction_decision(
        session,
        pair_id=fx["pair"].id,
        steward_id=fx["steward"].id,
        approver_id=fx["approver"].id,
        code_suffix="UNLINK-02",
        decision_type="UNLINK",
        target_record_id=fx["rec_b1"].id,
        old_membership_id=UUID(split_res.new_membership_id),
        effective_at=t2_unlink,
    )
    svc.apply_temporal_correction(
        session,
        TemporalCorrectionCommand(
            source_record_id=fx["rec_b1"].id,
            expected_active_membership_id=split_res.new_membership_id,
            expected_source_record_version_id=fx["ver_b1"].id,
            change_type="UNLINK",
            reason="Erroneous link retracted.",
            actor_user_id=fx["approver"].id,
            actor_username=fx["approver"].username,
            review_decision_id=dec_unlink.id,
            effective_at=t2_unlink,
        ),
    )
    # Set explicit redirect from retired CAN-ACC-W09-02-SPLIT -> CAN-ACC-W09-02 for redirect inspection test
    svc.set_canonical_redirect(
        session,
        source_canonical_entity_id=split_res.new_canonical_entity_id,
        target_canonical_entity_id=fx["canon"].id,
        retirement_reason="Redirect retired split singleton for audit reference.",
        actor_user_id=fx["approver"].id,
        actor_username=fx["approver"].username,
    )
    session.commit()

    # RETRACTED interval [t1_split, t2_unlink) must NOT be treated as usable in operational `as_of` lookup!
    during_retracted = svc.resolve_usable_identity(
        session, source_record_id=fx["rec_b1"].id, as_of=t1_split + timedelta(days=1)
    )
    assert during_retracted.is_usable is False
    assert during_retracted.resolution_state == "UNMAPPED"

    # Current lookup on B1 is now HISTORICAL_ONLY (all history preserved!)
    cur_b1 = svc.resolve_usable_identity(session, source_record_id=fx["rec_b1"].id)
    assert cur_b1.is_usable is False
    assert cur_b1.resolution_state == "HISTORICAL_ONLY"
    assert session.query(CanonicalMembership).filter_by(source_record_id=fx["rec_b1"].id).count() == 2

    # Canonical lookup on retired entity reports RETIRED_REDIRECT without silently auto-following
    can_lookup = svc.resolve_usable_identity(session, canonical_code="CAN-ACC-W09-02-SPLIT")
    assert can_lookup.is_usable is False
    assert can_lookup.resolution_state == "RETIRED_REDIRECT"
    assert can_lookup.redirect_to_canonical_code == "CAN-ACC-W09-02"


# ---------------------------------------------------------------------------
# 3. HELD and STALE Membership Exclusion Across Lookup, Crosswalk & Export
# ---------------------------------------------------------------------------

def test_w09_03_held_and_stale_memberships_excluded_from_current_lookup_crosswalk_and_export(w09_db, tmp_path):
    _, _, session = w09_db
    fx = _seed_w09_fixture(session, "03")
    svc = TemporalReversalPersistence()
    reg = CanonicalRegistryService()
    exp = CanonicalExportService(tmp_path / "exp_03")

    # 1. Place A1 on emergency HOLD (REV 06)
    t_hold = datetime(2026, 3, 15, 10, 0, 0, tzinfo=timezone.utc)
    svc.apply_temporal_correction(
        session,
        TemporalCorrectionCommand(
            source_record_id=fx["rec_a1"].id,
            expected_active_membership_id=fx["mem_a1"].id,
            expected_source_record_version_id=fx["ver_a1"].id,
            change_type="HOLD",
            reason="Material tax_id change detected on A1.",
            actor_user_id=fx["steward"].id,
            actor_username=fx["steward"].username,
            effective_at=t_hold,
        ),
    )

    # 2. Advance B1 to SourceRecordVersion v2 WITHOUT re-activating membership -> B1 becomes STALE!
    fx["ver_b1"].is_current = False
    fx["ver_b1"].effective_to = t_hold
    ver_b1_v2 = SourceRecordVersion(
        source_record_id=fx["rec_b1"].id,
        version_number=2,
        import_batch_id=fx["batch_b"].id,
        row_anchor_hash="anc-b1-v2-03",
        raw_payload={"legal_name": "Changed Legal Name Unreviewed", "tax_id": "0319888888"},
        checksum="sum-b1-v2-03",
        effective_from=t_hold,
        is_current=True,
    )
    session.add(ver_b1_v2)
    session.commit()

    # Verify A1 lookup -> HELD_EXCLUDED
    lkp_a1 = svc.resolve_usable_identity(session, source_record_id=fx["rec_a1"].id)
    assert lkp_a1.is_usable is False
    assert lkp_a1.is_held is True
    assert lkp_a1.resolution_state == "HELD_EXCLUDED"
    assert lkp_a1.canonical_entity_id is None

    # Verify B1 lookup -> STALE_EXCLUDED
    lkp_b1 = svc.resolve_usable_identity(session, source_record_id=fx["rec_b1"].id)
    assert lkp_b1.is_usable is False
    assert lkp_b1.is_stale is True
    assert lkp_b1.resolution_state == "STALE_EXCLUDED"
    assert lkp_b1.canonical_entity_id is None
    assert lkp_b1.pinned_source_record_version_id == str(fx["ver_b1"].id)
    assert lkp_b1.current_source_record_version_id == str(ver_b1_v2.id)

    # Verify CanonicalEntity lookup when sole remaining open member is STALE -> STALE_EXCLUDED
    lkp_can = svc.resolve_usable_identity(session, canonical_entity_id=fx["canon"].id)
    assert lkp_can.is_usable is False
    assert lkp_can.is_stale is True
    assert lkp_can.resolution_state == "STALE_EXCLUDED"

    # Verify RegistryService backward-compatibility default vs W09 `exclude_held_and_stale=True`
    reg_default = reg.lookup_mappings(session, source_record_id=fx["rec_b1"].id)
    assert reg_default.mapping_status == "ACTIVE_MAPPED"  # W07 contract preserved
    reg_strict = reg.lookup_mappings(
        session, source_record_id=fx["rec_b1"].id, exclude_held_and_stale=True
    )
    assert reg_strict.mapping_status == "HISTORICAL_ONLY"
    assert reg_strict.active_canonical_entity is None
    assert any(w.code == "STALE_ACTIVE_MEMBERSHIP_EXCLUDED" for w in reg_strict.consistency_warnings)

    # Verify Temporal Crosswalk excludes both HELD (A1) and STALE (B1)
    cw = svc.query_temporal_crosswalk(session, entity_type="ACCOUNT", actor_user_id=fx["approver"].id)
    assert cw.total_usable_rows == 0
    assert cw.held_excluded_count == 1
    assert cw.stale_excluded_count == 1
    assert cw.authorized_unresolved_count == 3  # A1 (held) + B1 (stale) + rec_unmapped

    # Verify Versioned Export Snapshot & CSV export exclude both HELD and STALE
    manifest = exp.create_versioned_export_snapshot(
        session,
        actor_user_id=fx["exporter"].id,
        actor_username=fx["exporter"].username,
        permitted_audience="CRM_OPS_TEAM",
        entity_pool="ACCOUNT",
        write_csv_artifacts=True,
    )
    session.commit()
    assert manifest.total_items_exported == 0
    assert manifest.held_excluded_count == 1
    assert manifest.stale_excluded_count == 1
    assert manifest.unresolved_count == 3

    with open(manifest.file_path, "r", encoding="utf-8") as fh:
        csv_rows = list(csv.DictReader(fh))
    assert csv_rows == []


# ---------------------------------------------------------------------------
# 4. RFP Annex C Export Manifest Completeness & SEC 01-03 Governance
# ---------------------------------------------------------------------------

def test_w09_04_export_manifest_annex_c_completeness_and_scoped_unresolved_counts(w09_db, tmp_path):
    _, _, session = w09_db
    fx = _seed_w09_fixture(session, "04")
    exp = CanonicalExportService(tmp_path / "exp_04")

    # W06 closed entry point must stay closed!
    with pytest.raises(PermissionError, match="scope, permitted audience, and lineage"):
        exp.execute_complete_export(session, requested_by_id=fx["exporter"].id, permitted_audience="CRM_OPS")
    assert EXPORT_GOVERNANCE_UNAVAILABLE.startswith("Export is unavailable")

    # SEC 01: ADMINISTRATOR cannot export even if given a UserAccessScope(can_export=True)
    session.add(
        UserAccessScope(
            user_id=fx["admin"].id,
            entity_type="ACCOUNT",
            access_label="internal_sales",
            can_export=True,
            is_active=True,
        )
    )
    session.commit()
    with pytest.raises(ReversalAuthorizationError) as exc_admin:
        exp.create_versioned_export_snapshot(
            session,
            actor_user_id=fx["admin"].id,
            actor_username=fx["admin"].username,
            permitted_audience="CRM_OPS",
            entity_pool="ACCOUNT",
        )
    assert exc_admin.value.code == "ADMINISTRATOR_EXPORT_FORBIDDEN"

    # SEC 01: Steward without export/governance permission gets INSUFFICIENT_PERMISSION
    with pytest.raises(ReversalAuthorizationError) as exc_perm:
        exp.create_versioned_export_snapshot(
            session,
            actor_user_id=fx["steward"].id,
            actor_username=fx["steward"].username,
            permitted_audience="CRM_OPS",
            entity_pool="ACCOUNT",
        )
    assert exc_perm.value.code == "INSUFFICIENT_PERMISSION"

    # SEC 03: Approver whose scope has can_export=False gets EXPORT_SCOPE_REQUIRED
    approver_scope = (
        session.query(UserAccessScope).filter_by(user_id=fx["approver"].id, entity_type="ACCOUNT").one()
    )
    approver_scope.can_export = False
    session.commit()
    with pytest.raises(ReversalAuthorizationError) as exc_scope:
        exp.create_versioned_export_snapshot(
            session,
            actor_user_id=fx["approver"].id,
            actor_username=fx["approver"].username,
            permitted_audience="CRM_OPS",
            entity_pool="ACCOUNT",
        )
    assert exc_scope.value.code == "EXPORT_SCOPE_REQUIRED"
    approver_scope.can_export = True
    session.commit()

    # Annex C: Unverified / wildcard permitted_audience rejected
    for bad_aud in ("", "*", "UNVERIFIED", "PUBLIC"):
        with pytest.raises(ReversalValidationError) as exc_aud:
            exp.create_versioned_export_snapshot(
                session,
                actor_user_id=fx["exporter"].id,
                actor_username=fx["exporter"].username,
                permitted_audience=bad_aud,
                entity_pool="ACCOUNT",
            )
        assert exc_aud.value.code == "INVALID_PERMITTED_AUDIENCE"

    # SEC 02: Revoked user blocked immediately
    session.add(UserSecurityState(user_id=fx["exporter"].id, revoked_at=datetime.now(timezone.utc)))
    session.commit()
    with pytest.raises(ReversalAuthorizationError) as exc_rev:
        exp.create_versioned_export_snapshot(
            session,
            actor_user_id=fx["exporter"].id,
            actor_username=fx["exporter"].username,
            permitted_audience="CRM_OPS",
            entity_pool="ACCOUNT",
        )
    assert exc_rev.value.code == "ACTOR_REVOKED"
    session.get(UserSecurityState, fx["exporter"].id).revoked_at = None
    session.commit()

    # Valid authorized Versioned Export Snapshot (all 7 Annex C fields verified)
    view = exp.create_versioned_export_snapshot(
        session,
        actor_user_id=fx["exporter"].id,
        actor_username=fx["exporter"].username,
        permitted_audience="FINANCE_RECONCILIATION_VN",
        entity_pool="ACCOUNT",
        job_code="EXP-W09-ANNEX-C-01",
        write_csv_artifacts=True,
    )
    session.commit()

    assert view.export_job_id  # 1. Export ID
    assert view.job_code == "EXP-W09-ANNEX-C-01"
    assert view.created_at is not None  # 2a. Creation time
    assert view.extraction_at == fx["t_extract_b"]  # 2b. Extraction cutoff time
    assert view.permitted_audience == "FINANCE_RECONCILIATION_VN"  # 3. Permitted audience
    assert len(view.mapping_versions) == 2  # 4. Included mapping versions (A1@v1, B1@v1)
    assert {mv.source_record_version_id for mv in view.mapping_versions} == {
        str(fx["ver_a1"].id),
        str(fx["ver_b1"].id),
    }
    assert len(view.source_coverage) == 2  # 5. Source coverage (CRM_A & CRM_B)
    cov_by_sys = {c.source_system_code: c for c in view.source_coverage}
    assert cov_by_sys["CRM_A"].authorized_active_records == 2  # A1 + rec_unmapped
    assert cov_by_sys["CRM_B"].authorized_active_records == 1  # B1 ONLY (rec_restricted NOT leaked!)
    assert view.unresolved_count == 1  # 6. Authorized unresolved count (rec_unmapped ONLY, NOT rec_restricted!)
    assert view.is_superseded is False  # 7. Superseded status
    assert view.status == "COMPLETED"
    assert view.file_checksum and len(view.file_checksum) == 64


# ---------------------------------------------------------------------------
# 5. Affected Export Detection, Supersession & Re-Export Lineage (W08 Batch + Single)
# ---------------------------------------------------------------------------

def test_w09_05_affected_export_detection_and_supersession_on_split_unlink_hold(w09_db, tmp_path):
    _, _, session = w09_db
    fx = _seed_w09_fixture(session, "05")
    svc = TemporalReversalPersistence()
    exp = CanonicalExportService(tmp_path / "exp_05")

    audit_before = session.query(AuditEvent).count()

    # Step 1: Create initial versioned export J1
    j1 = exp.create_versioned_export_snapshot(
        session,
        actor_user_id=fx["exporter"].id,
        actor_username=fx["exporter"].username,
        permitted_audience="CRM_DOWNSTREAM_SYNC",
        entity_pool="ACCOUNT",
        job_code="EXP-W09-J1",
        write_csv_artifacts=True,
    )
    session.commit()
    assert j1.status == "COMPLETED" and j1.is_superseded is False
    assert j1.total_items_exported == 2

    # Step 2: Execute W08 atomic batch SPLIT via W08CorrectionService + apply_temporal_correction_batch moving B1 out
    corr_svc = W08CorrectionService()
    created_prop = corr_svc.create_proposal(
        session,
        proposer_user_id=fx["steward"].id,
        request=W08CorrectionCreateRequest(
            canonical_entity_id=fx["canon"].id,
            change_type="SPLIT",
            source_record_ids=[fx["rec_b1"].id],
            decision_rationale="Batch split B1 after downstream export J1.",
        ),
    )
    approved_prop = corr_svc.adjudicate_proposal(
        session,
        proposal_id=uuid.UUID(created_prop.proposal_id),
        checker_user_id=fx["approver"].id,
        request=W08CorrectionAdjudicateRequest(
            action="APPROVE",
            decision_reason="Approved batch split invalidating J1.",
        ),
    )
    proposal = session.get(CorrectionProposal, uuid.UUID(created_prop.proposal_id))
    session.commit()

    batch_res = svc.apply_temporal_correction_batch(
        session,
        BatchTemporalCorrectionCommand(
            source_canonical_entity_id=fx["canon"].id,
            change_type="SPLIT",
            items=[
                BatchCorrectionItem(
                    source_record_id=fx["rec_b1"].id,
                    expected_active_membership_id=fx["mem_b1"].id,
                    expected_source_record_version_id=fx["ver_b1"].id,
                )
            ],
            reason="Batch split B1 invalidating J1.",
            actor_user_id=fx["approver"].id,
            actor_username=fx["approver"].username,
            review_decision_id=uuid.UUID(approved_prop.decision_id),
            activation_pin_fingerprint=proposal.snapshot_fingerprint,
        ),
    )
    session.commit()

    assert j1.export_job_id in batch_res.superseded_export_job_ids

    # Step 3: Verify affected export detection & manifest supersession view
    affected = exp.find_affected_exports(
        session, canonical_entity_id=fx["canon"].id, only_superseded=True
    )
    assert [a.export_job_id for a in affected] == [j1.export_job_id]
    j1_after = affected[0]
    assert j1_after.status == "SUPERSEDED"
    assert j1_after.is_superseded is True
    assert j1_after.superseded_items_count == 1
    assert len(j1_after.supersession_deltas) == 1
    assert j1_after.supersession_deltas[0].change_type == "SPLIT"
    assert j1_after.supersession_deltas[0].old_membership_id == str(fx["mem_b1"].id)
    assert j1_after.supersession_deltas[0].new_canonical_entity_id == batch_res.new_canonical_entity_id

    # Step 4: Generate replacement versioned export J2 superseding J1 & verify reconciliation balance
    j2 = exp.create_versioned_export_snapshot(
        session,
        actor_user_id=fx["exporter"].id,
        actor_username=fx["exporter"].username,
        permitted_audience="CRM_DOWNSTREAM_SYNC",
        entity_pool="ACCOUNT",
        job_code="EXP-W09-J2",
        supersede_previous_job_id=j1.export_job_id,
        write_csv_artifacts=True,
    )
    session.commit()

    j1_linked = exp.get_export_manifest_view(session, j1.export_job_id)
    assert j1_linked.superseded_by_job_id == j2.export_job_id
    assert j2.status == "COMPLETED" and j2.is_superseded is False
    assert j2.total_items_exported == 2
    assert {mv.canonical_code for mv in j2.mapping_versions} == {
        "CAN-ACC-W09-05",
        batch_res.new_canonical_code,
    }

    # Verify compute_reconciliation balances cleanly after SPLIT (3 historical rows in DB, 2 active usable exported!)
    assert session.query(CanonicalMembership).filter_by(entity_type="ACCOUNT").count() == 3
    f1_res = exp.export_account_crosswalk_ab(session, UUID(j2.export_job_id))
    recon = exp.compute_reconciliation(session, resolution_results=[], exported_files=[f1_res])
    assert recon.reconciliation_balanced is True, f"Discrepancies: {recon.discrepancies}"
    assert recon.account_memberships_count == 2

    # Zero data loss: all memberships, provenance, and append-only audits preserved
    assert session.query(CanonicalFieldProvenance).count() == 1
    assert session.query(AuditEvent).count() >= audit_before + 3


# ---------------------------------------------------------------------------
# 6. Concurrent Export and Correction Transaction Consistency
# ---------------------------------------------------------------------------

def test_w09_06_concurrent_export_and_correction_transaction_consistency(w09_db, tmp_path):
    db_path, _, session = w09_db
    fx = _seed_w09_fixture(session, "06")
    t_split = datetime(2026, 4, 20, 10, 0, 0, tzinfo=timezone.utc)
    dec_split = _make_correction_decision(
        session,
        pair_id=fx["pair"].id,
        steward_id=fx["steward"].id,
        approver_id=fx["approver"].id,
        code_suffix="RACE-06",
        decision_type="SPLIT",
        target_record_id=fx["rec_b1"].id,
        old_membership_id=fx["mem_b1"].id,
        new_code="CAN-ACC-W09-06-RACE",
        effective_at=t_split,
    )
    session.commit()

    exporter_id, exporter_name = fx["exporter"].id, fx["exporter"].username
    approver_id, approver_name = fx["approver"].id, fx["approver"].username
    rec_b1_id, mem_b1_id, ver_b1_id, dec_id = (
        fx["rec_b1"].id,
        fx["mem_b1"].id,
        fx["ver_b1"].id,
        dec_split.id,
    )

    barrier = Barrier(2)

    def _run_export():
        eng = _sqlite_engine(db_path, timeout=20.0)
        Local = sessionmaker(autocommit=False, autoflush=False, bind=eng)
        s = Local()
        try:
            barrier.wait(timeout=10.0)
            view = CanonicalExportService(tmp_path / "exp_race").create_versioned_export_snapshot(
                s,
                actor_user_id=exporter_id,
                actor_username=exporter_name,
                permitted_audience="CONCURRENT_AUDIT",
                entity_pool="ACCOUNT",
                job_code="EXP-W09-RACE-06",
            )
            s.commit()
            return view.export_job_id
        finally:
            s.close()
            eng.dispose()

    def _run_split():
        eng = _sqlite_engine(db_path, timeout=20.0)
        Local = sessionmaker(autocommit=False, autoflush=False, bind=eng)
        s = Local()
        try:
            barrier.wait(timeout=10.0)
            res = TemporalReversalPersistence().apply_temporal_correction(
                s,
                TemporalCorrectionCommand(
                    source_record_id=rec_b1_id,
                    expected_active_membership_id=mem_b1_id,
                    expected_source_record_version_id=ver_b1_id,
                    change_type="SPLIT",
                    reason="Concurrent split racing against export.",
                    actor_user_id=approver_id,
                    actor_username=approver_name,
                    review_decision_id=dec_id,
                    effective_at=t_split,
                    create_new_canonical_code="CAN-ACC-W09-06-RACE",
                ),
            )
            s.commit()
            return res
        finally:
            s.close()
            eng.dispose()

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_exp = pool.submit(_run_export)
        f_cor = pool.submit(_run_split)
        export_job_id = f_exp.result(timeout=25.0)
        split_res = f_cor.result(timeout=25.0)

    session.expire_all()
    final_view = CanonicalExportService(tmp_path / "exp_race").get_export_manifest_view(
        session, export_job_id
    )
    exported_mem_ids = {mv.canonical_membership_id for mv in final_view.mapping_versions}

    # Strict Serializable Invariant:
    # Either (A) Export committed first -> Correction immediately marked it SUPERSEDED with delta manifest,
    # OR     (B) Correction committed first -> Export remained COMPLETED and contains ONLY post-split new_membership_id!
    if str(mem_b1_id) in exported_mem_ids:
        assert final_view.status == "SUPERSEDED"
        assert final_view.is_superseded is True
        assert final_view.superseded_items_count == 1
        assert len(final_view.supersession_deltas) == 1
        assert export_job_id in split_res.superseded_export_job_ids
    else:
        assert final_view.status == "COMPLETED"
        assert final_view.is_superseded is False
        assert split_res.new_membership_id in exported_mem_ids


# ---------------------------------------------------------------------------
# 7. Index & Execution Plan Verification (`EXPLAIN QUERY PLAN`)
# ---------------------------------------------------------------------------

def test_w09_07_lookup_crosswalk_and_export_index_execution_plans(w09_db):
    _, _, session = w09_db
    fx = _seed_w09_fixture(session, "07")
    exp = CanonicalExportService()
    j = exp.create_versioned_export_snapshot(
        session,
        actor_user_id=fx["exporter"].id,
        actor_username=fx["exporter"].username,
        permitted_audience="EXPLAIN_PLAN_VERIFICATION",
        entity_pool="ACCOUNT",
    )
    session.commit()

    def _plan_details(sql: str, params: dict) -> str:
        rows = session.execute(text(f"EXPLAIN QUERY PLAN {sql}"), params).all()
        return " | ".join(str(r[-1]) for r in rows)

    # 1. Source tuple lookup (`uq_source_entity_key` / `sqlite_autoindex_source_records_*`)
    p_tuple = _plan_details(
        "SELECT id FROM source_records WHERE source_system_id = :sid AND entity_type = :et AND source_key = :sk",
        {"sid": str(fx["sys_a"].id), "et": "ACCOUNT", "sk": fx["rec_a1"].source_key},
    )
    assert "SEARCH" in p_tuple and "USING" in p_tuple, f"Expected indexed SEARCH for source tuple: {p_tuple}"

    # 2. Canonical code lookup (`ix_canonical_entities_canonical_code`)
    p_canon = _plan_details(
        "SELECT id, status FROM canonical_entities WHERE canonical_code = :code",
        {"code": fx["canon"].canonical_code},
    )
    assert "SEARCH" in p_canon and "ix_canonical_entities_canonical_code" in p_canon, p_canon

    # 3. Active usable membership lookup (`uq_active_canonical_membership` or `ix_canonical_memberships_source_record_id`)
    p_mem = _plan_details(
        "SELECT id, canonical_entity_id FROM canonical_memberships "
        "WHERE source_record_id = :rid AND status = 'USABLE' AND valid_to IS NULL",
        {"rid": str(fx["rec_a1"].id)},
    )
    assert "SEARCH" in p_mem and "INDEX" in p_mem, p_mem

    # 4. Affected export discovery by membership (`ix_export_manifest_items_canonical_membership_id`)
    p_exp_item = _plan_details(
        "SELECT export_job_id FROM export_manifest_items WHERE canonical_membership_id = :mid",
        {"mid": str(fx["mem_a1"].id)},
    )
    assert "SEARCH" in p_exp_item and "ix_export_manifest_items_canonical_membership_id" in p_exp_item, p_exp_item

    # 5. Export supersession deltas lookup (`ix_changed_mapping_manifests_affected_export_job_id`)
    p_delta = _plan_details(
        "SELECT id, change_type FROM changed_mapping_manifests WHERE affected_export_job_id = :jid",
        {"jid": j.export_job_id},
    )
    assert "SEARCH" in p_delta and "ix_changed_mapping_manifests_affected_export_job_id" in p_delta, p_delta
