import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from importlib.resources import files

from alembic import command
from app_factory import create_test_app
from fastapi.testclient import TestClient
from sqlalchemy import update

from app.core.config import Settings
from app.models import NewsSource
from app.news.collector import collect_sources
from app.news.resolve import resolve_publications
from app.news.stories import group_publications
from app.news.story_rules import ArticleEvidence, same_event
from app.news.telegram import Channel, TelegramAdapter, channels, telegram_sources
from app.news.transport import FeedResponse
from app.seed_reference import seed_reference


def _post(channel, identifier, text):
    return (
        f'<div class="tgme_widget_message" data-post="{channel}/{identifier}">'
        f'<div class="tgme_widget_message_text"><b>{text}</b><br>Продолжение записи</div>'
        '<div><time datetime="2026-11-17T09:00:00Z"></time></div></div>'
    )


def test_telegram_pool_and_public_markup():
    assert len(telegram_sources()) == len({item.slug for item in channels()}) == 81
    source = next(
        source for source in telegram_sources() if source.slug == "telegram-hockeybz"
    )
    handle = "hockeybz"
    html = "".join(
        [
            _post(handle, 1, "КХЛ. Пробная новость о матче"),
            _post(handle, 2, "НХЛ. Результаты вечерних матчей"),
            _post(handle, 3, "Реклама нового турнира КХЛ"),
            _post("another_channel", 4, "КХЛ. Запись другого канала"),
            _post(handle, 5, "Бывший игрок команд КХЛ обсудил новый рекорд в НХЛ"),
        ]
    )
    [item] = TelegramAdapter().parse(html.encode(), source, None).publications
    assert item.original_url == "https://t.me/hockeybz/1"
    assert item.headline == "КХЛ. Пробная новость о матче"
    assert item.summary is None
    assert collect_sources(None, [source], allow_network=True)[0].outcome == "disabled"

    html = _post(
        handle, 6, "Переход в «Факел»<br>Иван Примеров подписал контракт на три года"
    )
    [item] = (
        TelegramAdapter()
        .parse(html.replace("Переход в", "Трансфер КХЛ в").encode(), source, None)
        .publications
    )
    assert "Иван Примеров" in item.headline


def test_additional_channels_have_reviewed_audience_and_club_scope():
    data = files("app").joinpath("data")
    review = json.loads(
        data.joinpath("khl-telegram-review.json").read_text(encoding="utf8")
    )
    catalog = json.loads(data.joinpath("khl-2026-27.json").read_text(encoding="utf8"))
    clubs = {row["slug"] for row in catalog["clubs"]}
    pool = {row.handle.casefold(): row for row in channels()}
    assert len(pool) == len(channels())
    added = review["added"]
    assert len({row["handle"].casefold() for row in added}) == len(added)
    assert {row["team"] for row in added} == clubs
    for team in clubs:
        assert 1 <= sum(row["team"] == team for row in added) <= 5
    for row in added:
        channel = pool[row["handle"].casefold()]
        assert channel.kind == "club" and channel.teams == (row["team"],)
        assert row["subscribers"] >= review["minimum_subscribers"] == 1000
        assert row["preview_posts"] > 0
        assert row["evidence_url"].lower() == "https://t.me/" + channel.handle
        assert row["checked_on"] == review["checked_on"]


def test_mixed_club_channels_require_hockey_context(monkeypatch):
    channel = Channel(
        handle="example_club",
        name="Факел",
        kind="club",
        teams=("example-team",),
        requires_hockey_context=True,
    )
    monkeypatch.setattr("app.news.telegram.channels", lambda: (channel,))
    monkeypatch.setattr("app.news.telegram._club_aliases", lambda: ("факел",))
    source = telegram_sources()[0]
    body = "".join(
        [
            _post(channel.handle, 1, "Футбол. Факел объявил состав на матч"),
            _post(channel.handle, 2, "Факел объявил состав на матч"),
            _post(channel.handle, 3, "КХЛ. Факел объявил состав на матч"),
            _post(channel.handle, 4, "Хоккей. Факел забросил решающую шайбу"),
        ]
    )
    publications = TelegramAdapter().parse(body.encode(), source, None).publications
    assert [row.provider_id for row in publications] == ["3", "4"]


def test_telegram_handles_are_case_insensitive():
    channel = Channel(
        handle="Example_Club", name="Факел", kind="club", teams=("example-team",)
    )
    assert channel.handle == "example_club"
    assert channel.slug == "telegram-example-club"
    assert channel.url == "https://t.me/s/example_club"


def test_matching_two_teams_and_score_with_different_wording():
    when = datetime(2026, 11, 17, tzinfo=UTC)
    teams = frozenset({("team", 1), ("team", 2)})
    aliases = frozenset({"Факел", "Кометы"})
    first = ArticleEvidence(
        1,
        1,
        "1",
        "https://t.me/alpha/1",
        "Факел обыграл Кометы 3:2 на выезде",
        None,
        when,
        True,
        teams,
        aliases,
    )
    second = ArticleEvidence(
        2,
        2,
        "1",
        "https://t.me/bravo/1",
        "Победа 3:2. Факел сдержал Кометы",
        None,
        when + timedelta(hours=1),
        True,
        teams,
        aliases,
    )
    assert same_event(first, second)["reason"] == "same_teams_and_result"

    club = frozenset({("team", 1)})
    first = replace(
        first,
        headline="Факел подписал контракт с Иваном Примеровым до 2029 года",
        entities=club,
    )
    second = replace(
        second,
        headline="Иван Примеров подписал с Факелом контракт на 3 года",
        entities=club,
    )
    assert same_event(first, second)["reason"] == "same_team_and_contract_name"
    assert (
        same_event(
            first,
            replace(second, headline=second.headline.replace("Примеров", "Иванов")),
        )
        is None
    )
    assert (
        same_event(
            first, replace(second, headline=second.headline.replace("Иван ", "Петр "))
        )
        is None
    )


def test_telegram_end_to_end_and_news_filters(disposable_database, monkeypatch):
    engine, config = disposable_database
    command.upgrade(config, "head")
    try:
        seed_reference(Settings(app_env="production"))
        chosen = tuple(
            source
            for source in telegram_sources()
            if source.slug in {"telegram-khl-official-telegram", "telegram-hc-akbars"}
        )

        def fetch_page(source, *_args):
            handle = source.endpoint.rsplit("/", 1)[-1]
            headline = (
                "КХЛ. Победа Ак Барса. Трактор уступил 3:2"
                if handle == "khl_official_telegram"
                else "КХЛ. Ак Барс обыграл Трактор 3:2"
            )
            return FeedResponse(200, {}, _post(handle, 17, headline).encode())

        result = collect_sources(
            engine, chosen, allow_network=True, allow_local=True, request=fetch_page
        )
        assert [row.stored for row in result] == [1, 1]
        assert [
            row["status"]
            for row in resolve_publications(engine, "hockey", app_env="production")
        ] == ["MATCHED", "MATCHED"]
        groups = group_publications(engine, "hockey", app_env="production")
        assert len({row["story_id"] for row in groups}) == 1
        assert groups[1]["comparisons"][0]["reason"] == "same_teams_and_result"
        monkeypatch.setenv("APP_ENV", "production")
        with TestClient(create_test_app(), base_url="http://localhost") as client:
            page = client.get(
                "/dashboard/news", params={"team": "ak-bars-kazan", "kind": "club"}
            )
            assert page.status_code == 200
            [item] = page.json()["items"]
            assert len(item["posts"]) == 1
            assert item["posts"][0]["content"]["available"] is True
            assert "Продолжение записи" in item["posts"][0]["content"]["preview"]
            assert [channel["slug"] for channel in page.json()["channels"]] == [
                "telegram-hc-akbars"
            ]
            league_page = client.get("/dashboard/news").json()
            assert len(league_page["items"][0]["posts"]) == 1
            assert [channel["slug"] for channel in league_page["channels"]] == [
                "telegram-khl-official-telegram"
            ]
            assert (
                client.get("/dashboard/news", params={"team": "russia-men"}).json()[
                    "items"
                ]
                == []
            )
            with engine.begin() as db:
                db.execute(
                    update(NewsSource)
                    .where(NewsSource.slug.in_([source.slug for source in chosen]))
                    .values(approval="HOLD")
                )
            assert client.get("/dashboard/news").json()["items"] == []
            assert (
                client.get(f"/api/v1/news/stories/{groups[0]['story_id']}").status_code
                == 404
            )

        def unexpected(*_args):
            raise AssertionError("Revoked configuration must not fetch")

        assert [
            row.outcome
            for row in collect_sources(
                engine, chosen, allow_network=True, allow_local=True, request=unexpected
            )
        ] == ["disabled", "disabled"]
    finally:
        command.downgrade(config, "base")
