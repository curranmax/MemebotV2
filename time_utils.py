"""Reusable timezone-safe datetime helpers for MemebotV2.

Avoids common `pytz` pitfalls such as passing a `pytz` timezone directly to
`datetime(..., tzinfo=...)`, `time(..., tzinfo=...)`, or `datetime.combine(..., tz)`
(which attaches Local Mean Time offsets like `-07:53` instead of PST/PDT),
and prevents 1-hour drift when adding `timedelta(days=1)` across DST boundaries.
"""

from datetime import date, datetime, time, timedelta
import pytz

PACIFIC_TZ = pytz.timezone('US/Pacific')


def _resolve_tz(tz):
    if tz is None:
        return PACIFIC_TZ
    if isinstance(tz, str):
        return pytz.timezone(tz)
    return tz


def now(tz=PACIFIC_TZ) -> datetime:
    """Return the current timezone-aware datetime in `tz`."""
    return datetime.now(_resolve_tz(tz))


def today(tz=PACIFIC_TZ) -> date:
    """Return the current calendar date in `tz`."""
    return now(tz).date()


def combine_in_tz(d: date, t: time = time.min, tz=PACIFIC_TZ) -> datetime:
    """Combine a date and wall-clock time and properly localize it in `tz`."""
    tz = _resolve_tz(tz)
    naive_time = t.replace(tzinfo=None)
    naive_dt = datetime.combine(d, naive_time)
    return tz.normalize(tz.localize(naive_dt))


def to_tz(dt: datetime, tz=PACIFIC_TZ) -> datetime:
    """Convert an aware datetime to `tz`, or localize a naive datetime in `tz`."""
    tz = _resolve_tz(tz)
    if dt.tzinfo is None:
        return tz.normalize(tz.localize(dt))
    return dt.astimezone(tz)


def get_day_bounds(dt_or_date: datetime | date | None = None, tz=PACIFIC_TZ) -> tuple[datetime, datetime]:
    """Return `(start_of_day, start_of_next_day)` properly localized in `tz` (DST-safe)."""
    tz = _resolve_tz(tz)
    if dt_or_date is None:
        target_date = now(tz).date()
    elif isinstance(dt_or_date, datetime):
        target_date = to_tz(dt_or_date, tz).date()
    else:
        target_date = dt_or_date

    start = combine_in_tz(target_date, time.min, tz)
    end = combine_in_tz(target_date + timedelta(days=1), time.min, tz)
    return start, end


def next_daily_time(
    hour: int,
    minute: int = 0,
    second: int = 0,
    *,
    tz=PACIFIC_TZ,
    reference_dt: datetime | None = None,
    include_today: bool = True,
) -> datetime:
    """Return the next properly localized occurrence of `hour:minute:second` in `tz`.

    When `include_today` is True, returns today's occurrence if `reference_dt` is
    strictly before it; otherwise returns tomorrow's occurrence.
    """
    tz = _resolve_tz(tz)
    ref = now(tz) if reference_dt is None else to_tz(reference_dt, tz)
    target_time = time(hour=hour, minute=minute, second=second)

    if include_today:
        today_target = combine_in_tz(ref.date(), target_time, tz)
        if ref < today_target:
            return today_target

    return combine_in_tz(ref.date() + timedelta(days=1), target_time, tz)


def next_weekday_time(
    weekday: int,
    hour: int,
    minute: int = 0,
    second: int = 0,
    *,
    tz=PACIFIC_TZ,
    reference_dt: datetime | None = None,
    buffer_minutes: int = 0,
) -> datetime:
    """Return the next properly localized occurrence of `weekday` (0=Mon..6=Sun) at `hour:minute:second`.

    If `reference_dt` falls on `weekday` and is at or after the target time minus
    `buffer_minutes`, advances to the following week.
    """
    tz = _resolve_tz(tz)
    ref = now(tz) if reference_dt is None else to_tz(reference_dt, tz)
    target_time = time(hour=hour, minute=minute, second=second)

    days_ahead = (weekday - ref.weekday()) % 7
    candidate = combine_in_tz(ref.date() + timedelta(days=days_ahead), target_time, tz)
    if days_ahead == 0 and ref >= candidate - timedelta(minutes=buffer_minutes):
        candidate = combine_in_tz(ref.date() + timedelta(days=7), target_time, tz)
    return candidate

