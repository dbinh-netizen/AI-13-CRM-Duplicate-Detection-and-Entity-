"""W08 Temporal Reversal Persistence, Canonical ID Lifecycle, Concurrency & RFP Governance Test Suite.

Covers every required W08 & SongNhat RFP verification scenario:
1. Migration upgrade & reversibility (0015 -> 0016 -> 0015 -> 0016) preserving history, 22 SQLite triggers,
   and lossless downgrade preflight guard refusing DROP TABLE when `changed_mapping_manifests` has rows.
2. Temporal reversal SPLIT & UNLINK: closes old membership, creates new membership, invalidates departed
   `CanonicalField` provenance (`is_current=False`), retires/splits zero-member CanonicalEntity, invalidates
   dependent exports, writes `ChangedMappingManifest`, and blocks physical deletion of membership history.
3. Canonical ID lifecycle: uniqueness, immutability of `canonical_code`/`entity_type`, non-reuse of
   RETIRED/SPLIT IDs, blocking USABLE membership attachment to non-ACTIVE entities, no physical deletion,
   no self-redirect, no 2-node/3-node redirect cycles, and mandatory explicit target canonical ID.
4. Concurrent correction (2 independent threads on file-backed SQLite): zero conflicting memberships.
5. Overlapping interval rejection & bidirectional `DAT 03` incomplete run/source guards at DB trigger level.
6. Duplicate activation / correction idempotency (zero duplicate changes).
7. Transaction failure & savepoint rollback (zero orphan entities/memberships/manifests/audits).
8. Stale mapping & stale source version guard.
9. Historical point-in-time query (`query_membership_as_of`, `usable_only=True/False`) & full entity history.
10. Emergency `HOLD` without `review_decision_id` (`REV 06`, Annex A Figure 3).
11. RBAC no-admin-write (`SEC 01`), immediate revocation via `user_security_states` (`SEC 02`),
    combined-cluster `access_label` / `user_access_scopes` enforcement (`SEC 03`), and Maker-Checker
    no self-execution (`REV 03`).
12. Cluster distinctness (`MUST_NOT_MERGE`) & conflicting identifier (`same_entity_blocked`) rechecks
    plus `persist_must_not_merge=True` (`MAT 05`, `MAT 06`, `MAT 07`).
13. Typed `EntityRelationship` temporal reversal (`HOLD`/`UNLINK`) & physical delete trigger protection (`REV 02`).
"""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Barrier
import uuid
from dataclasses import replace

import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm import sessionmaker

from backend.canonical.reversal_persistence import (
    ReversalAuthorizationError,
    ReversalConflictError,
    ReversalStaleMappingError,
    ReversalValidationError,
    TemporalCorrectionCommand,
    TemporalReversalPersistence,
)
from backend.models import (
    AuditEvent,
    CandidatePair,
    CanonicalEntity,
    CanonicalField,
    CanonicalFieldProvenance,
    CanonicalMembership,
    ChangedMappingManifest,
    EntityRelationship,
    ExportJob,
    ExportManifestItem,
    ImportBatch,
    MatchingRun,
    PairDecisionConstraint,
    ReviewDecision,
    ReviewTask,
    Role,
    RunSource,
    SourceRecord,
    SourceRecordVersion,
    SourceSystem,
    User,
    UserAccessScope,
    UserRole,
    UserSecurityState,
)


def _sqlite_engine(db_path: Path, *, timeout: float = 10.0):
    eng = create_engine(
        f"sqlite:///{db_path.as_posix()}",
        connect_args={"check_same_thread": False, "timeout": timeout},
    )

    @event.listens_for(eng, "connect")
    def _fk_on(dbapi_conn, _):
        dbapi_conn.execute("PRAGMA foreign_keys = ON")

    return eng


@pytest.fixture
def w08_db(tmp_path, sqlite_migrate):
    db_path = tmp_path / "w08_reversal.db"
    sqlite_migrate(db_path, "head", foreign_keys=True)
    eng = _sqlite_engine(db_path)
    Session = sessionmaker(autocommit=False, autoflush=False, bind=eng)
    session = Session()
    try:
        yield db_path, eng, session
    finally:
        session.close()
        eng.dispose()


def _seed_baseline_active_mapping(session, suffix="01", *, new_code=None, month=5, prohibit_merge=False, stale=False):
    """Seed users, source record + version, approved decision, active canonical entity + membership + field + export."""
    t0 = datetime(2026, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
    steward_role = session.query(Role).filter_by(role_code="DATA_STEWARD").first()
    approver_role = session.query(Role).filter_by(role_code="APPROVER").first()

    steward = User(
        username=f"steward_w08_{suffix}",
        email=f"steward_w08_{suffix}@songnhat.vn",
        password_hash="hash",
        full_name="Steward W08",
    )
    approver = User(
        username=f"approver_w08_{suffix}",
        email=f"approver_w08_{suffix}@songnhat.vn",
        password_hash="hash",
        full_name="Approver W08",
    )
    session.add_all([steward, approver])
    session.flush()
    session.add_all([
        UserRole(user_id=steward.id, role_id=steward_role.id),
        UserRole(user_id=approver.id, role_id=approver_role.id),
    ])

    sys_a = session.query(SourceSystem).filter_by(source_code="CRM_A").first()
    batch = ImportBatch(
        batch_code=f"W08-B-{suffix}",
        source_system_id=sys_a.id,
        batch_type="FULL",
        file_name=f"w08_{suffix}.csv",
        file_checksum=f"chk-w08-{suffix}-{uuid.uuid4().hex[:8]}",
        file_size_bytes=512,
        total_rows_received=1,
        total_rows_valid=1,
        status="COMPLETED",
    )
    session.add(batch)
    session.flush()

    rec = SourceRecord(
        source_system_id=sys_a.id,
        entity_type="ACCOUNT",
        source_key=f"W08-ACC-{suffix}",
        import_batch_id=batch.id,
        entity_level="company",
        record_payload={"legal_name": f"Cong ty Song Nhat {suffix}", "tax_id": "0310000001"},
        status="ACTIVE",
    )
    rec_peer = SourceRecord(
        source_system_id=sys_a.id,
        entity_type="ACCOUNT",
        source_key=f"W08-ACC-PEER-{suffix}",
        import_batch_id=batch.id,
        entity_level="company",
        record_payload={"legal_name": f"Cong ty Peer {suffix}", "tax_id": "0310000002"},
        status="ACTIVE",
    )
    session.add_all([rec, rec_peer])
    session.flush()

    ver = SourceRecordVersion(
        source_record_id=rec.id,
        version_number=1,
        import_batch_id=batch.id,
        row_anchor_hash=f"anchor-{suffix}",
        raw_payload=dict(rec.record_payload),
        checksum=f"sum-{suffix}",
        effective_from=t0,
        is_current=True,
    )
    ver_peer = SourceRecordVersion(
        source_record_id=rec_peer.id,
        version_number=1,
        import_batch_id=batch.id,
        row_anchor_hash=f"anchor-peer-{suffix}",
        raw_payload=dict(rec_peer.record_payload),
        checksum=f"sum-peer-{suffix}",
        effective_from=t0,
        is_current=True,
    )
    run = MatchingRun(run_code=f"W08-RUN-{suffix}", entity_pool="ACCOUNT", status="COMPLETED")
    session.add_all([ver, ver_peer, run])
    session.flush()

    left_id, right_id = sorted([rec.id, rec_peer.id], key=str)
    pair = CandidatePair(
        matching_run_id=run.id,
        left_source_record_id=left_id,
        right_source_record_id=right_id,
        entity_type="ACCOUNT",
        total_score=90.0,
        decision_tier="HIGH_CONFIDENCE",
        proposed_category="SAME_ENTITY",
    )
    session.add(pair)
    session.flush()

    task_corr = ReviewTask(
        task_code=f"W08-TASK-{suffix}",
        task_type="PAIR_REVIEW",
        candidate_pair_id=pair.id,
        status="RESOLVED",
    )
    session.add(task_corr)
    session.flush()

    dec_corr = ReviewDecision(
        review_task_id=task_corr.id,
        decision_type="SAME_ENTITY",
        proposed_by=steward.id,
        approved_by=approver.id,
        proposed_at=t0,
        approved_at=t0 + timedelta(minutes=5),
        status="APPROVED",
        decision_rationale="Verified branch vs parent distinct legal entities.",
        evidence_snapshot={"source_key": rec.source_key, "version_id": str(ver.id)},
    )
    session.add(dec_corr)
    session.flush()

    canon = CanonicalEntity(
        canonical_code=f"CAN-ACC-W08-{suffix}",
        entity_type="ACCOUNT",
        status="ACTIVE",
        created_by=approver.id,
    )
    session.add(canon)
    session.flush()

    mem = CanonicalMembership(
        canonical_entity_id=canon.id,
        source_record_id=rec.id,
        source_record_version_id=ver.id,
        entity_type="ACCOUNT",
        valid_from=t0,
        valid_to=None,
        status="USABLE",
        review_decision_id=dec_corr.id,
    )
    field = CanonicalField(
        canonical_entity_id=canon.id,
        field_name="legal_name",
        field_value=f"Cong ty Song Nhat {suffix}",
        precedence_rule="SOURCE_PRIORITY",
        valid_from=t0,
        is_current=True,
    )
    session.add_all([mem, field])
    session.flush()

    correction_task = ReviewTask(
        task_code=f"W08-CORR-{suffix}", task_type="PAIR_REVIEW", candidate_pair_id=pair.id, status="RESOLVED"
    )
    session.add(correction_task)
    session.flush()
    approval = ReviewDecision(
        review_task_id=correction_task.id, decision_type="SPLIT" if new_code else "UNLINK",
        proposed_by=steward.id, approved_by=approver.id, proposed_at=t0 + timedelta(minutes=6),
        approved_at=t0 + timedelta(minutes=8), status="APPROVED",
        decision_rationale="Independent approval for a specific correction.",
        evidence_snapshot={"correction": {
            "source_record_id": str(rec.id), "membership_id": str(mem.id),
            "version_id": str(uuid.uuid4() if stale else ver.id),
            "new_code": new_code, "target_id": None, "persist_must_not_merge": prohibit_merge,
            "effective_at": datetime(2026, month, 1, tzinfo=timezone.utc).isoformat(),
        }},
    )
    session.add(approval)
    session.flush()

    prov = CanonicalFieldProvenance(
        canonical_field_id=field.id,
        source_record_id=rec.id,
        source_record_version_id=ver.id,
        source_field_name="legal_name",
        provenance_type="DIRECT_SOURCE",
    )
    session.add(prov)
    session.flush()

    export_job = ExportJob(
        job_code=f"EXP-W08-{suffix}",
        export_type="CROSSWALK_CSV",
        status="COMPLETED",
        permitted_audience="internal_sales",
        requested_by=approver.id,
        total_items_exported=1,
    )
    session.add(export_job)
    session.flush()

    export_item = ExportManifestItem(
        export_job_id=export_job.id,
        canonical_membership_id=mem.id,
        source_record_id=rec.id,
        canonical_entity_id=canon.id,
        is_superseded=False,
    )
    session.add(export_item)
    session.commit()

    return {
        "t0": t0,
        "steward": steward,
        "approver": approver,
        "batch": batch,
        "record": rec,
        "peer_record": rec_peer,
        "version": ver,
        "peer_version": ver_peer,
        "run": run,
        "pair": pair,
        "decision": approval,
        "canonical": canon,
        "membership": mem,
        "field": field,
        "provenance": prov,
        "export_job": export_job,
        "export_item": export_item,
    }


def test_w08_01_migration_0016_roundtrip_preserves_history_triggers_and_downgrade_guard(
    tmp_path, sqlite_migrate
):
    """0015 -> 0016 -> 0015 -> 0016 preserves all 22 SQLite triggers and refuses lossy downgrade."""
    db_path = tmp_path / "w08_mig.db"
    sqlite_migrate(db_path, "0015", foreign_keys=True)
    sqlite_migrate(db_path, "0016", foreign_keys=True)
    sqlite_migrate(db_path, "0015", downgrade=True, foreign_keys=True)
    sqlite_migrate(db_path, "0016", foreign_keys=True)

    eng = _sqlite_engine(db_path)
    Session = sessionmaker(autocommit=False, autoflush=False, bind=eng)
    try:
        with eng.connect() as conn:
            assert conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == "0016"
            triggers = {
                r[0] for r in conn.execute(text("SELECT name FROM sqlite_master WHERE type='trigger'"))
            }
            expected = {
                "trg_audit_events_no_delete",
                "trg_audit_events_no_update",
                "trg_review_decisions_no_delete",
                "trg_review_decisions_no_update",
                "trg_source_record_versions_immutable_raw",
                "trg_source_records_immutable_raw",
                "trg_prevent_membership_temporal_overlap_insert",
                "trg_prevent_membership_temporal_overlap_update",
                "trg_prevent_canonical_entity_delete",
                "trg_prevent_canonical_id_mutation",
                "trg_prevent_canonical_id_reactivation",
                "trg_prevent_canonical_redirect_cycle",
                "trg_prevent_usable_membership_on_inactive_canonical_insert",
                "trg_prevent_usable_membership_on_inactive_canonical_update",
                "trg_prevent_membership_physical_delete",
                "trg_prevent_relationship_physical_delete",
                "trg_prevent_incomplete_run_complete",
                "trg_prevent_incomplete_run_complete_insert",
                "trg_prevent_incomplete_source_on_completed_run_insert",
                "trg_prevent_incomplete_source_on_completed_run_update",
            }
            expected.update({"trg_prevent_inactive_with_open_membership", "trg_prevent_canonical_redirect_cycle_insert"})
            assert expected.issubset(triggers)
            assert "changed_mapping_manifests" in {
                r[0] for r in conn.execute(text("SELECT name FROM sqlite_master WHERE type='table'"))
            }

        # Populate a manifest row and verify downgrade preflight refuses dropping history
        with Session() as s:
            fx = _seed_baseline_active_mapping(s, suffix="DG")
            TemporalReversalPersistence().apply_temporal_correction(
                s,
                TemporalCorrectionCommand(
                    source_record_id=fx["record"].id,
                    expected_active_membership_id=fx["membership"].id,
                    change_type="HOLD",
                    reason="Material evidence changed during re-ingest",
                    actor_user_id=fx["steward"].id,
                    actor_username=fx["steward"].username,
                    effective_at=datetime(2026, 2, 1, tzinfo=timezone.utc),
                ),
            )
            s.commit()

        eng.dispose()
        with pytest.raises(RuntimeError, match="changed_mapping_manifests contains 1 row"):
            sqlite_migrate(db_path, "0015", downgrade=True, foreign_keys=True)

        eng = _sqlite_engine(db_path)
        with eng.connect() as conn:
            assert conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == "0016"
            assert conn.execute(text("SELECT COUNT(*) FROM changed_mapping_manifests")).scalar_one() == 1
    finally:
        eng.dispose()


def test_w08_02_temporal_split_preserves_history_invalidates_field_and_supersedes_export(w08_db):
    """SPLIT closes old membership, creates new membership, invalidates departed CanonicalField, retires empty old entity & supersedes export."""
    _, _, session = w08_db
    fx = _seed_baseline_active_mapping(session, suffix="SPLIT", new_code="CAN-ACC-W08-SPLIT-NEW", month=6)
    svc = TemporalReversalPersistence()
    t_split = datetime(2026, 6, 1, 0, 0, 0, tzinfo=timezone.utc)

    # Must refuse if no explicit target canonical ID / new code is provided
    with pytest.raises(ReversalValidationError, match="never auto-selects"):
        svc.apply_temporal_correction(
            session,
            TemporalCorrectionCommand(
                source_record_id=fx["record"].id,
                review_decision_id=fx["decision"].id,
                expected_active_membership_id=fx["membership"].id,
                change_type="SPLIT",
                reason="Split branch into separate canonical entity",
                actor_user_id=fx["approver"].id,
                actor_username=fx["approver"].username,
                effective_at=t_split,
            ),
        )

    res = svc.apply_temporal_correction(
        session,
        TemporalCorrectionCommand(
            source_record_id=fx["record"].id,
            review_decision_id=fx["decision"].id,
            expected_active_membership_id=fx["membership"].id,
            expected_source_record_version_id=fx["version"].id,
            change_type="SPLIT",
            reason="Approved split of branch into distinct canonical entity",
            actor_user_id=fx["approver"].id,
            actor_username=fx["approver"].username,
            effective_at=t_split,
            create_new_canonical_code="CAN-ACC-W08-SPLIT-NEW",
        ),
    )
    session.commit()

    assert not res.idempotent_replay
    assert res.new_canonical_entity_id is not None
    assert res.new_membership_id is not None
    assert str(fx["export_job"].id) in res.superseded_export_job_ids
    assert str(fx["field"].id) in res.invalidated_canonical_field_ids
    assert res.old_canonical_entity_status == "SPLIT"
    assert res.audit_event_id is not None

    # Verify old membership closed (not deleted!) & new membership open with exact provenance
    old_mem = session.get(CanonicalMembership, fx["membership"].id)
    new_mem = session.get(CanonicalMembership, uuid.UUID(res.new_membership_id))
    assert old_mem.status == "SUPERSEDED"
    assert old_mem.valid_to.replace(tzinfo=timezone.utc) == t_split
    assert new_mem.status == "USABLE"
    assert new_mem.valid_from.replace(tzinfo=timezone.utc) == t_split
    assert new_mem.valid_to is None
    assert new_mem.source_record_version_id == fx["version"].id
    assert new_mem.review_decision_id == fx["decision"].id

    # Verify departed record's CanonicalField marked non-current while preserving history (REV 04)
    session.refresh(fx["field"])
    assert fx["field"].is_current is False
    assert fx["field"].valid_to.replace(tzinfo=timezone.utc) == t_split

    # Verify emptied old CanonicalEntity transitioned to SPLIT so its ID cannot be reused (REV 05)
    session.refresh(fx["canonical"])
    assert fx["canonical"].status == "SPLIT"
    assert fx["canonical"].retired_at.replace(tzinfo=timezone.utc) == t_split

    # Verify dependent export invalidated
    session.refresh(fx["export_job"])
    session.refresh(fx["export_item"])
    assert fx["export_job"].status == "SUPERSEDED"
    assert fx["export_item"].is_superseded is True

    # Historical point-in-time query (before split vs after split)
    snap_before = svc.query_membership_as_of(session, fx["record"].id, datetime(2026, 3, 1, tzinfo=timezone.utc))
    snap_after = svc.query_membership_as_of(session, fx["record"].id, datetime(2026, 7, 1, tzinfo=timezone.utc))
    assert snap_before.canonical_entity_id == str(fx["canonical"].id)
    assert snap_after.canonical_entity_id == res.new_canonical_entity_id

    # Entity history returns preserved canonical field + manifest + append-only audit
    hist = svc.query_entity_history(session, fx["canonical"].id)
    assert len(hist["canonical_fields"]) == 1
    assert len(hist["changed_mapping_manifests"]) == 1
    assert len(hist["audit_events"]) == 1

    # Physical deletion of membership history is blocked by 0016 DB trigger
    with pytest.raises(IntegrityError):
        session.execute(text("DELETE FROM canonical_memberships WHERE id = :id"), {"id": str(old_mem.id)})
    session.rollback()


def test_w08_03_duplicate_activation_is_idempotent(w08_db):
    """Re-running the exact same correction command returns idempotently without duplicate rows."""
    _, _, session = w08_db
    fx = _seed_baseline_active_mapping(session, suffix="IDEM")
    svc = TemporalReversalPersistence()
    cmd = TemporalCorrectionCommand(
        source_record_id=fx["record"].id,
        review_decision_id=fx["decision"].id,
        expected_active_membership_id=fx["membership"].id,
        change_type="UNLINK",
        reason="Approved unlink",
        actor_user_id=fx["approver"].id,
        actor_username=fx["approver"].username,
        effective_at=datetime(2026, 5, 1, tzinfo=timezone.utc),
    )

    first = svc.apply_temporal_correction(session, cmd)
    session.commit()
    audits_after_first = session.query(AuditEvent).count()

    second = svc.apply_temporal_correction(session, cmd)
    session.commit()

    assert not first.idempotent_replay
    assert second.idempotent_replay
    assert second.manifest_ids == first.manifest_ids
    assert session.query(AuditEvent).count() == audits_after_first


def test_w08_04_stale_mapping_and_stale_source_version_blocked(w08_db):
    """Stale expected membership ID or stale SourceRecordVersion is rejected without mutation."""
    _, _, session = w08_db
    fx = _seed_baseline_active_mapping(session, suffix="STALE")
    svc = TemporalReversalPersistence()

    # 1. Wrong expected_active_membership_id
    with pytest.raises(ReversalStaleMappingError, match="STALE_ACTIVE_MEMBERSHIP|does not match"):
        svc.apply_temporal_correction(
            session,
            TemporalCorrectionCommand(
                source_record_id=fx["record"].id,
                review_decision_id=fx["decision"].id,
                expected_active_membership_id=uuid.uuid4(),
                change_type="UNLINK",
                reason="Stale membership test",
                actor_user_id=fx["approver"].id,
                actor_username=fx["approver"].username,
                effective_at=datetime(2026, 5, 1, tzinfo=timezone.utc),
            ),
        )

    # 2. Stale expected_source_record_version_id after version advances
    fx["version"].is_current = False
    v2 = SourceRecordVersion(
        source_record_id=fx["record"].id,
        version_number=2,
        import_batch_id=fx["batch"].id,
        row_anchor_hash="anchor-v2",
        raw_payload={"legal_name": "Updated Name"},
        checksum="sum-v2",
        effective_from=datetime(2026, 2, 1, tzinfo=timezone.utc),
        is_current=True,
    )
    session.add(v2)
    session.commit()

    with pytest.raises(ReversalStaleMappingError, match="stale"):
        svc.apply_temporal_correction(
            session,
            TemporalCorrectionCommand(
                source_record_id=fx["record"].id,
                review_decision_id=fx["decision"].id,
                expected_active_membership_id=fx["membership"].id,
                expected_source_record_version_id=fx["version"].id,
                change_type="UNLINK",
                reason="Stale version test",
                actor_user_id=fx["approver"].id,
                actor_username=fx["approver"].username,
                effective_at=datetime(2026, 5, 1, tzinfo=timezone.utc),
            ),
        )


def test_w08_05_transaction_failure_rolls_back_completely(w08_db, monkeypatch):
    """Simulated mid-transaction failure leaves zero orphan canonical entities, memberships, or manifests."""
    _, _, session = w08_db
    fx = _seed_baseline_active_mapping(session, suffix="RB", new_code="CAN-ACC-W08-ORPHAN")
    svc = TemporalReversalPersistence()

    entities_before = session.query(CanonicalEntity).count()
    memberships_before = session.query(CanonicalMembership).count()
    manifests_before = session.query(ChangedMappingManifest).count()
    audits_before = session.query(AuditEvent).count()

    def _boom(*args, **kwargs):
        raise RuntimeError("Simulated mid-tx audit write crash")

    monkeypatch.setattr(svc, "_append_audit_event", _boom)

    with pytest.raises(RuntimeError, match="Simulated mid-tx"):
        svc.apply_temporal_correction(
            session,
            TemporalCorrectionCommand(
                source_record_id=fx["record"].id,
                review_decision_id=fx["decision"].id,
                expected_active_membership_id=fx["membership"].id,
                change_type="SPLIT",
                reason="Rollback test",
                actor_user_id=fx["approver"].id,
                actor_username=fx["approver"].username,
                effective_at=datetime(2026, 5, 1, tzinfo=timezone.utc),
                create_new_canonical_code="CAN-ACC-W08-ORPHAN",
            ),
        )

    assert session.query(CanonicalEntity).count() == entities_before
    assert session.query(CanonicalMembership).count() == memberships_before
    assert session.query(ChangedMappingManifest).count() == manifests_before
    assert session.query(AuditEvent).count() == audits_before
    assert session.get(CanonicalMembership, fx["membership"].id).status == "USABLE"


def test_w08_06_canonical_id_non_reuse_immutability_and_redirect_cycle_prevention(w08_db):
    """Blocks retired ID reactivation, canonical_code mutation, USABLE link on retired ID, delete & cycles."""
    _, _, session = w08_db
    fx = _seed_baseline_active_mapping(session, suffix="CYC")
    svc = TemporalReversalPersistence()

    e1 = CanonicalEntity(canonical_code="CAN-ACC-CYC-1", entity_type="ACCOUNT", status="ACTIVE")
    e2 = CanonicalEntity(canonical_code="CAN-ACC-CYC-2", entity_type="ACCOUNT", status="ACTIVE")
    e3 = CanonicalEntity(canonical_code="CAN-ACC-CYC-3", entity_type="ACCOUNT", status="ACTIVE")
    session.add_all([e1, e2, e3])
    session.commit()

    # Cannot retire/redirect an entity that still has open active USABLE memberships
    with pytest.raises(ReversalConflictError, match="active USABLE membership"):
        svc.set_canonical_redirect(
            session,
            source_canonical_entity_id=fx["canonical"].id,
            target_canonical_entity_id=e1.id,
            retirement_reason="Premature redirect attempt",
            actor_user_id=fx["approver"].id,
            actor_username=fx["approver"].username,
        )

    # e1 -> e2 -> e3 valid
    svc.set_canonical_redirect(
        session,
        source_canonical_entity_id=e1.id,
        target_canonical_entity_id=e2.id,
        retirement_reason="Merged into e2",
        actor_user_id=fx["approver"].id,
        actor_username=fx["approver"].username,
    )
    svc.set_canonical_redirect(
        session,
        source_canonical_entity_id=e2.id,
        target_canonical_entity_id=e3.id,
        retirement_reason="Merged into e3",
        actor_user_id=fx["approver"].id,
        actor_username=fx["approver"].username,
    )
    session.commit()

    # 3-node cycle e3 -> e1 blocked at persistence layer
    with pytest.raises(ReversalConflictError, match="cycle"):
        svc.set_canonical_redirect(
            session,
            source_canonical_entity_id=e3.id,
            target_canonical_entity_id=e1.id,
            retirement_reason="Cycle attempt",
            actor_user_id=fx["approver"].id,
            actor_username=fx["approver"].username,
        )

    # 3-node cycle ALSO blocked directly at DB trigger level
    with pytest.raises(IntegrityError):
        session.execute(
            text("UPDATE canonical_entities SET redirect_to_canonical_id = :t WHERE id = :s"),
            {"t": str(e1.id), "s": str(e3.id)},
        )
    session.rollback()

    # Retired ID cannot be reactivated back to ACTIVE (DB trigger)
    with pytest.raises(IntegrityError):
        session.execute(
            text("UPDATE canonical_entities SET status = 'ACTIVE' WHERE id = :id"),
            {"id": str(e1.id)},
        )
    session.rollback()

    # canonical_code is immutable (DB trigger)
    with pytest.raises(IntegrityError):
        session.execute(
            text("UPDATE canonical_entities SET canonical_code = 'CAN-ACC-MUTATED' WHERE id = :id"),
            {"id": str(e3.id)},
        )
    session.rollback()

    # Attaching a USABLE membership onto RETIRED e1 is blocked directly at DB trigger level
    session.add(
        CanonicalMembership(
            canonical_entity_id=e1.id,
            source_record_id=fx["peer_record"].id,
            source_record_version_id=fx["peer_version"].id,
            entity_type="ACCOUNT",
            valid_from=fx["t0"],
            valid_to=None,
            status="USABLE",
        )
    )
    with pytest.raises(IntegrityError):
        session.flush()
    session.rollback()

    # Canonical entity row cannot be physically deleted (DB trigger)
    with pytest.raises(IntegrityError):
        session.execute(
            text("DELETE FROM canonical_entities WHERE id = :id"),
            {"id": str(e1.id)},
        )
    session.rollback()


def test_w08_07_concurrent_correction_produces_no_conflicting_memberships(w08_db):
    """Two concurrent threads racing to split the same active membership never create conflicting links."""
    db_path, _, session = w08_db
    fx = _seed_baseline_active_mapping(session, suffix="CONC", new_code="CAN-ACC-CONC-WIN1", month=6)

    sys_a = session.query(SourceSystem).filter_by(source_code="CRM_A").first()
    rec_x = SourceRecord(
        source_system_id=sys_a.id,
        entity_type="ACCOUNT",
        source_key="W08-CONC-X",
        import_batch_id=fx["batch"].id,
        status="ACTIVE",
    )
    session.add(rec_x)
    session.flush()
    left_id, right_id = sorted([fx["record"].id, rec_x.id], key=str)
    pair2 = CandidatePair(
        matching_run_id=fx["run"].id,
        left_source_record_id=left_id,
        right_source_record_id=right_id,
        entity_type="ACCOUNT",
        total_score=80.0,
        decision_tier="REVIEW",
        proposed_category="DISTINCT",
    )
    session.add(pair2)
    session.flush()
    task2 = ReviewTask(task_code="W08-TASK-CONC-2", task_type="PAIR_REVIEW", candidate_pair_id=pair2.id, status="RESOLVED")
    session.add(task2)
    session.flush()
    dec2 = ReviewDecision(
        review_task_id=task2.id,
        decision_type="SPLIT",
        proposed_by=fx["steward"].id,
        approved_by=fx["approver"].id,
        proposed_at=fx["t0"],
        approved_at=fx["t0"] + timedelta(minutes=10),
        status="APPROVED",
        evidence_snapshot={"correction": dict(fx["decision"].evidence_snapshot["correction"],
                                              new_code="CAN-ACC-CONC-WIN2")},
        decision_rationale="Competing concurrent correction",
    )
    session.add(dec2)
    session.commit()

    rec_id = fx["record"].id
    mem_id = fx["membership"].id
    approver_id = fx["approver"].id
    approver_name = fx["approver"].username
    d1_id, d2_id = fx["decision"].id, dec2.id
    barrier = Barrier(2)

    def _worker(decision_id, new_code):
        eng = _sqlite_engine(db_path, timeout=15.0)
        LocalSession = sessionmaker(autocommit=False, autoflush=False, bind=eng)
        svc = TemporalReversalPersistence()
        try:
            with LocalSession() as s:
                barrier.wait(timeout=10)
                try:
                    svc.apply_temporal_correction(
                        s,
                        TemporalCorrectionCommand(
                            source_record_id=rec_id,
                            review_decision_id=decision_id,
                            expected_active_membership_id=mem_id,
                            change_type="SPLIT",
                            reason=f"Concurrent split {new_code}",
                            actor_user_id=approver_id,
                            actor_username=approver_name,
                            effective_at=datetime(2026, 6, 1, tzinfo=timezone.utc),
                            create_new_canonical_code=new_code,
                        ),
                    )
                    s.commit()
                    return "committed"
                except (ReversalStaleMappingError, ReversalConflictError) as exc:
                    s.rollback()
                    return exc.code
        finally:
            eng.dispose()

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(_worker, d1_id, "CAN-ACC-CONC-WIN1")
        f2 = pool.submit(_worker, d2_id, "CAN-ACC-CONC-WIN2")
        outcomes = [f1.result(timeout=30), f2.result(timeout=30)]

    assert outcomes.count("committed") == 1
    assert len([o for o in outcomes if o != "committed"]) == 1

    active = session.query(CanonicalMembership).filter_by(
        source_record_id=rec_id, status="USABLE", valid_to=None
    ).all()
    assert len(active) == 1


def test_w08_08_overlapping_interval_and_incomplete_run_blocked_bidirectionally(w08_db):
    """Overlapping USABLE interval and incomplete MatchingRun/RunSource combinations are blocked."""
    _, _, session = w08_db
    fx = _seed_baseline_active_mapping(session, suffix="OVL")

    # 1. Overlapping USABLE membership rejected by 0014 trigger
    other_canon = CanonicalEntity(canonical_code="CAN-ACC-W08-OVL-2", entity_type="ACCOUNT", status="ACTIVE")
    session.add(other_canon)
    session.flush()
    session.add(
        CanonicalMembership(
            canonical_entity_id=other_canon.id,
            source_record_id=fx["record"].id,
            source_record_version_id=fx["version"].id,
            entity_type="ACCOUNT",
            valid_from=datetime(2026, 3, 1, tzinfo=timezone.utc),
            valid_to=datetime(2026, 9, 1, tzinfo=timezone.utc),
            status="USABLE",
        )
    )
    with pytest.raises(IntegrityError):
        session.commit()
    session.rollback()

    # 2. Incomplete RunSource blocks MatchingRun from transitioning to COMPLETED (0016 trigger)
    sys_a = session.query(SourceSystem).filter_by(source_code="CRM_A").first()
    run = MatchingRun(run_code="W08-RUN-INCOMPLETE", entity_pool="ACCOUNT", status="RUNNING")
    session.add(run)
    session.flush()
    session.add(
        RunSource(
            matching_run_id=run.id,
            import_batch_id=fx["batch"].id,
            source_system_id=sys_a.id,
            snapshot_cutoff=fx["t0"],
            is_complete=False,
        )
    )
    session.commit()

    with pytest.raises(IntegrityError):
        session.execute(
            text("UPDATE matching_runs SET status = 'COMPLETED' WHERE id = :id"),
            {"id": str(run.id)},
        )
    session.rollback()

    # 3. Attaching an incomplete RunSource onto an already-COMPLETED MatchingRun is ALSO blocked
    session.add(
        RunSource(
            matching_run_id=fx["run"].id,
            import_batch_id=fx["batch"].id,
            source_system_id=sys_a.id,
            snapshot_cutoff=fx["t0"],
            is_complete=False,
        )
    )
    with pytest.raises(IntegrityError):
        session.flush()
    session.rollback()


def test_w08_09_emergency_hold_without_decision_and_usable_only_historical_query(w08_db):
    """REV 06 & Annex C: Emergency HOLD works without ReviewDecision and HELD mappings are excluded from usable lookup."""
    _, _, session = w08_db
    fx = _seed_baseline_active_mapping(session, suffix="HOLD")
    svc = TemporalReversalPersistence()
    t_hold = datetime(2026, 4, 1, tzinfo=timezone.utc)

    # Non-HOLD without review_decision_id is rejected
    with pytest.raises(ReversalValidationError, match="DECISION_REQUIRED|mandatory"):
        svc.apply_temporal_correction(
            session,
            TemporalCorrectionCommand(
                source_record_id=fx["record"].id,
                expected_active_membership_id=fx["membership"].id,
                change_type="UNLINK",
                reason="Missing decision test",
                actor_user_id=fx["approver"].id,
                actor_username=fx["approver"].username,
                effective_at=t_hold,
            ),
        )

    # Emergency HOLD without review_decision_id succeeds and is idempotent
    cmd_hold = TemporalCorrectionCommand(
        source_record_id=fx["record"].id,
        expected_active_membership_id=fx["membership"].id,
        change_type="HOLD",
        reason="Source tombstone / conflicting identifier arrived in incremental batch",
        actor_user_id=fx["steward"].id,
        actor_username=fx["steward"].username,
        effective_at=t_hold,
    )
    res1 = svc.apply_temporal_correction(session, cmd_hold)
    session.commit()
    res2 = svc.apply_temporal_correction(session, cmd_hold)
    session.commit()

    assert not res1.idempotent_replay
    assert res2.idempotent_replay
    assert session.get(CanonicalEntity, fx["canonical"].id).status == "ACTIVE"

    # Before hold -> active; at/after hold -> None
    assert svc.query_membership_as_of(session, fx["record"].id, datetime(2026, 2, 1, tzinfo=timezone.utc)).membership_id == str(fx["membership"].id)
    assert svc.query_membership_as_of(session, fx["record"].id, datetime(2026, 5, 1, tzinfo=timezone.utc)).membership_id is None

    # Open-ended HELD membership excluded when usable_only=True, visible when usable_only=False
    open_held = CanonicalMembership(
        canonical_entity_id=fx["canonical"].id,
        source_record_id=fx["peer_record"].id,
        source_record_version_id=fx["peer_version"].id,
        entity_type="ACCOUNT",
        valid_from=fx["t0"],
        valid_to=None,
        status="HELD",
    )
    session.add(open_held)
    session.commit()

    assert svc.query_membership_as_of(
        session, fx["peer_record"].id, datetime(2026, 5, 1, tzinfo=timezone.utc), usable_only=True
    ).membership_id is None
    assert svc.query_membership_as_of(
        session, fx["peer_record"].id, datetime(2026, 5, 1, tzinfo=timezone.utc), usable_only=False
    ).membership_id == str(open_held.id)


def test_w08_10_rbac_revocation_self_execution_and_access_label_scoping(w08_db):
    """SEC 01, SEC 02, SEC 03 & REV 03: Admin no-write, immediate revocation, no self-execution, and combined-cluster access_label."""
    _, _, session = w08_db
    fx = _seed_baseline_active_mapping(session, suffix="SEC", month=6)
    svc = TemporalReversalPersistence()
    t_eff = datetime(2026, 6, 1, tzinfo=timezone.utc)

    admin_role = session.query(Role).filter_by(role_code="ADMINISTRATOR").first()
    approver_role = session.query(Role).filter_by(role_code="APPROVER").first()
    admin_user = User(
        username="admin_w08_sec",
        email="admin_w08_sec@songnhat.vn",
        password_hash="hash",
        full_name="Admin W08",
    )
    session.add(admin_user)
    session.flush()
    session.add(UserRole(user_id=admin_user.id, role_id=admin_role.id))
    session.commit()

    # 1. SEC 01: ADMINISTRATOR cannot execute canonical reversal
    with pytest.raises(ReversalAuthorizationError, match="lacks required DB write permission"):
        svc.apply_temporal_correction(
            session,
            TemporalCorrectionCommand(
                source_record_id=fx["record"].id,
                review_decision_id=fx["decision"].id,
                expected_active_membership_id=fx["membership"].id,
                change_type="UNLINK",
                reason="Admin bypass attempt",
                actor_user_id=admin_user.id,
                actor_username=admin_user.username,
                effective_at=t_eff,
            ),
        )

    # 2. REV 03: Proposal author cannot execute reversal even if granted APPROVER role
    session.add(UserRole(user_id=fx["steward"].id, role_id=approver_role.id))
    session.commit()
    with pytest.raises(ReversalAuthorizationError, match="Maker-Checker|proposal author"):
        svc.apply_temporal_correction(
            session,
            TemporalCorrectionCommand(
                source_record_id=fx["record"].id,
                review_decision_id=fx["decision"].id,
                expected_active_membership_id=fx["membership"].id,
                change_type="UNLINK",
                reason="Proposer self-execution attempt",
                actor_user_id=fx["steward"].id,
                actor_username=fx["steward"].username,
                effective_at=t_eff,
            ),
        )

    # 3. SEC 02: Revoked approver in user_security_states is blocked immediately
    sec_state = UserSecurityState(
        user_id=fx["approver"].id,
        token_version=2,
        revoked_at=datetime(2026, 5, 1, tzinfo=timezone.utc),
        revocation_reason="Immediate session revocation test",
    )
    session.add(sec_state)
    session.commit()
    with pytest.raises(ReversalAuthorizationError, match="revoked"):
        svc.apply_temporal_correction(
            session,
            TemporalCorrectionCommand(
                source_record_id=fx["record"].id,
                review_decision_id=fx["decision"].id,
                expected_active_membership_id=fx["membership"].id,
                change_type="UNLINK",
                reason="Revoked actor attempt",
                actor_user_id=fx["approver"].id,
                actor_username=fx["approver"].username,
                effective_at=t_eff,
            ),
        )
    sec_state.revoked_at = None
    session.commit()

    # 4. SEC 03: Restricted access_label on ANY combined cluster member fails closed until UserAccessScope granted
    fx["peer_record"].access_label = "legal_restricted"
    session.add(
        CanonicalMembership(
            canonical_entity_id=fx["canonical"].id,
            source_record_id=fx["peer_record"].id,
            source_record_version_id=fx["peer_version"].id,
            entity_type="ACCOUNT",
            valid_from=fx["t0"],
            valid_to=None,
            status="USABLE",
            review_decision_id=fx["membership"].review_decision_id,
        )
    )
    session.commit()

    with pytest.raises(ReversalAuthorizationError, match="legal_restricted"):
        svc.apply_temporal_correction(
            session,
            TemporalCorrectionCommand(
                source_record_id=fx["record"].id,
                review_decision_id=fx["decision"].id,
                expected_active_membership_id=fx["membership"].id,
                change_type="UNLINK",
                reason="Restricted peer scope test",
                actor_user_id=fx["approver"].id,
                actor_username=fx["approver"].username,
                effective_at=t_eff,
            ),
        )

    # Grant explicit scopes for internal_sales + legal_restricted -> succeeds
    session.add_all([
        UserAccessScope(user_id=fx["approver"].id, entity_type="ACCOUNT", access_label="internal_sales", is_active=True),
        UserAccessScope(user_id=fx["approver"].id, entity_type="ACCOUNT", access_label="legal_restricted", is_active=True),
    ])
    session.commit()

    ok = svc.apply_temporal_correction(
        session,
        TemporalCorrectionCommand(
            source_record_id=fx["record"].id,
            review_decision_id=fx["decision"].id,
            expected_active_membership_id=fx["membership"].id,
            change_type="UNLINK",
            reason="Authorized scoped unlink",
            actor_user_id=fx["approver"].id,
            actor_username=fx["approver"].username,
            effective_at=t_eff,
        ),
    )
    session.commit()
    assert not ok.idempotent_replay


def test_w08_11_cluster_distinctness_must_not_merge_and_conflicting_identifier_recheck(w08_db):
    """MAT 05, MAT 06 & MAT 07: persist_must_not_merge=True creates constraint and blocks re-merging into cluster."""
    _, _, session = w08_db
    fx = _seed_baseline_active_mapping(session, suffix="MNM", new_code="CAN-ACC-MNM-SPLIT", prohibit_merge=True)
    svc = TemporalReversalPersistence()

    # Attach peer_record as a second active member on fx["canonical"]
    session.add(
        CanonicalMembership(
            canonical_entity_id=fx["canonical"].id,
            source_record_id=fx["peer_record"].id,
            source_record_version_id=fx["peer_version"].id,
            entity_type="ACCOUNT",
            valid_from=fx["t0"],
            valid_to=None,
            status="USABLE",
            review_decision_id=fx["membership"].review_decision_id,
        )
    )
    session.commit()

    # Split fx["record"] out with persist_must_not_merge=True
    split_res = svc.apply_temporal_correction(
        session,
        TemporalCorrectionCommand(
            source_record_id=fx["record"].id,
            review_decision_id=fx["decision"].id,
            expected_active_membership_id=fx["membership"].id,
            change_type="SPLIT",
            reason="Distinct subsidiary tax ID; must not merge with parent",
            actor_user_id=fx["approver"].id,
            actor_username=fx["approver"].username,
            effective_at=datetime(2026, 5, 1, tzinfo=timezone.utc),
            create_new_canonical_code="CAN-ACC-MNM-SPLIT",
            persist_must_not_merge=True,
        ),
    )
    session.commit()

    assert len(split_res.created_constraint_ids) == 1
    assert split_res.old_canonical_entity_status == "ACTIVE"  # peer_record still active on old entity

    # Create a second approved decision attempting to move fx["record"] back into fx["canonical"]
    task2 = ReviewTask(
        task_code="W08-TASK-MNM-2",
        task_type="PAIR_REVIEW",
        candidate_pair_id=fx["pair"].id,
        status="RESOLVED",
    )
    session.add(task2)
    session.flush()
    dec2 = ReviewDecision(
        review_task_id=task2.id,
        decision_type="SUPERSEDE",
        evidence_snapshot={"correction": dict(
            fx["decision"].evidence_snapshot["correction"], membership_id=str(split_res.new_membership_id),
            new_code=None, target_id=str(fx["canonical"].id), persist_must_not_merge=False,
            effective_at=datetime(2026, 7, 1, tzinfo=timezone.utc).isoformat(),
        )},
        proposed_by=fx["steward"].id,
        approved_by=fx["approver"].id,
        proposed_at=fx["t0"],
        approved_at=fx["t0"] + timedelta(minutes=15),
        status="APPROVED",
        decision_rationale="Attempted re-merge violating MUST_NOT_MERGE",
    )
    session.add(dec2)
    session.commit()

    # Blocked by active MUST_NOT_MERGE constraint against peer_record
    with pytest.raises(ReversalConflictError, match="MUST_NOT_MERGE"):
        svc.apply_temporal_correction(
            session,
            TemporalCorrectionCommand(
                source_record_id=fx["record"].id,
                review_decision_id=dec2.id,
                expected_active_membership_id=split_res.new_membership_id,
                change_type="SUPERSEDE",
                reason="Re-merge attempt",
                actor_user_id=fx["approver"].id,
                actor_username=fx["approver"].username,
                effective_at=datetime(2026, 7, 1, tzinfo=timezone.utc),
                target_canonical_entity_id=fx["canonical"].id,
            ),
        )

    # Deactivate MUST_NOT_MERGE constraint, mark CandidatePair same_entity_blocked=True -> still blocked by MAT 05/06!
    c_row = session.get(PairDecisionConstraint, uuid.UUID(split_res.created_constraint_ids[0]))
    c_row.is_active = False
    fx["pair"].same_entity_blocked = True
    session.commit()

    with pytest.raises(ReversalConflictError, match="conflicting identifier"):
        svc.apply_temporal_correction(
            session,
            TemporalCorrectionCommand(
                source_record_id=fx["record"].id,
                review_decision_id=dec2.id,
                expected_active_membership_id=split_res.new_membership_id,
                change_type="SUPERSEDE",
                reason="Conflicting tax ID re-merge attempt",
                actor_user_id=fx["approver"].id,
                actor_username=fx["approver"].username,
                effective_at=datetime(2026, 7, 1, tzinfo=timezone.utc),
                target_canonical_entity_id=fx["canonical"].id,
            ),
        )


def test_w08_12_typed_entity_relationship_reversal_and_physical_delete_protection(w08_db):
    """REV 02 & REV 06: Typed EntityRelationship supports temporal HOLD/UNLINK and blocks physical DELETE."""
    _, _, session = w08_db
    fx = _seed_baseline_active_mapping(session, suffix="REL")
    svc = TemporalReversalPersistence()

    contact_canon = CanonicalEntity(
        canonical_code="CAN-CON-W08-REL",
        entity_type="CONTACT",
        status="ACTIVE",
        created_by=fx["approver"].id,
    )
    session.add(contact_canon)
    session.flush()

    rel = EntityRelationship(
        from_canonical_id=contact_canon.id,
        to_canonical_id=fx["canonical"].id,
        relationship_type="PRIMARY_EMPLOYER",
        valid_from=fx["t0"],
        valid_to=None,
        status="ACTIVE",
    )
    session.add(rel)
    session.commit()

    t_hold = datetime(2026, 5, 1, tzinfo=timezone.utc)
    rel_res = svc.reverse_entity_relationship(
        session,
        relationship_id=rel.id,
        change_type="HOLD",
        reason="Employer domain mismatch detected on new contact version",
        actor_user_id=fx["steward"].id,
        actor_username=fx["steward"].username,
        effective_at=t_hold,
    )
    session.commit()

    assert not rel_res.idempotent_replay
    assert rel_res.new_status == "HELD"
    session.refresh(rel)
    assert rel.status == "HELD"
    assert rel.valid_to.replace(tzinfo=timezone.utc) == t_hold

    # Physical deletion of entity_relationships is blocked by 0016 DB trigger
    with pytest.raises(IntegrityError):
        session.execute(
            text("DELETE FROM entity_relationships WHERE id = :id"),
            {"id": str(rel.id)},
        )
    session.rollback()


def _approved_split(fx, approval):
    return TemporalCorrectionCommand(
        source_record_id=fx["record"].id, review_decision_id=approval["decision"].id,
        expected_active_membership_id=fx["membership"].id,
        expected_source_record_version_id=fx["version"].id,
        change_type="SPLIT", reason="Review of approved split",
        actor_user_id=approval["approver"].id, actor_username=approval["approver"].username,
        effective_at=datetime(2026, 6, 1, tzinfo=timezone.utc),
        create_new_canonical_code="CAN-ACC-TARGET1")


def test_w08_decision_bound_to_record(w08_db):
    _check_decision_bound_to_record(w08_db[2])


def _check_decision_bound_to_record(s):
    a, b = _seed_baseline_active_mapping(s, "A", new_code="CAN-ACC-TARGET1", month=6), _seed_baseline_active_mapping(s, "B")
    assert b["record"].id not in (a["pair"].left_source_record_id, a["pair"].right_source_record_id)
    before = s.query(ChangedMappingManifest).count()
    with pytest.raises(ReversalValidationError) as denied:
        TemporalReversalPersistence().apply_temporal_correction(s, _approved_split(b, a))
    assert denied.value.code == "DECISION_SCOPE_MISMATCH"
    cmd = _approved_split(a, a)
    for change in (dict(review_decision_id=a["membership"].review_decision_id),
                   dict(create_new_canonical_code="OTHER"), dict(persist_must_not_merge=True),
                   dict(change_type="UNLINK", create_new_canonical_code=None)):
        with pytest.raises(ReversalValidationError) as denied:
            TemporalReversalPersistence().apply_temporal_correction(s, replace(cmd, **change))
        assert denied.value.code == "DECISION_SCOPE_MISMATCH"
    # Seed a different immutable approval whose snapshot pins a stale version.
    stale = _seed_baseline_active_mapping(s, "BADVER", new_code="CAN-ACC-TARGET1", month=6, stale=True)
    with pytest.raises(ReversalValidationError) as denied:
        TemporalReversalPersistence().apply_temporal_correction(s, _approved_split(stale, stale))
    assert denied.value.code == "DECISION_SCOPE_MISMATCH"
    assert a["membership"].valid_to is None
    assert b["membership"].valid_to is None
    assert s.query(ChangedMappingManifest).count() == before


def test_w08_replay_changed_target(w08_db):
    _check_replay_changed_target(w08_db[2])


def _check_replay_changed_target(s):
    a = _seed_baseline_active_mapping(s, "REPLAY", new_code="CAN-ACC-TARGET1", month=6)
    svc = TemporalReversalPersistence()
    cmd = _approved_split(a, a)
    result = svc.apply_temporal_correction(s, cmd)
    s.commit()
    assert svc.apply_temporal_correction(s, cmd).manifest_ids == result.manifest_ids
    with pytest.raises(ReversalConflictError) as denied:
        svc.apply_temporal_correction(s, replace(cmd, create_new_canonical_code="CAN-ACC-TARGET2"))
    assert denied.value.code == "REPLAY_MISMATCH"


def test_w08_retirement_with_open_usable_membership(w08_db):
    _check_retirement_with_open_usable_membership(w08_db[2])


def _check_retirement_with_open_usable_membership(s):
    a = _seed_baseline_active_mapping(s, "OPEN")
    assert a["membership"].status == "USABLE" and a["membership"].valid_to is None
    with pytest.raises(DBAPIError, match="OPEN_USABLE_MEMBERSHIP"):
        a["canonical"].status = "RETIRED"
        s.flush()
    s.rollback()


def test_w08_cycle_35(w08_db):
    _check_cycle_35(w08_db[2])


def _check_cycle_35(s):
    fx = _seed_baseline_active_mapping(s, "LONG")
    nodes = [CanonicalEntity(canonical_code=f"CAN-ACC-{i}", entity_type="ACCOUNT", status="ACTIVE") for i in range(35)]
    s.add_all(nodes)
    s.flush()
    for i in range(34):
        nodes[i].redirect_to_canonical_id = nodes[i+1].id
        s.flush()
    # The long path itself is valid. Only the proposed back edge must fail.
    nodes[0].redirect_to_canonical_id = None
    s.flush()
    nodes[0].redirect_to_canonical_id = nodes[1].id
    s.commit()
    with pytest.raises(ReversalConflictError) as denied:
        TemporalReversalPersistence().set_canonical_redirect(
            s, source_canonical_entity_id=nodes[-1].id, target_canonical_entity_id=nodes[0].id,
            retirement_reason="would close a cycle", actor_user_id=fx["approver"].id,
            actor_username=fx["approver"].username,
        )
    assert denied.value.code == "CANONICAL_REDIRECT_CYCLE"
    with pytest.raises(DBAPIError, match="CANONICAL_REDIRECT_CYCLE"):
        nodes[-1].redirect_to_canonical_id = nodes[0].id
        s.flush()
    s.rollback()

    assert nodes[-1].redirect_to_canonical_id is None
    self_id = uuid.uuid4()
    with pytest.raises(DBAPIError, match="CANONICAL_REDIRECT_CYCLE"):
        s.add(CanonicalEntity(id=self_id, canonical_code="SELF", entity_type="ACCOUNT",
                              status="ACTIVE", redirect_to_canonical_id=self_id))
        s.flush()
    s.rollback()


def _seed_legacy_cycle(s):
    nodes = [CanonicalEntity(canonical_code=f"OLD-{i}", entity_type="ACCOUNT", status="ACTIVE")
             for i in range(35)]
    s.add_all(nodes)
    s.flush()
    for i, node in enumerate(nodes):
        node.redirect_to_canonical_id = nodes[(i + 1) % len(nodes)].id
    s.commit()


def test_w08_preflight_cycle(tmp_path, sqlite_migrate):
    path = tmp_path / "legacy.db"
    sqlite_migrate(path, "0015", foreign_keys=True)
    engine = _sqlite_engine(path)
    try:
        with sessionmaker(bind=engine)() as session:
            _seed_legacy_cycle(session)
        with pytest.raises(RuntimeError, match="existing redirect cycle"):
            sqlite_migrate(path, "0016", foreign_keys=True)
        with engine.connect() as conn:
            assert conn.scalar(text("SELECT version_num FROM alembic_version")) == "0015"
    finally:
        engine.dispose()
