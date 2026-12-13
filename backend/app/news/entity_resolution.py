from dataclasses import dataclass, field
from datetime import date
from typing import Literal

from app.news.normalize import words

RULES_VERSION = "catalog-v1"
Kind = Literal["league", "team", "person"]


@dataclass(frozen=True, order=True)
class Entity:
    kind: Kind
    id: int


@dataclass(frozen=True)
class Period:
    related_id: int
    starts_on: date
    ends_on: date | None

    def active_on(self, day: date) -> bool:
        return self.starts_on <= day and (self.ends_on is None or day < self.ends_on)


@dataclass(frozen=True)
class Mention:
    field: str
    alias: str
    long: bool
    candidates: frozenset[Entity]


@dataclass
class Match:
    confidence: int
    evidence: list[dict] = field(default_factory=list)


@dataclass
class Resolution:
    status: str
    matches: dict[Entity, Match] = field(default_factory=dict)
    review: list[dict] = field(default_factory=list)


@dataclass
class Catalog:
    aliases: dict[tuple[str, ...], frozenset[Entity]]
    sport_labels: dict[tuple[str, ...], frozenset[str]]
    sports: dict[Entity, frozenset[str]]
    memberships: dict[int, list[Period]]
    participations: dict[int, list[Period]]
    lengths: tuple[int, ...] = field(init=False)

    def __post_init__(self):
        self.lengths = tuple(
            sorted(
                {len(key) for key in self.aliases.keys() | self.sport_labels.keys()},
                reverse=True,
            )
        )

    def _mentions(
        self, headline: str, summary: str | None
    ) -> tuple[list[Mention], set[str]]:
        mentions = []
        explicit_sports = set()
        for field_name, value in (("headline", headline), ("summary", summary or "")):
            tokens = tuple(words(value).split())
            covered = set()
            for size in self.lengths:
                for start in range(len(tokens) - size + 1):
                    key = tokens[start : start + size]
                    candidates = self.aliases.get(key)
                    if candidates is None and key not in self.sport_labels:
                        continue
                    span = set(range(start, start + size))
                    if span <= covered:
                        continue
                    if key in self.sport_labels:
                        explicit_sports.update(self.sport_labels[key])
                    if candidates:
                        mentions.append(
                            Mention(field_name, " ".join(key), size > 1, candidates)
                        )
                        covered.update(span)
        return mentions, explicit_sports

    def _observed_sports(self, mentions: list[Mention], explicit: set[str]) -> set[str]:
        sports = explicit.copy()
        for mention in mentions:
            if mention.long or all(
                entity.kind == "league" for entity in mention.candidates
            ):
                candidates = set().union(
                    *(self.sports[entity] for entity in mention.candidates)
                )
                if len(candidates) == 1:
                    sports.update(candidates)
        return sports

    def _context(
        self, entity: Entity, related: set[int], day: date | None, *, historical: bool
    ) -> tuple[int, ...]:
        if day is None:
            return ()
        periods = self.memberships if entity.kind == "person" else self.participations
        return tuple(
            sorted(
                {
                    period.related_id
                    for period in periods.get(entity.id, ())
                    if period.related_id in related
                    and (
                        period.starts_on <= day if historical else period.active_on(day)
                    )
                }
            )
        )

    def resolve(
        self,
        headline: str,
        summary: str | None,
        sport: str,
        day: date | None,
        *,
        trusted_source: bool = False,
        context_teams: frozenset[int] = frozenset(),
    ) -> Resolution:
        mentions, explicit = self._mentions(headline, summary)
        observed = self._observed_sports(mentions, explicit)
        if observed and sport not in observed:
            return Resolution(
                "OUT_OF_SCOPE",
                review=[{"reason": "other_sport", "sports": sorted(observed)}],
            )
        if len(observed) > 1:
            return Resolution(
                "REVIEW_REQUIRED",
                review=[{"reason": "mixed_sports", "sports": sorted(observed)}],
            )
        if trusted_source:
            explicit.add(sport)
            observed.add(sport)

        result = Resolution("NO_MATCH")
        if trusted_source:
            for team_id in context_teams:
                entity = Entity("team", team_id)
                if sport in self.sports.get(entity, ()):
                    result.matches[entity] = Match(
                        75, [{"reason": "editorial_team_context"}]
                    )
        pending = []
        for kind in ("league", "team", "person"):
            related_kind = "team" if kind == "person" else "league"
            related = {
                entity.id for entity in result.matches if entity.kind == related_kind
            }
            for mention in mentions:
                candidates = {
                    entity
                    for entity in mention.candidates
                    if entity.kind == kind and sport in self.sports[entity]
                }
                if not candidates:
                    continue
                evidence = {"field": mention.field, "alias": mention.alias}
                if not observed and any(
                    self.sports[entity] != {sport} for entity in mention.candidates
                ):
                    pending.append((evidence, "sport_ambiguous", candidates))
                    continue
                if any(
                    entity.kind != kind and sport in self.sports[entity]
                    for entity in mention.candidates
                ):
                    pending.append((evidence, "entity_type_ambiguous", candidates))
                    continue

                supported = (
                    {
                        entity: refs
                        for entity in candidates
                        if (
                            refs := self._context(
                                entity, related, day, historical=False
                            )
                        )
                    }
                    if kind != "league"
                    else {}
                )
                historical = {}
                if kind == "person" and mention.long and not supported:
                    historical = {
                        entity: refs
                        for entity in candidates
                        if (
                            refs := self._context(entity, related, day, historical=True)
                        )
                    }
                narrowed = set(supported or historical) or candidates
                if kind == "person" and not (supported or historical):
                    unknown = {
                        entity
                        for entity in mention.candidates
                        if entity.kind == "person" and not self.sports[entity]
                    }
                    if unknown:
                        pending.append((evidence, "sport_unknown", narrowed | unknown))
                        continue
                corroborated = sport in explicit or bool(related)
                if kind == "league":
                    corroborated |= any(
                        other.alias != mention.alias
                        and any(
                            entity.kind != "league" and sport in self.sports[entity]
                            for entity in other.candidates
                        )
                        for other in mentions
                    )
                strong_enough = mention.long or (
                    bool(supported) if kind == "person" else corroborated
                )
                if len(narrowed) != 1 or not strong_enough:
                    reason = "homonym" if len(narrowed) > 1 else "weak_alias"
                    pending.append((evidence, reason, narrowed))
                    continue

                [entity] = narrowed
                if entity in supported:
                    score = 96 if mention.long else 86
                    evidence.update(
                        reason="active_affiliation",
                        related_kind=related_kind,
                        related_ids=supported[entity],
                    )
                elif entity in historical:
                    score = 82
                    evidence.update(
                        reason="former_team",
                        related_kind="team",
                        related_ids=historical[entity],
                    )
                else:
                    score = 92 if mention.long else 80
                    evidence["reason"] = (
                        "full_alias" if mention.long else "contextual_alias"
                    )
                match = result.matches.setdefault(entity, Match(score))
                match.confidence = max(match.confidence, score)
                if evidence not in match.evidence:
                    match.evidence.append(evidence)

        for evidence, reason, candidates in pending:
            if (
                reason in {"weak_alias", "homonym"}
                and len(candidates & result.matches.keys()) == 1
            ):
                continue
            result.review.append(
                {
                    **evidence,
                    "reason": reason,
                    "candidates": [
                        {"kind": entity.kind, "id": entity.id}
                        for entity in sorted(candidates)
                    ],
                    "confidence": 50 if reason == "weak_alias" else 35,
                }
            )
        if result.review:
            result.status = "REVIEW_REQUIRED"
        elif result.matches:
            result.status = "MATCHED"
        return result
