import os
from pathlib import Path

import pytest
from alembic.config import Config
from alembic.migration import MigrationContext
from sqlalchemy import create_engine, inspect
from sqlalchemy.pool import NullPool

from app.core.config import Settings


@pytest.fixture(autouse=True)
def explicit_test_environment(monkeypatch):
    monkeypatch.setenv("APP_ENV", "test")


@pytest.fixture(scope="module")
def disposable_database():
    name = os.environ.get("SPORTSPULSE_TEST_DB")
    if not name:
        pytest.skip("Set SPORTSPULSE_TEST_DB to run tests on disposable PostgreSQL")
    if not name.endswith("_test"):
        pytest.fail("The disposable database name must end with _test")

    with pytest.MonkeyPatch.context() as env:
        env.setenv("POSTGRES_DB", name)
        engine = create_engine(
            Settings().database_url,
            poolclass=NullPool,
            connect_args={"connect_timeout": 3},
        )
        config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
        try:
            with engine.connect() as connection:
                tables = set(inspect(connection).get_table_names())
                revision = MigrationContext.configure(connection).get_current_revision()
                if tables - {"alembic_version"} or revision is not None:
                    pytest.fail(
                        "The disposable test database must have an empty schema"
                    )
            yield engine, config
        finally:
            engine.dispose()
