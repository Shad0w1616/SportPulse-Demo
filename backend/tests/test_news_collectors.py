from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event

import pytest
from alembic import command
from pydantic import ValidationError
from sqlalchemy import func, inspect, select

from app.models import NewsCollectorState, NewsPublication, NewsSource
from app.news import transport
from app.news.collector import collect_fixture, collect_sources
from app.news.feed import FeedAdapter
from app.news.source import CollectorError, SourceConfig
from app.news.transport import FeedResponse

FIXTURES = Path(__file__).parent / "fixtures"
RSS = FIXTURES / "news_feed_rss.xml"
ATOM = FIXTURES / "news_feed_atom.xml"
NOW = datetime(2026, 11, 17, 20, tzinfo=UTC)
ETAG = '"fixture-v1"'
MODIFIED = "Tue, 17 Nov 2026 17:00:00 GMT"


def source(**changes):
    return SourceConfig.model_validate(
        {
            "slug": "test-source",
            "name": "Fictional publisher",
            "endpoint": "https://news.sportspulse.invalid/feed/",
            "allowed_hosts": ["news.sportspulse.invalid"],
            "approval": "APPROVED",
            "enabled": True,
            "allow_fetch": True,
            "allow_store": True,
            "permission_ref": "test-permission-v1",
            "interval_seconds": 10,
            "circuit_failures": 2,
            "circuit_seconds": 60,
            **changes,
        }
    )


def unexpected(*args, **kwargs):
    pytest.fail("Unexpected database or transport call")


def test_gate_blocks_unapproved_disabled_and_default_network(monkeypatch):
    monkeypatch.setattr(transport, "_public_address", unexpected)
    assert (
        collect_sources(None, [source()], request=unexpected)[0].outcome == "disabled"
    )
    results = collect_sources(
        None,
        [
            source(approval="HOLD"),
            source(approval="REJECTED"),
            source(enabled=False),
            source(allow_fetch=False),
            source(allow_store=False),
        ],
        allow_network=True,
        request=unexpected,
    )
    assert [result.outcome for result in results] == ["disabled"] * 5
    with pytest.raises(CollectorError, match="source_disabled"):
        transport.fetch(source(approval="HOLD"), source().endpoint, {})
    with pytest.raises(CollectorError, match="fixtures_require_demo_or_test"):
        collect_fixture(None, RSS, app_env="production")


@pytest.mark.parametrize(
    "changes",
    [
        {"permission_ref": ""},
        {"endpoint": "https://news.sportspulse.invalid.attacker.invalid/feed/"},
        {"endpoint": "https://user@news.sportspulse.invalid/feed/"},
        {"endpoint": "https://news.sportspulse.invalid:8443/feed/"},
        {"endpoint": "https://news.sportspulse.invalid/feed/?key=value"},
        {"endpoint": "https://127.0.0.1/", "allowed_hosts": ["127.0.0.1"]},
        {"allowed_hosts": ["*.sportspulse.invalid"]},
        {"secret": "dummy"},
    ],
)
def test_config_rejects_unsafe_urls_and_approval(changes):
    with pytest.raises(ValidationError):
        source(**changes)


def test_rss_and_atom_golden_normalization():
    adapter = FeedAdapter()
    feed = adapter.parse(RSS.read_bytes(), source(retain_summary=True), None)
    assert feed.rejected == 0
    first = feed.publications[0]
    assert first.provider_id == "fixture-rss-001"
    assert first.canonical_url == "https://news.sportspulse.invalid/articles/comet"
    assert first.original_url.endswith("#roster")
    assert first.published_at == datetime(2026, 11, 16, 14, tzinfo=UTC)
    assert first.headline == "Комета объявила состав"
    assert first.summary == "Тестовый анонс."
    atom = adapter.parse(
        ATOM.read_bytes(), source(retain_summary=True), None
    ).publications[0]
    assert atom.original_url == "https://news.sportspulse.invalid/articles/match"
    assert atom.summary == "Анонс матча."
    assert atom.timestamp_kind == "updated"
    assert atom.published_at == datetime(2026, 11, 17, 17, tzinfo=UTC)
    assert (
        adapter.parse(RSS.read_bytes(), source(), None).publications[0].summary is None
    )


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        (b"<rss>", "invalid_xml"),
        (b"<html/>", "unsupported_feed"),
        (b'<!DOCTYPE rss [<!ENTITY ignored "text">]><rss/>', "xml_doctype"),
        (b" " * (1_048_576 + 1), "body_too_large"),
    ],
)
def test_invalid_feeds(body, reason):
    with pytest.raises(CollectorError, match=reason):
        FeedAdapter().parse(body, source(), None)


def test_invalid_dates_and_urls_are_isolated():
    body = (
        RSS.read_bytes()
        .replace(b"Mon, 16 Nov 2026 17:00:00 +0300", b"not a date", 1)
        .replace(
            b"https://news.sportspulse.invalid/articles/comet-copy",
            b"https://unapproved.invalid/articles/comet-copy",
        )
    )
    result = FeedAdapter().parse(body, source(), None)
    assert result.rejected == 2
    assert [row.provider_id for row in result.publications] == ["fixture-rss-002"]


@pytest.mark.parametrize(
    "address",
    ["127.0.0.1", "10.0.0.1", "169.254.169.254", "::1", "::ffff:127.0.0.1", "ff02::1"],
)
def test_dns_denies_private_and_non_public_answers(address, monkeypatch):
    monkeypatch.setattr(
        transport.socket,
        "getaddrinfo",
        lambda *args, **kwargs: [
            (None, None, None, None, (ip, 443)) for ip in ("1.1.1.1", address)
        ],
    )
    monkeypatch.setattr(transport, "_PinnedConnection", unexpected)
    with pytest.raises(CollectorError, match="non_public_address"):
        transport.fetch(source(), source().endpoint, {})


def test_dns_timeout_cannot_start_a_late_connection(monkeypatch):
    resume = Event()
    finished = Event()

    def delayed_dns(host):
        resume.wait(2)
        return "1.1.1.1"

    monkeypatch.setattr(transport, "_public_address", delayed_dns)
    original = transport._exchange
    calls = []

    def exchange(*args):
        try:
            return original(*args)
        finally:
            finished.set()

    monkeypatch.setattr(transport, "_exchange", exchange)
    monkeypatch.setattr(
        transport, "_PinnedConnection", lambda *args: calls.append(args)
    )
    try:
        with pytest.raises(CollectorError, match="request_timeout"):
            transport.fetch(source(timeout_seconds=0.05), source().endpoint, {})
    finally:
        resume.set()
    assert finished.wait(2)
    assert not calls


def test_redirect_response_does_not_trigger_another_connection(monkeypatch):
    attempts = []

    class Response:
        status = 302

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def getheader(self, name):
            return "https://127.0.0.1/metadata" if name == "location" else None

    class Connection:
        def __init__(self, host, address, timeout):
            attempts.append((host, address))

        def request(self, *args, **kwargs):
            pass

        def getresponse(self):
            return Response()

        def close(self):
            pass

        def stop_timer(self):
            pass

    monkeypatch.setattr(transport, "_PinnedConnection", Connection)
    monkeypatch.setattr(transport, "_public_address", lambda host: "1.1.1.1")
    assert transport.fetch(source(), source().endpoint, {}).status == 302
    assert attempts == [("news.sportspulse.invalid", "1.1.1.1")]


def test_postgres_migration_replay_cursors_and_independent_failures(
    disposable_database,
):
    engine, config = disposable_database
    command.upgrade(config, "0003")
    with engine.begin() as db:
        db.execute(
            NewsSource.__table__.insert().values(
                slug="previous", name="Existing", license_note="Fixture"
            )
        )
    try:
        command.upgrade(config, "head")
        command.check(config)
        first = collect_fixture(engine, RSS, app_env="test")
        replay = collect_fixture(engine, RSS, app_env="test")
        assert (first.stored, first.duplicate, replay.stored, replay.duplicate) == (
            1,
            2,
            0,
            3,
        )
        assert collect_fixture(engine, ATOM, app_env="test").stored == 1
        with engine.connect() as db:
            stored = (
                db.execute(
                    select(NewsPublication.__table__).order_by(NewsPublication.id)
                )
                .mappings()
                .all()
            )
        assert stored[0]["origin"] == "fixture:news_feed_rss.xml"
        assert stored[0]["is_synthetic"] is True
        assert stored[0]["permission_ref"] == "sportspulse-fixture"
        assert stored[1]["timestamp_kind"] == "updated"

        current = NOW
        calls = []
        responses = {
            "broken": FeedResponse(302, {"location": "https://127.0.0.1/"}),
            "limited": FeedResponse(429, {"retry-after": "40"}),
            "test-source": FeedResponse(
                200, {"etag": ETAG, "last-modified": MODIFIED}, RSS.read_bytes()
            ),
        }

        def request(config, url, headers):
            calls.append((config.slug, url, headers))
            return responses[config.slug]

        def poll(*sources, **options):
            return collect_sources(
                engine,
                sources,
                allow_network=True,
                clock=lambda: current,
                request=request,
                **options,
            )

        broken, limited, good = source(slug="broken"), source(slug="limited"), source()
        results = poll(broken, limited, good)
        assert [result.outcome for result in results] == [
            "failed",
            "failed",
            "collected",
        ]
        assert [result.reason for result in results[:2]] == [
            "redirect_blocked",
            "http_429",
        ]
        assert results[2].stored == 1
        assert all(
            result.outcome == "deferred" for result in poll(broken, limited, good)
        )
        assert len(calls) == 3

        responses[good.slug] = FeedResponse(304, {})
        current += timedelta(seconds=10)
        results = poll(broken, limited, good)
        assert [result.outcome for result in results] == [
            "circuit_open",
            "deferred",
            "not_modified",
        ]
        assert calls[-1][2] == {
            "Accept": FeedAdapter.accept,
            "If-None-Match": ETAG,
            "If-Modified-Since": MODIFIED,
        }
        current += timedelta(seconds=30)
        assert poll(limited)[0].outcome == "circuit_open"

        class CursorAdapter(FeedAdapter):
            key = "test-api-v1"

            def parse(self, body, config, cursor):
                page = super().parse(body, config, cursor)
                return replace(page, cursor="page-two")

            def request_url(self, config, cursor):
                return (
                    config.endpoint + "?cursor=" + cursor if cursor else config.endpoint
                )

        responses[good.slug] = FeedResponse(200, {"etag": ETAG}, ATOM.read_bytes())
        assert poll(good, adapter=CursorAdapter())[0].stored == 1
        assert calls[-1][2] == {"Accept": CursorAdapter.accept}
        current += timedelta(seconds=10)
        bad_date = ATOM.read_bytes().replace(b"2026-11-17T20:00:00+03:00", b"broken")
        responses[good.slug] = FeedResponse(200, {"etag": '"uncommitted"'}, bad_date)
        assert poll(good, adapter=CursorAdapter())[0].outcome == "partial"
        assert calls[-1][1].endswith("?cursor=page-two")
        with engine.connect() as db:
            assert db.scalar(select(func.count()).select_from(NewsPublication)) == 4
            state = db.execute(
                select(NewsCollectorState.cursor, NewsCollectorState.etag)
                .join(NewsSource)
                .where(NewsSource.slug == good.slug)
            ).one()
            assert state == ("page-two", None)
            assert db.scalars(
                select(NewsPublication.summary).where(
                    NewsPublication.is_synthetic.is_(False)
                )
            ).all() == [None, None]
        command.downgrade(config, "0003")
        assert "news_publications" not in inspect(engine).get_table_names()
        with engine.connect() as db:
            assert (
                db.scalar(select(NewsSource.name).where(NewsSource.slug == "previous"))
                == "Existing"
            )
    finally:
        command.downgrade(config, "base")
