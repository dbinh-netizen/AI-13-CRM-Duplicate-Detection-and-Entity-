"""Protect the raw payload of an existing source version.

Revision ID: 0013
Revises: 0012
"""

from alembic import op


revision = "0013"
down_revision = "0012"
branch_labels = None
depends_on = None

TRIGGER = "trg_source_record_versions_immutable_raw"
FUNCTION = "fn_prevent_source_version_raw_update"
ERROR = "IMMUTABILITY_VIOLATION: source_record_versions.raw_payload cannot be changed"


def upgrade():
    dialect = op.get_bind().dialect.name
    if dialect == "sqlite":
        op.execute(f"""
            CREATE TRIGGER {TRIGGER}
            BEFORE UPDATE OF raw_payload ON source_record_versions
            FOR EACH ROW WHEN NEW.raw_payload IS NOT OLD.raw_payload
            BEGIN
                SELECT RAISE(ABORT, '{ERROR}');
            END
        """)
    elif dialect == "postgresql":
        # The column is JSON. Compare its stored text without normalizing the snapshot.
        op.execute(f"""
            CREATE FUNCTION {FUNCTION}() RETURNS TRIGGER AS $$
            BEGIN
                IF CAST(NEW.raw_payload AS TEXT) IS DISTINCT FROM CAST(OLD.raw_payload AS TEXT) THEN
                    RAISE EXCEPTION '{ERROR}';
                END IF;
                RETURN NEW;
            END;
            $$ LANGUAGE plpgsql
        """)
        op.execute(f"""
            CREATE TRIGGER {TRIGGER}
            BEFORE UPDATE OF raw_payload ON source_record_versions
            FOR EACH ROW EXECUTE FUNCTION {FUNCTION}()
        """)
    else:
        raise RuntimeError(f"Revision {revision} does not support {dialect}")


def downgrade():
    dialect = op.get_bind().dialect.name
    if dialect == "sqlite":
        op.execute(f"DROP TRIGGER {TRIGGER}")
    elif dialect == "postgresql":
        op.execute(f"DROP TRIGGER {TRIGGER} ON source_record_versions")
        op.execute(f"DROP FUNCTION {FUNCTION}()")
    else:
        raise RuntimeError(f"Revision {revision} does not support {dialect}")
