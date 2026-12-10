from datetime import UTC, datetime

import pytest

from uroboros_v2.schedule import latest_occurrence, next_occurrence


def epoch(value: str) -> int:
    return int(datetime.fromisoformat(value).replace(tzinfo=UTC).timestamp())


@pytest.mark.parametrize(
    ("zone", "clock", "occurrence"),
    [
        ("UTC", "12:30", "2025-01-15T12:30:00"),
        ("Asia/Kathmandu", "00:15", "2025-01-14T18:30:00"),
        ("America/Los_Angeles", "23:55", "2025-01-16T07:55:00"),
    ],
)
def test_exact_and_fractional_boundaries(zone: str, clock: str, occurrence: str):
    stamp = epoch(occurrence)
    assert next_occurrence(clock, zone, stamp - 0.25) == stamp
    assert next_occurrence(clock, zone, stamp) == stamp + 86400
    assert next_occurrence(clock, zone, stamp + 0.25) == stamp + 86400
    assert latest_occurrence(clock, zone, stamp - 0.25) == stamp - 86400
    assert latest_occurrence(clock, zone, stamp) == stamp
    assert latest_occurrence(clock, zone, stamp + 0.25) == stamp


def test_fractional_time_just_before_epoch():
    assert next_occurrence("00:00", "UTC", -0.0000001) == 0
    assert latest_occurrence("00:00", "UTC", -0.0000001) == -86400


def test_spring_forward_skips_nonexistent_wall_time():
    before = epoch("2025-03-08T07:30:00")
    after = epoch("2025-03-10T06:30:00")
    assert next_occurrence("02:30", "America/New_York", before) == after
    assert latest_occurrence("02:30", "America/New_York", after - 0.25) == before


def test_fall_back_uses_first_occurrence_only():
    first = epoch("2025-11-02T05:30:00")
    second = epoch("2025-11-02T06:30:00")
    tomorrow = epoch("2025-11-03T06:30:00")
    assert next_occurrence("01:30", "America/New_York", first - 0.25) == first
    assert next_occurrence("01:30", "America/New_York", first) == tomorrow
    assert latest_occurrence("01:30", "America/New_York", second) == first


def test_fall_back_can_return_to_previous_local_date():
    first_midnight = epoch("2009-11-01T02:30:00")
    after_rollback = epoch("2009-11-01T03:00:00")
    assert latest_occurrence("00:00", "America/St_Johns", after_rollback) == first_midnight


def test_apia_skips_an_entire_local_day():
    dec_29 = epoch("2011-12-29T18:00:00")
    dec_31 = epoch("2011-12-30T18:00:00")
    assert next_occurrence("08:00", "Pacific/Apia", dec_29) == dec_31
    assert latest_occurrence("08:00", "Pacific/Apia", dec_31 - 0.25) == dec_29
