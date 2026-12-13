from collections import defaultdict
from dataclasses import dataclass
from datetime import date

from app.news.normalize import Article, words


@dataclass(frozen=True)
class EntityTerms:
    key: str
    sport: str
    aliases: tuple[str, ...]


@dataclass(frozen=True)
class Affiliation:
    person: str
    team: str
    starts_on: date
    ends_on: date | None = None

    def active_on(self, day: date) -> bool:
        return self.starts_on <= day and (self.ends_on is None or day < self.ends_on)


@dataclass(frozen=True)
class MatchResult:
    sport: str | None
    entities: dict[str, int]
    reason: str


def contains(normalized: str, phrase: str) -> bool:
    return f" {words(phrase)} " in f" {normalized} "


@dataclass(frozen=True)
class Matcher:
    sport_terms: dict[str, tuple[str, ...]]
    entities: tuple[EntityTerms, ...]
    people: dict[str, tuple[str, ...]]
    affiliations: tuple[Affiliation, ...]

    def match(self, article: Article, target_sport: str) -> MatchResult:
        content = words(f"{article.headline} {article.context}")
        explicit_sports = {
            sport
            for sport, terms in self.sport_terms.items()
            if any(contains(content, term) for term in terms)
        }
        candidates = defaultdict(list)
        for entity in self.entities:
            for alias in entity.aliases:
                if contains(content, alias):
                    candidates[words(alias)].append(entity)
        sports = explicit_sports or {
            entity.sport for group in candidates.values() for entity in group
        }
        if len(sports) != 1:
            return MatchResult(
                None, {}, "ambiguous_sport" if sports else "no_sport_context"
            )
        sport = next(iter(sports))
        if sport != target_sport:
            return MatchResult(sport, {}, "out_of_scope")

        hits = {}
        unresolved = False
        for group in candidates.values():
            keys = {entity.key for entity in group if entity.sport == sport}
            if len(keys) == 1:
                hits[next(iter(keys))] = 100 if explicit_sports else 90
            elif len(keys) > 1:
                unresolved = True

        day = article.published_at.date()
        eligible_people = {
            affiliation.person
            for affiliation in self.affiliations
            if affiliation.team in hits and affiliation.active_on(day)
        }
        person_mentions = defaultdict(set)
        for person, aliases in self.people.items():
            for alias in aliases:
                phrase = words(alias)
                if len(phrase.split()) >= 2 and contains(content, phrase):
                    person_mentions[phrase].add(person)
        for possible in person_mentions.values():
            narrowed = possible & eligible_people
            if len(narrowed) == 1:
                hits[next(iter(narrowed))] = 95
            else:
                unresolved = True
        if not hits:
            return MatchResult(sport, {}, "unresolved_entity")
        return MatchResult(sport, hits, "partial_match" if unresolved else "matched")
