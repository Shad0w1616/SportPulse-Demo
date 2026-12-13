"""Minimal current-player observations from the public KHL mobile JSON service."""

import json
from datetime import UTC, datetime
from importlib.resources import files
from time import sleep
from urllib.robotparser import RobotFileParser

from app.news.collector import _retry_after
from app.news.source import CollectorError, SourceConfig
from app.news.transport import fetch
from app.roster_transfers import reconcile_transfers, verified_transfers
from app.rosters import RosterFile

AGENT = "SportsPulse/0.1"
HOST = "khl.api.webcaster.pro"
BASE = "https://" + HOST
ROBOTS = BASE + "/robots.txt"
TEAMS = BASE + "/api/khl_mobile/teams_v2.json"
PLAYERS = BASE + "/api/khl_mobile/players_v2_light.json"


class RosterFetchError(CollectorError):
    def __init__(self, code, response, now):
        super().__init__(code)
        self.retry_at = _retry_after(response.headers.get("retry-after"), now)


def team_ids():
    return json.loads(
        files("app")
        .joinpath("data/khl-roster-sources.json")
        .read_text(encoding="utf-8")
    )["team_ids"]


def source_config(url):
    return SourceConfig(
        slug="khl-mobile-rosters",
        name="KHL mobile roster names",
        approval="LOCAL_ONLY",
        permission_ref="owner-member-rosters-2026-11-19",
        enabled=True,
        allow_fetch=True,
        allow_store=True,
        endpoint=url.split("?", 1)[0],
        allowed_hosts={HOST},
        interval_seconds=86400,
        timeout_seconds=25,
    )


def _get(url, *, request, clock, pause):
    for attempt in range(3):
        try:
            response = request(
                source_config(url),
                url,
                {"User-Agent": AGENT, "Accept": "application/json, text/plain"},
                allow_local=True,
            )
        except CollectorError as error:
            if (
                str(error) not in {"request_timeout", "transport_failure"}
                or attempt == 2
            ):
                raise
            pause(2 ** (attempt + 1))
            continue
        if response.status == 200:
            return response
        code = "robots_http_" if url == ROBOTS else "roster_api_http_"
        error = RosterFetchError(code + str(response.status), response, clock())
        if response.status not in {429, 500, 502, 503, 504} or attempt == 2:
            raise error
        delay = max(2 ** (attempt + 1), (error.retry_at - clock()).total_seconds())
        if delay > 60:
            raise error
        pause(delay)
    raise CollectorError("roster_api_unavailable")


def parse_mobile(teams, players, *, mapping, observed_on):
    """Reject partial/ambiguous responses before a single DB row is changed."""
    if not isinstance(teams, list) or not isinstance(players, list):
        raise CollectorError("roster_api_invalid_shape")
    by_khl = {khl_id: slug for slug, khl_id in mapping.items()}
    if len(by_khl) != len(mapping) or not mapping:
        raise CollectorError("roster_team_mapping_invalid")
    mobile = {}
    seen_teams = set()
    try:
        for item in teams:
            row = item["team"]
            khl_id, mobile_id = row["khl_id"], row["id"]
            if (
                type(khl_id) is not int
                or type(mobile_id) is not int
                or khl_id <= 0
                or mobile_id <= 0
            ):
                raise CollectorError("roster_invalid_team_id")
            if khl_id in by_khl:
                if khl_id in seen_teams or mobile_id in mobile:
                    raise CollectorError("roster_duplicate_team")
                seen_teams.add(khl_id)
                mobile[mobile_id] = khl_id
        if seen_teams != set(by_khl):
            raise CollectorError("roster_missing_teams")
        grouped = {slug: [] for slug in mapping}
        seen_players = set()
        for row in players:
            team = row.get("team")
            if team is None:
                continue  # Free agents are not a club roster.
            if team["id"] not in mobile or mobile[team["id"]] != team["khl_id"]:
                raise CollectorError("roster_unknown_team")
            player_id = row["khl_id"]
            if (
                type(player_id) is not int
                or player_id <= 0
                or player_id in seen_players
            ):
                raise CollectorError("roster_duplicate_or_invalid_player")
            seen_players.add(player_id)
            parts = row["name"].split()
            if len(parts) not in {2, 3} or any(
                not (c.isalpha() or c in " -'’.") for c in row["name"]
            ):
                raise CollectorError("roster_invalid_player_name")
            # Provider uses Lastname Firstname [patronymic initial]. Keep the
            # existing first/last display convention; stable KHL IDs disambiguate.
            name = parts[1] + " " + parts[0]
            grouped[by_khl[team["khl_id"]]].append(
                {"name": name, "external_id": str(player_id)}
            )
        if any(not 10 <= len(roster) <= 100 for roster in grouped.values()):
            raise CollectorError("roster_incomplete_team")
    except (KeyError, TypeError, AttributeError, ValueError):
        raise CollectorError("roster_api_invalid_shape") from None
    payload = {
        "clubs": [
            {
                "slug": slug,
                "roster_observation": {
                    "observed_on": observed_on.isoformat(),
                    "source_url": PLAYERS + "?locale=ru",
                    "players": roster,
                },
            }
            for slug, roster in grouped.items()
        ]
    }
    return RosterFile.model_validate(payload).model_dump_json().encode()


def collect_mobile(
    *,
    request=fetch,
    clock=lambda: datetime.now(UTC),
    pause=sleep,
    mapping=None,
    transfers=None,
):
    robots = _get(ROBOTS, request=request, clock=clock, pause=pause)
    rules = RobotFileParser()
    rules.parse(robots.body.decode("utf-8", errors="strict").splitlines())
    urls = [TEAMS + "?locale=ru", PLAYERS + "?locale=ru"]
    if any(not rules.can_fetch(AGENT, url) for url in urls):
        raise CollectorError("robots_disallowed")
    delay = max(1, rules.crawl_delay(AGENT) or 0)
    rate = rules.request_rate(AGENT)
    if rate:
        delay = max(delay, rate.seconds / rate.requests)
    if delay > 60:
        raise CollectorError("robots_rate_requires_manual_schedule")
    responses = []
    for url in urls:
        pause(delay)
        response = _get(url, request=request, clock=clock, pause=pause)
        try:
            responses.append(json.loads(response.body))
        except (ValueError, UnicodeError):
            raise CollectorError("roster_api_invalid_json") from None
    observed_on = clock().date()
    selected_mapping = mapping if mapping is not None else team_ids()
    # Validate raw provider data as well: reconciliation cannot conceal a
    # malformed or incomplete response from the upstream service.
    parse_mobile(*responses, mapping=selected_mapping, observed_on=observed_on)
    reviewed = (
        transfers
        if transfers is not None
        else (verified_transfers() if mapping is None else [])
    )
    players, applied = reconcile_transfers(
        responses[0], responses[1], observed_on=observed_on, transfers=reviewed
    )
    result = json.loads(
        parse_mobile(
            responses[0],
            players,
            mapping=selected_mapping,
            observed_on=observed_on,
        )
    )
    result["reconciliation"] = {
        "provider_discrepancies": len(applied),
        "transfers": applied,
    }
    return json.dumps(result, ensure_ascii=False).encode()
