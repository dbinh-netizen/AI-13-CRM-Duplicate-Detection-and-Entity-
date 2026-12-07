"""Persist W06 review data after the W05 evidence migration.

Revision ID: 0012
Revises: 0011
Create Date: 2026-12-01 17:05:00.000000

Adds schema fields and states referenced by the W06 review design:
1. entity_relationships: Add HELD and SUPERSEDED to status check constraint (HTML Step 5, REV 06).
2. export_jobs: Add SUPERSEDED status + permitted_audience, extraction_at, unresolved_count, superseded_by_job_id (HTML Step 5, REV 07, Annex C).
3. canonical_memberships: Add source_record_version_id FK (Annex C, REV 06).
4. review_tasks & review_decisions: Add DEFERRED status (HTML Step 3, REV 01).
5. canonical_fields: Add precedence_rule, review_decision_id FK, competing_values JSON (REV 04, Annex C).
6. candidate_pairs: Add left_source_record_version_id & right_source_record_version_id FKs (Annex C).
"""
from contextlib import contextmanager
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from backend.models.base import GUIDType, ISOUtcDateTime


# revision identifiers, used by Alembic.
revision: str = "0012"
down_revision: Union[str, None] = "0011"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


NEW_COLUMNS = {
    "candidate_pairs": ("left_source_record_version_id", "right_source_record_version_id"),
    "canonical_memberships": ("source_record_version_id",),
    "canonical_fields": ("precedence_rule", "review_decision_id", "competing_values"),
    "export_jobs": ("permitted_audience", "extraction_at", "superseded_by_job_id", "unresolved_count"),
}
NEW_STATES = {
    "entity_relationships": ("HELD", "SUPERSEDED"),
    "export_jobs": ("SUPERSEDED",),
    "review_tasks": ("DEFERRED",),
    "review_decisions": ("DEFERRED",),
}
REBUILT_TABLES = tuple(sorted(NEW_COLUMNS.keys() | NEW_STATES.keys()))


@contextmanager
def _sqlite_transaction(connection):
    driver = connection.connection.driver_connection
    enforced = connection.exec_driver_sql("PRAGMA foreign_keys").scalar_one()
    if not enforced:
        # Alembic owns the transaction, including its revision update. Take a
        # real SQLite write lock before inspection or DDL under legacy sqlite3.
        if not driver.in_transaction:
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        yield
        return

    if driver.in_transaction:
        raise RuntimeError("Revision 0012 requires an idle SQLite connection when foreign_keys is ON.")

    # SQLite can only change foreign_keys outside a DB transaction. Alembic
    # resumes its revision transaction after this explicit DDL transaction.
    with op.get_context().autocommit_block():
        connection.exec_driver_sql("PRAGMA foreign_keys = OFF")
        try:
            if connection.exec_driver_sql("PRAGMA foreign_keys").scalar_one():
                raise RuntimeError("Cannot suspend SQLite foreign keys for the revision 0012 batch rebuild.")
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            try:
                yield
                connection.exec_driver_sql("COMMIT")
            except BaseException:
                if driver.in_transaction:
                    connection.exec_driver_sql("ROLLBACK")
                raise
        finally:
            connection.exec_driver_sql("PRAGMA foreign_keys = ON")
            if not connection.exec_driver_sql("PRAGMA foreign_keys").scalar_one():
                raise RuntimeError("Could not restore SQLite foreign key enforcement after revision 0012.")


@contextmanager
def _schema_change(*, downgrade=False):
    if op.get_context().as_sql:
        raise RuntimeError("Revision 0012 requires an online connection to verify schema and preserve data.")
    connection = op.get_bind()
    if connection.dialect.name == "postgresql":
        if downgrade:
            # Prevent writers from adding W06 values after the downgrade check.
            tables = ", ".join(REBUILT_TABLES)
            connection.exec_driver_sql(f"LOCK TABLE {tables} IN ACCESS EXCLUSIVE MODE")
        yield connection
        return
    if connection.dialect.name != "sqlite":
        raise RuntimeError("Revision 0012 supports SQLite and PostgreSQL.")

    with _sqlite_transaction(connection):
        if connection.exec_driver_sql("PRAGMA foreign_key_check").first() is not None:
            raise RuntimeError("SQLite has foreign key violations before revision 0012.")
        placeholders = ", ".join("?" for _ in REBUILT_TABLES)
        saved_triggers = connection.exec_driver_sql(
            "SELECT sql FROM sqlite_master WHERE type = 'trigger' "
            f"AND tbl_name IN ({placeholders}) ORDER BY name",
            REBUILT_TABLES,
        ).scalars().all()
        yield connection
        for ddl in saved_triggers:
            connection.exec_driver_sql(ddl)
        if connection.exec_driver_sql("PRAGMA foreign_key_check").first() is not None:
            raise RuntimeError("Revision 0012 would leave SQLite foreign key violations.")


def upgrade() -> None:
    with _schema_change() as connection:
        inspector = sa.inspect(connection)
        provenance = next(col for col in inspector.get_columns("candidate_pair_evidence")
                          if col["name"] == "provenance")
        already_w06 = any(set(columns).intersection(col["name"] for col in inspector.get_columns(table))
                          for table, columns in NEW_COLUMNS.items())
        if not isinstance(provenance["type"], sa.Text) or already_w06:
            raise RuntimeError("Revision 0012 expects PR #13 schema 0011 without pre-existing W06 columns.")
        _upgrade_schema()


def _upgrade_schema() -> None:

    # 1. entity_relationships: Add HELD and SUPERSEDED statuses
    with op.batch_alter_table("entity_relationships") as batch_op:
        batch_op.drop_constraint("chk_rel_status", type_="check")
        batch_op.create_check_constraint(
            "chk_rel_status",
            "status IN ('ACTIVE', 'HELD', 'SUPERSEDED', 'TERMINATED', 'DISPUTED')",
        )

    # 2. export_jobs: Add SUPERSEDED status + manifest columns
    with op.batch_alter_table("export_jobs") as batch_op:
        batch_op.drop_constraint("chk_export_status", type_="check")
        batch_op.add_column(sa.Column("permitted_audience", sa.String(100), nullable=True))
        batch_op.add_column(sa.Column("extraction_at", ISOUtcDateTime(), nullable=True))
        batch_op.add_column(sa.Column("unresolved_count", sa.Integer(), nullable=False, server_default="0"))
        batch_op.add_column(sa.Column("superseded_by_job_id", GUIDType(), nullable=True))
        batch_op.create_foreign_key(
            "fk_export_job_superseded_by",
            "export_jobs",
            ["superseded_by_job_id"],
            ["id"],
            ondelete="SET NULL",
        )
        batch_op.create_index("ix_export_jobs_superseded_by_job_id", ["superseded_by_job_id"])
        batch_op.create_check_constraint(
            "chk_export_status",
            "status IN ('PENDING', 'PROCESSING', 'COMPLETED', 'FAILED', 'SUPERSEDED')",
        )

    # 3. canonical_memberships: Add source_record_version_id
    with op.batch_alter_table("canonical_memberships") as batch_op:
        batch_op.add_column(sa.Column("source_record_version_id", GUIDType(), nullable=True))
        batch_op.create_foreign_key(
            "fk_canon_mem_rec_version",
            "source_record_versions",
            ["source_record_version_id"],
            ["id"],
            ondelete="RESTRICT",
        )
        batch_op.create_index("ix_canonical_memberships_source_record_version_id", ["source_record_version_id"])

    # 4. review_tasks & review_decisions: Add DEFERRED status
    with op.batch_alter_table("review_tasks") as batch_op:
        batch_op.drop_constraint("chk_task_status", type_="check")
        batch_op.create_check_constraint(
            "chk_task_status",
            "status IN ('OPEN', 'IN_PROGRESS', 'RESOLVED', 'DEFERRED', 'ESCALATED', 'CANCELLED')",
        )

    with op.batch_alter_table("review_decisions") as batch_op:
        batch_op.drop_constraint("chk_decision_status", type_="check")
        batch_op.create_check_constraint(
            "chk_decision_status",
            "status IN ('PENDING', 'PROPOSED', 'APPROVED', 'REJECTED', 'DEFERRED', 'SUPERSEDED')",
        )

    # 5. canonical_fields: Add precedence_rule, review_decision_id, competing_values
    with op.batch_alter_table("canonical_fields") as batch_op:
        batch_op.add_column(sa.Column("precedence_rule", sa.String(100), nullable=True))
        batch_op.add_column(sa.Column("review_decision_id", GUIDType(), nullable=True))
        batch_op.add_column(sa.Column("competing_values", sa.JSON(), nullable=True))
        batch_op.create_foreign_key(
            "fk_canon_field_decision",
            "review_decisions",
            ["review_decision_id"],
            ["id"],
            ondelete="SET NULL",
        )
        batch_op.create_index("ix_canonical_fields_review_decision_id", ["review_decision_id"])

    # 6. candidate_pairs: Add left_source_record_version_id, right_source_record_version_id
    with op.batch_alter_table("candidate_pairs") as batch_op:
        batch_op.add_column(sa.Column("left_source_record_version_id", GUIDType(), nullable=True))
        batch_op.add_column(sa.Column("right_source_record_version_id", GUIDType(), nullable=True))
        batch_op.create_foreign_key(
            "fk_cand_pair_left_ver",
            "source_record_versions",
            ["left_source_record_version_id"],
            ["id"],
            ondelete="SET NULL",
        )
        batch_op.create_foreign_key(
            "fk_cand_pair_right_ver",
            "source_record_versions",
            ["right_source_record_version_id"],
            ["id"],
            ondelete="SET NULL",
        )
        batch_op.create_index("ix_candidate_pairs_left_source_record_version_id", ["left_source_record_version_id"])
        batch_op.create_index("ix_candidate_pairs_right_source_record_version_id", ["right_source_record_version_id"])


def downgrade() -> None:
    with _schema_change(downgrade=True) as connection:
        _require_lossless_downgrade(connection)
        _downgrade_schema()


def _require_lossless_downgrade(connection):
    for name, states in NEW_STATES.items():
        table = sa.table(name, sa.column("status"))
        has_new_state = sa.select(sa.literal(1)).select_from(table).where(table.c.status.in_(states)).limit(1)
        if connection.execute(has_new_state).scalar() is not None:
            raise RuntimeError(f"Cannot downgrade revision 0012: {name} contains a W06 status.")

    for name, columns in NEW_COLUMNS.items():
        table = sa.table(name, *(sa.column(column) for column in columns))
        # Only zero is equivalent to the schema's reproducible default.
        meaningful_value = sa.or_(*(
            column.is_not(None) if column.name != "unresolved_count" else column.is_distinct_from(0)
            for column in table.c
        ))
        has_new_data = sa.select(sa.literal(1)).select_from(table).where(meaningful_value).limit(1)
        if connection.execute(has_new_data).scalar() is not None:
            raise RuntimeError(f"Cannot downgrade revision 0012: {name} contains W06 metadata.")


def _downgrade_schema() -> None:

    with op.batch_alter_table("candidate_pairs") as batch_op:
        batch_op.drop_index("ix_candidate_pairs_right_source_record_version_id")
        batch_op.drop_index("ix_candidate_pairs_left_source_record_version_id")
        batch_op.drop_constraint("fk_cand_pair_right_ver", type_="foreignkey")
        batch_op.drop_constraint("fk_cand_pair_left_ver", type_="foreignkey")
        batch_op.drop_column("right_source_record_version_id")
        batch_op.drop_column("left_source_record_version_id")

    with op.batch_alter_table("canonical_fields") as batch_op:
        batch_op.drop_index("ix_canonical_fields_review_decision_id")
        batch_op.drop_constraint("fk_canon_field_decision", type_="foreignkey")
        batch_op.drop_column("competing_values")
        batch_op.drop_column("review_decision_id")
        batch_op.drop_column("precedence_rule")

    with op.batch_alter_table("review_decisions") as batch_op:
        batch_op.drop_constraint("chk_decision_status", type_="check")
        batch_op.create_check_constraint(
            "chk_decision_status",
            "status IN ('PENDING', 'PROPOSED', 'APPROVED', 'REJECTED', 'SUPERSEDED')",
        )

    with op.batch_alter_table("review_tasks") as batch_op:
        batch_op.drop_constraint("chk_task_status", type_="check")
        batch_op.create_check_constraint(
            "chk_task_status",
            "status IN ('OPEN', 'IN_PROGRESS', 'RESOLVED', 'ESCALATED', 'CANCELLED')",
        )

    with op.batch_alter_table("canonical_memberships") as batch_op:
        batch_op.drop_index("ix_canonical_memberships_source_record_version_id")
        batch_op.drop_constraint("fk_canon_mem_rec_version", type_="foreignkey")
        batch_op.drop_column("source_record_version_id")

    with op.batch_alter_table("export_jobs") as batch_op:
        batch_op.drop_constraint("chk_export_status", type_="check")
        batch_op.drop_index("ix_export_jobs_superseded_by_job_id")
        batch_op.drop_constraint("fk_export_job_superseded_by", type_="foreignkey")
        batch_op.drop_column("superseded_by_job_id")
        batch_op.drop_column("unresolved_count")
        batch_op.drop_column("extraction_at")
        batch_op.drop_column("permitted_audience")
        batch_op.create_check_constraint(
            "chk_export_status",
            "status IN ('PENDING', 'PROCESSING', 'COMPLETED', 'FAILED')",
        )

    with op.batch_alter_table("entity_relationships") as batch_op:
        batch_op.drop_constraint("chk_rel_status", type_="check")
        batch_op.create_check_constraint(
            "chk_rel_status",
            "status IN ('ACTIVE', 'TERMINATED', 'DISPUTED')",
        )
