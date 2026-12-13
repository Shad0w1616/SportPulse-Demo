from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from typing import Any

from sqlalchemy import Connection, Table, func, select

from app.catalog_import.schema import (
    AliasRecord,
    CatalogRecord,
    EntityRef,
    ExternalKey,
    LocalRef,
    MembershipRecord,
    ParticipationRecord,
    PersonRecord,
    RosterMembershipRecord,
    SeasonRef,
    Snapshot,
    TeamRecord,
    digest,
)
from app.models import (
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

SPORT, COUNTRY, LEAGUE, SEASON = (
    model.__table__ for model in (Sport, Country, League, Season)
)
TEAM, PERSON, ALIAS, PARTICIPATION, MEMBERSHIP, IDENTITY = (
    model.__table__
    for model in (
        Team,
        Person,
        PersonAlias,
        LeagueParticipation,
        TeamMembership,
        ExternalIdentity,
    )
)
CATALOG_TABLES = (
    SPORT,
    COUNTRY,
    LEAGUE,
    SEASON,
    TEAM,
    PERSON,
    ALIAS,
    PARTICIPATION,
    MEMBERSHIP,
)
WRITABLE_TABLES = {
    table.name: table
    for table in (TEAM, PERSON, ALIAS, PARTICIPATION, MEMBERSHIP, IDENTITY)
}


def row_json(row: Mapping) -> dict:
    return {
        key: value.isoformat() if isinstance(value, date) else value
        for key, value in row.items()
    }


def row_key(table: Table, row: Mapping) -> dict:
    return {column.name: row[column.name] for column in table.primary_key}


def target(table: Table, row: Mapping) -> dict:
    return {"table": table.name, "key": row_key(table, row)}


class ResolveLater(Exception):
    """Stop planning one record while its conflict or dependency is pending."""


class SkipRecord(Exception):
    """Skip this record because an explicit decision rejected it or its dependency."""


@dataclass(frozen=True)
class PlannedRecord:
    table: Table
    before: dict | None
    after: dict
    identity: dict | None = None
    predecessor: "PlannedRecord | None" = None


class Planner:
    def __init__(
        self, db: Connection, snapshot_id: int, snapshot: Snapshot, decisions: dict
    ) -> None:
        self.db = db
        self.snapshot_id = snapshot_id
        self.snapshot = snapshot
        self.decisions = decisions
        self.conflicts: list[dict] = []
        self.reads: dict[tuple, dict] = {}
        self.operations: list[dict] = []
        self.projected: dict[str, dict[tuple, dict]] = {}
        self.resolved: dict[str, dict] = {}
        self.skipped: set[str] = set()
        self.claims: dict[tuple, dict] = {}
        self.transition_targets: dict[int, dict] = {}
        self.symbols = {
            row.record_id: -index for index, row in enumerate(snapshot.records, start=1)
        }
        self.declarations: dict[tuple[str, str, str], set[str]] = {}
        for row in snapshot.records:
            if isinstance(row, (TeamRecord, PersonRecord)) and row.data.external:
                key = row.data.external
                self.declarations.setdefault(
                    (row.kind, key.namespace, key.id), set()
                ).add(row.record_id)
        self.record: CatalogRecord | None = None
        self.record_decisions: list[str] = []
        self.sport_id: int | None = None
        self.scope_team: dict | None = None
        self.scope_season: int | None = None

    def _rows(self, table: Table, **criteria: Any) -> list[dict]:
        projected = self.projected.get(table.name, {})
        results = {}
        query = select(table).filter_by(**criteria).order_by(*table.primary_key)
        for raw in self.db.execute(query).mappings():
            row = row_json(raw)
            key = tuple(row_key(table, row).values())
            self.reads[(table.name, *key)] = {"target": target(table, row), "row": row}
            current = projected.get(key, row)
            if all(current[field] == value for field, value in criteria.items()):
                results[key] = current
        for key, row in projected.items():
            if all(row[field] == value for field, value in criteria.items()):
                results[key] = row
        return list(results.values())

    def _one(self, table: Table, **criteria: Any) -> dict | None:
        return next(iter(self._rows(table, **criteria)), None)

    def _provenance(self, current_target: dict) -> list[dict]:
        applications, snapshots = ImportApplication.__table__, ImportSnapshot.__table__
        result = self.db.execute(
            select(applications.c.observations, snapshots.c.id, snapshots.c.manifest)
            .join(snapshots, snapshots.c.id == applications.c.snapshot_id)
            .where(
                applications.c.rolled_back_at.is_(None),
                applications.c.changes.contains([{"target": current_target}]),
            )
            .order_by(applications.c.id.desc())
            .limit(1)
        ).first()
        if result is None:
            return []
        observations, snapshot_id, manifest = result
        refs = {
            ref
            for item in observations
            if item.get("target") == current_target
            and item["action"] in {"create", "update", "link"}
            for ref in item["evidence_refs"]
        }
        return [
            {
                "snapshot_id": snapshot_id,
                "source_id": manifest["source_id"],
                "observed_at": manifest["observed_at"],
                "evidence": [
                    row for row in manifest["evidence"] if row["evidence_id"] in refs
                ],
            }
        ]

    def _conflict(
        self,
        code: str,
        field: str,
        *,
        incoming: Any = None,
        current: Any = None,
        candidates: list[dict] | None = None,
        actions: tuple[str, ...] = ("reject_record",),
        current_target: dict | None = None,
    ) -> dict:
        refs = (
            self.record.evidence_refs
            if self.record
            else self.snapshot.coverage_evidence_refs
        )
        conflict = {
            "record_id": self.record.record_id if self.record else None,
            "code": code,
            "field": field,
            "current": current,
            "incoming": incoming,
            "candidates": candidates or [],
            "evidence_refs": refs,
            "current_provenance": self._provenance(current_target)
            if current_target
            else [],
            "actions": list(actions),
        }
        conflict_id = digest(conflict)
        decision = self.decisions.get(conflict_id)
        if decision is None:
            self.conflicts.append({"conflict_id": conflict_id, **conflict})
            raise ResolveLater
        self.record_decisions.append(conflict_id)
        if decision["action"] == "reject_record":
            raise SkipRecord("REVIEW_REJECTED")
        return decision

    def _required(self, table: Table, field: str, **criteria: Any) -> dict:
        row = self._one(table, **criteria)
        if row is None:
            self._conflict(
                "REFERENCE_NOT_FOUND",
                field,
                incoming=criteria,
                actions=("reject_record",) if self.record else (),
            )
        return row

    def _season_id(self, ref: SeasonRef) -> int:
        league = self._required(
            LEAGUE, "season.league", sport_id=self.sport_id, slug=ref.league
        )
        return self._required(
            SEASON, "season.slug", league_id=league["id"], slug=ref.slug
        )["id"]

    def _identity_key(self, kind: str, external: ExternalKey) -> dict:
        return {
            "source_id": self.snapshot.source_id,
            "namespace": external.namespace,
            "entity_kind": kind,
            "external_id": external.id,
        }

    def _resolve(self, kind: str, ref: EntityRef) -> dict:
        field = f"{kind}_id"
        if isinstance(ref, LocalRef):
            if ref.record_id in self.skipped:
                raise SkipRecord("DEPENDENCY_REJECTED")
            row = self.resolved.get(ref.record_id)
            if row is None:
                raise ResolveLater
        else:
            key = self._identity_key(kind, ref.external)
            identity = self._one(IDENTITY, **key)
            if identity is None:
                declarations = self.declarations.get(
                    (kind, ref.external.namespace, ref.external.id)
                )
                if declarations:
                    if declarations <= self.skipped:
                        raise SkipRecord("DEPENDENCY_REJECTED")
                    raise ResolveLater
                identity = self._required(IDENTITY, kind, **key)
            row = self._required(
                TEAM if kind == "team" else PERSON, kind, id=identity[field]
            )
        if kind == "team" and row["sport_id"] != self.sport_id:
            self._conflict(
                "SCOPE_MISMATCH",
                kind,
                current=row,
                actions=("reject_record",) if self.record else (),
            )
        return row

    def _allocate(self) -> int:
        # The plan's symbolic identifiers stay stable when other records are reviewed.
        return self.symbols[self.record.record_id]

    def _merged(self, table: Table, before: dict, proposed: dict) -> dict:
        differences = {
            key: value for key, value in proposed.items() if before[key] != value
        }
        if not differences:
            return before
        decision = self._conflict(
            "FIELD_CONFLICT",
            ",".join(sorted(differences)),
            current={key: before[key] for key in differences},
            incoming=differences,
            actions=("accept_incoming", "keep_current", "reject_record"),
            current_target=target(table, before) if before.get("id", 0) > 0 else None,
        )
        return (
            before | differences if decision["action"] == "accept_incoming" else before
        )

    def _entity(self, record: PersonRecord | TeamRecord) -> PlannedRecord:
        is_team = isinstance(record, TeamRecord)
        table = TEAM if is_team else PERSON
        values = {"name": record.data.name}
        criteria = {}
        if is_team:
            if record.data.sport != self.snapshot.scope.sport:
                self._conflict("SCOPE_MISMATCH", "sport", incoming=record.data.sport)
            country = self._required(COUNTRY, "country", code=record.data.country)
            values.update(
                sport_id=self.sport_id, country_id=country["id"], kind=record.data.kind
            )
            criteria["sport_id"] = self.sport_id
        key = (
            self._identity_key(record.kind, record.data.external)
            if record.data.external
            else None
        )
        identity = self._one(IDENTITY, **key) if key else None
        before = None
        if identity:
            before = self._required(table, "identity", id=identity[f"{record.kind}_id"])
            if (
                is_team
                and (
                    before["sport_id"] != self.sport_id
                    or before["kind"] != values["kind"]
                )
            ) or (before["id"] < 0 and before["name"] != values["name"]):
                self._conflict(
                    "IDENTITY_COLLISION", "external", current=before, incoming=values
                )
        else:
            candidate_scope = (
                {**criteria, "kind": values["kind"]} if is_team else criteria
            )
            candidates = self._candidates(table, record.data.name, candidate_scope)
            decision = self._conflict(
                "IDENTITY_UNRESOLVED",
                "external",
                incoming={"key": key, **values},
                candidates=candidates,
                actions=("link_existing", "create_new", "reject_record"),
            )
            if decision["action"] == "link_existing":
                before = self._one(table, id=decision["target_id"], **criteria)
                if before is None or (is_team and before["kind"] != values["kind"]):
                    self._conflict(
                        "IDENTITY_COLLISION",
                        "target_id",
                        incoming=decision["target_id"],
                        current=before,
                    )
        if before:
            claim = (table.name, before["id"])
            previous = self.claims.get(claim)
            if previous is not None and previous != values:
                self._conflict(
                    "CONTRADICTORY_RECORDS", "data", current=previous, incoming=values
                )
            after = self._merged(table, before, values)
        else:
            slug_seed = key or {
                "snapshot_id": self.snapshot_id,
                "record_id": record.record_id,
            }
            slug = f"fixture-{digest(slug_seed)}"
            if self._one(table, slug=slug, **criteria):
                self._conflict("SLUG_COLLISION", "name", incoming=slug)
            after = {"id": self._allocate(), "slug": slug, **values}
        self.claims[(table.name, after["id"])] = values
        binding = None
        if key:
            binding = identity or {
                **key,
                "team_id": after["id"] if is_team else None,
                "person_id": after["id"] if not is_team else None,
                "snapshot_id": self.snapshot_id,
                "record_id": record.record_id,
                "review_revision": None,
            }
        return PlannedRecord(table, before, after, binding)

    def _candidates(self, table: Table, name: str, criteria: dict) -> list[dict]:
        query = select(table.c.id, table.c.name).filter_by(**criteria)
        match = func.lower(table.c.name) == func.lower(name)
        if table == PERSON:
            alias_matches = select(ALIAS.c.person_id).where(
                func.lower(func.btrim(ALIAS.c.alias)) == func.lower(name)
            )
            match = match | table.c.id.in_(alias_matches)
        return [
            dict(row)
            for row in self.db.execute(
                query.where(match).order_by(table.c.id)
            ).mappings()
        ]

    def _alias(self, record: AliasRecord) -> PlannedRecord:
        person = self._resolve("person", record.data.person)
        alias = record.data.alias
        normalized = self.db.scalar(select(func.lower(alias)))
        before = next(
            (
                row
                for row in self._rows(ALIAS, person_id=person["id"])
                if self.db.scalar(select(func.lower(row["alias"]))) == normalized
            ),
            None,
        )
        return PlannedRecord(
            ALIAS,
            before,
            before
            or {"id": self._allocate(), "person_id": person["id"], "alias": alias},
        )

    def _check_scope(
        self, team: dict, season_id: int | None, role: str | None = None
    ) -> None:
        if (
            (self.scope_team is not None and self.scope_team["id"] != team["id"])
            or (self.scope_season is not None and self.scope_season != season_id)
            or (
                role is not None
                and self.snapshot.scope.roles
                and role not in self.snapshot.scope.roles
            )
        ):
            self._conflict("SCOPE_MISMATCH", "scope", incoming=target(TEAM, team))

    def _participation(self, record: ParticipationRecord) -> PlannedRecord:
        team = self._resolve("team", record.data.team)
        season_id = self._season_id(record.data.season)
        self._check_scope(team, season_id)
        if team["kind"] != "club":
            self._conflict("INVALID_PARTICIPATION", "team", incoming=team)
        key = {"season_id": season_id, "team_id": team["id"]}
        before = self._one(PARTICIPATION, **key)
        return PlannedRecord(
            PARTICIPATION, before, before or {**key, "sport_id": self.sport_id}
        )

    def _check_roster_evidence(
        self, record: RosterMembershipRecord, team: dict
    ) -> None:
        data = record.data
        scope_event = self.snapshot.scope.event
        if scope_event and data.event and scope_event != data.event:
            self._conflict(
                "SCOPE_MISMATCH", "event", current=scope_event, incoming=data.event
            )
        if team["kind"] == "national":
            if data.season is not None:
                self._conflict(
                    "INVALID_MEMBERSHIP_SEASON",
                    "season",
                    incoming=data.season.model_dump(),
                )
            bounded = data.evidence_kind in {"callup", "tournament_roster"}
            if (
                not (data.event or scope_event)
                or (not bounded and data.evidence_kind != "appointment")
                or (bounded and data.ends_on is None)
            ):
                self._conflict(
                    "NATIONAL_EVIDENCE_REQUIRED",
                    "event,evidence_kind,ends_on",
                    incoming=data.model_dump(mode="json"),
                )

    def _predecessor(
        self, record: RosterMembershipRecord, successor: dict, team: dict
    ) -> PlannedRecord:
        change = record.data.replaces
        previous_team = self._resolve("team", change.team)
        same_team = previous_team["id"] == team["id"]
        same_role = change.role == successor["role"]
        boundary = successor["starts_on"]
        previous_start = change.starts_on.isoformat()
        if (
            team["kind"] != "club"
            or previous_team["kind"] != "club"
            or previous_start >= boundary
            or (change.kind == "transfer" and (same_team or not same_role))
            or (change.kind == "role_change" and (not same_team or same_role))
        ):
            self._conflict(
                "INVALID_TRANSITION",
                "replaces",
                incoming=change.model_dump(mode="json"),
            )
        previous = next(
            (
                row
                for row in self._rows(
                    MEMBERSHIP,
                    person_id=successor["person_id"],
                    team_id=previous_team["id"],
                    role=change.role,
                )
                if row["starts_on"] == previous_start
            ),
            None,
        )
        if previous is None:
            self._conflict(
                "PREDECESSOR_NOT_FOUND",
                "replaces",
                incoming=change.model_dump(mode="json"),
            )
        self._check_scope(previous_team, previous["season_id"], change.role)
        if previous["ends_on"] not in {None, boundary}:
            self._conflict(
                "TRANSITION_BOUNDARY_CONFLICT",
                "replaces",
                current=previous,
                incoming={"ends_on": boundary},
                current_target=target(MEMBERSHIP, previous)
                if previous["id"] > 0
                else None,
            )
        prior_successor = self.transition_targets.get(previous["id"])
        new_target = target(MEMBERSHIP, successor)
        if prior_successor is not None and prior_successor != new_target:
            self._conflict(
                "TRANSITION_TARGET_CONFLICT",
                "replaces",
                current=prior_successor,
                incoming=new_target,
            )
        closed = self._merged(MEMBERSHIP, previous, {"ends_on": boundary})
        if closed["ends_on"] != boundary:
            raise SkipRecord("TRANSITION_NOT_ACCEPTED")
        self.transition_targets[previous["id"]] = new_target
        return PlannedRecord(MEMBERSHIP, previous, closed)

    def _membership(self, record: MembershipRecord) -> PlannedRecord:
        data = record.data
        team = self._resolve("team", data.team)
        person = self._resolve("person", data.person)
        if data.starts_on is None or data.evidence_kind in {"candidate", "preliminary"}:
            self._conflict(
                "INSUFFICIENT_EVIDENCE",
                "starts_on",
                incoming=data.model_dump(mode="json"),
            )
        if isinstance(record, RosterMembershipRecord):
            self._check_roster_evidence(record, team)
        season_id = self._season_id(data.season) if data.season else None
        self._check_scope(team, season_id, data.role)
        if season_id is not None:
            self._required(
                PARTICIPATION, "season", season_id=season_id, team_id=team["id"]
            )
            if team["kind"] == "national":
                self._conflict(
                    "INVALID_MEMBERSHIP_SEASON", "season", incoming=season_id
                )
        criteria = {"person_id": person["id"], "team_id": team["id"], "role": data.role}
        starts_on = data.starts_on.isoformat()
        siblings = self._rows(MEMBERSHIP, **criteria)
        before = next((row for row in siblings if row["starts_on"] == starts_on), None)
        proposed = {"season_id": season_id} if data.season is not None else {}
        if data.ends_on is not None:
            proposed["ends_on"] = data.ends_on.isoformat()
        claim = (MEMBERSHIP.name, *criteria.values(), starts_on)
        previous = self.claims.get(claim, {})
        if any(
            previous[field] != proposed[field]
            for field in previous.keys() & proposed.keys()
        ):
            self._conflict(
                "CONTRADICTORY_RECORDS",
                "dates_or_season",
                current=previous,
                incoming=proposed,
            )
        after = (
            self._merged(MEMBERSHIP, before, proposed)
            if before
            else {
                **criteria,
                "starts_on": starts_on,
                "season_id": season_id,
                "ends_on": proposed.get("ends_on"),
                "id": self._allocate(),
            }
        )
        if not before or before != after:
            for row in siblings:
                if row["id"] != after["id"] and (
                    (row["ends_on"] is None or starts_on < row["ends_on"])
                    and (
                        after["ends_on"] is None or row["starts_on"] < after["ends_on"]
                    )
                ):
                    self._conflict(
                        "MEMBERSHIP_OVERLAP",
                        "starts_on",
                        current=row,
                        incoming=after,
                        current_target=target(MEMBERSHIP, row)
                        if row["id"] > 0
                        else None,
                    )
        predecessor = None
        if isinstance(record, RosterMembershipRecord) and record.data.replaces:
            if any(after[field] != value for field, value in proposed.items()):
                raise SkipRecord("TRANSITION_NOT_ACCEPTED")
            predecessor = self._predecessor(record, after, team)
        self.claims[claim] = previous | proposed
        return PlannedRecord(MEMBERSHIP, before, after, predecessor=predecessor)

    def _operation(self, planned: PlannedRecord) -> None:
        table, before, after = planned.table, planned.before, planned.after
        if before is None:
            action = "link" if table == IDENTITY else "create"
        else:
            action = "noop" if before == after else "update"
        self.projected.setdefault(table.name, {})[
            tuple(row_key(table, after).values())
        ] = after
        self.operations.append(
            {
                "record_id": self.record.record_id,
                "action": action,
                "target": target(table, after),
                "before": before,
                "after": after,
                "decisions": self.record_decisions,
            }
        )

    def _plan_record(self, record: CatalogRecord) -> None:
        self.record = record
        self.record_decisions = []
        try:
            if isinstance(record, (PersonRecord, TeamRecord)):
                planned = self._entity(record)
                self.resolved[record.record_id] = planned.after
            elif isinstance(record, AliasRecord):
                planned = self._alias(record)
            elif isinstance(record, ParticipationRecord):
                planned = self._participation(record)
            else:
                planned = self._membership(record)
            if planned.predecessor:
                self._operation(planned.predecessor)
            self._operation(planned)
            if planned.identity:
                key = row_key(IDENTITY, planned.identity)
                self._operation(
                    PlannedRecord(
                        IDENTITY, self._one(IDENTITY, **key), planned.identity
                    )
                )
        except ResolveLater:
            return
        except SkipRecord as error:
            self.skipped.add(record.record_id)
            self.operations.append(
                {
                    "record_id": record.record_id,
                    "action": "skip",
                    "reason": str(error),
                    "decisions": self.record_decisions,
                }
            )
        finally:
            self.record = None

    def build(self) -> dict:
        scope = self.snapshot.scope
        try:
            self.sport_id = self._required(SPORT, "scope.sport", slug=scope.sport)["id"]
            self.scope_season = self._season_id(scope.season) if scope.season else None
            return self._build_records()
        except ResolveLater:
            return self._result()

    def _build_records(self) -> dict:
        rows = self.snapshot.records
        for row in rows:
            if isinstance(row, (TeamRecord, PersonRecord)):
                self._plan_record(row)
        if self.snapshot.scope.team:
            try:
                self.scope_team = self._resolve("team", self.snapshot.scope.team)
            except SkipRecord:
                for row in rows:
                    if not isinstance(row, (TeamRecord, PersonRecord)):
                        self.skipped.add(row.record_id)
                        self.operations.append(
                            {
                                "record_id": row.record_id,
                                "action": "skip",
                                "reason": "DEPENDENCY_REJECTED",
                                "decisions": [],
                            }
                        )
                return self._result()
        for row in rows:
            if isinstance(row, ParticipationRecord):
                self._plan_record(row)
        for row in rows:
            if isinstance(row, AliasRecord):
                self._plan_record(row)
        memberships = [row for row in rows if isinstance(row, MembershipRecord)]
        transitions = [
            row
            for row in memberships
            if isinstance(row, RosterMembershipRecord) and row.data.replaces
        ]
        # Check explicitly bounded periods before open periods regardless of input order.
        for row in sorted(memberships, key=lambda item: item.data.ends_on is None):
            if not (isinstance(row, RosterMembershipRecord) and row.data.replaces):
                self._plan_record(row)
        # A later transition can refer to a predecessor created earlier in this batch.
        for row in sorted(
            transitions, key=lambda item: item.data.starts_on or date.min
        ):
            self._plan_record(row)
        return self._result()

    def _result(self) -> dict:
        return {
            "scope": self.snapshot.scope.model_dump(mode="json"),
            "coverage": self.snapshot.coverage,
            "warnings": (
                [
                    {
                        "code": "PARTIAL_COVERAGE",
                        "detail": "Missing records have no effect",
                    }
                ]
                if self.snapshot.coverage == "partial"
                else []
            ),
            "evidence": [
                item.model_dump(mode="json") for item in self.snapshot.evidence
            ],
            "conflicts": self.conflicts,
            "operations": self.operations,
            "reads": [self.reads[key] for key in sorted(self.reads)],
        }
