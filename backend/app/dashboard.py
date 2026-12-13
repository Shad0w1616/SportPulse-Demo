import json
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import (
    FileResponse,
    JSONResponse,
    RedirectResponse,
    Response,
)
from fastapi.staticfiles import StaticFiles
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from starlette.middleware.gzip import GZipMiddleware

from app.core.config import Settings
from app.dashboard_profiles import (
    channel_metadata,
    player_profile,
    source_profile,
    team_changes,
)
from app.models import League, Sport, Team
from app.news.access import NewsAudience
from app.news.source import CollectorError
from app.news.telegram_view import khl_news
from app.rosters import dashboard_rosters

APP_DIR = Path(__file__).resolve().parent
ASSETS = APP_DIR / "dashboard_ui"


def _read_json(directory: Path | None, name: str) -> dict | None:
    if directory is None:
        return None
    try:
        value = json.loads((directory / name).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def mount_dashboard(app: FastAPI, settings: Settings) -> None:
    app.mount(
        "/dashboard/assets",
        GZipMiddleware(StaticFiles(directory=ASSETS), minimum_size=1000),
        name="dashboard-assets",
    )

    @app.get("/", include_in_schema=False)
    def dashboard_page():
        headers = {
            "Content-Security-Policy": (
                "default-src 'self'; object-src 'none'; base-uri 'none'; "
                "frame-ancestors 'none'; form-action 'self'"
            ),
        }
        return FileResponse(ASSETS / "index.html", headers=headers)

    @app.get("/news", include_in_schema=False)
    def news_page() -> RedirectResponse:
        return RedirectResponse("/#news")

    @app.get("/dashboard/news", include_in_schema=False)
    def dashboard_news(
        request: Request,
        offset: int = Query(default=0, ge=0, le=10_000),
        team: str | None = Query(default=None, max_length=100),
        source: str | None = Query(default=None, max_length=100),
        kind: str | None = Query(default=None, max_length=16),
    ) -> dict:
        from app.access import member

        audience = NewsAudience.MEMBER if member(request) else app.state.news_audience
        try:
            return khl_news(
                app.state.engine,
                audience=audience,
                team=team,
                source=source,
                kind=kind,
                offset=offset,
            )
        except SQLAlchemyError:
            raise HTTPException(503, "News temporarily unavailable") from None

    @app.get("/dashboard/data", include_in_schema=False)
    def dashboard_data(request: Request) -> JSONResponse:
        from app.access import member

        restricted = not member(request)
        catalog = _read_json(APP_DIR / "data", "khl-2026-27.json")
        if catalog is None:
            raise HTTPException(503, "Reference catalog is unavailable")
        observations = None
        subscription_targets = None
        if not restricted:
            try:
                observations = dashboard_rosters(
                    app.state.engine,
                    _read_json(settings.dashboard_data_dir, "khl-observations.json"),
                )
                with app.state.engine.connect() as db:
                    hockey = (
                        select(Sport.id)
                        .where(Sport.slug == "hockey", Sport.is_active.is_(True))
                        .scalar_subquery()
                    )
                    subscription_targets = {
                        "teams": dict(
                            db.execute(
                                select(Team.slug, Team.id).where(
                                    Team.sport_id == hockey
                                )
                            ).all()
                        ),
                        "leagues": dict(
                            db.execute(
                                select(League.slug, League.id).where(
                                    League.sport_id == hockey
                                )
                            ).all()
                        ),
                    }
            except SQLAlchemyError:
                raise HTTPException(503, "Rosters temporarily unavailable") from None
        return JSONResponse(
            {
                "catalog": catalog,
                "public": True,
                "observations": observations,
                "subscription_targets": subscription_targets,
                "pilot": None
                if restricted
                else _read_json(settings.dashboard_data_dir, "spartak-pilot.json"),
                "demo": None,
            },
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/dashboard/teams/{slug}/changes", include_in_schema=False)
    def dashboard_team_changes(request: Request, slug: str, response: Response):
        from app.access import member

        catalog = _read_json(APP_DIR / "data", "khl-2026-27.json")
        if catalog is None or not any(
            team["slug"] == slug for team in catalog["clubs"]
        ):
            raise HTTPException(404, "Team unavailable")
        if not member(request):
            raise HTTPException(401, "Account required")
        response.headers["Cache-Control"] = "no-store"
        with app.state.engine.connect() as db:
            return team_changes(db, slug, catalog["season"])

    @app.get("/dashboard/profiles/{kind}/{key}", include_in_schema=False)
    def dashboard_profile(
        request: Request,
        kind: str,
        key: str,
        response: Response,
        offset: int = Query(default=0, ge=0, le=10_000),
    ):
        from app.access import member

        audience = NewsAudience.MEMBER if member(request) else NewsAudience.PUBLIC
        filters = {}
        with app.state.engine.connect() as db:
            if (
                kind == "person"
                and key.isascii()
                and key.isdecimal()
                and 0 < len(key) <= 10
            ):
                person_id = int(key)
                if not 0 < person_id <= 2_147_483_647:
                    raise HTTPException(404, "Profile unavailable")
                profile = player_profile(db, person_id, audience)
                filters["profile_person"] = person_id
                grant = None
            elif kind == "source" and len(key) <= 100:
                profile, grant = source_profile(db, key, audience) or (None, None)
                filters["profile_source"] = key
            else:
                raise HTTPException(404, "Profile unavailable")
        if profile is None:
            raise HTTPException(404, "Profile unavailable")
        if offset == 0 and grant:
            metadata = channel_metadata(key)
            profile["description"] = metadata.get("description")
            if metadata.get("avatar"):
                profile["avatar"] = f"/dashboard/profiles/source/{key}/avatar"
        response.headers["Cache-Control"] = "no-store"
        return {
            "profile": profile,
            **khl_news(
                app.state.engine,
                audience=audience,
                team=None,
                source=None,
                kind=None,
                offset=offset,
                **filters,
            ),
        }

    @app.get("/dashboard/profiles/source/{slug}/avatar", include_in_schema=False)
    def dashboard_source_avatar(request: Request, slug: str):
        from app.access import member

        audience = NewsAudience.MEMBER if member(request) else NewsAudience.PUBLIC
        with app.state.engine.connect() as db:
            _, grant = source_profile(db, slug, audience) or (None, None)
        avatar = channel_metadata(slug).get("avatar") if grant else None
        if avatar is None:
            raise HTTPException(404, "Avatar unavailable")
        try:
            body = app.state.news_photos.get(
                "channel-avatar",
                {"source_url": avatar, "provider_id": slug},
                grant,
            )
        except (CollectorError, OSError, ValueError):
            raise HTTPException(404, "Avatar unavailable") from None
        return Response(
            body,
            media_type="image/jpeg",
            headers={
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
            },
        )
