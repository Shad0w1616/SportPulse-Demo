"""Read-time admission for every outward news query."""

from enum import Enum

from sqlalchemy import and_, case, false, func, select, true
from sqlalchemy.sql import FromClause

from app.models import NewsPublication, NewsSource, NewsStory, NewsStoryPublication


class NewsAudience(Enum):
    PUBLIC = "public"
    MEMBER = "member"
    EXPORT = "export"
    DELIVERY = "delivery"


def publication_allowed(publication: FromClause, audience: NewsAudience):
    """Evaluate current grants against the publication's recorded provenance."""
    if not isinstance(audience, NewsAudience):
        return false()
    policy = NewsSource.__table__.alias()
    local = audience is NewsAudience.MEMBER
    grant = (
        select(policy.c.id)
        .where(
            policy.c.id == publication.c.source_id,
            policy.c.approval.in_(
                ("APPROVED", "LOCAL_ONLY") if local else ("APPROVED",)
            ),
            policy.c.allow_store.is_(True),
            func.length(func.btrim(policy.c.license_note)) > 0,
            policy.c.license_note == publication.c.permission_ref,
        )
        .correlate(publication)
    )
    if not local:
        grant = grant.where(policy.c.allow_display.is_(True))
    if audience is NewsAudience.DELIVERY:
        grant = grant.where(policy.c.allow_delivery.is_(True))
    return and_(
        grant.exists(),
        true() if local else publication.c.is_synthetic.is_(False),
        true() if local else publication.c.local_only.is_(False),
    )


def story_members(audience: NewsAudience):
    """Visible membership; a story may be returned only via these rows."""
    publication = NewsPublication.__table__
    link = NewsStoryPublication.__table__
    story = NewsStory.__table__
    duplicate = publication.alias("duplicate")
    duplicate_visible = (
        select(duplicate.c.id)
        .where(
            duplicate.c.id == link.c.duplicate_of_id,
            duplicate.c.is_synthetic == publication.c.is_synthetic,
            publication_allowed(duplicate, audience),
        )
        .correlate(link, publication)
        .exists()
    )
    return (
        select(
            story.c.id.label("story_id"),
            story.c.sport_id,
            publication.c.id,
            publication.c.source_id,
            publication.c.headline,
            publication.c.summary,
            publication.c.original_url,
            publication.c.published_at,
            publication.c.timestamp_kind,
            publication.c.is_synthetic,
            case((duplicate_visible, link.c.duplicate_of_id)).label("duplicate_of_id"),
            case((duplicate_visible, link.c.duplicate_basis)).label("duplicate_basis"),
        )
        .select_from(
            story.join(link, link.c.story_id == story.c.id).join(
                publication, publication.c.id == link.c.publication_id
            )
        )
        .where(
            story.c.is_synthetic == publication.c.is_synthetic,
            publication_allowed(publication, audience),
        )
        .subquery("admitted_story_members")
    )
