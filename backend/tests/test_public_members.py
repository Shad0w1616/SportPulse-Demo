from fastapi.testclient import TestClient
from test_personal_feed import data as data
from test_personal_feed import database as database
from test_personal_feed import event, follow
from test_public_site import HEADERS, ORIGIN
from test_public_site import public_env as public_env

from app.core.config import Settings
from app.main import create_app


def test_operator_confirmed_members_retain_news_rosters_and_read_state(
    data, public_env, monkeypatch, tmp_path
):
    monkeypatch.setenv("DASHBOARD_DATA_DIR", str(tmp_path))
    (tmp_path / "khl-observations.json").write_text(
        '{"clubs": [{"slug": "fixture-club"}]}'
    )
    settings = Settings()
    monkeypatch.setattr("app.main.Settings", lambda: settings)
    monkeypatch.setattr("app.main.create_engine", lambda *a, **k: data.engine)
    app = create_app()
    story, _, _ = event(data)
    follow(data, team_id=data.red)
    with TestClient(app, base_url=ORIGIN) as client:
        assert client.get("/dashboard/data").json()["observations"] is None
        assert client.get("/api/v1/me/news/stories").status_code == 401
        client.cookies.set("__Host-sp_session", data.tokens[0])
        snapshot = client.get("/dashboard/data")
        assert snapshot.json()["observations"]["clubs"][0]["slug"] == "fixture-club"
        assert snapshot.headers["cache-control"] == "no-store"
        feed = client.get("/api/v1/me/news/stories")
        assert feed.status_code == 200
        assert [item["id"] for item in feed.json()["items"]] == [story]
        assert client.get(f"/api/v1/me/news/stories/{story}").status_code == 200
        assert (
            client.put(
                f"/api/v1/me/news/stories/{story}/read",
                json={"is_read": True},
                headers=HEADERS,
            ).status_code
            == 200
        )
        assert client.get(f"/api/v1/me/news/stories/{story}").json()["is_read"] is True
        # Public API retains its source restrictions even with an account cookie.
        assert client.get("/api/v1/news/feed").json()["items"] == []
        assert client.get("/dashboard/docs/log").status_code == 404
        assert (
            client.post(
                "/api/v1/me/subscriptions", json={"team_id": data.blue}, headers=HEADERS
            ).status_code
            == 200
        )
        assert (
            "member"
            in client.get("/api/v1/me/notification-preferences").json()["preview_modes"]
        )
        assert client.post("/api/v1/auth/logout", headers=HEADERS).status_code == 204
        assert client.get("/dashboard/data").json()["observations"] is None
        assert client.get("/api/v1/me/news/stories").status_code == 401
