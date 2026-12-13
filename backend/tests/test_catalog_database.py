from datetime import date

import pytest
from alembic import command
from alembic.migration import MigrationContext
from sqlalchemy import insert, inspect, or_, select, update
from sqlalchemy.exc import IntegrityError

from app.models import (
    Base,
    Country,
    League,
    LeagueParticipation,
    Person,
    PersonAlias,
    Season,
    Sport,
    Team,
    TeamMembership,
)

START = date(2026, 9, 1)
TRANSFER = date(2027, 1, 1)
END = date(2027, 6, 1)


def test_migration_round_trip(disposable_database):
    engine, config = disposable_database
    try:
        command.upgrade(config, "head")
        command.upgrade(config, "head")
        assert set(inspect(engine).get_table_names()) == {
            *Base.metadata.tables,
            "alembic_version",
        }
        command.check(config)
    finally:
        command.downgrade(config, "base")
    assert set(inspect(engine).get_table_names()) <= {"alembic_version"}
    with engine.connect() as connection:
        assert MigrationContext.configure(connection).get_current_revision() is None


@pytest.fixture
def migrated_database(disposable_database):
    engine, config = disposable_database
    command.upgrade(config, "head")
    try:
        yield engine
    finally:
        command.downgrade(config, "base")


def add(connection, model, **values):
    return connection.scalar(insert(model).values(**values).returning(model.id))


@pytest.fixture
def catalog(migrated_database):
    with migrated_database.connect() as db, db.begin() as transaction:
        hockey = add(db, Sport, slug="hockey", name="Ice hockey")
        football = add(db, Sport, slug="football", name="Football")
        host = add(db, Country, code="RU", name="Russia")
        foreign = add(db, Country, code="BY", name="Belarus")
        league = add(
            db,
            League,
            sport_id=hockey,
            country_id=host,
            slug="demo",
            name="Demo league",
        )
        season = add(
            db,
            Season,
            league_id=league,
            sport_id=hockey,
            slug="2026-27",
            starts_on=START,
            ends_on=END,
        )
        club = add(
            db,
            Team,
            sport_id=hockey,
            country_id=foreign,
            slug="comets",
            name="Demo Comets",
            kind="club",
        )
        next_club = add(
            db,
            Team,
            sport_id=hockey,
            country_id=host,
            slug="lanterns",
            name="Demo Lanterns",
            kind="club",
        )
        national = add(
            db,
            Team,
            sport_id=hockey,
            country_id=foreign,
            slug="by-demo",
            name="Demo national team",
            kind="national",
        )
        other_sport = add(
            db,
            Team,
            sport_id=football,
            country_id=host,
            slug="comets",
            name="Demo Football Comets",
            kind="club",
        )
        for team in (club, next_club):
            db.execute(
                insert(LeagueParticipation).values(
                    season_id=season, team_id=team, sport_id=hockey
                )
            )
        person = add(db, Person, slug="demo-avery", name="Fictional Avery")
        db.execute(insert(PersonAlias).values(person_id=person, alias="F. Avery"))
        membership = {
            "person_id": person,
            "team_id": club,
            "season_id": season,
            "role": "player",
            "starts_on": START,
        }
        first = add(db, TeamMembership, **membership)
        add(
            db,
            TeamMembership,
            person_id=person,
            team_id=national,
            role="player",
            starts_on=START,
        )
        yield (
            db,
            {
                "hockey": hockey,
                "football": football,
                "league": league,
                "season": season,
                "club": club,
                "next_club": next_club,
                "national": national,
                "other_sport": other_sport,
                "host": host,
                "foreign": foreign,
                "person": person,
                "first": first,
                "membership": membership,
            },
        )
        transaction.rollback()


def test_league_accepts_foreign_club(catalog):
    db, ids = catalog
    rows = db.execute(
        select(League.country_id, Team.country_id)
        .select_from(LeagueParticipation)
        .join(Season)
        .join(League)
        .join(Team, Team.id == LeagueParticipation.team_id)
        .where(Season.id == ids["season"], Team.id == ids["club"])
    )
    assert rows.one() == (ids["host"], ids["foreign"])


def test_transfer_preserves_membership_history_and_national_team(catalog):
    db, ids = catalog
    db.execute(
        update(TeamMembership)
        .where(TeamMembership.id == ids["first"])
        .values(ends_on=TRANSFER)
    )
    add(
        db,
        TeamMembership,
        **(ids["membership"] | {"team_id": ids["next_club"], "starts_on": TRANSFER}),
    )

    def teams_on(day):
        return set(
            db.scalars(
                select(TeamMembership.team_id).where(
                    TeamMembership.person_id == ids["person"],
                    TeamMembership.starts_on <= day,
                    or_(TeamMembership.ends_on.is_(None), TeamMembership.ends_on > day),
                )
            )
        )

    assert teams_on(START) == {ids["club"], ids["national"]}
    assert teams_on(TRANSFER) == {ids["next_club"], ids["national"]}
    assert (
        db.scalar(
            select(TeamMembership.ends_on).where(TeamMembership.id == ids["first"])
        )
        == TRANSFER
    )
    assert (
        db.scalar(
            select(PersonAlias.alias).where(PersonAlias.person_id == ids["person"])
        )
        == "F. Avery"
    )


def test_alias_can_match_multiple_people(catalog):
    db, ids = catalog
    other = add(db, Person, slug="demo-other", name="Fictional Other")
    db.execute(insert(PersonAlias).values(person_id=other, alias="f. avery"))
    assert set(db.scalars(select(PersonAlias.person_id))) == {ids["person"], other}


@pytest.mark.parametrize(
    ("mutate", "constraint"),
    [
        ("duplicate_participation", "pk_league_participations"),
        ("wrong_team_sport", "fk_league_participations_team_id_teams"),
        ("wrong_season_sport", "fk_league_participations_season_id_seasons"),
        ("wrong_league_sport", "fk_seasons_league_id_leagues"),
        ("invalid_season_dates", "ck_seasons_dates"),
        (
            "duplicate_membership",
            "uq_team_memberships_person_id_team_id_role_starts_on",
        ),
        (
            "nonparticipant_membership",
            "fk_team_memberships_season_id_league_participations",
        ),
        ("invalid_membership_dates", "ck_team_memberships_dates"),
        ("missing_person", "fk_team_memberships_person_id_persons"),
        ("duplicate_alias", "ix_person_aliases_lookup"),
        ("invalid_team_kind", "ck_teams_kind"),
    ],
)
def test_database_rejects_invalid_rows(catalog, mutate, constraint):
    db, ids = catalog
    participation = {
        "season_id": ids["season"],
        "team_id": ids["club"],
        "sport_id": ids["hockey"],
    }
    season = {
        "league_id": ids["league"],
        "sport_id": ids["hockey"],
        "slug": "other-season",
        "starts_on": START,
        "ends_on": END,
    }
    membership = ids["membership"]
    attempts = {
        "duplicate_participation": insert(LeagueParticipation).values(**participation),
        "wrong_team_sport": insert(LeagueParticipation).values(
            **(participation | {"team_id": ids["other_sport"]})
        ),
        "wrong_season_sport": insert(LeagueParticipation).values(
            **(
                participation
                | {"team_id": ids["other_sport"], "sport_id": ids["football"]}
            )
        ),
        "wrong_league_sport": insert(Season).values(
            **(season | {"sport_id": ids["football"]})
        ),
        "invalid_season_dates": insert(Season).values(**(season | {"ends_on": START})),
        "duplicate_membership": insert(TeamMembership).values(**membership),
        "nonparticipant_membership": insert(TeamMembership).values(
            **(membership | {"team_id": ids["national"], "starts_on": TRANSFER})
        ),
        "invalid_membership_dates": insert(TeamMembership).values(
            **(membership | {"starts_on": TRANSFER, "ends_on": START})
        ),
        "missing_person": insert(TeamMembership).values(
            **(membership | {"person_id": -1})
        ),
        "duplicate_alias": insert(PersonAlias).values(
            person_id=ids["person"], alias=" f. AVERY "
        ),
        "invalid_team_kind": update(Team)
        .where(Team.id == ids["club"])
        .values(kind="invalid"),
    }
    with pytest.raises(IntegrityError) as error, db.begin_nested():
        db.execute(attempts[mutate])
    assert error.value.orig.diag.constraint_name == constraint
