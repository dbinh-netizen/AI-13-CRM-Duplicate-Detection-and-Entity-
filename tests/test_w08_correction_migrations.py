"""W08 Migration 0017 & Architecture A Schema Integrity Tests."""

from datetime import datetime, timezone
import uuid

import pytest
from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from backend.models import (
    CanonicalEntity,
    CanonicalMembership,
    CorrectionProposal,
    CorrectionProposalItem,
    ImportBatch,
    ReviewDecision,
    ReviewTask,
    SourceRecord,
    SourceRecordVersion,
    SourceSystem,
    User,
)


def _sqlite_engine(db_path):
    eng = create_engine(
        f"sqlite:///{db_path.as_posix()}",
        connect_args={"check_same_thread": False, "timeout": 10.0},
    )

    @event.listens_for(eng, "connect")
    def _fk_on(dbapi_conn, _):
        dbapi_conn.execute("PRAGMA foreign_keys = ON")

    return eng


def test_w08_017_migration_roundtrip_and_downgrade_guard(tmp_path, sqlite_migrate):
    """0016 -> 0017 -> 0016 -> 0017 preserves existing triggers, creates 0017 schema, and blocks lossy downgrade."""
    db_path = tmp_path / "w08_017_mig.db"
    sqlite_migrate(db_path, "0016", foreign_keys=True)
    sqlite_migrate(db_path, "head", foreign_keys=True)
    sqlite_migrate(db_path, "0016", downgrade=True, foreign_keys=True)
    sqlite_migrate(db_path, "head", foreign_keys=True)

    eng = _sqlite_engine(db_path)
    Session = sessionmaker(autocommit=False, autoflush=False, bind=eng)
    try:
        with eng.connect() as conn:
            assert conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == "0017"
            tables = set(inspect(conn).get_table_names())
            assert "correction_proposals" in tables
            assert "correction_proposal_items" in tables
            rt_cols = {c["name"] for c in inspect(conn).get_columns("review_tasks")}
            assert "correction_proposal_id" in rt_cols

            triggers = {
                r[0] for r in conn.execute(text("SELECT name FROM sqlite_master WHERE type='trigger'"))
            }
            assert {
                "trg_review_decisions_no_update",
                "trg_review_decisions_no_delete",
                "trg_prevent_corr_prop_physical_delete",
                "trg_prevent_corr_item_physical_delete",
                "trg_enforce_correction_decision_binding",
            }.issubset(triggers)

        # Verify 0017 constraints & triggers at DB level
        with Session() as s:
            now_dt = datetime.now(timezone.utc)
            user = User(
                username="mig17_maker",
                email="mig17_maker@songnhat.vn",
                password_hash="h",
                full_name="Maker",
            )
            approver = User(
                username="mig17_checker",
                email="mig17_checker@songnhat.vn",
                password_hash="h",
                full_name="Checker",
            )
            canon = CanonicalEntity(canonical_code="CAN-ACC-M17", entity_type="ACCOUNT", status="ACTIVE")
            sys_a = s.query(SourceSystem).filter_by(source_code="CRM_A").first()
            batch = ImportBatch(
                batch_code="M17-B1",
                source_system_id=sys_a.id,
                batch_type="FULL",
                file_name="m17.csv",
                file_checksum="m17-chk",
                file_size_bytes=10,
                total_rows_received=1,
                total_rows_valid=1,
                status="COMPLETED",
            )
            s.add_all([user, approver, canon, batch])
            s.flush()

            rec = SourceRecord(
                source_system_id=sys_a.id,
                import_batch_id=batch.id,
                source_key="M17-K1",
                entity_type="ACCOUNT",
                status="ACTIVE",
                record_payload={"legal_name": "Mig Co"},
            )
            s.add(rec)
            s.flush()
            ver = SourceRecordVersion(
                source_record_id=rec.id,
                version_number=1,
                import_batch_id=batch.id,
                row_anchor_hash="m17-anch",
                raw_payload={"legal_name": "Mig Co"},
                checksum="m17-ver",
                effective_from=now_dt,
                is_current=True,
            )
            s.add(ver)
            s.flush()
            mem = CanonicalMembership(
                canonical_entity_id=canon.id,
                source_record_id=rec.id,
                source_record_version_id=ver.id,
                entity_type="ACCOUNT",
                valid_from=now_dt,
                status="USABLE",
            )
            s.add(mem)
            s.commit()

            # Check reject persist_must_not_merge = False
            with pytest.raises(IntegrityError):
                s.execute(
                    text(
                        "INSERT INTO correction_proposals ("
                        "id, proposal_code, canonical_entity_id, entity_type, change_type, target_mode, "
                        "status, snapshot_fingerprint, decision_rationale, before_state_json, after_preview_json, "
                        "persist_must_not_merge, proposed_by, proposed_at, created_at, updated_at"
                        ") VALUES (:id, 'CP-BAD', :ce, 'ACCOUNT', 'UNLINK', 'NONE', 'PENDING_APPROVAL', "
                        "'fp', 'rationale', '{}', '{}', 0, :pb, :now, :now, :now)"
                    ),
                    {"id": str(uuid.uuid4()), "ce": str(canon.id), "pb": str(user.id), "now": now_dt},
                )
            s.rollback()

            prop = CorrectionProposal(
                proposal_code="CP-M17-1",
                canonical_entity_id=canon.id,
                entity_type="ACCOUNT",
                change_type="UNLINK",
                target_mode="NONE",
                status="PENDING_APPROVAL",
                snapshot_fingerprint="a" * 64,
                decision_rationale="Unlink M17 test",
                before_state_json={},
                after_preview_json={},
                persist_must_not_merge=True,
                proposed_by=user.id,
                proposed_at=now_dt,
                created_at=now_dt,
                updated_at=now_dt,
            )
            s.add(prop)
            s.flush()

            item = CorrectionProposalItem(
                correction_proposal_id=prop.id,
                source_record_id=rec.id,
                expected_active_membership_id=mem.id,
                expected_source_record_version_id=ver.id,
                source_system_code="CRM_A",
                source_key="M17-K1",
                version_number=1,
                created_at=now_dt,
            )
            s.add(item)
            task_id = uuid.uuid4()
            s.execute(
                ReviewTask.__table__.insert().values(
                    id=task_id,
                    task_code="TSK-M17-1",
                    task_type="CORRECTION_REVIEW",
                    correction_proposal_id=prop.id,
                    status="OPEN",
                    priority="MEDIUM",
                    created_at=now_dt,
                    updated_at=now_dt,
                )
            )
            s.flush()

            # Check 3-way target exclusivity blocks setting both candidate_pair_id and correction_proposal_id
            with pytest.raises(IntegrityError):
                s.execute(
                    text("UPDATE review_tasks SET candidate_pair_id = :pid WHERE id = :tid"),
                    {"pid": str(uuid.uuid4()), "tid": str(task_id)},
                )
            s.rollback()

            # Re-verify physical delete is blocked and downgrade refuses when W08 data exists
            prop_count = s.query(CorrectionProposal).count()
            assert prop_count == 0  # rolled back above; insert and commit for downgrade guard check
            prop2 = CorrectionProposal(
                proposal_code="CP-M17-2",
                canonical_entity_id=canon.id,
                entity_type="ACCOUNT",
                change_type="UNLINK",
                target_mode="NONE",
                status="PENDING_APPROVAL",
                snapshot_fingerprint="b" * 64,
                decision_rationale="Keep for downgrade guard",
                before_state_json={},
                after_preview_json={},
                persist_must_not_merge=True,
                proposed_by=user.id,
                proposed_at=now_dt,
                created_at=now_dt,
                updated_at=now_dt,
            )
            s.add(prop2)
            s.commit()

            with pytest.raises(IntegrityError):
                s.execute(
                    text("DELETE FROM correction_proposals WHERE id = :id"),
                    {"id": str(prop2.id)},
                )
            s.rollback()

            # Binding trigger blocks linking an unrelated ReviewDecision
            fake_dec_id = str(uuid.uuid4())
            with pytest.raises(IntegrityError):
                s.execute(
                    text("UPDATE correction_proposals SET review_decision_id = :did WHERE id = :pid"),
                    {"did": fake_dec_id, "pid": str(prop2.id)},
                )
            s.rollback()

        eng.dispose()
        with pytest.raises(RuntimeError, match="W08 correction data exists"):
            sqlite_migrate(db_path, "0016", downgrade=True, foreign_keys=True)

        eng = _sqlite_engine(db_path)
        with eng.connect() as conn:
            assert conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == "0017"
            assert conn.execute(text("SELECT COUNT(*) FROM correction_proposals")).scalar_one() == 1
    finally:
        eng.dispose()
