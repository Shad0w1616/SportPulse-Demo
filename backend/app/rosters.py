"""Minimal local roster observations, not biographies or inferred contracts."""

import hashlib
import json
import re
import unicodedata
from collections import Counter
from datetime import UTC, date, datetime

from pydantic import BaseModel, Field, field_validator
from sqlalchemy import func, insert, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.catalog_import.service import catalog_transaction
from app.models import Person, PersonAlias, RosterEntry, RosterSnapshot, Sport, Team

SOURCE_KEY = "local-roster-observations"


def name_key(name):
    return " ".join(
        unicodedata.normalize("NFKC", name).casefold().replace("ё", "е").split()
    )


class Player(BaseModel):
    name: str = Field(min_length=3, max_length=200)
    external_id: str | None = Field(default=None, max_length=100)

    @field_validator("name")
    @classmethod
    def professional_name(cls, value):
        value = " ".join(value.split())
        if len(value.split()) < 2 or any(ord(char) < 32 for char in value):
            raise ValueError("Expected a professional first and last name")
        return value


class Observation(BaseModel):
    observed_on: date
    source_url: str = Field(min_length=1, max_length=2000)
    players: list[Player] = Field(min_length=1, max_length=200)


class ClubRoster(BaseModel):
    slug: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,99}$")
    roster_observation: Observation | None = None


class RosterFile(BaseModel):
    clubs: list[ClubRoster] = Field(min_length=1, max_length=200)

    @field_validator("clubs")
    @classmethod
    def unique_clubs(cls, clubs):
        if len({club.slug for club in clubs}) != len(clubs):
            raise ValueError("Duplicate club in roster file")
        return clubs


def roster_periods(db):
    """Latest same-day observation wins; do not invent employment dates."""
    snapshots = RosterSnapshot.__table__
    ranked = select(
        snapshots,
        func.row_number()
        .over(
            partition_by=(snapshots.c.team_id, snapshots.c.observed_on),
            order_by=snapshots.c.id.desc(),
        )
        .label("rank"),
    ).subquery()
    return (
        select(
            ranked.c.id,
            ranked.c.team_id,
            ranked.c.observed_on,
            func.lead(ranked.c.observed_on)
            .over(partition_by=ranked.c.team_id, order_by=ranked.c.observed_on)
            .label("ends_on"),
        )
        .where(ranked.c.rank == 1)
        .subquery("roster_periods")
    )


def current_roster(db, team_id, day, limit, offset):
    latest = db.scalar(
        select(RosterSnapshot.id)
        .where(RosterSnapshot.team_id == team_id, RosterSnapshot.observed_on <= day)
        .order_by(RosterSnapshot.observed_on.desc(), RosterSnapshot.id.desc())
        .limit(1)
    )
    if latest is None:
        return None
    rows = db.execute(
        select(Person.id, Person.slug, Person.name, RosterSnapshot.observed_on)
        .join(RosterEntry, RosterEntry.person_id == Person.id)
        .join(RosterSnapshot, RosterSnapshot.id == RosterEntry.snapshot_id)
        .where(RosterSnapshot.id == latest)
        .order_by(Person.name, Person.id)
        .limit(limit)
        .offset(offset)
    ).all()
    return [
        {
            "id": row.id,
            "role": "player",
            "starts_on": None,
            "ends_on": None,
            "season_id": None,
            "observed_on": row.observed_on,
            "is_observation": True,
            "person": {"id": row.id, "slug": row.slug, "name": row.name},
        }
        for row in rows
    ]


def dashboard_rosters(engine, baseline=None):
    """Read current DB observations; the mounted file is only a legacy fallback."""
    with engine.connect() as db:
        snapshots = (
            db.execute(
                select(RosterSnapshot.__table__, Team.slug)
                .join(Team, Team.id == RosterSnapshot.team_id)
                .order_by(
                    RosterSnapshot.team_id,
                    RosterSnapshot.observed_on.desc(),
                    RosterSnapshot.id.desc(),
                )
                .distinct(RosterSnapshot.team_id)
            )
            .mappings()
            .all()
        )
        if not snapshots:
            return baseline
        ids = [row["id"] for row in snapshots]
        players = (
            db.execute(
                select(
                    RosterEntry.snapshot_id,
                    RosterEntry.external_id,
                    RosterEntry.person_id,
                    Person.name,
                )
                .join(Person, Person.id == RosterEntry.person_id)
                .where(RosterEntry.snapshot_id.in_(ids))
                .order_by(Person.name, Person.id)
            )
            .mappings()
            .all()
        )
    grouped = {snapshot_id: [] for snapshot_id in ids}
    for player in players:
        grouped[player["snapshot_id"]].append(
            {
                "name": player["name"],
                "external_id": player["external_id"],
                "person_id": player["person_id"],
            }
        )
    retained = {row["slug"]: row for row in (baseline or {}).get("clubs", [])}
    from app.roster_source import team_ids
    from app.roster_transfers import roster_evidence, verified_transfers

    mapping, transfers = team_ids(), verified_transfers()
    for row in snapshots:
        retained[row["slug"]] = {
            **retained.get(row["slug"], {}),
            "slug": row["slug"],
            "roster_observation": {
                "observed_on": row["observed_on"].isoformat(),
                "source_url": row["source_url"],
                "players": grouped[row["id"]],
                "transfer_evidence": roster_evidence(
                    row["slug"],
                    grouped[row["id"]],
                    row["observed_on"],
                    mapping=mapping,
                    transfers=transfers,
                ),
            },
        }
    return {
        **(baseline or {}),
        "observed_on": min(row["observed_on"] for row in snapshots).isoformat(),
        "clubs": list(retained.values()),
    }


def import_rosters(engine, payload, *, app_env, sport="hockey", source_key=SOURCE_KEY):
    if app_env not in {"staging", "production", "demo", "test"}:
        raise ValueError("Roster import is restricted to local/demo/test")
    if len(payload) > 2_000_000:
        raise ValueError("Roster file exceeds size limit")
    parsed = RosterFile.model_validate_json(payload)
    observations = [
        club for club in parsed.clubs if club.roster_observation is not None
    ]
    counts = Counter(
        name_key(player.name)
        for club in observations
        for player in club.roster_observation.players
    )
    result = {"snapshots": 0, "created_people": 0, "players": 0, "changed": False}
    with catalog_transaction(engine, catalog_write=True) as db:
        sport_id = db.scalar(
            select(Sport.id).where(Sport.slug == sport, Sport.is_active.is_(True))
        )
        if sport_id is None:
            raise ValueError("Unknown/inactive sport")
        for club in observations:
            observation = club.roster_observation
            if observation.observed_on > datetime.now(UTC).date():
                raise ValueError("Future roster observation")
            team_id = db.scalar(
                select(Team.id).where(Team.slug == club.slug, Team.sport_id == sport_id)
            )
            if team_id is None:
                raise ValueError("Roster team must already exist in the catalog")
            keys = [name_key(player.name) for player in observation.players]
            duplicate_names = {key for key in keys if keys.count(key) > 1}
            if any(
                not player.external_id
                for player in observation.players
                if name_key(player.name) in duplicate_names
            ) or len(
                {
                    player.external_id
                    for player in observation.players
                    if name_key(player.name) in duplicate_names
                }
            ) != sum(key in duplicate_names for key in keys):
                raise ValueError(
                    "Ambiguous duplicate names within a team; external IDs required"
                )
            canonical = sorted(
                (name_key(player.name), player.external_id or "")
                for player in observation.players
            )
            checksum = hashlib.sha256(
                json.dumps(canonical, ensure_ascii=False).encode()
            ).hexdigest()
            prior = db.scalar(
                select(RosterSnapshot.id).where(
                    RosterSnapshot.team_id == team_id,
                    RosterSnapshot.source_key == source_key,
                    RosterSnapshot.observed_on == observation.observed_on,
                    RosterSnapshot.checksum == checksum,
                )
            )
            result["players"] += len(keys)
            if prior is not None:
                continue
            snapshot_id = db.scalar(
                insert(RosterSnapshot)
                .values(
                    team_id=team_id,
                    source_key=source_key,
                    source_url=observation.source_url,
                    observed_on=observation.observed_on,
                    checksum=checksum,
                )
                .returning(RosterSnapshot.id)
            )
            for player in observation.players:
                key = name_key(player.name)
                candidates = []
                if player.external_id:
                    candidates = db.scalars(
                        select(RosterEntry.person_id)
                        .join(RosterSnapshot)
                        .where(
                            RosterSnapshot.source_key == source_key,
                            RosterEntry.external_id == player.external_id,
                        )
                        .distinct()
                    ).all()
                if not candidates:
                    candidates = db.scalars(
                        select(RosterEntry.person_id)
                        .join(RosterSnapshot)
                        .where(
                            RosterSnapshot.source_key == source_key,
                            RosterSnapshot.team_id == team_id,
                            RosterEntry.name_key == key,
                            RosterEntry.external_id.is_(None)
                            if player.external_id
                            else True,
                        )
                        .distinct()
                    ).all()
                if not candidates and counts[key] == 1:
                    candidates = db.scalars(
                        select(RosterEntry.person_id)
                        .join(RosterSnapshot)
                        .where(
                            RosterSnapshot.source_key == source_key,
                            RosterEntry.name_key == key,
                            RosterEntry.external_id.is_(None)
                            if player.external_id
                            else True,
                        )
                        .distinct()
                    ).all()
                if not candidates:
                    candidates = db.scalars(
                        select(RosterEntry.person_id)
                        .join(RosterSnapshot)
                        .join(
                            PersonAlias, PersonAlias.person_id == RosterEntry.person_id
                        )
                        .where(
                            RosterSnapshot.source_key == source_key,
                            func.replace(func.lower(PersonAlias.alias), "ё", "е")
                            == key,
                            RosterSnapshot.team_id == team_id
                            if counts[key] > 1
                            else True,
                            RosterEntry.external_id.is_(None)
                            if player.external_id
                            else True,
                        )
                        .distinct()
                    ).all()
                if len(candidates) > 1:
                    raise ValueError(
                        "Ambiguous player identity requires explicit resolution"
                    )
                if candidates:
                    person_id = candidates[0]
                    latest_day = db.scalar(
                        select(func.max(RosterSnapshot.observed_on))
                        .join(RosterEntry, RosterEntry.snapshot_id == RosterSnapshot.id)
                        .where(RosterEntry.person_id == person_id)
                    )
                    if latest_day is None or latest_day <= observation.observed_on:
                        db.execute(
                            update(Person)
                            .where(Person.id == person_id, Person.local_only.is_(True))
                            .values(name=player.name)
                        )
                else:
                    identity = (
                        f"external:{player.external_id}"
                        if player.external_id
                        else f"name:{team_id}:{key}"
                    )
                    slug = (
                        "local-person-"
                        + hashlib.sha256(
                            f"{source_key}:{identity}".encode()
                        ).hexdigest()[:32]
                    )
                    person_id = db.scalar(
                        insert(Person)
                        .values(slug=slug, name=player.name, local_only=True)
                        .returning(Person.id)
                    )
                    result["created_people"] += 1
                db.execute(
                    insert(RosterEntry).values(
                        snapshot_id=snapshot_id,
                        person_id=person_id,
                        name_key=key,
                        external_id=player.external_id,
                    )
                )
                aliases = {player.name, " ".join(reversed(player.name.split()))}
                parts = player.name.split()
                if len(parts) == 2 or (
                    len(parts) == 3 and re.fullmatch(r"[^\W\d_]{1,3}\.", parts[1])
                ):
                    aliases.update(
                        {
                            parts[-1],
                            f"{parts[0]} {parts[-1]}",
                            f"{parts[-1]} {parts[0]}",
                        }
                    )
                for alias in aliases:
                    db.execute(
                        pg_insert(PersonAlias)
                        .values(person_id=person_id, alias=alias)
                        .on_conflict_do_nothing()
                    )
            result["snapshots"] += 1
        result["changed"] = bool(result["snapshots"])
    return result
