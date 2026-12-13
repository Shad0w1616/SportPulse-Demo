import smtplib
import ssl
from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from app.auth_email import EmailDeliveryError, SMTPEmailAdapter
from app.auth_email import TestEmail as EmailMessageData
from app.auth_security import AuthPolicy
from app.core.config import Settings


def configuration(**changes):
    return Settings(
        auth_origin="https://sport.example.com",
        auth_email_backend="smtp",
        smtp_host="mail.smtp2go.com",
        smtp_username="fixture-user",
        smtp_password="fixture-password",
        smtp_from="sport@example.com",
        **changes,
    )


class FakeSMTP:
    def __init__(self, *args, **kwargs):
        self.calls = [("connect", args, kwargs)]
        self.letter = None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def ehlo(self):
        self.calls.append(("ehlo",))

    def starttls(self, *, context):
        assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname
        self.calls.append(("starttls",))

    def login(self, username, password):
        assert (username, password) == ("fixture-user", "fixture-password")
        self.calls.append(("login",))

    def send_message(self, letter, *, from_addr, to_addrs):
        self.letter = letter
        assert from_addr == "sport@example.com" and to_addrs == [
            "recipient@example.com"
        ]
        self.calls.append(("send",))
        return {}


@pytest.mark.parametrize("security", ["starttls", "tls"])
@pytest.mark.parametrize("purpose", ["verify", "reset"])
def test_verified_tls_and_confirmation_message(monkeypatch, security, purpose):
    clients = []

    def create(*args, **kwargs):
        client = FakeSMTP(*args, **kwargs)
        clients.append(client)
        return client

    monkeypatch.setattr(
        smtplib, "SMTP" if security == "starttls" else "SMTP_SSL", create
    )
    adapter = SMTPEmailAdapter(configuration(smtp_security=security))
    message = EmailMessageData(
        purpose=purpose,
        token="t" * 43,
        expires_at=datetime.now(UTC) + timedelta(hours=1),
    )
    adapter.deliver("recipient@example.com", message)
    [client] = clients
    calls = [call[0] for call in client.calls]
    assert calls.index("login") < calls.index("send")
    if security == "starttls":
        assert calls.index("starttls") < calls.index("login")
        assert calls.count("ehlo") == 2
    else:
        context = client.calls[0][2]["context"]
        assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname
    body = client.letter.get_content()
    action = "verify-email" if purpose == "verify" else "reset-password"
    assert f"https://sport.example.com/#{action}=" + "t" * 43 in body
    assert "одноразовая" in body and "fixture-password" not in body


def test_smtp_failure_contains_no_server_details(monkeypatch):
    def broken(*args, **kwargs):
        raise smtplib.SMTPAuthenticationError(535, b"private provider details")

    monkeypatch.setattr(smtplib, "SMTP", broken)
    with pytest.raises(EmailDeliveryError, match="^smtp_delivery_failed$"):
        SMTPEmailAdapter(configuration()).deliver(
            "recipient@example.com",
            EmailMessageData(
                purpose="verify", token="t" * 43, expires_at=datetime.now(UTC)
            ),
        )


@pytest.mark.parametrize(
    "changes",
    [
        dict(auth_origin="http://sport.example.com"),
        dict(smtp_host="smtp.example.com/path"),
        dict(smtp_from="bad\r\nFrom: other@example.com"),
        dict(smtp_password=""),
    ],
)
def test_invalid_configuration(changes):
    values = configuration().model_dump() | changes
    with pytest.raises(ValueError):
        SMTPEmailAdapter(Settings(**values))


def test_plaintext_transport_not_supported():
    with pytest.raises(ValidationError):
        configuration(smtp_security="none")


def test_production_never_has_operator_inbox():
    settings = Settings(
        app_env="production",
        auth_origin="https://sport.example.com",
        auth_rate_key="fictional-auth-rate-key-at-least-32",
        auth_test_inbox_key="fictional-operator-key-at-least-32",
    )
    policy = AuthPolicy(settings)
    assert policy.mail is policy.inbox_key is None
    with pytest.raises(ValueError, match="isolated tests"):
        AuthPolicy(settings, operator_codes=True)
