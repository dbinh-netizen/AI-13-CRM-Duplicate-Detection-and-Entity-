from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

from backend.database import get_db
from backend.models import Base
from main import app


@pytest.fixture
def sqlite_migrate(tmp_path, monkeypatch):
    """Verify the actual migration connection before opening a test database."""
    root = Path(__file__).resolve().parents[1]

    def migrate(db_path, target, *, downgrade=False, foreign_keys=False):
        path = Path(db_path).resolve()
        assert path.is_relative_to(tmp_path.resolve()) and path != tmp_path.resolve()
        url = sa.URL.create("sqlite", database=path.as_posix())
        config = Config(str(root / "alembic.ini"))
        config.set_main_option("script_location", str(root / "backend/alembic"))
        config.set_main_option("sqlalchemy.url", url.render_as_string(hide_password=False).replace("%", "%%"))
        engine = create_engine(url, poolclass=sa.pool.NullPool)

        @event.listens_for(engine, "connect")
        def verify_db(dbapi_connection, connection_record):
            with_path = dbapi_connection.execute("PRAGMA database_list").fetchall()
            assert Path(next(row[2] for row in with_path if row[1] == "main")).resolve() == path
            dbapi_connection.execute(f"PRAGMA foreign_keys = {int(foreign_keys)}")

        @event.listens_for(engine, "close")
        def verify_fk_restored(dbapi_connection, connection_record):
            assert dbapi_connection.execute("PRAGMA foreign_keys").fetchone() == (int(foreign_keys),)

        def checked_engine(configuration, prefix, **kwargs):
            assert sa.make_url(configuration[f"{prefix}url"]) == engine.url == url
            return engine

        try:
            with monkeypatch.context() as override:
                override.setattr(sa, "engine_from_config", checked_engine)
                operation = command.downgrade if downgrade else command.upgrade
                operation(config, target)
        finally:
            engine.dispose()

    return migrate


@pytest.fixture
def db_session(tmp_path):
    db_path = tmp_path / "test_crm.db"

    test_engine = create_engine(
        f"sqlite:///{db_path.as_posix()}",
        connect_args={"check_same_thread": False},
    )

    @event.listens_for(test_engine, "connect")
    def enable_foreign_keys(dbapi_connection, connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    Base.metadata.create_all(bind=test_engine)

    testing_session = sessionmaker(
        autocommit=False,
        autoflush=False,
        bind=test_engine,
    )

    session = testing_session()

    try:
        yield session
    finally:
        session.close()
        Base.metadata.drop_all(bind=test_engine)
        test_engine.dispose()


@pytest.fixture
def client(db_session):
    def override_get_db():
        yield db_session

    app.dependency_overrides[get_db] = override_get_db

    try:
        with TestClient(app) as test_client:
            yield test_client
    finally:
        app.dependency_overrides.pop(get_db, None)
