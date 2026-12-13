from datetime import date

from sqlalchemy import Connection, select
from sqlalchemy.dialects.postgresql import insert

from app.models import Country, League, Person, PersonAlias, Sport, Team, TeamMembership
from app.news.match import Affiliation, EntityTerms, Matcher, contains
from app.news.normalize import words
from app.seed_demo import insert_record

TEAMS = {
    "team:polar-stars-demo": "Полярные звёзды",
    "team:north-beacon-demo": "Северный маяк",
}
PEOPLE = {
    "person:demo-artem-snegov": ("Артём Снегов", "Артемий Снегов"),
    "person:demo-ilya-vetrov": ("Илья Ветров",),
    "person:demo-lev-morozov": ("Лев Морозов",),
    "person:demo-egor-ladin": ("Егор Ладин",),
}
START = date(2026, 1, 1)
TRANSFER = date(2026, 10, 7)
AFFILIATIONS = (
    Affiliation("person:demo-artem-snegov", "team:polar-stars-demo", START, TRANSFER),
    Affiliation("person:demo-artem-snegov", "team:north-beacon-demo", TRANSFER),
    Affiliation("person:demo-ilya-vetrov", "team:polar-stars-demo", START),
    Affiliation("person:demo-lev-morozov", "team:north-beacon-demo", START),
    Affiliation("person:demo-egor-ladin", "team:russia-men-demo", START),
)

MATCHER = Matcher(
    sport_terms={
        "hockey": ("хоккейный", "хоккей", "КХЛ", "ХК"),
        "football": ("футбольный", "футбол", "прессинга", "ФК"),
    },
    entities=(
        EntityTerms("team:spartak-moscow", "hockey", ("Спартак", "ХК Спартак")),
        EntityTerms("team:football-spartak", "football", ("Спартак", "ФК Спартак")),
        EntityTerms("league:khl", "hockey", ("КХЛ",)),
        EntityTerms(
            "team:russia-men-demo", "hockey", ("сборной России", "сборная России")
        ),
        EntityTerms(
            "team:polar-stars-demo", "hockey", ("Полярные звёзды", "Полярных звёзд")
        ),
        EntityTerms("team:north-beacon-demo", "hockey", ("Северный маяк",)),
    ),
    people=PEOPLE,
    affiliations=AFFILIATIONS,
)

CATEGORIES = (
    ("transfer_contract", ("контракт", "соглашение", "трансфере")),
    ("injury", ("ушиба", "вернуться к тренировкам")),
    ("roster_update", ("пропустил командную тренировку",)),
    ("interview", ("рассказал",)),
    ("team_update", ("схему большинства",)),
)


def classify_category(headline: str) -> str:
    normalized = words(headline)
    return next(
        (
            category
            for category, cues in CATEGORIES
            if any(contains(normalized, cue) for cue in cues)
        ),
        "other",
    )


def _required_id(connection: Connection, query) -> int:
    result = connection.scalar(query)
    if result is None:
        raise ValueError("Load the SP-04 demo catalog before importing news")
    return result


def load_fixture_catalog(connection: Connection) -> tuple[int, dict[str, int]]:
    hockey = _required_id(connection, select(Sport.id).where(Sport.slug == "hockey"))
    russia = _required_id(connection, select(Country.id).where(Country.code == "RU"))
    ids = {
        "league:khl": _required_id(
            connection,
            select(League.id).where(League.sport_id == hockey, League.slug == "khl"),
        )
    }
    for slug in ("spartak-moscow", "russia-men-demo"):
        ids[f"team:{slug}"] = _required_id(
            connection,
            select(Team.id).where(Team.sport_id == hockey, Team.slug == slug),
        )
    for key, name in TEAMS.items():
        ids[key] = insert_record(
            connection,
            Team,
            ("sport_id", "slug"),
            sport_id=hockey,
            country_id=russia,
            slug=key.split(":")[1],
            name=f"Демо: {name}",
            kind="club",
        )
    for key, aliases in PEOPLE.items():
        ids[key] = insert_record(
            connection,
            Person,
            ("slug",),
            slug=key.split(":")[1],
            name=f"Демо: {aliases[0]}",
        )
        for alias in aliases:
            connection.execute(
                insert(PersonAlias)
                .values(person_id=ids[key], alias=alias)
                .on_conflict_do_nothing()
            )
    for affiliation in AFFILIATIONS:
        insert_record(
            connection,
            TeamMembership,
            ("person_id", "team_id", "role", "starts_on"),
            person_id=ids[affiliation.person],
            team_id=ids[affiliation.team],
            role="coach"
            if affiliation.person == "person:demo-ilya-vetrov"
            else "player",
            starts_on=affiliation.starts_on,
            ends_on=affiliation.ends_on,
            season_id=None,
        )
    return hockey, ids
