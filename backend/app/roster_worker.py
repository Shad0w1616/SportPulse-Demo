"""Daily complete roster refresh with persistent state and atomic imports."""

import argparse
import json
import signal
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from threading import Event
from time import sleep
from zoneinfo import ZoneInfo

from sqlalchemy import create_engine, func, select, update
from sqlalchemy.dialects.postgresql import insert

from app.core.config import Settings
from app.models import RosterRefreshState
from app.news.source import CollectorError
from app.news.transport import fetch
from app.roster_source import collect_mobile
from app.rosters import SOURCE_KEY, import_rosters

INTERVAL = timedelta(days=1)
LOCK = 91118012


def next_daily_run(now):
    local = now.astimezone(ZoneInfo("Europe/Moscow"))
    target = datetime.combine(local.date(), time(4), tzinfo=local.tzinfo)
    if target <= local:
        target += timedelta(days=1)
    return target.astimezone(UTC)


def refresh(
    engine,
    path=None,
    *,
    app_env,
    network=False,
    interval=INTERVAL,
    clock=lambda: datetime.now(UTC),
    request=fetch,
    pause=sleep,
    sport="hockey",
    force=False,
    daily=False,
):
    if app_env not in {"staging", "production", "demo", "test"} or (
        network and (app_env not in {"staging", "production"} or sport != "hockey")
    ):
        raise ValueError(
            "Roster refresh requires a supported environment; network collection requires staging or production"
        )
    if not timedelta(hours=12) <= interval <= timedelta(days=7):
        raise ValueError("Roster interval must be between 12 hours and 7 days")
    now = clock()
    next_check = next_daily_run(now) if daily else now + interval
    with engine.connect() as lock:
        if not lock.scalar(select(func.pg_try_advisory_lock(LOCK))):
            return {"status": "busy"}
        lock.commit()
        try:
            with engine.begin() as db:
                state = (
                    db.execute(
                        select(RosterRefreshState.__table__).where(
                            RosterRefreshState.source_key == SOURCE_KEY
                        )
                    )
                    .mappings()
                    .one_or_none()
                )
                if (
                    state
                    and state["next_check_at"]
                    and state["next_check_at"] > now
                    and (
                        not force
                        or state["last_error"]
                        in {
                            "roster_api_http_429",
                            "robots_http_429",
                            "roster_api_http_503",
                            "robots_http_503",
                        }
                    )
                ):
                    return {
                        "status": "rate_limited" if force else "deferred",
                        "next_check_at": state["next_check_at"].isoformat(),
                    }
                db.execute(
                    insert(RosterRefreshState)
                    .values(
                        source_key=SOURCE_KEY,
                        status="running",
                        last_checked_at=now,
                        next_check_at=next_check,
                    )
                    .on_conflict_do_update(
                        index_elements=["source_key"],
                        set_={
                            "status": "running",
                            "last_checked_at": now,
                            "next_check_at": next_check,
                        },
                    )
                )
            result = {"changed": False}
            try:
                if network:
                    payload = collect_mobile(request=request, clock=clock, pause=pause)
                else:
                    if path is None:
                        raise ValueError("Offline import requires --file")
                    file = Path(path)
                    if file.stat().st_size > 2_000_000:
                        raise ValueError("Roster file too large")
                    payload = file.read_bytes()
                result = import_rosters(engine, payload, app_env=app_env, sport=sport)
                if network:
                    result["reconciliation"] = json.loads(payload).get(
                        "reconciliation", {}
                    )
                with engine.begin() as db:
                    db.execute(
                        update(RosterRefreshState)
                        .where(RosterRefreshState.source_key == SOURCE_KEY)
                        .values(
                            status="ok",
                            last_success_at=clock(),
                            last_error=None,
                            resolution_pending=True
                            if result["changed"]
                            else RosterRefreshState.resolution_pending,
                        )
                    )
                return {"status": "ok", **result}
            except Exception as error:
                code = (
                    str(error)
                    if isinstance(error, CollectorError)
                    else type(error).__name__
                )
                with engine.begin() as db:
                    next_at = max(
                        now + timedelta(hours=1), getattr(error, "retry_at", now)
                    )
                    db.execute(
                        update(RosterRefreshState)
                        .where(RosterRefreshState.source_key == SOURCE_KEY)
                        .values(
                            status="error",
                            last_error=code,
                            next_check_at=next_at,
                            resolution_pending=True
                            if result["changed"]
                            else RosterRefreshState.resolution_pending,
                        )
                    )
                return {"status": "error", "error": code, "changed": result["changed"]}
        finally:
            lock.execute(select(func.pg_advisory_unlock(LOCK)))
            lock.commit()


def refresh_news(engine, sport, app_env):
    from app.models import NewsPublication
    from app.news.access import NewsAudience, publication_allowed
    from app.news.resolve import resolve_publications

    with engine.connect() as db:
        pending = db.scalar(
            select(RosterRefreshState.resolution_pending).where(
                RosterRefreshState.source_key == SOURCE_KEY
            )
        )
        if not pending:
            return 0
        ids = db.scalars(
            select(NewsPublication.id).where(
                NewsPublication.local_only.is_(True),
                publication_allowed(NewsPublication.__table__, NewsAudience.MEMBER),
            )
        ).all()
    processed = 0
    for offset in range(0, len(ids), 1000):
        processed += len(
            resolve_publications(
                engine,
                sport,
                app_env=app_env,
                limit=1000,
                revisit_ids=set(ids[offset : offset + 1000]),
            )
        )
    with engine.begin() as db:
        db.execute(
            update(RosterRefreshState)
            .where(RosterRefreshState.source_key == SOURCE_KEY)
            .values(resolution_pending=False)
        )
    return processed


def main():
    parser = argparse.ArgumentParser(
        description="Daily complete roster refresh from the KHL mobile JSON service"
    )
    parser.add_argument("command", choices=["once", "serve", "status"])
    parser.add_argument("--file", default=None)
    parser.add_argument("--network", action="store_true")
    parser.add_argument("--sport", default="hockey")
    parser.add_argument("--hours", type=int, default=24)
    parser.add_argument(
        "--daily",
        action="store_true",
        help="Use the daily 04:00 Europe/Moscow calendar",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Run a scheduled/manual job now; provider Retry-After still applies",
    )
    args = parser.parse_args()
    settings = Settings()
    if settings.app_env not in {"staging", "production", "test", "demo"}:
        parser.error("Roster worker requires a supported environment")
    if not 12 <= args.hours <= 168:
        parser.error("Refresh interval must be between 12 and 168 hours")
    if args.network and (
        settings.app_env not in {"staging", "production"} or args.sport != "hockey"
    ):
        parser.error(
            "KHL network collection is restricted to hockey member-data collection"
        )
    engine = create_engine(settings.database_url, hide_parameters=True)
    stopped = Event()
    signal.signal(signal.SIGTERM, lambda *_: stopped.set())
    signal.signal(signal.SIGINT, lambda *_: stopped.set())
    try:
        if args.command == "status":
            with engine.connect() as db:
                rows = db.execute(select(RosterRefreshState.__table__)).mappings().all()
                print(json.dumps([dict(row) for row in rows], default=str))
            return
        while not stopped.is_set():
            try:
                result = refresh(
                    engine,
                    args.file,
                    app_env=settings.app_env,
                    network=args.network,
                    interval=timedelta(hours=args.hours),
                    sport=args.sport,
                    force=args.force,
                    daily=args.daily,
                )
                result["resolved_news"] = refresh_news(
                    engine, args.sport, settings.app_env
                )
                print(json.dumps(result), flush=True)
            except Exception as error:
                print(
                    json.dumps({"status": "error", "error": type(error).__name__}),
                    flush=True,
                )
                if args.command == "once":
                    raise SystemExit(1) from None
            if args.command == "once":
                raise SystemExit(0 if result["status"] in {"ok", "deferred"} else 1)
            stopped.wait(60)
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
