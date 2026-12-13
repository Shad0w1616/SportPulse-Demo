from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.engine import Engine
from sqlalchemy.exc import OperationalError

from app import main
from app.core.config import Settings


@pytest.fixture
def engine(monkeypatch):
    engine = MagicMock(spec=Engine)
    monkeypatch.setattr(main, "create_engine", lambda *args, **kwargs: engine)
    return engine


def test_live_does_not_use_database(engine):
    with TestClient(main.create_app()) as client:
        response = client.get("/health/live")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    engine.connect.assert_not_called()


def test_ready_checks_database(engine, monkeypatch):
    monkeypatch.setattr(main.ScriptDirectory, "get_heads", lambda self: ["test-head"])
    monkeypatch.setattr(
        main.MigrationContext,
        "configure",
        lambda connection: MagicMock(get_current_heads=lambda: ("test-head",)),
    )
    with TestClient(main.create_app()) as client:
        response = client.get("/health/ready")

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "database": "ok"}
    connection_context = engine.connect.return_value
    query = connection_context.__enter__.return_value.execute.call_args.args[0]
    assert str(query) == "SELECT 1"
    connection_context.__exit__.assert_called_once()


def test_ready_hides_database_error(engine):
    engine.connect.side_effect = OperationalError(
        None, None, RuntimeError("private connection details")
    )

    with TestClient(main.create_app()) as client:
        response = client.get("/health/ready")

    assert response.status_code == 503
    assert response.json() == {"detail": "Database unavailable"}


def test_database_settings_read_environment(monkeypatch):
    monkeypatch.setenv("POSTGRES_HOST", "example-db")
    monkeypatch.setenv("POSTGRES_PORT", "5433")
    monkeypatch.setenv("POSTGRES_DB", "example")
    monkeypatch.setenv("POSTGRES_USER", "dev")
    monkeypatch.setenv("POSTGRES_PASSWORD", "dummy@:/password")

    url = Settings().database_url
    assert (url.host, url.port, url.database, url.username) == (
        "example-db",
        5433,
        "example",
        "dev",
    )
    assert url.password == "dummy@:/password"
