"""W08 Correction Proposals, 3-Way Task Target Exclusivity & Binding Integrity.

Revision ID: 0017
Revises: 0016
Create Date: 2026-12-24

Implements Architecture A:
1. Creates `correction_proposals` and `correction_proposal_items` tables with full FK,
   UNIQUE, and CHECK constraints enforcing BA rules (`SPLIT`/`UNLINK`, `persist_must_not_merge`
   always TRUE, `REJECT` never holding a `review_decision_id`, `APPROVED`/`EXECUTED` requiring a decision).
2. Extends `review_tasks` with `correction_proposal_id` (nullable, UNIQUE, FK RESTRICT) and updates
   `chk_task_target_exclusivity` to 3-way XOR (pair XOR cluster XOR correction_proposal), plus
   `chk_correction_task_type`.
3. Keeps `review_decisions` (`review_task_id NOT NULL`, `uq_review_task_decision`) and all 0010
   append-only triggers completely untouched.
4. Adds SQLite & PostgreSQL triggers blocking physical deletes on correction proposal tables and
   enforcing 3-way binding integrity (`CorrectionProposal` <-> `ReviewTask` <-> `ReviewDecision`).
5. Refuses downgrade whenever any W08 correction data exists so history cannot be silently dropped.
"""
from contextlib import contextmanager
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.sql import text

from backend.models.base import GUIDType, ISOUtcDateTime


revision: str = "0017"
down_revision: Union[str, None] = "0016"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


@contextmanager
def _sqlite_batch_safe(connection, tables=("review_tasks",)):
    """Suspend SQLite FK checks during review_tasks batch rebuild and preserve any triggers."""
    driver = connection.connection.driver_connection
    enforced = connection.exec_driver_sql("PRAGMA foreign_keys").scalar_one()

    placeholders = ", ".join("?" for _ in tables)
    saved_triggers = connection.exec_driver_sql(
        "SELECT sql FROM sqlite_master WHERE type = 'trigger' "
        f"AND tbl_name IN ({placeholders}) ORDER BY name",
        tables,
    ).scalars().all()

    if not enforced:
        yield
        for ddl in saved_triggers:
            if ddl:
                connection.exec_driver_sql(ddl)
        return

    with op.get_context().autocommit_block():
        connection.exec_driver_sql("PRAGMA foreign_keys = OFF")
        try:
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            try:
                yield
                for ddl in saved_triggers:
                    if ddl:
                        connection.exec_driver_sql(ddl)
                if connection.exec_driver_sql("PRAGMA foreign_key_check").first() is not None:
                    raise RuntimeError("Revision 0017 left SQLite foreign key violations.")
                connection.exec_driver_sql("COMMIT")
            except BaseException:
                if driver.in_transaction:
                    connection.exec_driver_sql("ROLLBACK")
                raise
        finally:
            connection.exec_driver_sql("PRAGMA foreign_keys = ON")


def _preflight_upgrade(bind) -> None:
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())
    if "correction_proposals" in tables or "correction_proposal_items" in tables:
        raise RuntimeError(
            "Revision 0017 preflight rejected pre-existing correction proposal tables."
        )
    rt_cols = {c["name"] for c in inspector.get_columns("review_tasks")}
    if "correction_proposal_id" in rt_cols:
        raise RuntimeError(
            "Revision 0017 preflight rejected pre-existing 'review_tasks.correction_proposal_id'."
        )


def _preflight_downgrade(bind) -> None:
    prop_count = bind.execute(text("SELECT COUNT(*) FROM correction_proposals")).scalar_one()
    item_count = bind.execute(text("SELECT COUNT(*) FROM correction_proposal_items")).scalar_one()
    task_count = bind.execute(
        text(
            "SELECT COUNT(*) FROM review_tasks "
            "WHERE correction_proposal_id IS NOT NULL OR task_type = 'CORRECTION_REVIEW'"
        )
    ).scalar_one()
    if prop_count or item_count or task_count:
        raise RuntimeError(
            "Revision 0017 downgrade preflight rejected unsafe downgrade: "
            f"W08 correction data exists (proposals={prop_count}, items={item_count}, tasks={task_count})."
        )


def upgrade() -> None:
    bind = op.get_bind()
    dialect = bind.dialect.name
    if dialect not in ("sqlite", "postgresql"):
        raise RuntimeError(f"Revision {revision} does not support {dialect}")

    _preflight_upgrade(bind)

    if dialect == "sqlite":
        with _sqlite_batch_safe(bind):
            _upgrade_schema(dialect)
    else:
        _upgrade_schema(dialect)


def _upgrade_schema(dialect: str) -> None:
    must_not_merge_expr = (
        "persist_must_not_merge = 1" if dialect == "sqlite" else "persist_must_not_merge IS TRUE"
    )
    true_default = sa.text("1") if dialect == "sqlite" else sa.text("true")

    # 1. correction_proposals
    op.create_table(
        "correction_proposals",
        sa.Column("id", GUIDType, primary_key=True),
        sa.Column("proposal_code", sa.String(100), nullable=False),
        sa.Column(
            "canonical_entity_id",
            GUIDType,
            sa.ForeignKey("canonical_entities.id", ondelete="RESTRICT"),
            nullable=False,
            index=True,
        ),
        sa.Column("entity_type", sa.String(50), nullable=False),
        sa.Column("change_type", sa.String(50), nullable=False),
        sa.Column("target_mode", sa.String(50), nullable=False),
        sa.Column("status", sa.String(50), nullable=False, server_default="PENDING_APPROVAL"),
        sa.Column("snapshot_fingerprint", sa.String(64), nullable=False),
        sa.Column("decision_rationale", sa.Text(), nullable=False),
        sa.Column("evidence_summary", sa.Text(), nullable=True),
        sa.Column("before_state_json", sa.JSON(), nullable=False),
        sa.Column("after_preview_json", sa.JSON(), nullable=False),
        sa.Column("persist_must_not_merge", sa.Boolean(), nullable=False, server_default=true_default),
        sa.Column(
            "proposed_by",
            GUIDType,
            sa.ForeignKey("users.id", ondelete="RESTRICT"),
            nullable=False,
            index=True,
        ),
        sa.Column("proposed_at", ISOUtcDateTime(), nullable=False),
        sa.Column("adjudication_action", sa.String(50), nullable=True),
        sa.Column("adjudication_request_fingerprint", sa.String(64), nullable=True),
        sa.Column(
            "adjudicated_by",
            GUIDType,
            sa.ForeignKey("users.id", ondelete="RESTRICT"),
            nullable=True,
        ),
        sa.Column("adjudicated_at", ISOUtcDateTime(), nullable=True),
        sa.Column("decision_reason", sa.Text(), nullable=True),
        sa.Column("rejection_reason", sa.Text(), nullable=True),
        sa.Column(
            "rejected_by",
            GUIDType,
            sa.ForeignKey("users.id", ondelete="RESTRICT"),
            nullable=True,
        ),
        sa.Column("rejected_at", ISOUtcDateTime(), nullable=True),
        sa.Column("deferred_reason", sa.Text(), nullable=True),
        sa.Column(
            "deferred_by",
            GUIDType,
            sa.ForeignKey("users.id", ondelete="RESTRICT"),
            nullable=True,
        ),
        sa.Column("deferred_at", ISOUtcDateTime(), nullable=True),
        sa.Column("evidence_requested_reason", sa.Text(), nullable=True),
        sa.Column(
            "evidence_requested_by",
            GUIDType,
            sa.ForeignKey("users.id", ondelete="RESTRICT"),
            nullable=True,
        ),
        sa.Column("evidence_requested_at", ISOUtcDateTime(), nullable=True),
        sa.Column(
            "review_decision_id",
            GUIDType,
            nullable=True,
            index=True,
        ),
        sa.Column("executed_at", ISOUtcDateTime(), nullable=True),
        sa.Column("created_at", ISOUtcDateTime(), nullable=False),
        sa.Column("updated_at", ISOUtcDateTime(), nullable=False),
        sa.UniqueConstraint("proposal_code", name="uq_corr_prop_code"),
        sa.UniqueConstraint("review_decision_id", name="uq_corr_prop_review_decision"),
        sa.CheckConstraint("entity_type IN ('ACCOUNT', 'CONTACT')", name="chk_corr_prop_pool"),
        sa.CheckConstraint("change_type IN ('SPLIT', 'UNLINK')", name="chk_corr_prop_type"),
        sa.CheckConstraint(
            "(change_type = 'SPLIT' AND target_mode = 'CREATE_NEW') OR "
            "(change_type = 'UNLINK' AND target_mode = 'NONE')",
            name="chk_corr_prop_target_mode",
        ),
        sa.CheckConstraint(must_not_merge_expr, name="chk_corr_prop_must_not_merge"),
        sa.CheckConstraint(
            "status IN ('PENDING_APPROVAL', 'DEFERRED', 'APPROVED', 'REJECTED', 'REQUEST_MORE_EVIDENCE', 'EXECUTED', 'STALE')",
            name="chk_corr_prop_status",
        ),
        sa.CheckConstraint(
            "status <> 'REJECTED' OR (rejection_reason IS NOT NULL AND rejected_by IS NOT NULL AND rejected_at IS NOT NULL AND review_decision_id IS NULL)",
            name="chk_corr_prop_reject_fields",
        ),
        sa.CheckConstraint(
            "status NOT IN ('PENDING_APPROVAL', 'DEFERRED', 'REJECTED', 'REQUEST_MORE_EVIDENCE', 'STALE') OR review_decision_id IS NULL",
            name="chk_corr_prop_non_approve_no_decision",
        ),
        sa.CheckConstraint(
            "status NOT IN ('APPROVED', 'EXECUTED') OR review_decision_id IS NOT NULL",
            name="chk_corr_prop_approve_decision",
        ),
    )
    op.create_index(
        "ix_corr_prop_entity_status",
        "correction_proposals",
        ["canonical_entity_id", "status"],
    )

    # 2. correction_proposal_items
    op.create_table(
        "correction_proposal_items",
        sa.Column("id", GUIDType, primary_key=True),
        sa.Column(
            "correction_proposal_id",
            GUIDType,
            sa.ForeignKey("correction_proposals.id", ondelete="RESTRICT"),
            nullable=False,
            index=True,
        ),
        sa.Column(
            "source_record_id",
            GUIDType,
            sa.ForeignKey("source_records.id", ondelete="RESTRICT"),
            nullable=False,
            index=True,
        ),
        sa.Column(
            "expected_active_membership_id",
            GUIDType,
            sa.ForeignKey("canonical_memberships.id", ondelete="RESTRICT"),
            nullable=False,
            index=True,
        ),
        sa.Column(
            "expected_source_record_version_id",
            GUIDType,
            sa.ForeignKey("source_record_versions.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("source_system_code", sa.String(100), nullable=False),
        sa.Column("source_key", sa.String(255), nullable=False),
        sa.Column("version_number", sa.Integer(), nullable=False),
        sa.Column("created_at", ISOUtcDateTime(), nullable=False),
        sa.UniqueConstraint(
            "correction_proposal_id", "source_record_id", name="uq_corr_item_prop_rec"
        ),
        sa.UniqueConstraint(
            "correction_proposal_id",
            "expected_active_membership_id",
            name="uq_corr_item_prop_mem",
        ),
    )

    # 3. review_tasks: 3-way exclusivity (Pair XOR Cluster XOR CorrectionProposal)
    with op.batch_alter_table("review_tasks") as batch_op:
        batch_op.drop_constraint("chk_task_target_exclusivity", type_="check")
        batch_op.add_column(sa.Column("correction_proposal_id", GUIDType, nullable=True))
        batch_op.create_foreign_key(
            "fk_review_task_correction_proposal",
            "correction_proposals",
            ["correction_proposal_id"],
            ["id"],
            ondelete="RESTRICT",
        )
        batch_op.create_unique_constraint(
            "uq_review_tasks_correction_proposal",
            ["correction_proposal_id"],
        )
        batch_op.create_index(
            "ix_review_tasks_correction_proposal_id",
            ["correction_proposal_id"],
        )
        batch_op.create_check_constraint(
            "chk_task_target_exclusivity",
            "((candidate_pair_id IS NOT NULL AND candidate_cluster_id IS NULL AND correction_proposal_id IS NULL) OR "
            "(candidate_pair_id IS NULL AND candidate_cluster_id IS NOT NULL AND correction_proposal_id IS NULL) OR "
            "(candidate_pair_id IS NULL AND candidate_cluster_id IS NULL AND correction_proposal_id IS NOT NULL))",
        )
        batch_op.create_check_constraint(
            "chk_correction_task_type",
            "(correction_proposal_id IS NULL AND task_type <> 'CORRECTION_REVIEW') OR "
            "(correction_proposal_id IS NOT NULL AND task_type = 'CORRECTION_REVIEW')",
        )

    # 4. Triggers (SQLite & PostgreSQL 15)
    if dialect == "sqlite":
        _create_sqlite_triggers()
    else:
        _create_postgresql_triggers()


def _create_sqlite_triggers() -> None:
    op.execute(sa.text("""
        CREATE TRIGGER IF NOT EXISTS trg_prevent_corr_prop_physical_delete
        BEFORE DELETE ON correction_proposals
        BEGIN
            SELECT RAISE(ABORT, 'CORRECTION_HISTORY_PROTECTED: correction_proposals cannot be physically deleted');
        END
    """))
    op.execute(sa.text("""
        CREATE TRIGGER IF NOT EXISTS trg_prevent_corr_item_physical_delete
        BEFORE DELETE ON correction_proposal_items
        BEGIN
            SELECT RAISE(ABORT, 'CORRECTION_HISTORY_PROTECTED: correction_proposal_items cannot be physically deleted');
        END
    """))
    op.execute(sa.text("""
        CREATE TRIGGER IF NOT EXISTS trg_enforce_correction_decision_binding_insert
        BEFORE INSERT ON correction_proposals
        FOR EACH ROW
        WHEN NEW.review_decision_id IS NOT NULL
        BEGIN
            SELECT RAISE(ABORT, 'CORRECTION_DECISION_BINDING_MISMATCH: ReviewDecision does not match CorrectionProposal/ReviewTask')
            WHERE NOT EXISTS (
                SELECT 1
                FROM review_decisions rd
                JOIN review_tasks rt ON rt.id = rd.review_task_id
                WHERE rd.id = NEW.review_decision_id
                  AND rt.correction_proposal_id = NEW.id
                  AND rd.decision_type = NEW.change_type
                  AND rd.status = 'APPROVED'
            );
        END
    """))
    op.execute(sa.text("""
        CREATE TRIGGER IF NOT EXISTS trg_enforce_correction_decision_binding
        BEFORE UPDATE OF review_decision_id ON correction_proposals
        FOR EACH ROW
        WHEN NEW.review_decision_id IS NOT NULL
        BEGIN
            SELECT RAISE(ABORT, 'CORRECTION_DECISION_BINDING_MISMATCH: ReviewDecision does not match CorrectionProposal/ReviewTask')
            WHERE NOT EXISTS (
                SELECT 1
                FROM review_decisions rd
                JOIN review_tasks rt ON rt.id = rd.review_task_id
                WHERE rd.id = NEW.review_decision_id
                  AND rt.correction_proposal_id = NEW.id
                  AND rd.decision_type = NEW.change_type
                  AND rd.status = 'APPROVED'
            );
        END
    """))


def _create_postgresql_triggers() -> None:
    op.execute(sa.text("""
        CREATE OR REPLACE FUNCTION fn_prevent_correction_delete()
        RETURNS TRIGGER AS $$
        BEGIN
            RAISE EXCEPTION 'CORRECTION_HISTORY_PROTECTED: % cannot be physically deleted', TG_TABLE_NAME;
        END;
        $$ LANGUAGE plpgsql
    """))
    op.execute(sa.text("""
        CREATE TRIGGER trg_prevent_corr_prop_physical_delete
        BEFORE DELETE ON correction_proposals
        FOR EACH ROW EXECUTE FUNCTION fn_prevent_correction_delete()
    """))
    op.execute(sa.text("""
        CREATE TRIGGER trg_prevent_corr_item_physical_delete
        BEFORE DELETE ON correction_proposal_items
        FOR EACH ROW EXECUTE FUNCTION fn_prevent_correction_delete()
    """))
    op.execute(sa.text("""
        CREATE OR REPLACE FUNCTION fn_enforce_correction_decision_binding()
        RETURNS TRIGGER AS $$
        BEGIN
            IF NEW.review_decision_id IS NOT NULL THEN
                IF NOT EXISTS (
                    SELECT 1
                    FROM review_decisions rd
                    JOIN review_tasks rt ON rt.id = rd.review_task_id
                    WHERE rd.id = NEW.review_decision_id
                      AND rt.correction_proposal_id = NEW.id
                      AND rd.decision_type = NEW.change_type
                      AND rd.status = 'APPROVED'
                ) THEN
                    RAISE EXCEPTION 'CORRECTION_DECISION_BINDING_MISMATCH: ReviewDecision does not match CorrectionProposal/ReviewTask';
                END IF;
            END IF;
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql
    """))
    op.execute(sa.text("""
        CREATE TRIGGER trg_enforce_correction_decision_binding
        BEFORE INSERT OR UPDATE OF review_decision_id ON correction_proposals
        FOR EACH ROW EXECUTE FUNCTION fn_enforce_correction_decision_binding()
    """))


def downgrade() -> None:
    bind = op.get_bind()
    dialect = bind.dialect.name
    if dialect not in ("sqlite", "postgresql"):
        raise RuntimeError(f"Revision {revision} does not support {dialect}")

    _preflight_downgrade(bind)

    if dialect == "sqlite":
        with _sqlite_batch_safe(bind):
            _downgrade_schema(dialect)
    else:
        _downgrade_schema(dialect)


def _downgrade_schema(dialect: str) -> None:
    if dialect == "sqlite":
        op.execute(sa.text("DROP TRIGGER IF EXISTS trg_enforce_correction_decision_binding_insert"))
        op.execute(sa.text("DROP TRIGGER IF EXISTS trg_enforce_correction_decision_binding"))
        op.execute(sa.text("DROP TRIGGER IF EXISTS trg_prevent_corr_item_physical_delete"))
        op.execute(sa.text("DROP TRIGGER IF EXISTS trg_prevent_corr_prop_physical_delete"))
    else:
        op.execute(sa.text("DROP TRIGGER IF EXISTS trg_enforce_correction_decision_binding ON correction_proposals"))
        op.execute(sa.text("DROP TRIGGER IF EXISTS trg_prevent_corr_item_physical_delete ON correction_proposal_items"))
        op.execute(sa.text("DROP TRIGGER IF EXISTS trg_prevent_corr_prop_physical_delete ON correction_proposals"))
        op.execute(sa.text("DROP FUNCTION IF EXISTS fn_enforce_correction_decision_binding()"))
        op.execute(sa.text("DROP FUNCTION IF EXISTS fn_prevent_correction_delete()"))

    with op.batch_alter_table("review_tasks") as batch_op:
        batch_op.drop_constraint("chk_correction_task_type", type_="check")
        batch_op.drop_constraint("chk_task_target_exclusivity", type_="check")
        batch_op.drop_index("ix_review_tasks_correction_proposal_id")
        batch_op.drop_constraint("uq_review_tasks_correction_proposal", type_="unique")
        batch_op.drop_constraint("fk_review_task_correction_proposal", type_="foreignkey")
        batch_op.drop_column("correction_proposal_id")
        batch_op.create_check_constraint(
            "chk_task_target_exclusivity",
            "(candidate_pair_id IS NOT NULL AND candidate_cluster_id IS NULL) OR "
            "(candidate_pair_id IS NULL AND candidate_cluster_id IS NOT NULL)",
        )

    op.drop_table("correction_proposal_items")
    op.drop_index("ix_corr_prop_entity_status", table_name="correction_proposals")
    op.drop_table("correction_proposals")
