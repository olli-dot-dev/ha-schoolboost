"""Repair flows: retry (resume) or reauth."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

try:
    import probatio as vol
except ImportError:  # pragma: no cover - Home Assistant before 2026.10
    import voluptuous as vol  # type: ignore[no-redef]
from homeassistant.components.repairs import RepairsFlow, RepairsFlowResult
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .const import ISSUE_RPC_PROTOCOL, REAUTH_ISSUES

if TYPE_CHECKING:
    from .manager import SchoolboostManager
    from .storage import PauseInfo


class SchoolboostRepairFlow(RepairsFlow):
    """Confirm, then retry or start reauth."""

    def __init__(self, entry_id: str, kind: str) -> None:
        """Bind to the entry."""
        self._entry_id = entry_id
        self._kind = kind
        self._adopt: tuple[str, dict[str, str]] | None = None

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> RepairsFlowResult:
        """Entry point."""
        return await self.async_step_confirm()

    async def async_step_confirm(  # noqa: PLR0911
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
            if manager.pause and manager.pause.kind != self._kind:
                # Dialog of an issue that has been replaced meanwhile.
                return await self._async_cause_changed(manager.pause)
            if self._kind in REAUTH_ISSUES:
                entry.async_start_reauth(self.hass)
                return self.async_create_entry(data={})
            blocked = manager.retry_blocked_until()
            new = placeholders.get("new", "?")
            if blocked is None and self._kind == ISSUE_RPC_PROTOCOL and new.isdigit():
                return await self._async_probe(manager, new, placeholders)
            if blocked is not None:
                errors["base"] = "too_early"
                placeholders["retry_after"] = dt_util.as_local(blocked).strftime(
                    "%d.%m.%Y %H:%M"
                )
            elif await manager.async_try_resume():
                return self.async_create_entry(data={})
            else:
                if manager.pause and manager.pause.kind != self._kind:
                    return await self._async_cause_changed(manager.pause)
                errors["base"] = "still_failing"
                if manager.pause:
                    placeholders = {**placeholders, **manager.pause.placeholders}
        return self.async_show_form(
            step_id="confirm",
            data_schema=vol.Schema({}),
            errors=errors,
            description_placeholders=placeholders,
        )

    async def _async_probe(
        self, manager: SchoolboostManager, new: str, placeholders: dict[str, str]
    ) -> RepairsFlowResult:
        """Probe the new version instead of a doomed test request.

        A probe that passed within the last hour is reused.
        """
        passed = manager.recent_passed_probe(new)
        if passed is None:
            probe = await manager.async_probe_version(new)
            if not probe.ok:
                return self.async_abort(
                    reason="probe_failed",
                    description_placeholders={**placeholders, **probe.placeholders()},
                )
            passed = probe.placeholders()
        self._adopt = (new, passed)
        return await self.async_step_adopt()

    async def _async_cause_changed(self, pause: PauseInfo) -> RepairsFlowResult:
        """The pause has another reason now, so this issue no longer exists.

        A new API version continues here with its probe; for anything else
        the user is sent to the issue that replaced this one.
        """
        if (
            pause.kind == ISSUE_RPC_PROTOCOL
            and pause.placeholders.get("new", "").isdigit()
        ):
            self._kind = ISSUE_RPC_PROTOCOL
            return await self.async_step_version()
        return self.async_abort(reason="cause_changed")

    async def async_step_version(
        self, user_input: dict[str, Any] | None = None
    ) -> RepairsFlowResult:
        """Explain the new API version; on submit probe it (never unasked)."""
        if user_input is not None:
            return await self.async_step_confirm(user_input)
        entry = self.hass.config_entries.async_get_entry(self._entry_id)
        if entry is None or entry.state is not ConfigEntryState.LOADED:
            return self.async_abort(reason="entry_not_loaded")
        pause = entry.runtime_data.pause
        return self.async_show_form(
            step_id="version",
            data_schema=vol.Schema({}),
            description_placeholders={
                **(pause.placeholders if pause else {}),
                "title": entry.title,
            },
        )

    async def async_step_adopt(
        self, user_input: dict[str, Any] | None = None
    ) -> RepairsFlowResult:
        """Probe passed: show what was checked, adopt on submit."""
        entry = self.hass.config_entries.async_get_entry(self._entry_id)
        if (
            entry is None
            or entry.state is not ConfigEntryState.LOADED
            or self._adopt is None
        ):
            return self.async_abort(reason="entry_not_loaded")
        version, found = self._adopt
        if user_input is not None:
            await entry.runtime_data.async_adopt_version(version)
            return self.async_create_entry(data={})
        return self.async_show_form(
            step_id="adopt",
            data_schema=vol.Schema({}),
            description_placeholders={"title": entry.title, **found, "new": version},
        )


async def async_create_fix_flow(
    hass: HomeAssistant, issue_id: str, data: dict[str, Any] | None
) -> RepairsFlow:
    """Create the flow for one of our issues."""
    data = data or {}
    return SchoolboostRepairFlow(str(data.get("entry_id")), str(data.get("kind")))
