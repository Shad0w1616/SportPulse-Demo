import smtplib
import ssl
from datetime import UTC, datetime
from email.message import EmailMessage
from email.utils import format_datetime, make_msgid
from threading import Lock
from typing import Literal, Protocol
from urllib.parse import urlsplit

from email_validator import EmailNotValidError, validate_email
from pydantic import BaseModel

from app.core.config import Settings

EmailPurpose = Literal["verify", "reset"]


class TestEmail(BaseModel):
    purpose: EmailPurpose
    token: str
    expires_at: datetime


class EmailDeliveryError(Exception):
    """Safe delivery failure; never contains SMTP responses or credentials."""


class EmailAdapter(Protocol):
    def deliver(self, email: str, message: TestEmail) -> None: ...
    def clear(self, email: str, purpose: EmailPurpose | None = None) -> None: ...


class SMTPEmailAdapter:
    """Authenticated SMTP with mandatory, verified TLS and bounded timeouts."""

    def __init__(self, settings: Settings):
        origin = urlsplit(settings.auth_origin or "")
        if (
            origin.scheme != "https"
            or not origin.hostname
            or origin.username
            or origin.password
            or origin.path
            or origin.query
            or origin.fragment
        ):
            raise ValueError("SMTP requires a canonical HTTPS AUTH_ORIGIN")
        if (
            not settings.smtp_host
            or any(c.isspace() for c in settings.smtp_host)
            or any(c in settings.smtp_host for c in "/:@")
            or not settings.smtp_username
            or not settings.smtp_username.get_secret_value()
            or not settings.smtp_password
            or not settings.smtp_password.get_secret_value()
        ):
            raise ValueError("SMTP requires host, username and password")
        try:
            self.sender = validate_email(
                settings.smtp_from or "",
                check_deliverability=False,
                allow_smtputf8=False,
            ).ascii_email
        except EmailNotValidError:
            raise ValueError("SMTP_FROM requires a valid email address") from None
        self.origin = settings.auth_origin
        self.host = settings.smtp_host
        self.port = settings.smtp_port
        self.security = settings.smtp_security
        self.username = settings.smtp_username
        self.password = settings.smtp_password
        self.timeout = settings.smtp_timeout_seconds

    def deliver(self, email: str, message: TestEmail) -> None:
        action = "verify-email" if message.purpose == "verify" else "reset-password"
        link = f"{self.origin}/#{action}={message.token}"
        letter = EmailMessage()
        letter["From"] = self.sender
        letter["To"] = email
        letter["Subject"] = (
            "SportsPulse — подтвердите адрес почты"
            if message.purpose == "verify"
            else "SportsPulse — восстановление пароля"
        )
        letter["Date"] = format_datetime(datetime.now(UTC))
        letter["Message-ID"] = make_msgid(domain=self.sender.rsplit("@", 1)[-1])
        instruction = (
            "Чтобы подтвердить адрес почты и задать пароль, откройте ссылку:"
            if message.purpose == "verify"
            else "Чтобы задать новый пароль, откройте ссылку:"
        )
        expires = message.expires_at.astimezone(UTC).strftime("%d.%m.%Y %H:%M UTC")
        letter.set_content(
            f"{instruction}\n\n{link}\n\nСсылка одноразовая и действует до {expires}.\nЕсли вы не отправляли запрос, проигнорируйте письмо.\n"
        )
        try:
            context = ssl.create_default_context()
            factory = smtplib.SMTP_SSL if self.security == "tls" else smtplib.SMTP
            options = dict(timeout=self.timeout)
            if self.security == "tls":
                options["context"] = context
            with factory(self.host, self.port, **options) as client:
                if self.security == "starttls":
                    client.ehlo()
                    client.starttls(context=context)
                    client.ehlo()
                client.login(
                    self.username.get_secret_value(), self.password.get_secret_value()
                )
                if client.send_message(letter, from_addr=self.sender, to_addrs=[email]):
                    raise EmailDeliveryError("smtp_delivery_failed")
        except (smtplib.SMTPException, OSError, EmailDeliveryError):
            raise EmailDeliveryError("smtp_delivery_failed") from None

    def clear(self, email: str, purpose: EmailPurpose | None = None) -> None:
        # SMTP has no local copy of links or recipient inboxes.
        pass


class MemoryEmailAdapter:
    """Single-process delivery adapter for the local loopback app."""

    def __init__(self) -> None:
        self._messages: dict[tuple[str, EmailPurpose], TestEmail] = {}
        self._lock = Lock()

    def _purge_expired(self) -> None:
        now = datetime.now(UTC)
        for key, message in list(self._messages.items()):
            if message.expires_at <= now:
                del self._messages[key]

    def deliver(self, email: str, message: TestEmail) -> None:
        key = (email, message.purpose)
        with self._lock:
            self._purge_expired()
            self._messages.pop(key, None)
            if len(self._messages) >= 256:
                del self._messages[next(iter(self._messages))]
            self._messages[key] = message

    def inbox(self, email: str) -> list[TestEmail]:
        with self._lock:
            self._purge_expired()
            return [
                message
                for (recipient, _), message in self._messages.items()
                if recipient == email
            ]

    def clear(self, email: str, purpose: EmailPurpose | None = None) -> None:
        with self._lock:
            for key in list(self._messages):
                if key[0] == email and (purpose is None or key[1] == purpose):
                    del self._messages[key]
