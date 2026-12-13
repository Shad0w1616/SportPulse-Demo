"""Account-owned preferences; these do not grant access to news or delivery."""

from datetime import datetime
from typing import Annotated, Literal, Self

from fastapi import APIRouter, HTTPException, Path, Query, Request
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert

from app.auth import CurrentUser, CurrentUserForUpdate, Database, csrf
from app.catalog_schemas import Page
from app.models import League, Person, Sport, Subscription, Team
from app.news.access import NewsAudience

router = APIRouter(prefix="/api/v1/me/subscriptions", tags=["subscriptions"])
TargetId = Annotated[int, Field(strict=True, gt=0, le=2_147_483_647)]


class SubscriptionInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    league_id: TargetId | None = None
    team_id: TargetId | None = None
    person_id: TargetId | None = None

    @model_validator(mode="after")
    def one_target(self) -> Self:
        if (
            sum(
                value is not None
                for value in (self.league_id, self.team_id, self.person_id)
            )
            != 1
        ):
            raise ValueError("Exactly one subscription target is required")
        return self

    def target(self) -> tuple[str, int]:
        for kind in ("league", "team", "person"):
            if (target_id := getattr(self, f"{kind}_id")) is not None:
                return kind, target_id
        raise AssertionError("Validated subscription has no target")


class SubscriptionRead(BaseModel):
    id: int
    kind: Literal["league", "team", "person"]
    target_id: int
    name: str
    created_at: datetime


def _read_query():
    return (
        select(
            Subscription,
            func.coalesce(League.name, Team.name, Person.name).label("name"),
        )
        .outerjoin(League, League.id == Subscription.league_id)
        .outerjoin(Team, Team.id == Subscription.team_id)
        .outerjoin(Person, Person.id == Subscription.person_id)
    )


def _read(row) -> SubscriptionRead:
    item, name = row
    kind, target_id = SubscriptionInput(
        league_id=item.league_id, team_id=item.team_id, person_id=item.person_id
    ).target()
    return SubscriptionRead(
        id=item.id,
        kind=kind,
        target_id=target_id,
        name=name,
        created_at=item.created_at,
    )


@router.get("", response_model=Page[SubscriptionRead])
def list_subscriptions(
    request: Request,
    db: Database,
    user: CurrentUser,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0, le=2_147_483_647)] = 0,
):
    query = _read_query().where(Subscription.user_id == user.id)
    if request.app.state.member_news_audience is not NewsAudience.MEMBER:
        query = query.where(
            (Subscription.person_id.is_(None)) | (Person.local_only.is_(False))
        )
    rows = db.execute(query.order_by(Subscription.id).limit(limit).offset(offset))
    return Page(items=[_read(row) for row in rows], limit=limit, offset=offset)


@router.post("", response_model=SubscriptionRead, dependencies=[csrf])
def create_subscription(
    payload: SubscriptionInput,
    request: Request,
    db: Database,
    user: CurrentUserForUpdate,
):
    if request.app.state.member_news_audience is not NewsAudience.MEMBER:
        raise HTTPException(
            409, "Verified coverage required; subscriptions are currently local only"
        )
    kind, target_id = payload.target()
    model = {"league": League, "team": Team, "person": Person}[kind]
    target = db.scalar(
        select(model)
        .where(model.id == target_id)
        .with_for_update(read=True, key_share=True)
    )
    if target is None:
        raise HTTPException(404, "Subscription target not found")
    if kind != "person" and not db.scalar(
        select(Sport.is_active).where(Sport.id == target.sport_id)
    ):
        raise HTTPException(404, "Subscription target not found")
    column = getattr(Subscription, f"{kind}_id")
    db.execute(
        insert(Subscription)
        .values(user_id=user.id, **{f"{kind}_id": target_id})
        .on_conflict_do_nothing(index_elements=[Subscription.user_id, column])
    )
    result = _read(
        db.execute(
            _read_query().where(Subscription.user_id == user.id, column == target_id)
        ).one()
    )
    db.commit()
    return result


@router.delete("", status_code=204, dependencies=[csrf])
def delete_subscription_target(
    payload: SubscriptionInput, db: Database, user: CurrentUserForUpdate
):
    kind, target_id = payload.target()
    db.execute(
        delete(Subscription).where(
            Subscription.user_id == user.id,
            getattr(Subscription, f"{kind}_id") == target_id,
        )
    )
    db.commit()


@router.delete("/{subscription_id}", status_code=204, dependencies=[csrf])
def delete_subscription(
    subscription_id: Annotated[int, Path(gt=0, le=2_147_483_647)],
    db: Database,
    user: CurrentUserForUpdate,
):
    db.execute(
        delete(Subscription).where(
            Subscription.user_id == user.id, Subscription.id == subscription_id
        )
    )
    db.commit()
