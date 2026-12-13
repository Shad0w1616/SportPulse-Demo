import json
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime

from sqlalchemy import (
    Connection,
    Date,
    Engine,
    Table,
    delete,
    func,
    insert,
    select,
    text,
    update,
)
from sqlalchemy.exc import IntegrityError

from app.catalog_import.plan import (
    CATALOG_TABLES,
    IDENTITY,
    PERSON,
    TEAM,
    WRITABLE_TABLES,
    Planner,
    row_json,
    row_key,
    target,
)
from app.catalog_import.schema import (
    ReviewInput,
    Snapshot,
    digest,
    parse_snapshot,
    record_entity_refs,
)
from app.models import (
    CatalogImportPermission,
    ImportApplication,
    ImportPreview,
    ImportReview,
    ImportSnapshot,
)

PERMISSIONS, SNAPSHOTS, REVIEWS, PREVIEWS, APPLICATIONS = (
    model.__table__
    for model in (
        CatalogImportPermission,
        ImportSnapshot,
        ImportReview,
        ImportPreview,
        ImportApplication,
    )
)
IMPORT_LOCK = 803921812


class ImportError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@contextmanager
def catalog_transaction(
    engine: Engine, *, catalog_write: bool = False
) -> Iterator[Connection]:
    with engine.begin() as db:
        db.execute(select(func.pg_advisory_xact_lock(IMPORT_LOCK)))
        if catalog_write:
            # Phase 1 writers do not acquire the importer advisory lock.
            tables = ", ".join(
                table.name for table in (*CATALOG_TABLES, IDENTITY, PERMISSIONS)
            )
            db.execute(text(f"LOCK TABLE {tables} IN SHARE ROW EXCLUSIVE MODE"))
        yield db


def _find(db: Connection, table: Table, **criteria):
    return db.execute(select(table).filter_by(**criteria)).mappings().one_or_none()


def _require(db: Connection, table: Table, **criteria):
    row = _find(db, table, **criteria)
    if row is None:
        raise ImportError("NOT_FOUND", f"{table.name}: {criteria!r}")
    return row


def _create(db: Connection, table: Table, **values) -> int:
    return db.execute(insert(table).values(**values).returning(table.c.id)).scalar_one()


def _database_values(table: Table, values: dict) -> dict:
    return {
        key: date.fromisoformat(value)
        if value is not None and isinstance(table.c[key].type, Date)
        else value
        for key, value in values.items()
    }


def _permission(db: Connection, snapshot: Snapshot) -> None:
    permission = _find(
        db,
        PERMISSIONS,
        source_id=snapshot.source_id,
        permission_ref=snapshot.permission_ref,
    )
    if (
        not permission
        or not permission["is_active"]
        or permission["input_origin"] != snapshot.input_origin
    ):
        raise ImportError(
            "SOURCE_NOT_APPROVED",
            "The fixture source and permission must be registered and active",
        )
    namespaces = permission["namespaces"]

    refs = [("team", snapshot.scope.team)]
    for row in snapshot.records:
        if row.kind in {"team", "person"}:
            refs.append((row.kind, row.data))
        refs.extend(record_entity_refs(row))
    for kind, data in refs:
        key = getattr(data, "external", None)
        if key and kind not in namespaces.get(key.namespace, []):
            raise ImportError("UNKNOWN_NAMESPACE", f"{kind}: {key.namespace}")


def _application_result(row) -> dict:
    return {
        "snapshot_id": row["snapshot_id"],
        "apply_id": row["id"],
        "state": "ROLLED_BACK" if row["rolled_back_at"] else "APPLIED",
        "applied_at": row["applied_at"].astimezone(UTC).isoformat(),
        "rolled_back_at": row["rolled_back_at"].astimezone(UTC).isoformat()
        if row["rolled_back_at"]
        else None,
    }


class CatalogImporter:
    def __init__(self, engine: Engine, app_env: str) -> None:
        if app_env not in {"demo", "test"}:
            raise ImportError(
                "INVALID_ENVIRONMENT",
                "Catalog fixtures require APP_ENV=demo or APP_ENV=test",
            )
        self.engine = engine

    def stage(self, payload: str | bytes) -> dict:
        snapshot = parse_snapshot(payload)
        manifest = snapshot.model_dump(mode="json")
        checksum = digest(manifest)
        key = {
            field: manifest[field]
            for field in ("source_id", "dataset_key", "snapshot_key")
        }
        with catalog_transaction(self.engine) as db:
            _permission(db, snapshot)
            previous = _find(db, SNAPSHOTS, **key)
            if previous:
                if previous["digest"] != checksum:
                    raise ImportError(
                        "SNAPSHOT_KEY_REUSED",
                        "Use a new key for the corrected snapshot",
                    )
                snapshot_id = previous["id"]
            else:
                snapshot_id = _create(
                    db,
                    SNAPSHOTS,
                    **key,
                    permission_ref=snapshot.permission_ref,
                    digest=checksum,
                    manifest=manifest,
                    observed_at=snapshot.observed_at,
                    retrieved_at=snapshot.retrieved_at,
                )
            application = _find(db, APPLICATIONS, snapshot_id=snapshot_id)
            result = (
                _application_result(application)
                if application
                else {
                    "snapshot_id": snapshot_id,
                    "state": "STAGED",
                }
            )
            return {**result, "digest": checksum}

    def _plan(self, db: Connection, snapshot_id: int) -> tuple[dict, int, str]:
        stored = _require(db, SNAPSHOTS, id=snapshot_id)
        if stored["manifest"].get("input_origin") == "curated_reference":
            raise ImportError(
                "REFERENCE_SEED",
                "Use app.seed_reference for the bundled reference snapshot",
            )
        snapshot = parse_snapshot(json.dumps(stored["manifest"]))
        _permission(db, snapshot)
        review = (
            db.execute(
                select(REVIEWS)
                .where(REVIEWS.c.snapshot_id == snapshot_id)
                .order_by(REVIEWS.c.revision.desc())
                .limit(1)
            )
            .mappings()
            .one_or_none()
        )
        plan = Planner(
            db, snapshot_id, snapshot, review["decisions"] if review else {}
        ).build()
        return plan, review["revision"] if review else 0, stored["digest"]

    def preview(self, snapshot_id: int) -> dict:
        with catalog_transaction(self.engine) as db:
            application = _find(db, APPLICATIONS, snapshot_id=snapshot_id)
            if application:
                return _application_result(application)
            plan, revision, checksum = self._plan(db, snapshot_id)
            preview_id = _create(
                db,
                PREVIEWS,
                snapshot_id=snapshot_id,
                review_revision=revision,
                plan=plan,
            )
            return {
                "snapshot_id": snapshot_id,
                "preview_id": preview_id,
                "snapshot_digest": checksum,
                "review_revision": revision,
                "state": "STAGED" if plan["conflicts"] else "READY",
                **{key: value for key, value in plan.items() if key != "reads"},
            }

    def _current_preview(self, db: Connection, snapshot_id: int, preview_id: int):
        preview = _require(db, PREVIEWS, id=preview_id, snapshot_id=snapshot_id)
        plan, revision, _ = self._plan(db, snapshot_id)
        if revision != preview["review_revision"] or plan != preview["plan"]:
            raise ImportError(
                "STALE_PREVIEW", "Run preview again before reviewing or applying"
            )
        return plan, revision

    def review(self, snapshot_id: int, review: ReviewInput) -> dict:
        with catalog_transaction(self.engine) as db:
            if _find(db, APPLICATIONS, snapshot_id=snapshot_id):
                raise ImportError(
                    "TERMINAL_SNAPSHOT", "The snapshot has already been applied"
                )
            plan, revision = self._current_preview(db, snapshot_id, review.preview_id)
            prior = _find(db, REVIEWS, snapshot_id=snapshot_id, revision=revision)
            decisions = dict(prior["decisions"]) if prior else {}
            conflicts = {row["conflict_id"]: row for row in plan["conflicts"]}
            stored = _require(db, SNAPSHOTS, id=snapshot_id)
            evidence_ids = {
                row["evidence_id"] for row in stored["manifest"]["evidence"]
            }
            kinds = {
                row["record_id"]: row["kind"] for row in stored["manifest"]["records"]
            }
            reviewed_at = datetime.now(UTC).isoformat()
            for decision in review.decisions:
                conflict = conflicts.pop(decision.conflict_id, None)
                if not conflict or decision.action not in conflict["actions"]:
                    raise ImportError(
                        "INVALID_DECISION",
                        "Unknown, duplicate or incompatible decision",
                    )
                if set(decision.evidence_refs) - evidence_ids:
                    raise ImportError("INVALID_DECISION", "Unknown decision evidence")
                if decision.action == "link_existing":
                    self._validate_link(
                        db, kinds[conflict["record_id"]], conflict, decision.target_id
                    )
                decisions[decision.conflict_id] = {
                    **decision.model_dump(mode="json"),
                    "actor": review.actor,
                    "reviewed_at": reviewed_at,
                    "preview_id": review.preview_id,
                    "revision": revision + 1,
                }
            db.execute(
                insert(REVIEWS).values(
                    snapshot_id=snapshot_id,
                    revision=revision + 1,
                    decisions=decisions,
                )
            )
            return {
                "snapshot_id": snapshot_id,
                "review_revision": revision + 1,
                "state": "STAGED",
            }

    def _validate_link(
        self, db: Connection, kind: str, conflict: dict, target_id: int
    ) -> None:
        table = TEAM if kind == "team" else PERSON
        criteria = {"id": target_id}
        if kind == "team":
            incoming = conflict["incoming"]
            criteria.update(sport_id=incoming["sport_id"], kind=incoming["kind"])
        if _find(db, table, **criteria) is None:
            raise ImportError(
                "INVALID_DECISION",
                "Target does not match the reviewed entity type or sport",
            )

    def apply(self, snapshot_id: int, preview_id: int) -> dict:
        try:
            with catalog_transaction(self.engine, catalog_write=True) as db:
                prior = _find(db, APPLICATIONS, snapshot_id=snapshot_id)
                if prior:
                    return _application_result(prior)
                plan, revision = self._current_preview(db, snapshot_id, preview_id)
                if plan["conflicts"]:
                    raise ImportError(
                        "REVIEW_REQUIRED", "Resolve the blocking conflicts first"
                    )
                application = self._write_plan(
                    db, snapshot_id, preview_id, revision, plan
                )
                return _application_result(application)
        except IntegrityError as error:
            raise ImportError(
                "CATALOG_CONFLICT", "The catalog rejected the plan; run preview again"
            ) from error

    def _write_plan(
        self,
        db: Connection,
        snapshot_id: int,
        preview_id: int,
        revision: int,
        plan: dict,
    ):
        stored = _require(db, SNAPSHOTS, id=snapshot_id)
        records = {row["record_id"]: row for row in stored["manifest"]["records"]}
        review = _find(db, REVIEWS, snapshot_id=snapshot_id, revision=revision)
        ids: dict[int, int] = {}
        changes = []
        observations = []
        for operation in plan["operations"]:
            record = records[operation["record_id"]]
            observation = {
                "record_id": operation["record_id"],
                "action": operation["action"],
                "evidence_refs": record["evidence_refs"],
                "decisions": operation["decisions"],
            }
            if operation["action"] == "skip":
                observations.append({**observation, "reason": operation["reason"]})
                continue
            table, before, after = self._write_operation(db, operation, ids, review)
            row_target = target(table, after)
            if before != after:
                changes.append({"target": row_target, "before": before, "after": after})
            observations.append({**observation, "target": row_target})
        dependencies = [item["target"] for item in plan["reads"]]
        application_id = _create(
            db,
            APPLICATIONS,
            snapshot_id=snapshot_id,
            preview_id=preview_id,
            changes=changes,
            observations=observations,
            dependencies=dependencies,
        )
        return _require(db, APPLICATIONS, id=application_id)

    def _write_operation(self, db: Connection, operation: dict, ids: dict, review):
        table = WRITABLE_TABLES[operation["target"]["table"]]
        after = operation["after"].copy()
        action = operation["action"]
        symbolic = after.get("id")
        for field in ("person_id", "team_id"):
            value = after.get(field)
            if value is not None and value < 0:
                after[field] = ids[value]
        if action == "create" and symbolic is not None:
            del after["id"]
        elif symbolic is not None and symbolic < 0:
            after["id"] = ids[symbolic]
        if action == "link":
            decisions = operation["decisions"]
            after["review_revision"] = review["decisions"][decisions[0]]["revision"]
        if action in {"create", "link"}:
            row = db.execute(
                insert(table).values(**_database_values(table, after)).returning(table)
            )
            actual = row_json(row.mappings().one())
            if symbolic is not None:
                ids[symbolic] = actual["id"]
            return table, None, actual
        key = row_key(table, after)
        before = row_json(_require(db, table, **key))
        if action == "noop":
            return table, before, before
        values = {
            field: value for field, value in after.items() if before[field] != value
        }
        row = db.execute(
            update(table)
            .filter_by(**key)
            .values(**_database_values(table, values))
            .returning(table)
        )
        return table, before, row_json(row.mappings().one())

    def rollback(self, apply_id: int) -> dict:
        try:
            with catalog_transaction(self.engine, catalog_write=True) as db:
                application = _require(db, APPLICATIONS, id=apply_id)
                if application["rolled_back_at"]:
                    return _application_result(application)
                for change in reversed(application["changes"]):
                    self._undo(db, apply_id, change)
                row = (
                    db.execute(
                        update(APPLICATIONS)
                        .filter_by(id=apply_id)
                        .values(rolled_back_at=func.now())
                        .returning(APPLICATIONS)
                    )
                    .mappings()
                    .one()
                )
                return _application_result(row)
        except IntegrityError as error:
            raise ImportError(
                "ROLLBACK_CONFLICT", "Catalog records still reference this application"
            ) from error

    def _undo(self, db: Connection, apply_id: int, change: dict) -> None:
        row_target = change["target"]
        table = WRITABLE_TABLES[row_target["table"]]
        key = row_target["key"]
        current = _find(db, table, **key)
        dependents = db.scalar(
            select(APPLICATIONS.c.id)
            .where(
                APPLICATIONS.c.id > apply_id,
                APPLICATIONS.c.rolled_back_at.is_(None),
                APPLICATIONS.c.dependencies.contains([row_target])
                | APPLICATIONS.c.observations.contains([{"target": row_target}]),
            )
            .limit(1)
        )
        if (
            current is None
            or row_json(current) != change["after"]
            or dependents is not None
        ):
            raise ImportError(
                "ROLLBACK_CONFLICT",
                f"Catalog record changed or has a later import: {row_target}",
            )
        before = change["before"]
        if before is None:
            db.execute(delete(table).filter_by(**key))
        else:
            values = {
                field: value for field, value in before.items() if field not in key
            }
            db.execute(
                update(table).filter_by(**key).values(**_database_values(table, values))
            )
