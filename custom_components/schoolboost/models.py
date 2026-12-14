"""Defensive parsing of schoolboost API payloads into small dataclasses."""

from __future__ import annotations

import html
import json
import re
from dataclasses import dataclass, field
from datetime import date, datetime, time
from typing import Any

from homeassistant.util import dt as dt_util


def as_dict(value: Any) -> dict[str, Any]:
    """The value if it is a dict, else an empty dict."""
    return value if isinstance(value, dict) else {}


def as_list(value: Any) -> list[Any]:
    """The value if it is a list, else an empty list."""
    return value if isinstance(value, list) else []


def parse_dt(value: Any) -> datetime | None:
    """ISO string (or epoch ms) to an aware UTC datetime."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return dt_util.utc_from_timestamp(value / 1000)
    if not isinstance(value, str):
        return None
    parsed = dt_util.parse_datetime(value)
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt_util.get_default_time_zone())
    return dt_util.as_utc(parsed)


def parse_date(value: Any) -> date | None:
    """Date from `YYYY-MM-DD...`."""
    if not isinstance(value, str) or len(value) < 10:  # noqa: PLR2004
        return None
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None


def parse_time(value: Any) -> time | None:
    """`08:00`, `08:00:00` or an ISO datetime to a time of day."""
    if not isinstance(value, str):
        return None
    if "T" in value:
        parsed = parse_dt(value)
        return dt_util.as_local(parsed).time() if parsed else None
    match = re.match(r"^(\d{1,2}):(\d{2})", value)
    if not match:
        return None
    hour, minute = int(match[1]), int(match[2])
    if hour > 23 or minute > 59:  # noqa: PLR2004
        return None
    return time(hour, minute)


_TAG_BREAK = re.compile(r"<\s*(br|/p|/div|/li|/h\d)\s*/?\s*>", re.IGNORECASE)
_TAG = re.compile(r"<[^>]+>")


def strip_html(value: Any) -> str:
    """Plain text from an HTML snippet."""
    if not isinstance(value, str):
        return ""
    text = _TAG_BREAK.sub("\n", value)
    text = html.unescape(_TAG.sub("", text)).replace("\xa0", " ")
    text = re.sub(r"[ \t]+", " ", text)
    return re.sub(r"\n\s*\n+", "\n", text).strip()


def _name(value: Any) -> str | None:
    """A display name from a string or a {name|fullName|shortName} object."""
    if isinstance(value, str):
        return value or None
    data = as_dict(value)
    for key in ("name", "fullName", "displayName", "shortName", "title", "label"):
        if isinstance(data.get(key), str) and data[key]:
            return str(data[key])
    return None


def _short_names(value: Any) -> str | None:
    names = [
        str(n)
        for item in as_list(value)
        if isinstance(n := as_dict(item).get("shortName"), str) and n
    ]
    return ", ".join(names) if names else None


def _names(value: Any) -> str | None:
    names = [n for item in as_list(value) if (n := _name(item))]
    return ", ".join(names) if names else None


@dataclass(frozen=True)
class Message:
    """One chat message."""

    id: str
    chat_id: str
    created_at: datetime | None
    text: str
    sender: str | None
    has_attachments: bool
    attachment_count: int
    deleted: bool
    system: bool

    @property
    def visible(self) -> bool:
        """Not deleted and not a system message."""
        return not self.deleted and not self.system

    @classmethod
    def parse(cls, raw: Any, chat_id: str = "") -> Message | None:
        """Parse a message, None if it has no id."""
        data = as_dict(raw)
        if not data.get("id"):
            return None
        sender = as_dict(data.get("sender"))
        attachments = as_list(data.get("attachments"))
        return cls(
            id=str(data["id"]),
            chat_id=str(data.get("chatId") or chat_id),
            created_at=parse_dt(data.get("createdAt")),
            text=str(data.get("content") or ""),
            sender=_name(sender.get("fullName")) or _name(sender.get("shortName")),
            has_attachments=bool(data.get("hasAttachments") or attachments),
            attachment_count=len(attachments),
            deleted=data.get("deletedAt") is not None,
            system=data.get("systemKind") is not None,
        )


@dataclass(frozen=True)
class Chat:
    """A chat or channel."""

    id: str
    type: str
    name: str
    unread: int
    last_message_at: datetime | None
    last_message: Message | None

    @classmethod
    def parse(cls, raw: Any) -> Chat | None:
        """Parse a chat from getMyChats, None if it has no id."""
        data = as_dict(raw)
        if not data.get("id"):
            return None
        chat_id = str(data["id"])
        messages = [
            m
            for item in as_list(data.get("messages"))
            if (m := Message.parse(item, chat_id))
        ]
        messages.sort(
            key=lambda m: m.created_at or datetime.min.replace(tzinfo=dt_util.UTC)
        )
        unread = data.get("unreadCount")
        return cls(
            id=chat_id,
            type=str(data.get("type") or "UNKNOWN"),
            name=str(data.get("name") or "").strip() or chat_id[:8],
            unread=unread
            if isinstance(unread, int) and not isinstance(unread, bool)
            else 0,
            last_message_at=parse_dt(data.get("lastMessageAt"))
            or (messages[-1].created_at if messages else None),
            last_message=messages[-1] if messages else None,
        )


@dataclass(frozen=True)
class Notification:
    """One entry of the notification feed."""

    id: str
    title: str
    text: str
    occurred_at: datetime | None
    is_read: bool

    @classmethod
    def parse(cls, raw: Any) -> Notification | None:
        """Parse a feed item, None if it has no id."""
        data = as_dict(raw)
        if not data.get("id"):
            return None
        return cls(
            id=str(data["id"]),
            title=strip_html(data.get("title")),
            text=strip_html(data.get("body")),
            occurred_at=parse_dt(data.get("occurredAt")),
            is_read=bool(data.get("isRead")),
        )


@dataclass(frozen=True)
class Lesson:
    """One timetable slot."""

    weekday: int  # 0 = Monday
    period: int | None
    start: time | None
    end: time | None
    subject: str | None
    teacher: str | None
    room: str | None
    subject_short: str | None = None

    def as_attr(self) -> dict[str, Any]:
        """Attribute representation."""
        return {
            "period": self.period,
            "start": self.start.strftime("%H:%M") if self.start else None,
            "end": self.end.strftime("%H:%M") if self.end else None,
            "subject": self.subject,
            "subject_short": self.subject_short,
            "teacher": self.teacher,
            "room": self.room,
        }


def _weekday_offset(values: set[int]) -> int:
    """Value that means Monday.

    Unverified convention: Mon=1 (ISO and Sun=0 coincide on weekdays). Only
    switch to Mon=0 if a 0 appears and Friday-as-5 does not.
    """
    return 0 if 0 in values and 5 not in values else 1  # noqa: PLR2004


def structure(value: Any, depth: int = 0) -> Any:
    """Keys and type names only (never values), list items merged; for debug logs."""
    if depth > 5:  # noqa: PLR2004
        return "…"
    if isinstance(value, dict):
        return {k: structure(v, depth + 1) for k, v in sorted(value.items())}
    if isinstance(value, list):
        shapes = [structure(item, depth + 1) for item in value]
        merged: Any = None
        for item in shapes:
            merged = _merge_shape(merged, item)
        return [] if merged is None else [merged]
    return type(value).__name__


def _merge_shape(a: Any, b: Any) -> Any:
    if a is None or a == "NoneType":
        return b
    if b is None or b == "NoneType":
        return a
    if isinstance(a, dict) and isinstance(b, dict):
        return {k: _merge_shape(a.get(k), b.get(k)) for k in sorted({*a, *b})}
    if isinstance(a, list) and isinstance(b, list):
        return (
            [_merge_shape(a[0] if a else None, b[0] if b else None)] if a or b else []
        )
    if a == b:
        return a
    return f"{a}|{b}" if isinstance(a, str) and isinstance(b, str) else a


def parse_timetable(raw: Any) -> list[Lesson]:
    """Lessons from parents/getChildTimetable."""
    entries = [as_dict(e) for e in as_list(as_dict(raw).get("entries"))]
    days = {e["dayOfWeek"] for e in entries if isinstance(e.get("dayOfWeek"), int)}
    offset = _weekday_offset(days)
    lessons: list[Lesson] = []
    for entry in entries:
        day = entry.get("dayOfWeek")
        if not isinstance(day, int):
            continue
        weekday = (day - offset) % 7
        period = as_dict(entry.get("period"))
        custom = as_dict(entry.get("customSlot"))
        number = period.get("periodNumber")
        lessons.append(
            Lesson(
                weekday=weekday,
                period=number if isinstance(number, int) else None,
                start=parse_time(period.get("startTime") or custom.get("startTime")),
                end=parse_time(period.get("endTime") or custom.get("endTime")),
                subject=_names(entry.get("subjects")) or _name(custom),
                teacher=_names(entry.get("teachers")),
                room=_names(entry.get("rooms")),
                subject_short=_short_names(entry.get("subjects")),
            )
        )
    lessons.sort(key=lambda les: (les.weekday, les.start or time.min, les.period or 0))
    return lessons


@dataclass(frozen=True)
class Child:
    """A child of the parent account."""

    id: str
    name: str
    class_name: str | None
    ogs: bool
    lessons: list[Lesson] = field(default_factory=list)
    # False while the school has not released the timetable to parents.
    timetable_released: bool = True

    @classmethod
    def parse(cls, raw: Any) -> Child | None:
        """Parse an entry of parents/getChildren."""
        data = as_dict(raw)
        if not data.get("id"):
            return None
        return cls(
            id=str(data["id"]),
            name=str(data.get("fullName") or "").strip() or str(data["id"])[:8],
            class_name=_str(data.get("className")),
            ogs=bool(data.get("isOgs")),
        )

    def lessons_on(self, weekday: int) -> list[Lesson]:
        """Lessons for a weekday (0 = Monday)."""
        return [les for les in self.lessons if les.weekday == weekday]


def _str(value: Any) -> str | None:
    return str(value) if value not in (None, "") else None


SICK_START_KEYS = ("startDate", "from", "start", "date")
SICK_END_KEYS = ("endDate", "to", "end", "until")


def _local_day(value: Any) -> str | None:
    """`YYYY-MM-DD` stays as is; a datetime becomes its local calendar day."""
    if isinstance(value, str) and len(value) == 10:  # noqa: PLR2004
        day = parse_date(value)
        return day.isoformat() if day else None
    moment = parse_dt(value)
    return dt_util.as_local(moment).date().isoformat() if moment else None


def sick_leave_summary(raw: Any, child_ids: list[str]) -> dict[str, str | None]:
    """Only what the card shows: whose sick leave, from when, until when.

    The record's shape is not verified yet (spec 14), so everything else it
    may carry (reasons, notes, contacts) stays out of states and recorder.
    The child is found by its known id anywhere in the record; nothing but
    an id we already know is ever copied.
    """
    data = as_dict(raw)
    text = json.dumps(raw, default=str)
    child = next((cid for cid in child_ids if cid and cid in text), None)

    def first(keys: tuple[str, ...]) -> str | None:
        for key in keys:
            if (day := _local_day(data.get(key))) is not None:
                return day
        return None

    return {
        "child_id": child,
        "start": first(SICK_START_KEYS),
        "end": first(SICK_END_KEYS),
    }


@dataclass(frozen=True)
class CalendarItem:
    """A school event or a holiday."""

    uid: str
    title: str
    description: str | None
    start: date | datetime
    end: date | datetime
    link: str | None = None

    @classmethod
    def parse_event(cls, raw: Any) -> CalendarItem | None:
        """Parse an entry of calendar/getUserEvents."""
        data = as_dict(raw)
        all_day = bool(data.get("allDay"))
        if all_day:
            start_d = parse_date(data.get("start"))
            end_d = parse_date(data.get("end")) or start_d
            if start_d is None or end_d is None:
                return None
            return cls(
                uid=str(data.get("id") or ""),
                title=str(data.get("title") or ""),
                description=strip_html(data.get("description")) or None,
                start=start_d,
                end=end_d,
                link=_str(data.get("link")),
            )
        start = parse_dt(data.get("start"))
        end = parse_dt(data.get("end")) or start
        if start is None or end is None:
            return None
        return cls(
            uid=str(data.get("id") or ""),
            title=str(data.get("title") or ""),
            description=strip_html(data.get("description")) or None,
            start=start,
            end=max(start, end),
            link=_str(data.get("link")),
        )


@dataclass(frozen=True)
class Holiday:
    """A holiday range (inclusive dates)."""

    name: str
    start: date
    end: date
    type: str

    @classmethod
    def parse(cls, raw: Any) -> Holiday | None:
        """Parse an entry of holidays/listPublicBySchool."""
        data = as_dict(raw)
        start = parse_date(
            data.get("start") or data.get("startDate") or data.get("date")
        )
        end = parse_date(data.get("end") or data.get("endDate")) or start
        if start is None or end is None:
            return None
        return cls(
            name=str(data.get("name") or ""),
            start=start,
            end=max(start, end),
            type=str(data.get("type") or "holiday"),
        )
