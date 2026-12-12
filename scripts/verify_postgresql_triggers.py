
"""PostgreSQL integration checks for W05.

Run only against the disposable GitHub Actions database.
"""

import os
import uuid
from pathlib import Path

from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from backend.database import engine
from backend.models.access_control import User, Role, UserRole
from backend.models.intake import (
    SourceSystem,
    ImportBatch,
    SourceRecord,
    MatchingRun,
)
from backend.models.matching import CandidatePair
from backend.models.review import ReviewTask, ReviewDecision
from backend.models.governance import AuditEvent

from backend.review.proposal_service import (
    ProposalService,
    ProposalSubmissionRequest,
    ProposalDecisionType,
)
from backend.review.approval_service import (
    ApprovalService,
    AdjudicationRequest,
    AdjudicationAction,
)


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def passed(case, message):
    print(f"[PASS] {case}: {message}", flush=True)


def verify_environment():
    require(
        os.getenv("GITHUB_ACTIONS") == "true",
        "This script must run in GitHub Actions.",
    )
    require(
        os.getenv("POSTGRES_TRIGGER_TEST") == "1",
        "PostgreSQL trigger testing is not enabled.",
    )
    require(
        os.getenv("APP_ENV") == "integration",
        "APP_ENV must be integration.",
    )
    require(
        engine.dialect.name == "postgresql",
        "PostgreSQL database required.",
    )
    require(
        engine.url.host in ("localhost", "127.0.0.1")
        and engine.url.database == "songnhat_crm_db"
        and engine.url.username == "crm_user",
        "Unexpected test database configuration.",
    )


def verify_revision(connection, migrations):
    heads = migrations.get_heads()
    require(len(heads) == 1, f"Expected one Alembic head, found {heads}.")
    head, = heads
    require(
        any(entry.revision == "0010" for entry in migrations.iterate_revisions(head, "base")),
        f"Alembic head {head} does not include protective migration 0010.",
    )
    revisions = MigrationContext.configure(connection).get_current_heads()
    require(revisions == (head,), f"Expected database revision {head}, found {revisions}.")
    passed("PG-01", f"Alembic revision {head} includes protective migration 0010")


def expect_trigger_error(
    connection, sql, params, expected_message
):
    savepoint = connection.begin_nested()

    try:
        connection.execute(text(sql), params)

    except DBAPIError as exc:
        savepoint.rollback()

        require(
            getattr(exc.orig, "pgcode", None) == "P0001",
            f"Unexpected SQLSTATE: {exc.orig}",
        )
        require(
            expected_message in str(exc.orig),
            f"Unexpected database error: {exc.orig}",
        )

    else:
        savepoint.rollback()
        raise AssertionError(
            "Forbidden operation was not blocked."
        )


def snapshot(connection, table, row_id):
    allowed_tables = {
        "source_records",
        "review_decisions",
        "audit_events",
    }

    require(table in allowed_tables, "Unexpected table.")

    return connection.execute(
        text(
            f"SELECT CAST(row_to_json(t) AS TEXT) "
            f"FROM {table} AS t "
            "WHERE id = CAST(:id AS UUID)"
        ),
        {"id": str(row_id)},
    ).scalar_one()


def create_fixture(session):
    suffix = uuid.uuid4().hex[:12]

    source = session.execute(
        select(SourceSystem).where(
            SourceSystem.source_code == "CRM_A"
        )
    ).scalar_one()

    batch = ImportBatch(
        source_system_id=source.id,
        batch_code=f"CI-BATCH-{suffix}",
        batch_type="FULL",
        file_name="ci_synthetic.csv",
        file_checksum=f"ci-checksum-{suffix}",
        file_size_bytes=100,
        total_rows_received=2,
        total_rows_valid=2,
        total_rows_quarantined=0,
        total_rows_rejected=0,
        status="COMPLETED",
    )
    session.add(batch)
    session.flush()

    records = [
        SourceRecord(
            source_system_id=source.id,
            entity_type="ACCOUNT",
            source_key=f"CI-{suffix}-{index}",
            import_batch_id=batch.id,
            record_payload={
                "company_name": f"CI Synthetic Company {index}"
            },
            status="VALID",
        )
        for index in (1, 2)
    ]
    session.add_all(records)
    session.flush()

    run = MatchingRun(
        run_code=f"CI-RUN-{suffix}",
        entity_pool="ACCOUNT",
        status="COMPLETED",
        total_candidates=1,
        ceiling_breached=False,
    )
    session.add(run)
    session.flush()

    left_id, right_id = sorted(
        [records[0].id, records[1].id]
    )

    pair = CandidatePair(
        matching_run_id=run.id,
        left_source_record_id=left_id,
        right_source_record_id=right_id,
        entity_type="ACCOUNT",
        total_score=90.0,
        decision_tier="REVIEW_REQUIRED",
        proposed_category="SUSPECTED_DUPLICATE",
    )
    session.add(pair)
    session.flush()

    maker = User(
        username=f"ci_maker_{suffix}",
        email=f"maker_{suffix}@example.invalid",
        password_hash="CI_TEST_ONLY",
        full_name="CI Maker",
        status="ACTIVE",
        is_active=True,
    )

    checker = User(
        username=f"ci_checker_{suffix}",
        email=f"checker_{suffix}@example.invalid",
        password_hash="CI_TEST_ONLY",
        full_name="CI Checker",
        status="ACTIVE",
        is_active=True,
    )

    session.add_all([maker, checker])
    session.flush()

    roles = {
        role.role_code: role.id
        for role in session.execute(
            select(Role)
        ).scalars()
    }

    session.add_all([
        UserRole(
            user_id=maker.id,
            role_id=roles["DATA_STEWARD"],
        ),
        UserRole(
            user_id=maker.id,
            role_id=roles["APPROVER"],
        ),
        UserRole(
            user_id=checker.id,
            role_id=roles["APPROVER"],
        ),
    ])

    task = ReviewTask(
        task_code=f"CI-TASK-{suffix}",
        task_type="PAIR",
        candidate_pair_id=pair.id,
        status="OPEN",
        priority="MEDIUM",
    )
    session.add(task)
    session.flush()

    result = {
        "record_id": records[0].id,
        "task_id": task.id,
        "maker_id": maker.id,
        "maker_name": maker.username,
        "checker_id": checker.id,
        "checker_name": checker.username,
    }

    session.commit()
    return result


def verify_review_workflow(session, fixture):
    proposal_service = ProposalService()
    approval_service = ApprovalService(
        proposal_service=proposal_service
    )

    task_id = fixture["task_id"]

    proposal_service.submit_proposal(
        session=session,
        request=ProposalSubmissionRequest(
            task_id=str(task_id),
            decision_type=ProposalDecisionType.DISTINCT,
            decision_rationale="CI synthetic review test",
        ),
        proposer_user_id=fixture["maker_id"],
        actor_username=fixture["maker_name"],
    )

    request = AdjudicationRequest(
        task_id=str(task_id),
        action=AdjudicationAction.APPROVE,
        adjudication_notes="CI independent checker test",
    )

    try:
        approval_service.adjudicate_task(
            session=session,
            request=request,
            approver_user_id=fixture["maker_id"],
            actor_username=fixture["maker_name"],
        )
    except PermissionError as exc:
        require(
            "Self-approval" in str(exc),
            f"Unexpected permission error: {exc}",
        )
        session.rollback()
    else:
        raise AssertionError("Self-approval was allowed.")

    decisions = session.execute(
        select(ReviewDecision).where(
            ReviewDecision.review_task_id == task_id
        )
    ).scalars().all()

    require(
        len(decisions) == 0,
        "Self-approval created a decision.",
    )
    passed("PG-10", "Self-approval blocked")

    result = approval_service.adjudicate_task(
        session=session,
        request=request,
        approver_user_id=fixture["checker_id"],
        actor_username=fixture["checker_name"],
    )

    require(
        result.status == "APPROVED",
        "Independent approval failed.",
    )

    decision = session.execute(
        select(ReviewDecision).where(
            ReviewDecision.review_task_id == task_id
        )
    ).scalar_one()

    task = session.get(ReviewTask, task_id)

    require(task.status == "RESOLVED", "Task not resolved.")
    require(
        decision.proposed_by == fixture["maker_id"]
        and decision.approved_by == fixture["checker_id"]
        and decision.status == "APPROVED",
        "Incorrect decision data.",
    )

    decision_id = decision.id

    audit = session.execute(
        select(AuditEvent).where(
            AuditEvent.event_type == "DECISION_APPROVED",
            AuditEvent.target_entity_id == str(decision_id),
        )
    ).scalar_one()

    audit_id = audit.id
    passed("PG-11", "Independent checker approved")

    try:
        approval_service.adjudicate_task(
            session=session,
            request=request,
            approver_user_id=fixture["checker_id"],
            actor_username=fixture["checker_name"],
        )
    except RuntimeError as exc:
        require(
            "already been resolved" in str(exc)
            or "already been adjudicated" in str(exc),
            f"Unexpected runtime error: {exc}",
        )
        session.rollback()
    else:
        raise AssertionError("Repeated approval was allowed.")

    decisions = session.execute(
        select(ReviewDecision).where(
            ReviewDecision.review_task_id == task_id
        )
    ).scalars().all()

    require(
        len(decisions) == 1,
        "Repeated approval changed decision count.",
    )

    passed("PG-12", "Repeated approval blocked")

    session.commit()
    return decision_id, audit_id


def verify_triggers(
    connection, record_id, decision_id, audit_id
):
    before_raw = snapshot(
        connection, "source_records", record_id
    )

    expect_trigger_error(
        connection,
        """
        UPDATE source_records
        SET record_payload = CAST(:payload AS JSON)
        WHERE id = CAST(:id AS UUID)
        """,
        {
            "payload": '{"company_name":"FORBIDDEN CHANGE"}',
            "id": str(record_id),
        },
        "IMMUTABILITY_VIOLATION",
    )

    require(
        snapshot(connection, "source_records", record_id)
        == before_raw,
        "Raw record changed after rejection.",
    )
    passed("PG-03", "Raw payload update blocked")

    savepoint = connection.begin_nested()
    try:
        result = connection.execute(
            text(
                "UPDATE source_records "
                "SET access_label = access_label "
                "WHERE id = CAST(:id AS UUID)"
            ),
            {"id": str(record_id)},
        )
        require(result.rowcount == 1, "Metadata update failed.")
    finally:
        savepoint.rollback()

    passed("PG-04", "Non-payload UPDATE permitted")

    before_decision = snapshot(
        connection, "review_decisions", decision_id
    )

    before_audit = snapshot(
        connection, "audit_events", audit_id
    )

    cases = [
        (
            "PG-05",
            "UPDATE review_decisions "
            "SET decision_rationale = 'FORBIDDEN CHANGE' "
            "WHERE id = CAST(:id AS UUID)",
            decision_id,
            "APPEND_ONLY_VIOLATION",
        ),
        (
            "PG-06",
            "DELETE FROM review_decisions "
            "WHERE id = CAST(:id AS UUID)",
            decision_id,
            "APPEND_ONLY_VIOLATION",
        ),
        (
            "PG-07",
            "UPDATE audit_events "
            "SET actor_username = 'FORBIDDEN CHANGE' "
            "WHERE id = CAST(:id AS UUID)",
            audit_id,
            "APPEND_ONLY_VIOLATION",
        ),
        (
            "PG-08",
            "DELETE FROM audit_events "
            "WHERE id = CAST(:id AS UUID)",
            audit_id,
            "APPEND_ONLY_VIOLATION",
        ),
    ]

    for case, sql, row_id, message in cases:
        expect_trigger_error(
            connection, sql, {"id": str(row_id)}, message
        )
        passed(case, "Forbidden operation blocked")

    require(
        snapshot(connection, "review_decisions", decision_id)
        == before_decision,
        "Review decision changed.",
    )

    require(
        snapshot(connection, "audit_events", audit_id)
        == before_audit,
        "Audit event changed.",
    )

    require(
        snapshot(connection, "source_records", record_id)
        == before_raw,
        "Source record changed.",
    )

    passed("PG-09", "Protected records preserved")


def main():
    verify_environment()

    with engine.connect() as connection:
        transaction = connection.begin()

        try:
            migration_root = Path(__file__).resolve().parents[1] / "backend" / "alembic"
            verify_revision(connection, ScriptDirectory(str(migration_root)))

            triggers = set(connection.execute(
                text("""
                    SELECT event_object_table, trigger_name,
                           event_manipulation
                    FROM information_schema.triggers
                    WHERE trigger_schema = current_schema()
                      AND action_timing = 'BEFORE'
                """)
            ).all())

            expected = {
                (
                    "source_records",
                    "trg_source_records_immutable_raw",
                    "UPDATE",
                ),
                (
                    "review_decisions",
                    "trg_review_decisions_no_update",
                    "UPDATE",
                ),
                (
                    "review_decisions",
                    "trg_review_decisions_no_update",
                    "DELETE",
                ),
                (
                    "audit_events",
                    "trg_audit_events_no_update",
                    "UPDATE",
                ),
                (
                    "audit_events",
                    "trg_audit_events_no_update",
                    "DELETE",
                ),
            }

            require(
                expected.issubset(triggers),
                f"Missing trigger events: {expected - triggers}",
            )
            passed("PG-02", "All required trigger events exist")

            with Session(
                bind=connection,
                join_transaction_mode="create_savepoint",
            ) as session:
                fixture = create_fixture(session)

                decision_id, audit_id = verify_review_workflow(
                    session, fixture
                )

            verify_triggers(
                connection,
                fixture["record_id"],
                decision_id,
                audit_id,
            )

        finally:
            transaction.rollback()
            print("Test transaction rolled back.", flush=True)

    print(
        "PostgreSQL integration verification: 12/12 PASS",
        flush=True,
    )


if __name__ == "__main__":
    main()
