"""Client: allowlist, error mapping, budget, sequencing."""

import asyncio
import re
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pytest
from homeassistant.util import dt as dt_util

from custom_components.schoolboost import api as api_mod
from custom_components.schoolboost.api import (
    READ_PROCEDURES,
    RequestBudget,
    SchoolboostBudgetExceededError,
    SchoolboostClient,
    SchoolboostConnectionError,
    SchoolboostHttpError,
    SchoolboostTwoFactorRequiredError,
)
from custom_components.schoolboost.const import RPC_PROTOCOL_VERSION, USER_AGENT

from .conftest import FakeApi, FakeSession, Reply

COMPONENT = Path(__file__).parent.parent / "custom_components" / "schoolboost"


def test_no_mutation_procedure_anywhere() -> None:
    """Only get*/list* procedures, nothing with mark/create/update/delete."""
    pattern = re.compile(r"[\"'](\w+)/(\w+)[\"']")
    bad = re.compile(r"mark|create|update|delete|send|remove|join|leave", re.IGNORECASE)
    for proc in READ_PROCEDURES:
        name = proc.split("/")[1]
        assert re.match(r"^(get|list)[A-Z]|^list$", name), proc
        assert not bad.search(name), proc
    for path in COMPONENT.glob("*.py"):
        for area, proc in pattern.findall(path.read_text()):
            if area in {"auth", "api", "sign-in", "application"}:
                continue
            assert f"{area}/{proc}" in READ_PROCEDURES, f"{path.name}: {area}/{proc}"
    assert "parents/getParentChildren" not in READ_PROCEDURES


async def test_rpc_refuses_non_allowlisted(api: FakeApi) -> None:
    client = SchoolboostClient(FakeSession(api))  # type: ignore[arg-type]
    for proc in ("message/markMessagesAsRead", "notifications/markAllRead"):
        with pytest.raises(ValueError, match="not allowlisted"):
            await client.rpc(proc, {})
    assert api.calls == []


async def test_rpc_headers_and_body(api: FakeApi) -> None:
    client = SchoolboostClient(FakeSession(api))  # type: ignore[arg-type]
    result = await client.rpc("parents/getChildren", {"schoolId": "s"})
    assert result[0]["id"] == "child-1"
    label, payload, headers = api.calls[0]
    assert payload == {"json": {"schoolId": "s"}}
    assert headers["x-schoolboost-rpc-version"] == RPC_PROTOCOL_VERSION
    assert headers["Origin"] == "https://schule.schoolboost.de"
    assert headers["User-Agent"] == USER_AGENT
    assert "Mozilla" not in headers["User-Agent"]
    await client.rpc("notifications/getUnreadCounts")
    assert api.calls[1][1] == {}


@pytest.mark.parametrize(
    ("status", "body", "headers", "check"),
    [
        (
            412,
            {
                "json": {
                    "code": "PRECONDITION_FAILED",
                    "data": {"upgradeRequired": True, "serverProtocolVersion": "16"},
                }
            },
            {},
            lambda e: e.is_protocol_outdated and e.server_version == "16",
        ),
        (401, {"json": {"code": "UNAUTHORIZED"}}, {}, lambda e: e.is_auth),
        (
            403,
            {"json": {"code": "FORBIDDEN", "data": {"sessionMissing": True}}},
            {},
            lambda e: e.is_auth,
        ),
        (403, {"json": {"code": "FORBIDDEN"}}, {}, lambda e: not e.is_auth),
        (
            429,
            {"json": {"code": "TOO_MANY"}},
            {"Retry-After": "120"},
            lambda e: e.retry_after == 120,
        ),
        (
            400,
            {"json": {"code": "BAD_REQUEST", "data": {"zodError": {"x": 1}}}},
            {},
            lambda e: e.zod_error and e.invalid_fields == [],
        ),
        (
            400,
            {
                "json": {
                    "code": "BAD_REQUEST",
                    "data": {"zodError": {"fieldErrors": {"to": ["x"], "from": []}}},
                }
            },
            {},
            lambda e: e.invalid_fields == ["from", "to"] and e.zod_hints == ["to: x"],
        ),
        (
            400,
            {
                "json": {
                    "data": {
                        "zodError": {"issues": [{"path": ["range", 0], "message": "s"}]}
                    }
                }
            },
            {},
            lambda e: e.invalid_fields == ["range.0"],
        ),
        (500, None, {}, lambda e: e.code is None),
    ],
)
async def test_error_mapping(
    api: FakeApi, status: int, body: Any, headers: Any, check: Any
) -> None:
    api.set("chat/getMyChats", Reply(status=status, body=body, headers=headers))
    client = SchoolboostClient(FakeSession(api))  # type: ignore[arg-type]
    with pytest.raises(SchoolboostHttpError) as err:
        await client.rpc("chat/getMyChats", {"schoolId": "s"})
    assert err.value.status == status
    assert check(err.value)


async def test_connection_error(api: FakeApi) -> None:
    api.set("chat/getMyChats", Reply(exc=TimeoutError()))
    client = SchoolboostClient(FakeSession(api))  # type: ignore[arg-type]
    with pytest.raises(SchoolboostConnectionError):
        await client.rpc("chat/getMyChats", {})


async def test_login_two_factor(api: FakeApi) -> None:
    api.set("auth/sign-in/email", Reply(body={"twoFactorRedirect": True}))
    client = SchoolboostClient(FakeSession(api))  # type: ignore[arg-type]
    with pytest.raises(SchoolboostTwoFactorRequiredError):
        await client.login("a@b.invalid", "pw")


async def test_cookie_roundtrip(api: FakeApi) -> None:
    client = SchoolboostClient(FakeSession(api))  # type: ignore[arg-type]
    await client.login("a@b.invalid", "pw")
    cookies = client.export_cookies()
    assert cookies == {"better-auth.session_token": "sess-new"}
    other = SchoolboostClient(FakeSession(api))  # type: ignore[arg-type]
    other.import_cookies(cookies)
    assert other.export_cookies() == cookies


async def test_requests_are_sequential(api: FakeApi) -> None:
    client = SchoolboostClient(FakeSession(api))  # type: ignore[arg-type]
    await asyncio.gather(*(client.rpc("chat/getMyChats", {}) for _ in range(5)))
    assert api.max_in_flight == 1


async def test_request_spacing(api: FakeApi) -> None:
    client = SchoolboostClient(FakeSession(api), spacing=0.05)  # type: ignore[arg-type]
    loop = asyncio.get_running_loop()
    start = loop.time()
    for _ in range(3):
        await client.rpc("chat/getMyChats", {})
    assert loop.time() - start >= 0.1
    assert api_mod.MIN_REQUEST_SPACING == 0  # patched in tests


async def test_budget_hour_cap(api: FakeApi) -> None:
    budget = RequestBudget(per_hour=3, per_day=100)
    client = SchoolboostClient(FakeSession(api), budget=budget)  # type: ignore[arg-type]
    for _ in range(3):
        await client.rpc("chat/getMyChats", {})
    with pytest.raises(SchoolboostBudgetExceededError) as err:
        await client.rpc("chat/getMyChats", {})
    assert err.value.scope == "hour"
    assert len(api.calls) == 3


def test_budget_day_cap_and_windows() -> None:
    budget = RequestBudget(per_hour=2, per_day=3)
    # Fixed local morning: the steps below must not cross midnight.
    now = dt_util.start_of_local_day(date(2026, 12, 2)) + timedelta(hours=8)
    budget.consume(now)
    budget.consume(now)
    with pytest.raises(SchoolboostBudgetExceededError):
        budget.consume(now + timedelta(minutes=10))
    later = now + timedelta(hours=1, seconds=1)
    budget.consume(later)
    with pytest.raises(SchoolboostBudgetExceededError) as err:
        budget.consume(later + timedelta(hours=2))
    assert err.value.scope == "day"
    restored = RequestBudget(per_hour=2, per_day=3)
    restored.load(budget.to_dict())
    assert restored.requests_today(later) == budget.requests_today(later)


def test_budget_defaults() -> None:
    budget = RequestBudget()
    assert (budget.per_hour, budget.per_day) == (40, 400)


def test_structure_never_contains_values() -> None:
    from custom_components.schoolboost.models import structure

    raw = {
        "entries": [
            {"subjects": [{"name": "Geheim"}], "teachers": None},
            {"subjects": [{"shortName": "X"}], "teachers": [{"name": "Frau A"}]},
        ],
        "childName": "Max",
    }
    result = structure(raw)
    assert result == {
        "childName": "str",
        "entries": [
            {
                "subjects": [{"name": "str", "shortName": "str"}],
                "teachers": [{"name": "str"}],
            }
        ],
    }
    assert "Geheim" not in str(result)
    assert "Max" not in str(result)
