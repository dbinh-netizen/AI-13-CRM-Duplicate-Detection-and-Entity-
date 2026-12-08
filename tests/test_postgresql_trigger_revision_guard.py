import pytest
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine

from scripts.verify_postgresql_triggers import verify_revision


@pytest.mark.parametrize(
    ("graph", "database_revision", "error"),
    [
        ([("0010", None)], "0010", None),
        ([("0010", None), ("0011", "0010")], "0011", None),
        ([("0010", None), ("0011", "0010"), ("0012", "0011")], "0012", None),
        ([("0010", None), ("0011", "0010")], "0010", "Expected database revision 0011"),
        ([("0010", None), ("0011", "0010")], "0099", "found .*0099"),
        ([("0010", None), ("0011", "0010")], None, "found"),
        ([("0010", None), ("0011", "0010"), ("other", "0010")], "0011", "Expected one Alembic head"),
        ([("0011", None)], "0011", "does not include protective migration 0010"),
    ],
    ids=["protective-head", "descendant-head", "w06-descendant-head", "behind-head", "unknown-revision",
         "unversioned-db", "multiple-heads", "missing-protection"],
)
def test_revision_guard_reads_migration_graph_and_database(tmp_path, graph, database_revision, error):
    versions = tmp_path / "versions"
    versions.mkdir()
    for revision, parent in graph:
        (versions / f"{revision}.py").write_text(
            f"revision = {revision!r}\ndown_revision = {parent!r}\n",
            encoding="utf-8",
        )

    engine = create_engine("sqlite:///:memory:")
    try:
        with engine.begin() as connection:
            if database_revision:
                connection.exec_driver_sql("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
                connection.exec_driver_sql("INSERT INTO alembic_version VALUES (?)", (database_revision,))
            migrations = ScriptDirectory(str(tmp_path))
            if error:
                with pytest.raises(AssertionError, match=error):
                    verify_revision(connection, migrations)
            else:
                verify_revision(connection, migrations)
    finally:
        engine.dispose()
