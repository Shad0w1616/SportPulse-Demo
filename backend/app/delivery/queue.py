"""Short PostgreSQL transactions around an external adapter call."""

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import uuid4

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app.delivery.schedule import MAX_DELAY, channel_ready, utc
from app.models import (
    DeliveryAttempt,
    DigestEntry,
    DigestRun,
    NewsSource,
    NewsStoryPublication,
    NotificationPreference,
    User,
)
from app.news.access import NewsAudience
from app.news.personal_feed import admitted
from app.news.stories import _STORY_LOCK

LEASE = timedelta(minutes=2)
MAX_ATTEMPTS = 5


@dataclass(frozen=True)
class Claim:
    run_id: int
    user_id: int
    token: str


@dataclass(frozen=True)
class Prepared:
    claim: Claim
    attempt_id: int


@dataclass(frozen=True)
class Result:
    # retry means definitely not accepted; ambiguous results must use unknown.
    outcome: str
    retry_after: datetime | None = None


def _end(db, run, status, now, code=None):
    run.status, run.completed_at, run.error_code = status, now, code
    run.lease_token = run.lease_until = None
    if status not in {"sent", "review"}:
        db.execute(delete(DigestEntry).where(DigestEntry.run_id == run.id))


def claim_next(engine, now: datetime, *, channels=None) -> Claim | None:
    now = utc(now)
    with Session(engine) as db, db.begin():
        expired = db.scalars(
            select(DigestRun)
            .where(DigestRun.status == "leased", DigestRun.lease_until <= now)
            .where(True if channels is None else DigestRun.channel.in_(channels))
            .order_by(DigestRun.id)
            .with_for_update(skip_locked=True)
            .limit(100)
        ).all()
        for run in expired:
            attempts = db.scalars(
                select(DeliveryAttempt).where(
                    DeliveryAttempt.run_id == run.id,
                    DeliveryAttempt.status.in_(("prepared", "sending")),
                )
            ).all()
            ambiguous = any(item.status == "sending" for item in attempts)
            for item in attempts:
                item.status = "unknown" if item.status == "sending" else "cancelled"
                item.error_code, item.finished_at = "lease_expired", now
            if ambiguous:
                _end(db, run, "review", now, "lease_expired")
            else:
                run.status, run.next_attempt_at = "retry", now
                run.lease_token = run.lease_until = None
        db.flush()
        run = db.scalar(
            select(DigestRun)
            .where(
                DigestRun.status.in_(("pending", "retry")),
                DigestRun.next_attempt_at <= now,
            )
            .where(True if channels is None else DigestRun.channel.in_(channels))
            .order_by(DigestRun.scheduled_at, DigestRun.id)
            .with_for_update(skip_locked=True)
            .limit(1)
        )
        if run is None:
            return None
        run.status, run.lease_token, run.lease_until = (
            "leased",
            str(uuid4()),
            now + LEASE,
        )
        return Claim(run.id, run.user_id, run.lease_token)


def _locked(db, claim, now):
    # Same owner-first order as preferences, unsubscribe and account deletion.
    user = db.get(User, claim.user_id, with_for_update=True)
    run = db.get(DigestRun, claim.run_id, with_for_update=True)
    if (
        not user
        or not run
        or run.user_id != claim.user_id
        or run.status != "leased"
        or run.lease_token != claim.token
        or run.lease_until <= now
    ):
        return None, None
    return user, run


def _ready(db, user, run, now):
    preference = db.get(NotificationPreference, user.id)
    if not channel_ready(
        user,
        preference,
        run.channel,
        db=db,
        bot_key=run.bot_key,
        recipient_version=run.recipient_version,
    ):
        _end(db, run, "cancelled", now, "channel_unavailable")
        return False
    if preference.updated_at > run.scheduled_at:
        _end(db, run, "cancelled", now, "preferences_changed")
        return False
    if now >= run.scheduled_at + MAX_DELAY:
        _end(db, run, "expired", now, "expired")
        return False
    return True


def _eligible(db, run):
    members = admitted(NewsAudience.DELIVERY, run.user_id)
    # Receipts follow publication IDs through merge/split/undo. Pending and
    # ambiguous reservations also block a second run from sending that story.
    blocked = (
        select(NewsStoryPublication.story_id)
        .join(
            DigestEntry,
            DigestEntry.publication_id == NewsStoryPublication.publication_id,
        )
        .where(
            DigestEntry.user_id == run.user_id,
            DigestEntry.channel == run.channel,
            DigestEntry.run_id != run.id,
        )
    )
    return (
        db.execute(
            select(members, NewsSource.name.label("source_name"))
            .join(NewsSource, NewsSource.id == members.c.source_id)
            .where(
                members.c.published_at >= run.window_start,
                members.c.published_at < run.window_end,
                ~members.c.story_id.in_(blocked),
            )
            .order_by(members.c.published_at, members.c.id)
        )
        .mappings()
        .all()
    )


def _reserve(db, run, rows):
    db.execute(delete(DigestEntry).where(DigestEntry.run_id == run.id))
    for publication_id in {row["id"] for row in rows}:
        db.add(
            DigestEntry(
                user_id=run.user_id,
                channel=run.channel,
                publication_id=publication_id,
                run_id=run.id,
            )
        )


def prepare(engine, claim: Claim, now: datetime) -> Prepared | None:
    now = utc(now)
    with Session(engine) as db, db.begin():
        user, run = _locked(db, claim, now)
        if run is None:
            return None
        existing = db.scalar(
            select(DeliveryAttempt).where(
                DeliveryAttempt.run_id == run.id,
                DeliveryAttempt.lease_token == claim.token,
            )
        )
        if existing:
            return (
                Prepared(claim, existing.id) if existing.status == "prepared" else None
            )
        if not _ready(db, user, run, now):
            return None
        if run.attempt_count >= MAX_ATTEMPTS:
            _end(db, run, "failed", now, "attempt_limit")
            return None
        db.execute(select(func.pg_advisory_xact_lock(_STORY_LOCK)))
        rows = [] if run.link_origin else _eligible(db, run)
        if not rows and not run.link_origin:
            _end(db, run, "empty", now)
            return None
        _reserve(db, run, rows)
        run.attempt_count += 1
        attempt = DeliveryAttempt(
            run_id=run.id,
            number=run.attempt_count,
            lease_token=claim.token,
            status="prepared",
            started_at=now,
        )
        db.add(attempt)
        db.flush()
        return Prepared(claim, attempt.id)


def authorize(engine, prepared: Prepared, now: datetime):
    """Rebuild content and recheck every grant/subscription immediately before I/O."""
    now = utc(now)
    with Session(engine) as db, db.begin():
        user, run = _locked(db, prepared.claim, now)
        attempt = db.get(DeliveryAttempt, prepared.attempt_id)
        if run is None:
            return None
        if (
            not attempt
            or attempt.run_id != run.id
            or attempt.lease_token != prepared.claim.token
            or attempt.status != "prepared"
        ):
            return None
        if not _ready(db, user, run, now):
            attempt.status, attempt.finished_at, attempt.error_code = (
                "cancelled",
                now,
                run.error_code,
            )
            return None
        db.execute(select(func.pg_advisory_xact_lock(_STORY_LOCK)))
        rows = [] if run.link_origin else _eligible(db, run)
        if not rows and not run.link_origin:
            attempt.status, attempt.finished_at, attempt.error_code = (
                "cancelled",
                now,
                "content_withdrawn",
            )
            _end(db, run, "cancelled", now, "content_withdrawn")
            return None
        _reserve(db, run, rows)
        stories = {}
        for row in rows:
            posts = stories.setdefault(row["story_id"], [])
            if not any(post["id"] == row["id"] for post in posts):
                posts.append(
                    {
                        "id": row["id"],
                        "headline": row["headline"],
                        "url": row["original_url"],
                        "published_at": row["published_at"].isoformat(),
                        "timestamp_kind": row["timestamp_kind"],
                        "source": row["source_name"],
                    }
                )
        payload = {
            "run_id": run.id,
            "recipient_id": user.id,
            "channel": run.channel,
            "idempotency_key": run.idempotency_key,
            "items": [
                {"id": key, "publications": posts} for key, posts in stories.items()
            ],
        }
        if run.channel == "telegram":
            payload.update(
                bot_key=run.bot_key,
                recipient_version=run.recipient_version,
                lease_token=run.lease_token,
            )
        if run.link_origin:
            payload.update(
                link_origin=run.link_origin,
                window_start=run.window_start.isoformat(),
                window_end=run.window_end.isoformat(),
            )
        attempt.payload_hash = hashlib.sha256(
            json.dumps(payload, sort_keys=True).encode()
        ).hexdigest()
        attempt.status = "sending"
        return payload


def finish(engine, prepared: Prepared, result: Result, now: datetime):
    now = utc(now)
    with Session(engine) as db, db.begin():
        run = db.get(DigestRun, prepared.claim.run_id, with_for_update=True)
        attempt = db.get(DeliveryAttempt, prepared.attempt_id)
        if (
            not run
            or not attempt
            or run.user_id != prepared.claim.user_id
            or run.status != "leased"
            or run.lease_token != prepared.claim.token
            or attempt.status != "sending"
            or attempt.run_id != run.id
            or attempt.lease_token != prepared.claim.token
        ):
            return False  # expired lease/recovery/deleted account: stale worker cannot overwrite
        attempt.finished_at = now
        if result.outcome == "sent":
            attempt.status = "sent"
            _end(db, run, "sent", now)
        elif result.outcome == "retry":
            attempt.status, attempt.error_code = "retry", "temporary_failure"
            next_at = now + timedelta(
                seconds=min(3600, 60 * 2 ** (run.attempt_count - 1))
            )
            if result.retry_after is not None:
                next_at = max(next_at, utc(result.retry_after))
            if run.attempt_count >= MAX_ATTEMPTS:
                _end(db, run, "failed", now, "attempt_limit")
            elif next_at >= run.scheduled_at + MAX_DELAY:
                _end(db, run, "expired", now, "expired")
            else:
                run.status, run.next_attempt_at, run.error_code = (
                    "retry",
                    next_at,
                    "temporary_failure",
                )
                run.lease_token = run.lease_until = None
        elif result.outcome == "failed":
            attempt.status, attempt.error_code = "failed", "permanent_failure"
            _end(db, run, "failed", now, "permanent_failure")
        else:
            attempt.status, attempt.error_code = "unknown", "unknown_outcome"
            _end(db, run, "review", now, "unknown_outcome")
        return True


def send_prepared(engine, prepared, adapter, clock):
    payload = authorize(engine, prepared, clock())
    if payload is None:
        return False
    # No open DB transaction/row locks during network I/O. An exception may
    # mean accepted-but-unacknowledged; never turn it into a blind retry.
    try:
        result = adapter.send(payload)
        if not isinstance(result, Result) or (
            result.retry_after is not None and result.retry_after.tzinfo is None
        ):
            result = Result("unknown")
    except Exception:
        result = Result("unknown")
    return finish(engine, prepared, result, clock())


def dispatch_one(engine, adapter, clock):
    claim = claim_next(engine, clock(), channels=getattr(adapter, "channels", None))
    if claim is None:
        return False
    prepared = prepare(engine, claim, clock())
    if prepared:
        send_prepared(engine, prepared, adapter, clock)
    return True
