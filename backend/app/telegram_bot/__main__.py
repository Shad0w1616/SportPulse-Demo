"""Explicit webhook setup; credentials are read from environment, never argv."""

import argparse
import json
from urllib.parse import urlsplit

from app.core.config import Settings
from app.telegram_bot.config import BotConfig
from app.telegram_bot.transport import BotClient


def webhook_url(explicit, origin):
    value = explicit or ((origin + "/api/v1/telegram/webhook") if origin else "")
    url = urlsplit(value)
    if (
        url.scheme != "https"
        or not url.hostname
        or url.username
        or url.password
        or url.query
        or url.fragment
        or url.path != "/api/v1/telegram/webhook"
    ):
        raise ValueError("Set an HTTPS AUTH_ORIGIN or supply an HTTPS webhook URL")
    return value


def result(client, method):
    reply = client.call(method, {})
    if (
        reply.status != 200
        or reply.body.get("ok") is not True
        or not isinstance(reply.body.get("result"), dict)
    ):
        raise SystemExit(
            "Telegram check failed; check bot credentials and connectivity"
        )
    return reply.body["result"]


def main():
    parser = argparse.ArgumentParser(
        description="Register the opt-in notification webhook"
    )
    parser.add_argument("command", choices=("set-webhook", "status"))
    parser.add_argument("url", nargs="?", help="Defaults to AUTH_ORIGIN + webhook path")
    args = parser.parse_args()
    settings = Settings()
    try:
        url = webhook_url(args.url, settings.auth_origin)
    except ValueError as error:
        parser.error(str(error))
    config = BotConfig.load(settings)
    if config is None:
        parser.error("Telegram bot is not configured")
    client = BotClient(config)
    identity = result(client, "getMe")
    if (
        identity.get("is_bot") is not True
        or not isinstance(identity.get("username"), str)
        or identity["username"].lower() != config.username.lower()
    ):
        raise SystemExit("Telegram username does not match the configured bot")
    if args.command == "set-webhook":
        reply = client.call(
            "setWebhook",
            {
                "url": url,
                "secret_token": config.webhook_secret.get_secret_value(),
                "allowed_updates": ["message", "my_chat_member"],
                "drop_pending_updates": False,
            },
        )
        if (
            reply.status != 200
            or reply.body.get("ok") is not True
            or reply.body.get("result") is not True
        ):
            raise SystemExit("Webhook setup failed; check bot configuration")
    info = result(client, "getWebhookInfo")
    matches = info.get("url") == url
    pending = info.get("pending_update_count")
    error_at = info.get("last_error_date")
    # Never print provider error bodies, unexpected URLs, tokens or chat IDs.
    print(
        json.dumps(
            {
                "bot_username": config.username,
                "delivery_enabled": config.delivery_enabled,
                "expected_webhook_url": url,
                "webhook_matches": matches,
                "pending_update_count": pending
                if type(pending) is int and pending >= 0
                else None,
                "last_error_date": error_at
                if type(error_at) is int and error_at >= 0
                else None,
            }
        )
    )
    if not matches:
        raise SystemExit("Webhook URL differs from this deployment")


if __name__ == "__main__":
    main()
