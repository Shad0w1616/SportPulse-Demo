from pathlib import Path

from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from fastapi import FastAPI, HTTPException, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy import create_engine, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.pool import NullPool
from starlette.middleware.trustedhost import TrustedHostMiddleware

from app.auth import router as auth_router
from app.auth import test_inbox_router
from app.auth_security import AuthPolicy
from app.catalog import router
from app.core.config import Settings
from app.dashboard import mount_dashboard
from app.delivery.api import router as delivery_router
from app.news.access import NewsAudience
from app.news.favorites import router as favorites_router
from app.news.personal_api import router as personal_news_router
from app.news.personal_feed import public_router as feed_router
from app.news.personal_feed import router as personal_feed_router
from app.news.photos import PhotoCache
from app.news.stories_api import router as stories_router
from app.notification_preferences import router as preferences_router
from app.subscriptions import router as subscriptions_router
from app.telegram_bot.api import router as telegram_router
from app.telegram_bot.api import webhook_router
from app.telegram_bot.config import BotConfig


def _is_account_path(path: str) -> bool:
    return path == "/api/v1/me" or path.startswith(
        ("/api/v1/auth/", "/api/v1/me/", "/api/v1/admin/", "/api/v1/telegram/")
    )


def create_app() -> FastAPI:
    """The public SportsPulse application."""
    settings = Settings()
    settings.validate_public_runtime()
    return _create_app(settings)


def _create_app(settings: Settings) -> FastAPI:
    engine = create_engine(
        settings.database_url,
        connect_args={"connect_timeout": 2},
        poolclass=NullPool,
        hide_parameters=True,
    )
    app = FastAPI(title="SportsPulse")
    app.state.engine = engine
    app.state.news_photos = PhotoCache(settings.news_photo_dir)
    app.state.news_audience = NewsAudience.PUBLIC
    app.state.member_news_audience = NewsAudience.MEMBER
    app.state.telegram_bot = BotConfig.load(settings)
    app.include_router(webhook_router)
    app.include_router(router)
    app.include_router(stories_router)
    app.include_router(feed_router)
    if settings.public_hosts:
        app.add_middleware(TrustedHostMiddleware, allowed_hosts=settings.public_hosts)
    app.state.auth = AuthPolicy(settings)
    for account_router in (
        auth_router,
        subscriptions_router,
        personal_news_router,
        personal_feed_router,
        favorites_router,
        preferences_router,
        delivery_router,
        telegram_router,
    ):
        app.include_router(account_router)
    if app.state.auth.inbox_key is not None:
        app.include_router(test_inbox_router)
    mount_dashboard(app, settings)

    @app.exception_handler(RequestValidationError)
    async def validate_request(request: Request, exc: RequestValidationError):
        if _is_account_path(request.url.path):
            return JSONResponse(
                status_code=422, content={"detail": "Invalid account input"}
            )
        return await request_validation_exception_handler(request, exc)

    @app.middleware("http")
    async def prevent_private_caching(request: Request, call_next):
        response = await call_next(request)
        path = request.url.path
        if path == "/" or path.startswith(("/dashboard/", "/api/v1/")):
            response.headers["Cache-Control"] = "no-store"
        return response

    migrations = Path(__file__).resolve().parents[1] / "migrations"
    expected_heads = set(ScriptDirectory(str(migrations)).get_heads())

    @app.get("/health/live")
    def live() -> dict[str, str]:
        return {"status": "ok"}

    @app.get(
        "/health/ready",
        responses={503: {"description": "Database or schema unavailable"}},
    )
    def ready() -> dict[str, str]:
        try:
            with engine.connect() as connection:
                connection.execute(text("SELECT 1"))
                current_heads = set(
                    MigrationContext.configure(connection).get_current_heads()
                )
        except SQLAlchemyError:
            raise HTTPException(
                status_code=503, detail="Database unavailable"
            ) from None
        if current_heads != expected_heads:
            raise HTTPException(503, "Database migration revision is incompatible")
        return {"status": "ok", "database": "ok"}

    return app
