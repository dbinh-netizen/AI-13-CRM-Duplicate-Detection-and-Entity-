"""Expand candidate evidence provenance to preserve full version and policy metadata."""

from alembic import op
import sqlalchemy as sa


revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None

TABLE = "candidate_pair_evidence"


def upgrade() -> None:
    # SQLite recreates this leaf table. Alembic copies its data, named checks,
    # outbound FK and candidate pair index. Revision 0010's triggers are on other tables.
    with op.batch_alter_table(TABLE) as batch_op:
        batch_op.alter_column("provenance", existing_type=sa.String(100),
                              type_=sa.Text(), existing_nullable=False)


def downgrade() -> None:
    if op.get_context().as_sql:
        raise RuntimeError("Revision 0011 requires an online downgrade to check provenance length.")

    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.execute("LOCK TABLE candidate_pair_evidence IN ACCESS EXCLUSIVE MODE")
    elif bind.dialect.name == "sqlite":
        # Acquire a SQLite write lock before checking the rows and rebuilding the table.
        op.execute("UPDATE candidate_pair_evidence SET provenance = provenance WHERE 0")

    evidence = sa.table(TABLE, sa.column("provenance", sa.Text()))
    too_long = sa.select(sa.literal(1)).select_from(evidence).where(
        sa.func.length(evidence.c.provenance) > 100,
    ).limit(1)
    if bind.execute(too_long).scalar() is not None:
        raise RuntimeError("Cannot downgrade revision 0011: evidence provenance exceeds 100 characters.")

    with op.batch_alter_table(TABLE) as batch_op:
        batch_op.alter_column("provenance", existing_type=sa.Text(),
                              type_=sa.String(100), existing_nullable=False)
