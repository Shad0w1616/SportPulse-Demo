import argparse
import json
from collections import defaultdict
from datetime import UTC

from sqlalchemy import Connection, Engine, create_engine, delete, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError

from app.catalog_import.service import catalog_transaction
from app.core.config import Settings
from app.models import (
    League,
    LeagueAlias,
    LeagueParticipation,
    NewsPublication,
    NewsPublicationMatch,
    NewsPublicationResolution,
    NewsSource,
    Person,
    PersonAlias,
    RosterEntry,
    Season,
    Sport,
    Team,
    TeamAlias,
    TeamMembership,
)
from app.news.access import NewsAudience, publication_allowed
from app.news.entity_resolution import RULES_VERSION, Catalog, Entity, Match, Period
from app.news.normalize import words
from app.news.telegram import TEAM_NAME_VARIANTS, channels
from app.rosters import roster_periods

# Recognize explicit sport names even in a catalog covering only the MVP sport.
SPORT_LABELS = {
    "football": ("football", "футбол", "футбольный", "футбольная"),
    "hockey": ("hockey", "хоккей", "хоккейный", "хоккейная"),
}


def _demo_record(slug: str, name: str) -> bool:
    return (
        slug.startswith(("demo-", "fixture-"))
        or slug.endswith("-demo")
        or name.startswith("Демо:")
    )


def load_catalog(
    db: Connection,
    *,
    synthetic: bool,
    telegram: bool = False,
    include_local: bool = False,
) -> Catalog:
    aliases = defaultdict(set)
    sports = defaultdict(set)
    labels = defaultdict(set)
    memberships = defaultdict(list)
    participations = defaultdict(list)

    def term(entity: Entity, value: str) -> None:
        key = tuple(words(value).split())
        if key:
            aliases[key].add(entity)

    sport_slugs = {}
    for slug, values in SPORT_LABELS.items():
        for value in values:
            labels[(value,)].add(slug)
    for sport_id, slug, name in db.execute(select(Sport.id, Sport.slug, Sport.name)):
        sport_slugs[sport_id] = slug
        for value in (slug, name):
            if key := tuple(words(value).split()):
                labels[key].add(slug)

    for kind, model, alias_model in (
        ("league", League, LeagueAlias),
        ("team", Team, TeamAlias),
        ("person", Person, PersonAlias),
    ):
        columns = [model.id, model.slug, model.name]
        if kind != "person":
            columns.append(model.sport_id)
        statement = select(*columns)
        if kind == "person" and not include_local:
            statement = statement.where(Person.local_only.is_(False))
        for entity_id, slug, name, *sport_ids in db.execute(statement):
            if not synthetic and _demo_record(slug, name):
                continue
            entity = Entity(kind, entity_id)
            sports[entity].update(sport_slugs[sport_id] for sport_id in sport_ids)
            term(entity, name.removeprefix("Демо:").strip())
            if kind == "team" and telegram:
                for alias in TEAM_NAME_VARIANTS.get(slug, ()):
                    term(entity, alias)
            if kind == "league" and slug.isalnum():
                term(entity, slug)

        fk = getattr(alias_model, f"{kind}_id")
        for entity_id, alias in db.execute(select(fk, alias_model.alias)):
            entity = Entity(kind, entity_id)
            if entity in sports:
                term(entity, alias)

    for person_id, team_id, start, end in db.execute(
        select(
            TeamMembership.person_id,
            TeamMembership.team_id,
            TeamMembership.starts_on,
            TeamMembership.ends_on,
        )
    ):
        person = Entity("person", person_id)
        team = Entity("team", team_id)
        if person in sports and team in sports:
            sports[person].update(sports[team])
            memberships[person_id].append(Period(team_id, start, end))

    if include_local:
        periods = roster_periods(db)
        for person_id, team_id, start, end in db.execute(
            select(
                RosterEntry.person_id,
                periods.c.team_id,
                periods.c.observed_on,
                periods.c.ends_on,
            ).join(periods, periods.c.id == RosterEntry.snapshot_id)
        ):
            person, team = Entity("person", person_id), Entity("team", team_id)
            if person in sports and team in sports:
                sports[person].update(sports[team])
                if end is None or end > start:
                    memberships[person_id].append(Period(team_id, start, end))

    for team_id, league_id, start, end in db.execute(
        select(
            LeagueParticipation.team_id,
            Season.league_id,
            Season.starts_on,
            Season.ends_on,
        ).join(Season, Season.id == LeagueParticipation.season_id)
    ):
        if Entity("team", team_id) in sports and Entity("league", league_id) in sports:
            participations[team_id].append(Period(league_id, start, end))

    return Catalog(
        {key: frozenset(value) for key, value in aliases.items()},
        {key: frozenset(value) for key, value in labels.items()},
        {entity: frozenset(ids) for entity, ids in sports.items()},
        memberships,
        participations,
    )


def resolve_publications(
    engine: Engine,
    sport: str,
    *,
    app_env: str,
    limit: int = 100,
    revisit_ids: set[int] | None = None,
) -> list[dict]:
    if not 1 <= limit <= 1000:
        raise ValueError("Limit must be between 1 and 1000")
    if revisit_ids is not None and app_env not in {
        "staging",
        "production",
        "demo",
        "test",
    }:
        raise ValueError("Revisiting local news requires a local environment")
    synthetic = app_env in {"demo", "test"}
    publications = NewsPublication.__table__
    resolutions = NewsPublicationResolution.__table__
    with catalog_transaction(engine) as db:
        sport_id = db.scalar(select(Sport.id).where(Sport.slug == sport))
        if sport_id is None:
            raise ValueError("Sport is missing from the catalog")
        already_processed = (
            select(resolutions.c.id)
            .where(
                resolutions.c.publication_id == publications.c.id,
                resolutions.c.sport_id == sport_id,
                resolutions.c.rules_version == RULES_VERSION,
            )
            .exists()
        )
        rows = db.execute(
            select(
                publications.c.id,
                publications.c.headline,
                publications.c.summary,
                publications.c.published_at,
                publications.c.timestamp_kind,
                NewsSource.slug.label("source_slug"),
            )
            .join(NewsSource, NewsSource.id == publications.c.source_id)
            .where(
                publications.c.is_synthetic == synthetic,
                ~already_processed
                if revisit_ids is None
                else publications.c.id.in_(revisit_ids),
            )
            .where(True if revisit_ids is None else publications.c.local_only.is_(True))
            .where(
                True
                if revisit_ids is None
                else publication_allowed(publications, NewsAudience.MEMBER)
            )
            .order_by(publications.c.id)
            .limit(limit)
        ).all()
        if not rows:
            return []
        pool = (
            {channel.slug: channel for channel in channels()}
            if app_env in {"staging", "production"} and sport == "hockey"
            else {}
        )
        catalog = load_catalog(
            db,
            synthetic=synthetic,
            telegram=bool(pool),
            include_local=app_env in {"staging", "production", "demo", "test"},
        )
        league_id = None
        club_ids = {}
        if pool:
            league_id = db.scalar(
                select(League.id).where(
                    League.sport_id == sport_id, League.slug == "khl"
                )
            )
            club_ids = dict(
                db.execute(
                    select(Team.slug, Team.id)
                    .join(LeagueParticipation, LeagueParticipation.team_id == Team.id)
                    .join(Season, Season.id == LeagueParticipation.season_id)
                    .where(Season.league_id == league_id)
                    .distinct()
                ).all()
            )
        khl_teams = set(club_ids.values())
        report = []
        for publication in rows:
            day = (
                publication.published_at.astimezone(UTC).date()
                if publication.timestamp_kind == "published"
                else None
            )
            channel = pool.get(publication.source_slug)
            result = catalog.resolve(
                publication.headline,
                publication.summary,
                sport,
                day,
                trusted_source=channel is not None and league_id is not None,
                context_teams=frozenset(
                    club_ids[slug] for slug in channel.teams if slug in club_ids
                )
                if channel
                else frozenset(),
            )
            if (
                channel is not None
                and league_id is not None
                and result.status in {"MATCHED", "NO_MATCH"}
            ):
                result.matches = {
                    entity: match
                    for entity, match in result.matches.items()
                    if entity.kind == "person"
                    or (entity.kind == "league" and entity.id == league_id)
                    or (entity.kind == "team" and entity.id in khl_teams)
                }
                evidence = {
                    "reason": "telegram_khl_scope",
                    "source": publication.source_slug,
                }
                result.matches.setdefault(
                    Entity("league", league_id), Match(70, [evidence])
                )
                for club in channel.teams:
                    if club in club_ids:
                        result.matches.setdefault(
                            Entity("team", club_ids[club]), Match(75, [evidence])
                        )
                result.status = "MATCHED"
            resolution_id = db.execute(
                insert(NewsPublicationResolution)
                .values(
                    publication_id=publication.id,
                    sport_id=sport_id,
                    rules_version=RULES_VERSION,
                    status=result.status,
                    review_evidence=result.review,
                )
                .on_conflict_do_update(
                    index_elements=["publication_id", "sport_id", "rules_version"],
                    set_={
                        "status": result.status,
                        "review_evidence": result.review,
                        "resolved_at": func.now(),
                    },
                )
                .returning(resolutions.c.id)
            ).scalar_one()
            if revisit_ids is not None:
                db.execute(
                    delete(NewsPublicationMatch).where(
                        NewsPublicationMatch.resolution_id == resolution_id
                    )
                )
            # All rows share the same key set for SQLAlchemy Core bulk INSERT.
            matches = [
                {
                    "resolution_id": resolution_id,
                    "league_id": entity.id if entity.kind == "league" else None,
                    "team_id": entity.id if entity.kind == "team" else None,
                    "person_id": entity.id if entity.kind == "person" else None,
                    "confidence": match.confidence,
                    "evidence": match.evidence,
                }
                for entity, match in sorted(result.matches.items())
            ]
            if matches:
                db.execute(insert(NewsPublicationMatch), matches)
            report.append(
                {
                    "publication_id": publication.id,
                    "status": result.status,
                    "matches": len(matches),
                    "review": result.review,
                }
            )
        return report


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Resolve catalog entities for collected publications"
    )
    parser.add_argument("--sport", required=True, help="Catalog sport slug")
    parser.add_argument("--limit", type=int, default=100)
    args = parser.parse_args()
    settings = Settings()
    engine = create_engine(
        settings.database_url, connect_args={"connect_timeout": 3}, hide_parameters=True
    )
    try:
        report = resolve_publications(
            engine, args.sport, app_env=settings.app_env, limit=args.limit
        )
    except ValueError as error:
        parser.exit(2, f"{error}\n")
    except SQLAlchemyError:
        parser.exit(2, "Check PostgreSQL and run alembic upgrade head.\n")
    finally:
        engine.dispose()
    print(
        json.dumps(
            {"rules_version": RULES_VERSION, "publications": report}, ensure_ascii=False
        )
    )


if __name__ == "__main__":
    main()
