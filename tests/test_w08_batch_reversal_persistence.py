"""W08 Batch Temporal Reversal Persistence Tests (BA-DEC-01..06 & BA-OPEN-01)."""

from datetime import datetime, timezone
import uuid

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

from backend.canonical.reversal_persistence import (
    BatchCorrectionItem,
    BatchTemporalCorrectionCommand,
    ReversalAuthorizationError,
    ReversalConflictError,
    ReversalStaleMappingError,
    ReversalValidationError,
    TemporalReversalPersistence,
)
from backend.models import (
    AuditEvent,
    CanonicalEntity,
    CanonicalField,
    CanonicalFieldProvenance,
    CanonicalMembership,
    ChangedMappingManifest,
    ExportJob,
    ExportManifestItem,
    ImportBatch,
    PairDecisionConstraint,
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
from backend.models.correction import CorrectionProposal, CorrectionProposalItem


def _sqlite_engine(db_path):
    eng = create_engine(
        f"sqlite:///{db_path.as_posix()}",
        connect_args={"check_same_thread": False, "timeout": 10.0},
    )

    @event.listens_for(eng, "connect")
    def _fk_on(dbapi_conn, _):
        dbapi_conn.execute("PRAGMA foreign_keys = ON")

    return eng


@pytest.fixture
def batch_db(tmp_path, sqlite_migrate):
    db_path = tmp_path / "w08_batch.db"
    sqlite_migrate(db_path, "head", foreign_keys=True)
    eng = _sqlite_engine(db_path)
    Session = sessionmaker(autocommit=False, autoflush=False, bind=eng)
    session = Session()
    try:
        yield db_path, eng, session
    finally:
        session.close()
        eng.dispose()


def _seed_cluster_with_members(
    session,
    *,
    count: int = 3,
    change_type: str = "SPLIT",
    access_label: str = "internal_sales",
    admin_actor: bool = False,
):
    t0 = datetime(2026, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
    steward_role = session.query(Role).filter_by(role_code="DATA_STEWARD").first()
    approver_role = session.query(Role).filter_by(role_code="APPROVER").first()
    admin_role = session.query(Role).filter_by(role_code="ADMINISTRATOR").first()

    maker = User(
        username=f"batch_maker_{uuid.uuid4().hex[:6]}",
        email=f"bm_{uuid.uuid4().hex[:6]}@songnhat.vn",
        password_hash="h",
        full_name="Maker",
    )
    checker = User(
        username=f"batch_checker_{uuid.uuid4().hex[:6]}",
        email=f"bc_{uuid.uuid4().hex[:6]}@songnhat.vn",
        password_hash="h",
        full_name="Checker",
    )
    session.add_all([maker, checker])
    session.flush()
    session.add(UserRole(user_id=maker.id, role_id=steward_role.id))
    session.add(UserRole(user_id=checker.id, role_id=approver_role.id))
    if admin_actor:
        session.add(UserRole(user_id=checker.id, role_id=admin_role.id))

    sys_a = session.query(SourceSystem).filter_by(source_code="CRM_A").first()
    session.add(
        UserAccessScope(
            user_id=checker.id,
            entity_type="ACCOUNT",
            access_label=access_label,
            is_active=True,
        )
    )
    batch = ImportBatch(
        batch_code=f"WB-{uuid.uuid4().hex[:8]}",
        source_system_id=sys_a.id,
        batch_type="FULL",
        file_name="wb.csv",
        file_checksum=f"chk-{uuid.uuid4().hex[:8]}",
        file_size_bytes=100,
        total_rows_received=count,
        total_rows_valid=count,
        status="COMPLETED",
    )
    entity = CanonicalEntity(
        canonical_code=f"CAN-ACC-SRC-{uuid.uuid4().hex[:6].upper()}",
        entity_type="ACCOUNT",
        status="ACTIVE",
    )
    session.add_all([batch, entity])
    session.flush()

    records, versions, memberships, fields = [], [], [], []
    for i in range(count):
        rec = SourceRecord(
            source_system_id=sys_a.id,
            import_batch_id=batch.id,
            source_key=f"KEY-{i}-{uuid.uuid4().hex[:4]}",
            entity_type="ACCOUNT",
            status="ACTIVE",
            access_label=access_label,
            record_payload={"legal_name": f"Company {i}"},
        )
        session.add(rec)
        session.flush()
        ver = SourceRecordVersion(
            source_record_id=rec.id,
            version_number=1,
            import_batch_id=batch.id,
            row_anchor_hash=f"anch-{i}-{uuid.uuid4().hex[:4]}",
            raw_payload={"legal_name": f"Company {i}"},
            checksum=f"sum-{i}",
            effective_from=t0,
            is_current=True,
        )
        session.add(ver)
        session.flush()
        mem = CanonicalMembership(
            canonical_entity_id=entity.id,
            source_record_id=rec.id,
            source_record_version_id=ver.id,
            entity_type="ACCOUNT",
            valid_from=t0,
            valid_to=None,
            status="USABLE",
        )
        session.add(mem)
        session.flush()
        cfield = CanonicalField(
            canonical_entity_id=entity.id,
            field_name=f"field_{i}",
            field_value=f"Secret Value {i}",
            precedence_rule="SOURCE_PRIORITY",
            valid_from=t0,
            is_current=True,
        )
        session.add(cfield)
        session.flush()
        session.add(
            CanonicalFieldProvenance(
                canonical_field_id=cfield.id,
                source_record_id=rec.id,
                source_record_version_id=ver.id,
                source_field_name="legal_name",
                provenance_type="DIRECT_SOURCE",
            )
        )
        records.append(rec)
        versions.append(ver)
        memberships.append(mem)
        fields.append(cfield)

    export_job = ExportJob(
        job_code=f"EXP-{uuid.uuid4().hex[:6]}",
        export_type="ACCOUNT_CROSSWALK",
        status="COMPLETED",
        requested_by=checker.id,
    )
    session.add(export_job)
    session.flush()
    session.add(
        ExportManifestItem(
            export_job_id=export_job.id,
            canonical_membership_id=memberships[-1].id,
            source_record_id=records[-1].id,
            canonical_entity_id=entity.id,
            is_superseded=False,
        )
    )

    prop = CorrectionProposal(
        proposal_code=f"CP-{uuid.uuid4().hex[:8]}",
        canonical_entity_id=entity.id,
        entity_type="ACCOUNT",
        change_type=change_type,
        target_mode="CREATE_NEW" if change_type == "SPLIT" else "NONE",
        status="PENDING_APPROVAL",
        snapshot_fingerprint="a" * 64,
        decision_rationale="Batch correction rationale",
        before_state_json={},
        after_preview_json={},
        persist_must_not_merge=True,
        proposed_by=maker.id,
        proposed_at=t0,
        created_at=t0,
        updated_at=t0,
    )
    session.add(prop)
    session.flush()
    task_id = uuid.uuid4()
    session.execute(
        ReviewTask.__table__.insert().values(
            id=task_id,
            task_code=f"TSK-COR-{uuid.uuid4().hex[:8]}",
            task_type="CORRECTION_REVIEW",
            correction_proposal_id=prop.id,
            status="RESOLVED",
            created_at=t0,
            updated_at=t0,
        )
    )
    session.flush()
    task = session.get(ReviewTask, task_id)
    dec = ReviewDecision(
        review_task_id=task.id,
        subject="entity_identity",
        decision_type=change_type,
        proposed_by=maker.id,
        approved_by=checker.id,
        proposed_at=t0,
        approved_at=t0,
        status="APPROVED",
        is_active=False,
        is_latest=True,
        decision_rationale="Approved batch correction",
        adjudication_notes="Official approval reason",
        evidence_snapshot={"batch": True},
        created_at=t0,
    )
    session.add(dec)
    session.flush()
    session.commit()

    return {
        "maker": maker,
        "checker": checker,
        "entity": entity,
        "records": records,
        "versions": versions,
        "memberships": memberships,
        "fields": fields,
        "export_job": export_job,
        "proposal": prop,
        "task": task,
        "decision": dec,
    }


def test_w08_batch_partial_split_3_to_1_and_2_with_single_timestamp_and_cross_constraints(batch_db):
    """BA-DEC-01/04/05/06 & BA-OPEN-01: Batch Split {B, C} from {A, B, C} uses 1 UTC timestamp,
    marks old memberships SUPERSEDED, creates 1 new opaque ACTIVE entity, creates MUST_NOT_MERGE
    strictly for (A,B) and (A,C) (NOT (B,C)), and invalidates only moving fields.
    """
    _, _, s = batch_db
    fx = _seed_cluster_with_members(s, count=3, change_type="SPLIT")
    svc = TemporalReversalPersistence()

    moving_indices = [1, 2]
    cmd = BatchTemporalCorrectionCommand(
        source_canonical_entity_id=fx["entity"].id,
        change_type="SPLIT",
        items=[
            BatchCorrectionItem(
                source_record_id=fx["records"][i].id,
                expected_active_membership_id=fx["memberships"][i].id,
                expected_source_record_version_id=fx["versions"][i].id,
            )
            for i in moving_indices
        ],
        reason="Split branch B and C together into new canonical entity",
        actor_user_id=fx["checker"].id,
        actor_username=fx["checker"].username,
        review_decision_id=fx["decision"].id,
        persist_must_not_merge=True,
    )

    res = svc.apply_temporal_correction_batch(s, cmd)
    s.commit()

    assert not res.idempotent_replay
    assert res.old_canonical_entity_status == "ACTIVE"
    assert res.new_canonical_entity_id is not None
    assert res.new_canonical_code.startswith("CAN-ACC-")
    assert len(res.closed_membership_ids) == 2
    assert len(res.created_membership_ids) == 2

    # Check single shared UTC timestamp & SUPERSEDED on old SPLIT memberships
    t_eff = res.batch_effective_at
    for i in moving_indices:
        s.refresh(fx["memberships"][i])
        assert fx["memberships"][i].status == "SUPERSEDED"
        assert fx["memberships"][i].valid_to.replace(tzinfo=timezone.utc) == t_eff
    for mid in res.created_membership_ids:
        new_m = s.get(CanonicalMembership, uuid.UUID(mid))
        assert new_m.status == "USABLE"
        assert new_m.valid_from.replace(tzinfo=timezone.utc) == t_eff
        assert new_m.valid_to is None

    # Staying member A remains USABLE on original ACTIVE entity
    s.refresh(fx["memberships"][0])
    assert fx["memberships"][0].status == "USABLE"
    assert fx["memberships"][0].valid_to is None

    # MUST_NOT_MERGE strictly for {B, C} x {A} -> 2 constraints, zero between (B, C)
    constraints = s.query(PairDecisionConstraint).filter_by(is_active=True).all()
    assert len(constraints) == 2
    pairs = {(c.source_record_a_id, c.source_record_b_id) for c in constraints}
    rec_a, rec_b, rec_c = fx["records"][0].id, fx["records"][1].id, fx["records"][2].id
    assert svc._ordered_pair(rec_a, rec_b) in pairs
    assert svc._ordered_pair(rec_a, rec_c) in pairs
    assert svc._ordered_pair(rec_b, rec_c) not in pairs

    # Golden Record: invalidate only fields from {B, C}; field_0 stays current, no recompute
    for idx in (0, 1, 2):
        s.refresh(fx["fields"][idx])
    assert fx["fields"][0].is_current is True
    assert fx["fields"][1].is_current is False
    assert fx["fields"][2].is_current is False
    assert fx["fields"][1].valid_to.replace(tzinfo=timezone.utc) == t_eff
    assert s.query(CanonicalField).count() == 3

    # Replay idempotency returns same result, and mismatch raises REPLAY_MISMATCH
    replay = svc.apply_temporal_correction_batch(s, cmd)
    assert replay.idempotent_replay is True
    assert replay.manifest_ids == res.manifest_ids

    with pytest.raises(ReversalConflictError) as mismatch:
        svc.apply_temporal_correction_batch(
            s,
            BatchTemporalCorrectionCommand(
                source_canonical_entity_id=fx["entity"].id,
                change_type="SPLIT",
                items=cmd.items,
                reason="Altered reason",
                actor_user_id=fx["checker"].id,
                actor_username=fx["checker"].username,
                review_decision_id=fx["decision"].id,
            ),
        )
    assert mismatch.value.code == "REPLAY_MISMATCH"


def test_w08_batch_split_rejects_all_members_k_equals_n(batch_db):
    """BA-DEC-01: Partial SPLIT rejects selecting k == n members."""
    _, _, s = batch_db
    fx = _seed_cluster_with_members(s, count=2, change_type="SPLIT")
    svc = TemporalReversalPersistence()

    with pytest.raises(ReversalValidationError) as exc:
        svc.apply_temporal_correction_batch(
            s,
            BatchTemporalCorrectionCommand(
                source_canonical_entity_id=fx["entity"].id,
                change_type="SPLIT",
                items=[
                    BatchCorrectionItem(
                        source_record_id=fx["records"][i].id,
                        expected_active_membership_id=fx["memberships"][i].id,
                        expected_source_record_version_id=fx["versions"][i].id,
                    )
                    for i in range(2)
                ],
                reason="Full split attempt",
                actor_user_id=fx["checker"].id,
                actor_username=fx["checker"].username,
                review_decision_id=fx["decision"].id,
            ),
        )
    assert exc.value.code == "PARTIAL_SPLIT_MUST_RETAIN_MEMBER"


def test_w08_batch_unlink_last_member_retires_entity_with_retracted_and_no_dummy_constraint(batch_db):
    """BA-DEC-03: UNLINK k == n closes memberships with RETRACTED, retires entity to RETIRED,
    preserves SourceRecord.status == ACTIVE, and creates zero dummy MUST_NOT_MERGE when staying_peers empty.
    """
    _, _, s = batch_db
    fx = _seed_cluster_with_members(s, count=2, change_type="UNLINK")
    svc = TemporalReversalPersistence()

    res = svc.apply_temporal_correction_batch(
        s,
        BatchTemporalCorrectionCommand(
            source_canonical_entity_id=fx["entity"].id,
            change_type="UNLINK",
            items=[
                BatchCorrectionItem(
                    source_record_id=fx["records"][i].id,
                    expected_active_membership_id=fx["memberships"][i].id,
                    expected_source_record_version_id=fx["versions"][i].id,
                )
                for i in range(2)
            ],
            reason="Dissolve erroneous merge via UNLINK",
            actor_user_id=fx["checker"].id,
            actor_username=fx["checker"].username,
            review_decision_id=fx["decision"].id,
        ),
    )
    s.commit()

    assert res.old_canonical_entity_status == "RETIRED"
    assert res.new_canonical_entity_id is None
    assert res.created_constraint_ids == []
    assert s.query(PairDecisionConstraint).count() == 0

    for i in range(2):
        s.refresh(fx["memberships"][i])
        s.refresh(fx["records"][i])
        assert fx["memberships"][i].status == "RETRACTED"
        assert fx["records"][i].status == "ACTIVE"

    s.refresh(fx["entity"])
    assert fx["entity"].status == "RETIRED"


def test_w08_batch_rollback_on_stale_second_item_and_admin_forbidden(batch_db):
    """Rollback atomicity: if item 2 is stale, item 1 remains intact; ADMINISTRATOR is denied."""
    _, _, s = batch_db
    fx = _seed_cluster_with_members(s, count=3, change_type="SPLIT", admin_actor=True)
    svc = TemporalReversalPersistence()

    # ADMINISTRATOR write forbidden by SEC 01
    with pytest.raises(ReversalAuthorizationError) as admin_err:
        svc.apply_temporal_correction_batch(
            s,
            BatchTemporalCorrectionCommand(
                source_canonical_entity_id=fx["entity"].id,
                change_type="SPLIT",
                items=[
                    BatchCorrectionItem(
                        source_record_id=fx["records"][1].id,
                        expected_active_membership_id=fx["memberships"][1].id,
                        expected_source_record_version_id=fx["versions"][1].id,
                    )
                ],
                reason="Admin blocked",
                actor_user_id=fx["checker"].id,
                actor_username=fx["checker"].username,
                review_decision_id=fx["decision"].id,
            ),
        )
    assert admin_err.value.code == "ADMINISTRATOR_WRITE_FORBIDDEN"

    # Non-admin fresh batch where item 2 has stale version -> whole batch rolls back
    fx2 = _seed_cluster_with_members(s, count=3, change_type="SPLIT", admin_actor=False)
    entities_before = s.query(CanonicalEntity).count()
    with pytest.raises(ReversalStaleMappingError):
        svc.apply_temporal_correction_batch(
            s,
            BatchTemporalCorrectionCommand(
                source_canonical_entity_id=fx2["entity"].id,
                change_type="SPLIT",
                items=[
                    BatchCorrectionItem(
                        source_record_id=fx2["records"][1].id,
                        expected_active_membership_id=fx2["memberships"][1].id,
                        expected_source_record_version_id=fx2["versions"][1].id,
                    ),
                    BatchCorrectionItem(
                        source_record_id=fx2["records"][2].id,
                        expected_active_membership_id=fx2["memberships"][2].id,
                        expected_source_record_version_id=uuid.uuid4(),
                    ),
                ],
                reason="Partial stale failure",
                actor_user_id=fx2["checker"].id,
                actor_username=fx2["checker"].username,
                review_decision_id=fx2["decision"].id,
            ),
        )
    assert s.query(CanonicalEntity).count() == entities_before
    s.refresh(fx2["memberships"][1])
    assert fx2["memberships"][1].status == "USABLE"
    assert fx2["memberships"][1].valid_to is None


def test_w08_batch_revoked_actor_blocked_before_replay(batch_db):
    """SEC 02: Revoked user returns ACTOR_REVOKED even on replay."""
    _, _, s = batch_db
    fx = _seed_cluster_with_members(s, count=2, change_type="UNLINK")
    svc = TemporalReversalPersistence()
    cmd = BatchTemporalCorrectionCommand(
        source_canonical_entity_id=fx["entity"].id,
        change_type="UNLINK",
        items=[
            BatchCorrectionItem(
                source_record_id=fx["records"][1].id,
                expected_active_membership_id=fx["memberships"][1].id,
                expected_source_record_version_id=fx["versions"][1].id,
            )
        ],
        reason="Initial valid unlink",
        actor_user_id=fx["checker"].id,
        actor_username=fx["checker"].username,
        review_decision_id=fx["decision"].id,
    )
    first = svc.apply_temporal_correction_batch(s, cmd)
    s.commit()
    assert not first.idempotent_replay

    s.add(
        UserSecurityState(
            user_id=fx["checker"].id,
            token_version=2,
            revoked_at=datetime.now(timezone.utc),
            revocation_reason="Compromised",
        )
    )
    s.commit()

    with pytest.raises(ReversalAuthorizationError) as revoked_err:
        svc.apply_temporal_correction_batch(s, cmd)
    assert revoked_err.value.code == "ACTOR_REVOKED"
