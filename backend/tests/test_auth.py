from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import pytest
from alembic import command
from app_factory import create_policy_test_app as create_app
from app_factory import create_test_app
from fastapi.testclient import TestClient
from sqlalchemy import delete, inspect, select, update
from sqlalchemy.orm import Session

from app.auth_cleanup import purge_expired
from app.auth_email import EmailDeliveryError
from app.auth_security import RATE_LIMITS, token_hash
from app.models import AuthRateLimit, EmailToken, User, UserSession

API = "/api/v1"
EMAIL = "fixture@example.com"
OTHER = "other@example.com"
PASSWORD = "A fictional passphrase with spaces"
NEW_PASSWORD = "Another fictional passphrase"
LOCAL = "http://localhost"
PUBLIC = "https://public.example"
INBOX_KEY = "integration-test-inbox-key-only-000"
CSRF = {"Origin": LOCAL, "X-SportsPulse-CSRF": "1"}
INBOX_HEADERS = {**CSRF, "X-SportsPulse-Inbox-Key": INBOX_KEY}
COOKIE = "sp_test_session"
AUTH_TABLES = {
    "users",
    "user_sessions",
    "auth_email_tokens",
    "auth_rate_limits",
    "subscriptions",
}


def test_auth_migration_preserves_0008(disposable_database):
    engine, config = disposable_database
    command.upgrade(config, "0008")
    try:
        before = set(inspect(engine).get_table_names())
        assert before.isdisjoint(AUTH_TABLES)
        with engine.begin() as conn:
            conn.exec_driver_sql(
                "INSERT INTO news_sources (slug, name, license_note)"
                " VALUES ('auth-migration-fixture', 'Fictional source', 'fixture')"
            )
        command.upgrade(config, "head")
        assert set(inspect(engine).get_table_names()) == before | AUTH_TABLES | {
            "roster_entries",
            "publication_reads",
            "favorite_publications",
            "notification_preferences",
            "digest_runs",
            "delivery_attempts",
            "digest_entries",
            "telegram_bindings",
            "telegram_link_challenges",
            "telegram_updates",
            "roster_snapshots",
            "roster_refresh_states",
            "news_publication_contents",
        }
        command.check(config)
        command.downgrade(config, "0008")
        assert set(inspect(engine).get_table_names()) == before
        with engine.connect() as conn:
            assert conn.exec_driver_sql(
                "SELECT approval, allow_display FROM news_sources"
                " WHERE slug = 'auth-migration-fixture'"
            ).one() == ("HOLD", False)
    finally:
        command.downgrade(config, "base")


@pytest.fixture(scope="module")
def engine(disposable_database):
    db_engine, config = disposable_database
    command.upgrade(config, "head")
    try:
        yield db_engine
    finally:
        command.downgrade(config, "base")


@pytest.fixture
def local_app(engine, monkeypatch):
    monkeypatch.setenv("APP_ENV", "test")
    monkeypatch.setenv("AUTH_TEST_INBOX_KEY", INBOX_KEY)
    monkeypatch.delenv("AUTH_ORIGIN", raising=False)
    app = create_test_app()
    yield app
    with engine.begin() as conn:
        conn.execute(delete(User))
        conn.execute(delete(AuthRateLimit))


@pytest.fixture
def client(local_app):
    with TestClient(local_app, base_url=LOCAL) as client:
        yield client


def post(client, action, payload=None, *, headers=CSRF):
    return client.post(f"{API}/auth/{action}", json=payload, headers=headers)


def get_inbox(client, email=EMAIL):
    response = post(client, "test-inbox", {"email": email}, headers=INBOX_HEADERS)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    return response.json()


def login(client, email=EMAIL, password=PASSWORD, *, headers=CSRF):
    return post(
        client, "login", {"email": email, "password": password}, headers=headers
    )


def verified_account(client, email=EMAIL):
    assert post(client, "register", {"email": email}).status_code == 202
    [message] = get_inbox(client, email)
    assert message["purpose"] == "verify"
    assert (
        post(
            client, "verify-email", {"token": message["token"], "password": PASSWORD}
        ).status_code
        == 204
    )


def test_registration_verification_session_rotation_and_logout(client, engine):
    assert client.get(f"{API}/me").status_code == 401
    assert post(client, "register", {"email": "Fixture@Example.Com"}).status_code == 202
    [message] = get_inbox(client)
    token = message["token"]
    assert login(client).status_code == 401
    assert post(client, "test-inbox", {"email": EMAIL}).status_code == 404
    with Session(engine) as db:
        user = db.scalar(select(User))
        assert user.email == EMAIL
        assert user.password_hash is None
        assert db.get(EmailToken, token_hash(token)).token_hash != token

    credentials = {"token": token, "password": PASSWORD}
    assert post(client, "reset-password", credentials).status_code == 400
    assert post(
        client, "verify-email", {**credentials, "password": "too short"}
    ).json() == {"detail": "Invalid account input"}
    assert post(client, "verify-email", credentials).status_code == 204
    assert get_inbox(client) == []
    assert post(client, "verify-email", credentials).status_code == 400
    assert client.get(f"{API}/me").status_code == 401
    response = login(client)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert "HttpOnly" in response.headers["set-cookie"]
    assert "SameSite=strict" in response.headers["set-cookie"]
    assert "Path=/" in response.headers["set-cookie"]
    assert "Domain=" not in response.headers["set-cookie"]
    assert response.json().keys() == {"id", "email", "role"}
    assert response.json()["role"] == "user"
    first_session = client.cookies.get(COOKIE)
    with Session(engine) as db:
        assert db.scalar(select(User.password_hash)).startswith("$argon2id$")
        assert (
            db.get(UserSession, token_hash(first_session)).token_hash != first_session
        )

    assert login(client).status_code == 200
    second_session = client.cookies.get(COOKIE)
    assert first_session != second_session
    with Session(engine) as db:
        assert db.get(UserSession, token_hash(first_session)) is None
    assert client.get(f"{API}/me").json() == response.json()
    assert post(client, "logout").status_code == 204
    assert not client.cookies.get(COOKIE)
    assert (
        client.get(
            f"{API}/me", headers={"Cookie": f"{COOKIE}={second_session}"}
        ).status_code
        == 401
    )


def test_csrf_and_validation_are_enforced(client):
    wrong_origin = {**CSRF, "Origin": "http://localhost:3000"}
    for headers in ({}, {"Origin": LOCAL}, wrong_origin, {"X-SportsPulse-CSRF": "1"}):
        assert (
            post(client, "register", {"email": EMAIL}, headers=headers).status_code
            == 403
        )
        assert login(client, headers=headers).status_code == 403
        assert post(client, "logout", headers=headers).status_code == 403
        assert (
            client.request(
                "DELETE", f"{API}/me", json={"password": PASSWORD}, headers=headers
            ).status_code
            == 403
        )
    assert get_inbox(client) == []
    assert (
        post(client, "register", {"email": EMAIL, "role": "admin"}).status_code == 422
    )
    too_long = "do-not-reflect-this" * 100
    invalid = login(client, password=too_long)
    assert invalid.status_code == 422
    assert too_long not in invalid.text
    assert invalid.headers["cache-control"] == "no-store"


def test_roles_and_password_confirmed_deletion_isolate_accounts(
    client, local_app, engine
):
    verified_account(client)
    verified_account(client, OTHER)
    with TestClient(local_app, base_url=LOCAL) as other:
        assert other.get(f"{API}/admin/me").status_code == 401
        assert login(client).status_code == 200
        assert login(other, OTHER).status_code == 200
        assert client.get(f"{API}/me").json()["email"] == EMAIL
        assert other.get(f"{API}/me").json()["email"] == OTHER
        assert client.get(f"{API}/admin/me").status_code == 403

        with engine.begin() as conn:
            conn.execute(update(User).where(User.email == OTHER).values(role="admin"))
        assert other.get(f"{API}/admin/me").json()["role"] == "admin"
        assert client.get(f"{API}/admin/me").status_code == 403

        # Deleting an account must remove its tokens and sessions, including
        # sessions in other browsers, without affecting the other account.
        assert (
            post(client, "request-password-reset", {"email": EMAIL}).status_code == 202
        )
        [message] = get_inbox(client)
        cookie = client.cookies.get(COOKIE)
        wrong = client.request(
            "DELETE", f"{API}/me", json={"password": "wrong"}, headers=CSRF
        )
        assert wrong.status_code == 401
        assert client.get(f"{API}/me").status_code == 200
        assert (
            client.request(
                "DELETE",
                f"{API}/me",
                json={"password": PASSWORD, "email": OTHER},
                headers=CSRF,
            ).status_code
            == 422
        )
        assert (
            client.request(
                "DELETE", f"{API}/me", json={"password": PASSWORD}, headers=CSRF
            ).status_code
            == 204
        )
        assert get_inbox(client) == []
        assert (
            post(
                client,
                "reset-password",
                {"token": message["token"], "password": NEW_PASSWORD},
            ).status_code
            == 400
        )
        assert (
            client.get(
                f"{API}/me", headers={"Cookie": f"{COOKIE}={cookie}"}
            ).status_code
            == 401
        )
        assert other.get(f"{API}/admin/me").status_code == 200
        with Session(engine) as db:
            assert list(db.scalars(select(User.email))) == [OTHER]
            assert db.get(EmailToken, token_hash(message["token"])) is None
            assert db.get(UserSession, token_hash(cookie)) is None


def test_password_reset_single_winner_revokes_sessions(client, local_app):
    verified_account(client)
    assert login(client).status_code == 200
    with TestClient(local_app, base_url=LOCAL) as other:
        assert login(other).status_code == 200
        assert (
            post(client, "request-password-reset", {"email": EMAIL}).status_code == 202
        )
        [first] = get_inbox(client)
        assert (
            post(client, "request-password-reset", {"email": EMAIL}).status_code == 202
        )
        [second] = get_inbox(client)

        def reset(token):
            with TestClient(local_app, base_url=LOCAL) as browser:
                return post(
                    browser,
                    "reset-password",
                    {"token": token, "password": NEW_PASSWORD},
                ).status_code

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(reset, [first["token"], second["token"]]))
        assert sorted(results) == [204, 400]
        assert reset(first["token"]) == reset(second["token"]) == 400
        assert client.get(f"{API}/me").status_code == 401
        assert other.get(f"{API}/me").status_code == 401
        assert login(client).status_code == 401
        assert login(client, password=NEW_PASSWORD).status_code == 200


def test_logout_all_and_expired_session(client, local_app, engine):
    verified_account(client)
    assert login(client).status_code == 200
    with TestClient(local_app, base_url=LOCAL) as other:
        assert login(other).status_code == 200
        assert post(client, "logout-all").status_code == 204
        assert other.get(f"{API}/me").status_code == 401
    assert login(client).status_code == 200
    with engine.begin() as conn:
        conn.execute(
            update(UserSession).values(
                expires_at=datetime.now(UTC) - timedelta(seconds=1)
            )
        )
    assert client.get(f"{API}/me").status_code == 401


def test_expired_email_token_and_cleanup(client, engine):
    assert post(client, "register", {"email": EMAIL}).status_code == 202
    [message] = get_inbox(client)
    expired = datetime.now(UTC) - timedelta(days=8)
    with engine.begin() as conn:
        conn.execute(update(EmailToken).values(expires_at=expired))
        conn.execute(update(AuthRateLimit).values(expires_at=expired))
        conn.execute(update(User).values(created_at=expired))
    assert (
        post(
            client, "verify-email", {"token": message["token"], "password": PASSWORD}
        ).status_code
        == 400
    )
    with Session(engine) as db, db.begin():
        counts = purge_expired(db)
        assert counts["pending_accounts"] == 1
        assert counts["rate_limits"] == 2
        assert db.scalar(select(User)) is None
        assert db.scalar(select(EmailToken)) is None


def test_neutral_email_responses_and_login_limits(client, local_app, monkeypatch):
    verified_account(client)
    for action in ("register", "request-password-reset"):
        valid = post(client, action, {"email": EMAIL})
        unknown = post(client, action, {"email": OTHER})
        assert (valid.status_code, valid.content) == (
            unknown.status_code,
            unknown.content,
        )
        assert valid.status_code == 202
    assert [message["purpose"] for message in get_inbox(client, OTHER)] == ["verify"]
    assert [message["purpose"] for message in get_inbox(client, EMAIL)] == ["reset"]

    monkeypatch.setitem(RATE_LIMITS, "login", (3, 2, timedelta(minutes=15)))
    valid = login(client, EMAIL, "wrong")
    unknown = login(client, "missing@example.com", "wrong")
    assert valid.status_code == unknown.status_code == 401
    assert valid.content == unknown.content
    assert login(client, EMAIL, "wrong").status_code == 401
    assert login(client, OTHER, "wrong").status_code == 429
    with TestClient(local_app, base_url=LOCAL, client=("192.0.2.20", 123)) as other:
        limited = login(other)
        assert limited.status_code == 429
        assert limited.headers["Retry-After"] == "900"


def test_secure_policy_scope_without_operator_codes(client, monkeypatch):
    verified_account(client)
    monkeypatch.setenv("AUTH_ORIGIN", PUBLIC)
    monkeypatch.setenv("AUTH_RATE_KEY", "public-settings-integration-test-key")
    app = create_app()
    headers = {**CSRF, "Origin": PUBLIC}
    with TestClient(app, base_url=PUBLIC) as public:
        assert (
            post(
                public,
                "test-inbox",
                {"email": EMAIL},
                headers={**INBOX_HEADERS, "Origin": PUBLIC},
            ).status_code
            == 404
        )
        for action in ("register", "request-password-reset"):
            assert (
                post(public, action, {"email": EMAIL}, headers=headers).status_code
                == 503
            )
        response = login(public, headers=headers)
        assert response.status_code == 200
        cookie = response.headers["set-cookie"]
        assert cookie.startswith("__Host-sp_session=")
        assert (
            "Secure" in cookie and "HttpOnly" in cookie and "SameSite=strict" in cookie
        )
        assert public.get(f"{API}/me").json()["email"] == EMAIL
        assert public.get("/dashboard/data").status_code == 200
    with TestClient(app, base_url="http://public.example") as insecure:
        assert login(insecure, headers=headers).status_code == 403
        assert insecure.get(f"{API}/me").status_code == 403


def test_public_auth_requires_secure_transport(monkeypatch):
    monkeypatch.delenv("AUTH_ORIGIN", raising=False)
    with TestClient(create_app()) as public:
        assert public.get(f"{API}/me").status_code == 403
    monkeypatch.setenv("AUTH_ORIGIN", "http://public.example")
    with pytest.raises(ValueError, match="AUTH_ORIGIN"):
        create_app()


def test_delivery_failure_rolls_back_token_and_can_be_retried(
    client, local_app, engine, caplog
):
    original = local_app.state.auth.mail

    class FailedMail:
        def deliver(self, *args):
            raise EmailDeliveryError("smtp_delivery_failed")

        def clear(self, *args):
            pass

    local_app.state.auth.mail = FailedMail()
    assert post(client, "register", {"email": EMAIL}).status_code == 202
    with Session(engine) as db:
        assert db.scalar(select(User).where(User.email == EMAIL)) is None
        assert db.scalar(select(EmailToken)) is None
    assert "auth_email_delivery_failed" in caplog.text
    assert EMAIL not in caplog.text
    local_app.state.auth.mail = original
    assert post(client, "register", {"email": EMAIL}).status_code == 202
    assert len(get_inbox(client)) == 1
