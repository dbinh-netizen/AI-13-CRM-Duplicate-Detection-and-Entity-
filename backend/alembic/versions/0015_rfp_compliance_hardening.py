"""RFP compliance hardening: SEC 01-06, DAT 03, MAT 07/08, Annex C.

Revision ID: 0015
Revises: 0014
Create Date: 2026-12-16

Aligns database schema and proposed governance defaults with SongNhat RFP while preserving
100% column compatibility for historical 0012/0013/0014 ORM migration tests:
1. SEC 01 (Admin no-write): Revoke direct production write permissions
   (RECORD_EDIT, DECISION_PROPOSE, DECISION_APPROVE, CANONICAL_MERGE, CANONICAL_SPLIT)
   from ADMINISTRATOR in role_permissions.
2. SEC 01 & SEC 03 (Access scoping): Create `user_access_scopes` table mapping users
   to source_system_id / entity_type / access_label.
3. SEC 02 (Immediate revocation): Create 1:1 `user_security_states` table with
   `token_version >= 1`, `revoked_at`, and `revocation_reason`.
4. DAT 03 & MAT 08:
   - `matching_runs`: add `HELD` status & `chk_match_run_no_complete_on_breach`
   - `run_sources`: add `uq_run_source_per_system` (one batch per source_system per run)
5. MAT 07 (Constraint history):
   - `pair_decision_constraints`: replace hard unique with partial unique index
     `uq_active_pair_constraint_endpoints`.
6. SEC 05, SEC 06 & Annex C (Audit, Deletion Erasure Metadata, Legal Holds, Retention):
   - `audit_events`: expand `chk_audit_action` with DEFER, HOLD, UNLINK, SUPERSEDE, REVOKE, BREAK_GLASS
   - Create 1:1 `deletion_erasure_metadata` (`erasure_category`, `reapplied_at`, VN PDPL default)
   - Create `legal_holds` table with `hold_owner_id` & `review_date`
   - Seed inactive Annex C retention proposals (90 days raw/features, 365 days approved/decisions/exports).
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
    "matching_runs",
    "pair_decision_constraints",
    "run_sources",
)

ADMIN_REVOKED_PERMS = (
    "RECORD_EDIT",
    "DECISION_PROPOSE",
    "DECISION_APPROVE",
    "CANONICAL_MERGE",
    "CANONICAL_SPLIT",
)

DOWNGRADE_EXTENSION_TABLES = (
    "user_access_scopes",
    "user_security_states",
    "deletion_erasure_metadata",
    "legal_holds",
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
    _preflight_run_source_uniqueness(bind)

    false_default = sa.text("0") if dialect == "sqlite" else sa.text("false")
    true_default = sa.text("1") if dialect == "sqlite" else sa.text("true")

    # 1. user_access_scopes (SEC 01, SEC 03)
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

    # Partition the nullable keys without reserving any sentinel values.
    dims = ("source_system_id", "entity_type", "access_label")
    for mask in range(1, 8):
        missing = {name for bit, name in enumerate(dims) if mask & (1 << bit)}
        keys = [name for name in dims if name not in missing]
        predicate = text(" AND ".join(
            f"{name} IS NULL" if name in missing else f"{name} IS NOT NULL" for name in dims
        ))
        op.create_index(f"uq_scope_null_mask_{mask}", "user_access_scopes", ["user_id", *keys],
                        unique=True, sqlite_where=predicate, postgresql_where=predicate)

    # 2. user_security_states (SEC 02: immediate JWT revocation)
    op.create_table(
        "user_security_states",
        sa.Column("user_id", GUIDType, sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("token_version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("revoked_at", ISOUtcDateTime(), nullable=True),
        sa.Column("revocation_reason", sa.Text(), nullable=True),
        sa.Column("updated_at", ISOUtcDateTime(), nullable=False),
        sa.CheckConstraint("token_version >= 1", name="chk_user_sec_token_version_positive"),
    )

    # 3. matching_runs: HELD status + no COMPLETED when ceiling_breached (MAT 08)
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

    # 4. run_sources: unique(matching_run_id, source_system_id) (DAT 03)
    with op.batch_alter_table("run_sources") as batch_op:
        batch_op.create_unique_constraint(
            "uq_run_source_per_system",
            ["matching_run_id", "source_system_id"],
        )

    # 5. pair_decision_constraints: history-preserving partial unique index (MAT 07)
    with op.batch_alter_table("pair_decision_constraints") as batch_op:
        batch_op.drop_constraint("uq_pair_constraint_endpoints", type_="unique")
    op.create_index(
        "uq_active_pair_constraint_endpoints",
        "pair_decision_constraints",
        ["source_record_a_id", "source_record_b_id"],
        unique=True,
        sqlite_where=sa.text("is_active = 1"),
        postgresql_where=sa.text("is_active IS TRUE"),
    )

    # 6. audit_events: expand chk_audit_action (SEC 05)
    with op.batch_alter_table("audit_events") as batch_op:
        batch_op.drop_constraint("chk_audit_action", type_="check")
        batch_op.create_check_constraint(
            "chk_audit_action",
            "action IN ('CREATE', 'UPDATE', 'DELETE', 'PROPOSE', 'APPROVE', 'REJECT', "
            "'DEFER', 'HOLD', 'UNLINK', 'SPLIT', 'MERGE', 'SUPERSEDE', 'EXPORT', 'LOGIN', 'REVOKE', 'BREAK_GLASS')",
        )

    # 7. deletion_erasure_metadata (SEC 06, Annex C)
    op.create_table(
        "deletion_erasure_metadata",
        sa.Column("deletion_ledger_id", GUIDType, sa.ForeignKey("deletion_ledger.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("erasure_category", sa.String(50), nullable=False, server_default="LEGAL_ERASURE"),
        sa.Column("compliance_regulation", sa.String(100), nullable=False, server_default="VN_PDPL_91_2025_QH15"),
        sa.Column("reapplied_at", ISOUtcDateTime(), nullable=True),
        sa.Column("created_at", ISOUtcDateTime(), nullable=False),
        sa.CheckConstraint(
            "erasure_category IN ('CORRECTION', 'LEGAL_ERASURE', 'BUSINESS_DECISION')",
            name="chk_deletion_erasure_category",
        ),
    )

    # 8. legal_holds (SEC 06, Annex C)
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

    # 9. SEC 01 seed fix: remove direct production data write permissions from ADMINISTRATOR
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

    # 10. Inactive Annex C retention proposals; activation requires separate approval.
    now_iso = datetime.now(timezone.utc).isoformat()
    inactive_val = 0 if dialect == "sqlite" else False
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
                    "active": inactive_val,
                    "now": now_iso,
                },
            )


def _preflight_run_source_uniqueness(bind) -> None:
    """Reject legacy duplicates before revision 0015 changes schema or seed data."""
    duplicate_group_count = bind.execute(
        text(
            "SELECT COUNT(*) FROM ("
            "SELECT matching_run_id, source_system_id FROM run_sources "
            "GROUP BY matching_run_id, source_system_id HAVING COUNT(*) > 1"
            ") AS duplicate_run_sources"
        )
    ).scalar_one()
    if not duplicate_group_count:
        return

    limit = 20
    duplicates = bind.execute(
        text(
            "SELECT matching_run_id, source_system_id, COUNT(*) AS row_count "
            "FROM run_sources "
            "GROUP BY matching_run_id, source_system_id "
            "HAVING COUNT(*) > 1 "
            "ORDER BY matching_run_id, source_system_id "
            "LIMIT :limit"
        ),
        {"limit": limit},
    ).fetchall()
    details = "; ".join(
        f"matching_run_id={row.matching_run_id}, "
        f"source_system_id={row.source_system_id}, rows={row.row_count}"
        for row in duplicates
    )
    omitted = duplicate_group_count - len(duplicates)
    if omitted:
        details += f"; additional conflicting pairs omitted={omitted}"

    raise RuntimeError(
        "Revision 0015 preflight rejected existing run_sources duplicates for "
        "uq_run_source_per_system (matching_run_id, source_system_id). "
        f"Resolve these rows explicitly before retrying: {details}"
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
    _preflight_downgrade(bind)

    op.drop_table("legal_holds")
    op.drop_table("deletion_erasure_metadata")

    with op.batch_alter_table("audit_events") as batch_op:
        batch_op.drop_constraint("chk_audit_action", type_="check")
        batch_op.create_check_constraint(
            "chk_audit_action",
            "action IN ('CREATE', 'UPDATE', 'DELETE', 'PROPOSE', 'APPROVE', 'REJECT', 'SPLIT', 'MERGE', 'EXPORT', 'LOGIN')",
        )

    op.drop_index("uq_active_pair_constraint_endpoints", table_name="pair_decision_constraints")
    with op.batch_alter_table("pair_decision_constraints") as batch_op:
        batch_op.create_unique_constraint(
            "uq_pair_constraint_endpoints",
            ["source_record_a_id", "source_record_b_id"],
        )

    with op.batch_alter_table("run_sources") as batch_op:
        batch_op.drop_constraint("uq_run_source_per_system", type_="unique")

    with op.batch_alter_table("matching_runs") as batch_op:
        batch_op.drop_constraint("chk_match_run_no_complete_on_breach", type_="check")
        batch_op.drop_constraint("chk_match_run_status", type_="check")
        batch_op.create_check_constraint(
            "chk_match_run_status",
            "status IN ('PENDING', 'RUNNING', 'COMPLETED', 'FAILED', 'CANCELLED')",
        )

    op.drop_table("user_security_states")
    op.drop_table("user_access_scopes")


def _preflight_downgrade(bind) -> None:
    """Refuse downgrade before mutation when it could lose or invent persisted state."""
    blockers = []

    admin_exists = bind.execute(
        text("SELECT 1 FROM roles WHERE role_code = 'ADMINISTRATOR' LIMIT 1")
    ).first()
    if admin_exists is not None:
        blockers.append(
            "role ADMINISTRATOR exists, but revision 0015 did not persist which of its "
            "five write grants it removed; exact restoration cannot be established"
        )

    for table in DOWNGRADE_EXTENSION_TABLES:
        row_count = bind.execute(text(f"SELECT COUNT(*) FROM {table}")).scalar_one()
        if row_count:
            blockers.append(
                f"extension table {table} contains {row_count} row(s) and would be dropped"
            )

    duplicate_pair_groups = bind.execute(
        text(
            "SELECT COUNT(*) FROM ("
            "SELECT source_record_a_id, source_record_b_id "
            "FROM pair_decision_constraints "
            "GROUP BY source_record_a_id, source_record_b_id HAVING COUNT(*) > 1"
            ") AS duplicate_pair_constraints"
        )
    ).scalar_one()
    if duplicate_pair_groups:
        blockers.append(
            "pair_decision_constraints has "
            f"{duplicate_pair_groups} duplicate endpoint group(s), incompatible with "
            "restored uq_pair_constraint_endpoints"
        )

    held_runs = bind.execute(
        text("SELECT COUNT(*) FROM matching_runs WHERE status = 'HELD'")
    ).scalar_one()
    if held_runs:
        blockers.append(
            f"matching_runs contains {held_runs} HELD row(s), unsupported by revision 0014"
        )

    post_0014_audit_actions = bind.execute(
        text(
            "SELECT COUNT(*) FROM audit_events WHERE action IN "
            "('DEFER', 'HOLD', 'UNLINK', 'SUPERSEDE', 'REVOKE', 'BREAK_GLASS')"
        )
    ).scalar_one()
    if post_0014_audit_actions:
        blockers.append(
            "audit_events contains "
            f"{post_0014_audit_actions} row(s) with actions unsupported by revision 0014"
        )

    if blockers:
        raise RuntimeError(
            "Revision 0015 downgrade preflight rejected unsafe downgrade: "
            + "; ".join(blockers)
            + ". Preserve the data or resolve the compatibility state explicitly before retrying."
        )
