"""Reconcile lagging provider associations with reviewed, dated transfer evidence."""

import json
from datetime import date
from importlib.resources import files
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.news.source import CollectorError, source_url


class VerifiedTransfer(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    kind: Literal["player_transfer"]
    player_id: int = Field(strict=True, gt=0)
    from_team_id: int = Field(strict=True, gt=0)
    to_team_id: int = Field(strict=True, gt=0)
    effective_on: date
    source_url: str

    @model_validator(mode="after")
    def checked_evidence(self):
        if self.from_team_id == self.to_team_id:
            raise ValueError("Transfer requires different clubs")
        source_url(
            self.source_url, frozenset({"www.khl.ru", "spartak.ru", "www.metallurg.ru"})
        )
        return self


def verified_transfers():
    data = json.loads(
        files("app")
        .joinpath("data/verified-roster-transfers.json")
        .read_text(encoding="utf-8")
    )
    if data.get("schema_version") != 1:
        raise ValueError("Unknown transfer registry schema")
    return [VerifiedTransfer.model_validate(row) for row in data["transfers"]]


def reconcile_transfers(teams, players, *, observed_on, transfers):
    """Only exact IDs and reviewed source→destination moves; never guess a club."""
    active = sorted(
        (row for row in transfers if row.effective_on <= observed_on),
        key=lambda row: (row.effective_on, row.player_id),
    )
    if not active:
        return players, []
    clubs = {row["team"]["khl_id"]: row["team"] for row in teams}
    by_player = {}
    for row in players:
        player_id = row.get("khl_id")
        if player_id in by_player:
            raise CollectorError("roster_duplicate_or_invalid_player")
        by_player[player_id] = dict(row)
    applied = []
    # Validate each player's ordered transfer chain. A later transfer in the
    # registry supersedes an older one, and an unrelated third club is a conflict.
    chains = {}
    for transfer in active:
        chain = chains.setdefault(transfer.player_id, [])
        if chain and (
            transfer.effective_on == chain[-1].effective_on
            or transfer.from_team_id != chain[-1].to_team_id
        ):
            raise CollectorError("roster_transfer_chain_conflict")
        chain.append(transfer)
    for player_id, chain in chains.items():
        player = by_player.get(player_id)
        if player is None:
            raise CollectorError("roster_transfer_player_missing")
        actual = (player.get("team") or {}).get("khl_id")
        destination = chain[-1].to_team_id
        if destination not in clubs or any(t.from_team_id not in clubs for t in chain):
            raise CollectorError("roster_transfer_team_missing")
        if actual == destination:
            continue
        if actual not in {t.from_team_id for t in chain}:
            raise CollectorError("roster_transfer_provider_conflict")
        player["team"] = dict(clubs[destination])
        applied.append(
            {
                "player_id": player_id,
                "provider_team_id": actual,
                "confirmed_team_id": destination,
                "effective_on": chain[-1].effective_on.isoformat(),
                "source_url": chain[-1].source_url,
            }
        )
    return [by_player[row["khl_id"]] for row in players], applied


def roster_evidence(club_slug, players, observed_on, *, mapping, transfers=None):
    """Expose the evidence behind reconciled snapshots to authenticated viewers."""
    club_id = mapping.get(club_slug)
    ids = {str(player.get("external_id")) for player in players}
    return [
        row.model_dump(mode="json")
        for row in (transfers if transfers is not None else verified_transfers())
        if row.effective_on <= observed_on
        and row.to_team_id == club_id
        and str(row.player_id) in ids
    ]
