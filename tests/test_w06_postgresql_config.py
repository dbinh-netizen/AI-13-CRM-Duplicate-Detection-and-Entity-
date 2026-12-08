"""Test W06's Alembic configuration without opening a PostgreSQL connection."""

import runpy
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from alembic.config import Config

from scripts.verify_postgresql_intake_concurrency import VerificationError


@pytest.fixture
def verifier(monkeypatch):
    repo = Path(__file__).resolve().parents[1]
    with monkeypatch.context() as import_scope:
        import_scope.setattr(sys, "path", sys.path.copy())
        return runpy.run_path(str(repo / ".github/verification/verify_postgresql_w06.py"))


@pytest.mark.parametrize(
    "database_url",
    [
        "postgresql+psycopg2://test_user:synthetic@127.0.0.1:12345/test_db?connect_timeout=5",
        "postgresql+psycopg2://test_user:synthetic@127.0.0.1:12345/test_db"
        "?connect_timeout=5&options=-c%20lock_timeout%3D12000%20-c%20statement_timeout%3D40000",
        "postgresql+psycopg2://test_user:synthetic%25%40%2F%3A@127.0.0.1:12345/test_db"
        "?application_name=synthetic%20fixture&connect_timeout=5",
    ],
    ids=["plain", "encoded-options", "encoded-synthetic-password"],
)
def test_alembic_database_url_round_trips_exactly(verifier, database_url):
    config = Config()
    expected_url = sa.make_url(database_url)

    for _ in range(2):
        verifier["_set_alembic_database_url"](config, database_url)
        assert config.get_main_option("sqlalchemy.url") == database_url
        section = config.get_section(config.config_ini_section)
        assert sa.make_url(section["sqlalchemy.url"]) == expected_url


@pytest.fixture
def disposable_databases(verifier, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "sqlite:///:memory:")
    return verifier["DisposableDatabases"](verifier["REPO"], 12345, "pr18_w06_" + "a" * 16, "0" * 48)


def test_w06_migration_passes_original_url_and_targets_to_checked_engine(verifier, disposable_databases, monkeypatch):
    case_url = disposable_databases.control_url.set(database="w06_case_" + "b" * 32)
    engine = SimpleNamespace(url=case_url)
    original_factory = sa.engine_from_config
    operations = []

    def check_config(config, target):
        section = config.get_section(config.config_ini_section)
        assert sa.make_url(section["sqlalchemy.url"]) == case_url
        assert sa.engine_from_config(section, prefix="sqlalchemy.") is engine
        different_url = case_url.set(database="w06_case_" + "c" * 32)
        with pytest.raises(VerificationError, match="Alembic selected a different database URL"):
            sa.engine_from_config(
                {"sqlalchemy.url": different_url.render_as_string(hide_password=False)}, prefix="sqlalchemy.",
            )
        operations.append(target)

    monkeypatch.setattr(verifier["command"], "upgrade", check_config)
    monkeypatch.setattr(verifier["command"], "downgrade", check_config)
    disposable_databases.migrate(engine)
    disposable_databases.migrate(engine, "0012", downgrade=True)

    assert operations == ["head", "0012"]
    assert engine.url == case_url
    assert sa.engine_from_config is original_factory


@pytest.mark.parametrize("unsafe", ["case-engine", "ambient-database"])
def test_w06_migration_refuses_unsafe_database_before_alembic(verifier, disposable_databases, monkeypatch, unsafe):
    case_url = disposable_databases.control_url.set(database="w06_case_" + "b" * 32)
    if unsafe == "case-engine":
        case_url = case_url.set(port=5432)
        error = "Migration target is outside the disposable case database"
    else:
        monkeypatch.setenv("DATABASE_URL", "sqlite:///unexpected.db")
        error = "Unsafe ambient database URL"

    def unexpected_upgrade(*_args, **_kwargs):
        pytest.fail("Unsafe configuration reached Alembic")

    monkeypatch.setattr(verifier["command"], "upgrade", unexpected_upgrade)
    with pytest.raises(VerificationError, match=error):
        disposable_databases.migrate(SimpleNamespace(url=case_url))
