"""Serve the per-child dashboard card that ships with the integration."""

from __future__ import annotations

import hashlib
import logging
from pathlib import Path
from typing import Any

from homeassistant.components.frontend import add_extra_js_url
from homeassistant.components.http.server import StaticPathConfig
from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)

CARD_FILE = "schoolboost-child-card.js"
CARD_PATH = Path(__file__).parent / "frontend" / CARD_FILE
CARD_URL = f"/schoolboost/{CARD_FILE}"


def _card_digest() -> str:
    return hashlib.sha256(CARD_PATH.read_bytes()).hexdigest()[:12]


async def async_register_card(hass: HomeAssistant) -> None:
    """Serve the card and load it on every dashboard."""
    if hass.http is None or "frontend" not in hass.config.components:
        return
    # The content hash makes browsers fetch every changed card, so the file
    # itself may be cached for long.
    digest = await hass.async_add_executor_job(_card_digest)
    url = f"{CARD_URL}?v={digest}"
    await hass.http.async_register_static_paths(
        [StaticPathConfig(CARD_URL, str(CARD_PATH), cache_headers=True)]
    )
    # Both on purpose: a Lovelace resource is awaited before cards are
    # created, add_extra_js_url also covers YAML-mode dashboards. The card
    # guards against a double load.
    await _async_update_resource(hass, url)
    add_extra_js_url(hass, url)


async def async_remove_card_resource(hass: HomeAssistant) -> None:
    """Remove the card's Lovelace resource (last entry removed)."""
    await _async_update_resource(hass, None)


async def _async_update_resource(hass: HomeAssistant, url: str | None) -> None:
    """Create/update (url) or delete (None) the resource, storage mode only.

    Lovelace has no public API for this; a failure only means that the
    add_extra_js_url fallback is the only way the card gets loaded.
    """
    try:
        from homeassistant.components.lovelace.const import (  # noqa: PLC0415
            LOVELACE_DATA,
            MODE_STORAGE,
        )

        lovelace_data = hass.data.get(LOVELACE_DATA)
        if lovelace_data is None or lovelace_data.resource_mode != MODE_STORAGE:
            return
        resources: Any = lovelace_data.resources
        await resources.async_load()
        mine = [
            item
            for item in resources.async_items()
            if item["url"].split("?", 1)[0] == CARD_URL
        ]
        if url is None:
            for item in mine:
                await resources.async_delete_item(item["id"])
        elif not mine:
            await resources.async_create_item({"res_type": "module", "url": url})
        elif mine[0]["url"] != url:
            await resources.async_update_item(
                mine[0]["id"], {"res_type": "module", "url": url}
            )
    except Exception:
        _LOGGER.debug("Could not update the card's Lovelace resource", exc_info=True)
