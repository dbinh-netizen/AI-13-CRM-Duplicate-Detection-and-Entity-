"""RFP compliance hardening: SEC 01-06, DAT 02-03, MAT 02/07/08, Annex C.

Revision ID: 0015
Revises: 0014
Create Date: 2026-12-16

Aligns database schema and governance seed data with SongNhat RFP:
1. SEC 01 (Admin no-write): Revoke direct production write permissions
   (RECORD_EDIT, DECISION_PROPOSE, DECISION_APPROVE, CANONICAL_MERGE, CANONICAL_SPLIT)
   from ADMINISTRATOR in role_permissions.
2. SEC 01 & SEC 03 (Access scoping): Create `user_access_scopes` table mapping users
   to source_system_id / entity_type / access_label.
3. SEC 02 (Immediate revocation): Add `revoked_at` and `token_version` to `users`.
4. DAT 02, DAT 03, MAT 02, MAT 08:
   - `source_records.exclusion_reason`
   - `source_record_versions.is_tombstone`
   - `source_identifiers.is_usable`
   - `matching_runs`: add `HELD` status & `chk_match_run_no_complete_on_breach`
   - `run_sources`: add `cutoff_skew_seconds` & `uq_run_source_per_system`
5. MAT 07 (Reopen & constraint history):
   - `review_tasks.reopen_reason`
   - `pair_decision_constraints`: add `superseded_by_decision_id`, replace hard unique
     with partial unique index `uq_active_pair_constraint_endpoints`.
6. SEC 05, SEC 06 & Annex C (Audit, Deletion Ledger, Legal Holds, Retention):
   - `audit_events`: expand `chk_audit_action` with DEFER, HOLD, UNLINK, SUPERSEDE, REVOKE, BREAK_GLASS
   - `deletion_ledger`: add `erasure_category` & `reapplied_at`
   - Create `legal_holds` table with `hold_owner_id` & `review_date`
   - Seed Annex C default retention policies (90 days raw/features, 365 days approved/decisions/exports).
"""
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Sequence, Union
import uuid

from alembic import op
import sqlalchemy as sa
from sqlalchemy.sql import text
from backend.models.base import GUIDType, ISOUtcDateTime


revision: str = "0015"
down_revision: Union[str, None] = "0014"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

REBUILT_TABLES = (
    "audit_events",
    "deletion_ledger",
    "matching_runs",
    "pair_decision_constraints",
    "run_sources",
    "users",
)

ADMIN_REVOKED_PERMS = (
    "RECORD_EDIT",
    "DECISION_PROPOSE",
    "DECISION_APPROVE",
    "CANONICAL_MERGE",
    "CANONICAL_SPLIT",
)

ANNEX_C_RETENTION_POLICIES = (
    ("IMPORT_BATCHES_RAW_RETENTION", "import_batches", None, 90, "ARCHIVE"),
    ("NORMALIZED_FEATURES_RETENTION", "normalized_features", None, 90, "HARD_DELETE"),
    ("CANONICAL_MEMBERSHIPS_RETENTION", "canonical_memberships", None, 365, "ARCHIVE"),
    ("REVIEW_DECISIONS_RETENTION", "review_decisions", None, 365, "ARCHIVE"),
    ("EXPORT_JOBS_RETENTION", "export_jobs", None, 365, "ARCHIVE"),
)


@contextmanager
def _sqlite_batch_safe(connection, tables=REBUILT_TABLES):
    """Suspend SQLite FK checks during batch table rebuilds and preserve all triggers."""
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
                    raise RuntimeError("Revision 0015 left SQLite foreign key violations.")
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

    if dialect == "sqlite":
        with _sqlite_batch_safe(bind):
            _upgrade_schema(bind, dialect)
    else:
        _upgrade_schema(bind, dialect)


def _upgrade_schema(bind, dialect: str) -> None:
    false_default = sa.text("0") if dialect == "sqlite" else sa.text("false")
    true_default = sa.text("1") if dialect == "sqlite" else sa.text("true")

    # 1. users: revoked_at, token_version (SEC 02)
    with op.batch_alter_table("users") as batch_op:
        batch_op.add_column(sa.Column("revoked_at", ISOUtcDateTime(), nullable=True))
        batch_op.add_column(sa.Column("token_version", sa.Integer(), nullable=False, server_default="1"))
        batch_op.create_check_constraint("chk_user_token_version_positive", "token_version >= 1")

    # 2. user_access_scopes (SEC 01, SEC 03)
    op.create_table(
        "user_access_scopes",
        sa.Column("id", GUIDType, primary_key=True),
        sa.Column("user_id", GUIDType, sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True),
        sa.Column("source_system_id", GUIDType, sa.ForeignKey("source_systems.id", ondelete="CASCADE"), nullable=True, index=True),
        sa.Column("entity_type", sa.String(50), nullable=True, index=True),
        sa.Column("access_label", sa.String(100), nullable=True, index=True),
        sa.Column("can_export", sa.Boolean(), nullable=False, server_default=false_default),
        sa.Column("granted_by", GUIDType, sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("granted_at", ISOUtcDateTime(), nullable=False),
        sa.Column("revoked_at", ISOUtcDateTime(), nullable=True),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=true_default, index=True),
        sa.UniqueConstraint(
            "user_id", "source_system_id", "entity_type", "access_label",
            name="uq_user_access_scope",
        ),
        sa.CheckConstraint(
            "entity_type IS NULL OR entity_type IN ('ACCOUNT', 'CONTACT')",
            name="chk_user_scope_entity_type",
        ),
    )

    # 3. Simple column additions (preserve triggers on source_records & source_record_versions)
    op.add_column("source_records", sa.Column("exclusion_reason", sa.Text(), nullable=True))
    op.add_column(
        "source_record_versions",
        sa.Column("is_tombstone", sa.Boolean(), nullable=False, server_default=false_default),
    )
    op.add_column(
        "source_identifiers",
        sa.Column("is_usable", sa.Boolean(), nullable=False, server_default=true_default),
    )
    op.add_column("review_tasks", sa.Column("reopen_reason", sa.Text(), nullable=True))

    # 4. matching_runs: HELD status + no COMPLETED when ceiling_breached (MAT 08)
    with op.batch_alter_table("matching_runs") as batch_op:
        batch_op.drop_constraint("chk_match_run_status", type_="check")
        batch_op.create_check_constraint(
            "chk_match_run_status",
            "status IN ('PENDING', 'RUNNING', 'COMPLETED', 'HELD', 'FAILED', 'CANCELLED')",
        )
        batch_op.create_check_constraint(
            "chk_match_run_no_complete_on_breach",
            "(NOT ceiling_breached) OR (status <> 'COMPLETED')",
        )

    # 5. run_sources: cutoff_skew_seconds + unique(matching_run_id, source_system_id) (DAT 03)
    with op.batch_alter_table("run_sources") as batch_op:
        batch_op.add_column(sa.Column("cutoff_skew_seconds", sa.Integer(), nullable=True))
        batch_op.create_unique_constraint(
            "uq_run_source_per_system",
            ["matching_run_id", "source_system_id"],
        )

    # 6. pair_decision_constraints: history-preserving partial unique index + superseded_by_decision_id (MAT 07)
    with op.batch_alter_table("pair_decision_constraints") as batch_op:
        batch_op.drop_constraint("uq_pair_constraint_endpoints", type_="unique")
        batch_op.add_column(sa.Column("superseded_by_decision_id", GUIDType(), nullable=True))
        batch_op.create_foreign_key(
            "fk_pair_constraint_superseded_by",
            "review_decisions",
            ["superseded_by_decision_id"],
            ["id"],
            ondelete="SET NULL",
        )
        batch_op.create_index(
            "ix_pair_decision_constraints_superseded_by_decision_id",
            ["superseded_by_decision_id"],
        )
    op.create_index(
        "uq_active_pair_constraint_endpoints",
        "pair_decision_constraints",
        ["source_record_a_id", "source_record_b_id"],
        unique=True,
        sqlite_where=sa.text("is_active = 1"),
        postgresql_where=sa.text("is_active IS TRUE"),
    )

    # 7. audit_events: expand chk_audit_action (SEC 05)
    with op.batch_alter_table("audit_events") as batch_op:
        batch_op.drop_constraint("chk_audit_action", type_="check")
        batch_op.create_check_constraint(
            "chk_audit_action",
            "action IN ('CREATE', 'UPDATE', 'DELETE', 'PROPOSE', 'APPROVE', 'REJECT', "
            "'DEFER', 'HOLD', 'UNLINK', 'SPLIT', 'MERGE', 'SUPERSEDE', 'EXPORT', 'LOGIN', 'REVOKE', 'BREAK_GLASS')",
        )

    # 8. deletion_ledger: erasure_category + reapplied_at (SEC 06, Annex C)
    with op.batch_alter_table("deletion_ledger") as batch_op:
        batch_op.add_column(
            sa.Column("erasure_category", sa.String(50), nullable=False, server_default="LEGAL_ERASURE")
        )
        batch_op.add_column(sa.Column("reapplied_at", ISOUtcDateTime(), nullable=True))
        batch_op.create_check_constraint(
            "chk_deletion_erasure_category",
            "erasure_category IN ('CORRECTION', 'LEGAL_ERASURE', 'BUSINESS_DECISION')",
        )

    # 9. legal_holds (SEC 06, Annex C)
    op.create_table(
        "legal_holds",
        sa.Column("id", GUIDType, primary_key=True),
        sa.Column("hold_code", sa.String(100), unique=True, nullable=False, index=True),
        sa.Column("target_table", sa.String(100), nullable=False, index=True),
        sa.Column("target_record_id", sa.String(100), nullable=False, index=True),
        sa.Column("hold_owner_id", GUIDType, sa.ForeignKey("users.id", ondelete="RESTRICT"), nullable=False, index=True),
        sa.Column("hold_reason", sa.Text(), nullable=False),
        sa.Column("review_date", ISOUtcDateTime(), nullable=False, index=True),
        sa.Column("status", sa.String(50), nullable=False, server_default="ACTIVE", index=True),
        sa.Column("released_at", ISOUtcDateTime(), nullable=True),
        sa.Column("released_by", GUIDType, sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("created_at", ISOUtcDateTime(), nullable=False),
        sa.UniqueConstraint("hold_code", name="uq_legal_holds_code"),
        sa.CheckConstraint("status IN ('ACTIVE', 'RELEASED', 'EXPIRED')", name="chk_legal_hold_status"),
    )

    # 10. SEC 01 seed fix: remove direct production data write permissions from ADMINISTRATOR
    admin_row = bind.execute(
        text("SELECT id FROM roles WHERE role_code = 'ADMINISTRATOR'")
    ).fetchone()
    if admin_row is not None:
        admin_id = str(admin_row[0])
        for perm_code in ADMIN_REVOKED_PERMS:
            perm_row = bind.execute(
                text("SELECT id FROM permissions WHERE permission_code = :code"),
                {"code": perm_code},
            ).fetchone()
            if perm_row is not None:
                bind.execute(
                    text("DELETE FROM role_permissions WHERE role_id = :rid AND permission_id = :pid"),
                    {"rid": admin_id, "pid": str(perm_row[0])},
                )

    # 11. Annex C default retention policies
    now_iso = datetime.now(timezone.utc).isoformat()
    active_val = 1 if dialect == "sqlite" else True
    for pol_name, target_tbl, ent_type, days, action in ANNEX_C_RETENTION_POLICIES:
        exists = bind.execute(
            text(
                "SELECT id FROM retention_policies WHERE target_table = :tbl "
                "AND (entity_type = :etype OR (entity_type IS NULL AND :etype IS NULL))"
            ),
            {"tbl": target_tbl, "etype": ent_type},
        ).fetchone()
        if not exists:
            bind.execute(
                text(
                    "INSERT INTO retention_policies "
                    "(id, policy_name, target_table, entity_type, retention_days, action_on_expiry, is_active, created_at) "
                    "VALUES (:id, :name, :tbl, :etype, :days, :action, :active, :now)"
                ),
                {
                    "id": str(uuid.uuid4()),
                    "name": pol_name,
                    "tbl": target_tbl,
                    "etype": ent_type,
                    "days": days,
                    "action": action,
                    "active": active_val,
                    "now": now_iso,
                },
            )


def downgrade() -> None:
    bind = op.get_bind()
    dialect = bind.dialect.name
    if dialect not in ("sqlite", "postgresql"):
        raise RuntimeError(f"Revision {revision} does not support {dialect}")

    if dialect == "sqlite":
        with _sqlite_batch_safe(bind):
            _downgrade_schema(bind)
    else:
        _downgrade_schema(bind)


def _downgrade_schema(bind) -> None:
    now_iso = datetime.now(timezone.utc).isoformat()

    # Remove Annex C seeded policies
    for pol_name, _, _, _, _ in ANNEX_C_RETENTION_POLICIES:
        bind.execute(
            text("DELETE FROM retention_policies WHERE policy_name = :name"),
            {"name": pol_name},
        )

    # Restore ADMINISTRATOR permissions from revision 0009
    admin_row = bind.execute(
        text("SELECT id FROM roles WHERE role_code = 'ADMINISTRATOR'")
    ).fetchone()
    if admin_row is not None:
        admin_id = str(admin_row[0])
        for perm_code in ADMIN_REVOKED_PERMS:
            perm_row = bind.execute(
                text("SELECT id FROM permissions WHERE permission_code = :code"),
                {"code": perm_code},
            ).fetchone()
            if perm_row is not None:
                pid = str(perm_row[0])
                exists = bind.execute(
                    text("SELECT role_id FROM role_permissions WHERE role_id = :rid AND permission_id = :pid"),
                    {"rid": admin_id, "pid": pid},
                ).fetchone()
                if not exists:
                    bind.execute(
                        text("INSERT INTO role_permissions (role_id, permission_id, granted_at) VALUES (:rid, :pid, :now)"),
                        {"rid": admin_id, "pid": pid, "now": now_iso},
                    )

    op.drop_table("legal_holds")

    with op.batch_alter_table("deletion_ledger") as batch_op:
        batch_op.drop_constraint("chk_deletion_erasure_category", type_="check")
        batch_op.drop_column("reapplied_at")
        batch_op.drop_column("erasure_category")

    with op.batch_alter_table("audit_events") as batch_op:
        batch_op.drop_constraint("chk_audit_action", type_="check")
        batch_op.create_check_constraint(
            "chk_audit_action",
            "action IN ('CREATE', 'UPDATE', 'DELETE', 'PROPOSE', 'APPROVE', 'REJECT', 'SPLIT', 'MERGE', 'EXPORT', 'LOGIN')",
        )

    op.drop_index("uq_active_pair_constraint_endpoints", table_name="pair_decision_constraints")
    with op.batch_alter_table("pair_decision_constraints") as batch_op:
        batch_op.drop_index("ix_pair_decision_constraints_superseded_by_decision_id")
        batch_op.drop_constraint("fk_pair_constraint_superseded_by", type_="foreignkey")
        batch_op.drop_column("superseded_by_decision_id")
        batch_op.create_unique_constraint(
            "uq_pair_constraint_endpoints",
            ["source_record_a_id", "source_record_b_id"],
        )

    with op.batch_alter_table("run_sources") as batch_op:
        batch_op.drop_constraint("uq_run_source_per_system", type_="unique")
        batch_op.drop_column("cutoff_skew_seconds")

    with op.batch_alter_table("matching_runs") as batch_op:
        batch_op.drop_constraint("chk_match_run_no_complete_on_breach", type_="check")
        batch_op.drop_constraint("chk_match_run_status", type_="check")
        batch_op.create_check_constraint(
            "chk_match_run_status",
            "status IN ('PENDING', 'RUNNING', 'COMPLETED', 'FAILED', 'CANCELLED')",
        )

    op.drop_column("review_tasks", "reopen_reason")
    op.drop_column("source_identifiers", "is_usable")
    op.drop_column("source_record_versions", "is_tombstone")
    op.drop_column("source_records", "exclusion_reason")

    op.drop_table("user_access_scopes")

    with op.batch_alter_table("users") as batch_op:
        batch_op.drop_constraint("chk_user_token_version_positive", type_="check")
        batch_op.drop_column("token_version")
        batch_op.drop_column("revoked_at")
