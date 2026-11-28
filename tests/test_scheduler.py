"""Day types, windows, intervals, jitter."""

import random
from datetime import date, datetime, timedelta

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.schoolboost.const import DEFAULT_OPTIONS as SHIPPED
from custom_components.schoolboost.scheduler import (
    Scheduler,
    SchoolCalendar,
    WindowParseError,
    parse_windows,
    plans_from_options,
)

from .conftest import TEST_OPTIONS

# Christmas holidays from Wed 2026-12-23 to Wed 2027-01-06.
CAL = SchoolCalendar([(date(2026, 12, 23), date(2027, 1, 6))])

DEFAULT_OPTIONS = SHIPPED | TEST_OPTIONS


def test_day_types() -> None:
    assert CAL.day_type(date(2026, 12, 2)) == "school_day"  # Wednesday
    assert CAL.day_type(date(2026, 12, 5)) == "free_day"  # Saturday
    assert CAL.day_type(date(2026, 12, 6)) == "eve_of_school_day"  # Sunday
    assert CAL.day_type(date(2026, 12, 22)) == "school_day"
    assert CAL.day_type(date(2026, 12, 23)) == "free_day"
    # Last holiday day is Wed 2027-01-06 -> eve, Thursday school again.
    assert CAL.day_type(date(2027, 1, 6)) == "eve_of_school_day"


def test_monday_holiday_cancels_sunday_eve() -> None:
    cal = SchoolCalendar([(date(2026, 5, 25), date(2026, 5, 25))])  # Whit Monday
    assert cal.day_type(date(2026, 5, 24)) == "free_day"
    assert cal.day_type(date(2026, 5, 25)) == "eve_of_school_day"


def test_parse_windows() -> None:
    windows = parse_windows("08:00-16:00=10, 06:00-08:00=5;16:00-24:00=15")
    assert [(w.start, w.end, w.interval) for w in windows] == [
        (360, 480, 5),
        (480, 960, 10),
        (960, 1440, 15),
    ]
    assert parse_windows("") == ()


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        ("06:00-08:00", "invalid_format"),
        ("6-8=5", "invalid_format"),
        ("06:00-25:00=5", "invalid_time"),
        ("06:61-08:00=5", "invalid_time"),
        ("08:00-06:00=5", "end_before_start"),
        ("06:00-08:00=1", "interval_too_small"),
        ("06:00-09:00=5, 08:00-10:00=5", "overlap"),
    ],
)
def test_parse_errors(text: str, reason: str) -> None:
    with pytest.raises(WindowParseError) as err:
        parse_windows(text)
    assert err.value.reason == reason


def _local(
    hass: HomeAssistant, y: int, mo: int, d: int, h: int, mi: int = 0
) -> datetime:
    return datetime(y, mo, d, h, mi, tzinfo=dt_util.get_default_time_zone())


async def test_interval_at_boundaries(hass: HomeAssistant, berlin: None) -> None:
    sched = Scheduler(DEFAULT_OPTIONS, CAL)
    assert sched.interval_at(_local(hass, 2026, 12, 2, 5, 59)) == 60
    assert sched.interval_at(_local(hass, 2026, 12, 2, 6, 0)) == 5
    assert sched.interval_at(_local(hass, 2026, 12, 2, 7, 59)) == 5
    assert sched.interval_at(_local(hass, 2026, 12, 2, 8, 0)) == 10
    assert sched.interval_at(_local(hass, 2026, 12, 2, 16, 0)) == 15
    assert sched.interval_at(_local(hass, 2026, 12, 2, 21, 0)) == 60
    assert sched.interval_at(_local(hass, 2026, 12, 6, 18, 0)) == 15  # Sunday eve
    assert sched.interval_at(_local(hass, 2026, 12, 5, 12, 0)) == 60  # Saturday
    assert sched.interval_at(_local(hass, 2026, 12, 5, 23, 0)) == 180
    assert sched.websocket_allowed(_local(hass, 2026, 12, 2, 10, 0))
    assert not sched.websocket_allowed(_local(hass, 2026, 12, 5, 12, 0))


async def test_plan_jitter_range(hass: HomeAssistant, berlin: None) -> None:
    sched = Scheduler(DEFAULT_OPTIONS, CAL, rng=random.Random(1))
    now = _local(hass, 2026, 12, 2, 10, 0)
    for _ in range(200):
        plan = sched.plan(now)
        delta = (plan.when - now).total_seconds()
        assert 10 * 60 * 0.85 <= delta <= 10 * 60 * 1.15
        assert plan.interval == 10


async def test_plan_switches_at_shorter_window(
    hass: HomeAssistant, berlin: None
) -> None:
    sched = Scheduler(DEFAULT_OPTIONS, CAL, rng=random.Random(2))
    now = _local(hass, 2026, 12, 2, 5, 50)  # 60 min interval, 06:00 starts 5 min
    plan = sched.plan(now)
    start = _local(hass, 2026, 12, 2, 6, 0)
    assert start <= plan.when <= start + timedelta(seconds=45)


async def test_plan_min_spacing(hass: HomeAssistant, berlin: None) -> None:
    opts = DEFAULT_OPTIONS | {"windows_school_day": "00:00-24:00=2"}
    sched = Scheduler(opts, CAL, rng=random.Random(3))
    now = _local(hass, 2026, 12, 2, 10, 0)
    for _ in range(50):
        plan = sched.plan(now, last_poll=now)
        assert plan.when - now >= timedelta(seconds=120)


async def test_interval_clamp_and_slow_mode(hass: HomeAssistant, berlin: None) -> None:
    opts = DEFAULT_OPTIONS | {"default_school_day": 1}
    sched = Scheduler(opts, CAL)
    assert sched.interval_at(_local(hass, 2026, 12, 2, 23, 0)) == 2
    slow = Scheduler(DEFAULT_OPTIONS | {"debug_slow_mode": True}, CAL)
    assert slow.interval_at(_local(hass, 2026, 12, 2, 7, 0)) == 30
    assert slow.interval_at(_local(hass, 2026, 12, 5, 23, 0)) == 180


async def test_next_change(hass: HomeAssistant, berlin: None) -> None:
    sched = Scheduler(DEFAULT_OPTIONS, CAL)
    assert sched.next_change(_local(hass, 2026, 12, 2, 10, 0)) == _local(
        hass, 2026, 12, 2, 16, 0
    )
    assert sched.next_change(_local(hass, 2026, 12, 2, 22, 0)) == _local(
        hass, 2026, 12, 3, 0, 0
    )


def test_shipped_defaults_are_conservative() -> None:
    """Learned live: at most hourly, twice an hour before school, WS then."""
    sched = Scheduler(SHIPPED, CAL)
    plans = plans_from_options(SHIPPED)
    assert plans  # all default windows parse
    berlin = dt_util.get_default_time_zone()
    wednesday = datetime(2026, 12, 2, tzinfo=berlin)
    for hour in range(24):
        when = wednesday.replace(hour=hour)
        expected = 30 if 6 <= hour < 8 else 60 if hour < 16 or hour >= 21 else 90
        assert sched.interval_at(when) == expected, hour
        assert sched.websocket_allowed(when) is (6 <= hour < 8), hour
