import hashlib
import re
from dataclasses import dataclass
from urllib.parse import urlsplit

from pydantic import SecretStr


@dataclass(frozen=True)
class BotConfig:
    token: SecretStr
    username: str
    webhook_secret: SecretStr
    delivery_enabled: bool
    link_origin: str | None = None

    @property
    def key(self):
        return hashlib.sha256(self.token.get_secret_value().encode()).hexdigest()

    @classmethod
    def load(cls, settings):
        fields = (
            settings.telegram_bot_token,
            settings.telegram_bot_username,
            settings.telegram_webhook_secret,
        )
        if not any(fields):
            if settings.telegram_delivery_enabled:
                raise ValueError("Telegram delivery requires bot configuration")
            return None
        if not all(fields):
            raise ValueError("Telegram requires token, username and webhook secret")
        token, username, secret = fields
        if (
            not re.fullmatch(
                r"[0-9]{5,20}:[A-Za-z0-9_-]{20,100}", token.get_secret_value()
            )
            or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{4,31}", username)
            or not re.fullmatch(r"[A-Za-z0-9_-]{32,256}", secret.get_secret_value())
        ):
            raise ValueError("Invalid Telegram configuration")
        origin = None
        if settings.telegram_digest_mode == "link":
            origin = settings.auth_origin or ""
            url = urlsplit(origin)
            if (
                url.scheme != "https"
                or not url.hostname
                or url.username
                or url.password
                or origin != f"https://{url.netloc}"
                or len(origin) > 512
            ):
                raise ValueError("Telegram link digests require an HTTPS AUTH_ORIGIN")
        return cls(token, username, secret, settings.telegram_delivery_enabled, origin)
