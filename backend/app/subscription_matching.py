"""Reusable SP-18 relevance contract, without a feed or delivery side effects."""

from sqlalchemy import Date, and_, func, or_, select

from app.models import (
    League,
    LeagueParticipation,
    NewsPublication,
    NewsPublicationMatch,
    NewsPublicationResolution,
    Season,
    Sport,
    Subscription,
    Team,
)
from app.news.access import NewsAudience, publication_allowed
from app.news.entity_resolution import RULES_VERSION


def matching_subscription_ids(
    user_id: int, publication_id: int, *, audience: NewsAudience
):
    """Only admitted MATCHED publications; never infer a club from a person."""
    publication = NewsPublication.__table__
    subscription = Subscription.__table__
    match = NewsPublicationMatch.__table__
    resolution = NewsPublicationResolution.__table__
    day = func.timezone("UTC", publication.c.published_at).cast(Date)
    league = League.__table__
    team = Team.__table__
    season = Season.__table__
    participation = LeagueParticipation.__table__
    active_sport = (
        select(Sport.id)
        .where(Sport.id == resolution.c.sport_id, Sport.is_active.is_(True))
        .exists()
    )
    direct_league = (
        select(league.c.id)
        .where(
            league.c.id == subscription.c.league_id,
            league.c.id == match.c.league_id,
            league.c.sport_id == resolution.c.sport_id,
        )
        .correlate(subscription, match, resolution)
        .exists()
    )
    direct_team = (
        select(team.c.id)
        .where(
            team.c.id == subscription.c.team_id,
            team.c.id == match.c.team_id,
            team.c.sport_id == resolution.c.sport_id,
        )
        .correlate(subscription, match, resolution)
        .exists()
    )
    seasonal_club = (
        select(participation.c.team_id)
        .select_from(
            participation.join(season, season.c.id == participation.c.season_id).join(
                team, team.c.id == participation.c.team_id
            )
        )
        .where(
            season.c.league_id == subscription.c.league_id,
            season.c.sport_id == resolution.c.sport_id,
            participation.c.team_id == match.c.team_id,
            team.c.kind == "club",
            publication.c.timestamp_kind == "published",
            season.c.starts_on <= day,
            season.c.ends_on > day,
        )
        .correlate(subscription, publication, match, resolution)
        .exists()
    )
    related = (
        select(match.c.id)
        .join(resolution, resolution.c.id == match.c.resolution_id)
        .where(
            resolution.c.publication_id == publication.c.id,
            resolution.c.rules_version == RULES_VERSION,
            resolution.c.status == "MATCHED",
            active_sport,
            or_(
                and_(
                    subscription.c.person_id.is_not(None),
                    match.c.person_id == subscription.c.person_id,
                ),
                direct_team,
                direct_league,
                seasonal_club,
            ),
        )
        .correlate(subscription, publication)
        .exists()
    )
    return (
        select(subscription.c.id)
        .select_from(subscription.join(publication, publication.c.id == publication_id))
        .where(
            subscription.c.user_id == user_id,
            publication_allowed(publication, audience),
            related,
        )
        .order_by(subscription.c.id)
    )
