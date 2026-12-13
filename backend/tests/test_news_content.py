from dataclasses import replace
from datetime import date

import pytest
from app_factory import create_test_app
from fastapi.testclient import TestClient
from sqlalchemy import insert, select, update
from test_news_navigation import NOW, add, publication
from test_news_navigation import data as data
from test_news_navigation import database as database

from app.models import (
    NewsPublication,
    NewsPublicationContent,
    NewsSource,
    Person,
    RosterEntry,
    RosterSnapshot,
)
from app.news.access import NewsAudience
from app.news.collector import _store
from app.news.content import content_previews, full_contents, validated_content
from app.news.source import CollectorError, ParsedPage, Publication, SourceConfig
from app.news.telegram import TelegramAdapter, telegram_sources
from app.rosters import SOURCE_KEY


def test_parser_keeps_full_text_and_short_lines():
    source = next(s for s in telegram_sources() if s.slug == "telegram-hc-akbars")
    text = (
        "КХЛ. Ак Барс объявил состав на матч<br><br>1:0<br>Да!<br>"
        + "Подробности. " * 150
    )
    html = (
        f'<div data-post="hc_akbars/123"><div class="tgme_widget_message_text">'
        f"{text}&lt;script&gt;пример&lt;/script&gt;</div>"
        '<time datetime="2026-11-22T09:00:00Z"></time></div>'
    )
    [post] = TelegramAdapter().parse(html.encode(), source, None).publications
    assert "\n\n1:0\nДа!\n" in post.text
    assert len(post.text) > 1000 and post.text.endswith("<script>пример</script>")
    [metadata] = (
        TelegramAdapter()
        .parse(html.encode(), source.model_copy(update={"retain_text": False}), None)
        .publications
    )
    assert metadata.text is None


def test_content_validation():
    for text in ("", "  ", "x\x00y", "x" * 65537):
        with pytest.raises(CollectorError, match="invalid_publication_text"):
            validated_content(text, ())
    attachment = dict(
        kind="audio",
        provider_id="test",
        source_url="https://media.invalid/item",
        duration_ms=100,
    )
    assert validated_content("Text", [attachment])[1][0]["kind"] == "audio"
    for change in (
        {"kind": "iframe"},
        {"source_url": "http://media.invalid/x"},
        {"source_url": "https://user:secret@media.invalid/x"},
        {"duration_ms": -1},
    ):
        with pytest.raises(CollectorError, match="invalid_publication_media"):
            validated_content("Text", [attachment | change])


def test_existing_publication_enriched_and_permissions_rechecked(data):
    identifier, source_id = publication(data, "fixture-content")
    with data.engine.begin() as db:
        row = (
            db.execute(
                select(NewsPublication.__table__).where(
                    NewsPublication.id == identifier
                )
            )
            .mappings()
            .one()
        )
        source = SourceConfig(
            slug="fixture-content",
            name="Fixture",
            permission_ref="fixture-grant",
            endpoint="https://fixture.invalid/feed",
            allowed_hosts={"fixture.invalid"},
            retain_text=True,
        )
        post = Publication(
            row["provider_id"],
            row["original_url"],
            row["canonical_url"],
            row["headline"],
            None,
            row["published_at"],
            text="Абзац. " * 200,
        )
        result = _store(
            db,
            source,
            source_id,
            ParsedPage((post, post)),
            NOW,
            row["origin"],
            synthetic=False,
            local_only=True,
        )
        assert result.stored == 0 and result.duplicate == 2
        preview = content_previews(db, [identifier], NewsAudience.MEMBER)[identifier]
        assert preview["has_more"] and len(preview["preview"]) <= 480
        assert full_contents(db, [identifier], NewsAudience.PUBLIC) == {}
        assert full_contents(db, [identifier], NewsAudience.DELIVERY) == {}
        updated = replace(post, text="Изменённый полный текст. " * 70)
        _store(
            db,
            source,
            source_id,
            ParsedPage((updated,)),
            NOW,
            row["origin"],
            synthetic=False,
            local_only=True,
        )
        assert db.scalar(select(NewsPublicationContent.text)) == updated.text
    endpoint = f"/api/v1/me/news/publications/{identifier}/content"
    with TestClient(create_test_app(), base_url="http://localhost") as client:
        assert client.get(endpoint).status_code == 401
        client.cookies.set("sp_test_session", data.tokens[0])
        assert client.get(endpoint).json()["text"] == updated.text
        assert (
            client.get("/api/v1/me/news/publications/not-an-id/content").status_code
            == 422
        )
        with data.engine.begin() as db:
            db.execute(
                update(NewsSource)
                .where(NewsSource.id == source_id)
                .values(license_note="different-grant")
            )
        assert client.get(endpoint).status_code == 404
        with data.engine.begin() as db:
            db.execute(
                update(NewsSource)
                .where(NewsSource.id == source_id)
                .values(license_note="fixture-grant", approval="HOLD")
            )
        assert client.get(endpoint).status_code == 404


def test_metadata_only_source_does_not_store_body(data):
    identifier, source_id = publication(data, "fixture-no-body")
    with data.engine.begin() as db:
        row = (
            db.execute(
                select(NewsPublication.__table__).where(
                    NewsPublication.id == identifier
                )
            )
            .mappings()
            .one()
        )
        source = SourceConfig(
            slug="fixture-no-body",
            name="Fixture",
            permission_ref="fixture-grant",
            endpoint="https://fixture.invalid/feed",
            allowed_hosts={"fixture.invalid"},
        )
        body = Publication(
            row["provider_id"],
            row["original_url"],
            row["canonical_url"],
            row["headline"],
            None,
            row["published_at"],
            text="Not retained",
        )
        _store(
            db,
            source,
            source_id,
            ParsedPage((body,)),
            NOW,
            row["origin"],
            synthetic=False,
            local_only=True,
        )
        assert full_contents(db, [identifier], NewsAudience.MEMBER) == {}


def test_catalog_subscription_targets_use_database_ids_and_require_membership(data):
    with TestClient(create_test_app(), base_url="http://localhost") as client:
        assert client.get("/dashboard/data").json()["subscription_targets"] is None
        client.cookies.set("sp_test_session", data.tokens[0])
        targets = client.get("/dashboard/data").json()["subscription_targets"]
        assert targets["teams"]["spartak-moscow"] == data.red
        assert targets["teams"]["cska-moscow"] == data.blue
        assert targets["leagues"]["khl"] == data.league


def test_profiles_have_scoped_news_and_recheck_access(data):
    post, source = publication(
        data, "fixture-profile", person=data.player, team=data.red
    )
    another, _ = publication(data, "fixture-profile", team=data.blue)
    player_url = f"/dashboard/profiles/person/{data.player}"
    source_url = "/dashboard/profiles/source/fixture-profile"
    with TestClient(create_test_app(), base_url="http://localhost") as client:
        assert client.get(source_url).status_code == 404
        assert client.get(player_url).json()["items"] == []
        assert client.get("/dashboard/teams/spartak-moscow/changes").status_code == 401
        client.cookies.set("sp_test_session", data.tokens[0])
        player = client.get(player_url).json()
        assert player["items"][0]["posts"][0]["id"] == post
        assert len(player["items"]) == 1
        assert {entity["slug"] for entity in player["items"][0]["entities"]} == {
            "fixture-player",
            "spartak-moscow",
        }
        items = client.get(source_url).json()["items"]
        assert {item["posts"][0]["id"] for item in items} == {post, another}
        changes = client.get("/dashboard/teams/spartak-moscow/changes").json()
        assert changes["since"] == "2026-06-01"
        assert changes["items"] == []
        with data.engine.begin() as db:
            db.execute(
                update(NewsSource)
                .where(NewsSource.id == source)
                .values(approval="HOLD")
            )
        assert client.get(source_url).status_code == 404
        assert client.get(player_url).json()["items"] == []


def test_favorites_require_account_and_remain_private(data):
    post, source = publication(data, "fixture-favorite", person=data.player)
    endpoint = "/api/v1/me/news/favorites"
    status_url = f"{endpoint}/status?publication_id={post}"
    headers = {"Origin": "http://localhost", "X-SportsPulse-CSRF": "1"}
    with TestClient(create_test_app(), base_url="http://localhost") as client:
        assert client.get(endpoint).status_code == 401
        client.cookies.set("sp_test_session", data.tokens[0])
        assert client.put(f"{endpoint}/{post}").status_code == 403
        assert client.put(f"{endpoint}/{post}", headers=headers).status_code == 204
        assert client.put(f"{endpoint}/{post}", headers=headers).status_code == 204
        assert client.get(status_url).json()["ids"] == [post]
        items = client.get(endpoint).json()["items"]
        assert len(items) == 1 and items[0]["posts"][0]["id"] == post
        assert items[0]["entities"][0]["id"] == data.player
        client.cookies.set("sp_test_session", data.tokens[1])
        assert client.get(status_url).json()["ids"] == []
        assert client.get(endpoint).json()["items"] == []
        assert client.delete(f"{endpoint}/{post}", headers=headers).status_code == 204
        client.cookies.set("sp_test_session", data.tokens[0])
        assert client.get(status_url).json()["ids"] == [post]
        with data.engine.begin() as db:
            db.execute(
                update(NewsSource)
                .where(NewsSource.id == source)
                .values(approval="HOLD")
            )
        assert client.get(endpoint).json()["items"] == []
        assert client.put(f"{endpoint}/{post}", headers=headers).status_code == 404
        assert client.delete(f"{endpoint}/{post}", headers=headers).status_code == 204
        assert client.get(status_url).json()["ids"] == []


def test_roster_absence_is_not_a_transfer(data):
    with data.engine.begin() as db:
        moved = add(db, Person, name="Fixture transfer", slug="fixture-transfer")
        stayed = add(db, Person, name="Fixture stays", slug="fixture-stays")
        snapshots = [
            add(
                db,
                RosterSnapshot,
                team_id=data.red,
                source_key=SOURCE_KEY,
                source_url="https://fixture.invalid/roster",
                observed_on=date(2026, 11, day),
                checksum=str(day),
            )
            for day in (17, 19)
        ]
        db.execute(
            insert(RosterEntry),
            [
                {
                    "snapshot_id": snapshots[0],
                    "person_id": data.player,
                    "name_key": "injured player",
                    "external_id": "9999999",
                },
                {
                    "snapshot_id": snapshots[0],
                    "person_id": moved,
                    "name_key": "fixture transfer",
                    "external_id": "23461",
                },
                *(
                    {
                        "snapshot_id": snapshot,
                        "person_id": stayed,
                        "name_key": "fixture stays",
                        "external_id": "9999998",
                    }
                    for snapshot in snapshots
                ),
            ],
        )
    with TestClient(create_test_app(), base_url="http://localhost") as client:
        client.cookies.set("sp_test_session", data.tokens[0])
        items = client.get("/dashboard/teams/spartak-moscow/changes").json()["items"]
        assert [(item["person_id"], item["direction"]) for item in items] == [
            (moved, "out")
        ]
        assert items[0]["source_url"].startswith("https://www.khl.ru/")
