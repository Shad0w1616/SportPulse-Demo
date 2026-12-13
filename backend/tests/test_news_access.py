from datetime import UTC, datetime, timedelta

from alembic import command
from app_factory import create_policy_test_app as create_app
from app_factory import create_test_app
from fastapi.testclient import TestClient
from sqlalchemy import insert, select, update

from app.models import (
    NewsPublication,
    NewsSource,
    NewsStory,
    NewsStoryPublication,
    Sport,
)
from app.news.access import NewsAudience, story_members

NEWS = "/api/v1/news/stories"
NOW = datetime(2026, 11, 17, tzinfo=UTC)


def _insert(db, model, **values):
    return db.scalar(insert(model).values(**values).returning(model.id))


def _publication(db, source, label, *, synthetic=False, ref="grant", **values):
    url = f"https://publisher.invalid/{label}"
    return _insert(
        db,
        NewsPublication,
        source_id=source,
        canonical_url=url,
        original_url=url,
        headline=label,
        summary=f"Summary of {label}",
        published_at=values.pop("published_at", NOW),
        timestamp_kind="published",
        retrieved_at=NOW,
        origin="https://publisher.invalid/feed/",
        permission_ref=ref,
        is_synthetic=synthetic,
        **values,
    )


def _story(db, sport, publication, *, synthetic=False, **link):
    story = _insert(db, NewsStory, sport_id=sport, is_synthetic=synthetic)
    _link(db, sport, story, publication, **link)
    return story


def _link(db, sport, story, publication, **values):
    db.execute(
        insert(NewsStoryPublication).values(
            sport_id=sport, story_id=story, publication_id=publication, **values
        )
    )


def test_source_access_migration_and_current_grants(disposable_database, monkeypatch):
    engine, config = disposable_database
    command.upgrade(config, "0007")
    try:
        with engine.begin() as db:
            sport = _insert(db, Sport, slug="test-sport", name="Fictional sport")
            local = _insert(
                db,
                NewsSource,
                slug="telegram-hockeybz",
                name="Legacy local publisher",
                license_note="local-telegram-metadata",
            )
            unknown = _insert(
                db, NewsSource, slug="unknown", name="Unknown", license_note="grant"
            )
            legacy = _publication(db, local, "legacy", ref="local-telegram-metadata")
            unknown_pub = _publication(db, unknown, "unknown")
            legacy_story = _story(db, sport, legacy)
            unknown_story = _story(db, sport, unknown_pub)

        command.upgrade(config, "head")
        command.check(config)
        with engine.begin() as db:
            assert db.execute(
                select(
                    NewsSource.approval,
                    NewsSource.allow_fetch,
                    NewsSource.allow_store,
                    NewsSource.allow_display,
                    NewsSource.allow_delivery,
                ).where(NewsSource.id == local)
            ).one() == ("LOCAL_ONLY", True, True, False, False)
            assert (
                db.scalar(select(NewsSource.approval).where(NewsSource.id == unknown))
                == "HOLD"
            )
            assert db.scalars(
                select(NewsPublication.local_only).order_by(NewsPublication.id)
            ).all() == [True, True]

            def source(status, label, **rights):
                return _insert(
                    db,
                    NewsSource,
                    slug=label,
                    name=label,
                    license_note="grant",
                    approval=status,
                    **rights,
                )

            public = source("APPROVED", "display", allow_store=True, allow_display=True)
            denied = []
            restricted = []
            for status in ("LOCAL_ONLY", "HOLD", "REJECTED"):
                # Even inconsistent permissive flags cannot override status.
                blocked = source(
                    status,
                    status.lower(),
                    allow_store=True,
                    allow_display=True,
                    allow_delivery=True,
                )
                post = _publication(db, blocked, status, local_only=False)
                restricted.append(post)
                denied.append(_story(db, sport, post))
            synthetic = _publication(
                db, public, "synthetic marker", synthetic=True, local_only=False
            )
            demo_story = _story(db, sport, synthetic, synthetic=True)
            visible = _publication(db, public, "public headline", local_only=False)
            mixed_story = _story(
                db,
                sport,
                visible,
                duplicate_of_id=restricted[0],
                duplicate_basis="canonical_url",
            )
            mixed_member = _publication(
                db,
                local,
                "private mixed headline",
                ref="local-telegram-metadata",
                published_at=NOW + timedelta(days=1),
            )
            _link(db, sport, mixed_story, mixed_member)
            no_display = source(
                "APPROVED", "fetch-only", allow_fetch=True, allow_store=True
            )
            denied.append(
                _story(
                    db,
                    sport,
                    _publication(db, no_display, "not displayable", local_only=False),
                )
            )

        monkeypatch.setenv("APP_ENV", "test")
        with (
            TestClient(create_app()) as public_api,
            TestClient(create_test_app(), base_url="http://localhost") as local_api,
        ):
            for story in [legacy_story, unknown_story, demo_story, *denied]:
                response = public_api.get(
                    f"{NEWS}/{story}", params={"audience": "local", "offset": 100}
                )
                assert response.status_code == 404
                assert response.headers["Cache-Control"] == "no-store"
            assert public_api.get(NEWS).json()["items"] == [
                {
                    "id": mixed_story,
                    "sport": "test-sport",
                    "published_at": "2026-11-17T00:00:00Z",
                }
            ]
            response = public_api.get(f"{NEWS}/{mixed_story}", params={"limit": 1})
            assert response.status_code == 200
            assert [source["slug"] for source in response.json()["sources"]] == [
                "display"
            ]
            [post] = response.json()["publications"]
            assert post["id"] == visible
            assert post["duplicate_of_id"] is None
            assert post["duplicate_basis"] is None
            assert "private mixed headline" not in response.text
            assert (
                public_api.get(f"{NEWS}/{mixed_story}", params={"offset": 1}).json()[
                    "publications"
                ]
                == []
            )
            assert local_api.get(f"{NEWS}/{legacy_story}").status_code == 200
            assert local_api.get(f"{NEWS}/{demo_story}").status_code == 200
            assert local_api.get(f"{NEWS}/{unknown_story}").status_code == 404
            assert (
                len(local_api.get(f"{NEWS}/{mixed_story}").json()["publications"]) == 2
            )

            def grant(source_id, **values):
                with engine.begin() as db:
                    db.execute(
                        update(NewsSource)
                        .where(NewsSource.id == source_id)
                        .values(**values)
                    )

            def admitted(audience):
                with engine.connect() as db:
                    return db.scalars(select(story_members(audience).c.id)).all()

            assert admitted(NewsAudience.EXPORT) == [visible]
            assert admitted(NewsAudience.DELIVERY) == []
            grant(public, allow_delivery=True)
            assert admitted(NewsAudience.DELIVERY) == [visible]
            grant(public, allow_delivery=False)
            assert admitted(NewsAudience.DELIVERY) == []
            assert (
                admitted(NewsAudience.PUBLIC)
                == admitted(NewsAudience.EXPORT)
                == [visible]
            )
            grant(public, allow_delivery=True)
            grant(local, approval="APPROVED", allow_display=True, allow_delivery=True)
            assert public_api.get(f"{NEWS}/{legacy_story}").status_code == 404
            grant(public, approval="HOLD")
            assert public_api.get(f"{NEWS}/{mixed_story}").status_code == 404
            assert public_api.get(NEWS).json()["items"] == []
            assert (
                admitted(NewsAudience.EXPORT) == admitted(NewsAudience.DELIVERY) == []
            )
            grant(public, approval="APPROVED")
            assert public_api.get(f"{NEWS}/{mixed_story}").status_code == 200
            for field in ("allow_display", "allow_store"):
                grant(public, **{field: False})
                assert public_api.get(f"{NEWS}/{mixed_story}").status_code == 404
                assert admitted(NewsAudience.DELIVERY) == []
                grant(public, **{field: True})
            grant(public, license_note="different-grant")
            assert public_api.get(f"{NEWS}/{mixed_story}").status_code == 404
            for audience in NewsAudience:
                assert visible not in admitted(audience)
            grant(public, license_note="grant")
            for approval in ("LOCAL_ONLY", "HOLD", "REJECTED"):
                grant(public, approval=approval)
                for audience in (
                    NewsAudience.PUBLIC,
                    NewsAudience.EXPORT,
                    NewsAudience.DELIVERY,
                ):
                    assert visible not in admitted(audience)
                assert public_api.get(NEWS, params={"limit": 1}).json()["items"] == []
                assert public_api.get(f"{NEWS}/{mixed_story}").status_code == 404
            grant(public, approval="APPROVED", license_note=" ")
            for audience in NewsAudience:
                assert visible not in admitted(audience)

        command.downgrade(config, "0007")
        with engine.connect() as db:
            assert (
                db.scalar(
                    select(NewsPublication.headline).where(NewsPublication.id == legacy)
                )
                == "legacy"
            )
    finally:
        command.downgrade(config, "base")
