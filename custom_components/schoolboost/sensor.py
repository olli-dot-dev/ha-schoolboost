"""Sensors."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import EntityCategory, UnitOfTime
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .const import (
    DAY_TYPES,
    MAX_REQUESTS_PER_DAY,
    MAX_REQUESTS_PER_HOUR,
)
from .coordinator import DailyCoordinator, MessagesCoordinator
from .entity import StatusEntity, account_device, chat_device, child_device
from .models import Chat, Child, Lesson, sick_leave_summary

if TYPE_CHECKING:
    from . import SchoolboostConfigEntry
    from .manager import SchoolboostManager

PARALLEL_UPDATES = 0
MAX_LIST_ATTR = 20


def truncate(text: str, limit: int) -> str:
    """Single-line state text no longer than `limit`."""
    flat = " ".join(text.split())
    return flat if len(flat) <= limit else flat[: max(0, limit - 1)].rstrip() + "…"


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


async def async_setup_entry(
    hass: HomeAssistant,
    entry: SchoolboostConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Account sensors now; chat and child sensors as they appear."""
    manager = entry.runtime_data
    async_add_entities(
        [
            *(MessagesSensor(manager, d) for d in ACCOUNT_MESSAGE_SENSORS),
            NextHolidaySensor(manager),
            DayTypeSensor(manager),
            NextUpdateSensor(manager),
            PollIntervalSensor(manager),
            RequestsTodaySensor(manager),
            StatusSensor(manager),
        ]
    )

    known_chats: set[str] = set()
    known_children: set[str] = set()

    @callback
    def _add_chats() -> None:
        new = [
            c for c in manager.messages.data.chats.values() if c.id not in known_chats
        ]
        if not new:
            return
        known_chats.update(c.id for c in new)
        async_add_entities(
            ChatSensor(manager, chat.id, d) for chat in new for d in CHAT_SENSORS
        )

    @callback
    def _add_children() -> None:
        new = [c for c in manager.daily.data.children if c.id not in known_children]
        if not new:
            return
        known_children.update(c.id for c in new)
        async_add_entities(
            ChildSensor(manager, child.id, d) for child in new for d in CHILD_SENSORS
        )

    _add_chats()
    _add_children()
    entry.async_on_unload(manager.messages.async_add_listener(_add_chats))
    entry.async_on_unload(manager.daily.async_add_listener(_add_children))


# --- account: message data --------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class MsgDesc:
    """Account sensor fed by the messages coordinator."""

    key: str
    value: Callable[[SchoolboostManager], Any]
    attrs: Callable[[SchoolboostManager], dict[str, Any] | None] = lambda _m: None
    state_class: SensorStateClass | None = None


def _last_message_value(m: SchoolboostManager) -> str | None:
    last = m.messages.data.last_message
    return truncate(last[1].text, m.max_text_length) if last else None


def _last_message_attrs(m: SchoolboostManager) -> dict[str, Any] | None:
    last = m.messages.data.last_message
    if not last:
        return None
    chat, msg = last
    return {
        "chat_name": chat.name,
        "sender": msg.sender,
        "created_at": _iso(msg.created_at),
        "full_text": msg.text,
        "has_attachments": msg.has_attachments,
        "chat_id": chat.id,
        "message_id": msg.id,
    }


def _last_notification_value(m: SchoolboostManager) -> str | None:
    note = m.messages.data.last_notification
    return truncate(note.title or note.text, m.max_text_length) if note else None


def _last_notification_attrs(m: SchoolboostManager) -> dict[str, Any] | None:
    note = m.messages.data.last_notification
    if not note:
        return None
    return {"text": note.text, "occurred_at": _iso(note.occurred_at)}


def _sick_attrs(m: SchoolboostManager) -> dict[str, Any] | None:
    if m.sick_leaves is None:
        return None
    child_ids = [c.id for c in m.daily.data.children]
    return {
        "items": [
            sick_leave_summary(raw, child_ids) for raw in m.sick_leaves[:MAX_LIST_ATTR]
        ]
    }


ACCOUNT_MESSAGE_SENSORS = (
    MsgDesc(
        key="unread_messages",
        value=lambda m: (
            m.messages.data.unread_messages if m.messages.data.fetched_at else None
        ),
        state_class=SensorStateClass.MEASUREMENT,
    ),
    MsgDesc(
        key="unread_notifications",
        value=lambda m: m.messages.data.unread_notifications,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    MsgDesc(key="last_message", value=_last_message_value, attrs=_last_message_attrs),
    MsgDesc(
        key="last_notification",
        value=_last_notification_value,
        attrs=_last_notification_attrs,
    ),
    MsgDesc(
        key="sick_leaves_open",
        value=lambda m: len(m.sick_leaves) if m.sick_leaves is not None else None,
        attrs=_sick_attrs,
    ),
)


class MessagesSensor(CoordinatorEntity[MessagesCoordinator], SensorEntity):
    """Account sensor from the messages coordinator."""

    _attr_has_entity_name = True

    def __init__(self, manager: SchoolboostManager, desc: MsgDesc) -> None:
        """Set up."""
        super().__init__(manager.messages)
        self.manager = manager
        self.desc = desc
        self._attr_translation_key = desc.key
        self._attr_unique_id = f"{manager.entry.entry_id}_{desc.key}"
        self._attr_device_info = account_device(manager)
        self._attr_state_class = desc.state_class

    @property
    def available(self) -> bool:
        """Keep last values while paused."""
        return True

    @property
    def native_value(self) -> Any:
        """State."""
        return self.desc.value(self.manager)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Attributes."""
        return self.desc.attrs(self.manager)


# --- account: daily data ----------------------------------------------------


class NextHolidaySensor(CoordinatorEntity[DailyCoordinator], SensorEntity):
    """Start of the next (or current) school vacation."""

    _attr_has_entity_name = True
    _attr_translation_key = "next_holiday"
    _attr_device_class = SensorDeviceClass.TIMESTAMP

    def __init__(self, manager: SchoolboostManager) -> None:
        """Set up."""
        super().__init__(manager.daily)
        self.manager = manager
        self._attr_unique_id = f"{manager.entry.entry_id}_next_holiday"
        self._attr_device_info = account_device(manager)

    @property
    def available(self) -> bool:
        """Keep last values while paused."""
        return True

    def _holiday(self) -> Any:
        today = dt_util.now().date()
        vacations = sorted(
            (
                h
                for h in self.coordinator.data.holidays
                if h.type == "school_vacation" and h.end >= today
            ),
            key=lambda h: h.start,
        )
        return vacations[0] if vacations else None

    @property
    def native_value(self) -> datetime | None:
        """Start as local midnight."""
        holiday = self._holiday()
        return dt_util.start_of_local_day(holiday.start) if holiday else None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Name and end."""
        holiday = self._holiday()
        if holiday is None:
            return None
        return {"name": holiday.name, "end": holiday.end.isoformat()}


# --- account: diagnostics ---------------------------------------------------


class DayTypeSensor(StatusEntity, SensorEntity):
    """school_day / eve_of_school_day / free_day."""

    _attr_device_class = SensorDeviceClass.ENUM
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, manager: SchoolboostManager) -> None:
        """Set up."""
        super().__init__(manager, "day_type")
        self._attr_options = list(DAY_TYPES)

    async def async_added_to_hass(self) -> None:
        """Also update on the minute tick (midnight)."""
        await super().async_added_to_hass()
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, f"{self.manager.signal}_tick", self.async_write_ha_state
            )
        )

    @property
    def native_value(self) -> str:
        """Today's type."""
        return self.manager.scheduler.day_type(dt_util.utcnow())


class NextUpdateSensor(StatusEntity, SensorEntity):
    """Next planned sync."""

    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, manager: SchoolboostManager) -> None:
        """Set up."""
        super().__init__(manager, "next_update")

    @property
    def native_value(self) -> datetime | None:
        """Timestamp."""
        return self.manager.next_update


class PollIntervalSensor(StatusEntity, SensorEntity):
    """Currently effective interval."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_native_unit_of_measurement = UnitOfTime.MINUTES
    _attr_device_class = SensorDeviceClass.DURATION

    def __init__(self, manager: SchoolboostManager) -> None:
        """Set up."""
        super().__init__(manager, "poll_interval")

    @property
    def native_value(self) -> int | None:
        """Minutes."""
        return self.manager.current_interval


class RequestsTodaySensor(StatusEntity, SensorEntity):
    """API requests today."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_state_class = SensorStateClass.TOTAL_INCREASING

    def __init__(self, manager: SchoolboostManager) -> None:
        """Set up."""
        super().__init__(manager, "requests_today")

    @property
    def native_value(self) -> int:
        """Count."""
        return self.manager.budget.requests_today()

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Hour count and caps."""
        return {
            "requests_last_hour": self.manager.budget.requests_last_hour(),
            "limit_per_hour": MAX_REQUESTS_PER_HOUR,
            "limit_per_day": MAX_REQUESTS_PER_DAY,
        }


class StatusSensor(StatusEntity, SensorEntity):
    """ok / paused, with the pause reason."""

    _attr_device_class = SensorDeviceClass.ENUM
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, manager: SchoolboostManager) -> None:
        """Set up."""
        super().__init__(manager, "status")
        self._attr_options = ["ok", "paused"]

    @property
    def native_value(self) -> str:
        """State."""
        return "paused" if self.manager.paused else "ok"

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Pause details."""
        pause = self.manager.pause
        if pause is None:
            return None
        return {
            "reason": pause.kind,
            "http_status": pause.http_status,
            "procedure": pause.procedure,
            "since": pause.since,
        }


# --- chats ------------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class ChatDesc:
    """Per-chat sensor."""

    key: str
    value: Callable[[Chat, int], Any]
    attrs: Callable[[Chat], dict[str, Any] | None] = lambda _c: None
    state_class: SensorStateClass | None = None


def _chat_msg_attrs(chat: Chat) -> dict[str, Any] | None:
    msg = chat.last_message
    if msg is None or not msg.visible:
        return None
    return {
        "full_text": msg.text,
        "sender": msg.sender,
        "created_at": _iso(msg.created_at),
        "has_attachments": msg.has_attachments,
        "attachment_count": msg.attachment_count,
    }


CHAT_SENSORS = (
    ChatDesc(
        key="chat_last_message",
        value=lambda c, n: (
            truncate(c.last_message.text, n)
            if c.last_message and c.last_message.visible
            else None
        ),
        attrs=_chat_msg_attrs,
    ),
    ChatDesc(
        key="chat_unread",
        value=lambda c, _n: c.unread,
        state_class=SensorStateClass.MEASUREMENT,
    ),
)


class ChatSensor(CoordinatorEntity[MessagesCoordinator], SensorEntity):
    """Sensor for one chat; unavailable once the chat disappears."""

    _attr_has_entity_name = True

    def __init__(
        self, manager: SchoolboostManager, chat_id: str, desc: ChatDesc
    ) -> None:
        """Set up."""
        super().__init__(manager.messages)
        self.manager = manager
        self.chat_id = chat_id
        self.desc = desc
        chat = manager.messages.data.chats[chat_id]
        self._attr_translation_key = desc.key
        self._attr_unique_id = f"{manager.entry.entry_id}_chat_{chat_id}_{desc.key}"
        self._attr_device_info = chat_device(manager, chat)
        self._attr_state_class = desc.state_class
        self._last: Chat = chat

    @property
    def _chat(self) -> Chat | None:
        chat = self.coordinator.data.chats.get(self.chat_id)
        if chat is not None:
            self._last = chat
        return chat

    @property
    def available(self) -> bool:
        """Gone from the API -> unavailable (paused keeps the last data)."""
        return self._chat is not None

    @property
    def native_value(self) -> Any:
        """State."""
        return self.desc.value(self._chat or self._last, self.manager.max_text_length)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Attributes."""
        return self.desc.attrs(self._chat or self._last)


# --- children ---------------------------------------------------------------


def _at(day: date, lesson_time: Any) -> datetime | None:
    if lesson_time is None:
        return None
    return dt_util.start_of_local_day(day).replace(
        hour=lesson_time.hour, minute=lesson_time.minute
    )


def _lesson_list(lessons: list[Lesson]) -> list[dict[str, Any]]:
    return [les.as_attr() for les in lessons]


@dataclass(frozen=True, kw_only=True)
class ChildDesc:
    """Per-child sensor."""

    key: str
    value: Callable[[ChildContext], Any]
    attrs: Callable[[ChildContext], dict[str, Any] | None] = lambda _c: None
    device_class: SensorDeviceClass | None = None


@dataclass
class ChildContext:
    """Everything a child sensor needs, computed per state write."""

    manager: SchoolboostManager
    child: Child
    now: datetime

    @property
    def today(self) -> date:
        """Local date."""
        return dt_util.as_local(self.now).date()

    def lessons(self, day: date) -> list[Lesson]:
        """Lessons on a school day, none on free days."""
        if not self.manager.scheduler.calendar.is_school_day(day):
            return []
        return self.child.lessons_on(day.weekday())

    def next_school_day(self) -> date | None:
        """Next school day after today."""
        return self.manager.scheduler.calendar.next_school_day(self.today)

    def next_lesson(self) -> tuple[date, Lesson] | None:
        """Next lesson that has not started yet (today or later)."""
        day = self.today
        for _ in range(21):
            for lesson in self.lessons(day):
                start = _at(day, lesson.start)
                if start is not None and start > self.now:
                    return day, lesson
            day += timedelta(days=1)
        return None


def _next_lesson_attrs(ctx: ChildContext) -> dict[str, Any] | None:
    found = ctx.next_lesson()
    if not found:
        return None
    day, lesson = found
    return {
        "start": _iso(_at(day, lesson.start)),
        "end": _iso(_at(day, lesson.end)),
        "teacher": lesson.teacher,
        "room": lesson.room,
        "period": lesson.period,
    }


def _first_start(ctx: ChildContext) -> datetime | None:
    lessons = [les for les in ctx.lessons(ctx.today) if les.start]
    return (
        _at(ctx.today, min(les.start for les in lessons if les.start))
        if lessons
        else None
    )


def _last_end(ctx: ChildContext) -> datetime | None:
    lessons = [les for les in ctx.lessons(ctx.today) if les.end]
    return (
        _at(ctx.today, max(les.end for les in lessons if les.end)) if lessons else None
    )


def _tomorrow_attrs(ctx: ChildContext) -> dict[str, Any] | None:
    day = ctx.next_school_day()
    if day is None:
        return None
    return {"date": day.isoformat(), "lessons": _lesson_list(ctx.lessons(day))}


CHILD_SENSORS = (
    ChildDesc(
        key="class",
        value=lambda ctx: ctx.child.class_name,
        attrs=lambda ctx: {"ogs": ctx.child.ogs},
    ),
    ChildDesc(
        key="lessons_today",
        value=lambda ctx: len(ctx.lessons(ctx.today)),
        attrs=lambda ctx: {"lessons": _lesson_list(ctx.lessons(ctx.today))},
    ),
    ChildDesc(
        key="school_start_today",
        value=_first_start,
        device_class=SensorDeviceClass.TIMESTAMP,
    ),
    ChildDesc(
        key="school_end_today",
        value=_last_end,
        device_class=SensorDeviceClass.TIMESTAMP,
    ),
    ChildDesc(
        key="next_lesson",
        value=lambda ctx: found[1].subject if (found := ctx.next_lesson()) else None,
        attrs=_next_lesson_attrs,
    ),
    ChildDesc(
        key="lessons_tomorrow",
        value=lambda ctx: (
            len(ctx.lessons(day)) if (day := ctx.next_school_day()) else None
        ),
        attrs=_tomorrow_attrs,
    ),
)


class ChildSensor(CoordinatorEntity[DailyCoordinator], SensorEntity):
    """Sensor for one child."""

    _attr_has_entity_name = True

    def __init__(
        self, manager: SchoolboostManager, child_id: str, desc: ChildDesc
    ) -> None:
        """Set up."""
        super().__init__(manager.daily)
        self.manager = manager
        self.child_id = child_id
        self.desc = desc
        child = next(c for c in manager.daily.data.children if c.id == child_id)
        self._attr_translation_key = desc.key
        self._attr_unique_id = f"{manager.entry.entry_id}_child_{child_id}_{desc.key}"
        self._attr_device_info = child_device(manager, child)
        self._attr_device_class = desc.device_class
        self._last = child

    async def async_added_to_hass(self) -> None:
        """Re-evaluate every minute (lessons pass, days change)."""
        await super().async_added_to_hass()
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, f"{self.manager.signal}_tick", self.async_write_ha_state
            )
        )

    def _ctx(self) -> ChildContext:
        child = next(
            (c for c in self.coordinator.data.children if c.id == self.child_id),
            self._last,
        )
        self._last = child
        return ChildContext(self.manager, child, dt_util.utcnow())

    @property
    def available(self) -> bool:
        """Child no longer listed -> unavailable."""
        return any(c.id == self.child_id for c in self.coordinator.data.children)

    def _hidden(self, ctx: ChildContext) -> bool:
        """Timetable sensors stay empty while the school withholds it."""
        return not ctx.child.timetable_released and self.desc.key != "class"

    @property
    def native_value(self) -> Any:
        """State."""
        ctx = self._ctx()
        return None if self._hidden(ctx) else self.desc.value(ctx)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Attributes."""
        ctx = self._ctx()
        if self._hidden(ctx):
            return {"timetable_released": False}
        return self.desc.attrs(ctx)
