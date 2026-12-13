import argparse
import hashlib
import json
import re
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from functools import partial
from pathlib import Path

from pydantic import TypeAdapter, ValidationError
from sqlalchemy import Connection, Engine, create_engine, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError

from app.core.config import Settings
from app.models import (
    NewsCollectorState,
    NewsPublication,
    NewsPublicationContent,
    NewsSource,
)
from app.news.content import validated_content
from app.news.feed import FeedAdapter
from app.news.source import (
    MAX_BODY_BYTES,
    CollectorError,
    NewsAdapter,
    ParsedPage,
    SourceConfig,
    source_url,
)
from app.news.telegram import TelegramAdapter
from app.news.transport import FeedResponse, fetch

_FEED = FeedAdapter()
_TELEGRAM = TelegramAdapter()
_FIXTURE_SOURCE = SourceConfig(
    slug="synthetic-feed-collector",
    name="SportsPulse synthetic feed",
    permission_ref="sportspulse-fixture",
    approval="LOCAL_ONLY",
    enabled=True,
    allow_store=True,
    allowed_hosts={"news.sportspulse.invalid"},
    endpoint="https://news.sportspulse.invalid/feed/",
    retain_summary=True,
)
_ETAG = re.compile(r'(?:W/)?"[!#-~]*"')


@dataclass(frozen=True)
class CollectionResult:
    source: str
    outcome: str
    stored: int = 0
    duplicate: int = 0
    rejected: int = 0
    reason: str | None = None


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _http_date(value: str | None) -> datetime | None:
    if not value or len(value) > 100 or not value.isascii() or not value.isprintable():
        return None
    try:
        date = parsedate_to_datetime(value)
        return date.astimezone(UTC) if date.utcoffset() is not None else None
    except (ValueError, OverflowError):
        return None


def _retry_after(value: str | None, now: datetime) -> datetime:
    if value and value.isascii() and value.isdecimal():
        seconds = value.lstrip("0")
        if len(seconds) > 12:
            return datetime.max.replace(tzinfo=UTC)
        try:
            return now + timedelta(seconds=int(seconds or "0"))
        except OverflowError:
            return datetime.max.replace(tzinfo=UTC)
    return _http_date(value) or now


def _registered_source(db: Connection, source: SourceConfig):
    table = NewsSource.__table__
    db.execute(
        insert(table)
        .values(
            slug=source.slug,
            name=source.name,
            license_note=source.permission_ref,
            approval=source.approval,
            allow_fetch=source.allow_fetch,
            allow_store=source.allow_store,
        )
        .on_conflict_do_nothing(index_elements=["slug"])
    )
    return (
        db.execute(select(table).where(table.c.slug == source.slug).with_for_update())
        .mappings()
        .one()
    )


def _store(
    db: Connection,
    source: SourceConfig,
    source_id: int,
    page: ParsedPage,
    now: datetime,
    origin: str,
    *,
    synthetic: bool,
    local_only: bool,
) -> CollectionResult:
    rows = [
        {
            **{
                key: value
                for key, value in asdict(publication).items()
                if key not in {"text", "attachments"}
            },
            "summary": publication.summary if source.retain_summary else None,
            "source_id": source_id,
            "retrieved_at": now,
            "origin": origin,
            "permission_ref": source.permission_ref,
            "is_synthetic": synthetic,
            "local_only": local_only,
        }
        for publication in page.publications
    ]
    stored = 0
    if rows:
        stored = len(
            db.scalars(
                insert(NewsPublication)
                .values(rows)
                .on_conflict_do_nothing()
                .returning(NewsPublication.id)
            ).all()
        )
        if source.retain_text:
            identifiers = dict(
                db.execute(
                    select(NewsPublication.canonical_url, NewsPublication.id).where(
                        NewsPublication.source_id == source_id,
                        NewsPublication.canonical_url.in_(
                            [row["canonical_url"] for row in rows]
                        ),
                    )
                ).all()
            )
            content_rows = {}
            for publication in page.publications:
                if (
                    publication.text is None
                    or publication.canonical_url not in identifiers
                ):
                    continue
                body, attachments = validated_content(
                    publication.text, publication.attachments
                )
                identifier = identifiers[publication.canonical_url]
                content_rows[identifier] = dict(
                    publication_id=identifiers[publication.canonical_url],
                    text=body,
                    attachments=attachments,
                    permission_ref=source.permission_ref,
                    retrieved_at=now,
                )
            if content_rows:
                # Re-polling enriches previously imported metadata without making
                # a duplicate publication or changing its read/subscription IDs.
                statement = insert(NewsPublicationContent).values(
                    list(content_rows.values())
                )
                db.execute(
                    statement.on_conflict_do_update(
                        index_elements=["publication_id"],
                        set_={
                            key: statement.excluded[key]
                            for key in (
                                "text",
                                "attachments",
                                "permission_ref",
                                "retrieved_at",
                            )
                        },
                    )
                )
    outcome = "partial" if page.rejected else "collected"
    return CollectionResult(
        source.slug, outcome, stored, len(rows) - stored, page.rejected
    )


def collect_fixture(engine: Engine, path: Path, *, app_env: str) -> CollectionResult:
    if app_env not in {"demo", "test"}:
        raise CollectorError("fixtures_require_demo_or_test")
    with path.open("rb") as file:
        page = _FEED.parse(file.read(MAX_BODY_BYTES + 1), _FIXTURE_SOURCE, None)
    with engine.begin() as db:
        registered = _registered_source(db, _FIXTURE_SOURCE)
        if (
            registered["approval"] not in {"LOCAL_ONLY", "APPROVED"}
            or not registered["allow_store"]
            or registered["license_note"] != _FIXTURE_SOURCE.permission_ref
        ):
            return CollectionResult(_FIXTURE_SOURCE.slug, "disabled")
        return _store(
            db,
            _FIXTURE_SOURCE,
            registered["id"],
            page,
            _utcnow(),
            f"fixture:{path.name}",
            synthetic=True,
            local_only=True,
        )


def _config_key(source: SourceConfig, adapter: NewsAdapter) -> str:
    parts = [
        adapter.key,
        adapter.accept,
        source.endpoint,
        source.permission_ref,
        source.retain_summary,
        source.retain_text,
        sorted(source.allowed_hosts),
    ]
    return hashlib.sha256(json.dumps(parts).encode("utf-8")).hexdigest()


def _failed(
    db: Connection,
    source: SourceConfig,
    source_id: int,
    failures: int,
    reason: str,
    now: datetime,
    retry_after: str | None,
) -> CollectionResult:
    failures = min(failures + 1, 10)
    circuit = failures >= source.circuit_failures
    delay = min(source.interval_seconds * 2 ** (failures - 1), 86400)
    if circuit:
        delay = max(delay, source.circuit_seconds)
    db.execute(
        update(NewsCollectorState)
        .where(NewsCollectorState.source_id == source_id)
        .values(
            failures=failures,
            next_poll_at=max(
                now + timedelta(seconds=delay), _retry_after(retry_after, now)
            ),
        )
    )
    return CollectionResult(
        source.slug, "circuit_open" if circuit else "failed", reason=reason
    )


def _collect(
    engine: Engine,
    source: SourceConfig,
    adapter: NewsAdapter,
    request: Callable[[SourceConfig, str, dict[str, str]], FeedResponse],
    clock: Callable[[], datetime],
    *,
    allow_local: bool,
) -> CollectionResult:
    with engine.begin() as db:
        acquired = db.scalar(
            text("SELECT pg_try_advisory_xact_lock(hashtextextended(:key, 0))"),
            {"key": f"sportspulse:news:{source.slug}"},
        )
        if not acquired:
            return CollectionResult(source.slug, "busy")
        registered = _registered_source(db, source)
        if (
            registered["approval"]
            not in ({"APPROVED", "LOCAL_ONLY"} if allow_local else {"APPROVED"})
            or not registered["allow_fetch"]
            or not registered["allow_store"]
            or registered["license_note"] != source.permission_ref
        ):
            return CollectionResult(source.slug, "disabled")
        source_id = registered["id"]
        config_key = _config_key(source, adapter)
        state = (
            db.execute(
                select(NewsCollectorState.__table__).where(
                    NewsCollectorState.source_id == source_id
                )
            )
            .mappings()
            .one_or_none()
        )
        if state and state["next_poll_at"] and state["next_poll_at"] > clock():
            return CollectionResult(source.slug, "deferred")
        if state is None:
            db.execute(
                insert(NewsCollectorState).values(
                    source_id=source_id, config_key=config_key, failures=0
                )
            )
        elif state["config_key"] != config_key:
            db.execute(
                update(NewsCollectorState)
                .where(NewsCollectorState.source_id == source_id)
                .values(
                    config_key=config_key, etag=None, last_modified=None, cursor=None
                )
            )
        same_config = state is not None and state["config_key"] == config_key
        cursor = state["cursor"] if same_config else None
        headers = {}
        # Provider cursors can move the request URL. Validators apply only to
        # a fixed feed endpoint with no pagination cursor.
        if same_config and cursor is None:
            if state["etag"]:
                headers["If-None-Match"] = state["etag"]
            if state["last_modified"]:
                headers["If-Modified-Since"] = state["last_modified"]

        retry_after = None
        try:
            url = source_url(adapter.request_url(source, cursor), source.allowed_hosts)
            if url != source.endpoint:
                headers = {}
            response = request(source, url, {"Accept": adapter.accept, **headers})
            now = clock()
            retry_after = response.headers.get("retry-after")
            values = dict(
                failures=0,
                next_poll_at=now + timedelta(seconds=source.interval_seconds),
            )
            if response.status == 304 and headers:
                result = CollectionResult(source.slug, "not_modified")
            elif response.status == 200:
                page = adapter.parse(response.body, source, cursor)
                if page.cursor is not None and (
                    "\x00" in page.cursor or len(page.cursor) > 1000
                ):
                    raise CollectorError("invalid_cursor")
                result = _store(
                    db,
                    source,
                    source_id,
                    page,
                    now,
                    source.endpoint,
                    synthetic=False,
                    local_only=allow_local,
                )
                if not page.rejected:
                    etag = response.headers.get("etag", "")
                    modified = response.headers.get("last-modified")
                    values.update(
                        cursor=page.cursor,
                        etag=etag
                        if url == source.endpoint
                        and len(etag) <= 512
                        and _ETAG.fullmatch(etag)
                        else None,
                        last_modified=modified
                        if url == source.endpoint and _http_date(modified)
                        else None,
                    )
                else:
                    values.update(etag=None, last_modified=None)
            elif 300 <= response.status < 400 and response.status != 304:
                raise CollectorError("redirect_blocked")
            else:
                raise CollectorError(f"http_{response.status}")
        except (CollectorError, ValueError) as error:
            reason = (
                str(error)
                if isinstance(error, CollectorError)
                else "invalid_request_url"
            )
            return _failed(
                db,
                source,
                source_id,
                state["failures"] if state else 0,
                reason,
                clock(),
                retry_after,
            )

        db.execute(
            update(NewsCollectorState)
            .where(NewsCollectorState.source_id == source_id)
            .values(**values)
        )
        return result


def collect_sources(
    engine: Engine,
    sources: Iterable[SourceConfig],
    *,
    allow_network: bool = False,
    allow_local: bool = False,
    adapter: NewsAdapter | None = None,
    request: Callable[[SourceConfig, str, dict[str, str]], FeedResponse] | None = None,
    clock: Callable[[], datetime] = _utcnow,
) -> list[CollectionResult]:
    results = []
    for source in sources:
        if (
            not allow_network
            or not source.allows_fetch(allow_local=allow_local)
            or not source.allows_store(allow_local=allow_local)
        ):
            results.append(CollectionResult(source.slug, "disabled"))
        elif source.slug == _FIXTURE_SOURCE.slug:
            results.append(
                CollectionResult(source.slug, "disabled", reason="reserved_source")
            )
        else:
            selected = adapter or (_TELEGRAM if source.adapter == "telegram" else _FEED)
            client = (
                request
                if request is not None
                else partial(fetch, allow_local=allow_local)
            )
            results.append(
                _collect(
                    engine, source, selected, client, clock, allow_local=allow_local
                )
            )
    return results


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Collect SportsPulse news publications"
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--fixture", type=Path)
    mode.add_argument("--sources", type=Path, help="Local JSON array of source configs")
    parser.add_argument("--allow-network", action="store_true")
    args = parser.parse_args()
    if args.fixture and args.allow_network:
        parser.error("--allow-network is only available with --sources")
    settings = Settings()
    engine = create_engine(settings.database_url, connect_args={"connect_timeout": 3})
    try:
        if args.fixture:
            results = [collect_fixture(engine, args.fixture, app_env=settings.app_env)]
        else:
            sources = TypeAdapter(list[SourceConfig]).validate_json(
                args.sources.read_bytes()
            )
            if len({source.slug for source in sources}) != len(sources):
                parser.exit(1, "Source slugs must be unique\n")
            results = collect_sources(engine, sources, allow_network=args.allow_network)
    except ValidationError:
        parser.exit(1, "Invalid source configuration\n")
    except CollectorError as error:
        parser.exit(1, f"{error}\n")
    except OSError:
        parser.exit(1, "Could not read input file\n")
    except SQLAlchemyError:
        parser.exit(1, "Could not persist collector results\n")
    finally:
        engine.dispose()
    print(json.dumps([asdict(result) for result in results], ensure_ascii=False))
    if any(
        result.outcome in {"failed", "circuit_open", "partial"} for result in results
    ):
        parser.exit(1)


if __name__ == "__main__":
    main()
