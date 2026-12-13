from typing import Annotated

from fastapi import APIRouter, HTTPException, Path, Query
from sqlalchemy import select

from app.auth import CurrentUser, Database
from app.models import DeliveryAttempt, DigestRun

router = APIRouter(prefix="/api/v1/me/digest-runs", tags=["delivery journal"])


def summary(run):
    result = {
        key: getattr(run, key)
        for key in (
            "id",
            "channel",
            "local_date",
            "timezone",
            "scheduled_at",
            "window_start",
            "window_end",
            "status",
            "attempt_count",
            "next_attempt_at",
            "completed_at",
            "error_code",
        )
    }
    return {**result, "format": "link" if run.link_origin else "news"}


@router.get("")
def list_runs(
    db: Database,
    user: CurrentUser,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0, le=2_147_483_647)] = 0,
):
    rows = db.scalars(
        select(DigestRun)
        .where(DigestRun.user_id == user.id)
        .order_by(DigestRun.id.desc())
        .limit(limit)
        .offset(offset)
    ).all()
    return {"items": [summary(row) for row in rows], "limit": limit, "offset": offset}


@router.get("/{run_id}")
def get_run(
    run_id: Annotated[int, Path(gt=0, le=2_147_483_647)],
    db: Database,
    user: CurrentUser,
):
    run = db.scalar(
        select(DigestRun).where(DigestRun.id == run_id, DigestRun.user_id == user.id)
    )
    if run is None:
        raise HTTPException(404, "Digest run not found")
    attempts = db.scalars(
        select(DeliveryAttempt)
        .where(DeliveryAttempt.run_id == run.id)
        .order_by(DeliveryAttempt.number)
    ).all()
    return {
        **summary(run),
        "attempts": [
            {
                key: getattr(attempt, key)
                for key in (
                    "number",
                    "status",
                    "started_at",
                    "finished_at",
                    "error_code",
                )
            }
            for attempt in attempts
        ],
    }
