import argparse
import json
from datetime import date
from importlib.resources import files
from typing import Annotated, Literal, Self

from pydantic import Field, HttpUrl, StringConstraints, model_validator
from sqlalchemy import Connection, create_engine, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError

from app.catalog_import.schema import Label, Stamp, StrictModel, Token, digest
from app.catalog_import.service import catalog_transaction
from app.core.config import Settings
from app.models import (
    CatalogImportPermission,
    Country,
    ExternalIdentity,
    ImportSnapshot,
    League,
    LeagueParticipation,
    Season,
    Sport,
    Team,
    TeamAlias,
)
from app.seed_demo import insert_record

CountryCode = Annotated[str, StringConstraints(pattern=r"^[A-Z]{2}$")]
NAMESPACE = "curated.team"


class Named(StrictModel):
    slug: Token
    name: Label


class NamedInCountry(Named):
    country: CountryCode


class TeamReference(NamedInCountry):
    aliases: Annotated[list[Label], Field(min_length=1)]


class SeasonReference(StrictModel):
    slug: Token
    starts_on: date
    ends_on: date


class ReferenceSnapshot(StrictModel):
    schema_version: Annotated[int, Field(ge=1, le=1)]
    input_origin: Literal["curated_reference"]
    source_id: Token
    permission_ref: Token
    dataset_key: Token
    snapshot_key: Token
    observed_at: Stamp
    evidence: Annotated[dict[Token, HttpUrl], Field(min_length=1)]
    sport: Named
    countries: dict[CountryCode, Label]
    league: NamedInCountry
    season: SeasonReference
    clubs: Annotated[list[TeamReference], Field(min_length=1)]
    national_team: TeamReference

    @model_validator(mode="after")
    def validate_references(self) -> Self:
        teams = [*self.clubs, self.national_team]
        if len({team.slug for team in teams}) != len(teams):
            raise ValueError("Club and national team slugs must be unique")
        if {
            self.league.country,
            *(team.country for team in teams),
        } - self.countries.keys():
            raise ValueError(
                "Every club, league and national team must have a known country"
            )
        if self.season.starts_on >= self.season.ends_on:
            raise ValueError("The season end must follow the start")
        return self


def load_reference() -> ReferenceSnapshot:
    data = files("app").joinpath("data", "khl-2026-27.json").read_bytes()
    return ReferenceSnapshot.model_validate_json(data)


def _team_id(
    db: Connection,
    snapshot: ReferenceSnapshot,
    team: TeamReference,
    kind: str,
    sport_id: int,
    country_id: int,
    snapshot_id: int,
) -> int:
    aliases = [name.lower() for name in [team.name, *team.aliases]]
    candidates = (
        db.execute(
            select(Team.slug)
            .where(
                Team.sport_id == sport_id,
                Team.kind == kind,
                Team.slug != team.slug,
                func.lower(Team.name).in_(aliases),
            )
            .order_by(Team.slug)
        )
        .scalars()
        .all()
    )
    if candidates:
        raise ValueError(
            f"Review potential duplicate {team.slug}: {', '.join(candidates)}"
        )
    team_id = insert_record(
        db,
        Team,
        ("sport_id", "slug"),
        slug=team.slug,
        name=team.name,
        sport_id=sport_id,
        country_id=country_id,
        kind=kind,
    )
    key = {
        "source_id": snapshot.source_id,
        "namespace": NAMESPACE,
        "entity_kind": "team",
        "external_id": f"{snapshot.sport.slug}:{team.slug}",
    }
    existing = (
        db.execute(select(ExternalIdentity.__table__).filter_by(**key))
        .mappings()
        .one_or_none()
    )
    if existing is None:
        insert_record(
            db,
            ExternalIdentity,
            tuple(key),
            **key,
            team_id=team_id,
            snapshot_id=snapshot_id,
            record_id=team.slug,
        )
    elif existing["team_id"] != team_id:
        raise ValueError(f"External identity conflict for {team.slug}")
    db.execute(
        insert(TeamAlias)
        .values([{"team_id": team_id, "alias": alias} for alias in team.aliases])
        .on_conflict_do_nothing()
    )
    return team_id


def _load(db: Connection, snapshot: ReferenceSnapshot) -> dict:
    permission = {
        "source_id": snapshot.source_id,
        "permission_ref": snapshot.permission_ref,
    }
    insert_record(
        db,
        CatalogImportPermission,
        tuple(permission),
        **permission,
        input_origin=snapshot.input_origin,
        is_active=True,
        namespaces={NAMESPACE: ["team"]},
    )
    manifest = snapshot.model_dump(mode="json")
    snapshot_id = insert_record(
        db,
        ImportSnapshot,
        ("source_id", "dataset_key", "snapshot_key"),
        **permission,
        dataset_key=snapshot.dataset_key,
        snapshot_key=snapshot.snapshot_key,
        manifest=manifest,
        digest=digest(manifest),
        observed_at=snapshot.observed_at,
        retrieved_at=snapshot.observed_at,
    )
    sport_id = insert_record(db, Sport, ("slug",), **snapshot.sport.model_dump())
    countries = {
        code: insert_record(db, Country, ("code",), code=code, name=name)
        for code, name in snapshot.countries.items()
    }
    league_id = insert_record(
        db,
        League,
        ("sport_id", "slug"),
        slug=snapshot.league.slug,
        name=snapshot.league.name,
        country_id=countries[snapshot.league.country],
        sport_id=sport_id,
    )
    season_id = insert_record(
        db,
        Season,
        ("league_id", "slug"),
        league_id=league_id,
        sport_id=sport_id,
        **snapshot.season.model_dump(),
    )
    club_ids = set()
    for club in snapshot.clubs:
        team_id = _team_id(
            db, snapshot, club, "club", sport_id, countries[club.country], snapshot_id
        )
        club_ids.add(team_id)
        insert_record(
            db,
            LeagueParticipation,
            ("season_id", "team_id"),
            season_id=season_id,
            team_id=team_id,
            sport_id=sport_id,
        )
    national_team = snapshot.national_team
    national_id = _team_id(
        db,
        snapshot,
        national_team,
        "national",
        sport_id,
        countries[national_team.country],
        snapshot_id,
    )
    actual_ids = set(
        db.scalars(
            select(LeagueParticipation.team_id).where(
                LeagueParticipation.season_id == season_id
            )
        )
    )
    if actual_ids != club_ids:
        raise ValueError(
            "The season already has participants outside the reference snapshot"
        )
    return {
        "snapshot_id": snapshot_id,
        "season_id": season_id,
        "club_count": len(club_ids),
        "national_team_id": national_id,
        "observed_at": manifest["observed_at"],
    }


def seed_reference(settings: Settings) -> dict:
    if settings.app_env not in {"demo", "test", "staging", "production"}:
        raise ValueError("Reference seeding requires a local demo or test environment")
    snapshot = load_reference()
    engine = create_engine(
        settings.database_url, connect_args={"connect_timeout": 3}, hide_parameters=True
    )
    try:
        with catalog_transaction(engine, catalog_write=True) as db:
            return _load(db, snapshot)
    finally:
        engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Load the bundled SP-09 reference catalog into a local database"
    )
    parser.parse_args()
    try:
        report = seed_reference(Settings())
    except ValueError as error:
        parser.exit(2, f"{error}\n")
    except SQLAlchemyError:
        parser.exit(
            2, "Check the local PostgreSQL connection and run alembic upgrade head.\n"
        )
    print(json.dumps(report, ensure_ascii=False))


if __name__ == "__main__":
    main()
