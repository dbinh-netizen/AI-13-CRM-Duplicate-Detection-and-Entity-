"""RFP & Walkthrough Principles Completeness Alignment

Revision ID: 0011
Revises: 0010
Create Date: 2026-12-01 17:05:00.000000

Closes remaining 6 technical gaps against SongNhat RFP (REV 01, REV 04, REV 06, REV 07, Annex C)
and crm_entity_resolution_walkthrough_principles.html:
1. entity_relationships: Add HELD and SUPERSEDED to status check constraint (HTML Step 5, REV 06).
2. export_jobs: Add SUPERSEDED status + permitted_audience, extraction_at, unresolved_count, superseded_by_job_id (HTML Step 5, REV 07, Annex C).
3. canonical_memberships: Add source_record_version_id FK (Annex C, REV 06).
4. review_tasks & review_decisions: Add DEFERRED status (HTML Step 3, REV 01).
5. canonical_fields: Add precedence_rule, review_decision_id FK, competing_values JSON (REV 04, Annex C).
6. candidate_pairs: Add left_source_record_version_id & right_source_record_version_id FKs (Annex C).
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from backend.models.base import GUIDType, ISOUtcDateTime


# revision identifiers, used by Alembic.
revision: str = "0011"
down_revision: Union[str, None] = "0010"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    dialect = bind.dialect.name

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

    # Re-create SQLite append-only triggers on review_decisions after batch_alter_table rebuild
    if dialect == "sqlite":
        op.execute("""
            CREATE TRIGGER IF NOT EXISTS trg_review_decisions_no_update
            BEFORE UPDATE ON review_decisions
            FOR EACH ROW
            BEGIN
                SELECT RAISE(ABORT, 'APPEND_ONLY_VIOLATION: review_decisions cannot be updated');
            END;
        """)
        op.execute("""
            CREATE TRIGGER IF NOT EXISTS trg_review_decisions_no_delete
            BEFORE DELETE ON review_decisions
            FOR EACH ROW
            BEGIN
                SELECT RAISE(ABORT, 'APPEND_ONLY_VIOLATION: review_decisions cannot be deleted');
            END;
        """)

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
    bind = op.get_bind()
    dialect = bind.dialect.name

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

    if dialect == "sqlite":
        op.execute("""
            CREATE TRIGGER IF NOT EXISTS trg_review_decisions_no_update
            BEFORE UPDATE ON review_decisions
            FOR EACH ROW
            BEGIN
                SELECT RAISE(ABORT, 'APPEND_ONLY_VIOLATION: review_decisions cannot be updated');
            END;
        """)
        op.execute("""
            CREATE TRIGGER IF NOT EXISTS trg_review_decisions_no_delete
            BEFORE DELETE ON review_decisions
            FOR EACH ROW
            BEGIN
                SELECT RAISE(ABORT, 'APPEND_ONLY_VIOLATION: review_decisions cannot be deleted');
            END;
        """)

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
