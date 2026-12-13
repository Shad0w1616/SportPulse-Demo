"""Explicit worker command; real transports are SP-22/23, never auto-enabled."""

import argparse
import json
import signal
from datetime import UTC, datetime
from threading import Event

from sqlalchemy import create_engine, func, select

from app.core.config import Settings
from app.delivery.adapters import RecordingAdapter
from app.delivery.queue import dispatch_one
from app.delivery.schedule import enqueue_due
from app.models import DigestRun


def tick(engine, adapter, clock=lambda: datetime.now(UTC), *, limit=100):
    if not 1 <= limit <= 1000:
        raise ValueError("Invalid worker batch size")
    created = enqueue_due(
        engine,
        clock(),
        channels=getattr(adapter, "channels", ("email",)),
        telegram_bot_key=getattr(adapter, "bot_key", None),
        telegram_link_origin=getattr(adapter, "link_origin", None),
    )
    processed = 0
    while processed < limit and dispatch_one(engine, adapter, clock):
        processed += 1
    return {"created": created, "processed": processed}


def main():
    parser = argparse.ArgumentParser(
        description="Daily digest scheduler/attempt journal"
    )
    parser.add_argument("command", choices=("status", "once", "serve"))
    adapters = parser.add_mutually_exclusive_group()
    adapters.add_argument("--test-adapter", action="store_true")
    adapters.add_argument("--telegram", action="store_true")
    args = parser.parse_args()
    settings = Settings()
    engine = create_engine(settings.database_url, hide_parameters=True)
    stop = Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    try:
        if args.command == "status":
            with engine.connect() as db:
                print(
                    json.dumps(
                        dict(
                            db.execute(
                                select(DigestRun.status, func.count()).group_by(
                                    DigestRun.status
                                )
                            ).all()
                        )
                    )
                )
            return
        if not args.test_adapter and not args.telegram:
            parser.error(
                "No transport configured. --test-adapter requires APP_ENV=test and a *_test database"
            )
        if args.telegram:
            from app.telegram_bot.config import BotConfig
            from app.telegram_bot.transport import TelegramAdapter

            adapter = TelegramAdapter(engine, BotConfig.load(settings))
        else:
            adapter = RecordingAdapter(engine, app_env=settings.app_env)
        while not stop.is_set():
            try:
                print(json.dumps(tick(engine, adapter)), flush=True)
            except Exception as error:
                print(
                    json.dumps(
                        {"event": "delivery_unavailable", "error": type(error).__name__}
                    ),
                    flush=True,
                )
                if args.command == "once":
                    raise SystemExit(1) from None
            if args.command == "once":
                return
            stop.wait(30)
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
