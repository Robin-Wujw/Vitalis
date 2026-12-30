"""Authenticated read-only comparison for one activity day."""
from datetime import date

from fastapi import APIRouter, Depends, HTTPException

from vitalis.application.xunji import XunjiError
from vitalis.bootstrap import get_xunji_review
from vitalis.entrypoints.api.deps import require_user_id

router = APIRouter(prefix="/xunji", tags=["workouts"])


@router.get("/comparison", operation_id="compare_xunji_strength")
def compare_xunji_strength(day: date, user_id: str = Depends(require_user_id)) -> dict:
    """Compare a saved Zepp session to the owner's complete Xunji training for one activity day."""
    try:
        return get_xunji_review().compare(user_id, day)
    except XunjiError as exc:
        headers = {"Retry-After": str(exc.retry_after)} if exc.retry_after else {}
        raise HTTPException(exc.status, headers=headers) from None
