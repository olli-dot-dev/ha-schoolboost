"""Fixtures: a fake schoolboost backend behind a fake aiohttp session.

Tests never touch the live API.
"""

from __future__ import annotations

import asyncio
import json
from collections import defaultdict
from collections.abc import Generator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from unittest.mock import patch

import aiohttp
import pytest
from aiohttp import CookieJar
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry
from yarl import URL

from custom_components.schoolboost.const import (
    BASE_URL,
    CONF_COOKIES,
    CONF_SCHOOL_ID,
    CONF_USER_ID,
    DEFAULT_OPTIONS,
    DOMAIN,
)

FIXTURES = Path(__file__).parent / "fixtures"
SCHOOL_ID = "11111111-1111-4111-8111-111111111111"
SESSION_COOKIE = "better-auth.session_token"


def load(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text())


@dataclass
class Reply:
    status: int = 200
    body: Any = None
    headers: dict[str, str] = field(default_factory=dict)
    exc: BaseException | None = None
    set_cookie: bool = False


DEFAULT_ROUTES: dict[str, str | None] = {
    "auth/get-session": "session.json",
    "parents/getChildren": "children.json",
    "parents/getChildTimetable": "timetable.json",
    "chat/getMyChats": "chats.json",
    "message/getMessages": "messages_page.json",
    "notifications/getUnreadCounts": "unread_counts.json",
    "notifications/getFeed": "feed.json",
    "sickLeaves/list": "sick_leaves.json",
    "calendar/getUserEvents": "events.json",
    "holidays/listPublicBySchool": "holidays.json",
    "calendarFeeds/getSettings": "feed_settings.json",
    "chat/getTotalUnreadMessages": "total_unread.json",
}


class FakeApi:
    """Routes by procedure label; records every call."""

    def __init__(self) -> None:
        self.defaults: dict[str, Reply] = {
            label: Reply(body=load(name))
            for label, name in DEFAULT_ROUTES.items()
            if name
        }
        self.defaults["auth/sign-in/email"] = Reply(
            body={"redirect": False, "token": "x"}, set_cookie=True
        )
        self.defaults["auth/one-time-token/generate"] = Reply(body={"token": "ott-1"})
        self.defaults["holidays/listSchoolFreeDays"] = Reply(
            status=404, body={"json": {"code": "NOT_FOUND", "message": "nope"}}
        )
        self.queued: dict[str, list[Reply]] = defaultdict(list)
        self.calls: list[tuple[str, Any, dict[str, str]]] = []
        self.in_flight = 0
        self.max_in_flight = 0
        self.ws: Any = None
        # When set, RPCs with another x-schoolboost-rpc-version get a 412.
        self.server_version: str | None = None

    def set(self, label: str, reply: Reply) -> None:
        self.defaults[label] = reply

    def queue(self, label: str, *replies: Reply) -> None:
        self.queued[label].extend(replies)

    def labels(self) -> list[str]:
        return [c[0] for c in self.calls]

    def count(self, label: str) -> int:
        return self.labels().count(label)

    def reset_calls(self) -> None:
        self.calls.clear()

    async def handle(
        self,
        session: FakeSession,
        method: str,
        url: str,
        payload: Any,
        headers: dict[str, str],
    ) -> FakeResponse:
        path = url.removeprefix(BASE_URL)
        label = path.removeprefix("/api/rpc/").removeprefix("/api/")
        self.calls.append((label, payload, headers))
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            await asyncio.sleep(0)
            sent = headers.get("x-schoolboost-rpc-version")
            if self.server_version and sent and sent != self.server_version:
                return FakeResponse(
                    412,
                    {},
                    {
                        "json": {
                            "code": "PRECONDITION_FAILED",
                            "data": {
                                "upgradeRequired": True,
                                "serverProtocolVersion": self.server_version,
                            },
                        }
                    },
                )
            reply = (
                self.queued[label].pop(0)
                if self.queued[label]
                else self.defaults.get(label)
            )
            if reply is None:
                return FakeResponse(404, {}, {"json": {"code": "NOT_FOUND"}})
            if reply.exc is not None:
                raise reply.exc
            if reply.set_cookie:
                session.cookie_jar.update_cookies(
                    {SESSION_COOKIE: "sess-new"}, URL(BASE_URL)
                )
            return FakeResponse(reply.status, reply.headers, reply.body)
        finally:
            self.in_flight -= 1


class FakeResponse:
    def __init__(self, status: int, headers: dict[str, str], body: Any) -> None:
        self.status = status
        self.headers = headers
        self._body = body

    async def json(self, content_type: Any = None) -> Any:
        return self._body


class _Ctx:
    def __init__(self, coro: Any) -> None:
        self._coro = coro

    async def __aenter__(self) -> FakeResponse:
        return await self._coro

    async def __aexit__(self, *args: object) -> None:
        return None


class FakeSession:
    def __init__(self, api: FakeApi, cookie_jar: CookieJar | None = None) -> None:
        self.api = api
        self.cookie_jar = cookie_jar or CookieJar()
        self.closed = False

    def request(self, method: str, url: str, **kwargs: Any) -> _Ctx:
        return _Ctx(
            self.api.handle(
                self, method, url, kwargs.get("json"), kwargs.get("headers") or {}
            )
        )

    async def ws_connect(self, url: str, **kwargs: Any) -> Any:
        if self.api.ws is None:
            raise aiohttp.ClientError("no ws in test")
        return await self.api.ws.connect(url, **kwargs)

    def detach(self) -> None:
        self.closed = True


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations: None) -> None:
    """Load the integration from custom_components."""


@pytest.fixture(autouse=True)
def no_spacing() -> Generator[None]:
    with patch("custom_components.schoolboost.api.MIN_REQUEST_SPACING", 0):
        yield


@pytest.fixture
async def berlin(hass: HomeAssistant) -> None:
    await hass.config.async_set_time_zone("Europe/Berlin")


@pytest.fixture
def api() -> FakeApi:
    return FakeApi()


@pytest.fixture
def sessions(api: FakeApi) -> Generator[list[FakeSession]]:
    created: list[FakeSession] = []

    def factory(
        hass: Any, *args: Any, cookie_jar: CookieJar | None = None, **kw: Any
    ) -> FakeSession:
        session = FakeSession(api, cookie_jar)
        created.append(session)
        return session

    with (
        patch("custom_components.schoolboost.async_create_clientsession", factory),
        patch(
            "custom_components.schoolboost.config_flow.async_create_clientsession",
            factory,
        ),
    ):
        yield created


# Short windows keep the scheduling tests fast and independent of the
# (conservative) shipped defaults.
TEST_OPTIONS: dict[str, object] = {
    "windows_school_day": "06:00-08:00=5, 08:00-16:00=10, 16:00-21:00=15",
    "windows_eve_of_school_day": "08:00-17:00=60, 17:00-22:00=15",
    "websocket_max_interval": 15,
    "websocket_enabled": False,
}


@pytest.fixture
def entry(hass: HomeAssistant) -> MockConfigEntry:
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        title="schoolboost (Erika Muster)",
        unique_id="user-parent-1",
        data={
            CONF_EMAIL: "parent@example.invalid",
            CONF_PASSWORD: "secret",
            CONF_USER_ID: "user-parent-1",
            CONF_SCHOOL_ID: SCHOOL_ID,
            CONF_COOKIES: {SESSION_COOKIE: "sess-1"},
        },
        options=dict(DEFAULT_OPTIONS) | TEST_OPTIONS,
    )
    config_entry.add_to_hass(hass)
    return config_entry


async def setup(hass: HomeAssistant, entry: MockConfigEntry) -> Any:
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    return entry.runtime_data


async def settle(hass: HomeAssistant) -> None:
    await hass.async_block_till_done(wait_background_tasks=True)


@pytest.fixture
async def loaded(
    hass: HomeAssistant,
    berlin: None,
    sessions: list[FakeSession],
    entry: MockConfigEntry,
    freezer: Any,
) -> Any:
    """Integration set up on Wednesday 2026-12-02 10:00 Berlin."""
    freezer.move_to("2026-12-02T09:00:00+00:00")
    return await setup(hass, entry)
