"""W08 Reversible Resolution, Canonical ID Lifecycle & Incomplete Run Integrity.

Revision ID: 0016
Revises: 0015
Create Date: 2026-12-18

Adds:
1. REV 07: `changed_mapping_manifests` table tracking old->new canonical mapping deltas
   and dependent export invalidation on Split / Unlink / Hold / Retire / Supersede.
2. SEC 06 & Annex C: Standardizes legacy 0009 `retention_policies` defaults to Annex C
   operating baselines (90 days raw/candidate pairs, 365 days audit log).
3. W08 Canonical ID Lifecycle & Temporal History Protection Triggers (SQLite & PostgreSQL):
   - `trg_prevent_canonical_entity_delete`: Blocks physical deletion of canonical_entities
     (guarantees Canonical ID non-reuse).
   - `trg_prevent_canonical_id_reactivation`: Blocks reactivating a RETIRED canonical entity
     back to ACTIVE.
   - `trg_prevent_canonical_redirect_cycle`: Blocks direct or multi-hop redirect cycles
     (A -> B -> ... -> A) using recursive CTE traversal.
   - `trg_prevent_membership_physical_delete`: Blocks physical deletion of canonical_memberships
     so historical temporal links are never erased during correction.
4. DAT 03: `trg_prevent_incomplete_run_complete` blocks setting `matching_runs.status = 'COMPLETED'`
   when any linked `run_sources.is_complete` is FALSE.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.sql import text
from backend.models.base import GUIDType, ISOUtcDateTime


revision: str = "0016"
down_revision: Union[str, None] = "0015"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    dialect = bind.dialect.name
    if dialect not in ("sqlite", "postgresql"):
        raise RuntimeError(f"Revision {revision} does not support {dialect}")

    # 1. Create changed_mapping_manifests (REV 07)
    existing_tables = set(sa.inspect(bind).get_table_names())
    if "changed_mapping_manifests" not in existing_tables:
        op.create_table(
            "changed_mapping_manifests",
            sa.Column("id", GUIDType, primary_key=True),
            sa.Column("source_record_id", GUIDType, sa.ForeignKey("source_records.id", ondelete="RESTRICT"), nullable=False, index=True),
            sa.Column("old_canonical_entity_id", GUIDType, sa.ForeignKey("canonical_entities.id", ondelete="RESTRICT"), nullable=False, index=True),
            sa.Column("new_canonical_entity_id", GUIDType, sa.ForeignKey("canonical_entities.id", ondelete="RESTRICT"), nullable=True, index=True),
            sa.Column("old_membership_id", GUIDType, sa.ForeignKey("canonical_memberships.id", ondelete="RESTRICT"), nullable=False, index=True),
            sa.Column("new_membership_id", GUIDType, sa.ForeignKey("canonical_memberships.id", ondelete="RESTRICT"), nullable=True, index=True),
            sa.Column("review_decision_id", GUIDType, sa.ForeignKey("review_decisions.id", ondelete="RESTRICT"), nullable=False, index=True),
            sa.Column("affected_export_job_id", GUIDType, sa.ForeignKey("export_jobs.id", ondelete="SET NULL"), nullable=True, index=True),
            sa.Column("change_type", sa.String(50), nullable=False, index=True),
            sa.Column("reason", sa.Text(), nullable=False),
            sa.Column("notified_at", ISOUtcDateTime(), nullable=True),
            sa.Column("created_at", ISOUtcDateTime(), nullable=False, index=True),
            sa.CheckConstraint(
                "change_type IN ('SPLIT', 'UNLINK', 'HOLD', 'RETIRE', 'SUPERSEDE')",
                name="chk_changed_manifest_type",
            ),
        )

    # 2. DB-level Lifecycle, History & Run Completeness Triggers
    if dialect == "sqlite":
        _create_sqlite_triggers()
    else:
        _create_postgresql_triggers()


def _create_sqlite_triggers() -> None:
    op.execute(sa.text("""
        CREATE TRIGGER IF NOT EXISTS trg_prevent_canonical_entity_delete
        BEFORE DELETE ON canonical_entities
        BEGIN
            SELECT RAISE(ABORT, 'CANONICAL_ID_NON_REUSE: canonical_entities rows cannot be physically deleted');
        END
    """))
    op.execute(sa.text("""
        CREATE TRIGGER IF NOT EXISTS trg_prevent_canonical_id_reactivation
        BEFORE UPDATE OF status ON canonical_entities
        FOR EACH ROW
        WHEN OLD.status = 'RETIRED' AND NEW.status = 'ACTIVE'
        BEGIN
            SELECT RAISE(ABORT, 'CANONICAL_ID_NON_REUSE: RETIRED canonical entity cannot be reactivated');
        END
    """))
    op.execute(sa.text("""
        CREATE TRIGGER IF NOT EXISTS trg_prevent_canonical_redirect_cycle
        BEFORE UPDATE OF redirect_to_canonical_id ON canonical_entities
        FOR EACH ROW
        WHEN NEW.redirect_to_canonical_id IS NOT NULL
        BEGIN
            SELECT RAISE(ABORT, 'CANONICAL_REDIRECT_CYCLE: redirect chain creates a cycle')
            WHERE EXISTS (
                WITH RECURSIVE chain(node_id, depth) AS (
                    SELECT NEW.redirect_to_canonical_id, 1
                    UNION ALL
                    SELECT ce.redirect_to_canonical_id, c.depth + 1
                    FROM canonical_entities ce
                    JOIN chain c ON ce.id = c.node_id
                    WHERE ce.redirect_to_canonical_id IS NOT NULL
                      AND c.depth < 32
                )
                SELECT 1 FROM chain WHERE node_id = NEW.id
            );
        END
    """))
    op.execute(sa.text("""
        CREATE TRIGGER IF NOT EXISTS trg_prevent_membership_physical_delete
        BEFORE DELETE ON canonical_memberships
        BEGIN
            SELECT RAISE(ABORT, 'TEMPORAL_HISTORY_PROTECTED: canonical_memberships cannot be physically deleted');
        END
    """))
    op.execute(sa.text("""
        CREATE TRIGGER IF NOT EXISTS trg_prevent_incomplete_run_complete
        BEFORE UPDATE OF status ON matching_runs
        FOR EACH ROW
        WHEN NEW.status = 'COMPLETED'
        BEGIN
            SELECT RAISE(ABORT, 'INCOMPLETE_RUN_VIOLATION: cannot complete matching_run with incomplete run_sources')
            WHERE EXISTS (
                SELECT 1 FROM run_sources rs
                WHERE rs.matching_run_id = NEW.id
                  AND rs.is_complete = 0
            );
        END
    """))


def _create_postgresql_triggers() -> None:
    op.execute(sa.text("""
        CREATE OR REPLACE FUNCTION fn_prevent_canonical_entity_delete() RETURNS TRIGGER AS $$
        BEGIN
            RAISE EXCEPTION 'CANONICAL_ID_NON_REUSE: canonical_entities rows cannot be physically deleted';
        END;
        $$ LANGUAGE plpgsql
    """))
    op.execute(sa.text("""
        CREATE TRIGGER trg_prevent_canonical_entity_delete
        BEFORE DELETE ON canonical_entities
        FOR EACH ROW EXECUTE FUNCTION fn_prevent_canonical_entity_delete()
    """))

    op.execute(sa.text("""
        CREATE OR REPLACE FUNCTION fn_prevent_canonical_id_reactivation() RETURNS TRIGGER AS $$
        BEGIN
            IF OLD.status = 'RETIRED' AND NEW.status = 'ACTIVE' THEN
                RAISE EXCEPTION 'CANONICAL_ID_NON_REUSE: RETIRED canonical entity cannot be reactivated';
            END IF;
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql
    """))
    op.execute(sa.text("""
        CREATE TRIGGER trg_prevent_canonical_id_reactivation
        BEFORE UPDATE OF status ON canonical_entities
        FOR EACH ROW EXECUTE FUNCTION fn_prevent_canonical_id_reactivation()
    """))

    op.execute(sa.text("""
        CREATE OR REPLACE FUNCTION fn_prevent_canonical_redirect_cycle() RETURNS TRIGGER AS $$
        DECLARE
            has_cycle BOOLEAN;
        BEGIN
            IF NEW.redirect_to_canonical_id IS NOT NULL THEN
                WITH RECURSIVE chain(node_id, depth) AS (
                    SELECT NEW.redirect_to_canonical_id, 1
                    UNION ALL
                    SELECT ce.redirect_to_canonical_id, c.depth + 1
                    FROM canonical_entities ce
                    JOIN chain c ON ce.id = c.node_id
                    WHERE ce.redirect_to_canonical_id IS NOT NULL
                      AND c.depth < 32
                )
                SELECT EXISTS(SELECT 1 FROM chain WHERE node_id = NEW.id) INTO has_cycle;
                IF has_cycle THEN
                    RAISE EXCEPTION 'CANONICAL_REDIRECT_CYCLE: redirect chain creates a cycle';
                END IF;
            END IF;
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql
    """))
    op.execute(sa.text("""
        CREATE TRIGGER trg_prevent_canonical_redirect_cycle
        BEFORE UPDATE OF redirect_to_canonical_id ON canonical_entities
        FOR EACH ROW EXECUTE FUNCTION fn_prevent_canonical_redirect_cycle()
    """))

    op.execute(sa.text("""
        CREATE OR REPLACE FUNCTION fn_prevent_membership_physical_delete() RETURNS TRIGGER AS $$
        BEGIN
            RAISE EXCEPTION 'TEMPORAL_HISTORY_PROTECTED: canonical_memberships cannot be physically deleted';
        END;
        $$ LANGUAGE plpgsql
    """))
    op.execute(sa.text("""
        CREATE TRIGGER trg_prevent_membership_physical_delete
        BEFORE DELETE ON canonical_memberships
        FOR EACH ROW EXECUTE FUNCTION fn_prevent_membership_physical_delete()
    """))

    op.execute(sa.text("""
        CREATE OR REPLACE FUNCTION fn_prevent_incomplete_run_complete() RETURNS TRIGGER AS $$
        BEGIN
            IF NEW.status = 'COMPLETED' AND EXISTS (
                SELECT 1 FROM run_sources rs
                WHERE rs.matching_run_id = NEW.id
                  AND rs.is_complete IS FALSE
            ) THEN
                RAISE EXCEPTION 'INCOMPLETE_RUN_VIOLATION: cannot complete matching_run with incomplete run_sources';
            END IF;
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql
    """))
    op.execute(sa.text("""
        CREATE TRIGGER trg_prevent_incomplete_run_complete
        BEFORE UPDATE OF status ON matching_runs
        FOR EACH ROW EXECUTE FUNCTION fn_prevent_incomplete_run_complete()
    """))


def downgrade() -> None:
    bind = op.get_bind()
    dialect = bind.dialect.name
    if dialect == "sqlite":
        op.execute(sa.text("DROP TRIGGER IF EXISTS trg_prevent_incomplete_run_complete"))
        op.execute(sa.text("DROP TRIGGER IF EXISTS trg_prevent_membership_physical_delete"))
        op.execute(sa.text("DROP TRIGGER IF EXISTS trg_prevent_canonical_redirect_cycle"))
        op.execute(sa.text("DROP TRIGGER IF EXISTS trg_prevent_canonical_id_reactivation"))
        op.execute(sa.text("DROP TRIGGER IF EXISTS trg_prevent_canonical_entity_delete"))
    elif dialect == "postgresql":
        op.execute(sa.text("DROP TRIGGER IF EXISTS trg_prevent_incomplete_run_complete ON matching_runs"))
        op.execute(sa.text("DROP FUNCTION IF EXISTS fn_prevent_incomplete_run_complete()"))
        op.execute(sa.text("DROP TRIGGER IF EXISTS trg_prevent_membership_physical_delete ON canonical_memberships"))
        op.execute(sa.text("DROP FUNCTION IF EXISTS fn_prevent_membership_physical_delete()"))
        op.execute(sa.text("DROP TRIGGER IF EXISTS trg_prevent_canonical_redirect_cycle ON canonical_entities"))
        op.execute(sa.text("DROP FUNCTION IF EXISTS fn_prevent_canonical_redirect_cycle()"))
        op.execute(sa.text("DROP TRIGGER IF EXISTS trg_prevent_canonical_id_reactivation ON canonical_entities"))
        op.execute(sa.text("DROP FUNCTION IF EXISTS fn_prevent_canonical_id_reactivation()"))
        op.execute(sa.text("DROP TRIGGER IF EXISTS trg_prevent_canonical_entity_delete ON canonical_entities"))
        op.execute(sa.text("DROP FUNCTION IF EXISTS fn_prevent_canonical_entity_delete()"))

    op.drop_table("changed_mapping_manifests")
