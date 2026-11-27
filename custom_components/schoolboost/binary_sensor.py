"""Binary sensors."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.components.binary_sensor.const import BinarySensorDeviceClass
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .coordinator import MessagesCoordinator
from .entity import StatusEntity, account_device

if TYPE_CHECKING:
    from . import SchoolboostConfigEntry
    from .manager import SchoolboostManager

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: SchoolboostConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Account binary sensors."""
    manager = entry.runtime_data
    async_add_entities(
        [
            NewMessagesBinarySensor(manager),
            WebsocketBinarySensor(manager),
            PausedBinarySensor(manager),
        ]
    )


class NewMessagesBinarySensor(
    CoordinatorEntity[MessagesCoordinator], BinarySensorEntity
):
    """On while there are unread chat messages."""

    _attr_has_entity_name = True
    _attr_translation_key = "new_messages"

    def __init__(self, manager: SchoolboostManager) -> None:
        """Set up."""
        super().__init__(manager.messages)
        self._attr_unique_id = f"{manager.entry.entry_id}_new_messages"
        self._attr_device_info = account_device(manager)

    @property
    def available(self) -> bool:
        """Keep last values while paused."""
        return True

    @property
    def is_on(self) -> bool | None:
        """Unread > 0."""
        if self.coordinator.data.fetched_at is None:
            return None
        return self.coordinator.data.unread_messages > 0


class WebsocketBinarySensor(StatusEntity, BinarySensorEntity):
    """WebSocket connected and authenticated."""

    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, manager: SchoolboostManager) -> None:
        """Set up."""
        super().__init__(manager, "websocket")

    @property
    def is_on(self) -> bool:
        """Connected."""
        return self.manager.realtime.connected


class PausedBinarySensor(StatusEntity, BinarySensorEntity):
    """Pause active."""

    _attr_device_class = BinarySensorDeviceClass.PROBLEM
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, manager: SchoolboostManager) -> None:
        """Set up."""
        super().__init__(manager, "api_paused")

    @property
    def is_on(self) -> bool:
        """Paused."""
        return self.manager.paused

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Reason."""
        pause = self.manager.pause
        return {"reason": pause.kind, "since": pause.since} if pause else None
