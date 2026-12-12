"""W07 Canonical Entity Registry integrity constraints.

Revision ID: 0014
Revises: 0013
Create Date: 2026-12-10

Adds:
1. Partial unique index `uq_active_canonical_membership` on `canonical_memberships(source_record_id)`
   WHERE `status = 'USABLE' AND valid_to IS NULL` to guarantee at most one active canonical link
   per source record at the database engine level (SQLite 3.8+ & PostgreSQL 15+).
2. Check constraint `chk_canonical_no_self_redirect` on `canonical_entities` preventing self-redirect
   (`redirect_to_canonical_id IS NULL OR redirect_to_canonical_id <> id`).
"""
from contextlib import contextmanager
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "0014"
down_revision: Union[str, None] = "0013"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


@contextmanager
def _sqlite_batch_safe(connection):
    """Safely suspend SQLite PRAGMA foreign_keys during batch table rebuild, restoring it afterward."""
    driver = connection.connection.driver_connection
    enforced = connection.exec_driver_sql("PRAGMA foreign_keys").scalar_one()
    if not enforced:
        yield
        return

    with op.get_context().autocommit_block():
        connection.exec_driver_sql("PRAGMA foreign_keys = OFF")
        try:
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


def upgrade() -> None:
    bind = op.get_bind()
    dialect = bind.dialect.name
    inspector = sa.inspect(bind)

    # 1. Partial unique index on canonical_memberships for single-active Entity Link per source record
    existing_indexes = {idx["name"] for idx in inspector.get_indexes("canonical_memberships")}
    if "uq_active_canonical_membership" not in existing_indexes:
        op.create_index(
            "uq_active_canonical_membership",
            "canonical_memberships",
            ["source_record_id"],
            unique=True,
            sqlite_where=sa.text("status = 'USABLE' AND valid_to IS NULL"),
            postgresql_where=sa.text("status = 'USABLE' AND valid_to IS NULL"),
        )

    # 2. Prevent self-redirect on canonical_entities
    existing_checks = {ck["name"] for ck in inspector.get_check_constraints("canonical_entities")}
    if "chk_canonical_no_self_redirect" not in existing_checks:
        if dialect == "sqlite":
            with _sqlite_batch_safe(bind):
                with op.batch_alter_table("canonical_entities") as batch_op:
                    batch_op.create_check_constraint(
                        "chk_canonical_no_self_redirect",
                        "redirect_to_canonical_id IS NULL OR redirect_to_canonical_id <> id",
                    )
        elif dialect == "postgresql":
            op.create_check_constraint(
                "chk_canonical_no_self_redirect",
                "canonical_entities",
                "redirect_to_canonical_id IS NULL OR redirect_to_canonical_id <> id",
            )
        else:
            raise RuntimeError(f"Revision {revision} does not support {dialect}")


def downgrade() -> None:
    bind = op.get_bind()
    dialect = bind.dialect.name
    inspector = sa.inspect(bind)

    existing_checks = {ck["name"] for ck in inspector.get_check_constraints("canonical_entities")}
    if "chk_canonical_no_self_redirect" in existing_checks:
        if dialect == "sqlite":
            with _sqlite_batch_safe(bind):
                with op.batch_alter_table("canonical_entities") as batch_op:
                    batch_op.drop_constraint("chk_canonical_no_self_redirect", type_="check")
        elif dialect == "postgresql":
            op.drop_constraint("chk_canonical_no_self_redirect", "canonical_entities", type_="check")
        else:
            raise RuntimeError(f"Revision {revision} does not support {dialect}")

    existing_indexes = {idx["name"] for idx in inspector.get_indexes("canonical_memberships")}
    if "uq_active_canonical_membership" in existing_indexes:
        op.drop_index("uq_active_canonical_membership", table_name="canonical_memberships")
