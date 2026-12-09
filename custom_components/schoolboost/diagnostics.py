"""Diagnostics (personal data redacted)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import HomeAssistant

from .const import CONF_COOKIES, CONF_SCHOOL_ID, CONF_USER_ID

if TYPE_CHECKING:
    from . import SchoolboostConfigEntry

TO_REDACT = {
    CONF_EMAIL,
    CONF_PASSWORD,
    CONF_COOKIES,
    CONF_USER_ID,
    CONF_SCHOOL_ID,
    "message",
}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: SchoolboostConfigEntry
) -> dict[str, Any]:
    """Counts and status only - no names, texts, tokens or URLs."""
    manager = entry.runtime_data
    pause = manager.pause
    return {
        "entry": async_redact_data(dict(entry.data), TO_REDACT),
        "options": dict(entry.options),
        "paused": manager.paused,
        "pause": async_redact_data(
            {
                "kind": pause.kind,
                "since": pause.since,
                "http_status": pause.http_status,
                "procedure": pause.procedure,
                "code": pause.code,
                "retry_at": pause.retry_at,
                "message": pause.message,
            },
            TO_REDACT,
        )
        if pause
        else None,
        "chats": len(manager.messages.data.chats),
        "chat_types": sorted({c.type for c in manager.messages.data.chats.values()}),
        "children": len(manager.daily.data.children),
        "lessons_per_child": [len(c.lessons) for c in manager.daily.data.children],
        "events": len(manager.daily.data.events),
        "holidays": len(manager.daily.data.holidays),
        "free_days": len(manager.daily.data.free_days),
        "free_days_supported": manager.store.state.free_days_supported,
        "sick_leaves": len(manager.sick_leaves)
        if manager.sick_leaves is not None
        else None,
        "sick_leave_keys": sorted({k for s in manager.sick_leaves or [] for k in s}),
        "day_type": manager.scheduler.day_type(manager.last_poll or _now()),
        "current_interval": manager.current_interval,
        "next_update": manager.next_update.isoformat() if manager.next_update else None,
        "next_daily": manager.next_daily.isoformat() if manager.next_daily else None,
        "last_poll": manager.last_poll.isoformat() if manager.last_poll else None,
        "network_failures": manager.network_failures,
        "session_expires_at": manager.session_expires_at.isoformat()
        if manager.session_expires_at
        else None,
        "rpc_protocol_version": manager.client.protocol_version,
        "rpc_version_adopted": manager.store.state.rpc_version,
        # Field names only: new fields the integration does not use.
        "api_changes": manager.store.state.api_changes[-10:],
        "last_probe": manager.last_probe.summary() if manager.last_probe else None,
        "requests_today": manager.budget.requests_today(),
        "requests_last_hour": manager.budget.requests_last_hour(),
        "websocket": {
            "running": manager.realtime.running,
            "connected": manager.realtime.connected,
            "last_error": manager.realtime.last_error,
            "blocked_until": manager.realtime.blocked_until.isoformat()
            if manager.realtime.blocked_until
            else None,
            "recent_types": [
                {"type": t, "at": at} for t, at in manager.realtime.recent_types
            ],
        },
    }


def _now() -> Any:
    from homeassistant.util import dt as dt_util  # noqa: PLC0415

    return dt_util.utcnow()
