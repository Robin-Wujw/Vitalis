"""Authenticated read-only comparison for one activity day."""
from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Query

from vitalis.application.xunji import XunjiError
from vitalis.bootstrap import get_xunji_review
from vitalis.entrypoints.api.deps import require_user_id

router = APIRouter(prefix="/xunji", tags=["workouts"])


@router.get("/mappings", operation_id="xunji_exercise_mappings")
def xunji_exercise_mappings(day: date, keyword: str = Query("", max_length=128),
                            user_id: str = Depends(require_user_id)) -> dict:
    """Find Zepp codes, Vitalis variants and official Xunji names for the connected owner."""
    try:
        return get_xunji_review().mappings(user_id, day, keyword=keyword)
    except XunjiError as exc:
        headers = {"Retry-After": str(exc.retry_after)} if exc.retry_after else {}
        raise HTTPException(exc.status, headers=headers) from None


@router.get("/comparison", operation_id="compare_xunji_strength")
def compare_xunji_strength(day: date, user_id: str = Depends(require_user_id)) -> dict:
    """Compare a saved Zepp session to the owner's complete Xunji training for one activity day."""
    try:
        return get_xunji_review().compare(user_id, day)
    except XunjiError as exc:
        headers = {"Retry-After": str(exc.retry_after)} if exc.retry_after else {}
        raise HTTPException(exc.status, headers=headers) from None
