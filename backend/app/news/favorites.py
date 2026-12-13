"""Account bookmarks with the same read-time admission as the news feeds."""

from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, Request, Response
from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert

from app.auth import CurrentUser, CurrentUserForUpdate, Database, csrf
from app.models import (
    FavoritePublication,
    NewsPublication,
    NewsSource,
    NewsStoryPublication,
)
from app.news.access import publication_allowed, story_members
from app.news.content import content_previews, missing_content
from app.news.personal_feed import ID, publication_entities

router = APIRouter(prefix="/api/v1/me/news/favorites", tags=["favorites"])
pub = NewsPublication.__table__
favorite = FavoritePublication.__table__
source = NewsSource.__table__
PublicationQueryID = Annotated[int, Query(gt=0, le=2_147_483_647)]


@router.get("")
def list_favorites(
    request: Request,
    user: CurrentUser,
    db: Database,
    before: Annotated[int | None, Query(gt=0, le=9_223_372_036_854_775_807)] = None,
):
    audience = request.app.state.member_news_audience
    query = (
        select(pub, favorite.c.id.label("favorite_id"), source.c.slug, source.c.name)
        .select_from(
            favorite.join(pub, pub.c.id == favorite.c.publication_id).join(
                source, source.c.id == pub.c.source_id
            )
        )
        .where(favorite.c.user_id == user.id, publication_allowed(pub, audience))
        .order_by(favorite.c.id.desc())
        .limit(21)
    )
    if before is not None:
        query = query.where(favorite.c.id < before)
    rows = db.execute(query).mappings().all()
    ids = [row["id"] for row in rows[:20]]
    previews = content_previews(db, ids, audience)
    entities = publication_entities(db, ids, audience)
    links = NewsStoryPublication.__table__
    members = story_members(audience)
    authors = {
        row["id"]: {row["slug"]: {"slug": row["slug"], "name": row["name"]}}
        for row in rows[:20]
    }
    if ids:
        related = (
            select(links.c.publication_id, source.c.slug, source.c.name)
            .select_from(
                links.join(members, links.c.story_id == members.c.story_id).join(
                    source, source.c.id == members.c.source_id
                )
            )
            .where(links.c.publication_id.in_(ids))
            .distinct()
            .order_by(source.c.name, source.c.slug)
        )
        for publication_id, slug, name in db.execute(related):
            authors[publication_id][slug] = {"slug": slug, "name": name}
    return {
        "items": [
            {
                "posts": [
                    {
                        "id": row["id"],
                        "headline": row["headline"],
                        "url": row["original_url"],
                        "published_at": row["published_at"],
                        "source": row["slug"],
                        "content": previews.get(row["id"], missing_content()),
                    }
                ],
                "entities": entities[row["id"]],
                "sources": list(authors[row["id"]].values()),
            }
            for row in rows[:20]
        ],
        "next_before": str(rows[19]["favorite_id"]) if len(rows) > 20 else None,
    }


@router.get("/status")
def favorite_status(
    user: CurrentUser,
    db: Database,
    publication_id: Annotated[
        list[PublicationQueryID], Query(min_length=1, max_length=100)
    ],
):
    return {
        "ids": db.scalars(
            select(favorite.c.publication_id).where(
                favorite.c.user_id == user.id,
                favorite.c.publication_id.in_(publication_id),
            )
        ).all()
    }


@router.put("/{publication_id}", status_code=204, dependencies=[csrf])
def save_favorite(
    request: Request, publication_id: ID, user: CurrentUserForUpdate, db: Database
):
    admitted = select(pub.c.id).where(
        pub.c.id == publication_id,
        publication_allowed(pub, request.app.state.member_news_audience),
    )
    if db.scalar(admitted) is None:
        raise HTTPException(404, "Publication not found")
    db.execute(
        insert(favorite)
        .values(user_id=user.id, publication_id=publication_id)
        .on_conflict_do_nothing()
    )
    db.commit()
    return Response(status_code=204)


@router.delete("/{publication_id}", status_code=204, dependencies=[csrf])
def remove_favorite(publication_id: ID, user: CurrentUserForUpdate, db: Database):
    db.execute(
        delete(favorite).where(
            favorite.c.user_id == user.id, favorite.c.publication_id == publication_id
        )
    )
    db.commit()
    return Response(status_code=204)
