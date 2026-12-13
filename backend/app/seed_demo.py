from datetime import date

from sqlalchemy import Connection, create_engine, select
from sqlalchemy.dialects.postgresql import insert

from app.core.config import Settings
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


def insert_record(
    connection: Connection, model: type[Base], key: tuple[str, ...], **values
) -> int | None:
    table = model.__table__
    connection.execute(
        insert(table).values(**values).on_conflict_do_nothing(index_elements=key)
    )
    # Project only the supplied fields so historical migration tests can seed
    # an older schema without selecting columns added in later revisions.
    columns = [table.c[name] for name in values]
    if "id" in table.c and "id" not in values:
        columns.insert(0, table.c.id)
    query = select(*columns).where(
        *(table.c[column] == values[column] for column in key)
    )
    record = connection.execute(query).mappings().one()
    if any(record[column] != value for column, value in values.items()):
        raise ValueError(f"Conflicting record in {table.name} for key {key}")
    return record.get("id")


def seed_demo(settings: Settings) -> None:
    if settings.app_env not in {"demo", "test"}:
        raise ValueError("Demo seeding requires APP_ENV=demo or APP_ENV=test")

    engine = create_engine(settings.database_url, connect_args={"connect_timeout": 2})
    try:
        with engine.begin() as connection:
            _load_catalog(connection)
    finally:
        engine.dispose()


def _load_catalog(connection: Connection) -> None:
    start = date(2026, 9, 1)
    hockey = insert_record(
        connection, Sport, ("slug",), slug="hockey", name="Хоккей", is_active=True
    )
    russia = insert_record(connection, Country, ("code",), code="RU", name="Россия")
    league = insert_record(
        connection,
        League,
        ("sport_id", "slug"),
        sport_id=hockey,
        country_id=russia,
        slug="khl",
        name="КХЛ",
    )
    season = insert_record(
        connection,
        Season,
        ("league_id", "slug"),
        sport_id=hockey,
        league_id=league,
        slug="2026-27-demo",
        starts_on=start,
        ends_on=date(2027, 6, 1),
    )
    club = insert_record(
        connection,
        Team,
        ("sport_id", "slug"),
        sport_id=hockey,
        country_id=russia,
        slug="spartak-moscow",
        name="ХК «Спартак»",
        kind="club",
    )
    national = insert_record(
        connection,
        Team,
        ("sport_id", "slug"),
        sport_id=hockey,
        country_id=russia,
        slug="russia-men-demo",
        name="Сборная России (демо)",
        kind="national",
    )
    insert_record(
        connection,
        LeagueParticipation,
        ("season_id", "team_id"),
        season_id=season,
        team_id=club,
        sport_id=hockey,
    )
    player = insert_record(
        connection,
        Person,
        ("slug",),
        slug="demo-player",
        name="Демо: Мирон Искропас",
    )
    coach = insert_record(
        connection,
        Person,
        ("slug",),
        slug="demo-coach",
        name="Демо: Лада Льдосветова",
    )
    membership_key = ("person_id", "team_id", "role", "starts_on")
    insert_record(
        connection,
        TeamMembership,
        membership_key,
        person_id=player,
        team_id=club,
        role="player",
        starts_on=start,
        ends_on=None,
        season_id=season,
    )
    insert_record(
        connection,
        TeamMembership,
        membership_key,
        person_id=player,
        team_id=national,
        role="player",
        starts_on=start,
        ends_on=None,
        season_id=None,
    )
    insert_record(
        connection,
        TeamMembership,
        membership_key,
        person_id=coach,
        team_id=club,
        role="assistant_coach",
        starts_on=date(2026, 1, 1),
        ends_on=start,
        season_id=None,
    )
    insert_record(
        connection,
        TeamMembership,
        membership_key,
        person_id=coach,
        team_id=club,
        role="coach",
        starts_on=start,
        ends_on=None,
        season_id=season,
    )


if __name__ == "__main__":
    try:
        seed_demo(Settings())
    except ValueError as error:
        raise SystemExit(str(error)) from None
    print("Demo catalog is ready.")
