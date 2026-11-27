"""Shared entity helpers."""

from __future__ import annotations

from typing import TYPE_CHECKING

from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import Entity

from .const import DOMAIN, VERSION
from .models import Chat, Child

if TYPE_CHECKING:
    from .manager import SchoolboostManager

MANUFACTURER = "schoolboost (inoffiziell)"


def account_device(manager: SchoolboostManager) -> DeviceInfo:
    """The account device."""
    return DeviceInfo(
        identifiers={(DOMAIN, manager.entry.entry_id)},
        translation_key="account",
        manufacturer=MANUFACTURER,
        model="Eltern-Konto",
        sw_version=VERSION,
        entry_type=DeviceEntryType.SERVICE,
    )


def chat_device(manager: SchoolboostManager, chat: Chat) -> DeviceInfo:
    """One device per chat/channel."""
    return DeviceInfo(
        identifiers={(DOMAIN, f"{manager.entry.entry_id}_chat_{chat.id}")},
        name=chat.name,
        manufacturer=MANUFACTURER,
        model="Kanal" if chat.type.upper() == "CHANNEL" else "Chat",
        entry_type=DeviceEntryType.SERVICE,
    )


def child_device(manager: SchoolboostManager, child: Child) -> DeviceInfo:
    """One device per child (name is user-renamable)."""
    return DeviceInfo(
        identifiers={(DOMAIN, f"{manager.entry.entry_id}_child_{child.id}")},
        name=child.name,
        manufacturer=MANUFACTURER,
        model="Kind",
        entry_type=DeviceEntryType.SERVICE,
    )


class StatusEntity(Entity):
    """Entity that follows the manager's status signal (no coordinator)."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, manager: SchoolboostManager, key: str) -> None:
        """Account-level diagnostic entity."""
        self.manager = manager
        self._attr_translation_key = key
        self._attr_unique_id = f"{manager.entry.entry_id}_{key}"
        self._attr_device_info = account_device(manager)

    async def async_added_to_hass(self) -> None:
        """Subscribe."""
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, self.manager.signal, self.async_write_ha_state
            )
        )
