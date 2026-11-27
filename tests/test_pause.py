"""Pause + repair behaviour, login gate, service guards."""

from datetime import timedelta
from typing import Any

import pytest
from homeassistant.core import CoreState, HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_capture_events,
)

from custom_components.schoolboost.const import (
    CONF_COOKIES,
    DOMAIN,
    EVENT_PAUSED,
    EVENT_RESUMED,
)
from custom_components.schoolboost.manager import issue_id

from .conftest import FakeApi, Reply, load, settle, setup


def _issues(hass: HomeAssistant) -> list[str]:
    reg = ir.async_get(hass)
    return sorted(
        i.translation_key or "" for i in reg.issues.values() if i.domain == DOMAIN
    )


@pytest.mark.parametrize(
    ("status", "body", "headers", "kind"),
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
            "rpc_protocol_outdated",
        ),
        (401, {"json": {"code": "UNAUTHORIZED"}}, {}, "auth_failed"),
        (
            403,
            {"json": {"code": "FORBIDDEN", "data": {"sessionMissing": True}}},
            {},
            "auth_failed",
        ),
        (403, {"json": {"code": "FORBIDDEN"}}, {}, "api_error"),
        (404, {"json": {"code": "NOT_FOUND"}}, {}, "api_error"),
        (
            400,
            {"json": {"code": "BAD_REQUEST", "data": {"zodError": {}}}},
            {},
            "api_error",
        ),
        (
            429,
            {"json": {"code": "TOO_MANY_REQUESTS"}},
            {"Retry-After": "600"},
            "rate_limited",
        ),
        (500, None, {}, "api_error"),
        (503, None, {"Retry-After": "60"}, "api_error"),
    ],
)
async def test_http_error_pauses(
    hass: HomeAssistant,
    loaded: Any,
    api: FakeApi,
    freezer: Any,
    status: int,
    body: Any,
    headers: dict[str, str],
    kind: str,
) -> None:
    paused = async_capture_events(hass, EVENT_PAUSED)
    api.set("chat/getMyChats", Reply(status=status, body=body, headers=headers))
    freezer.tick(timedelta(minutes=5))
    await loaded.async_cycle()
    assert loaded.paused
    assert loaded.pause.kind == kind
    assert loaded.pause.http_status == status
    assert loaded.pause.procedure == "chat/getMyChats"
    assert _issues(hass) == [kind]
    assert loaded.next_update is None
    assert [e.data["reason"] for e in paused] == [kind]
    assert hass.states.get("binary_sensor.schoolboost_account_paused").state == "on"
    status_state = hass.states.get("sensor.schoolboost_account_status")
    assert status_state.state == "paused"
    assert status_state.attributes["http_status"] == status
    # Entities keep their last value.
    assert hass.states.get("sensor.schoolboost_account_unread_messages").state == "2"
    # No automatic retry: further cycles do nothing.
    api.reset_calls()
    freezer.tick(timedelta(hours=2))
    await loaded.async_cycle()
    assert api.calls == []
    if status == 412:
        issue = ir.async_get(hass).async_get_issue(
            DOMAIN, issue_id(kind, loaded.entry.entry_id)
        )
        assert issue.translation_placeholders["new"] == "16"
        assert issue.translation_placeholders["old"] == "15"


async def test_refresh_service_guards(
    hass: HomeAssistant, loaded: Any, api: FakeApi, freezer: Any
) -> None:
    with pytest.raises(HomeAssistantError) as err:
        await hass.services.async_call(DOMAIN, "refresh", {}, blocking=True)
    assert err.value.translation_key == "too_soon"
    freezer.tick(timedelta(seconds=121))
    await hass.services.async_call(DOMAIN, "refresh", {"scope": "all"}, blocking=True)
    assert api.count("parents/getChildren") == 2
    await loaded.async_pause("api_error")
    freezer.tick(timedelta(seconds=300))
    with pytest.raises(HomeAssistantError) as err:
        await hass.services.async_call(DOMAIN, "refresh", {}, blocking=True)
    assert err.value.translation_key == "paused"


async def test_three_timeouts_pause(
    hass: HomeAssistant, loaded: Any, api: FakeApi, freezer: Any
) -> None:
    api.set("chat/getMyChats", Reply(exc=TimeoutError()))
    for attempt in range(1, 3):
        freezer.tick(timedelta(minutes=5))
        await loaded.async_cycle()
        assert not loaded.paused
        assert loaded.network_failures == attempt
        # Backoff: interval x 2^n.
        assert loaded.next_update - dt_util.utcnow() >= timedelta(
            minutes=10 * 2**attempt
        )
    freezer.tick(timedelta(minutes=5))
    await loaded.async_cycle()
    assert loaded.pause.kind == "api_unreachable"
    assert _issues(hass) == ["api_unreachable"]


async def test_budget_exceeded_pauses(
    hass: HomeAssistant, loaded: Any, api: FakeApi, freezer: Any
) -> None:
    loaded.budget.per_hour = loaded.budget.requests_last_hour() + 1
    freezer.tick(timedelta(minutes=5))
    await loaded.async_cycle()
    assert loaded.pause.kind == "request_budget_exceeded"
    assert loaded.retry_blocked_until() is not None
    assert not await loaded.async_try_resume()


async def test_repair_retry_flow(
    hass: HomeAssistant, loaded: Any, api: FakeApi, freezer: Any
) -> None:
    resumed = async_capture_events(hass, EVENT_RESUMED)
    api.set("chat/getMyChats", Reply(status=500))
    freezer.tick(timedelta(minutes=5))
    await loaded.async_cycle()
    manager = hass.data["repairs"]["flow_manager"]
    iid = issue_id("api_error", loaded.entry.entry_id)
    # Still failing -> stays paused.
    api.set("chat/getTotalUnreadMessages", Reply(status=500))
    flow = await manager.async_init(DOMAIN, data={"issue_id": iid})
    assert flow["step_id"] == "confirm"
    result = await manager.async_configure(flow["flow_id"], {})
    assert result["errors"] == {"base": "still_failing"}
    assert loaded.paused
    # Works now.
    api.set("chat/getTotalUnreadMessages", Reply(body={"json": 2}))
    api.set("chat/getMyChats", Reply(body=load("chats.json")))
    result = await manager.async_configure(flow["flow_id"], {})
    assert result["type"] == "create_entry"
    await settle(hass)
    assert not loaded.paused
    assert _issues(hass) == []
    assert len(resumed) == 1
    assert loaded.next_update is not None


async def test_repair_too_early_with_retry_after(
    hass: HomeAssistant, loaded: Any, api: FakeApi, freezer: Any
) -> None:
    api.set("chat/getMyChats", Reply(status=429, headers={"Retry-After": "3600"}))
    freezer.tick(timedelta(minutes=5))
    await loaded.async_cycle()
    manager = hass.data["repairs"]["flow_manager"]
    iid = issue_id("rate_limited", loaded.entry.entry_id)
    flow = await manager.async_init(DOMAIN, data={"issue_id": iid})
    api.reset_calls()
    result = await manager.async_configure(flow["flow_id"], {})
    assert result["errors"] == {"base": "too_early"}
    assert api.calls == []


async def test_auth_repair_starts_reauth(
    hass: HomeAssistant, loaded: Any, api: FakeApi, freezer: Any
) -> None:
    api.set("chat/getMyChats", Reply(status=401))
    freezer.tick(timedelta(minutes=5))
    await loaded.async_cycle()
    manager = hass.data["repairs"]["flow_manager"]
    flow = await manager.async_init(
        DOMAIN, data={"issue_id": issue_id("auth_failed", loaded.entry.entry_id)}
    )
    result = await manager.async_configure(flow["flow_id"], {})
    assert result["type"] == "create_entry"
    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert [f["context"]["source"] for f in flows] == ["reauth"]
    assert "auth/sign-in/email" not in api.labels()


async def test_pause_survives_restart_but_reload_lifts(
    hass: HomeAssistant, loaded: Any, api: FakeApi, freezer: Any, entry: MockConfigEntry
) -> None:
    api.set("chat/getMyChats", Reply(status=500))
    freezer.tick(timedelta(minutes=5))
    await loaded.async_cycle()
    assert await hass.config_entries.async_unload(entry.entry_id)
    # Restart: HA is starting -> pause stays, no requests at all.
    api.reset_calls()
    hass.set_state(CoreState.starting)
    manager = await setup(hass, entry)
    assert manager.paused
    assert api.calls == []
    assert _issues(hass) == ["api_error"]
    hass.set_state(CoreState.running)
    # Reload while running lifts the pause.
    api.set("chat/getMyChats", Reply(body=load("chats.json")))
    assert await hass.config_entries.async_reload(entry.entry_id)
    await settle(hass)
    assert not entry.runtime_data.paused
    assert _issues(hass) == []


async def test_invalid_session_logs_in_once_then_gate(
    hass: HomeAssistant,
    berlin: None,
    sessions: Any,
    entry: MockConfigEntry,
    freezer: Any,
    api: FakeApi,
) -> None:
    freezer.move_to("2026-12-02T09:00:00+00:00")
    hass.config_entries.async_update_entry(
        entry, data={k: v for k, v in entry.data.items() if k != CONF_COOKIES}
    )
    # No stored session -> exactly one automatic login.
    manager = await setup(hass, entry)
    assert api.count("auth/sign-in/email") == 1
    assert not manager.paused
    # Session invalid again 1 h later -> no second login, pause instead.
    manager.session_checked = False
    manager.store.state.cookies = {"x": "y"}
    api.set("auth/get-session", Reply(body=None))
    freezer.tick(timedelta(hours=1))
    await manager.async_cycle()
    assert api.count("auth/sign-in/email") == 1
    assert manager.pause.kind == "auth_failed"


async def test_failed_login_pauses_immediately(
    hass: HomeAssistant,
    berlin: None,
    sessions: Any,
    entry: MockConfigEntry,
    freezer: Any,
    api: FakeApi,
) -> None:
    freezer.move_to("2026-12-02T09:00:00+00:00")
    hass.config_entries.async_update_entry(
        entry, data={k: v for k, v in entry.data.items() if k != CONF_COOKIES}
    )
    api.set(
        "auth/sign-in/email",
        Reply(status=401, body={"code": "INVALID_EMAIL_OR_PASSWORD"}),
    )
    manager = await setup(hass, entry)
    assert api.count("auth/sign-in/email") == 1
    assert manager.pause.kind == "auth_failed"
    assert manager.store.state.last_login is not None


async def test_cookie_handoff_and_persistence(hass: HomeAssistant, loaded: Any) -> None:
    assert CONF_COOKIES not in loaded.entry.data
    assert loaded.store.state.cookies == {"better-auth.session_token": "sess-1"}
    assert loaded.store.state.last_login is not None


async def test_diagnostics_redacted(hass: HomeAssistant, loaded: Any) -> None:
    from custom_components.schoolboost.diagnostics import (
        async_get_config_entry_diagnostics,
    )

    diag = await async_get_config_entry_diagnostics(hass, loaded.entry)
    text = repr(diag)
    for secret in (
        "secret",
        "parent@example.invalid",
        "sess-1",
        "Erika",
        "Max Muster",
        "Wandertag",
        "example.invalid/ics",
    ):
        assert secret not in text
    assert diag["chats"] == 2
    assert diag["children"] == 1
