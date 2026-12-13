import argparse
import json
from datetime import UTC
from itertools import combinations
from pathlib import Path
from typing import Literal

from pydantic import AwareDatetime, BaseModel, Field, ValidationError

from app.news.quality_metrics import classification_metrics
from app.news.story_rules import RULES_VERSION, ArticleEvidence, StoryIndex, exact_match


class LabeledArticle(BaseModel):
    key: str
    event: str
    copy_group: str | None = Field(default=None, validation_alias="copy")
    source: int
    provider_id: str | None = None
    url: str
    headline: str = Field(max_length=500)
    summary: str | None = Field(default=None, max_length=1000)
    published_at: AwareDatetime
    entities: list[tuple[Literal["person", "team", "league"], int]]
    aliases: list[str]


class Corpus(BaseModel):
    name: str
    split: Literal["held-out"]
    articles: list[LabeledArticle] = Field(min_length=2, max_length=500)


def _metric(known: set[tuple[str, str]], predicted: set[tuple[str, str]]) -> dict:
    return {
        **classification_metrics(known, predicted),
        "false_positive_pairs": sorted(predicted - known),
        "false_negative_pairs": sorted(known - predicted),
    }


def evaluate(corpus: Corpus) -> dict:
    if len({entry.key for entry in corpus.articles}) != len(corpus.articles):
        raise ValueError("Corpus article keys must be unique")
    index = StoryIndex()
    groups = {}
    evidence = {}
    for article_id, row in enumerate(corpus.articles, start=1):
        article = ArticleEvidence(
            article_id,
            row.source,
            row.provider_id,
            row.url,
            row.headline,
            row.summary,
            row.published_at.astimezone(UTC),
            True,
            frozenset(row.entities),
            frozenset(row.aliases),
        )
        story_id = index.suggest(article).story_id or article_id
        index.add(story_id, article)
        groups[row.key] = story_id
        evidence[row.key] = article

    true_events, predicted_events, true_copies, predicted_copies = (
        set(),
        set(),
        set(),
        set(),
    )
    for left, right in combinations(corpus.articles, 2):
        pair = tuple(sorted((left.key, right.key)))
        if left.event == right.event:
            true_events.add(pair)
        if groups[left.key] == groups[right.key]:
            predicted_events.add(pair)
        if left.copy_group is not None and left.copy_group == right.copy_group:
            true_copies.add(pair)
        if exact_match(evidence[left.key], evidence[right.key]):
            predicted_copies.add(pair)
    return {
        "rules_version": RULES_VERSION,
        "corpus": corpus.name,
        "split": corpus.split,
        "publications": len(corpus.articles),
        "story_pairs": _metric(true_events, predicted_events),
        "exact_pairs": _metric(true_copies, predicted_copies),
    }


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Evaluate exact identity and story grouping on labeled pairs"
    )
    parser.add_argument("corpus", type=Path)
    args = parser.parse_args()
    try:
        result = evaluate(Corpus.model_validate_json(args.corpus.read_bytes()))
    except (OSError, ValidationError, ValueError):
        parser.exit(2, "Invalid evaluation corpus.\n")
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
