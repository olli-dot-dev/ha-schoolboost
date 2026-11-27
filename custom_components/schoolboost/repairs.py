"""Repair flows: retry (resume) or reauth."""

from __future__ import annotations

from typing import Any

try:
    import probatio as vol
except ImportError:  # pragma: no cover - Home Assistant before 2026.10
    import voluptuous as vol  # type: ignore[no-redef]
from homeassistant.components.repairs import RepairsFlow, RepairsFlowResult
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .const import REAUTH_ISSUES


class SchoolboostRepairFlow(RepairsFlow):
    """Confirm, then retry or start reauth."""

    def __init__(self, entry_id: str, kind: str) -> None:
        """Bind to the entry."""
        self._entry_id = entry_id
        self._kind = kind

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> RepairsFlowResult:
        """Entry point."""
        return await self.async_step_confirm()

    async def async_step_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> RepairsFlowResult:
        """Show the issue; on submit act."""
        entry = self.hass.config_entries.async_get_entry(self._entry_id)
        if entry is None or entry.state is not ConfigEntryState.LOADED:
            return self.async_abort(reason="entry_not_loaded")
        manager = entry.runtime_data
        errors: dict[str, str] = {}
        placeholders = dict(manager.pause.placeholders if manager.pause else {})
        placeholders.setdefault("title", entry.title)
        if user_input is not None:
            if self._kind in REAUTH_ISSUES:
                entry.async_start_reauth(self.hass)
                return self.async_create_entry(data={})
            blocked = manager.retry_blocked_until()
            if blocked is not None:
                errors["base"] = "too_early"
                placeholders["retry_after"] = dt_util.as_local(blocked).strftime(
                    "%d.%m.%Y %H:%M"
                )
            elif await manager.async_try_resume():
                return self.async_create_entry(data={})
            else:
                errors["base"] = "still_failing"
                if manager.pause:
                    placeholders = {**placeholders, **manager.pause.placeholders}
        return self.async_show_form(
            step_id="confirm",
            data_schema=vol.Schema({}),
            errors=errors,
            description_placeholders=placeholders,
        )


async def async_create_fix_flow(
    hass: HomeAssistant, issue_id: str, data: dict[str, Any] | None
) -> RepairsFlow:
    """Create the flow for one of our issues."""
    data = data or {}
    return SchoolboostRepairFlow(str(data.get("entry_id")), str(data.get("kind")))
