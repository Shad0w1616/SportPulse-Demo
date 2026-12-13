from collections.abc import Iterator
from datetime import UTC, date, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request
from sqlalchemy import Select, or_, select
from sqlalchemy.orm import Session

from app.catalog_schemas import (
    CareerMembershipRead,
    CatalogRecord,
    CountryRead,
    LeagueRead,
    MembershipRead,
    Page,
    PersonRead,
    SeasonRead,
    TeamMemberRead,
    TeamRead,
)
from app.models import (
    Base,
    Country,
    League,
    LeagueParticipation,
    Person,
    Season,
    Sport,
    Team,
    TeamMembership,
)
from app.news.access import NewsAudience
from app.rosters import current_roster

router = APIRouter(
    prefix="/api/v1", tags=["catalog"], responses={404: {"description": "Not found"}}
)
PathId = Annotated[int, Path(gt=0, le=2_147_483_647)]
QueryId = Annotated[int, Query(gt=0, le=2_147_483_647)]


def catalog_session(request: Request) -> Iterator[Session]:
    from app.access import member

    with Session(request.app.state.engine) as session:
        session.info["local_catalog"] = (
            request.app.state.news_audience is NewsAudience.MEMBER or member(request)
        )
        yield session


Database = Annotated[Session, Depends(catalog_session)]


class Pagination:
    def __init__(
        self,
        limit: Annotated[int, Query(ge=1, le=100)] = 20,
        offset: Annotated[int, Query(ge=0, le=2_147_483_647)] = 0,
    ):
        self.limit = limit
        self.offset = offset

    def apply(self, statement: Select) -> Select:
        return statement.limit(self.limit).offset(self.offset)

    def page[T](self, items: list[T]) -> Page[T]:
        return Page(items=items, limit=self.limit, offset=self.offset)


Paging = Annotated[Pagination, Depends()]


def require[T: Base](db: Session, model: type[T], record_id: int) -> T:
    record = db.get(model, record_id)
    if record is None or (
        model is Person and record.local_only and not db.info.get("local_catalog")
    ):
        raise HTTPException(404, f"{model.__name__} not found")
    return record


def require_active_sport(db: Session, sport_id: int) -> None:
    if not require(db, Sport, sport_id).is_active:
        raise HTTPException(404, "Sport not found")


@router.get("/sports")
def sports(db: Database, paging: Paging) -> Page[CatalogRecord]:
    statement = select(Sport).where(Sport.is_active.is_(True)).order_by(Sport.id)
    return paging.page(
        [
            CatalogRecord.model_validate(row)
            for row in db.scalars(paging.apply(statement))
        ]
    )


@router.get("/sports/{sport_id}/countries")
def countries(sport_id: PathId, db: Database, paging: Paging) -> Page[CountryRead]:
    require_active_sport(db, sport_id)
    hosts_league = (
        select(League.id)
        .where(League.country_id == Country.id, League.sport_id == sport_id)
        .exists()
    )
    has_national_team = (
        select(Team.id)
        .where(
            Team.country_id == Country.id,
            Team.sport_id == sport_id,
            Team.kind == "national",
        )
        .exists()
    )
    statement = (
        select(Country).where(or_(hosts_league, has_national_team)).order_by(Country.id)
    )
    return paging.page(
        [CountryRead.model_validate(row) for row in db.scalars(paging.apply(statement))]
    )


@router.get("/countries/{country_id}/leagues")
def leagues(
    country_id: PathId, sport_id: QueryId, db: Database, paging: Paging
) -> Page[LeagueRead]:
    require(db, Country, country_id)
    require_active_sport(db, sport_id)
    statement = (
        select(League)
        .where(League.country_id == country_id, League.sport_id == sport_id)
        .order_by(League.id)
    )
    return paging.page(
        [LeagueRead.model_validate(row) for row in db.scalars(paging.apply(statement))]
    )


@router.get("/countries/{country_id}/national-teams")
def national_teams(
    country_id: PathId, sport_id: QueryId, db: Database, paging: Paging
) -> Page[TeamRead]:
    require(db, Country, country_id)
    require_active_sport(db, sport_id)
    statement = (
        select(Team)
        .where(
            Team.country_id == country_id,
            Team.sport_id == sport_id,
            Team.kind == "national",
        )
        .order_by(Team.id)
    )
    return paging.page(
        [TeamRead.model_validate(row) for row in db.scalars(paging.apply(statement))]
    )


@router.get("/leagues/{league_id}/seasons")
def seasons(league_id: PathId, db: Database, paging: Paging) -> Page[SeasonRead]:
    require(db, League, league_id)
    statement = select(Season).where(Season.league_id == league_id).order_by(Season.id)
    return paging.page(
        [SeasonRead.model_validate(row) for row in db.scalars(paging.apply(statement))]
    )


@router.get("/leagues/{league_id}/teams")
def league_teams(
    league_id: PathId, season_id: QueryId, db: Database, paging: Paging
) -> Page[TeamRead]:
    require(db, League, league_id)
    if require(db, Season, season_id).league_id != league_id:
        raise HTTPException(404, "Season not found in league")
    statement = (
        select(Team)
        .join(LeagueParticipation, LeagueParticipation.team_id == Team.id)
        .where(LeagueParticipation.season_id == season_id)
        .order_by(Team.id)
    )
    return paging.page(
        [TeamRead.model_validate(row) for row in db.scalars(paging.apply(statement))]
    )


@router.get("/teams/{team_id}/persons")
def team_persons(
    team_id: PathId, db: Database, paging: Paging, as_of: date | None = None
) -> Page[TeamMemberRead]:
    require(db, Team, team_id)
    day = as_of if as_of is not None else datetime.now(UTC).date()
    if db.info.get("local_catalog"):
        observed = current_roster(db, team_id, day, paging.limit, paging.offset)
        if observed is not None:
            return Page(items=observed, limit=paging.limit, offset=paging.offset)
    statement = (
        select(TeamMembership, Person)
        .join(Person, Person.id == TeamMembership.person_id)
        .where(
            TeamMembership.team_id == team_id,
            True if db.info.get("local_catalog") else Person.local_only.is_(False),
            TeamMembership.starts_on <= day,
            or_(TeamMembership.ends_on.is_(None), TeamMembership.ends_on > day),
        )
        .order_by(TeamMembership.id)
    )
    return paging.page(
        [
            TeamMemberRead(
                **MembershipRead.model_validate(row).model_dump(),
                person=CatalogRecord.model_validate(person),
            )
            for row, person in db.execute(paging.apply(statement))
        ]
    )


@router.get("/persons/{person_id}")
def person_detail(person_id: PathId, db: Database, paging: Paging) -> PersonRead:
    person = require(db, Person, person_id)
    statement = (
        select(TeamMembership, Team)
        .join(Team, Team.id == TeamMembership.team_id)
        .where(TeamMembership.person_id == person_id)
        .order_by(TeamMembership.starts_on, TeamMembership.id)
    )
    memberships = [
        CareerMembershipRead(
            **MembershipRead.model_validate(row).model_dump(),
            team=TeamRead.model_validate(team),
        )
        for row, team in db.execute(paging.apply(statement))
    ]
    return PersonRead(
        **CatalogRecord.model_validate(person).model_dump(),
        memberships=paging.page(memberships),
    )
