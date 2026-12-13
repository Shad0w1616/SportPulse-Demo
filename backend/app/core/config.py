from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings
from sqlalchemy import URL


class Settings(BaseSettings):
    app_env: Literal["demo", "test", "staging", "production"] = "production"
    public_hosts: list[str] = []
    dashboard_data_dir: Path | None = None
    news_photo_dir: Path = Path("/tmp/sportspulse-photos")
    auth_origin: str | None = None
    auth_rate_key: SecretStr | None = None
    auth_test_inbox_key: SecretStr | None = None
    auth_email_backend: Literal["disabled", "smtp"] = "disabled"
    smtp_host: str | None = None
    smtp_port: int = Field(default=587, ge=1, le=65535)
    smtp_security: Literal["starttls", "tls"] = "starttls"
    smtp_username: SecretStr | None = None
    smtp_password: SecretStr | None = None
    smtp_from: str | None = None
    smtp_timeout_seconds: float = Field(default=10, gt=0, le=30)
    telegram_bot_token: SecretStr | None = None
    telegram_bot_username: str | None = None
    telegram_webhook_secret: SecretStr | None = None
    telegram_delivery_enabled: bool = False
    telegram_digest_mode: Literal["news", "link"] = "news"
    postgres_host: str = "localhost"
    postgres_port: int = 5432
    postgres_db: str = "sportspulse"
    postgres_user: str = "sportspulse"
    postgres_password: SecretStr = SecretStr("test-placeholder")

    def validate_public_runtime(self) -> None:
        """Fail closed before opening a database in deployed environments."""
        if self.app_env == "test":
            return
        if self.app_env not in {"staging", "production"}:
            raise ValueError("Public application requires staging or production")
        from urllib.parse import urlsplit

        origin = urlsplit(self.auth_origin or "")
        if (
            origin.scheme != "https"
            or not origin.hostname
            or origin.username
            or origin.password
            or origin.path
            or origin.query
            or origin.fragment
            or self.public_hosts != [origin.hostname]
        ):
            raise ValueError(
                "Public runtime requires HTTPS AUTH_ORIGIN and exact PUBLIC_HOSTS"
            )
        if not self.postgres_db or self.postgres_db in {"postgres", "sportspulse"}:
            raise ValueError("Public POSTGRES_DB requires a dedicated database")
        if self.postgres_user in {"postgres", "sportspulse"}:
            raise ValueError("Public POSTGRES_USER requires a dedicated role")
        if len(self.postgres_password.get_secret_value()) < 32:
            raise ValueError("Public POSTGRES_PASSWORD requires 32+ characters")
        for name, key in (("AUTH_RATE_KEY", self.auth_rate_key),):
            if not key or len(key.get_secret_value()) < 32:
                raise ValueError(name + " requires 32+ characters")

    @property
    def database_url(self) -> URL:
        return URL.create(
            "postgresql+psycopg",
            username=self.postgres_user,
            password=self.postgres_password.get_secret_value(),
            host=self.postgres_host,
            port=self.postgres_port,
            database=self.postgres_db,
        )
