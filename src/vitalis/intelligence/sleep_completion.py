"""Two conservative paths for confirming a provisional wake after an hour.

The normal path requires a full hour of same-response device data. A delayed
upload can instead be corroborated by stable sleep reads, an aligned exit from
bed and a complete, contemporaneous account-level readiness revision.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date, datetime, timedelta, timezone
from statistics import median

MIN_MAIN_SLEEP_MINUTES = 180
USUAL_SLEEP_NIGHTS = 14
USUAL_SLEEP_MIN_NIGHTS = 5
SETTLED_WAKE_MINUTES = 60
STABLE_SLEEP_INTERVAL = timedelta(minutes=15)


def usual_sleep_minutes(durations: Mapping[date, object], day: date) -> float | None:
    """Median asleep minutes of the 14 nights before ``day``; unknown below 5 nights."""
    values = [
        float(minutes)
        for night, minutes in durations.items()
        if day - timedelta(days=USUAL_SLEEP_NIGHTS) <= night < day
        and isinstance(minutes, (int, float)) and not isinstance(minutes, bool) and minutes > 0
    ]
    return median(values) if len(values) >= USUAL_SLEEP_MIN_NIGHTS else None


def minutes_after(wake_at: datetime | None, later: datetime | None) -> int | None:
    """Whole minutes from the wake time to a later instant; unknown without either."""
    if wake_at is None or later is None:
        return None
    return max(0, int((later - wake_at).total_seconds() // 60))


def main_sleep_finished(
    sleep_minutes: float | None,
    recorded_after_wake_minutes: int | None,
    checked_after_wake_minutes: int | None,
) -> bool:
    if sleep_minutes is None or sleep_minutes < MIN_MAIN_SLEEP_MINUTES:
        return False
    if checked_after_wake_minutes is None or checked_after_wake_minutes < SETTLED_WAKE_MINUTES:
        return False
    return (
        recorded_after_wake_minutes is not None
        and recorded_after_wake_minutes >= SETTLED_WAKE_MINUTES
    )


def supports_wake_corroboration(
    *, wake: datetime, checked: datetime, observed: datetime,
    out_of_bed: datetime, revision: datetime, duration: float, usual: float | None,
) -> bool:
    """Check all prerequisites except repeated readings of the same sleep."""
    wake = wake.astimezone(timezone.utc)
    return (
        usual is not None and duration >= max(MIN_MAIN_SLEEP_MINUTES, 0.8 * usual)
        and checked >= wake + timedelta(minutes=SETTLED_WAKE_MINUTES)
        and wake <= out_of_bed <= wake + timedelta(minutes=30)
        and out_of_bed <= observed <= checked
        and abs(revision - wake) <= timedelta(minutes=10)
    )


def corroborates_wake(
    *, wake: datetime, checked: datetime, observed: datetime, stable_since: datetime,
    out_of_bed: datetime, revision: datetime, duration: float, usual: float | None,
) -> bool:
    """Conservative operating thresholds, not a clinical determination of waking."""
    return (
        wake.astimezone(timezone.utc) <= stable_since <= checked - STABLE_SLEEP_INTERVAL
        and supports_wake_corroboration(
            wake=wake, checked=checked, observed=observed, out_of_bed=out_of_bed,
            revision=revision, duration=duration, usual=usual,
        )
    )
