import json
from datetime import UTC, datetime, timedelta

import pytest

from app.news.source import CollectorError
from app.news.transport import FeedResponse
from app.roster_source import (
    AGENT,
    PLAYERS,
    ROBOTS,
    TEAMS,
    RosterFetchError,
    collect_mobile,
    parse_mobile,
    team_ids,
)

NOW = datetime(2026, 11, 19, 12, tzinfo=UTC)
MAPPING = {"fixture-red": 1, "fixture-blue": 2}


def provider_data():
    teams = [{"team": {"id": 10 * key, "khl_id": key}} for key in (1, 2)]
    players = [
        {
            "khl_id": 100 * team + number,
            "name": f"Вымышлен{chr(1072 + number)} Антон",
            "team": {"id": 10 * team, "khl_id": team},
        }
        for team in (1, 2)
        for number in range(10)
    ]
    return teams, players


def test_complete_mobile_response_and_free_agents():
    teams, players = provider_data()
    players.append({"khl_id": 999, "name": "Вымышленов Борис", "team": None})
    result = json.loads(
        parse_mobile(teams, players, mapping=MAPPING, observed_on=NOW.date())
    )
    assert len(result["clubs"]) == 2
    red = result["clubs"][0]["roster_observation"]
    assert len(red["players"]) == 10
    assert red["players"][0] == {"name": "Антон Вымышлена", "external_id": "100"}
    assert red["observed_on"] == "2026-11-19"


@pytest.mark.parametrize(
    "change,reason",
    [
        ("missing_team", "roster_missing_teams"),
        ("empty_team", "roster_incomplete_team"),
        ("duplicate_player", "roster_duplicate_or_invalid_player"),
        ("unknown_team", "roster_unknown_team"),
        ("invalid_name", "roster_invalid_player_name"),
        ("duplicate_team", "roster_duplicate_team"),
    ],
)
def test_partial_or_corrupt_payload_is_rejected(change, reason):
    teams, players = provider_data()
    if change == "missing_team":
        teams.pop()
    elif change == "empty_team":
        players = players[:10]
    elif change == "duplicate_player":
        players.append(players[0])
    elif change == "unknown_team":
        players[0]["team"]["id"] = 999
    elif change == "invalid_name":
        players[0]["name"] = "Имя <script>"
    elif change == "duplicate_team":
        teams.append(teams[0])
    with pytest.raises(CollectorError, match=reason):
        parse_mobile(teams, players, mapping=MAPPING, observed_on=NOW.date())


def test_mobile_collector_uses_three_allowed_requests():
    calls, pauses = [], []
    teams, players = provider_data()

    def request(source, url, headers, **kwargs):
        calls.append(url)
        assert headers["User-Agent"] == AGENT
        assert source.timeout_seconds == 25
        assert kwargs["allow_local"] is True
        if url == ROBOTS:
            return FeedResponse(
                200, {}, b"User-agent: *\nAllow: /\n\nUser-agent: GPTBot\nDisallow: /\n"
            )
        return FeedResponse(
            200, {}, json.dumps(teams if url.startswith(TEAMS) else players).encode()
        )

    result = json.loads(
        collect_mobile(
            request=request, clock=lambda: NOW, pause=pauses.append, mapping=MAPPING
        )
    )
    assert len(result["clubs"]) == 2
    assert calls == [ROBOTS, TEAMS + "?locale=ru", PLAYERS + "?locale=ru"]
    assert pauses == [1, 1]


def test_denial_is_not_retried_or_bypassed():
    calls = []

    def request(*args, **kwargs):
        calls.append(args[1])
        return FeedResponse(403, {})

    with pytest.raises(RosterFetchError, match="robots_http_403"):
        collect_mobile(request=request, clock=lambda: NOW, pause=lambda _: None)
    assert calls == [ROBOTS]


def test_retry_after_is_respected_without_sending_more_requests():
    calls = []

    def request(*args, **kwargs):
        calls.append(args[1])
        return FeedResponse(429, {"retry-after": "86400"})

    with pytest.raises(RosterFetchError) as error:
        collect_mobile(request=request, clock=lambda: NOW, pause=lambda _: None)
    assert error.value.retry_at == NOW + timedelta(days=1)
    assert calls == [ROBOTS]


def test_transient_transport_error_is_retried_with_backoff():
    teams, players = provider_data()
    calls, pauses = [], []

    def request(source, url, headers, **kwargs):
        calls.append(url)
        if len(calls) == 1:
            raise CollectorError("request_timeout")
        if url == ROBOTS:
            return FeedResponse(200, {}, b"User-agent: *\nAllow: /\n")
        return FeedResponse(
            200, {}, json.dumps(teams if url.startswith(TEAMS) else players).encode()
        )

    assert collect_mobile(
        request=request, clock=lambda: NOW, pause=pauses.append, mapping=MAPPING
    )
    assert calls[:2] == [ROBOTS, ROBOTS]
    assert pauses[0] == 2


def test_source_mapping_covers_the_entire_reference_catalog():
    from importlib.resources import files

    catalog = json.loads(
        files("app").joinpath("data/khl-2026-27.json").read_text(encoding="utf-8")
    )
    mapping = team_ids()
    assert set(mapping) == {club["slug"] for club in catalog["clubs"]}
    assert len(set(mapping.values())) == len(mapping) == 22


@pytest.mark.parametrize(
    "hour,minute,expected_day", [(0, 59, 19), (1, 0, 20), (12, 0, 20)]
)
def test_next_daily_run_matches_moscow_calendar(hour, minute, expected_day):
    from app.roster_worker import next_daily_run

    now = datetime(2026, 11, 19, hour, minute, tzinfo=UTC)
    assert next_daily_run(now) == datetime(2026, 11, expected_day, 1, tzinfo=UTC)
