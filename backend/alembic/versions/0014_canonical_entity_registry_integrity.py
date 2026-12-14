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
3. Half-open temporal non-overlap enforcement for `USABLE` canonical memberships, as specified by
   the existing database contract (PostgreSQL exclusion constraint; SQLite insert/update triggers).
"""
from contextlib import contextmanager
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "0014"
down_revision: Union[str, None] = "0013"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _assert_no_existing_membership_overlap(connection) -> None:
    """Fail before DDL rather than silently changing any pre-existing membership rows."""
    dialect = connection.dialect.name
    if dialect == "sqlite":
        infinity = "'9999-12-31 23:59:59.999999'"
    elif dialect == "postgresql":
        infinity = "'infinity'::timestamptz"
    else:
        raise RuntimeError(f"Revision {revision} does not support {dialect}")

    overlap = connection.execute(sa.text(f"""
        SELECT a.id AS first_id, b.id AS second_id
        FROM canonical_memberships AS a
        JOIN canonical_memberships AS b
          ON a.source_record_id = b.source_record_id
         AND a.id < b.id
        WHERE a.status = 'USABLE'
          AND b.status = 'USABLE'
          AND a.valid_from < COALESCE(b.valid_to, {infinity})
          AND b.valid_from < COALESCE(a.valid_to, {infinity})
        LIMIT 1
    """)).first()
    if overlap is not None:
        raise RuntimeError(
            "Revision 0014 cannot enforce non-overlapping USABLE canonical membership intervals: "
            f"existing rows {overlap.first_id} and {overlap.second_id} overlap. "
            "No rows were modified; resolve the data policy before retrying the migration."
        )


def _assert_no_existing_self_redirect(connection) -> None:
    row = connection.execute(sa.text("""
        SELECT id
        FROM canonical_entities
        WHERE redirect_to_canonical_id = id
        LIMIT 1
    """)).first()
    if row is not None:
        raise RuntimeError(
            "Revision 0014 cannot enforce chk_canonical_no_self_redirect: "
            f"canonical entity {row.id} redirects to itself. "
            "No rows were modified; resolve the data policy before retrying the migration."
        )


def _sqlite_create_temporal_triggers() -> None:
    # SQLAlchemy's SQLite DateTime binding stores UTC values as the uniform
    # `YYYY-MM-DD HH:MM:SS.ffffff` representation used here for lexical ordering.
    op.execute(sa.text("""
        CREATE TRIGGER IF NOT EXISTS trg_prevent_membership_temporal_overlap_insert
        BEFORE INSERT ON canonical_memberships
        WHEN NEW.status = 'USABLE'
        BEGIN
          SELECT RAISE(ABORT, 'Overlapping USABLE canonical membership interval detected for source record')
          WHERE EXISTS (
            SELECT 1 FROM canonical_memberships AS existing
            WHERE existing.source_record_id = NEW.source_record_id
              AND existing.status = 'USABLE'
              AND NEW.valid_from < COALESCE(existing.valid_to, '9999-12-31 23:59:59.999999')
              AND COALESCE(NEW.valid_to, '9999-12-31 23:59:59.999999') > existing.valid_from
          );
        END
    """))
    op.execute(sa.text("""
        CREATE TRIGGER IF NOT EXISTS trg_prevent_membership_temporal_overlap_update
        BEFORE UPDATE ON canonical_memberships
        WHEN NEW.status = 'USABLE'
        BEGIN
          SELECT RAISE(ABORT, 'Overlapping USABLE canonical membership interval detected for source record')
          WHERE EXISTS (
            SELECT 1 FROM canonical_memberships AS existing
            WHERE existing.source_record_id = NEW.source_record_id
              AND existing.id <> NEW.id
              AND existing.status = 'USABLE'
              AND NEW.valid_from < COALESCE(existing.valid_to, '9999-12-31 23:59:59.999999')
              AND COALESCE(NEW.valid_to, '9999-12-31 23:59:59.999999') > existing.valid_from
          );
        END
    """))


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
    if dialect not in ("sqlite", "postgresql"):
        raise RuntimeError(f"Revision {revision} does not support {dialect}")

    # Existing historical rows are never rewritten to make this constraint pass.
    _assert_no_existing_self_redirect(bind)
    _assert_no_existing_membership_overlap(bind)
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

    if dialect == "sqlite":
        _sqlite_create_temporal_triggers()
    else:
        op.execute(sa.text("CREATE EXTENSION IF NOT EXISTS btree_gist"))
        constraint_exists = bind.execute(sa.text("""
            SELECT EXISTS (
                SELECT 1
                FROM pg_constraint
                WHERE conname = 'excl_canonical_membership_no_overlap'
                  AND conrelid = 'canonical_memberships'::regclass
            )
        """)).scalar_one()
        if not constraint_exists:
            op.execute(sa.text("""
                ALTER TABLE canonical_memberships
                ADD CONSTRAINT excl_canonical_membership_no_overlap
                EXCLUDE USING GIST (
                    source_record_id WITH =,
                    tstzrange(valid_from, COALESCE(valid_to, 'infinity'::timestamptz), '[)') WITH &&
                )
                WHERE (status = 'USABLE')
            """))


def downgrade() -> None:
    bind = op.get_bind()
    dialect = bind.dialect.name
    inspector = sa.inspect(bind)

    if dialect == "sqlite":
        op.execute(sa.text("DROP TRIGGER IF EXISTS trg_prevent_membership_temporal_overlap_update"))
        op.execute(sa.text("DROP TRIGGER IF EXISTS trg_prevent_membership_temporal_overlap_insert"))
    elif dialect == "postgresql":
        constraint_exists = bind.execute(sa.text("""
            SELECT EXISTS (
                SELECT 1
                FROM pg_constraint
                WHERE conname = 'excl_canonical_membership_no_overlap'
                  AND conrelid = 'canonical_memberships'::regclass
            )
        """)).scalar_one()
        if constraint_exists:
            op.execute(sa.text(
                "ALTER TABLE canonical_memberships DROP CONSTRAINT excl_canonical_membership_no_overlap"
            ))
    else:
        raise RuntimeError(f"Revision {revision} does not support {dialect}")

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
