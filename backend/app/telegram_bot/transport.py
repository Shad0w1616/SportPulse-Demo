"""Fixed-origin Bot API transport; exceptions and provider bodies never escape."""

import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.delivery.queue import Result
from app.models import (
    DigestEntry,
    DigestRun,
    NotificationPreference,
    TelegramBinding,
    User,
)
from app.news.access import NewsAudience
from app.news.personal_feed import admitted
from app.telegram_bot.service import mark_blocked


@dataclass(frozen=True)
class Reply:
    status: int
    body: dict


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class BotClient:
    def __init__(self, config):
        self.config = config
        self.opener = build_opener(ProxyHandler({}), NoRedirect())

    def call(self, method, data):
        if method not in {"sendMessage", "setWebhook", "getMe", "getWebhookInfo"}:
            return Reply(0, {})
        try:
            request = Request(
                "https://api.telegram.org/bot"
                + self.config.token.get_secret_value()
                + "/"
                + method,
                data=json.dumps(data).encode(),
                headers={
                    "Content-Type": "application/json",
                    "User-Agent": "SportsPulseNotifications/1.0",
                },
                method="POST",
            )
            try:
                response = self.opener.open(request, timeout=10)
            except HTTPError as error:
                response = error
            with response:
                raw = response.read(1_000_001)
                status = response.code
            if len(raw) > 1_000_000:
                return Reply(0, {})
            body = json.loads(raw)
            return Reply(status, body if isinstance(body, dict) else {})
        except Exception:
            # HTTPError includes the credential-bearing URL; never propagate it.
            return Reply(0, {})


def units(text):
    return len(text.encode("utf-16-le")) // 2


def chunks(payload):
    header = "SportsPulse · сводка\n\n"
    result, current, identifiers = [], header, []
    for story in payload["items"]:
        for post in story["publications"]:
            url = post["url"]
            parsed = urlsplit(url)
            if (
                parsed.scheme not in {"https", "http"}
                or not parsed.hostname
                or parsed.username
                or parsed.password
                or any(ord(char) <= 32 for char in url)
                or units(url) > 3000
            ):
                raise ValueError("Invalid original link")
            headline = " ".join(post["headline"].split())[:240]
            source = " ".join(post["source"].split())[:80]
            block = f"{headline}\n{source} · {post['published_at'][:10]}\n{url}\n\n"
            if units(header + block) > 4000:
                raise ValueError("Oversized publication")
            if units(current + block) > 4000:
                result.append((current.rstrip(), identifiers))
                current, identifiers = header, []
            current += block
            identifiers.append(post["id"])
    if identifiers:
        result.append((current.rstrip(), identifiers))
    return result


class TelegramAdapter:
    channels = ("telegram",)

    def __init__(self, engine, config, *, client=None, clock=lambda: datetime.now(UTC)):
        if not config or not config.delivery_enabled:
            raise ValueError("Telegram delivery is not enabled")
        self.engine, self.config, self.bot_key, self.clock = (
            engine,
            config,
            config.key,
            clock,
        )
        self.client = client if client is not None else BotClient(config)
        self.link_origin = config.link_origin

    def _recipient(self, payload, identifiers):
        with Session(self.engine) as db:
            run = db.get(DigestRun, payload["run_id"])
            user = db.get(User, payload["recipient_id"])
            binding = db.get(TelegramBinding, payload["recipient_id"])
            preference = db.get(NotificationPreference, payload["recipient_id"])
            if (
                not run
                or not user
                or not binding
                or not preference
                or not user.email_verified_at
                or not preference.telegram_enabled
            ):
                return None
            if (
                run.user_id != user.id
                or run.channel != "telegram"
                or run.status != "leased"
                or run.lease_until <= self.clock()
                or preference.updated_at > run.scheduled_at
            ):
                return None
            if (
                run.lease_token != payload.get("lease_token")
                or run.idempotency_key != payload["idempotency_key"]
                or run.bot_key != self.bot_key
                or binding.bot_key != self.bot_key
                or binding.blocked_at is not None
                or binding.version != run.recipient_version
                or binding.version != payload.get("recipient_version")
                or payload.get("bot_key") != self.bot_key
            ):
                return None
            if run.link_origin or payload.get("link_origin"):
                if (
                    not self.link_origin
                    or payload.get("link_origin") != run.link_origin
                    or payload.get("items") != []
                    or identifiers
                    or payload.get("window_start") != run.window_start.isoformat()
                    or payload.get("window_end") != run.window_end.isoformat()
                ):
                    return None
                return binding.chat_id
            members = admitted(NewsAudience.DELIVERY, user.id)
            rows = db.execute(
                select(members.c.id, members.c.headline, members.c.original_url).where(
                    members.c.id.in_(identifiers),
                    members.c.id.in_(
                        select(DigestEntry.publication_id).where(
                            DigestEntry.run_id == run.id
                        )
                    ),
                )
            ).all()
            expected = {
                post["id"]: post
                for item in payload["items"]
                for post in item["publications"]
            }
            allowed = {
                row.id
                for row in rows
                if row.headline == expected[row.id]["headline"]
                and row.original_url == expected[row.id]["url"]
            }
            return binding.chat_id if allowed == set(identifiers) else None

    def send(self, payload):
        accepted = 0
        try:
            if payload.get("link_origin"):
                query = urlencode(
                    {"since": payload["window_start"], "until": payload["window_end"]}
                )
                address = self.link_origin + "/?" + query + "#my-news"
                text = (
                    "SportNews · ежедневная подборка\n\nОткройте «Мои новости» за выбранный период:\n"
                    + address
                    + "\n\nДля просмотра потребуется вход в SportNews."
                )
                messages = [(text, [])]
            else:
                messages = chunks(payload)
        except (ValueError, KeyError, TypeError, UnicodeError):
            return Result("failed")
        if not messages:
            return Result("failed")
        for text, identifiers in messages:
            chat = self._recipient(payload, identifiers)
            if chat is None:
                return Result("unknown" if accepted else "failed")
            reply = self.client.call(
                "sendMessage",
                {
                    "chat_id": chat,
                    "text": text,
                    "link_preview_options": {"is_disabled": True},
                },
            )
            data = reply.body
            if reply.status == 200 and data.get("ok") is True:
                result = data.get("result", {})
                received_chat = result.get("chat") if isinstance(result, dict) else None
                if (
                    not isinstance(result, dict)
                    or type(result.get("message_id")) is not int
                    or result["message_id"] <= 0
                    or not isinstance(received_chat, dict)
                    or received_chat.get("id") != chat
                ):
                    return Result("unknown")
                accepted += 1
                continue
            code = data.get("error_code", reply.status)
            if reply.status >= 500 or reply.status == 0:
                return Result("unknown")
            if code == 403:
                mark_blocked(
                    self.engine,
                    payload["recipient_id"],
                    self.bot_key,
                    chat,
                    payload["recipient_version"],
                    self.clock(),
                )
                return Result("unknown" if accepted else "failed")
            if accepted:
                return Result("unknown")
            if code == 429:
                parameters = data.get("parameters", {})
                delay = (
                    parameters.get("retry_after", 60)
                    if isinstance(parameters, dict)
                    else None
                )
                if type(delay) is int and 0 < delay <= 2**31 - 1:
                    return Result("retry", self.clock() + timedelta(seconds=delay))
                return Result("unknown")
            return Result("failed" if code in {400, 401} else "unknown")
        return Result("sent")
