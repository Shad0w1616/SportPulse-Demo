import json
from copy import deepcopy
from datetime import date
from pathlib import Path

import pytest
from alembic import command
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.catalog_import.schema import ReviewInput, Snapshot, parse_snapshot
from app.catalog_import.service import CatalogImporter, ImportError
from app.core.config import Settings
from app.main import create_app
from app.models import (
    ExternalIdentity,
    ImportApplication,
    ImportSnapshot,
    PersonAlias,
    TeamMembership,
)
from app.seed_reference import seed_reference

FIXTURES = Path(__file__).with_name("fixtures")


@pytest.fixture
def importer(disposable_database):
    engine, config = disposable_database
    command.upgrade(config, "head")
    try:
        seed_reference(Settings(app_env="test"))
        yield CatalogImporter(engine, "test")
    finally:
        command.downgrade(config, "base")


def fixture(name):
    return json.loads((FIXTURES / f"roster_{name}.json").read_bytes())


def stage(importer, payload):
    return importer.stage(json.dumps(payload))["snapshot_id"]


def review(importer, preview, actions):
    decisions = [
        {
            "conflict_id": conflict["conflict_id"],
            "action": actions[conflict["record_id"]],
            "reason": "Confirmed against the offline synthetic fixture",
            "evidence_refs": conflict["evidence_refs"],
        }
        for conflict in preview["conflicts"]
        if conflict["record_id"] in actions
    ]
    assert decisions
    importer.review(
        preview["snapshot_id"],
        ReviewInput.model_validate(
            {
                "preview_id": preview["preview_id"],
                "actor": "roster-reviewer",
                "decisions": decisions,
            }
        ),
    )


def apply_ready(importer, snapshot_id):
    ready = importer.preview(snapshot_id)
    assert ready["state"] == "READY", ready["conflicts"]
    return importer.apply(snapshot_id, ready["preview_id"])


def load_baseline(importer, baseline=None):
    snapshot_id = stage(importer, baseline or fixture("baseline"))
    preview = importer.preview(snapshot_id)
    assert len(preview["conflicts"]) == 6
    assert {item["code"] for item in preview["conflicts"]} == {"IDENTITY_UNRESOLVED"}
    review(
        importer,
        preview,
        {item["record_id"]: "create_new" for item in preview["conflicts"]},
    )
    apply_ready(importer, snapshot_id)


def identities(db):
    rows = db.execute(
        select(
            ExternalIdentity.external_id,
            ExternalIdentity.person_id,
            ExternalIdentity.team_id,
        ).where(ExternalIdentity.source_id == "sportspulse-synthetic")
    )
    return {key: person_id or team_id for key, person_id, team_id in rows}


def test_transfer_role_change_callup_and_partial_replay(importer):
    load_baseline(importer)
    with importer.engine.connect() as db:
        original = identities(db)
    changes = fixture("changes")
    snapshot_id = stage(importer, changes)
    preview = importer.preview(snapshot_id)
    assert {row["record_id"]: row["code"] for row in preview["conflicts"]} == {
        "new-player": "FIELD_CONFLICT",
        "new-coach": "FIELD_CONFLICT",
    }
    review(
        importer,
        preview,
        {"new-player": "accept_incoming", "new-coach": "accept_incoming"},
    )
    result = apply_ready(importer, snapshot_id)
    assert importer.stage(json.dumps(changes))["apply_id"] == result["apply_id"]
    assert importer.preview(snapshot_id) == result

    revised = {**changes, "snapshot_key": "revision-replay"}
    replay_id = stage(importer, revised)
    replay = importer.preview(replay_id)
    assert {item["action"] for item in replay["operations"]} == {"noop"}
    replay_result = apply_ready(importer, replay_id)
    importer.rollback(replay_result["apply_id"])

    omitted = {**changes, "snapshot_key": "partial-empty", "records": []}
    apply_ready(importer, stage(importer, omitted))
    with importer.engine.connect() as db:
        assert identities(db) == original
        assert db.scalar(select(PersonAlias.alias)) == "Arina Primerova"
        rows = db.execute(select(TeamMembership.__table__)).mappings().all()
        assert len(rows) == 7
        periods = {
            (row["person_id"], row["team_id"], row["role"]): (
                row["starts_on"],
                row["ends_on"],
            )
            for row in rows
        }
        assert periods[original["player"], original["club-a"], "player"] == (
            date(2026, 9, 5),
            date(2026, 10, 15),
        )
        assert periods[original["player"], original["club-b"], "player"] == (
            date(2026, 10, 15),
            None,
        )
        assert periods[original["player"], original["national"], "player"] == (
            date(2026, 10, 12),
            date(2026, 10, 20),
        )
        assert periods[original["coach"], original["club-a"], "assistant_coach"][
            1
        ] == date(2026, 10, 16)
        assert periods[original["coach"], original["club-a"], "head_coach"] == (
            date(2026, 10, 16),
            None,
        )
        assert periods[original["coach"], original["club-a"], "analyst"][1] is None
        assert (
            periods[original["manager"], original["club-a"], "club_manager"][1] is None
        )
        assert all(row["season_id"] is None for row in rows)
        stored = db.scalar(
            select(ImportSnapshot.manifest).where(ImportSnapshot.id == snapshot_id)
        )
        assert stored["records"][2]["data"]["event"] == "fixture-ice-cup-2026"
        audit = db.scalar(
            select(ImportApplication.observations).where(
                ImportApplication.id == result["apply_id"]
            )
        )
        assert [
            item["action"] for item in audit if item["record_id"] == "new-player"
        ] == ["update", "create"]

    with TestClient(create_app()) as client:

        def active_teams(day):
            active = set()
            for team in ("club-a", "club-b", "national"):
                response = client.get(
                    f"/api/v1/teams/{original[team]}/persons", params={"as_of": day}
                )
                assert response.status_code == 200
                if any(
                    row["person"]["id"] == original["player"]
                    for row in response.json()["items"]
                ):
                    active.add(team)
            return active

        assert active_teams("2026-10-14") == {"club-a", "national"}
        assert active_teams("2026-10-15") == {"club-b", "national"}
        assert active_teams("2026-10-20") == {"club-b"}

    importer.rollback(result["apply_id"])
    with importer.engine.connect() as db:
        assert len(db.execute(select(TeamMembership.id)).all()) == 4
        assert not db.execute(
            select(TeamMembership.id).where(TeamMembership.ends_on.is_not(None))
        ).all()


def test_declined_transitions_do_not_partially_change_roles(importer):
    load_baseline(importer)
    snapshot_id = stage(importer, fixture("changes"))
    preview = importer.preview(snapshot_id)
    review(
        importer, preview, {"new-player": "keep_current", "new-coach": "reject_record"}
    )
    ready = importer.preview(snapshot_id)
    assert {op["record_id"]: op["action"] for op in ready["operations"]} == {
        "new-player": "skip",
        "new-coach": "skip",
        "national-callup": "create",
    }
    apply_ready(importer, snapshot_id)
    with importer.engine.connect() as db:
        ids = identities(db)
        assert not db.execute(
            select(TeamMembership.id).where(TeamMembership.team_id == ids["club-b"])
        ).all()
        coach = db.scalars(
            select(TeamMembership.role).where(TeamMembership.person_id == ids["coach"])
        ).all()
        assert set(coach) == {"assistant_coach", "analyst"}
        assert (
            db.scalar(
                select(TeamMembership.ends_on).where(
                    TeamMembership.person_id == ids["player"],
                    TeamMembership.team_id == ids["club-a"],
                )
            )
            is None
        )


def test_unverified_event_or_boundary_remains_in_review(importer):
    baseline = fixture("baseline")
    old_player = next(
        row for row in baseline["records"] if row["record_id"] == "old-player"
    )
    old_player["data"]["ends_on"] = "2026-10-14"
    load_baseline(importer, baseline)
    updates = fixture("changes")
    transfer, _, callup = updates["records"]
    missing_predecessor = deepcopy(transfer)
    missing_predecessor["record_id"] = "missing-predecessor"
    missing_predecessor["data"]["replaces"]["starts_on"] = "2026-09-06"
    variants = {}
    for record_id, changes in {
        "missing-event": {"event": None},
        "missing-end": {"ends_on": None},
        "match-only": {"evidence_kind": "match"},
        "candidate-only": {"evidence_kind": "candidate"},
        "missing-start": {"starts_on": None},
    }.items():
        record = deepcopy(callup)
        record["record_id"] = record_id
        record["data"].update(changes)
        variants[record_id] = record
    updates["records"] = [transfer, missing_predecessor, *variants.values()]
    snapshot_id = stage(importer, updates)
    preview = importer.preview(snapshot_id)
    assert {row["record_id"]: row["code"] for row in preview["conflicts"]} == {
        "new-player": "TRANSITION_BOUNDARY_CONFLICT",
        "missing-predecessor": "PREDECESSOR_NOT_FOUND",
        "missing-event": "NATIONAL_EVIDENCE_REQUIRED",
        "missing-end": "NATIONAL_EVIDENCE_REQUIRED",
        "match-only": "NATIONAL_EVIDENCE_REQUIRED",
        "candidate-only": "INSUFFICIENT_EVIDENCE",
        "missing-start": "INSUFFICIENT_EVIDENCE",
    }
    with pytest.raises(ImportError) as error:
        importer.apply(snapshot_id, preview["preview_id"])
    assert error.value.code == "REVIEW_REQUIRED"
    with importer.engine.connect() as db:
        assert len(db.execute(select(TeamMembership.id)).all()) == 4


def test_unknown_person_id_uses_aliases_only_as_review_candidates(importer):
    baseline = fixture("baseline")
    extra_alias = deepcopy(
        next(row for row in baseline["records"] if row["kind"] == "person_alias")
    )
    extra_alias["record_id"] = "shared-alias"
    extra_alias["data"]["person"] = {"record_id": "coach"}
    baseline["records"].append(extra_alias)
    load_baseline(importer, baseline)
    new = {
        **baseline,
        "snapshot_key": "another-source-id",
        "records": [
            {
                "record_id": "new-person-key",
                "kind": "person",
                "evidence_refs": ["baseline"],
                "data": {
                    "external": {"namespace": "fixture.person-alt", "id": "01"},
                    "name": "Arina Primerova",
                },
            }
        ],
    }
    preview = importer.preview(stage(importer, new))
    assert preview["state"] == "STAGED"
    (conflict,) = preview["conflicts"]
    assert conflict["code"] == "IDENTITY_UNRESOLVED"
    with importer.engine.connect() as db:
        ids = identities(db)
    assert {item["id"] for item in conflict["candidates"]} == {
        ids["player"],
        ids["coach"],
    }


def test_legacy_snapshot_normalization_stays_unchanged():
    raw = (FIXTURES / "catalog_import.json").read_bytes()
    assert type(parse_snapshot(raw)) is Snapshot
    assert parse_snapshot(raw).model_dump(mode="json") == Snapshot.model_validate_json(
        raw
    ).model_dump(mode="json")
