"""Find daily wall-clock occurrences as integer UTC epoch seconds."""

from collections.abc import Iterator
from datetime import UTC, datetime, time, timedelta
from math import floor
from zoneinfo import ZoneInfo

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_DAY = timedelta(days=1)


def next_occurrence(local_time: str, timezone: str, after: float) -> int:
    """Return the first daily occurrence strictly after the given timestamp."""
    return next(stamp for stamp in _occurrences(local_time, timezone, after) if stamp > after)


def latest_occurrence(local_time: str, timezone: str, through: float) -> int:
    """Return the last daily occurrence at or before the given timestamp."""
    return next(stamp for stamp in _occurrences(local_time, timezone, through, reverse=True) if stamp <= through)


def _occurrences(local_time: str, timezone: str, bound: float, *, reverse: bool = False) -> Iterator[int]:
    zone = ZoneInfo(timezone)
    clock = time.fromisoformat(local_time)
    day = (_EPOCH + timedelta(seconds=floor(bound))).date()
    step = -_DAY if reverse else _DAY

    while True:
        # Offsets are less than 24 hours in either direction. A UTC date can
        # contain occurrences from any of these three local dates.
        stamps = []
        for local_day in (day - _DAY, day, day + _DAY):
            wall = datetime.combine(local_day, clock)
            # The first fold is canonical. A gap fails the round-trip check.
            utc = wall.replace(tzinfo=zone, fold=0).astimezone(UTC)
            if utc.date() == day and utc.astimezone(zone).replace(tzinfo=None) == wall:
                stamps.append(int(utc.timestamp()))
        yield from sorted(stamps, reverse=reverse)
        day += step
