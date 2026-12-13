import json
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from alembic import command
from sqlalchemy import func, inspect, select

from app.core.config import Settings
from app.models import NewsPipelineTask, NewsPublication, NewsStory
from app.news import pipeline
from app.news.collector import collect_fixture, collect_sources
from app.news.pipeline import Pipeline
from app.news.pipeline_status import pipeline_status
from app.news.source import SourceConfig
from app.news.transport import FeedResponse
from app.seed_reference import seed_reference

DEMO = Path(__file__).with_name("fixtures") / "news_pipeline_demo.xml"
NOW = datetime(2026, 11, 17, 15, tzinfo=UTC)


@pytest.fixture
def migrated(disposable_database):
    engine, config = disposable_database
    command.upgrade(config, "head")
    try:
        seed_reference(Settings(app_env="test"))
        yield engine, config
    finally:
        command.downgrade(config, "base")


class WorkerInterrupted(BaseException):
    pass


def test_missing_reference_catalog_can_be_recovered_without_losing_news(
    disposable_database,
):
    engine, config = disposable_database
    command.upgrade(config, "head")
    try:
        moment = NOW
        worker = Pipeline(
            engine, "hockey", app_env="test", fixtures=(DEMO,), clock=lambda: moment
        )
        for _ in range(3):
            assert worker.run()["status"] == "degraded"
            moment += timedelta(minutes=1)
        with engine.connect() as db:
            before = db.scalar(select(func.count()).select_from(NewsPublication))
            assert before == 3
            assert set(
                db.scalars(
                    select(NewsPipelineTask.status).where(
                        NewsPipelineTask.task_key.in_(
                            ("resolve:hockey", "group:hockey")
                        )
                    )
                )
            ) == {"review"}
        seed_reference(Settings(app_env="test"))
        for stage in ("resolve:hockey", "group:hockey"):
            assert worker.run(replay=stage)["status"] == "ok"
        assert worker.run()["status"] == "ok"
        with engine.connect() as db:
            assert (
                db.scalar(select(func.count()).select_from(NewsPublication)) == before
            )
            assert db.scalar(select(func.count()).select_from(NewsStory)) > 0
    finally:
        command.downgrade(config, "base")


def test_resume_after_collection_commit_and_duplicate_free_replay(
    migrated, monkeypatch
):
    engine, config = migrated

    def interrupt(*args, **kwargs):
        assert collect_fixture(*args, **kwargs).stored == 3
        raise WorkerInterrupted

    monkeypatch.setattr(pipeline, "collect_fixture", interrupt)
    original = Pipeline(engine, "hockey", app_env="test", fixtures=(DEMO,))
    with pytest.raises(WorkerInterrupted):
        original.run()
    before = pipeline_status(engine, "hockey", app_env="test")
    assert before["queues"]["resolve"]["count"] == 3
    assert before["queues"]["resolve"]["oldest_age_seconds"] >= 0
    assert before["tasks"][0]["status"] == "running"

    monkeypatch.setattr(pipeline, "collect_fixture", collect_fixture)
    restarted = Pipeline(engine, "hockey", app_env="test", fixtures=(DEMO,), limit=1)
    with restarted._lock() as acquired:
        assert acquired
        assert original.run() == {"status": "busy", "steps": []}
    first = restarted.run()
    assert first["steps"][0]["recovered"]
    assert first["steps"][0]["counters"]["duplicate"] == 3
    midway = pipeline_status(engine, "hockey", app_env="test")
    assert midway["queues"]["resolve"]["count"] == 2
    assert midway["queues"]["group"]["count"] == 0
    assert restarted.run()["status"] == "ok"
    assert restarted.run()["status"] == "ok"
    assert restarted.run(replay=f"fixture:{DEMO.name}")["status"] == "ok"

    process = subprocess.run(
        [sys.executable, "-m", "app.news.pipeline", "status", "--sport", "hockey"],
        env={**os.environ, "APP_ENV": "test"},
        check=True,
        capture_output=True,
        encoding="utf-8",
    )
    status = json.loads(process.stdout)
    assert status["collection"]["publications"] == 3
    assert status["collection"]["duplicate"] == 12
    assert (
        status["queues"]["resolve"]["count"] == status["queues"]["group"]["count"] == 0
    )
    assert status["queues"]["entity_review"]["count"] == 1
    assert len(status["entity_review_publication_ids"]) == 1
    assert status["classification"]["statuses"] == {"MATCHED": 2, "REVIEW_REQUIRED": 1}
    assert status["classification"]["average_match_confidence"] == 92
    assert status["grouping"]["publications"] == 2
    assert status["tasks"][0]["totals"]["interrupted"] == 1
    assert status["sources"][0]["freshness_seconds"] >= 0
    with engine.connect() as db:
        assert db.scalar(select(func.count()).select_from(NewsStory)) == 1
    command.check(config)
    command.downgrade(config, "0006")
    assert NewsPipelineTask.__tablename__ not in inspect(engine).get_table_names()
    with engine.connect() as db:
        assert db.scalar(select(func.count()).select_from(NewsPublication)) == 3


def _config(slug, approval="APPROVED"):
    return SourceConfig(
        slug=slug,
        name=f"Stub {slug}",
        approval=approval,
        enabled=True,
        allow_fetch=True,
        allow_store=True,
        permission_ref="synthetic-test-only",
        endpoint="https://news.sportspulse.invalid/feed/",
        allowed_hosts={"news.sportspulse.invalid"},
        interval_seconds=10,
        circuit_seconds=120,
    )


def test_provider_isolation_backoff_review_and_controlled_replay(migrated, monkeypatch):
    engine, _ = migrated
    calls = []
    moment = NOW
    throttled = True

    def request(source, url, headers):
        calls.append(source.slug)
        if source.slug == "limited" and throttled:
            return FeedResponse(429, {"retry-after": "75"})
        return FeedResponse(200, {}, DEMO.read_bytes())

    def stub(*args, **kwargs):
        return collect_sources(*args, request=request, **kwargs)

    monkeypatch.setattr(pipeline, "collect_sources", stub)
    sources = (_config("limited"), _config("healthy"), _config("hold", "HOLD"))
    disabled = Pipeline(engine, "hockey", app_env="production", sources=sources)
    assert disabled.run()["steps"][0]["status"] == "disabled"
    assert calls == []
    with pytest.raises(ValueError, match="non-demo environment"):
        Pipeline(engine, "hockey", app_env="test", sources=sources, allow_network=True)
    with pytest.raises(ValueError, match="Fixtures require"):
        Pipeline(engine, "hockey", app_env="production", fixtures=(DEMO,))

    def scheduled():
        return Pipeline(
            engine,
            "hockey",
            app_env="production",
            sources=sources,
            allow_network=True,
            clock=lambda: moment,
        )

    first = scheduled().run()
    assert first["status"] == "degraded"
    assert first["steps"][0]["next_attempt_at"] == NOW + timedelta(seconds=75)
    assert first["steps"][1]["counters"]["stored"] == 3
    assert first["steps"][2]["status"] == "disabled"
    assert first["steps"][-1]["counters"]["processed"] == 2
    moment += timedelta(seconds=74)
    next_cycle = scheduled().run()
    assert next_cycle["steps"][0]["skipped"]
    assert calls.count("limited") == 1
    moment += timedelta(seconds=1)
    assert scheduled().run()["steps"][0]["status"] == "retry"
    moment += timedelta(seconds=75)
    assert scheduled().run()["steps"][0]["status"] == "review"
    moment += timedelta(seconds=1)
    assert scheduled().run(replay="source:limited")["steps"][0]["status"] == "deferred"
    assert calls.count("limited") == 3
    throttled = False
    moment += timedelta(seconds=74)
    assert scheduled().run()["steps"][0]["skipped"]
    moment += timedelta(seconds=45)
    assert (
        scheduled().run(replay="source:limited")["steps"][0]["counters"]["stored"] == 3
    )
    scheduled().run()
    assert "hold" not in calls
    status = pipeline_status(engine, "hockey", app_env="production")
    assert status["collection"]["publications"] == 6
    assert status["grouping"]["exact_duplicates"] == 2
    assert {entry["slug"]: entry["failures"] for entry in status["sources"]} == {
        "healthy": 0,
        "limited": 0,
    }


def test_interrupted_poll_keeps_rate_reservation(migrated, monkeypatch):
    engine, _ = migrated
    moment = NOW
    calls = []

    def request(source, url, headers):
        calls.append(source.slug)
        if len(calls) == 1:
            raise WorkerInterrupted
        return FeedResponse(200, {}, DEMO.read_bytes())

    monkeypatch.setattr(
        pipeline,
        "collect_sources",
        lambda *args, **kwargs: collect_sources(*args, request=request, **kwargs),
    )

    def worker():
        return Pipeline(
            engine,
            "hockey",
            app_env="production",
            sources=(_config("interrupted"), _config("healthy")),
            allow_network=True,
            clock=lambda: moment,
        )

    with pytest.raises(WorkerInterrupted):
        worker().run()
    moment += timedelta(seconds=10)
    assert worker().run(replay="source:interrupted")["steps"][0]["skipped"]
    steps = worker().run()["steps"]
    assert steps[0]["skipped"] and steps[1]["counters"]["stored"] == 3
    assert calls == ["interrupted", "healthy"]
    moment += timedelta(seconds=10)
    step = worker().run()["steps"][0]
    assert step["recovered"] and step["counters"]["stored"] == 3


def test_partial_feed_counts_rejections_and_processes_valid_rows(migrated, tmp_path):
    engine, _ = migrated
    partial = tmp_path / "partially-invalid.xml"
    partial.write_bytes(DEMO.read_bytes().replace(b"2026-11-17T10:00:00Z", b"broken"))
    report = Pipeline(engine, "hockey", app_env="test", fixtures=(partial,)).run()
    assert report["status"] == "degraded"
    assert report["steps"][0]["counters"]["rejected"] == 1
    assert report["steps"][-1]["counters"]["processed"] == 1
    status = pipeline_status(engine, "hockey", app_env="test")
    assert status["collection"]["rejected"] == 1
    assert status["collection"]["publications"] == 2
