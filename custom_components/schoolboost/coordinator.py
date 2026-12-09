"""Coordinators: frequent message sync and daily school data.

Neither coordinator polls on its own (no update_interval). The manager
decides when to fetch and pushes results with `async_set_updated_data`, so
errors never reach the coordinator's retry/unavailable machinery and
entities keep their last values while paused.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from .api import SchoolboostClient, SchoolboostHttpError
from .const import (
    CHATS_MAX_PAGES,
    CHATS_PAGE_LIMIT,
    DOMAIN,
    MESSAGES_MAX_PAGES,
    MESSAGES_PAGE_LIMIT,
    SEEN_NOTIFICATIONS_KEEP,
)
from .models import (
    CalendarItem,
    Chat,
    Child,
    Holiday,
    Message,
    Notification,
    as_dict,
    as_list,
    parse_dt,
    parse_timetable,
    structure,
)
from .scheduler import date_ranges
from .storage import StateStore

_LOGGER = logging.getLogger(__name__)

FREE_DAYS_HORIZON_DAYS = 366
_EPOCH = datetime.min.replace(tzinfo=dt_util.UTC)


@dataclass
class MessagesData:
    """Result of one message sync."""

    chats: dict[str, Chat] = field(default_factory=dict)
    unread_notifications: int | None = None
    notifications: list[Notification] = field(default_factory=list)
    fetched_at: datetime | None = None

    @property
    def unread_messages(self) -> int:
        """Sum of unread counts over all chats."""
        return sum(chat.unread for chat in self.chats.values())

    @property
    def last_message(self) -> tuple[Chat, Message] | None:
        """Newest visible message across all chats."""
        best: tuple[Chat, Message] | None = None
        for chat in self.chats.values():
            msg = chat.last_message
            if msg is None or not msg.visible:
                continue
            if best is None or (msg.created_at or _EPOCH) > (
                best[1].created_at or _EPOCH
            ):
                best = (chat, msg)
        return best

    @property
    def last_notification(self) -> Notification | None:
        """Newest notification."""
        if not self.notifications:
            return None
        return max(self.notifications, key=lambda n: n.occurred_at or _EPOCH)


@dataclass
class NewItems:
    """Things to announce as events after a sync."""

    messages: list[tuple[Chat, Message]] = field(default_factory=list)
    notifications: list[Notification] = field(default_factory=list)


@dataclass
class DailyData:
    """Children, timetables, calendar and holidays."""

    children: list[Child] = field(default_factory=list)
    events: list[CalendarItem] = field(default_factory=list)
    holidays: list[Holiday] = field(default_factory=list)
    free_days: list[tuple[date, date]] = field(default_factory=list)
    timezone: str | None = None
    fetched_at: datetime | None = None

    @property
    def off_ranges(self) -> list[tuple[date, date]]:
        """All days without school."""
        return [(h.start, h.end) for h in self.holidays] + self.free_days


class MessagesCoordinator(DataUpdateCoordinator[MessagesData]):
    """Chats, unread counts and notifications."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        client: SchoolboostClient,
        store: StateStore,
        school_id: str,
    ) -> None:
        """No update_interval: the manager schedules."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN} messages",
            update_interval=None,
        )
        self.client = client
        self.store = store
        self.school_id = school_id
        self.data = MessagesData()
        self.known_chat_ids: set[str] = set()

    async def _async_update_data(self) -> MessagesData:
        data, _ = await self.async_fetch()
        return data

    async def async_fetch(
        self, *, force_feed: bool = False
    ) -> tuple[MessagesData, NewItems]:
        """One sync: getMyChats + getUnreadCounts, follow-ups only if needed."""
        state = self.store.state
        first = state.initialized_at is None
        chats = await self._fetch_chats()
        counts = await self.client.rpc("notifications/getUnreadCounts")
        unread_notifications = _count(counts)

        new = NewItems()
        for chat in chats:
            seen = state.chats.get(chat.id)
            if first:
                state.chats[chat.id] = _marker(chat.last_message)
                continue
            if seen is None:
                messages = await self._fetch_new_messages(
                    chat, None, parse_dt(state.initialized_at)
                )
            elif chat.last_message_at is not None and chat.last_message_at > (
                parse_dt(seen.get("created_at")) or _EPOCH
            ):
                messages = await self._fetch_new_messages(
                    chat, seen.get("id"), parse_dt(seen.get("created_at"))
                )
            else:
                continue
            new.messages.extend((chat, m) for m in messages if m.visible)

        previous = self.data
        notifications = previous.notifications
        if (
            first
            or force_feed
            or unread_notifications != state.notification_count
            or not previous.fetched_at
        ):
            feed = await self.client.rpc("notifications/getFeed", {})
            notifications = [
                n
                for item in as_list(as_dict(feed).get("items"))
                if (n := Notification.parse(item))
            ]
            seen_ids = set(state.notifications)
            if not first:
                new.notifications = sorted(
                    (n for n in notifications if n.id not in seen_ids),
                    key=lambda n: n.occurred_at or _EPOCH,
                )
            ids = [n.id for n in notifications if n.id not in seen_ids]
            state.notifications = (ids + state.notifications)[:SEEN_NOTIFICATIONS_KEEP]
        state.notification_count = unread_notifications

        if first:
            state.initialized_at = dt_util.utcnow().isoformat()
        self.store.schedule_save()
        self.known_chat_ids.update(c.id for c in chats)
        data = MessagesData(
            chats={c.id: c for c in chats},
            unread_notifications=unread_notifications,
            notifications=notifications,
            fetched_at=dt_util.utcnow(),
        )
        new.messages.sort(key=lambda item: item[1].created_at or _EPOCH)
        return data, new

    async def _fetch_chats(self) -> list[Chat]:
        chats: list[Chat] = []
        cursor: Any = None
        for _ in range(CHATS_MAX_PAGES):
            payload: dict[str, Any] = {
                "schoolId": self.school_id,
                "limit": CHATS_PAGE_LIMIT,
            }
            if cursor:
                payload["cursor"] = cursor
            result = as_dict(await self.client.rpc("chat/getMyChats", payload))
            chats.extend(
                c for raw in as_list(result.get("chats")) if (c := Chat.parse(raw))
            )
            cursor = result.get("nextCursor")
            if not cursor:
                break
        return chats

    async def _fetch_new_messages(
        self, chat: Chat, seen_id: str | None, seen_at: datetime | None
    ) -> list[Message]:
        """Messages newer than the marker, oldest first; updates the marker."""
        found: dict[str, Message] = {}
        newest: Message | None = None
        cursor: Any = None
        for _ in range(MESSAGES_MAX_PAGES):
            payload: dict[str, Any] = {
                "schoolId": self.school_id,
                "chatId": chat.id,
                "limit": MESSAGES_PAGE_LIMIT,
            }
            if cursor:
                payload["cursor"] = cursor
            result = as_dict(await self.client.rpc("message/getMessages", payload))
            page = [
                m
                for raw in as_list(result.get("messages"))
                if (m := Message.parse(raw, chat.id))
            ]
            reached = False
            for msg in page:
                if newest is None or (msg.created_at or _EPOCH) > (
                    newest.created_at or _EPOCH
                ):
                    newest = msg
                older = (
                    seen_at is not None
                    and msg.created_at is not None
                    and msg.created_at <= seen_at
                )
                if msg.id == seen_id or older:
                    reached = True
                    continue
                found[msg.id] = msg
            cursor = result.get("nextCursor")
            if reached or not cursor or result.get("hasMore") is False:
                break
        if newest is not None:
            self.store.state.chats[chat.id] = _marker(newest)
        elif chat.id not in self.store.state.chats:
            self.store.state.chats[chat.id] = _marker(None)
        return sorted(found.values(), key=lambda m: m.created_at or _EPOCH)

    async def async_fetch_sick_leaves(self) -> list[dict[str, Any]]:
        """Sick leaves, shape still unknown -> raw dicts."""
        result = await self.client.rpc("sickLeaves/list", {"schoolId": self.school_id})
        return [as_dict(item) for item in as_list(as_dict(result).get("data"))]


def _marker(msg: Message | None) -> dict[str, str | None]:
    return {
        "id": msg.id if msg else None,
        "created_at": msg.created_at.isoformat() if msg and msg.created_at else None,
    }


def _count(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    count = as_dict(value).get("count")
    return count if isinstance(count, int) and not isinstance(count, bool) else None


class DailyCoordinator(DataUpdateCoordinator[DailyData]):
    """Data that changes at most daily."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        client: SchoolboostClient,
        store: StateStore,
        school_id: str,
    ) -> None:
        """No update_interval: the manager schedules."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN} daily",
            update_interval=None,
        )
        self.client = client
        self.store = store
        self.school_id = school_id
        self.data = DailyData()

    async def _async_update_data(self) -> DailyData:
        return await self.async_fetch()

    async def async_fetch(self) -> DailyData:
        """Children + timetables, events, holidays, free days, feed settings."""
        school = {"schoolId": self.school_id}
        children_raw = as_list(await self.client.rpc("parents/getChildren", school))
        timetables: dict[str, Any] = {}
        for raw in children_raw:
            child = Child.parse(raw)
            if child is None:
                continue
            timetables[child.id] = await self._fetch_timetable(school, child.id)
        events_raw = as_dict(await self.client.rpc("calendar/getUserEvents", school))
        holidays_raw = as_dict(
            await self.client.rpc("holidays/listPublicBySchool", school)
        )
        free_days = await self._fetch_free_days()
        settings = as_dict(await self.client.rpc("calendarFeeds/getSettings", school))
        timezone = settings.get("timezone")
        # Cached so a restart need not repeat these ~8 requests. Only what is
        # parsed is kept (no ICS URL).
        cache: dict[str, Any] = {
            "fetched_at": dt_util.utcnow().isoformat(),
            "children": children_raw,
            "timetables": timetables,
            "events": as_list(events_raw.get("events")),
            "holidays": as_list(holidays_raw.get("holidays")),
            "free_days": free_days,
            "timezone": timezone if isinstance(timezone, str) else None,
        }
        self.store.state.daily_cache = cache
        self.store.schedule_save()
        return build_daily(cache)

    async def _fetch_timetable(self, school: dict[str, str], child_id: str) -> Any:
        """Timetable, or None if the school has not released it to parents.

        Second deliberate exception to "every HTTP error pauses" (approved
        2026-11-30): a 403 here is a school setting, not a failure. Asked
        again with every daily sync, so a later release is picked up.
        """
        try:
            timetable = await self.client.rpc(
                "parents/getChildTimetable", {**school, "childId": child_id}
            )
        except SchoolboostHttpError as err:
            if err.status != 403:  # noqa: PLR2004
                raise
            _LOGGER.info("Timetable not released to parents (HTTP 403, %s)", err.code)
            return None
        if _LOGGER.isEnabledFor(logging.DEBUG):
            _LOGGER.debug("getChildTimetable structure: %s", structure(timetable))
        return timetable

    def restore(self, not_before: datetime) -> DailyData | None:
        """Cached daily data if fetched after ``not_before``."""
        cache = self.store.state.daily_cache
        if not isinstance(cache, dict):
            return None
        fetched = dt_util.parse_datetime(str(cache.get("fetched_at") or ""))
        if fetched is None or fetched < not_before:
            return None
        try:
            return build_daily(cache)
        except TypeError, ValueError, KeyError, AttributeError:
            _LOGGER.debug("Daily cache unusable, refetching")
            return None

    def free_days_payload(self) -> dict[str, str]:
        """From today one year ahead (the endpoint needs from/to)."""
        today = dt_util.now().date()
        return {
            "schoolId": self.school_id,
            "from": today.isoformat(),
            "to": (today + timedelta(days=FREE_DAYS_HORIZON_DAYS)).isoformat(),
        }

    async def _fetch_free_days(self) -> list[Any]:
        """Unverified endpoint: a 4xx on the very first call disables it."""
        state = self.store.state
        if state.free_days_supported is False:
            return []
        try:
            result = await self.client.rpc(
                "holidays/listSchoolFreeDays", self.free_days_payload()
            )
        except SchoolboostHttpError as err:
            if state.free_days_supported is None and 400 <= err.status < 500:  # noqa: PLR2004
                _LOGGER.info(
                    "listSchoolFreeDays unusable (HTTP %s, %s, fields %s %s), disabled",
                    err.status,
                    err.code,
                    err.invalid_fields,
                    err.zod_hints,
                )
                state.free_days_supported = False
                await self.store.async_save()
                return []
            raise
        if state.free_days_supported is None:
            state.free_days_supported = True
            self.store.schedule_save()
        if isinstance(result, list):
            return result
        # Live (2026-12-09): {"schoolFreeDays": [...]}.
        return as_list(as_dict(result).get("schoolFreeDays"))


def build_daily(cache: dict[str, Any]) -> DailyData:
    """DailyData from (cached) raw responses."""
    timetables = as_dict(cache.get("timetables"))
    children = [
        Child(
            c.id,
            c.name,
            c.class_name,
            c.ogs,
            parse_timetable(timetables.get(c.id)),
            timetable_released=timetables.get(c.id) is not None,
        )
        for raw in as_list(cache.get("children"))
        if (c := Child.parse(raw))
    ]
    timezone = cache.get("timezone")
    return DailyData(
        children=children,
        events=[
            e
            for raw in as_list(cache.get("events"))
            if (e := CalendarItem.parse_event(raw))
        ],
        holidays=[
            h for raw in as_list(cache.get("holidays")) if (h := Holiday.parse(raw))
        ],
        free_days=date_ranges(as_list(cache.get("free_days"))),
        timezone=timezone if isinstance(timezone, str) else None,
        fetched_at=dt_util.parse_datetime(str(cache.get("fetched_at") or "")),
    )
