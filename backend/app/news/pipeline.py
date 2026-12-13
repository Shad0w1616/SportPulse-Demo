import argparse
import json
import re
import signal
from collections import Counter
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event
from time import sleep

from pydantic import TypeAdapter, ValidationError
from sqlalchemy import Engine, create_engine, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError

from app.core.config import Settings
from app.models import NewsCollectorState, NewsPipelineTask, NewsSource
from app.news.collector import CollectionResult, collect_fixture, collect_sources
from app.news.pipeline_status import pipeline_status
from app.news.resolve import resolve_publications
from app.news.source import CollectorError, SourceConfig
from app.news.stories import group_publications
from app.news.telegram import telegram_sources

TASKS = NewsPipelineTask.__table__
REVIEW_AFTER = 3
_LOCK = 78474975


def _utcnow() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True)
class Outcome:
    state: str = "ok"
    counters: dict[str, int] = field(default_factory=dict)
    error: str | None = None
    next_at: datetime | None = None


def _collected(result: CollectionResult, next_at: datetime | None = None) -> Outcome:
    counters = {
        "stored": result.stored,
        "duplicate": result.duplicate,
        "rejected": result.rejected,
        f"poll_{result.outcome}": 1,
    }
    if result.outcome in {"failed", "circuit_open", "partial"}:
        return Outcome("retry", counters, result.reason or result.outcome, next_at)
    if result.outcome == "disabled":
        return Outcome("disabled", counters)
    if result.outcome in {"deferred", "busy"}:
        return Outcome("deferred", counters, next_at=next_at)
    return Outcome(counters=counters, next_at=next_at)


class Pipeline:
    def __init__(
        self,
        engine: Engine,
        sport: str,
        *,
        app_env: str,
        fixtures: tuple[Path, ...] = (),
        sources: tuple[SourceConfig, ...] = (),
        allow_network: bool = False,
        limit: int = 100,
        clock: Callable[[], datetime] = _utcnow,
    ):
        self.synthetic = app_env in {"demo", "test"}
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,99}", sport):
            raise ValueError("Invalid catalog sport slug")
        if not 1 <= limit <= 1000:
            raise ValueError("Limit must be between 1 and 1000")
        if fixtures and not self.synthetic:
            raise ValueError("Fixtures require APP_ENV=demo or APP_ENV=test")
        if allow_network and (self.synthetic or not sources):
            raise ValueError(
                "Live collection requires a source file and a non-demo environment"
            )
        if any(
            not re.fullmatch(r"[\w.-]{1,120}", path.name, re.ASCII) for path in fixtures
        ):
            raise ValueError(
                "Fixture filenames must use letters, digits, dots, dashes or underscores"
            )
        if len({path.name for path in fixtures}) != len(fixtures) or len(
            {source.slug for source in sources}
        ) != len(sources):
            raise ValueError("Fixture names and source slugs must be unique")
        self.engine = engine
        self.sport = sport
        self.app_env = app_env
        self.fixtures = fixtures
        self.sources = sources
        self.allow_network = allow_network
        self.limit = limit
        self.clock = clock

    @contextmanager
    def _lock(self):
        # Session lock covers commits between stages and is released by PostgreSQL
        # if the process dies. Stage transactions use their normal connections.
        key = _LOCK + int(self.synthetic)
        with self.engine.connect() as lock_db:
            acquired = lock_db.scalar(select(func.pg_try_advisory_lock(key)))
            lock_db.commit()
            try:
                yield acquired
            finally:
                if acquired:
                    try:
                        lock_db.execute(select(func.pg_advisory_unlock(key)))
                    except SQLAlchemyError:
                        lock_db.invalidate()
                        raise

    def _source(self, source: SourceConfig) -> Outcome:
        if (
            source.adapter == "telegram"
            and self.allow_network
            and source.allows_fetch(
                allow_local=self.app_env in {"staging", "production"}
            )
        ):
            sleep(0.75)
        [result] = collect_sources(
            self.engine,
            [source],
            allow_network=self.allow_network,
            clock=self.clock,
            allow_local=self.app_env in {"staging", "production"},
        )
        next_at = None
        if result.outcome not in {"disabled", "busy"}:
            with self.engine.connect() as db:
                next_at = db.scalar(
                    select(NewsCollectorState.next_poll_at)
                    .join(NewsSource, NewsSource.id == NewsCollectorState.source_id)
                    .where(NewsSource.slug == source.slug)
                )
        return _collected(result, next_at)

    def _resolve(self) -> Outcome:
        rows = resolve_publications(
            self.engine, self.sport, app_env=self.app_env, limit=self.limit
        )
        counts = Counter(row["status"].lower() for row in rows)
        return Outcome(counters={"processed": len(rows), **counts})

    def _group(self) -> Outcome:
        rows = group_publications(
            self.engine, self.sport, app_env=self.app_env, limit=self.limit
        )
        return Outcome(
            counters={
                "processed": len(rows),
                "duplicate": sum(row["duplicate_of_id"] is not None for row in rows),
            }
        )

    def _run_step(
        self,
        key: str,
        operation: Callable[[], Outcome],
        *,
        replay: bool,
        poll_reservation: float | None = None,
    ) -> dict:
        where = (TASKS.c.is_synthetic == self.synthetic, TASKS.c.task_key == key)
        now = self.clock()
        reserved_until = (
            now + timedelta(seconds=poll_reservation) if poll_reservation else None
        )
        with self.engine.begin() as db:
            previous = db.execute(select(TASKS).where(*where)).mappings().one_or_none()
            due = previous["next_attempt_at"] if previous else None
            waiting = due is not None and due > now
            if waiting and key.startswith("source:") and replay:
                return {
                    "task": key,
                    "status": "deferred",
                    "skipped": True,
                    "next_attempt_at": due,
                }
            if previous and not replay and (previous["status"] == "review" or waiting):
                return {
                    "task": key,
                    "status": previous["status"],
                    "skipped": True,
                    "next_attempt_at": due,
                }
            failures = previous["failures"] if previous and not replay else 0
            attempts = previous["attempts"] + 1 if previous else 1
            recovered = bool(previous and previous["status"] == "running")
            db.execute(
                insert(TASKS)
                .values(
                    is_synthetic=self.synthetic,
                    task_key=key,
                    status="running",
                    attempts=attempts,
                    failures=failures,
                    started_at=now,
                    next_attempt_at=reserved_until,
                    last_result={},
                    totals={},
                )
                .on_conflict_do_update(
                    index_elements=["is_synthetic", "task_key"],
                    set_=dict(
                        status="running",
                        attempts=attempts,
                        failures=failures,
                        started_at=now,
                        finished_at=None,
                        next_attempt_at=reserved_until,
                    ),
                )
            )

        try:
            outcome = operation()
        except Exception as error:
            # Provider payloads, local paths and connection details stay out of logs.
            reason = (
                str(error)
                if isinstance(error, CollectorError)
                else type(error).__name__
            )
            outcome = Outcome("retry", {"errors": 1}, reason)
        finished = self.clock()
        counters = Counter(previous["totals"] if previous else {})
        counters.update(outcome.counters)
        if recovered:
            counters["interrupted"] += 1
        state, next_at, error = outcome.state, outcome.next_at, outcome.error
        last_success = previous["last_success_at"] if previous else None
        if state == "retry":
            failures += 1
            state = "review" if failures >= REVIEW_AFTER else "retry"
            backoff = finished + timedelta(seconds=min(5 * 2 ** (failures - 1), 900))
            # If the collector couldn't persist its own schedule, the last request
            # may still have reached the provider before the exception.
            next_at = max(backoff, next_at or reserved_until or backoff)
        elif state == "deferred":
            error = previous["last_error"] if previous else None
        else:
            failures = 0
            if state == "ok":
                last_success = finished
        with self.engine.begin() as db:
            db.execute(
                update(TASKS)
                .where(*where)
                .values(
                    status=state,
                    failures=failures,
                    finished_at=finished,
                    last_success_at=last_success,
                    next_attempt_at=next_at,
                    last_error=error,
                    last_result=outcome.counters,
                    totals=dict(counters),
                )
            )
        return {
            "task": key,
            "status": state,
            "attempt": attempts,
            "recovered": recovered,
            "error": error,
            "counters": outcome.counters,
            "next_attempt_at": next_at,
            "duration_seconds": max(0, (finished - now).total_seconds()),
        }

    def run(self, *, replay: str | None = None, stop: Event | None = None) -> dict:
        reservations = {
            f"source:{source.slug}": source.interval_seconds + source.timeout_seconds
            for source in self.sources
            if self.allow_network
            and source.allows_fetch(
                allow_local=self.app_env in {"staging", "production"}
            )
        }
        steps = {
            f"fixture:{path.name}": lambda path=path: _collected(
                collect_fixture(self.engine, path, app_env=self.app_env)
            )
            for path in self.fixtures
        }
        steps.update(
            {
                f"source:{source.slug}": lambda source=source: self._source(source)
                for source in self.sources
            }
        )
        steps[f"resolve:{self.sport}"] = self._resolve
        steps[f"group:{self.sport}"] = self._group
        if replay is not None:
            if replay not in steps:
                raise ValueError(
                    "Unknown task. Supply the fixture or source configuration used by the worker."
                )
            steps = {replay: steps[replay]}

        with self._lock() as acquired:
            if not acquired:
                return {"status": "busy", "steps": []}
            results = []
            telegram_keys = tuple(
                f"source:{source.slug}"
                for source in self.sources
                if source.adapter == "telegram"
            )
            telegram_due = None
            if telegram_keys:
                with self.engine.connect() as db:
                    telegram_due = db.scalar(
                        select(func.max(TASKS.c.next_attempt_at)).where(
                            TASKS.c.is_synthetic == self.synthetic,
                            TASKS.c.task_key.in_(telegram_keys),
                            TASKS.c.last_error == "http_429",
                        )
                    )
            for key, step in steps.items():
                if stop is not None and stop.is_set():
                    return {"status": "stopped", "steps": results}
                if (
                    key in telegram_keys
                    and telegram_due
                    and self.clock() < telegram_due
                ):
                    results.append(
                        {
                            "task": key,
                            "status": "deferred",
                            "skipped": True,
                            "next_attempt_at": telegram_due,
                            "reason": "telegram_rate_limit",
                        }
                    )
                    continue
                result = self._run_step(
                    key,
                    step,
                    replay=replay is not None,
                    poll_reservation=reservations.get(key),
                )
                results.append(result)
                if key in telegram_keys and result.get("error") == "http_429":
                    telegram_due = result["next_attempt_at"]
        status = (
            "degraded"
            if any(result["status"] in {"retry", "review"} for result in results)
            else "ok"
        )
        return {"status": status, "steps": results}


def _emit(event: str, result: dict) -> None:
    print(
        json.dumps({"event": event, **result}, default=str, ensure_ascii=False),
        flush=True,
    )


def _serve(pipeline: Pipeline, interval: int) -> None:
    stopped = Event()

    def stop(*_args):
        stopped.set()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    while not stopped.is_set():
        try:
            _emit("pipeline_cycle", pipeline.run(stop=stopped))
        except SQLAlchemyError:
            _emit("pipeline_unavailable", {"error": "database_error"})
        stopped.wait(interval)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Operate the SportsPulse news pipeline"
    )
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("run", "serve", "status", "replay"):
        command = commands.add_parser(name)
        command.add_argument("--sport", required=True)
        if name != "status":
            command.add_argument("--fixture", action="append", type=Path, default=[])
            command.add_argument(
                "--sources", type=Path, help="JSON source registry for this worker"
            )
            command.add_argument("--allow-network", action="store_true")
            command.add_argument(
                "--telegram",
                action="store_true",
                help="Use the local KHL Telegram pool",
            )
            command.add_argument("--limit", type=int, default=100)
        if name == "serve":
            command.add_argument("--interval", type=int, default=30)
        if name == "replay":
            command.add_argument("--task", required=True)
    args = parser.parse_args()
    settings = Settings()
    engine = create_engine(
        settings.database_url, connect_args={"connect_timeout": 3}, hide_parameters=True
    )
    try:
        if args.command == "status":
            _emit(
                "pipeline_status",
                pipeline_status(engine, args.sport, app_env=settings.app_env),
            )
            return 0
        sources = (
            TypeAdapter(list[SourceConfig]).validate_json(args.sources.read_bytes())
            if args.sources
            else []
        )
        if args.telegram:
            if (
                settings.app_env not in {"staging", "production"}
                or args.sport != "hockey"
            ):
                raise ValueError(
                    "Telegram KHL pool requires APP_ENV=staging or production and --sport hockey"
                )
            sources.extend(telegram_sources())
        pipeline = Pipeline(
            engine,
            args.sport,
            app_env=settings.app_env,
            fixtures=tuple(args.fixture),
            sources=tuple(sources),
            allow_network=args.allow_network,
            limit=args.limit,
        )
        if args.command == "serve":
            if not 1 <= args.interval <= 3600:
                raise ValueError("Interval must be between 1 and 3600 seconds")
            _serve(pipeline, args.interval)
            return 0
        report = pipeline.run(replay=getattr(args, "task", None))
        _emit("pipeline_cycle", report)
        return int(report["status"] == "degraded")
    except (OSError, ValidationError):
        parser.exit(2, "Could not read or validate the source configuration.\n")
    except ValueError as error:
        parser.exit(2, f"{error}\n")
    except SQLAlchemyError:
        parser.exit(2, "Check PostgreSQL and run alembic upgrade head.\n")
    finally:
        engine.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
