"""Calendar: school events plus holidays."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING

from homeassistant.components.calendar import CalendarEntity, CalendarEvent
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .coordinator import DailyCoordinator
from .entity import account_device

if TYPE_CHECKING:
    from . import SchoolboostConfigEntry
    from .manager import SchoolboostManager

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: SchoolboostConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """One calendar per account."""
    async_add_entities([SchoolboostCalendar(entry.runtime_data)])


def _bounds(start: date | datetime, end: date | datetime) -> tuple[datetime, datetime]:
    if isinstance(start, datetime) and isinstance(end, datetime):
        return start, end
    s = start if not isinstance(start, datetime) else start.date()
    e = end if not isinstance(end, datetime) else end.date()
    return dt_util.start_of_local_day(s), dt_util.start_of_local_day(e)


class SchoolboostCalendar(CoordinatorEntity[DailyCoordinator], CalendarEntity):
    """Events from calendar/getUserEvents + holidays."""

    _attr_has_entity_name = True
    _attr_translation_key = "calendar"

    def __init__(self, manager: SchoolboostManager) -> None:
        """Set up."""
        super().__init__(manager.daily)
        self._attr_unique_id = f"{manager.entry.entry_id}_calendar"
        self._attr_device_info = account_device(manager)

    @property
    def available(self) -> bool:
        """Keep last values while paused."""
        return True

    def _events(self) -> list[CalendarEvent]:
        data = self.coordinator.data
        events: list[CalendarEvent] = []
        for item in data.events:
            end = item.end
            if not isinstance(item.start, datetime):
                # All-day: CalendarEvent end is exclusive.
                end = (
                    end if not isinstance(end, datetime) else end.date()
                ) + timedelta(days=1)
            events.append(
                CalendarEvent(
                    start=item.start,
                    end=end,
                    summary=item.title,
                    description=item.description,
                    uid=item.uid or None,
                    location=None,
                )
            )
        events.extend(
            CalendarEvent(
                start=holiday.start,
                end=holiday.end + timedelta(days=1),
                summary=holiday.name,
                description=holiday.type,
            )
            for holiday in data.holidays
        )
        return sorted(events, key=lambda e: _bounds(e.start, e.end)[0])

    @property
    def event(self) -> CalendarEvent | None:
        """Current or next event."""
        now = dt_util.now()
        for event in self._events():
            if _bounds(event.start, event.end)[1] > now:
                return event
        return None

    async def async_get_events(
        self, hass: HomeAssistant, start_date: datetime, end_date: datetime
    ) -> list[CalendarEvent]:
        """Events overlapping the range."""
        result = []
        for event in self._events():
            start, end = _bounds(event.start, event.end)
            if start < end_date and end > start_date:
                result.append(event)
        return result
