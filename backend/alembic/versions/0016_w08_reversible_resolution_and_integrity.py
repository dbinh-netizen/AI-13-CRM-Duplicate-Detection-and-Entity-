"""W08 Reversible Resolution, Canonical ID Lifecycle & Incomplete Run Integrity.

Revision ID: 0016
Revises: 0015
Create Date: 2026-12-18

Adds:
1. REV 06 & REV 07: `changed_mapping_manifests` table tracking old->new canonical mapping
   deltas and dependent export invalidation on Split / Unlink / Hold / Retire / Supersede.
   `review_decision_id` is mandatory for Split/Unlink/Retire/Supersede and optional ONLY for
   immediate material-evidence-change / tombstone / erasure `HOLD` (`REV 06`, Annex A Figure 3).
2. W08 & REV 05 Canonical ID Lifecycle & Temporal History Protection Triggers (SQLite & PostgreSQL):
   - `trg_prevent_canonical_entity_delete`: Blocks physical deletion of `canonical_entities`.
   - `trg_prevent_canonical_id_mutation`: Blocks mutating `canonical_code` or `entity_type`.
   - `trg_prevent_canonical_id_reactivation`: Blocks reactivating RETIRED/MERGED/SPLIT/ARCHIVED
     canonical entities back to ACTIVE.
   - `trg_prevent_canonical_redirect_cycle` (+ insert guard): Blocks direct or multi-hop redirect
     cycles (A -> B -> ... -> A) using recursive CTE traversal.
   - `trg_prevent_usable_membership_on_inactive_canonical_*`: Blocks attaching active USABLE
     memberships to non-ACTIVE (e.g., RETIRED/MERGED/SPLIT/ARCHIVED) canonical entities.
   - `trg_prevent_membership_physical_delete`: Blocks physical deletion of `canonical_memberships`.
   - `trg_prevent_relationship_physical_delete`: Blocks physical deletion of `entity_relationships`.
3. DAT 03 Run Completeness Triggers:
   - Blocks `matching_runs` from inserting/transitioning to `COMPLETED` when any linked
     `run_sources.is_complete` is FALSE, and blocks inserting/updating an incomplete `run_sources`
     row onto an already-`COMPLETED` run.
4. Upgrade & Lossless Downgrade Preflight Validation (aligned with 0014 & 0015 safety standards).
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


def _preflight_upgrade(bind) -> None:
    """Validate existing DB state before applying 0016 DDL and triggers."""
    inspector = sa.inspect(bind)
    if "changed_mapping_manifests" in set(inspector.get_table_names()):
        raise RuntimeError(
            "Revision 0016 preflight rejected pre-existing unmigrated table 'changed_mapping_manifests'."
        )

    blockers = []

    cycle_row = bind.execute(sa.text("""
        WITH RECURSIVE chain(start_id, node_id) AS (
            SELECT id, redirect_to_canonical_id
            FROM canonical_entities
            WHERE redirect_to_canonical_id IS NOT NULL
            UNION
            SELECT c.start_id, ce.redirect_to_canonical_id
            FROM canonical_entities ce
            JOIN chain c ON ce.id = c.node_id
            WHERE ce.redirect_to_canonical_id IS NOT NULL
              AND c.node_id <> c.start_id
        )
        SELECT start_id FROM chain WHERE node_id = start_id LIMIT 1
    """)).first()
    if cycle_row is not None:
        blockers.append(
            f"canonical_entities contains an existing redirect cycle involving id={cycle_row[0]}"
        )

    inactive_usable = bind.execute(sa.text("""
        SELECT cm.id, ce.id, ce.status
        FROM canonical_memberships cm
        JOIN canonical_entities ce ON ce.id = cm.canonical_entity_id
        WHERE cm.status = 'USABLE'
          AND cm.valid_to IS NULL
          AND ce.status <> 'ACTIVE'
        LIMIT 1
    """)).first()
    if inactive_usable is not None:
        blockers.append(
            f"active USABLE membership {inactive_usable[0]} points to non-ACTIVE canonical_entity "
            f"{inactive_usable[1]} (status={inactive_usable[2]})"
        )

    incomplete_completed_run = bind.execute(sa.text("""
        SELECT mr.id
        FROM matching_runs mr
        JOIN run_sources rs ON rs.matching_run_id = mr.id
        WHERE mr.status = 'COMPLETED'
          AND NOT rs.is_complete
        LIMIT 1
    """)).first()
    if incomplete_completed_run is not None:
        blockers.append(
            f"COMPLETED matching_run {incomplete_completed_run[0]} has incomplete run_sources"
        )

    if blockers:
        raise RuntimeError(
            "Revision 0016 preflight rejected invalid pre-existing data: "
            + "; ".join(blockers)
            + ". No rows or schema were modified."
        )


def _preflight_downgrade(bind) -> None:
    """Refuse downgrade before DDL if changed_mapping_manifests holds persisted history."""
    row_count = bind.execute(
        text("SELECT COUNT(*) FROM changed_mapping_manifests")
    ).scalar_one()
    if row_count:
        raise RuntimeError(
            "Revision 0016 downgrade preflight rejected unsafe downgrade: "
            f"changed_mapping_manifests contains {row_count} row(s) and would be dropped. "
            "Preserve or archive the manifest data explicitly before downgrading."
        )


def upgrade() -> None:
    bind = op.get_bind()
    dialect = bind.dialect.name
    if dialect not in ("sqlite", "postgresql"):
        raise RuntimeError(f"Revision {revision} does not support {dialect}")

    _preflight_upgrade(bind)

    # 1. Create changed_mapping_manifests (REV 06 & REV 07)
    op.create_table(
        "changed_mapping_manifests",
        sa.Column("id", GUIDType, primary_key=True),
        sa.Column("source_record_id", GUIDType, sa.ForeignKey("source_records.id", ondelete="RESTRICT"), nullable=False, index=True),
        sa.Column("old_canonical_entity_id", GUIDType, sa.ForeignKey("canonical_entities.id", ondelete="RESTRICT"), nullable=False, index=True),
        sa.Column("new_canonical_entity_id", GUIDType, sa.ForeignKey("canonical_entities.id", ondelete="RESTRICT"), nullable=True, index=True),
        sa.Column("old_membership_id", GUIDType, sa.ForeignKey("canonical_memberships.id", ondelete="RESTRICT"), nullable=False, index=True),
        sa.Column("new_membership_id", GUIDType, sa.ForeignKey("canonical_memberships.id", ondelete="RESTRICT"), nullable=True, index=True),
        sa.Column("review_decision_id", GUIDType, sa.ForeignKey("review_decisions.id", ondelete="RESTRICT"), nullable=True, index=True),
        sa.Column("affected_export_job_id", GUIDType, sa.ForeignKey("export_jobs.id", ondelete="SET NULL"), nullable=True, index=True),
        sa.Column("change_type", sa.String(50), nullable=False, index=True),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("notified_at", ISOUtcDateTime(), nullable=True),
        sa.Column("created_at", ISOUtcDateTime(), nullable=False, index=True),
        sa.CheckConstraint(
            "change_type IN ('SPLIT', 'UNLINK', 'HOLD', 'RETIRE', 'SUPERSEDE')",
            name="chk_changed_manifest_type",
        ),
        sa.CheckConstraint(
            "change_type = 'HOLD' OR review_decision_id IS NOT NULL",
            name="chk_manifest_decision_required_unless_hold",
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
        CREATE TRIGGER IF NOT EXISTS trg_prevent_canonical_id_mutation
        BEFORE UPDATE OF canonical_code, entity_type ON canonical_entities
        FOR EACH ROW
        WHEN NEW.canonical_code <> OLD.canonical_code OR NEW.entity_type <> OLD.entity_type
        BEGIN
            SELECT RAISE(ABORT, 'CANONICAL_ID_IMMUTABLE: canonical_code and entity_type cannot be modified');
        END
    """))
    op.execute(sa.text("""
        CREATE TRIGGER IF NOT EXISTS trg_prevent_canonical_id_reactivation
        BEFORE UPDATE OF status ON canonical_entities
        FOR EACH ROW
        WHEN OLD.status IN ('RETIRED', 'MERGED', 'SPLIT', 'ARCHIVED') AND NEW.status = 'ACTIVE'
        BEGIN
            SELECT RAISE(ABORT, 'CANONICAL_ID_NON_REUSE: retired/merged/split/archived canonical entity cannot be reactivated');
        END
    """))
    op.execute(sa.text("""
        CREATE TRIGGER IF NOT EXISTS trg_prevent_inactive_with_open_membership
        BEFORE UPDATE OF status ON canonical_entities
        WHEN NEW.status <> 'ACTIVE' AND EXISTS (
            SELECT 1 FROM canonical_memberships WHERE canonical_entity_id = OLD.id
            AND status = 'USABLE' AND valid_to IS NULL
        )
        BEGIN
            SELECT RAISE(ABORT, 'OPEN_USABLE_MEMBERSHIP: close memberships first');
        END
    """))
    # UNION deduplicates visited nodes, including cycles beyond 32 hops.
    for suffix, event in (("", "UPDATE OF redirect_to_canonical_id"), ("_insert", "INSERT")):
        op.execute(sa.text(f"""
            CREATE TRIGGER IF NOT EXISTS trg_prevent_canonical_redirect_cycle{suffix}
            BEFORE {event} ON canonical_entities
            FOR EACH ROW
            WHEN NEW.redirect_to_canonical_id IS NOT NULL
            BEGIN
                SELECT RAISE(ABORT, 'CANONICAL_REDIRECT_CYCLE: redirect chain creates a cycle')
                WHERE EXISTS (
                    WITH RECURSIVE chain(node_id) AS (
                        SELECT NEW.redirect_to_canonical_id
                        UNION
                        SELECT ce.redirect_to_canonical_id
                        FROM canonical_entities ce
                        JOIN chain c ON ce.id = c.node_id
                        WHERE ce.redirect_to_canonical_id IS NOT NULL
                    )
                    SELECT 1 FROM chain WHERE node_id = NEW.id
                );
            END
        """))
    op.execute(sa.text("""
        CREATE TRIGGER IF NOT EXISTS trg_prevent_usable_membership_on_inactive_canonical_insert
        BEFORE INSERT ON canonical_memberships
        FOR EACH ROW
        WHEN NEW.status = 'USABLE'
        BEGIN
            SELECT RAISE(ABORT, 'CANONICAL_ID_NON_REUSE: cannot attach USABLE membership to non-ACTIVE canonical entity')
            WHERE EXISTS (
                SELECT 1 FROM canonical_entities ce
                WHERE ce.id = NEW.canonical_entity_id
                  AND ce.status <> 'ACTIVE'
            );
        END
    """))
    op.execute(sa.text("""
        CREATE TRIGGER IF NOT EXISTS trg_prevent_usable_membership_on_inactive_canonical_update
        BEFORE UPDATE OF status, canonical_entity_id, valid_to ON canonical_memberships
        FOR EACH ROW
        WHEN NEW.status = 'USABLE' AND NEW.valid_to IS NULL
        BEGIN
            SELECT RAISE(ABORT, 'CANONICAL_ID_NON_REUSE: cannot attach active USABLE membership to non-ACTIVE canonical entity')
            WHERE EXISTS (
                SELECT 1 FROM canonical_entities ce
                WHERE ce.id = NEW.canonical_entity_id
                  AND ce.status <> 'ACTIVE'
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
        CREATE TRIGGER IF NOT EXISTS trg_prevent_relationship_physical_delete
        BEFORE DELETE ON entity_relationships
        BEGIN
            SELECT RAISE(ABORT, 'TEMPORAL_HISTORY_PROTECTED: entity_relationships cannot be physically deleted');
        END
    """))
    op.execute(sa.text("""
        CREATE TRIGGER IF NOT EXISTS trg_prevent_incomplete_run_complete_insert
        BEFORE INSERT ON matching_runs
        FOR EACH ROW
        WHEN NEW.status = 'COMPLETED'
        BEGIN
            SELECT RAISE(ABORT, 'INCOMPLETE_RUN_VIOLATION: cannot complete matching_run with incomplete run_sources')
            WHERE EXISTS (
                SELECT 1 FROM run_sources rs
                WHERE rs.matching_run_id = NEW.id
                  AND NOT rs.is_complete
            );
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
                  AND NOT rs.is_complete
            );
        END
    """))
    op.execute(sa.text("""
        CREATE TRIGGER IF NOT EXISTS trg_prevent_incomplete_source_on_completed_run_insert
        BEFORE INSERT ON run_sources
        FOR EACH ROW
        WHEN NOT NEW.is_complete
        BEGIN
            SELECT RAISE(ABORT, 'INCOMPLETE_RUN_VIOLATION: cannot attach incomplete run_source to COMPLETED matching_run')
            WHERE EXISTS (
                SELECT 1 FROM matching_runs mr
                WHERE mr.id = NEW.matching_run_id
                  AND mr.status = 'COMPLETED'
            );
        END
    """))
    op.execute(sa.text("""
        CREATE TRIGGER IF NOT EXISTS trg_prevent_incomplete_source_on_completed_run_update
        BEFORE UPDATE OF is_complete, matching_run_id ON run_sources
        FOR EACH ROW
        WHEN NOT NEW.is_complete
        BEGIN
            SELECT RAISE(ABORT, 'INCOMPLETE_RUN_VIOLATION: cannot mark run_source incomplete on COMPLETED matching_run')
            WHERE EXISTS (
                SELECT 1 FROM matching_runs mr
                WHERE mr.id = NEW.matching_run_id
                  AND mr.status = 'COMPLETED'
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
        CREATE OR REPLACE FUNCTION fn_prevent_canonical_id_mutation() RETURNS TRIGGER AS $$
        BEGIN
            IF NEW.canonical_code IS DISTINCT FROM OLD.canonical_code
               OR NEW.entity_type IS DISTINCT FROM OLD.entity_type THEN
                RAISE EXCEPTION 'CANONICAL_ID_IMMUTABLE: canonical_code and entity_type cannot be modified';
            END IF;
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql
    """))
    op.execute(sa.text("""
        CREATE TRIGGER trg_prevent_canonical_id_mutation
        BEFORE UPDATE OF canonical_code, entity_type ON canonical_entities
        FOR EACH ROW EXECUTE FUNCTION fn_prevent_canonical_id_mutation()
    """))

    op.execute(sa.text("""
        CREATE OR REPLACE FUNCTION fn_prevent_canonical_id_reactivation() RETURNS TRIGGER AS $$
        BEGIN
            IF NEW.status <> 'ACTIVE' AND EXISTS (
                SELECT 1 FROM canonical_memberships WHERE canonical_entity_id = OLD.id
                AND status = 'USABLE' AND valid_to IS NULL
            ) THEN
                RAISE EXCEPTION 'OPEN_USABLE_MEMBERSHIP: close memberships first';
            END IF;
            IF OLD.status IN ('RETIRED', 'MERGED', 'SPLIT', 'ARCHIVED') AND NEW.status = 'ACTIVE' THEN
                RAISE EXCEPTION 'CANONICAL_ID_NON_REUSE: retired/merged/split/archived canonical entity cannot be reactivated';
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
                PERFORM pg_advisory_xact_lock(7080016);
                WITH RECURSIVE chain(node_id) AS (
                    SELECT NEW.redirect_to_canonical_id
                    UNION
                    SELECT ce.redirect_to_canonical_id
                    FROM canonical_entities ce
                    JOIN chain c ON ce.id = c.node_id
                    WHERE ce.redirect_to_canonical_id IS NOT NULL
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
        BEFORE INSERT OR UPDATE OF redirect_to_canonical_id ON canonical_entities
        FOR EACH ROW EXECUTE FUNCTION fn_prevent_canonical_redirect_cycle()
    """))

    op.execute(sa.text("""
        CREATE OR REPLACE FUNCTION fn_prevent_usable_membership_on_inactive_canonical() RETURNS TRIGGER AS $$
        BEGIN
            IF NEW.status = 'USABLE' AND (TG_OP = 'INSERT' OR NEW.valid_to IS NULL) THEN
                PERFORM 1 FROM canonical_entities WHERE id = NEW.canonical_entity_id FOR SHARE;
                IF EXISTS (
                    SELECT 1 FROM canonical_entities ce
                    WHERE ce.id = NEW.canonical_entity_id
                      AND ce.status <> 'ACTIVE'
                ) THEN
                    RAISE EXCEPTION 'CANONICAL_ID_NON_REUSE: cannot attach USABLE membership to non-ACTIVE canonical entity';
                END IF;
            END IF;
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql
    """))
    op.execute(sa.text("""
        CREATE TRIGGER trg_prevent_usable_membership_on_inactive_canonical
        BEFORE INSERT OR UPDATE OF status, canonical_entity_id, valid_to ON canonical_memberships
        FOR EACH ROW EXECUTE FUNCTION fn_prevent_usable_membership_on_inactive_canonical()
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
        CREATE OR REPLACE FUNCTION fn_prevent_relationship_physical_delete() RETURNS TRIGGER AS $$
        BEGIN
            RAISE EXCEPTION 'TEMPORAL_HISTORY_PROTECTED: entity_relationships cannot be physically deleted';
        END;
        $$ LANGUAGE plpgsql
    """))
    op.execute(sa.text("""
        CREATE TRIGGER trg_prevent_relationship_physical_delete
        BEFORE DELETE ON entity_relationships
        FOR EACH ROW EXECUTE FUNCTION fn_prevent_relationship_physical_delete()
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
        BEFORE INSERT OR UPDATE OF status ON matching_runs
        FOR EACH ROW EXECUTE FUNCTION fn_prevent_incomplete_run_complete()
    """))

    op.execute(sa.text("""
        CREATE OR REPLACE FUNCTION fn_prevent_incomplete_source_on_completed_run() RETURNS TRIGGER AS $$
        BEGIN
            IF NEW.is_complete IS FALSE AND EXISTS (
                SELECT 1 FROM matching_runs mr
                WHERE mr.id = NEW.matching_run_id
                  AND mr.status = 'COMPLETED'
            ) THEN
                RAISE EXCEPTION 'INCOMPLETE_RUN_VIOLATION: cannot attach incomplete run_source to COMPLETED matching_run';
            END IF;
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql
    """))
    op.execute(sa.text("""
        CREATE TRIGGER trg_prevent_incomplete_source_on_completed_run
        BEFORE INSERT OR UPDATE OF is_complete, matching_run_id ON run_sources
        FOR EACH ROW EXECUTE FUNCTION fn_prevent_incomplete_source_on_completed_run()
    """))


def downgrade() -> None:
    bind = op.get_bind()
    dialect = bind.dialect.name
    if dialect not in ("sqlite", "postgresql"):
        raise RuntimeError(f"Revision {revision} does not support {dialect}")

    _preflight_downgrade(bind)

    if dialect == "sqlite":
        for trig in (
            "trg_prevent_incomplete_source_on_completed_run_update",
            "trg_prevent_incomplete_source_on_completed_run_insert",
            "trg_prevent_incomplete_run_complete",
            "trg_prevent_incomplete_run_complete_insert",
            "trg_prevent_relationship_physical_delete",
            "trg_prevent_membership_physical_delete",
            "trg_prevent_usable_membership_on_inactive_canonical_update",
            "trg_prevent_usable_membership_on_inactive_canonical_insert",
            "trg_prevent_inactive_with_open_membership",
            "trg_prevent_canonical_redirect_cycle_insert",
            "trg_prevent_canonical_redirect_cycle",
            "trg_prevent_canonical_id_reactivation",
            "trg_prevent_canonical_id_mutation",
            "trg_prevent_canonical_entity_delete",
        ):
            op.execute(sa.text(f"DROP TRIGGER IF EXISTS {trig}"))
    else:
        op.execute(sa.text("DROP TRIGGER IF EXISTS trg_prevent_incomplete_source_on_completed_run ON run_sources"))
        op.execute(sa.text("DROP FUNCTION IF EXISTS fn_prevent_incomplete_source_on_completed_run()"))
        op.execute(sa.text("DROP TRIGGER IF EXISTS trg_prevent_incomplete_run_complete ON matching_runs"))
        op.execute(sa.text("DROP FUNCTION IF EXISTS fn_prevent_incomplete_run_complete()"))
        op.execute(sa.text("DROP TRIGGER IF EXISTS trg_prevent_relationship_physical_delete ON entity_relationships"))
        op.execute(sa.text("DROP FUNCTION IF EXISTS fn_prevent_relationship_physical_delete()"))
        op.execute(sa.text("DROP TRIGGER IF EXISTS trg_prevent_membership_physical_delete ON canonical_memberships"))
        op.execute(sa.text("DROP FUNCTION IF EXISTS fn_prevent_membership_physical_delete()"))
        op.execute(sa.text("DROP TRIGGER IF EXISTS trg_prevent_usable_membership_on_inactive_canonical ON canonical_memberships"))
        op.execute(sa.text("DROP FUNCTION IF EXISTS fn_prevent_usable_membership_on_inactive_canonical()"))
        op.execute(sa.text("DROP TRIGGER IF EXISTS trg_prevent_canonical_redirect_cycle ON canonical_entities"))
        op.execute(sa.text("DROP FUNCTION IF EXISTS fn_prevent_canonical_redirect_cycle()"))
        op.execute(sa.text("DROP TRIGGER IF EXISTS trg_prevent_canonical_id_reactivation ON canonical_entities"))
        op.execute(sa.text("DROP FUNCTION IF EXISTS fn_prevent_canonical_id_reactivation()"))
        op.execute(sa.text("DROP TRIGGER IF EXISTS trg_prevent_canonical_id_mutation ON canonical_entities"))
        op.execute(sa.text("DROP FUNCTION IF EXISTS fn_prevent_canonical_id_mutation()"))
        op.execute(sa.text("DROP TRIGGER IF EXISTS trg_prevent_canonical_entity_delete ON canonical_entities"))
        op.execute(sa.text("DROP FUNCTION IF EXISTS fn_prevent_canonical_entity_delete()"))

    op.drop_table("changed_mapping_manifests")
