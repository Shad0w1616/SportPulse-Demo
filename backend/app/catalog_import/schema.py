import hashlib
import json
from datetime import UTC, date
from typing import Annotated, Literal, Self

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)


def clean_text(value: str) -> str:
    if value != value.strip() or any(ord(char) < 32 for char in value):
        raise ValueError("Use nonblank text without surrounding whitespace or controls")
    return value


Token = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,99}$")]
Label = Annotated[
    str, StringConstraints(min_length=1, max_length=200), AfterValidator(clean_text)
]
Role = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{0,99}$")]
Stamp = Annotated[AwareDatetime, AfterValidator(lambda value: value.astimezone(UTC))]
EvidenceURL = Annotated[
    str,
    StringConstraints(
        max_length=2000,
        pattern=r"^https?://(?:[a-zA-Z0-9-]+\.)+invalid(?:/[!-~]*)?$",
    ),
]


class StrictModel(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")


class ExternalKey(StrictModel):
    namespace: Token
    id: Label


class LocalRef(StrictModel):
    record_id: Token


class ExternalRef(StrictModel):
    external: ExternalKey


EntityRef = LocalRef | ExternalRef


class SeasonRef(StrictModel):
    league: Token
    slug: Token


class Scope(StrictModel):
    kind: Token
    sport: Token
    team: EntityRef | None = None
    season: SeasonRef | None = None
    event: Token | None = None
    roles: list[Role] = Field(default_factory=list)


class Evidence(StrictModel):
    evidence_id: Token
    url: EvidenceURL
    locator: Label | None = None
    source_date: date | None = None


class PersonData(StrictModel):
    external: ExternalKey | None = None
    name: Label


class TeamData(PersonData):
    sport: Token
    country: Annotated[str, StringConstraints(pattern=r"^[A-Z]{2}$")]
    kind: Literal["club", "national"]


class AliasData(StrictModel):
    person: EntityRef
    alias: Label


class ParticipationData(StrictModel):
    team: EntityRef
    season: SeasonRef


class MembershipData(StrictModel):
    person: EntityRef
    team: EntityRef
    season: SeasonRef | None = None
    role: Role
    starts_on: date | None
    ends_on: date | None = None
    source_role: Label | None = None
    evidence_kind: (
        Literal[
            "candidate",
            "preliminary",
            "callup",
            "tournament_roster",
            "match",
            "appointment",
        ]
        | None
    ) = None

    @model_validator(mode="after")
    def validate_dates(self) -> Self:
        if self.starts_on and self.ends_on and self.ends_on <= self.starts_on:
            raise ValueError("ends_on must be later than starts_on")
        return self


class Record(StrictModel):
    record_id: Token
    evidence_refs: Annotated[list[Token], Field(min_length=1)]


class PersonRecord(Record):
    kind: Literal["person"]
    data: PersonData


class TeamRecord(Record):
    kind: Literal["team"]
    data: TeamData


class AliasRecord(Record):
    kind: Literal["person_alias"]
    data: AliasData


class ParticipationRecord(Record):
    kind: Literal["participation"]
    data: ParticipationData


class MembershipRecord(Record):
    kind: Literal["membership"]
    data: MembershipData


CatalogRecord = Annotated[
    PersonRecord | TeamRecord | AliasRecord | ParticipationRecord | MembershipRecord,
    Field(discriminator="kind"),
]


class Predecessor(StrictModel):
    kind: Literal["transfer", "role_change"]
    team: EntityRef
    role: Role
    starts_on: date


class RosterMembershipData(MembershipData):
    event: Token | None = None
    replaces: Predecessor | None = None


class RosterMembershipRecord(MembershipRecord):
    data: RosterMembershipData


RosterRecord = Annotated[
    PersonRecord
    | TeamRecord
    | AliasRecord
    | ParticipationRecord
    | RosterMembershipRecord,
    Field(discriminator="kind"),
]


def record_entity_refs(row: Record) -> list[tuple[str, EntityRef]]:
    refs = [
        (kind, ref)
        for kind in ("team", "person")
        if (ref := getattr(row.data, kind, None)) is not None
    ]
    if isinstance(row, RosterMembershipRecord) and row.data.replaces:
        refs.append(("team", row.data.replaces.team))
    return refs


class Snapshot(StrictModel):
    schema_version: Annotated[int, Field(ge=1, le=1)]
    source_id: Token
    dataset_key: Token
    snapshot_key: Token
    input_origin: Literal["synthetic_fixture"]
    permission_ref: Token
    scope: Scope
    coverage: Literal["partial", "complete"] = "partial"
    coverage_evidence_refs: list[Token] = Field(default_factory=list)
    observed_at: Stamp
    observation_basis: Literal["source", "retrieval"]
    retrieved_at: Stamp
    published_at: Stamp | None = None
    evidence: Annotated[list[Evidence], Field(min_length=1)]
    records: list[CatalogRecord]

    @model_validator(mode="after")
    def validate_manifest(self) -> Self:
        if self.observed_at > self.retrieved_at or (
            self.observation_basis == "retrieval"
            and self.observed_at != self.retrieved_at
        ):
            raise ValueError("Observation time is inconsistent with retrieval")
        if self.published_at and self.published_at > self.retrieved_at:
            raise ValueError("Publication time is later than retrieval")
        if self.coverage == "complete" and not self.coverage_evidence_refs:
            raise ValueError("Complete coverage requires explicit evidence")
        evidence_ids = {row.evidence_id for row in self.evidence}
        if len(evidence_ids) != len(self.evidence):
            raise ValueError("Duplicate evidence_id")
        records = {row.record_id: row.kind for row in self.records}
        if len(records) != len(self.records):
            raise ValueError("Duplicate record_id")
        references = [self.coverage_evidence_refs]
        for row in self.records:
            references.append(row.evidence_refs)
            for field, ref in record_entity_refs(row):
                if isinstance(ref, LocalRef) and records.get(ref.record_id) != field:
                    raise ValueError(
                        f"{row.record_id}: invalid {field} record reference"
                    )
        if (
            isinstance(self.scope.team, LocalRef)
            and records.get(self.scope.team.record_id) != "team"
        ):
            raise ValueError("Invalid scope team record reference")
        if any(set(group) - evidence_ids for group in references):
            raise ValueError("Unknown evidence reference")
        return self


class RosterSnapshot(Snapshot):
    schema_version: Annotated[int, Field(ge=2, le=2)]
    records: list[RosterRecord]


def parse_snapshot(payload: str | bytes) -> Snapshot:
    try:
        manifest = json.loads(payload)
    except ValueError:
        return Snapshot.model_validate_json(payload)
    if isinstance(manifest, dict) and manifest.get("schema_version") == 2:
        return RosterSnapshot.model_validate_json(payload)
    return Snapshot.model_validate_json(payload)


class Decision(StrictModel):
    conflict_id: Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]
    action: Literal[
        "link_existing",
        "create_new",
        "accept_incoming",
        "keep_current",
        "reject_record",
    ]
    target_id: Annotated[int, Field(gt=0)] | None = None
    reason: Label
    evidence_refs: Annotated[list[Token], Field(min_length=1)]

    @model_validator(mode="after")
    def validate_target(self) -> Self:
        if (self.action == "link_existing") != (self.target_id is not None):
            raise ValueError("target_id is required only for link_existing")
        return self


class ReviewInput(StrictModel):
    preview_id: Annotated[int, Field(gt=0)]
    actor: Label
    decisions: Annotated[list[Decision], Field(min_length=1)]


def digest(data: dict) -> str:
    encoded = json.dumps(
        data, sort_keys=True, ensure_ascii=False, separators=(",", ":")
    )
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()
