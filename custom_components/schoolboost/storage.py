"""Persistent per-entry state (survives restarts)."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from .const import DOMAIN

STORAGE_VERSION = 1
SAVE_DELAY = 10


@dataclass
class PauseInfo:
    """Why and since when the integration is paused."""

    kind: str
    since: str
    http_status: int | None = None
    procedure: str | None = None
    code: str | None = None
    message: str | None = None
    retry_at: str | None = None
    placeholders: dict[str, str] = field(default_factory=dict)


@dataclass
class State:
    """Everything that must survive a restart."""

    cookies: dict[str, str] = field(default_factory=dict)
    pause: PauseInfo | None = None
    # chat_id -> {"id": last seen message id, "created_at": iso}
    chats: dict[str, dict[str, str | None]] = field(default_factory=dict)
    notifications: list[str] = field(default_factory=list)
    notification_count: int | None = None
    initialized_at: str | None = None
    last_login: str | None = None
    budget: dict[str, Any] = field(default_factory=dict)
    free_days_supported: bool | None = None
    # Raw daily responses (children, timetables, events, holidays, free days).
    daily_cache: dict[str, Any] | None = None
    # oRPC version adopted after a passed probe (overrides an older constant).
    rpc_version: str | None = None
    # Field paths seen per procedure (names only) and when new ones appeared.
    api_paths: dict[str, list[str]] = field(default_factory=dict)
    api_changes: list[dict[str, Any]] = field(default_factory=list)
    # Last passed version probe: {"version", "at", "placeholders"}.
    passed_probe: dict[str, Any] | None = None

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> State:
        """Load leniently."""
        if not data:
            return cls()
        pause = data.get("pause")
        return cls(
            cookies=dict(data.get("cookies") or {}),
            pause=PauseInfo(**pause) if isinstance(pause, dict) else None,
            chats=dict(data.get("chats") or {}),
            notifications=list(data.get("notifications") or []),
            notification_count=data.get("notification_count"),
            initialized_at=data.get("initialized_at"),
            last_login=data.get("last_login"),
            budget=dict(data.get("budget") or {}),
            free_days_supported=data.get("free_days_supported"),
            daily_cache=data.get("daily_cache")
            if isinstance(data.get("daily_cache"), dict)
            else None,
            rpc_version=data.get("rpc_version"),
            api_paths=dict(data.get("api_paths") or {}),
            api_changes=list(data.get("api_changes") or []),
            passed_probe=data.get("passed_probe")
            if isinstance(data.get("passed_probe"), dict)
            else None,
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize."""
        return asdict(self)


class StateStore:
    """Thin wrapper around a Store holding one State."""

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        """Bind to the entry's storage file."""
        self._store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, f"{DOMAIN}.{entry_id}"
        )
        self.state = State()

    async def async_load(self) -> State:
        """Read from disk."""
        self.state = State.from_dict(await self._store.async_load())
        return self.state

    def schedule_save(self) -> None:
        """Save soon (for frequently changing data)."""
        self._store.async_delay_save(self.state.to_dict, SAVE_DELAY)

    async def async_save(self) -> None:
        """Save now (for pause, login timestamps)."""
        await self._store.async_save(self.state.to_dict())

    async def async_remove(self) -> None:
        """Delete the file."""
        await self._store.async_remove()
