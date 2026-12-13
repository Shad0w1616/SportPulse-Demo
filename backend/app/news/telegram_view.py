from sqlalchemy import Date, Engine, and_, false, func, or_, select

from app.models import (
    League,
    LeagueParticipation,
    NewsPublication,
    NewsPublicationMatch,
    NewsPublicationResolution,
    NewsSource,
    NewsStoryPublication,
    Season,
    Sport,
    Subscription,
    Team,
)
from app.news.access import NewsAudience, publication_allowed
from app.news.content import content_previews, missing_content
from app.news.entity_resolution import RULES_VERSION
from app.news.personal_feed import publication_entities
from app.news.telegram import channels
from app.subscription_matching import matching_subscription_ids

PUB = NewsPublication.__table__
SOURCE = NewsSource.__table__
RES = NewsPublicationResolution.__table__
LINK = NewsStoryPublication.__table__
MATCH = NewsPublicationMatch.__table__


def _personal_scope(rows, pool, user_id, audience, sport_id):
    # Local editorial source bindings never authorize public display or delivery.
    recognized = matching_subscription_ids(
        user_id, rows.c.id, audience=audience
    ).exists()
    local = audience is NewsAudience.MEMBER
    person_matches = (
        matching_subscription_ids(user_id, rows.c.id, audience=audience)
        .where(Subscription.person_id.is_not(None))
        .exists()
    )
    subscription = Subscription.__table__
    team = Team.__table__
    league = League.__table__
    season = Season.__table__
    participation = LeagueParticipation.__table__
    own = subscription.c.user_id == user_id
    follows_league = (
        select(subscription.c.id)
        .join(league, league.c.id == subscription.c.league_id)
        .where(own, league.c.sport_id == sport_id, league.c.slug == "khl")
        .exists()
    )
    general = [
        slug
        for slug, channel in pool.items()
        if not channel.teams and channel.kind != "club"
    ]
    terms = [
        and_(
            rows.c.source.in_(general),
            or_(recognized, follows_league if local else false()),
        )
    ]
    day = func.timezone("UTC", rows.c.published_at).cast(Date)
    for slug, channel in pool.items():
        if channel.teams:
            follows_team = (
                select(subscription.c.id)
                .join(team, team.c.id == subscription.c.team_id)
                .where(own, team.c.sport_id == sport_id, team.c.slug.in_(channel.teams))
                .exists()
            )
            seasonal_league = (
                select(subscription.c.id)
                .join(league, league.c.id == subscription.c.league_id)
                .join(season, season.c.league_id == league.c.id)
                .join(participation, participation.c.season_id == season.c.id)
                .join(team, team.c.id == participation.c.team_id)
                .where(
                    own,
                    league.c.sport_id == sport_id,
                    team.c.slug.in_(channel.teams),
                    team.c.kind == "club",
                    rows.c.timestamp_kind == "published",
                    season.c.starts_on <= day,
                    season.c.ends_on > day,
                )
                .correlate(rows)
                .exists()
            )
            follows_context = or_(follows_team, seasonal_league)
            terms.append(
                and_(
                    rows.c.source == slug,
                    or_(
                        person_matches,
                        and_(recognized, follows_context),
                        follows_context if local else false(),
                    ),
                )
            )
    return or_(*terms)


def khl_news(
    engine: Engine,
    *,
    audience: NewsAudience,
    team: str | None,
    source: str | None,
    kind: str | None,
    offset: int,
    user_id: int | None = None,
    profile_person: int | None = None,
    profile_source: str | None = None,
) -> dict:
    pool = {channel.slug: channel for channel in channels()}
    general = [
        slug
        for slug, channel in pool.items()
        if not channel.teams and channel.kind != "club"
    ]
    with engine.connect().execution_options(isolation_level="REPEATABLE READ") as db:
        sport_id = db.scalar(
            select(Sport.id).where(Sport.slug == "hockey", Sport.is_active.is_(True))
        )
        rows = (
            select(
                func.coalesce(LINK.c.story_id, -PUB.c.id).label("item"),
                LINK.c.story_id,
                PUB.c.id,
                PUB.c.headline,
                PUB.c.original_url,
                PUB.c.published_at,
                PUB.c.timestamp_kind,
                SOURCE.c.slug.label("source"),
                SOURCE.c.name.label("source_name"),
                RES.c.status,
            )
            .select_from(
                PUB.join(SOURCE, SOURCE.c.id == PUB.c.source_id)
                .outerjoin(
                    RES,
                    and_(
                        RES.c.publication_id == PUB.c.id,
                        RES.c.sport_id == sport_id,
                        RES.c.rules_version == RULES_VERSION,
                    ),
                )
                .outerjoin(
                    LINK,
                    and_(
                        LINK.c.publication_id == PUB.c.id, LINK.c.sport_id == sport_id
                    ),
                )
            )
            .where(
                PUB.c.is_synthetic.is_(False),
                publication_allowed(PUB, audience),
                True if profile_source or profile_person else SOURCE.c.slug.in_(pool),
                True
                if profile_source
                else RES.c.status.in_(("MATCHED", "REVIEW_REQUIRED")),
            )
            .cte("telegram_publications")
        )
        criteria = [
            rows.c.source.in_(
                [
                    slug
                    for slug, channel in pool.items()
                    if not kind or channel.kind == kind
                ]
            )
        ]
        if profile_source or profile_person:
            criteria.clear()
        if source or profile_source:
            criteria.append(rows.c.source == (profile_source or source))
        if profile_person:
            criteria.append(
                select(MATCH.c.id)
                .join(RES, RES.c.id == MATCH.c.resolution_id)
                .where(
                    RES.c.publication_id == rows.c.id,
                    RES.c.sport_id == sport_id,
                    RES.c.rules_version == RULES_VERSION,
                    RES.c.status == "MATCHED",
                    MATCH.c.person_id == profile_person,
                )
                .correlate(rows)
                .exists()
            )
        if team:
            selected_team = (
                select(Team.id)
                .where(Team.sport_id == sport_id, Team.slug == team)
                .scalar_subquery()
            )
            entity = (
                select(MATCH.c.id)
                .join(RES, RES.c.id == MATCH.c.resolution_id)
                .where(
                    RES.c.publication_id == rows.c.id,
                    RES.c.sport_id == sport_id,
                    RES.c.rules_version == RULES_VERSION,
                    MATCH.c.team_id == selected_team,
                )
                .correlate(rows)
                .exists()
            )
            own_channels = [
                slug for slug, channel in pool.items() if team in channel.teams
            ]
            criteria.append(
                or_(
                    rows.c.source.in_(own_channels),
                    and_(rows.c.source.in_(general), entity),
                )
            )
        elif user_id is None and not (profile_person or profile_source):
            criteria.append(rows.c.source.in_(general))
        if user_id is not None:
            criteria.append(
                _personal_scope(rows, pool, user_id, audience, sport_id)
                if sport_id
                else false()
            )

        filtered = select(rows).where(*criteria).cte("filtered_news")
        available_sources = set(db.scalars(select(filtered.c.source).distinct()))
        page = db.scalars(
            select(filtered.c.item)
            .group_by(filtered.c.item)
            .order_by(func.max(filtered.c.published_at).desc(), filtered.c.item.desc())
            .limit(21)
            .offset(offset)
        ).all()
        grouped = {key: [] for key in page[:20]}
        records = list(
            db.execute(
                select(filtered)
                .where(filtered.c.item.in_(grouped))
                .order_by(filtered.c.published_at.desc(), filtered.c.id.desc())
            ).mappings()
        )
        previews = content_previews(db, [row["id"] for row in records], audience)
        peers = db.execute(
            select(rows.c.item, rows.c.id, rows.c.source, rows.c.source_name).where(
                rows.c.item.in_(grouped)
            )
        ).all()
        entities = publication_entities(db, [row.id for row in peers], audience)
        league = db.execute(
            select(League.id, League.name).where(
                League.sport_id == sport_id, League.slug == "khl"
            )
        ).first()
        tags = {key: {} for key in grouped}
        sources = {key: {} for key in grouped}
        for row in peers:
            sources[row.item][row.source] = {
                "slug": row.source,
                "name": row.source_name,
            }
            for entity in entities[row.id]:
                tags[row.item][entity["kind"], entity["id"]] = entity
            if league and row.source in pool:
                tags[row.item]["league", league.id] = {
                    "kind": "league",
                    "id": league.id,
                    "name": league.name,
                    "slug": "khl",
                }
        for record in records:
            grouped[record["item"]].append(
                {
                    "headline": record["headline"],
                    "id": record["id"],
                    "content": previews.get(record["id"], missing_content()),
                    "url": record["original_url"],
                    "published_at": record["published_at"],
                    "source": record["source"],
                    "status": record["status"],
                }
            )
    return {
        "channels": [
            channel.model_dump()
            | {"slug": channel.slug, "url": channel.url, "league": "khl"}
            for slug, channel in pool.items()
            if slug in available_sources
        ],
        "items": [
            {
                "posts": posts,
                "entities": list(tags[key].values()),
                "sources": list(sources[key].values()),
            }
            for key, posts in grouped.items()
        ],
        "next_offset": offset + 20 if len(page) > 20 else None,
    }
