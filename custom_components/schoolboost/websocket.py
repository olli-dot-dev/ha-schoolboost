"""Stealth WebSocket: a pure trigger, never a presence signal (spec 5).

Only AUTH_REQUEST (with the minimal capability set) and PONG may ever be
sent. Rooms are never joined, presence/typing/viewing never reported.
Received data is never written to entities; it only triggers an RPC sync.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections import deque
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from typing import Any, Final

import aiohttp
from homeassistant.util import dt as dt_util

from .api import SchoolboostConnectionError, SchoolboostError
from .const import (
    ORIGIN,
    USER_AGENT,
    WS_BACKOFF_MAX,
    WS_BACKOFF_START,
    WS_CAPABILITIES,
    WS_HEARTBEAT,
    WS_MAX_RECONNECTS_PER_HOUR,
    WS_PROTOCOL_VERSION,
    WS_URL,
)

_LOGGER = logging.getLogger(__name__)

ALLOWED_OUTGOING: Final = frozenset({"AUTH_REQUEST", "PONG"})

TRIGGER_TYPES: Final = frozenset(
    {
        "MESSAGE_RECEIVE",
        "MESSAGE_EDITED",
        "MESSAGE_DELETED",
        "UNREAD_COUNT_UPDATE",
        "CHAT_CREATED",
        "CHAT_UPDATED",
        "CHAT_REFRESH",
        "CHAT_SYNC_REQUIRED",
        "MESSAGE_SYNC_REQUIRED",
        "NOTIFICATION_NEW",
        "NOTIFICATIONS_REFRESH",
        "NOTIFICATIONS_UNREAD_COUNT",
        "SCHOOL_DATA_CHANGED",
    }
)
AUTH_ERRORS: Final = frozenset(
    {"AUTH_ERROR", "INVALID_TOKEN", "TOKEN_EXPIRED", "UNAUTHORIZED"}
)
SESSION_ERRORS: Final = frozenset({"SESSION_EVICTED", "SESSION_REVOKED"})
RATE_ERRORS: Final = frozenset({"RATE_LIMIT_EXCEEDED"})
FATAL_ERRORS: Final = frozenset({"INTERNAL_ERROR"})
CLOSE_PROTOCOL_UPGRADE: Final = 4004
RECENT_TYPES_KEEP: Final = 20


class ForbiddenMessageError(RuntimeError):
    """Attempt to send a message type outside the allowlist."""


class RealtimeFatalError(Exception):
    """The server reported something that must pause the integration."""

    def __init__(self, kind: str, code: str) -> None:
        """kind: auth | session | rate | protocol | error."""
        super().__init__(f"{kind}: {code}")
        self.kind = kind
        self.code = code


class _AuthRejectedError(Exception):
    """Token rejected; one fresh token may be tried."""


class SchoolboostRealtime:
    """One WebSocket connection per config entry, with bounded reconnects."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        get_token: Callable[[], Awaitable[str]],
        on_trigger: Callable[[str], None],
        on_fatal: Callable[[Exception], Awaitable[None]],
        on_state: Callable[[], None],
    ) -> None:
        """Callbacks: token source, sync trigger, pause handler, state change.

        `on_fatal` receives a RealtimeFatalError or an API error raised while
        fetching the one-time token; the loop ends afterwards.
        """
        self._session = session
        self._get_token = get_token
        self._on_trigger = on_trigger
        self._on_fatal = on_fatal
        self._on_state = on_state
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._task: asyncio.Task[None] | None = None
        self._connects: deque[datetime] = deque()
        self.connected = False
        self._authenticated = False
        self.recent_types: deque[tuple[str, str]] = deque(maxlen=RECENT_TYPES_KEEP)
        self.last_error: str | None = None
        self.blocked_until: datetime | None = None

    @property
    def running(self) -> bool:
        """A connection loop is active."""
        return self._task is not None and not self._task.done()

    def start(self) -> None:
        """Start the loop unless already running."""
        if self.running:
            return
        self._task = asyncio.get_running_loop().create_task(
            self._run(), name="schoolboost-websocket"
        )

    async def stop(self) -> None:
        """Close the connection cleanly and stop the loop."""
        task, self._task = self._task, None
        if task is asyncio.current_task():
            # Called from inside the loop (pause via on_fatal): it ends itself.
            await self._close()
            return
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        await self._close()

    async def _close(self) -> None:
        ws, self._ws = self._ws, None
        if ws is not None and not ws.closed:
            await ws.close()
        if self.connected:
            self.connected = False
            self._on_state()

    # --- sending (allowlisted) --------------------------------------------

    async def _send(self, msg_type: str, data: dict[str, Any] | None = None) -> None:
        """The only way to send anything. Raises for non-allowlisted types."""
        if msg_type not in ALLOWED_OUTGOING:
            raise ForbiddenMessageError(msg_type)
        if self._ws is None:
            raise ForbiddenMessageError("no connection")
        payload: dict[str, Any] = {"type": msg_type}
        if data is not None:
            payload["data"] = data
        await self._ws.send_str(json.dumps(payload))

    @staticmethod
    def auth_payload(token: str) -> dict[str, Any]:
        """AUTH_REQUEST data with the minimal capability set."""
        return {
            "token": token,
            "protocolVersion": WS_PROTOCOL_VERSION,
            "capabilities": list(WS_CAPABILITIES),
        }

    # --- loop --------------------------------------------------------------

    def _reconnect_allowed(self, now: datetime) -> datetime | None:
        """None if allowed, else when the hourly reconnect budget frees up."""
        cutoff = now - timedelta(hours=1)
        while self._connects and self._connects[0] <= cutoff:
            self._connects.popleft()
        if len(self._connects) >= WS_MAX_RECONNECTS_PER_HOUR:
            return self._connects[0] + timedelta(hours=1)
        return None

    async def _run(self) -> None:
        backoff = WS_BACKOFF_START
        retried_auth = False
        while True:
            now = dt_util.utcnow()
            blocked = self._reconnect_allowed(now)
            if blocked is not None:
                self.blocked_until = blocked
                _LOGGER.debug("WebSocket reconnect budget used up, polling only")
                self._on_state()
                await asyncio.sleep((blocked - now).total_seconds())
                continue
            self.blocked_until = None
            self._connects.append(now)
            self._authenticated = False
            try:
                await self._connect_once()
            except _AuthRejectedError:
                await self._close()
                if retried_auth:
                    await self._on_fatal(RealtimeFatalError("auth", "AUTH_ERROR"))
                    return
                retried_auth = True
                continue
            except RealtimeFatalError as err:
                await self._close()
                self.last_error = err.code
                await self._on_fatal(err)
                return
            except (
                TimeoutError,
                aiohttp.ClientError,
                SchoolboostConnectionError,
            ) as err:
                self.last_error = type(err).__name__
                _LOGGER.debug("WebSocket dropped (%s)", type(err).__name__)
            except SchoolboostError as err:
                # HTTP error / budget while fetching the token: pause.
                self.last_error = type(err).__name__
                await self._close()
                await self._on_fatal(err)
                return
            except Exception as err:  # noqa: BLE001 - never crash the loop
                self.last_error = type(err).__name__
                _LOGGER.debug("WebSocket error (%s)", type(err).__name__)
            await self._close()
            if self._authenticated:
                # The connection worked for a while: start backoff afresh.
                backoff = WS_BACKOFF_START
                retried_auth = False
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, WS_BACKOFF_MAX)

    async def _connect_once(self) -> None:
        token = await self._get_token()
        self._ws = await self._session.ws_connect(
            WS_URL,
            headers={"Origin": ORIGIN, "User-Agent": USER_AGENT},
            heartbeat=WS_HEARTBEAT,
            autoping=True,
        )
        await self._send("AUTH_REQUEST", self.auth_payload(token))
        async for msg in self._ws:
            if msg.type == aiohttp.WSMsgType.TEXT:
                await self._handle_text(msg.data)
            elif msg.type == aiohttp.WSMsgType.ERROR:
                raise aiohttp.ClientError("websocket error frame")
            elif msg.type == aiohttp.WSMsgType.CLOSE:
                self._check_close(msg.data, msg.extra)
                break
            elif msg.type == aiohttp.WSMsgType.CLOSING:
                break
        self._check_close(self._ws.close_code if self._ws else None, None)
        raise aiohttp.ClientError("websocket closed")

    def _check_close(self, code: Any, reason: Any) -> None:
        if code == CLOSE_PROTOCOL_UPGRADE:
            raise RealtimeFatalError("protocol", "PROTOCOL_UPGRADE_REQUIRED")
        if isinstance(reason, str) and reason:
            self._classify(reason.strip().upper())

    def _classify(self, code: str) -> None:
        """Raise for error codes that must not be retried silently."""
        if code in AUTH_ERRORS:
            raise _AuthRejectedError
        if code in SESSION_ERRORS:
            raise RealtimeFatalError("session", code)
        if code in RATE_ERRORS:
            raise RealtimeFatalError("rate", code)
        if code in FATAL_ERRORS:
            raise RealtimeFatalError("error", code)
        if code == "PROTOCOL_UPGRADE_REQUIRED":
            raise RealtimeFatalError("protocol", code)

    async def _handle_text(self, raw: str) -> None:
        try:
            msg = json.loads(raw)
        except ValueError:
            return
        if not isinstance(msg, dict):
            return
        msg_type = str(msg.get("type") or "")
        self.recent_types.append((msg_type, dt_util.utcnow().isoformat()))
        _LOGGER.debug("WebSocket message type %s", msg_type)
        if msg_type == "AUTH_SUCCESS":
            self._authenticated = True
            self.connected = True
            self.last_error = None
            self._on_state()
            return
        if msg_type == "PING":
            await self._send("PONG")
            return
        data: dict[str, Any] = msg["data"] if isinstance(msg.get("data"), dict) else {}
        code = (
            str(data.get("code") or "") if msg_type in ("ERROR", "AUTH_FAILURE") else ""
        )
        self._classify(msg_type)
        if code:
            self._classify(code)
        if msg_type in TRIGGER_TYPES:
            self._on_trigger(msg_type)
