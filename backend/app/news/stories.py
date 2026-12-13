import argparse
import json
from collections import defaultdict
from datetime import UTC

from sqlalchemy import Connection, Engine, and_, create_engine, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError

from app.core.config import Settings
from app.models import (
    NewsPublication,
    NewsPublicationMatch,
    NewsPublicationResolution,
    NewsStory,
    NewsStoryDecision,
    NewsStoryPublication,
    Sport,
)
from app.news.entity_resolution import RULES_VERSION as ENTITY_RULES_VERSION
from app.news.story_rules import RULES_VERSION, ArticleEvidence, StoryIndex

_STORY_LOCK = 78474965
PUB = NewsPublication.__table__
RES = NewsPublicationResolution.__table__
LINK = NewsStoryPublication.__table__
STORY = NewsStory.__table__
DECISION = NewsStoryDecision.__table__


def _articles(db: Connection, scope: int, synthetic: bool, limit: int):
    base = (
        select(PUB, RES.c.id.label("resolution_id"), LINK.c.story_id)
        .join(RES, RES.c.publication_id == PUB.c.id)
        .outerjoin(
            LINK, and_(LINK.c.publication_id == PUB.c.id, LINK.c.sport_id == scope)
        )
        .where(
            PUB.c.is_synthetic == synthetic,
            RES.c.sport_id == scope,
            RES.c.status == "MATCHED",
            RES.c.rules_version == ENTITY_RULES_VERSION,
        )
        .order_by(PUB.c.id)
    )
    pending = (
        db.execute(base.where(LINK.c.story_id.is_(None)).limit(limit)).mappings().all()
    )
    if not pending:
        return [], []
    existing = db.execute(base.where(LINK.c.story_id.is_not(None))).mappings().all()
    all_ids = [row["resolution_id"] for row in (*existing, *pending)]
    entities = defaultdict(set)
    aliases = defaultdict(set)
    matches = NewsPublicationMatch.__table__
    for start in range(0, len(all_ids), 1000):
        rows = db.execute(
            select(matches).where(
                matches.c.resolution_id.in_(all_ids[start : start + 1000])
            )
        )
        for match in rows.mappings():
            kind, entity = next(
                (kind, match[f"{kind}_id"])
                for kind in ("league", "team", "person")
                if match[f"{kind}_id"] is not None
            )
            entities[match["resolution_id"]].add((kind, entity))
            aliases[match["resolution_id"]].update(
                item["alias"] for item in match["evidence"] if "alias" in item
            )

    def article(row):
        return ArticleEvidence(
            row["id"],
            row["source_id"],
            row["provider_id"],
            row["canonical_url"],
            row["headline"],
            row["summary"],
            row["published_at"].astimezone(UTC),
            row["timestamp_kind"] == "published",
            frozenset(entities[row["resolution_id"]]),
            frozenset(aliases[row["resolution_id"]]),
        )

    return [(row["story_id"], article(row)) for row in existing], [
        article(row) for row in pending
    ]


def _new_story(db: Connection, sport_id: int, synthetic: bool) -> int:
    return db.scalar(
        insert(STORY)
        .values(sport_id=sport_id, is_synthetic=synthetic)
        .returning(STORY.c.id)
    )


def _decision(db, story_id, action, actor, reason, evidence, *, reverts_id=None):
    return db.scalar(
        insert(DECISION)
        .values(
            story_id=story_id,
            action=action,
            actor=actor,
            reason=reason,
            evidence=evidence,
            rules_version=RULES_VERSION,
            reverts_id=reverts_id,
        )
        .returning(DECISION.c.id)
    )


def group_publications(
    engine: Engine, sport: str, *, app_env: str, limit: int = 100
) -> list[dict]:
    if not 1 <= limit <= 1000:
        raise ValueError("Limit must be between 1 and 1000")
    synthetic = app_env in {"demo", "test"}
    with engine.begin() as db:
        db.execute(select(func.pg_advisory_xact_lock(_STORY_LOCK)))
        sport_id = db.scalar(select(Sport.id).where(Sport.slug == sport))
        if sport_id is None:
            raise ValueError("Sport is missing from the catalog")
        existing, pending = _articles(db, sport_id, synthetic, limit)
        index = StoryIndex()
        for story_id, article in existing:
            index.add(story_id, article)
        report = []
        for article in pending:
            suggestion = index.suggest(article)
            story_id = suggestion.story_id or _new_story(db, sport_id, synthetic)
            db.execute(
                insert(LINK).values(
                    publication_id=article.id,
                    sport_id=sport_id,
                    story_id=story_id,
                    duplicate_of_id=suggestion.duplicate_of,
                    duplicate_basis=suggestion.duplicate_basis,
                )
            )
            evidence = {
                **suggestion.evidence,
                "publication_id": article.id,
                "duplicate_of_id": suggestion.duplicate_of,
                "duplicate_basis": suggestion.duplicate_basis,
            }
            decision_id = _decision(
                db,
                story_id,
                "assign",
                "system",
                suggestion.evidence["reason"],
                evidence,
            )
            index.add(story_id, article)
            report.append(
                {"story_id": story_id, "decision_id": decision_id, **evidence}
            )
        return report


def _story(db: Connection, story_id: int, synthetic: bool):
    story = (
        db.execute(
            select(STORY).where(
                STORY.c.id == story_id, STORY.c.is_synthetic == synthetic
            )
        )
        .mappings()
        .one_or_none()
    )
    if not story:
        raise ValueError("Story was not found in this environment")
    return story


def _members(db: Connection, story_id: int) -> list[int]:
    return db.scalars(
        select(LINK.c.publication_id)
        .where(LINK.c.story_id == story_id)
        .order_by(LINK.c.publication_id)
    ).all()


def _move(
    db: Connection, source: int, destination: int, publications: list[int]
) -> None:
    result = db.execute(
        update(LINK)
        .where(LINK.c.story_id == source, LINK.c.publication_id.in_(publications))
        .values(story_id=destination)
    )
    if result.rowcount != len(publications):
        raise ValueError("Story membership changed during review")


def _text(value: str, limit: int) -> str:
    value = value.strip()
    if not value or len(value) > limit or any(ord(char) < 32 for char in value):
        raise ValueError(
            "Actor and reason must be nonblank text within their field limits"
        )
    return value


def review_stories(
    engine: Engine,
    action: str,
    item_id: int,
    *,
    app_env: str,
    actor: str,
    reason: str,
    destination: int | None = None,
    publications: tuple[int, ...] = (),
) -> dict:
    actor, reason = _text(actor, 100), _text(reason, 500)
    synthetic = app_env in {"demo", "test"}
    with engine.begin() as db:
        db.execute(select(func.pg_advisory_xact_lock(_STORY_LOCK)))
        if action == "undo":
            decision = (
                db.execute(select(DECISION).where(DECISION.c.id == item_id))
                .mappings()
                .one_or_none()
            )
            if not decision or decision["action"] == "assign":
                raise ValueError(
                    "Undo requires a reviewed merge, split, or undo decision"
                )
            _story(db, decision["story_id"], synthetic)
            if (
                db.scalar(select(DECISION.c.id).where(DECISION.c.reverts_id == item_id))
                is not None
            ):
                raise ValueError("Decision was already undone")
            previous = decision["evidence"]
            source, destination = previous["destination"], previous["source"]
            moved = previous["moved"]
            before = previous["after"]
            if any(
                _members(db, int(story_id)) != ids for story_id, ids in before.items()
            ):
                raise ValueError("Story membership changed after the decision")
        else:
            source = item_id
            story = _story(db, source, synthetic)
            source_members = _members(db, source)
            if not source_members:
                raise ValueError("Source story has no publications")
            if action == "merge":
                target = _story(db, destination, synthetic)
                if source == destination or story["sport_id"] != target["sport_id"]:
                    raise ValueError(
                        "Merge requires distinct stories in the same sport"
                    )
                target_members = _members(db, destination)
                if not target_members:
                    raise ValueError("Destination story has no publications")
                moved = source_members
            elif action == "split":
                moved = sorted(set(publications))
                if not moved or not set(moved) < set(source_members):
                    raise ValueError(
                        "Split requires a nonempty proper subset of the story"
                    )
                destination = _new_story(db, story["sport_id"], synthetic)
                target_members = []
            else:
                raise ValueError("Unknown review action")
            before = {str(source): source_members, str(destination): target_members}

        _move(db, source, destination, moved)
        evidence = {
            "source": source,
            "destination": destination,
            "moved": moved,
            "before": before,
            "after": {
                str(story_id): _members(db, story_id)
                for story_id in (source, destination)
            },
        }
        decision_id = _decision(
            db,
            destination,
            action,
            actor,
            reason,
            evidence,
            reverts_id=item_id if action == "undo" else None,
        )
        return {"decision_id": decision_id, "action": action, **evidence}


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Group publication stories and review decisions"
    )
    commands = parser.add_subparsers(dest="command", required=True)
    group = commands.add_parser("group")
    group.add_argument("--sport", required=True)
    group.add_argument("--limit", type=int, default=100)
    for action in ("merge", "split", "undo"):
        review = commands.add_parser(action)
        review.add_argument(
            "item_id", type=int, help="Source story ID or decision ID for undo"
        )
        review.add_argument("--actor", required=True)
        review.add_argument("--reason", required=True)
        if action == "merge":
            review.add_argument("destination", type=int)
        elif action == "split":
            review.add_argument("publications", type=int, nargs="+")
    args = parser.parse_args()
    settings = Settings()
    engine = create_engine(
        settings.database_url, connect_args={"connect_timeout": 3}, hide_parameters=True
    )
    try:
        if args.command == "group":
            result = group_publications(
                engine, args.sport, app_env=settings.app_env, limit=args.limit
            )
        else:
            result = review_stories(
                engine,
                args.command,
                args.item_id,
                app_env=settings.app_env,
                actor=args.actor,
                reason=args.reason,
                destination=getattr(args, "destination", None),
                publications=tuple(getattr(args, "publications", ())),
            )
    except ValueError as error:
        parser.exit(2, f"{error}\n")
    except SQLAlchemyError:
        parser.exit(2, "Check PostgreSQL and run alembic upgrade head.\n")
    finally:
        engine.dispose()
    print(
        json.dumps(
            {"rules_version": RULES_VERSION, "result": result}, ensure_ascii=False
        )
    )


if __name__ == "__main__":
    main()
