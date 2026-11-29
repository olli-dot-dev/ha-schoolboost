"""The schoolboost integration (unofficial, read-only)."""

from __future__ import annotations

try:
    import probatio as vol
except ImportError:  # pragma: no cover - Home Assistant before 2026.10
    import voluptuous as vol  # type: ignore[no-redef]
from aiohttp import CookieJar
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.typing import ConfigType

from .const import DOMAIN, SCOPE_ALL, SCOPE_MESSAGES, SERVICE_REFRESH
from .frontend import async_register_card, async_remove_card_resource
from .manager import SchoolboostManager
from .storage import StateStore

PLATFORMS = [
    Platform.BINARY_SENSOR,
    Platform.CALENDAR,
    Platform.EVENT,
    Platform.SENSOR,
]
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

type SchoolboostConfigEntry = ConfigEntry[SchoolboostManager]

REFRESH_SCHEMA = vol.Schema(
    {
        vol.Optional("config_entry_id"): cv.string,
        vol.Optional("scope", default=SCOPE_MESSAGES): vol.In(
            [SCOPE_MESSAGES, SCOPE_ALL]
        ),
    }
)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the refresh service and serve the dashboard card."""

    async def _refresh(call: ServiceCall) -> None:
        entry_id = call.data.get("config_entry_id")
        entries = [
            e
            for e in hass.config_entries.async_entries(DOMAIN)
            if e.state is ConfigEntryState.LOADED
            and (entry_id is None or e.entry_id == entry_id)
        ]
        if not entries:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="no_entry"
            )
        for entry in entries:
            await entry.runtime_data.async_refresh(call.data["scope"])

    hass.services.async_register(DOMAIN, SERVICE_REFRESH, _refresh, REFRESH_SCHEMA)
    await async_register_card(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: SchoolboostConfigEntry) -> bool:
    """Set up from a config entry.

    Never raises ConfigEntryNotReady: HA's automatic setup retries would
    hammer the API; errors pause the integration instead.
    """
    store = StateStore(hass, entry.entry_id)
    await store.async_load()
    session = async_create_clientsession(hass, cookie_jar=CookieJar())
    manager = SchoolboostManager(hass, entry, session, store)
    entry.runtime_data = manager
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_options_updated))
    await manager.async_start()
    return True


async def _options_updated(hass: HomeAssistant, entry: SchoolboostConfigEntry) -> None:
    await entry.runtime_data.async_options_updated()


async def async_unload_entry(
    hass: HomeAssistant, entry: SchoolboostConfigEntry
) -> bool:
    """Unload."""
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        await entry.runtime_data.async_stop()
    return unloaded


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Delete persisted state; drop the card resource with the last entry."""
    await StateStore(hass, entry.entry_id).async_remove()
    if not [
        e
        for e in hass.config_entries.async_entries(DOMAIN)
        if e.entry_id != entry.entry_id
    ]:
        await async_remove_card_resource(hass)
