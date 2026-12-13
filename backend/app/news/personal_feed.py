"""SP-19: admitted stories, keyset pagination and publication-based read state."""

import base64
import hashlib
import json
from datetime import UTC
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Path, Query, Request
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field
from sqlalchemy import case, delete, func, select, tuple_
from sqlalchemy.dialects.postgresql import insert

from app.auth import CurrentUser, CurrentUserForUpdate, Database, csrf
from app.models import (
    League,
    NewsPublication,
    NewsPublicationMatch,
    NewsPublicationResolution,
    NewsSource,
    NewsStoryDecision,
    Person,
    PublicationRead,
    Sport,
    Team,
)
from app.news.access import NewsAudience, story_members
from app.news.content import content_previews, missing_content
from app.news.demo import CATEGORIES
from app.news.entity_resolution import RULES_VERSION
from app.news.stories import _STORY_LOCK
from app.subscription_matching import matching_subscription_ids

router = APIRouter(tags=["personal feed"])
public_router = APIRouter(tags=["news"])
ID = Annotated[int, Path(gt=0, le=2_147_483_647)]


class Filters(BaseModel):
    model_config = ConfigDict(extra="forbid")
    limit: int = Field(default=20, ge=1, le=100)
    cursor: str | None = Field(default=None, max_length=2048)
    order: Literal["asc", "desc"] = "desc"
    league_id: int | None = Field(default=None, gt=0)
    team_id: int | None = Field(default=None, gt=0)
    person_id: int | None = Field(default=None, gt=0)
    source_id: int | None = Field(default=None, gt=0)
    category: (
        Literal[
            "transfer_contract",
            "injury",
            "roster_update",
            "interview",
            "team_update",
            "other",
        ]
        | None
    ) = None
    since: AwareDatetime | None = None
    until: AwareDatetime | None = None
    unread: bool = False
    read_state: Literal["all", "read", "unread"] = "all"


class Cursor(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: Literal[1] = 1
    scope: str
    ceiling: int = Field(ge=0)
    revision: int = Field(ge=0)
    at: AwareDatetime
    id: int = Field(gt=0)


def category_of(headline):
    normalized = func.replace(func.lower(headline), "ё", "е")
    return case(
        *(
            (normalized.like(f"%{cue}%"), category)
            for category, cues in CATEGORIES
            for cue in cues
        ),
        else_="other",
    )


def admitted(audience, user_id=None):
    members = story_members(audience)
    resolution = NewsPublicationResolution.__table__
    valid = (
        select(resolution.c.id)
        .where(
            resolution.c.publication_id == members.c.id,
            resolution.c.sport_id == members.c.sport_id,
            resolution.c.rules_version == RULES_VERSION,
            resolution.c.status == "MATCHED",
        )
        .exists()
    )
    query = (
        select(members, category_of(members.c.headline).label("category"))
        .join(Sport, Sport.id == members.c.sport_id)
        .where(valid, Sport.is_active.is_(True))
    )
    if user_id is not None:
        query = query.where(
            matching_subscription_ids(user_id, members.c.id, audience=audience).exists()
        )
    return query.cte()


def unread_members(members, user_id):
    return (
        ~select(PublicationRead.publication_id)
        .where(
            PublicationRead.user_id == user_id,
            PublicationRead.publication_id == members.c.id,
        )
        .exists()
    )


def publication_entities(db, ids, audience):
    result = {key: [] for key in ids}
    match, resolution = (
        NewsPublicationMatch.__table__,
        NewsPublicationResolution.__table__,
    )
    for kind, model in (("league", League), ("team", Team), ("person", Person)):
        query = (
            select(resolution.c.publication_id, model.id, model.name, model.slug)
            .join(match, match.c.resolution_id == resolution.c.id)
            .join(model, model.id == match.c[f"{kind}_id"])
            .where(
                resolution.c.publication_id.in_(ids),
                resolution.c.rules_version == RULES_VERSION,
                resolution.c.status == "MATCHED",
            )
        )
        if kind == "person" and audience is not NewsAudience.MEMBER:
            query = query.where(Person.local_only.is_(False))
        for publication_id, entity_id, name, slug in db.execute(query.distinct()):
            result[publication_id].append(
                {"kind": kind, "id": entity_id, "name": name, "slug": slug}
            )
    return result


def cards(db, members, story_ids, audience, user_id):
    rows = (
        db.execute(
            select(
                members,
                NewsSource.name.label("source_name"),
                NewsSource.slug.label("source_slug"),
            )
            .join(NewsSource, NewsSource.id == members.c.source_id)
            .where(members.c.story_id.in_(story_ids))
            .order_by(members.c.published_at.desc(), members.c.id.desc())
        )
        .mappings()
        .all()
    )
    entities = publication_entities(db, [row["id"] for row in rows], audience)
    previews = content_previews(db, [row["id"] for row in rows], audience)
    read_ids = (
        set(
            db.scalars(
                select(PublicationRead.publication_id).where(
                    PublicationRead.user_id == user_id,
                    PublicationRead.publication_id.in_(entities),
                )
            )
        )
        if user_id is not None
        else set()
    )
    grouped = {key: [] for key in story_ids}
    for row in rows:
        grouped[row["story_id"]].append(
            {
                "id": row["id"],
                "headline": row["headline"],
                "summary": row["summary"],
                "content": previews.get(row["id"], missing_content()),
                "url": row["original_url"],
                "published_at": row["published_at"],
                "timestamp_kind": row["timestamp_kind"],
                "category": row["category"],
                "source": {
                    "id": row["source_id"],
                    "slug": row["source_slug"],
                    "name": row["source_name"],
                },
                "entities": entities[row["id"]],
            }
        )
    return [
        {
            "id": key,
            "published_at": posts[0]["published_at"],
            "category": posts[0]["category"],
            "is_read": all(post["id"] in read_ids for post in posts),
            "entities": list(
                {
                    (entity["kind"], entity["id"]): entity
                    for post in posts
                    for entity in post["entities"]
                }.values()
            ),
            "publications": posts,
        }
        for key, posts in grouped.items()
        if posts
    ]


def page(request, filters, user_id=None, *, audience: NewsAudience | None = None):
    if filters.since and filters.until and filters.since >= filters.until:
        raise HTTPException(422, "Date interval must be increasing")
    if (filters.unread or filters.read_state != "all") and user_id is None:
        raise HTTPException(422, "Unread requires an account")
    if filters.unread and filters.read_state == "read":
        raise HTTPException(422, "Conflicting read filters")
    audience = audience or request.app.state.news_audience
    scope = hashlib.sha256(
        json.dumps(
            {
                "owner": user_id,
                "audience": audience.value,
                **filters.model_dump(mode="json", exclude={"cursor", "limit"}),
            },
            sort_keys=True,
        ).encode()
    ).hexdigest()
    cursor = None
    if filters.cursor:
        try:
            cursor = Cursor.model_validate_json(
                base64.urlsafe_b64decode(
                    filters.cursor + "=" * (-len(filters.cursor) % 4)
                )
            )
            if cursor.scope != scope:
                raise ValueError("Scope mismatch")
        except (ValueError, TypeError):
            raise HTTPException(422, "Invalid feed cursor") from None
    with request.app.state.engine.connect().execution_options(
        isolation_level="REPEATABLE READ"
    ) as db:
        revision = db.scalar(
            select(func.coalesce(func.max(NewsStoryDecision.id), 0)).where(
                NewsStoryDecision.action != "assign"
            )
        )
        if cursor and cursor.revision != revision:
            raise HTTPException(409, "Stories changed; restart pagination")
        ceiling = (
            cursor.ceiling
            if cursor
            else db.scalar(select(func.coalesce(func.max(NewsPublication.id), 0)))
        )
        members = admitted(audience, user_id)
        criteria = [members.c.id <= ceiling]
        for key in ("source_id", "category"):
            if (value := getattr(filters, key)) is not None:
                criteria.append(members.c[key] == value)
        if filters.since:
            criteria.append(members.c.published_at >= filters.since)
        if filters.until:
            criteria.append(members.c.published_at < filters.until)
        for kind in ("league", "team", "person"):
            if (value := getattr(filters, f"{kind}_id")) is not None:
                res, match = (
                    NewsPublicationResolution.__table__,
                    NewsPublicationMatch.__table__,
                )
                criteria.append(
                    select(match.c.id)
                    .join(res, res.c.id == match.c.resolution_id)
                    .where(
                        res.c.publication_id == members.c.id,
                        res.c.sport_id == members.c.sport_id,
                        res.c.rules_version == RULES_VERSION,
                        res.c.status == "MATCHED",
                        match.c[f"{kind}_id"] == value,
                    )
                    .exists()
                )
        filtered = select(members).where(*criteria).cte("filtered_feed")
        # Read state concerns all currently admitted story members, independent of active filters.
        all_members = admitted(audience)
        unread_stories = select(all_members.c.story_id).where(
            unread_members(all_members, user_id)
        )
        at = func.max(filtered.c.published_at).label("published_at")
        query = select(filtered.c.story_id, at).group_by(filtered.c.story_id)
        source_ids = select(filtered.c.source_id)
        if filters.unread or filters.read_state == "unread":
            query = query.where(filtered.c.story_id.in_(unread_stories))
            source_ids = source_ids.where(filtered.c.story_id.in_(unread_stories))
        elif filters.read_state == "read":
            query = query.where(~filtered.c.story_id.in_(unread_stories))
            source_ids = source_ids.where(~filtered.c.story_id.in_(unread_stories))
        sources = [
            dict(row)
            for row in db.execute(
                select(NewsSource.id, NewsSource.name, NewsSource.slug)
                .where(NewsSource.id.in_(source_ids))
                .order_by(NewsSource.id)
            ).mappings()
        ]
        if cursor:
            boundary = tuple_(at, filtered.c.story_id)
            query = query.having(
                boundary > tuple_(cursor.at, cursor.id)
                if filters.order == "asc"
                else boundary < tuple_(cursor.at, cursor.id)
            )
        query = query.order_by(
            at.asc() if filters.order == "asc" else at.desc(),
            filtered.c.story_id.asc()
            if filters.order == "asc"
            else filtered.c.story_id.desc(),
        ).limit(filters.limit + 1)
        rows = db.execute(query).all()
        items = cards(
            db,
            filtered,
            [row.story_id for row in rows[: filters.limit]],
            audience,
            user_id,
        )
        if user_id is not None:
            story_ids = [item["id"] for item in items]
            story_posts = story_members(audience)
            related = db.execute(
                select(
                    story_posts.c.story_id,
                    story_posts.c.id,
                    NewsSource.slug,
                    NewsSource.name,
                )
                .join(NewsSource, NewsSource.id == story_posts.c.source_id)
                .where(
                    story_posts.c.story_id.in_(story_ids), story_posts.c.id <= ceiling
                )
                .order_by(NewsSource.name, NewsSource.slug)
            ).all()
            related_entities = publication_entities(
                db, [row.id for row in related], audience
            )
            by_story = {item["id"]: item for item in items}
            for item in items:
                item["sources"] = {}
            for row in related:
                item = by_story[row.story_id]
                item["sources"][row.slug] = {"slug": row.slug, "name": row.name}
                item["entities"].extend(related_entities[row.id])
            for item in items:
                item["sources"] = list(item["sources"].values())
                item["entities"] = list(
                    {
                        (entity["kind"], entity["id"]): entity
                        for entity in item["entities"]
                    }.values()
                )
            unread_ids = set(
                db.scalars(
                    unread_stories.where(
                        all_members.c.story_id.in_([item["id"] for item in items])
                    )
                )
            )
            for item in items:
                item["is_read"] = item["id"] not in unread_ids
        next_cursor = None
        if len(rows) > filters.limit:
            last = rows[filters.limit - 1]
            next_cursor = (
                base64.urlsafe_b64encode(
                    Cursor(
                        scope=scope,
                        ceiling=ceiling,
                        revision=revision,
                        at=last.published_at.astimezone(UTC),
                        id=last.story_id,
                    )
                    .model_dump_json()
                    .encode()
                )
                .decode()
                .rstrip("=")
            )
        return {
            "items": items,
            "next_cursor": next_cursor,
            "sources": sources,
            "limit": filters.limit,
        }


@router.get("/api/v1/me/news/stories")
def personal_feed(
    request: Request, user: CurrentUser, filters: Annotated[Filters, Query()]
):
    return page(
        request, filters, user.id, audience=request.app.state.member_news_audience
    )


@public_router.get("/api/v1/news/feed")
def general_feed(request: Request, filters: Annotated[Filters, Query()]):
    return page(request, filters)


def require_story(db, audience, owner, story_id):
    members = admitted(audience, owner)
    if not db.scalar(
        select(members.c.id).where(members.c.story_id == story_id).limit(1)
    ):
        raise HTTPException(404, "Story not found")


@router.get("/api/v1/me/news/stories/{story_id}")
def personal_detail(request: Request, story_id: ID, user: CurrentUser, db: Database):
    audience = request.app.state.member_news_audience
    require_story(db, audience, user.id, story_id)
    items = cards(
        db,
        admitted(audience),
        [story_id],
        audience,
        user.id,
    )
    if not items:
        raise HTTPException(404, "Story not found")
    return items[0]


class ReadInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    is_read: bool = Field(strict=True)


@router.put("/api/v1/me/news/stories/{story_id}/read", dependencies=[csrf])
def set_read(
    request: Request,
    story_id: ID,
    payload: ReadInput,
    user: CurrentUserForUpdate,
    db: Database,
):
    db.execute(select(func.pg_advisory_xact_lock(_STORY_LOCK)))
    audience = request.app.state.member_news_audience
    require_story(db, audience, user.id, story_id)
    members = admitted(audience)
    ids = db.scalars(select(members.c.id).where(members.c.story_id == story_id)).all()
    if not ids:
        raise HTTPException(404, "Story not found")
    if payload.is_read:
        db.execute(
            insert(PublicationRead)
            .values([{"user_id": user.id, "publication_id": key} for key in ids])
            .on_conflict_do_nothing()
        )
    else:
        db.execute(
            delete(PublicationRead).where(
                PublicationRead.user_id == user.id,
                PublicationRead.publication_id.in_(ids),
            )
        )
    db.commit()
    return {"id": story_id, "is_read": payload.is_read}
