"""Account admission to member-only catalog and news data."""

from fastapi import HTTPException, Request
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.auth import _session_user
from app.auth_security import token_hash


def member(request: Request) -> bool:
    """Operator-confirmed accounts replace the old shared admission key."""
    policy = request.app.state.auth
    if token_hash(request.cookies.get(policy.cookie)) is None:
        return False
    try:
        with Session(request.app.state.engine) as db:
            _session_user(request, db)
        return True
    except HTTPException as error:
        if error.status_code == 401:
            return False
        raise
    except SQLAlchemyError:
        raise HTTPException(503, "Account temporarily unavailable") from None
