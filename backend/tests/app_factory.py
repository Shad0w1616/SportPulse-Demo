"""Isolated policy fixtures; never import this module from application code."""

from app import main
from app.auth_security import AuthPolicy
from app.core.config import Settings
from app.news.access import NewsAudience


def create_test_app():
    settings = Settings(app_env="test")
    app = main._create_app(settings)
    app.state.news_audience = NewsAudience.MEMBER
    app.state.auth = AuthPolicy(settings, test_transport=True)
    return app


def create_policy_test_app():
    settings = Settings(app_env="test")
    app = main._create_app(settings)
    app.state.member_news_audience = NewsAudience.PUBLIC
    app.state.auth = AuthPolicy(settings, operator_codes=False)
    return app
