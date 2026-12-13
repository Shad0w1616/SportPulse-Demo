import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
from alembic import command
from pydantic import ValidationError
from sqlalchemy import func, insert, inspect, select, update
from sqlalchemy.exc import IntegrityError

from app.catalog_import.schema import ReviewInput, Snapshot
from app.catalog_import.service import CatalogImporter, ImportError
from app.models import (
    CatalogImportPermission,
    Country,
    ExternalIdentity,
    ImportApplication,
    ImportSnapshot,
    League,
    LeagueParticipation,
    Person,
    PersonAlias,
    Season,
    Sport,
    Team,
    TeamMembership,
)


@pytest.fixture
def manifest():
    return json.loads(
        Path(__file__)
        .with_name("fixtures")
        .joinpath("catalog_import.json")
        .read_bytes()
    )


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("schema_version", 2),
        ("schema_version", True),
        ("observed_at", "2026-11-16T09:00:00"),
        ("coverage", "complete"),
        ("evidence", [{"evidence_id": "e1", "url": "https://site.example.org/source"}]),
        (
            "evidence",
            [{"evidence_id": "other", "url": "https://site.example.invalid/source"}],
        ),
        (
            "scope",
            {"sport": "fixture-sport", "kind": "roster", "team": {"record_id": "p1"}},
        ),
        ("input_origin", "live"),
        ("unexpected", True),
    ],
)
def test_invalid_snapshot(manifest, field, value):
    manifest[field] = value
    with pytest.raises(ValidationError):
        Snapshot.model_validate_json(json.dumps(manifest))


def add(db, model, **values):
    return db.execute(insert(model).values(**values).returning(model.id)).scalar_one()


def seed_reference(engine):
    with engine.begin() as db:
        sport_id = add(db, Sport, slug="fixture-sport", name="Fixture sport")
        host_id = add(db, Country, code="RU", name="Russia")
        add(db, Country, code="BY", name="Belarus")
        league_id = add(
            db,
            League,
            slug="fixture-league",
            name="Fixture league",
            country_id=host_id,
            sport_id=sport_id,
        )
        add(
            db,
            Season,
            slug="2026-27",
            league_id=league_id,
            sport_id=sport_id,
            starts_on=date(2026, 9, 1),
            ends_on=date(2027, 6, 1),
        )


def test_upgrade_and_downgrade_preserve_catalog(disposable_database):
    engine, config = disposable_database
    command.upgrade(config, "0002")
    seed_reference(engine)
    try:
        command.upgrade(config, "0003")
        with engine.connect() as db:
            assert db.scalar(select(CatalogImportPermission.is_active)) is True
        command.upgrade(config, "head")
        command.check(config)
        command.downgrade(config, "0002")
        assert "catalog_import_snapshots" not in inspect(engine).get_table_names()
        assert "news_articles" in inspect(engine).get_table_names()
        with engine.connect() as db:
            assert db.scalar(select(Sport.slug)) == "fixture-sport"
    finally:
        command.downgrade(config, "base")


@pytest.fixture
def importer(disposable_database):
    engine, config = disposable_database
    command.upgrade(config, "head")
    try:
        seed_reference(engine)
        yield CatalogImporter(engine, "test")
    finally:
        command.downgrade(config, "base")


def stage(importer, manifest):
    return importer.stage(json.dumps(manifest))["snapshot_id"]


def resolve(importer, preview, action, target_id=None, *, record_id=None):
    conflicts = [
        row
        for row in preview["conflicts"]
        if record_id is None or row["record_id"] == record_id
    ]
    assert conflicts
    decisions = [
        {
            "conflict_id": row["conflict_id"],
            "action": action,
            "target_id": target_id,
            "reason": "Verified against the fictional fixture",
            "evidence_refs": ["e1"],
        }
        for row in conflicts
    ]
    return importer.review(
        preview["snapshot_id"],
        ReviewInput.model_validate(
            {
                "preview_id": preview["preview_id"],
                "actor": "fixture-reviewer",
                "decisions": decisions,
            }
        ),
    )


def ready(importer, snapshot_id):
    preview = importer.preview(snapshot_id)
    assert preview["state"] == "READY", preview["conflicts"]
    return preview["preview_id"]


def prepare(importer, manifest):
    snapshot_id = stage(importer, manifest)
    preview = importer.preview(snapshot_id)
    assert {row["code"] for row in preview["conflicts"]} == {"IDENTITY_UNRESOLVED"}
    resolve(importer, preview, "create_new")
    with pytest.raises(ImportError, match="Run preview again"):
        importer.apply(snapshot_id, preview["preview_id"])
    return snapshot_id, ready(importer, snapshot_id)


def count(db, model):
    return db.scalar(select(func.count()).select_from(model))


def test_application_replay_partial_snapshot_and_rollback(importer, manifest):
    snapshot_id, preview_id = prepare(importer, manifest)
    with importer.engine.connect() as db:
        assert count(db, Person) == count(db, TeamMembership) == 0
    first = importer.apply(snapshot_id, preview_id)
    assert first == importer.apply(snapshot_id, preview_id)
    replay = deepcopy(manifest)
    replay["observed_at"] = "2026-11-16T12:00:00+03:00"
    replay["coverage"] = "partial"
    assert importer.stage(json.dumps(replay))["apply_id"] == first["apply_id"]
    replay["observed_at"] = "2026-11-16T09:01:00Z"
    with pytest.raises(ImportError) as collision:
        stage(importer, replay)
    assert collision.value.code == "SNAPSHOT_KEY_REUSED"

    with importer.engine.connect() as db:
        person_id, team_id = db.scalar(select(Person.id)), db.scalar(select(Team.id))
        assert db.scalar(select(ImportSnapshot.observed_at)) == datetime(
            2026, 11, 16, 9, tzinfo=UTC
        )
        assert db.scalar(select(ImportSnapshot.retrieved_at)) == datetime(
            2026, 11, 16, 9, 5, tzinfo=UTC
        )
        assert (
            db.scalar(select(Country.code).join(Team, Team.country_id == Country.id))
            == "BY"
        )
        assert count(db, PersonAlias) == count(db, LeagueParticipation) == 1
        observed = db.scalar(select(ImportApplication.observations))
        assert any(
            row["target"] == {"table": "persons", "key": {"id": person_id}}
            and row["evidence_refs"] == ["e1"]
            and row["decisions"]
            for row in observed
        )

    replay["snapshot_key"] = "fixture-partial"
    replay["records"] = [
        row
        for row in replay["records"]
        if row["kind"] not in {"membership", "person_alias"}
    ]
    next_id = stage(importer, replay)
    second = importer.apply(next_id, ready(importer, next_id))
    with importer.engine.connect() as db:
        assert db.scalar(select(Person.id)) == person_id
        assert db.scalar(select(Team.id)) == team_id
        assert count(db, TeamMembership) == 1
        assert db.scalar(select(TeamMembership.ends_on)) is None
    with pytest.raises(ImportError) as error:
        importer.rollback(first["apply_id"])
    assert error.value.code == "ROLLBACK_CONFLICT"
    importer.rollback(second["apply_id"])
    rolled_back = importer.rollback(first["apply_id"])
    assert rolled_back["state"] == "ROLLED_BACK"
    assert importer.apply(snapshot_id, preview_id) == rolled_back
    assert importer.rollback(first["apply_id"]) == rolled_back
    with importer.engine.connect() as db:
        assert (
            count(db, Person)
            == count(db, ExternalIdentity)
            == count(db, TeamMembership)
            == 0
        )
        assert count(db, ImportApplication) == count(db, ImportSnapshot) == 2


def test_homonyms_collision_and_namespaces(importer, manifest):
    with importer.engine.begin() as db:
        first = add(db, Person, name="Demo Avery Example", slug="fixture-one")
        second = add(db, Person, name="Demo Avery Example", slug="fixture-two")
    person_row = deepcopy(manifest["records"][2])
    manifest["scope"] = {"sport": "fixture-sport", "kind": "person_directory"}
    manifest["records"] = [person_row]
    snapshot_id = stage(importer, manifest)
    preview = importer.preview(snapshot_id)
    assert [item["id"] for item in preview["conflicts"][0]["candidates"]] == [
        first,
        second,
    ]
    with pytest.raises(ImportError) as wrong_target:
        resolve(importer, preview, "link_existing", 99999)
    assert wrong_target.value.code == "INVALID_DECISION"
    resolve(importer, preview, "link_existing", second)
    importer.apply(snapshot_id, ready(importer, snapshot_id))

    manifest["snapshot_key"] = "namespace-alt"
    person_row["data"]["external"]["namespace"] = "fixture.person-alt"
    snapshot_id = stage(importer, manifest)
    resolve(importer, importer.preview(snapshot_id), "link_existing", first)
    importer.apply(snapshot_id, ready(importer, snapshot_id))
    with importer.engine.connect() as db:
        identities = dict(
            db.execute(
                select(ExternalIdentity.namespace, ExternalIdentity.person_id)
            ).all()
        )
    assert identities == {"fixture.person": second, "fixture.person-alt": first}
    with pytest.raises(IntegrityError), importer.engine.begin() as db:
        db.execute(
            insert(ExternalIdentity).values(
                source_id=manifest["source_id"],
                namespace="fixture.person",
                entity_kind="person",
                external_id="001",
                person_id=first,
                snapshot_id=snapshot_id,
                record_id="p1",
                review_revision=1,
            )
        )

    manifest["snapshot_key"] = "claim-conflict"
    person_row["data"]["external"]["namespace"] = "fixture.person"
    contradictory = deepcopy(person_row)
    contradictory["record_id"] = "p2"
    contradictory["data"]["name"] = "Demo Morgan Fiction"
    manifest["records"].append(contradictory)
    snapshot_id = stage(importer, manifest)
    preview = importer.preview(snapshot_id)
    assert preview["conflicts"][0]["code"] == "CONTRADICTORY_RECORDS"
    resolve(importer, preview, "reject_record", record_id="p2")
    importer.apply(snapshot_id, ready(importer, snapshot_id))
    with importer.engine.connect() as db:
        assert count(db, Person) == 2
        assert count(db, ExternalIdentity) == 2


def test_historical_memberships_and_reviewed_updates(importer, manifest):
    original, preview_id = prepare(importer, manifest)
    importer.apply(original, preview_id)
    manifest["snapshot_key"] = "new-affiliations"
    manifest["scope"] = {"kind": "memberships", "sport": "fixture-sport"}
    club_member, club, _, _, _ = manifest["records"]
    club_member["data"]["person"] = {
        "external": {"namespace": "fixture.person", "id": "001"}
    }
    club_member["data"]["ends_on"] = "2027-01-01"
    national = deepcopy(club)
    national["record_id"] = "n1"
    national["data"].update(
        external={"namespace": "fixture.team", "id": "national-01"},
        country="RU",
        kind="national",
        name="Fixture senior team",
    )
    callup = deepcopy(club_member)
    callup["record_id"] = "m2"
    callup["data"].update(
        team={"record_id": "n1"},
        season=None,
        starts_on="2026-12-11",
        ends_on="2026-12-14",
        evidence_kind="callup",
    )
    manifest["records"] = [club, national, club_member, callup]
    snapshot_id = stage(importer, manifest)
    preview = importer.preview(snapshot_id)
    assert {item["code"] for item in preview["conflicts"]} == {
        "FIELD_CONFLICT",
        "IDENTITY_UNRESOLVED",
    }
    field = next(
        item for item in preview["conflicts"] if item["code"] == "FIELD_CONFLICT"
    )
    assert field["current_provenance"][0]["snapshot_id"] == original
    resolve(importer, preview, "create_new", record_id="n1")
    resolve(importer, importer.preview(snapshot_id), "accept_incoming", record_id="m1")
    application = importer.apply(snapshot_id, ready(importer, snapshot_id))
    with importer.engine.connect() as db:
        rows = db.execute(
            select(
                TeamMembership.person_id,
                TeamMembership.ends_on,
                TeamMembership.season_id,
            ).order_by(TeamMembership.id)
        ).all()
        assert rows[0][0] == rows[1][0]
        assert rows[0][1:] == (date(2027, 1, 1), 1)
        assert rows[1][1:] == (date(2026, 12, 14), None)
    importer.rollback(application["apply_id"])
    with importer.engine.connect() as db:
        assert count(db, TeamMembership) == 1
        assert db.scalar(select(TeamMembership.ends_on)) is None


def test_revocation_and_external_catalog_change(importer, manifest):
    with pytest.raises(ImportError) as env:
        CatalogImporter(importer.engine, "production")
    assert env.value.code == "INVALID_ENVIRONMENT"
    snapshot_id, preview_id = prepare(importer, manifest)
    with importer.engine.begin() as db:
        db.execute(update(CatalogImportPermission).values(is_active=False))
    with pytest.raises(ImportError) as revoked:
        importer.apply(snapshot_id, preview_id)
    assert revoked.value.code == "SOURCE_NOT_APPROVED"
    with importer.engine.begin() as db:
        db.execute(update(CatalogImportPermission).values(is_active=True))
        add(db, Person, name="Demo Avery Example", slug="existing-fixture-person")
    with pytest.raises(ImportError) as stale:
        importer.apply(snapshot_id, preview_id)
    assert stale.value.code == "STALE_PREVIEW"


def test_interruption_and_parallel_apply(importer, manifest, monkeypatch):
    snapshot_id, preview_id = prepare(importer, manifest)
    write = importer._write_operation

    def fail_after_write(*args):
        write(*args)
        raise RuntimeError("simulated process interruption")

    with monkeypatch.context() as override:
        override.setattr(importer, "_write_operation", fail_after_write)
        with pytest.raises(RuntimeError, match="interruption"):
            importer.apply(snapshot_id, preview_id)
    with importer.engine.connect() as db:
        assert count(db, Team) == count(db, Person) == count(db, ImportApplication) == 0
    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(
            executor.map(lambda _: importer.apply(snapshot_id, preview_id), range(2))
        )
    assert results[0] == results[1]
    with importer.engine.connect() as db:
        assert count(db, TeamMembership) == count(db, ImportApplication) == 1


def test_rejected_identity_skips_external_dependencies(importer, manifest):
    manifest["records"][0]["data"]["person"] = {
        "external": {"namespace": "fixture.person", "id": "001"},
    }
    snapshot_id = stage(importer, manifest)
    preview = importer.preview(snapshot_id)
    assert {item["record_id"] for item in preview["conflicts"]} == {"t1", "p1"}
    resolve(importer, preview, "reject_record", record_id="p1")
    resolve(importer, importer.preview(snapshot_id), "create_new", record_id="t1")
    preview = importer.preview(snapshot_id)
    assert preview["state"] == "READY"
    assert {
        item["record_id"]: item["reason"]
        for item in preview["operations"]
        if item["action"] == "skip"
    } == {
        "p1": "REVIEW_REJECTED",
        "a1": "DEPENDENCY_REJECTED",
        "m1": "DEPENDENCY_REJECTED",
    }
    importer.apply(snapshot_id, preview["preview_id"])
    with importer.engine.connect() as db:
        assert count(db, Team) == 1
        assert count(db, Person) == count(db, TeamMembership) == 0


def test_cli_workflow(importer, tmp_path):
    def call(*args):
        process = subprocess.run(
            [sys.executable, "-m", "app.catalog_import", *map(str, args)],
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
            env={**os.environ, "APP_ENV": "test"},
        )
        return json.loads(process.stdout)

    fixture = Path(__file__).with_name("fixtures") / "catalog_import.json"
    snapshot_id = call("stage", fixture)["snapshot_id"]
    preview = call("preview", snapshot_id)
    review_file = tmp_path / "review.json"
    review_file.write_text(
        json.dumps(
            {
                "preview_id": preview["preview_id"],
                "actor": "fixture-reviewer",
                "decisions": [
                    {
                        "conflict_id": conflict["conflict_id"],
                        "action": "create_new",
                        "reason": "Fictional demo record",
                        "evidence_refs": ["e1"],
                    }
                    for conflict in preview["conflicts"]
                ],
            }
        ),
        encoding="utf-8",
    )
    assert call("review", snapshot_id, review_file)["review_revision"] == 1
    preview = call("preview", snapshot_id)
    assert preview["state"] == "READY"
    application = call("apply", snapshot_id, "--preview-id", preview["preview_id"])
    assert application["state"] == "APPLIED"
    assert call("rollback", application["apply_id"])["state"] == "ROLLED_BACK"
