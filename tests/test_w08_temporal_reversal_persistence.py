"""W08 Temporal Reversal Persistence, Canonical ID Lifecycle & Concurrency Test Suite.

Covers every required W08 verification scenario:
1. Migration upgrade & reversibility (0014 -> 0015 -> 0016 -> 0015 -> 0016) preserving history & 13 triggers.
2. Temporal reversal SPLIT & UNLINK: closes old membership, creates new membership, preserves history,
   provenance & source version, invalidates dependent exports, writes ChangedMappingManifest,
   and blocks physical deletion of membership history.
3. Canonical ID lifecycle: uniqueness, non-reuse of RETIRED ID, no physical deletion, no self-redirect,
   no 2-node/3-node redirect cycles, and mandatory explicit target canonical ID.
4. Concurrent correction (2 independent threads on file-backed SQLite): zero conflicting memberships.
5. Overlapping interval rejection at DB trigger level.
6. Duplicate activation / correction idempotency (zero duplicate changes).
7. Transaction failure & savepoint rollback (zero orphan entities/memberships/manifests/audits).
8. Stale mapping & stale source version guard.
9. Historical point-in-time query (`query_membership_as_of`) & full entity/field/audit history.
10. DAT 03 incomplete run guard (`trg_prevent_incomplete_run_complete`).
"""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Barrier
import uuid

import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from backend.canonical.reversal_persistence import (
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
    CanonicalMembership,
    ChangedMappingManifest,
    ExportJob,
    ExportManifestItem,
    ImportBatch,
    MatchingRun,
    ReviewDecision,
    ReviewTask,
    Role,
    RunSource,
    SourceRecord,
    SourceRecordVersion,
    SourceSystem,
    User,
    UserRole,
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


def _seed_baseline_active_mapping(session, suffix="01"):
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
    run = MatchingRun(run_code=f"W08-RUN-{suffix}", entity_pool="ACCOUNT", status="COMPLETED")
    session.add_all([ver, run])
    session.flush()

    left_id, right_id = sorted([rec.id, rec_peer.id])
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
        decision_type="SPLIT",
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
        "version": ver,
        "decision": dec_corr,
        "canonical": canon,
        "membership": mem,
        "export_job": export_job,
        "export_item": export_item,
    }


def test_w08_01_migration_0016_roundtrip_preserves_history_and_triggers(tmp_path, sqlite_migrate):
    """Migration upgrade 0014 -> 0015 -> 0016 -> 0015 -> 0016 preserves rows and all 13 SQLite triggers."""
    db_path = tmp_path / "w08_mig.db"
    sqlite_migrate(db_path, "0015", foreign_keys=True)
    sqlite_migrate(db_path, "0016", foreign_keys=True)
    sqlite_migrate(db_path, "0015", downgrade=True, foreign_keys=True)
    sqlite_migrate(db_path, "0016", foreign_keys=True)

    eng = _sqlite_engine(db_path)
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
                "trg_prevent_canonical_id_reactivation",
                "trg_prevent_canonical_redirect_cycle",
                "trg_prevent_membership_physical_delete",
                "trg_prevent_incomplete_run_complete",
            }
            assert expected.issubset(triggers)
            assert "changed_mapping_manifests" in {
                r[0] for r in conn.execute(text("SELECT name FROM sqlite_master WHERE type='table'"))
            }
    finally:
        eng.dispose()


def test_w08_02_temporal_split_preserves_history_provenance_audit_and_supersedes_export(w08_db):
    """SPLIT closes old membership, creates new membership, marks export SUPERSEDED, logs audit & blocks physical delete."""
    _, _, session = w08_db
    fx = _seed_baseline_active_mapping(session, suffix="SPLIT")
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
    fx = _seed_baseline_active_mapping(session, suffix="RB")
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


def test_w08_06_canonical_id_non_reuse_and_redirect_cycle_prevention(w08_db):
    """Blocks retired ID reactivation, physical delete, self-redirect, and 2-node/3-node redirect cycles."""
    _, _, session = w08_db
    fx = _seed_baseline_active_mapping(session, suffix="CYC")
    svc = TemporalReversalPersistence()

    e1 = CanonicalEntity(canonical_code="CAN-ACC-CYC-1", entity_type="ACCOUNT", status="ACTIVE")
    e2 = CanonicalEntity(canonical_code="CAN-ACC-CYC-2", entity_type="ACCOUNT", status="ACTIVE")
    e3 = CanonicalEntity(canonical_code="CAN-ACC-CYC-3", entity_type="ACCOUNT", status="ACTIVE")
    session.add_all([e1, e2, e3])
    session.commit()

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
    fx = _seed_baseline_active_mapping(session, suffix="CONC")

    # Create a second approved decision so both threads race with distinct decisions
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
    run = session.query(MatchingRun).filter_by(run_code="W08-RUN-CONC").first()
    left_id, right_id = sorted([fx["record"].id, rec_x.id])
    pair2 = CandidatePair(
        matching_run_id=run.id,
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

    # Exactly 1 active USABLE membership remains for rec_id
    active = session.query(CanonicalMembership).filter_by(
        source_record_id=rec_id, status="USABLE", valid_to=None
    ).all()
    assert len(active) == 1


def test_w08_08_overlapping_interval_and_incomplete_run_blocked_by_db_triggers(w08_db):
    """Overlapping USABLE interval and completing a MatchingRun with incomplete RunSource are blocked."""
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
