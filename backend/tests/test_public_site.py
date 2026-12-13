import pytest
from alembic import command
from fastapi.testclient import TestClient
from sqlalchemy import delete

from app.auth_email import SMTPEmailAdapter
from app.core.config import Settings
from app.main import create_app
from app.models import AuthRateLimit, User
from app.news.access import NewsAudience

ORIGIN = "https://sandbox.example"
KEY = "fictional-operator-inbox-key-000000000"
HEADERS = {"Origin": ORIGIN, "X-SportsPulse-CSRF": "1"}


@pytest.fixture
def public_env(monkeypatch):
    for key, value in {
        "APP_ENV": "staging",
        "POSTGRES_DB": "fixture_staging",
        "POSTGRES_USER": "fixture_role",
        "POSTGRES_PASSWORD": "fictional-database-password-000000000",
        "PUBLIC_HOSTS": '["sandbox.example"]',
        "AUTH_ORIGIN": ORIGIN,
        "AUTH_RATE_KEY": "fictional-auth-rate-key-000000000000",
        "AUTH_TEST_INBOX_KEY": KEY,
    }.items():
        monkeypatch.setenv(key, value)


def test_public_shell_has_full_account_features_without_private_files(
    public_env, monkeypatch, tmp_path
):
    monkeypatch.setenv("DASHBOARD_DATA_DIR", str(tmp_path))
    for name in ("khl-observations.json", "spartak-pilot.json"):
        (tmp_path / name).write_text('{"secret": "private snapshot"}')
    (tmp_path / "task-log.md").write_text("private operator log")
    app = create_app()
    assert app.state.news_audience is NewsAudience.PUBLIC
    with TestClient(app, base_url=ORIGIN) as client:
        page = client.get("/")
        assert page.status_code == 200
        assert 'href="#subscriptions"' in page.text
        assert 'href="#preferences"' in page.text
        assert 'id="account-dialog"' in page.text
        assert 'href="#history"' not in page.text
        assert client.get("/private-access").status_code == 404
        for asset in (
            "dashboard.js",
            "account.js",
            "subscriptions.js",
            "preferences.js",
            "style.css",
        ):
            assert client.get("/dashboard/assets/" + asset).status_code == 200
        data = client.get("/dashboard/data").json()
        assert len(data["catalog"]["clubs"]) == 22
        assert data["public"] is True
        assert data["observations"] is data["pilot"] is data["demo"] is None
        assert data["subscription_targets"] is None
        assert client.get("/dashboard/docs/log").status_code == 404
        assert client.get("/api/v1/me").status_code == 401
        assert (
            client.post(
                "/api/v1/auth/register", json={"email": "fixture@example.com"}
            ).status_code
            == 403
        )
    with TestClient(app, base_url="https://unknown.example") as client:
        assert client.get("/").status_code == 400


@pytest.mark.parametrize(
    "name,value",
    [
        ("AUTH_ORIGIN", "http://sandbox.example"),
        ("PUBLIC_HOSTS", '["*"]'),
        ("AUTH_RATE_KEY", "short"),
        ("POSTGRES_DB", "sportspulse"),
        ("POSTGRES_PASSWORD", "short"),
    ],
)
def test_public_site_rejects_unsafe_settings(public_env, monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    with pytest.raises(ValueError):
        create_app()


def test_only_public_entry_point_exists():
    from app import main

    assert not hasattr(main, "create_local_app")
    assert not hasattr(main, "create_private_app")
    assert not hasattr(main, "create_public_sandbox_app")


def test_public_site_account_lifecycle(public_env, disposable_database, monkeypatch):
    engine, config = disposable_database
    settings = Settings(
        auth_email_backend="smtp",
        smtp_host="smtp.example.com",
        smtp_username="fixture-smtp-user",
        smtp_password="fixture-smtp-password",
        smtp_from="noreply@example.com",
    )
    outbox = []
    monkeypatch.setattr(
        SMTPEmailAdapter,
        "deliver",
        lambda self, email, message: outbox.append((email, message)),
    )
    for key, value in {
        "POSTGRES_DB": engine.url.database,
        "POSTGRES_USER": engine.url.username,
        "POSTGRES_PASSWORD": engine.url.password,
        "POSTGRES_HOST": engine.url.host,
        "POSTGRES_PORT": str(engine.url.port or 5432),
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr("app.main.Settings", lambda: settings)
    # Use only the isolated database; retain deployment validation on Settings.
    command.upgrade(config, "head")
    monkeypatch.setattr("app.main.create_engine", lambda *args, **kwargs: engine)
    app = create_app()
    email = "public-sandbox-fixture@example.com"
    password = "A fictional sandbox test passphrase"
    try:
        with TestClient(app, base_url=ORIGIN) as client:

            def post(path, payload, headers=HEADERS):
                return client.post("/api/v1/" + path, json=payload, headers=headers)

            assert post("auth/register", {"email": email}).status_code == 202
            assert post("auth/test-inbox", {"email": email}).status_code == 404
            inbox = post(
                "auth/test-inbox",
                {"email": email},
                {**HEADERS, "X-SportsPulse-Inbox-Key": KEY},
            )
            assert inbox.status_code == 404
            assert outbox[0][0] == email
            token = outbox[0][1].token
            assert (
                post(
                    "auth/verify-email", {"token": token, "password": password}
                ).status_code
                == 204
            )
            login = post("auth/login", {"email": email, "password": password})
            assert login.status_code == 200
            cookie = login.headers["set-cookie"].lower()
            assert "__host-sp_session=" in cookie
            assert (
                "secure" in cookie
                and "httponly" in cookie
                and "samesite=strict" in cookie
            )
            assert client.get("/api/v1/me").status_code == 200
            assert client.get("/api/v1/me/subscriptions").status_code == 200
            assert post("auth/logout", None).status_code == 204
            assert client.get("/api/v1/me").status_code == 401
    finally:
        with engine.begin() as db:
            db.execute(delete(User))
            db.execute(delete(AuthRateLimit))
        command.downgrade(config, "base")
