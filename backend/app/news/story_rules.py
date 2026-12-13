import hashlib
import re
import unicodedata
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from app.news.normalize import words

RULES_VERSION = "story-v4"
WINDOW = timedelta(hours=48)
WEEKLY_AWARDS_WINDOW = timedelta(hours=6)
WEEKLY_AWARDS = re.compile(
    r"^(?:кхл (?:определила|назвала|объявила) )?лучш(?:ие|их) игрок(?:и|ов)\s+"
    r"(?:(?P<week>[1-9]\d?)\s*(?:й\s+)?|прошедшей\s+)"
    r"(?:игровой\s+)?недели\b"
)
SEASON = re.compile(r"\bсезона (\d{4}) / (\d{4})\b")
EVENT_TERMS = {
    "contract": ("контракт", "подпис", "договор", "contract", "signed", "signs"),
    "injury": ("травм", "повреж", "injur"),
    "return": ("вернул", "возвращ", "return"),
    "callup": ("вызван", "вызвали", "вызвал", "callup", "called up"),
    "result": (
        "побед",
        "обыгр",
        "выигр",
        "одерж",
        "разгром",
        "defeat",
        "beats",
        "wins",
    ),
    "suspension": ("дисквалиф", "отстран", "suspend"),
}
STOP_WORDS = frozenset(
    """
    после перед этого который которая сообщил сообщила сообщает объявил объявила
    пресс служба данные новое новый новая сегодня вчера будет также
    says said according announced with from about this that after before over
    the and for was were has have will their team player клуб команда игрок
""".split()
)
TRIGGERS = tuple(term for terms in EVENT_TERMS.values() for term in terms)
SCORE = re.compile(r"(?<!\d)\d{1,3}\s*[:–-]\s*\d{1,3}(?!\d)")
CONTRACT_NAME = re.compile(
    r"\b([А-ЯЁ][а-яё]{2,})\s+([А-ЯЁ][а-яё]+?(?:ов|ев|ёв|ин|ын))"
    r"(?:ым|ом|а|у|е)?\b"
)
GIVEN_NAME_ENDING = re.compile(r"(?<=и)(?:ем|й)$|ом$")
EntityKey = tuple[str, int]


@dataclass(frozen=True)
class ArticleEvidence:
    id: int
    source_id: int
    provider_id: str | None
    url: str
    headline: str
    summary: str | None
    published_at: datetime
    dated: bool
    entities: frozenset[EntityKey]
    aliases: frozenset[str]
    content_hash: str | None = field(init=False)
    category: str | None = field(init=False)
    details: frozenset[str] = field(init=False)
    numbers: frozenset[int] = field(init=False)
    scores: frozenset[tuple[int, ...]] = field(init=False)
    weekly_awards: tuple[int | None, tuple[str, str] | None] | None = field(init=False)

    def __post_init__(self):
        headline = words(self.headline)
        award = WEEKLY_AWARDS.search(headline) if "кхл" in headline.split() else None
        season = SEASON.search(" ".join(re.findall(r"\w+|/", self.headline.lower())))
        period = (
            (
                int(award["week"]) if award["week"] else None,
                season.groups() if season else None,
            )
            if award
            else None
        )
        object.__setattr__(self, "weekly_awards", period)
        tokens = frozenset(words(f"{self.headline} {self.summary or ''}").split())
        alias_tokens = {
            token for alias in self.aliases for token in words(alias).split()
        }
        categories = {
            category
            for category, terms in EVENT_TERMS.items()
            if any(_term_matches(headline, term) for term in terms)
        }
        details = tokens - alias_tokens - STOP_WORDS
        object.__setattr__(
            self,
            "details",
            frozenset(
                token
                for token in details
                if len(token) >= 3
                and not token.isdecimal()
                and not token.startswith(TRIGGERS)
            ),
        )
        object.__setattr__(
            self,
            "numbers",
            frozenset(int(token) for token in headline.split() if token.isdecimal()),
        )
        object.__setattr__(
            self, "category", next(iter(categories)) if len(categories) == 1 else None
        )
        scores = (
            frozenset(
                tuple(map(int, re.findall(r"\d+", score)))
                for score in SCORE.findall(unicodedata.normalize("NFKC", self.headline))
            )
            if self.category == "result"
            else frozenset()
        )
        object.__setattr__(self, "scores", scores)
        object.__setattr__(
            self, "content_hash", _fingerprint(self.headline, self.summary)
        )

    @property
    def anchors(self) -> frozenset[EntityKey]:
        return frozenset(
            entity for entity in self.entities if entity[0] in {"person", "team"}
        )

    def exact_keys(self):
        if self.provider_id:
            yield "provider_id", self.source_id, self.provider_id
        yield "canonical_url", self.url
        if self.content_hash:
            yield "content_hash", self.content_hash

    def candidate_keys(self):
        yield from self.anchors
        if self.weekly_awards:
            yield "khl_weekly_awards", 0


def _term_matches(headline: str, term: str) -> bool:
    if " " in term:
        return f" {term} " in f" {headline} "
    return any(token.startswith(term) for token in headline.split())


def _fingerprint(headline: str, summary: str | None) -> str | None:
    if not summary:
        return None
    fields = [
        " ".join(unicodedata.normalize("NFC", item).split())
        for item in (headline, summary)
    ]
    if len(fields[1]) < 80 or len(set(words(fields[1]).split())) < 8:
        return None
    return hashlib.sha256("\0".join(fields).encode("utf-8")).hexdigest()


def _contract_names(article: ArticleEvidence) -> set[tuple[str, str]]:
    aliases = {words(alias) for alias in article.aliases}
    return {
        (GIVEN_NAME_ENDING.sub("", words(first)), words(last))
        for first, last in CONTRACT_NAME.findall(article.headline)
        if words(last) not in aliases
    }


def exact_match(left: ArticleEvidence, right: ArticleEvidence) -> str | None:
    right_keys = set(right.exact_keys())
    for key in left.exact_keys():
        if key in right_keys:
            if (
                key[0] != "content_hash"
                or abs(left.published_at - right.published_at) <= WINDOW
            ):
                return key[0]
    return None


def same_event(left: ArticleEvidence, right: ArticleEvidence) -> dict | None:
    if (
        not left.dated
        or not right.dated
        or abs(left.published_at - right.published_at) > WINDOW
    ):
        return None
    if left.weekly_awards and right.weekly_awards:
        if abs(left.published_at - right.published_at) > WEEKLY_AWARDS_WINDOW:
            return None
        if any(
            first is not None and second is not None and first != second
            for first, second in zip(
                left.weekly_awards, right.weekly_awards, strict=True
            )
        ):
            return None
        return {
            "reason": "same_khl_weekly_awards",
            "compared_publication_id": right.id,
        }
    if (
        not left.category
        or left.category != right.category
        or not (shared_entities := left.anchors & right.anchors)
        or (left.scores and right.scores and left.scores != right.scores)
    ):
        return None
    for kind in ("person", "team"):
        a = {entity for entity in left.anchors if entity[0] == kind}
        b = {entity for entity in right.anchors if entity[0] == kind}
        if a and b and not (a <= b or b <= a):
            return None
    teams = {entity for entity in shared_entities if entity[0] == "team"}
    if (
        left.category == "contract"
        and len(teams) == 1
        and abs(left.published_at - right.published_at) <= timedelta(hours=12)
        and len(left_names := _contract_names(left)) == 1
        and left_names == _contract_names(right)
    ):
        return {
            "reason": "same_team_and_contract_name",
            "category": "contract",
            "entities": [
                {"kind": kind, "id": entity_id} for kind, entity_id in sorted(teams)
            ],
            "compared_publication_id": right.id,
        }
    if left.numbers and right.numbers and left.numbers != right.numbers:
        return None
    if (
        left.category == "result"
        and len(teams) == 2
        and abs(left.published_at - right.published_at) <= timedelta(hours=12)
        and len(left.scores) == 1
        and left.scores == right.scores
    ):
        return {
            "reason": "same_teams_and_result",
            "category": "result",
            "entities": [
                {"kind": kind, "id": entity_id} for kind, entity_id in sorted(teams)
            ],
            "score": list(next(iter(left.scores))),
            "compared_publication_id": right.id,
        }
    details = left.details & right.details
    # Empty or generic details provide too little evidence for the same event.
    if len(details) < 2 or 2 * len(details) < len(left.details | right.details):
        return None
    return {
        "reason": "shared_event_details",
        "category": left.category,
        "entities": [
            {"kind": kind, "id": entity_id}
            for kind, entity_id in sorted(shared_entities)
        ],
        "details": sorted(details),
        "compared_publication_id": right.id,
    }


@dataclass(frozen=True)
class Suggestion:
    story_id: int | None
    evidence: dict
    duplicate_of: int | None = None
    duplicate_basis: str | None = None


class StoryIndex:
    def __init__(self):
        self.stories: dict[int, list[ArticleEvidence]] = defaultdict(list)
        self.exact: dict[tuple, list[tuple[int, ArticleEvidence]]] = defaultdict(list)
        self.by_entity_day: dict[tuple, set[int]] = defaultdict(set)

    def add(self, story_id: int, article: ArticleEvidence) -> None:
        self.stories[story_id].append(article)
        for key in article.exact_keys():
            self.exact[key].append((story_id, article))
        for anchor in article.candidate_keys():
            self.by_entity_day[anchor, article.published_at.date().toordinal()].add(
                story_id
            )

    def suggest(self, article: ArticleEvidence) -> Suggestion:
        duplicates = {}
        for key in article.exact_keys():
            for story_id, prior in self.exact.get(key, ()):
                if basis := exact_match(article, prior):
                    duplicates.setdefault(story_id, (prior.id, basis))
        if duplicates:
            duplicate_id, basis = next(iter(duplicates.values()))
            if len(duplicates) == 1:
                return Suggestion(
                    next(iter(duplicates)),
                    {
                        "reason": "exact_duplicate",
                        "basis": basis,
                        "compared_publication_id": duplicate_id,
                    },
                    duplicate_id,
                    basis,
                )
            return Suggestion(
                None,
                {"reason": "ambiguous_exact_match", "story_ids": sorted(duplicates)},
                duplicate_id,
                basis,
            )

        eligible = set()
        day = article.published_at.date().toordinal()
        for anchor in article.candidate_keys():
            for offset in range(-WINDOW.days, WINDOW.days + 1):
                eligible.update(self.by_entity_day.get((anchor, day + offset), ()))
        matches = {}
        for story_id in sorted(eligible):
            evidence = [same_event(article, prior) for prior in self.stories[story_id]]
            if all(evidence):
                matches[story_id] = evidence
        if len(matches) == 1:
            story_id, evidence = next(iter(matches.items()))
            return Suggestion(
                story_id, {"reason": "same_event", "comparisons": evidence}
            )
        if matches:
            return Suggestion(
                None, {"reason": "ambiguous_event", "story_ids": list(matches)}
            )
        return Suggestion(None, {"reason": "no_compatible_story"})
