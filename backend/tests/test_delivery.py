import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, time, timedelta

import pytest
from alembic import command
from sqlalchemy import create_engine, delete, func, insert, inspect, select, update
from sqlalchemy.exc import IntegrityError
from test_news_navigation import NOW, add
from test_personal_feed import client as client
from test_personal_feed import data as data
from test_personal_feed import database as database
from test_personal_feed import event, follow

from app.delivery.adapters import RecordingAdapter
from app.delivery.queue import (
    LEASE,
    MAX_ATTEMPTS,
    Claim,
    Result,
    authorize,
    claim_next,
    dispatch_one,
    finish,
    prepare,
    send_prepared,
)
from app.delivery.schedule import enqueue_due, latest_due, wall_slot
from app.delivery.worker import tick
from app.models import (
    DeliveryAttempt,
    DigestEntry,
    DigestRun,
    NewsPublication,
    NewsPublicationResolution,
    NewsSource,
    NewsStoryPublication,
    NotificationPreference,
    Subscription,
    User,
)
from app.news.stories import review_stories

CLOCK = NOW + timedelta(hours=12)
API = "/api/v1/me/digest-runs"


def preferences(data, **values):
    with data.engine.begin() as db:
        db.execute(
            insert(NotificationPreference).values(
                user_id=data.users[0],
                email_enabled=True,
                local_time=time(9),
                timezone="UTC",
                updated_at=NOW - timedelta(days=2),
                **values,
            )
        )


def content(data, *, day=NOW):
    story, post, source = event(data, day=day, person=data.player)
    with data.engine.begin() as db:
        db.execute(
            update(NewsSource)
            .where(NewsSource.id == source)
            .values(approval="APPROVED", allow_delivery=True)
        )
        db.execute(
            update(NewsPublication)
            .where(NewsPublication.id == post)
            .values(local_only=False)
        )
    return story, post, source


def state(data):
    with data.engine.connect() as db:
        return (
            db.execute(select(DigestRun.__table__).order_by(DigestRun.id))
            .mappings()
            .all()
        )


def adapter(data, *outcomes):
    return RecordingAdapter(data.engine, app_env="test", outcomes=outcomes)


def setup(data, **kwargs):
    preferences(data, **kwargs)
    follow(data, team_id=data.red)
    return content(data)


def test_dst_gap_fold_and_aware_clock():
    assert wall_slot(date(2026, 3, 29), time(2, 30), "Europe/Berlin") == datetime(
        2026, 3, 29, 1, tzinfo=UTC
    )
    first = datetime(2026, 10, 25, 0, 30, tzinfo=UTC)
    assert wall_slot(date(2026, 10, 25), time(2, 30), "Europe/Berlin") == first
    assert (
        latest_due(
            datetime(2026, 10, 25, 1, 15, tzinfo=UTC), time(2, 30), "Europe/Berlin"
        )
        == first
    )
    with pytest.raises(ValueError):
        latest_due(datetime(2026, 11, 18), time(9), "UTC")
    with pytest.raises(ValueError):
        wall_slot(date(2026, 11, 18), time(9, 0, 1), "UTC")


def test_delivery_migration_roundtrip(disposable_database):
    engine, config = disposable_database
    try:
        command.upgrade(config, "0013")
        with engine.begin() as db:
            owner = add(db, User, email="fixture-delivery-migration@example.com")
            db.execute(insert(NotificationPreference).values(user_id=owner))
        command.upgrade(config, "head")
        command.check(config)
        assert {"digest_runs", "digest_entries", "delivery_attempts"} <= set(
            inspect(engine).get_table_names()
        )
        command.downgrade(config, "0013")
        with engine.connect() as db:
            assert (
                db.scalar(
                    select(NotificationPreference.period_hours).where(
                        NotificationPreference.user_id == owner
                    )
                )
                == 24
            )
        command.upgrade(config, "head")
        command.check(config)
    finally:
        command.downgrade(config, "base")


def test_schedule_concurrency_restart_and_non_overlapping_windows(data):
    preferences(data, period_hours=48)
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sum(pool.map(lambda _: enqueue_due(data.engine, CLOCK), range(2))) == 1
    first = state(data)[0]
    restarted = create_engine(data.engine.url)
    try:
        assert enqueue_due(restarted, CLOCK) == 0
        assert enqueue_due(restarted, CLOCK + timedelta(days=1)) == 1
    finally:
        restarted.dispose()
    second = state(data)[1]
    assert second["window_start"] == first["window_end"]
    assert second["window_end"] > second["window_start"]
    with pytest.raises(IntegrityError), data.engine.begin() as db:
        db.execute(
            insert(DigestRun).values(
                **{
                    key: value
                    for key, value in first.items()
                    if key not in {"id", "idempotency_key"}
                },
                idempotency_key="fictional-other-slot-key",
            )
        )


def test_timezone_change_and_batched_owners(data):
    preferences(data)
    assert enqueue_due(data.engine, CLOCK, batch_size=1) == 1
    first = state(data)[0]
    with data.engine.begin() as db:
        db.execute(
            update(NotificationPreference)
            .where(NotificationPreference.user_id == data.users[0])
            .values(timezone="Pacific/Kiritimati", local_time=time(0))
        )
    assert enqueue_due(data.engine, CLOCK) == 1
    second = state(data)[1]
    assert second["local_date"] == date(2026, 11, 19)
    assert second["window_start"] == first["window_end"]
    assert enqueue_due(data.engine, CLOCK) == 0
    with data.engine.begin() as db:
        db.execute(
            insert(NotificationPreference).values(
                user_id=data.users[1],
                email_enabled=True,
                local_time=time(9),
                updated_at=NOW - timedelta(days=2),
            )
        )
    assert enqueue_due(data.engine, CLOCK, batch_size=1) == 1
    assert len(state(data)) == 3


def test_tick_delivery_and_no_resend_after_restart(data):
    story, post, _ = setup(data)
    follow(data, person_id=data.player)
    follow(data, league_id=data.league)
    transport = adapter(data)
    result = tick(data.engine, transport, lambda: CLOCK)
    assert result == {"created": 1, "processed": 1}
    run = state(data)[0]
    assert run["status"] == "sent" and run["attempt_count"] == 1
    envelope = transport.accepted[run["idempotency_key"]]
    assert [item["id"] for item in envelope["items"]] == [story]
    assert envelope["items"][0]["publications"][0]["id"] == post
    assert envelope["items"][0]["publications"][0]["url"].startswith(
        "https://fixture.invalid/"
    )
    assert tick(data.engine, adapter(data), lambda: CLOCK) == {
        "created": 0,
        "processed": 0,
    }
    with data.engine.connect() as db:
        assert db.scalar(select(func.count()).select_from(DigestEntry)) == 1
        assert len(db.scalar(select(DeliveryAttempt.payload_hash))) == 64


def test_concurrent_claims_only_one_sender(data):
    setup(data)
    enqueue_due(data.engine, CLOCK)
    transport = adapter(data)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(
            pool.map(
                lambda _: dispatch_one(data.engine, transport, lambda: CLOCK), range(2)
            )
        )
    assert sum(results) == 1 and transport.calls == 1


def test_retry_after_and_restart_with_same_key(data):
    setup(data)
    retry_at = CLOCK + timedelta(minutes=5)
    refused = adapter(data, Result("retry", retry_at))
    tick(data.engine, refused, lambda: CLOCK)
    run = state(data)[0]
    assert run["status"] == "retry" and run["next_attempt_at"] == retry_at
    assert claim_next(data.engine, retry_at - timedelta(seconds=1)) is None
    accepted = adapter(data)
    assert dispatch_one(data.engine, accepted, lambda: retry_at)
    assert state(data)[0]["status"] == "sent"
    assert set(accepted.accepted) == {run["idempotency_key"]}
    with data.engine.connect() as db:
        attempts = db.execute(
            select(DeliveryAttempt.status, DeliveryAttempt.payload_hash).order_by(
                DeliveryAttempt.number
            )
        ).all()
    assert [row.status for row in attempts] == ["retry", "sent"]
    assert attempts[0].payload_hash == attempts[1].payload_hash


def test_retry_limit_and_expiration(data):
    setup(data)
    enqueue_due(data.engine, CLOCK)
    transport = adapter(data, *(Result("retry") for _ in range(MAX_ATTEMPTS)))
    clock = CLOCK
    for _ in range(MAX_ATTEMPTS):
        assert dispatch_one(data.engine, transport, lambda: clock)
        clock = state(data)[0]["next_attempt_at"]
    assert state(data)[0]["status"] == "failed"
    with data.engine.connect() as db:
        assert db.scalar(select(func.count()).select_from(DigestEntry)) == 0


@pytest.mark.parametrize("prepared_first", [False, True])
def test_expired_pre_send_lease_recovers_without_duplicate(data, prepared_first):
    setup(data)
    enqueue_due(data.engine, CLOCK)
    first = claim_next(data.engine, CLOCK)
    old = prepare(data.engine, first, CLOCK) if prepared_first else None
    now = CLOCK + LEASE + timedelta(seconds=1)
    second = claim_next(data.engine, now)
    assert second.run_id == first.run_id and second.token != first.token
    assert prepare(data.engine, first, now) is None
    transport = adapter(data)
    if old:
        assert not send_prepared(data.engine, old, transport, lambda: now)
    latest = prepare(data.engine, second, now)
    assert send_prepared(data.engine, latest, transport, lambda: now)
    assert transport.calls == 1


def test_expired_inflight_lease_is_review_and_stale_finish_fenced(data):
    setup(data)
    enqueue_due(data.engine, CLOCK)
    claimed = claim_next(data.engine, CLOCK)
    prepared = prepare(data.engine, claimed, CLOCK)
    payload = authorize(data.engine, prepared, CLOCK)
    transport = adapter(data)
    assert transport.send(payload).outcome == "sent"
    assert authorize(data.engine, prepared, CLOCK) is None
    assert claim_next(data.engine, CLOCK + LEASE + timedelta(seconds=1)) is None
    assert state(data)[0]["status"] == "review"
    assert len(transport.accepted) == 1
    assert not finish(
        data.engine, prepared, Result("sent"), CLOCK + LEASE + timedelta(seconds=2)
    )
    with data.engine.connect() as db:
        assert db.scalar(select(DeliveryAttempt.status)) == "unknown"
        assert db.scalar(select(func.count()).select_from(DigestEntry)) == 1


@pytest.mark.parametrize(
    "change",
    [
        "delivery",
        "store",
        "display",
        "hold",
        "permission",
        "local",
        "synthetic",
        "review",
        "unsubscribe",
        "disable",
    ],
)
def test_recheck_immediately_before_send(data, change):
    story, post, source = setup(data)
    enqueue_due(data.engine, CLOCK)
    prepared = prepare(data.engine, claim_next(data.engine, CLOCK), CLOCK)
    with data.engine.begin() as db:
        if change in {"delivery", "store", "display"}:
            db.execute(
                update(NewsSource)
                .where(NewsSource.id == source)
                .values(**{f"allow_{change}": False})
            )
        elif change == "hold":
            db.execute(
                update(NewsSource)
                .where(NewsSource.id == source)
                .values(approval="HOLD")
            )
        elif change == "permission":
            db.execute(
                update(NewsSource)
                .where(NewsSource.id == source)
                .values(license_note="different-fixture-grant")
            )
        elif change == "local":
            db.execute(
                update(NewsPublication)
                .where(NewsPublication.id == post)
                .values(local_only=True)
            )
        elif change == "synthetic":
            db.execute(
                update(NewsPublication)
                .where(NewsPublication.id == post)
                .values(is_synthetic=True)
            )
        elif change == "review":
            db.execute(
                update(NewsPublicationResolution)
                .where(NewsPublicationResolution.publication_id == post)
                .values(status="REVIEW_REQUIRED")
            )
        elif change == "unsubscribe":
            db.execute(
                delete(Subscription).where(Subscription.user_id == data.users[0])
            )
        else:
            db.execute(
                update(NotificationPreference)
                .where(NotificationPreference.user_id == data.users[0])
                .values(email_enabled=False)
            )
    transport = adapter(data)
    assert not send_prepared(data.engine, prepared, transport, lambda: CLOCK)
    assert transport.calls == 0 and state(data)[0]["status"] == "cancelled"
    with data.engine.connect() as db:
        assert db.scalar(select(func.count()).select_from(DigestEntry)) == 0


def test_downtime_only_recent_slot_and_empty_digest(data):
    setup(data)
    enqueue_due(data.engine, CLOCK)
    content(data, day=NOW + timedelta(days=7))
    transport = adapter(data)
    tick(data.engine, transport, lambda: CLOCK + timedelta(days=7))
    assert [row["status"] for row in state(data)] == ["expired", "sent"]
    assert transport.calls == 1


def test_empty_and_unsupported_channel(data):
    preferences(data)
    transport = adapter(data)
    tick(data.engine, transport, lambda: CLOCK)
    assert state(data)[0]["status"] == "empty" and transport.calls == 0
    with data.engine.begin() as db:
        db.execute(
            update(NotificationPreference).values(
                email_enabled=False, telegram_enabled=True
            )
        )
    assert enqueue_due(data.engine, CLOCK + timedelta(days=1)) == 0


def test_late_publication_does_not_reopen_completed_window(data):
    preferences(data)
    follow(data, team_id=data.red)
    tick(data.engine, adapter(data), lambda: CLOCK)
    _, late, _ = content(data)
    _, recent, _ = content(data, day=NOW + timedelta(days=1))
    transport = adapter(data)
    tick(data.engine, transport, lambda: CLOCK + timedelta(days=1))
    publications = [
        post["id"]
        for item in next(iter(transport.accepted.values()))["items"]
        for post in item["publications"]
    ]
    assert publications == [recent] and late not in publications


def test_adapter_io_holds_no_database_row_lock(data):
    setup(data)

    class LockCheckingAdapter:
        def send(self, payload):
            with data.engine.begin() as db:
                db.execute(
                    select(User.id)
                    .where(User.id == payload["recipient_id"])
                    .with_for_update(nowait=True)
                )
                db.execute(
                    select(DigestRun.id)
                    .where(DigestRun.id == payload["run_id"])
                    .with_for_update(nowait=True)
                )
            return Result("sent")

    tick(data.engine, LockCheckingAdapter(), lambda: CLOCK)
    assert state(data)[0]["status"] == "sent"


def test_unknown_adapter_result_retains_receipts_without_secrets(data):
    setup(data)

    class TimeoutAdapter:
        def send(self, payload):
            raise TimeoutError("fictional-sensitive-provider-response")

    tick(data.engine, TimeoutAdapter(), lambda: CLOCK)
    run = state(data)[0]
    assert run["status"] == "review" and run["error_code"] == "unknown_outcome"
    assert "fictional-sensitive" not in str(run)
    assert claim_next(data.engine, CLOCK + timedelta(hours=1)) is None


def test_merge_and_split_receipts_prevent_old_event_replay(data):
    first, old_post, _ = setup(data)
    tick(data.engine, adapter(data), lambda: CLOCK)
    second, new_post, _ = content(data, day=NOW + timedelta(days=1))
    review_stories(
        data.engine,
        "merge",
        first,
        app_env="production",
        actor="fixture",
        reason="same event",
        destination=second,
    )
    transport = adapter(data)
    tick(data.engine, transport, lambda: CLOCK + timedelta(days=1))
    assert state(data)[1]["status"] == "empty" and transport.calls == 0
    review_stories(
        data.engine,
        "split",
        second,
        app_env="production",
        actor="fixture",
        reason="different event",
        publications=(old_post,),
    )
    third, latest_post, _ = content(data, day=NOW + timedelta(days=2))
    with data.engine.begin() as db:
        db.execute(
            update(NewsStoryPublication)
            .where(NewsStoryPublication.publication_id == latest_post)
            .values(story_id=second)
        )
    tick(data.engine, transport, lambda: CLOCK + timedelta(days=2))
    assert state(data)[2]["status"] == "sent"
    assert [
        post["id"]
        for item in next(iter(transport.accepted.values()))["items"]
        for post in item["publications"]
    ] == [latest_post]


def test_owner_journal_and_account_deletion(data, client):
    setup(data)
    tick(data.engine, adapter(data), lambda: CLOCK)
    response = client.get(API)
    assert (
        response.status_code == 200 and response.headers["cache-control"] == "no-store"
    )
    run_id = response.json()["items"][0]["id"]
    detail = client.get(f"{API}/{run_id}").json()
    assert detail["attempts"][0]["status"] == "sent"
    assert (
        "lease_token" not in str(detail)
        and "idempotency_key" not in str(detail)
        and "headline" not in str(detail)
    )
    client.cookies.set("sp_test_session", data.tokens[1])
    with data.engine.begin() as db:
        db.execute(update(User).where(User.id == data.users[1]).values(role="admin"))
    assert client.get(API).json()["items"] == []
    assert client.get(f"{API}/{run_id}").status_code == 404
    assert client.get(API, params={"limit": 0}).status_code == 422
    client.cookies.clear()
    assert client.get(API).status_code == 401
    with data.engine.begin() as db:
        db.execute(delete(User).where(User.id == data.users[0]))
        for model in (DigestRun, DigestEntry, DeliveryAttempt):
            assert db.scalar(select(func.count()).select_from(model)) == 0


def test_adapter_guard_and_cli_no_default_delivery(data):
    with pytest.raises(ValueError):
        RecordingAdapter(data.engine, app_env="production")
    result = subprocess.run(
        [sys.executable, "-m", "app.delivery.worker", "once"],
        capture_output=True,
        text=True,
        env={**os.environ, "APP_ENV": "test"},
    )
    assert result.returncode == 2 and "No transport configured" in result.stderr
    assert state(data) == []


def test_first_opt_in_does_not_backfill(data):
    setup(data)
    with data.engine.begin() as db:
        db.execute(
            update(NotificationPreference)
            .where(NotificationPreference.user_id == data.users[0])
            .values(updated_at=CLOCK)
        )
    assert enqueue_due(data.engine, CLOCK) == 0
    assert enqueue_due(data.engine, CLOCK + timedelta(days=1)) == 1
    assert state(data)[0]["scheduled_at"] == NOW + timedelta(days=1, hours=9)


def test_config_change_after_prepare_invalidates_old_slot(data):
    setup(data)
    enqueue_due(data.engine, CLOCK)
    prepared = prepare(data.engine, claim_next(data.engine, CLOCK), CLOCK)
    with data.engine.begin() as db:
        db.execute(
            update(NotificationPreference)
            .where(NotificationPreference.user_id == data.users[0])
            .values(updated_at=CLOCK, timezone="Asia/Tokyo")
        )
    transport = adapter(data)
    assert not send_prepared(data.engine, prepared, transport, lambda: CLOCK)
    assert state(data)[0]["error_code"] == "preferences_changed"
    assert transport.calls == 0


def test_claim_owner_cannot_be_substituted(data):
    setup(data)
    enqueue_due(data.engine, CLOCK)
    claim = claim_next(data.engine, CLOCK)
    wrong = Claim(claim.run_id, data.users[1], claim.token)
    assert prepare(data.engine, wrong, CLOCK) is None
    assert state(data)[0]["status"] == "leased"
    assert prepare(data.engine, claim, CLOCK) is not None
