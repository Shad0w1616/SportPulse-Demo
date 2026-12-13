from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, HTTPException, Path, Query, Request
from pydantic import BaseModel
from sqlalchemy import func, select

from app.models import (
    NewsSource,
    Sport,
)
from app.news.access import story_members

router = APIRouter(prefix="/api/v1/news/stories", tags=["news"])


class StorySource(BaseModel):
    id: int
    slug: str
    name: str


class StoryPublication(BaseModel):
    id: int
    source_id: int
    headline: str
    summary: str | None
    original_url: str
    published_at: datetime
    timestamp_kind: str
    duplicate_of_id: int | None
    duplicate_basis: str | None


class StoryDetail(BaseModel):
    id: int
    sport: str
    is_synthetic: bool
    sources: list[StorySource]
    publications: list[StoryPublication]
    limit: int
    offset: int


class StoryListItem(BaseModel):
    id: int
    sport: str
    published_at: datetime


class StoryList(BaseModel):
    items: list[StoryListItem]
    limit: int
    offset: int


PageLimit = Annotated[int, Query(ge=1, le=100)]
PageOffset = Annotated[int, Query(ge=0, le=2_147_483_647)]


@router.get("", response_model=StoryList)
def list_stories(
    request: Request, limit: PageLimit = 20, offset: PageOffset = 0
) -> StoryList:
    members = story_members(request.app.state.news_audience)
    published_at = func.max(members.c.published_at).label("published_at")
    with request.app.state.engine.connect() as db:
        rows = (
            db.execute(
                select(
                    members.c.story_id.label("id"),
                    Sport.slug.label("sport"),
                    published_at,
                )
                .join(Sport, Sport.id == members.c.sport_id)
                .group_by(members.c.story_id, Sport.slug)
                .order_by(published_at.desc(), members.c.story_id.desc())
                .limit(limit)
                .offset(offset)
            )
            .mappings()
            .all()
        )
    return StoryList(
        items=[StoryListItem.model_validate(row) for row in rows],
        limit=limit,
        offset=offset,
    )


@router.get("/{story_id}", response_model=StoryDetail)
def get_story(
    request: Request,
    story_id: Annotated[int, Path(gt=0, le=2_147_483_647)],
    limit: PageLimit = 20,
    offset: PageOffset = 0,
) -> StoryDetail:
    audience = request.app.state.news_audience
    members = story_members(audience)
    scope = members.c.story_id == story_id
    engine = request.app.state.engine
    with engine.connect().execution_options(isolation_level="REPEATABLE READ") as db:
        header = db.execute(
            select(Sport.slug, members.c.is_synthetic)
            .join(Sport, Sport.id == members.c.sport_id)
            .where(scope)
            .limit(1)
        ).one_or_none()
        if header is None:
            raise HTTPException(404, "Story not found")
        sources = (
            db.execute(
                select(NewsSource.id, NewsSource.slug, NewsSource.name)
                .select_from(
                    members.join(NewsSource, NewsSource.id == members.c.source_id)
                )
                .where(scope)
                .distinct()
                .order_by(NewsSource.id)
            )
            .mappings()
            .all()
        )
        publications = (
            db.execute(
                select(
                    members.c.id,
                    members.c.source_id,
                    members.c.headline,
                    members.c.summary,
                    members.c.original_url,
                    members.c.published_at,
                    members.c.timestamp_kind,
                    members.c.duplicate_of_id,
                    members.c.duplicate_basis,
                )
                .where(scope)
                .order_by(members.c.id)
                .limit(limit)
                .offset(offset)
            )
            .mappings()
            .all()
        )
    return StoryDetail(
        id=story_id,
        sport=header.slug,
        is_synthetic=header.is_synthetic,
        sources=[StorySource.model_validate(row) for row in sources],
        publications=[StoryPublication.model_validate(row) for row in publications],
        limit=limit,
        offset=offset,
    )
