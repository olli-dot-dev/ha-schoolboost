"""Stealth WebSocket."""

import asyncio
import json
from datetime import timedelta
from typing import Any

import aiohttp
import pytest
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.schoolboost.const import WS_PROTOCOL_VERSION
from custom_components.schoolboost.websocket import (
    ForbiddenMessageError,
    RealtimeFatalError,
    SchoolboostRealtime,
)

from .conftest import FakeApi, settle

FORBIDDEN = (
    "JOIN_ROOM",
    "LEAVE_ROOM",
    "VIEWING_ROOM",
    "PRESENCE_ACTIVE",
    "PRESENCE_AWAY",
    "TYPING_START",
    "TYPING_STOP",
    "VOICE_RECORDING_START",
    "VOICE_RECORDING_STOP",
    "MARK_READ",
    "PING",
)


def text(msg_type: str, **data: Any) -> aiohttp.WSMessage:
    return aiohttp.WSMessage(
        aiohttp.WSMsgType.TEXT,
        json.dumps({"id": "1", "type": msg_type, "timestamp": 0, "data": data}),
        None,
    )


class FakeWs:
    def __init__(self, messages: list[aiohttp.WSMessage]) -> None:
        self.messages = messages
        self.sent: list[dict[str, Any]] = []
        self.closed = False
        self.close_code: int | None = None

    def __aiter__(self) -> FakeWs:
        return self

    async def __anext__(self) -> aiohttp.WSMessage:
        await asyncio.sleep(0)
        if not self.messages:
            raise StopAsyncIteration
        msg = self.messages.pop(0)
        if msg.type == aiohttp.WSMsgType.CLOSE:
            self.close_code = msg.data
        return msg

    async def send_str(self, data: str) -> None:
        self.sent.append(json.loads(data))

    async def close(self) -> None:
        self.closed = True


class Harness:
    def __init__(self, scripts: list[list[aiohttp.WSMessage]]) -> None:
        self.scripts = scripts
        self.sockets: list[FakeWs] = []
        self.tokens = 0
        self.triggers: list[str] = []
        self.fatal: list[Exception] = []
        self.done = asyncio.Event()

    async def ws_connect(self, url: str, **kwargs: Any) -> FakeWs:
        assert url == "wss://ws.schoolboost.de/ws"
        assert kwargs["headers"]["Origin"] == "https://schule.schoolboost.de"
        if not self.scripts:
            self.done.set()
            await asyncio.Event().wait()
        ws = FakeWs(self.scripts.pop(0))
        self.sockets.append(ws)
        return ws

    async def token(self) -> str:
        self.tokens += 1
        return f"ott-{self.tokens}"

    async def on_fatal(self, err: Exception) -> None:
        self.fatal.append(err)
        self.done.set()

    def realtime(self) -> SchoolboostRealtime:
        return SchoolboostRealtime(
            self,  # type: ignore[arg-type]
            self.token,
            self.triggers.append,
            self.on_fatal,
            lambda: None,
        )


@pytest.fixture(autouse=True)
def fast_sleep() -> Any:
    from unittest.mock import patch

    real_sleep = asyncio.sleep

    async def _sleep(delay: float, *args: Any) -> None:
        await real_sleep(0)

    with patch("custom_components.schoolboost.websocket.asyncio.sleep", _sleep):
        yield


async def _run(h: Harness) -> SchoolboostRealtime:
    rt = h.realtime()
    rt.start()
    await asyncio.wait_for(h.done.wait(), 2)
    await rt.stop()
    return rt


async def test_allowlist() -> None:
    rt = Harness([]).realtime()
    rt._ws = FakeWs([])  # type: ignore[assignment]
    for msg_type in FORBIDDEN:
        with pytest.raises(ForbiddenMessageError):
            await rt._send(msg_type)
    assert rt._ws.sent == []  # type: ignore[union-attr]
    await rt._send("PONG")
    assert rt._ws.sent == [{"type": "PONG"}]  # type: ignore[union-attr]


async def test_auth_triggers_and_pong() -> None:
    h = Harness(
        [
            [
                text("AUTH_SUCCESS", rejoinedRoomIds=[], acceptsViewingRoom=True),
                text("MESSAGE_RECEIVE", content="must not be used"),
                text("PRESENCE_UPDATE"),
                text("PING"),
                text("UNREAD_COUNT_UPDATE"),
            ]
        ]
    )
    await _run(h)
    sent = h.sockets[0].sent
    assert sent[0] == {
        "type": "AUTH_REQUEST",
        "data": {
            "token": "ott-1",
            "protocolVersion": WS_PROTOCOL_VERSION,
            "capabilities": ["SCHOOL_DATA_CHANGED"],
        },
    }
    assert [m["type"] for m in sent] == ["AUTH_REQUEST", "PONG"]
    assert h.triggers == ["MESSAGE_RECEIVE", "UNREAD_COUNT_UPDATE"]
    # Dropped connection -> reconnect with a fresh token.
    assert h.tokens == 2


async def test_close_4004_is_fatal() -> None:
    h = Harness([[aiohttp.WSMessage(aiohttp.WSMsgType.CLOSE, 4004, "")]])
    await _run(h)
    assert isinstance(h.fatal[0], RealtimeFatalError)
    assert h.fatal[0].kind == "protocol"


@pytest.mark.parametrize(
    ("msg", "kind"),
    [
        (text("SESSION_EVICTED"), "session"),
        (text("ERROR", code="SESSION_REVOKED"), "session"),
        (text("RATE_LIMIT_EXCEEDED"), "rate"),
        (text("INTERNAL_ERROR"), "error"),
        (
            aiohttp.WSMessage(aiohttp.WSMsgType.CLOSE, 4001, "SESSION_EVICTED"),
            "session",
        ),
    ],
)
async def test_fatal_codes(msg: aiohttp.WSMessage, kind: str) -> None:
    h = Harness([[text("AUTH_SUCCESS"), msg]])
    await _run(h)
    assert h.fatal[0].kind == kind  # type: ignore[attr-defined]
    assert h.tokens == 1


async def test_auth_error_retries_once() -> None:
    h = Harness([[text("AUTH_ERROR")], [text("INVALID_TOKEN")]])
    await _run(h)
    assert h.tokens == 2
    assert h.fatal[0].kind == "auth"  # type: ignore[attr-defined]


async def test_reconnect_limit() -> None:
    rt = Harness([]).realtime()
    now = dt_util.utcnow()
    for i in range(6):
        rt._connects.append(now - timedelta(minutes=50 - i))
    blocked = rt._reconnect_allowed(now)
    assert blocked == now - timedelta(minutes=50) + timedelta(hours=1)
    assert rt._reconnect_allowed(now + timedelta(minutes=11)) is None


async def test_manager_trigger_debounce(
    hass: HomeAssistant, loaded: Any, api: FakeApi, freezer: Any
) -> None:
    freezer.tick(timedelta(minutes=5))
    api.reset_calls()
    for msg_type in ("MESSAGE_RECEIVE", "UNREAD_COUNT_UPDATE", "NOTIFICATION_NEW"):
        loaded._on_ws_trigger(msg_type)
    freezer.tick(timedelta(seconds=6))
    async_fire_time_changed(hass)
    await settle(hass)
    assert api.count("chat/getMyChats") == 1
    assert api.count("notifications/getFeed") == 1  # forced by NOTIFICATION_*
    # Within 120 s of that sync: postponed, not dropped.
    api.reset_calls()
    loaded._on_ws_trigger("MESSAGE_RECEIVE")
    freezer.tick(timedelta(seconds=6))
    async_fire_time_changed(hass)
    await settle(hass)
    assert api.calls == []
    freezer.tick(timedelta(seconds=120))
    async_fire_time_changed(hass)
    await settle(hass)
    assert api.count("chat/getMyChats") == 1


async def test_manager_session_evicted_no_login(
    hass: HomeAssistant, loaded: Any, api: FakeApi
) -> None:
    await loaded._on_ws_fatal(RealtimeFatalError("session", "SESSION_EVICTED"))
    assert loaded.pause.kind == "session_revoked"
    assert "auth/sign-in/email" not in api.labels()


async def test_manager_ws_protocol(hass: HomeAssistant, loaded: Any) -> None:
    await loaded._on_ws_fatal(
        RealtimeFatalError("protocol", "PROTOCOL_UPGRADE_REQUIRED")
    )
    assert loaded.pause.kind == "ws_protocol_outdated"


async def test_manager_starts_ws_only_in_short_windows(
    hass: HomeAssistant, loaded: Any, freezer: Any
) -> None:
    hass.config_entries.async_update_entry(
        loaded.entry, options={**loaded.entry.options, "websocket_enabled": True}
    )
    await settle(hass)
    assert loaded.realtime.running  # Wednesday 10:00, 10 min interval
    await loaded.realtime.stop()
    hass.config_entries.async_update_entry(
        loaded.entry, options={**loaded.entry.options, "websocket_max_interval": 5}
    )
    await settle(hass)
    assert not loaded.realtime.running
