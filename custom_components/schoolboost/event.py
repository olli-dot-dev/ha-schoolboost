"""Event entity "new message" for UI automations."""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from homeassistant.components.event import EventEntity
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import EVENT_NEW_MESSAGE
from .entity import account_device

if TYPE_CHECKING:
    from . import SchoolboostConfigEntry
    from .manager import SchoolboostManager

PARALLEL_UPDATES = 0
EVENT_TYPE = "new_message"
ATTRS = (
    "chat_id",
    "chat_name",
    "chat_type",
    "message_id",
    "sender",
    "text",
    "created_at",
    "has_attachments",
    "attachment_count",
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: SchoolboostConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """One event entity per account."""
    async_add_entities([NewMessageEvent(entry.runtime_data)])


class NewMessageEvent(EventEntity):
    """Mirrors schoolboost_new_message bus events of this entry."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_translation_key = "new_message"

    def __init__(self, manager: SchoolboostManager) -> None:
        """Set up."""
        self._attr_event_types = [EVENT_TYPE]
        self._entry_id = manager.entry.entry_id
        self._attr_unique_id = f"{self._entry_id}_new_message"
        self._attr_device_info = account_device(manager)

    async def async_added_to_hass(self) -> None:
        """Listen on the bus."""
        self.async_on_remove(
            self.hass.bus.async_listen(
                EVENT_NEW_MESSAGE, self._handle, event_filter=self._filter
            )
        )

    @callback
    def _filter(self, event_data: Mapping[str, Any]) -> bool:
        return event_data.get("entry_id") == self._entry_id

    @callback
    def _handle(self, event: Event[Mapping[str, Any]]) -> None:
        self._trigger_event(EVENT_TYPE, {k: event.data.get(k) for k in ATTRS})
        self.async_write_ha_state()
