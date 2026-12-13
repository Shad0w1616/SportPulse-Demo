from fastapi import APIRouter, HTTPException, Path, Query, Request, Response
from sqlalchemy.exc import SQLAlchemyError

from app.auth import CurrentUser, Database
from app.news.content import full_contents, photo_attachment
from app.news.source import CollectorError
from app.news.telegram_view import khl_news

router = APIRouter(prefix="/api/v1/me/news", tags=["personal news"])


@router.get("/publications/{publication_id}/photos/{photo_index}")
def publication_photo(
    request: Request,
    user: CurrentUser,
    db: Database,
    publication_id: int = Path(ge=1, le=2_147_483_647),
    photo_index: int = Path(ge=0, le=19),
):
    try:
        record = photo_attachment(
            db, publication_id, photo_index, request.app.state.member_news_audience
        )
        if record is None:
            raise HTTPException(404, "Photo not available")
        attachment, permission, allow_fetch = record
        body = request.app.state.news_photos.get(
            publication_id, attachment, permission, allow_fetch=allow_fetch
        )
    except SQLAlchemyError:
        raise HTTPException(503, "Photo temporarily unavailable") from None
    except (CollectorError, OSError, ValueError, KeyError):
        raise HTTPException(
            503, "Photo temporarily unavailable", headers={"Retry-After": "10"}
        ) from None
    return Response(
        body,
        media_type="image/jpeg",
        headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
    )


@router.get("/publications/{publication_id}/content")
def publication_content(
    request: Request,
    user: CurrentUser,
    db: Database,
    publication_id: int = Path(ge=1, le=2_147_483_647),
):
    try:
        content = full_contents(
            db, [publication_id], request.app.state.member_news_audience
        )
    except SQLAlchemyError:
        raise HTTPException(503, "News temporarily unavailable") from None
    if publication_id not in content:
        raise HTTPException(404, "Publication text not available")
    return content[publication_id]


@router.get("")
def my_news(
    request: Request,
    user: CurrentUser,
    offset: int = Query(default=0, ge=0, le=10_000),
    team: str | None = Query(default=None, max_length=100),
    source: str | None = Query(default=None, max_length=100),
    kind: str | None = Query(default=None, max_length=16),
):
    try:
        return khl_news(
            request.app.state.engine,
            audience=request.app.state.member_news_audience,
            user_id=user.id,
            team=team,
            source=source,
            kind=kind,
            offset=offset,
        )
    except SQLAlchemyError:
        raise HTTPException(503, "News temporarily unavailable") from None
