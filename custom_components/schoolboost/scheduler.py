"""Day types and adaptive poll intervals (spec 4.2/4.3)."""

from __future__ import annotations

import itertools
import random
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Any

from homeassistant.util import dt as dt_util

from .const import (
    DAY_EVE,
    DAY_FREE,
    DAY_SCHOOL,
    DAY_TYPES,
    DEBUG_SLOW_MIN_INTERVAL_MINUTES,
    JITTER_FRACTION,
    MIN_INTERVAL_MINUTES,
    MIN_POLL_SPACING,
    OPT_DEBUG_SLOW,
    OPT_WS_MAX_INTERVAL,
    WINDOW_OPTION_KEYS,
)

MINUTES_PER_DAY = 24 * 60
_WINDOW_RE = re.compile(
    r"^\s*(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})\s*=\s*(\d+)\s*$"
)


class WindowParseError(ValueError):
    """A window definition could not be parsed; `detail` names the culprit."""

    def __init__(self, reason: str, detail: str) -> None:
        """Keep a translation-friendly reason and the offending part."""
        super().__init__(f"{reason}: {detail}")
        self.reason = reason
        self.detail = detail


@dataclass(frozen=True)
class Window:
    """Minutes since midnight [start, end) polled every `interval` minutes."""

    start: int
    end: int
    interval: int


@dataclass(frozen=True)
class DayPlan:
    """Windows of one day type plus the fallback interval."""

    windows: tuple[Window, ...]
    default: int

    def interval_at(self, minute: int) -> int:
        """Interval in minutes for a minute of the day."""
        for window in self.windows:
            if window.start <= minute < window.end:
                return window.interval
        return self.default

    def boundaries(self) -> list[int]:
        """Minutes of the day where the interval may change."""
        points = {0}
        for window in self.windows:
            points.update((window.start, window.end))
        return sorted(p for p in points if p < MINUTES_PER_DAY)


def _minute(hour: str, minute: str, part: str) -> int:
    h, m = int(hour), int(minute)
    if m > 59 or h > 24 or (h == 24 and m):  # noqa: PLR2004
        raise WindowParseError("invalid_time", part)
    return h * 60 + m


def parse_windows(text: str) -> tuple[Window, ...]:
    """Parse `06:00-08:00=5, 08:00-16:00=10` into validated windows."""
    windows: list[Window] = []
    for raw in re.split(r"[,;\n]", text or ""):
        part = raw.strip()
        if not part:
            continue
        match = _WINDOW_RE.match(part)
        if not match:
            raise WindowParseError("invalid_format", part)
        start = _minute(match[1], match[2], part)
        end = _minute(match[3], match[4], part)
        interval = int(match[5])
        if end <= start:
            raise WindowParseError("end_before_start", part)
        if interval < MIN_INTERVAL_MINUTES:
            raise WindowParseError("interval_too_small", part)
        windows.append(Window(start, end, interval))
    windows.sort(key=lambda w: w.start)
    for prev, cur in itertools.pairwise(windows):
        if cur.start < prev.end:
            raise WindowParseError("overlap", f"{_fmt(prev)} / {_fmt(cur)}")
    return tuple(windows)


def _fmt(window: Window) -> str:
    return (
        f"{window.start // 60:02d}:{window.start % 60:02d}-"
        f"{window.end // 60:02d}:{window.end % 60:02d}"
    )


def plans_from_options(options: Mapping[str, Any]) -> dict[str, DayPlan]:
    """Build day plans; intervals are clamped to the lower bounds."""
    floor = (
        DEBUG_SLOW_MIN_INTERVAL_MINUTES
        if options.get(OPT_DEBUG_SLOW)
        else MIN_INTERVAL_MINUTES
    )
    plans: dict[str, DayPlan] = {}
    for day_type in DAY_TYPES:
        windows_key, default_key = WINDOW_OPTION_KEYS[day_type]
        windows = parse_windows(str(options[windows_key]))
        plans[day_type] = DayPlan(
            tuple(Window(w.start, w.end, max(floor, w.interval)) for w in windows),
            max(floor, int(options[default_key])),
        )
    return plans


def _to_date(value: Any) -> date | None:
    if not isinstance(value, str) or len(value) < 10:  # noqa: PLR2004
        return None
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None


def date_ranges(items: Iterable[Any]) -> list[tuple[date, date]]:
    """Inclusive (start, end) date ranges from loosely shaped items."""
    ranges: list[tuple[date, date]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        start = _to_date(item.get("start") or item.get("startDate") or item.get("date"))
        end = _to_date(item.get("end") or item.get("endDate")) or start
        if start and end:
            ranges.append((start, max(start, end)))
    return ranges


@dataclass
class SchoolCalendar:
    """Which days are school days."""

    off_ranges: list[tuple[date, date]] = field(default_factory=list)

    def is_school_day(self, day: date) -> bool:
        """Mon-Fri and not inside any holiday / free-day range."""
        if day.weekday() >= 5:  # noqa: PLR2004
            return False
        return not any(start <= day <= end for start, end in self.off_ranges)

    def day_type(self, day: date) -> str:
        """school_day, eve_of_school_day or free_day."""
        if self.is_school_day(day):
            return DAY_SCHOOL
        if self.is_school_day(day + timedelta(days=1)):
            return DAY_EVE
        return DAY_FREE

    def next_school_day(self, after: date, limit: int = 60) -> date | None:
        """The first school day after `after`."""
        day = after
        for _ in range(limit):
            day += timedelta(days=1)
            if self.is_school_day(day):
                return day
        return None


@dataclass(frozen=True)
class Schedule:
    """The result of planning one poll."""

    when: datetime
    interval: int
    day_type: str


class Scheduler:
    """Turns options + calendar into concrete next poll times."""

    def __init__(
        self,
        options: Mapping[str, Any],
        calendar: SchoolCalendar | None = None,
        rng: random.Random | None = None,
    ) -> None:
        """Parse the options once."""
        self.plans = plans_from_options(options)
        self.ws_max_interval = int(options.get(OPT_WS_MAX_INTERVAL, 15))
        self.calendar = calendar or SchoolCalendar()
        self._rng = rng or random.Random()  # noqa: S311 - jitter, not crypto

    def _at(self, local: datetime) -> tuple[str, int]:
        day_type = self.calendar.day_type(local.date())
        plan = self.plans[day_type]
        return day_type, plan.interval_at(local.hour * 60 + local.minute)

    def interval_at(self, when: datetime) -> int:
        """Configured interval in minutes at a point in time."""
        return self._at(dt_util.as_local(when))[1]

    def day_type(self, when: datetime) -> str:
        """Day type at a point in time."""
        return self.calendar.day_type(dt_util.as_local(when).date())

    def websocket_allowed(self, when: datetime) -> bool:
        """WS only in windows with a short enough interval."""
        return self.interval_at(when) <= self.ws_max_interval

    def _boundaries_after(self, local: datetime, horizon: datetime) -> list[datetime]:
        result: list[datetime] = []
        day = local.date()
        while True:
            midnight = dt_util.start_of_local_day(day)
            if midnight > horizon:
                return result
            plan = self.plans[self.calendar.day_type(day)]
            for minute in plan.boundaries():
                point = datetime.combine(
                    day, time(minute // 60, minute % 60), tzinfo=local.tzinfo
                )
                if local < point <= horizon:
                    result.append(point)
            day += timedelta(days=1)

    def next_change(self, now: datetime) -> datetime:
        """The next time the interval or WS permission may change."""
        local = dt_util.as_local(now)
        points = self._boundaries_after(local, local + timedelta(days=2))
        return points[0] if points else local + timedelta(days=1)

    def plan(self, now: datetime, last_poll: datetime | None = None) -> Schedule:
        """Next poll time with ±15 % jitter, never closer than 120 s."""
        local = dt_util.as_local(now)
        day_type, interval = self._at(local)
        jitter = 1 + self._rng.uniform(-JITTER_FRACTION, JITTER_FRACTION)
        when = local + timedelta(minutes=interval * jitter)
        # Switch earlier if a window with a shorter interval begins first.
        for point in self._boundaries_after(local, when):
            _, new_interval = self._at(point)
            if new_interval < interval:
                spread = new_interval * 60 * JITTER_FRACTION
                when = point + timedelta(seconds=self._rng.uniform(0, spread))
                break
        earliest = max(
            local + timedelta(seconds=1),
            (last_poll + MIN_POLL_SPACING) if last_poll else local,
        )
        return Schedule(max(when, earliest), interval, day_type)
