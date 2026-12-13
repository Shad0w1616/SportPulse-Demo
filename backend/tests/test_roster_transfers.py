import json
from datetime import date

import pytest
from pydantic import ValidationError
from test_roster_source import MAPPING, provider_data

from app.news.source import CollectorError
from app.roster_source import parse_mobile
from app.roster_transfers import VerifiedTransfer, reconcile_transfers, roster_evidence

DAY = date(2026, 11, 19)
SOURCE = "https://www.khl.ru/news/2026/11/18/fixture.html"


def transfer(player=100, old=1, new=2, day="2026-11-18"):
    return VerifiedTransfer(
        kind="player_transfer",
        player_id=player,
        from_team_id=old,
        to_team_id=new,
        effective_on=day,
        source_url=SOURCE,
    )


def test_confirmed_exchange_corrects_both_teams_and_preserves_ids():
    teams, players = provider_data()
    moves = [transfer(), transfer(200, 2, 1)]
    corrected, audit = reconcile_transfers(
        teams, players, observed_on=DAY, transfers=moves
    )
    roster = json.loads(
        parse_mobile(teams, corrected, mapping=MAPPING, observed_on=DAY)
    )
    grouped = {
        c["slug"]: {p["external_id"] for p in c["roster_observation"]["players"]}
        for c in roster["clubs"]
    }
    assert "100" in grouped["fixture-blue"] and "100" not in grouped["fixture-red"]
    assert "200" in grouped["fixture-red"] and "200" not in grouped["fixture-blue"]
    assert len(audit) == 2 and all(row["source_url"] == SOURCE for row in audit)
    assert players[0]["team"]["khl_id"] == 1  # Provider input is not mutated.


def test_daily_stale_provider_cannot_undo_verified_transfer():
    teams, players = provider_data()
    moves = [transfer(), transfer(200, 2, 1)]
    first, _ = reconcile_transfers(teams, players, observed_on=DAY, transfers=moves)
    next_day, audit = reconcile_transfers(
        teams, players, observed_on=date(2026, 11, 20), transfers=moves
    )
    assert first == next_day and len(audit) == 2
    caught_up, audit = reconcile_transfers(
        teams, first, observed_on=DAY, transfers=moves
    )
    assert caught_up == first and audit == []


def test_future_transfer_does_not_rewrite_historical_roster():
    teams, players = provider_data()
    result, audit = reconcile_transfers(
        teams, players, observed_on=date(2026, 11, 17), transfers=[transfer()]
    )
    assert result == players and audit == []


def test_unrelated_new_provider_club_requires_review_instead_of_rollback():
    teams, players = provider_data()
    teams.append({"team": {"id": 30, "khl_id": 3}})
    players[0]["team"] = {"id": 30, "khl_id": 3}
    with pytest.raises(CollectorError, match="roster_transfer_provider_conflict"):
        reconcile_transfers(teams, players, observed_on=DAY, transfers=[transfer()])


def test_latest_confirmed_transfer_supersedes_older_record():
    teams, players = provider_data()
    teams.append({"team": {"id": 30, "khl_id": 3}})
    result, audit = reconcile_transfers(
        teams,
        players,
        observed_on=DAY,
        transfers=[transfer(), transfer(100, 2, 3, "2026-11-19")],
    )
    assert result[0]["team"]["khl_id"] == 3
    assert audit[0]["confirmed_team_id"] == 3


def test_rights_only_deal_is_not_a_player_roster_transfer():
    with pytest.raises(ValidationError):
        VerifiedTransfer(
            kind="rights_transfer",
            player_id=100,
            from_team_id=1,
            to_team_id=2,
            effective_on=DAY,
            source_url=SOURCE,
        )


def test_evidence_is_specific_to_player_date_and_destination():
    moves = [transfer()]
    roster = [{"name": "Антон Вымышленов", "external_id": "100"}]
    evidence = roster_evidence(
        "fixture-blue", roster, DAY, mapping=MAPPING, transfers=moves
    )
    assert evidence[0]["source_url"] == SOURCE
    assert (
        roster_evidence("fixture-red", roster, DAY, mapping=MAPPING, transfers=moves)
        == []
    )
    assert (
        roster_evidence(
            "fixture-blue", roster, date(2026, 11, 17), mapping=MAPPING, transfers=moves
        )
        == []
    )
