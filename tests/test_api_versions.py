"""New API versions: probe from the repair, adopt, and contract checks."""

from datetime import timedelta
from typing import Any

from homeassistant.core import CoreState, HomeAssistant
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.schoolboost.const import DOMAIN
from custom_components.schoolboost.manager import issue_id
from custom_components.schoolboost.probe import effective_rpc_version

from .conftest import FakeApi, Reply, load, settle, setup

RPC = "x-schoolboost-rpc-version"


def _sent_versions(api: FakeApi) -> set[str]:
    return {h[RPC] for _, _, h in api.calls if RPC in h}


async def _bump_server(loaded: Any, api: FakeApi, freezer: Any) -> Any:
    api.server_version = "20"
    freezer.tick(timedelta(minutes=5))
    await loaded.async_cycle()
    assert loaded.pause.kind == "rpc_protocol_outdated"
    flows = loaded.hass.data["repairs"]["flow_manager"]
    iid = issue_id("rpc_protocol_outdated", loaded.entry.entry_id)
    flow = await flows.async_init(DOMAIN, data={"issue_id": iid})
    assert flow["step_id"] == "confirm"
    assert flow["description_placeholders"]["new"] == "20"
    return flows, flow


async def test_probe_passes_and_adopts(
    hass: HomeAssistant, loaded: Any, api: FakeApi, freezer: Any, entry: MockConfigEntry
) -> None:
    flows, flow = await _bump_server(loaded, api, freezer)
    # An unused new field is fine (and reported).
    chats = load("chats.json")
    chats["json"]["chats"][0]["pinned"] = False
    api.set("chat/getMyChats", Reply(body=chats))
    api.reset_calls()
    result = await flows.async_configure(flow["flow_id"], {})
    assert result["step_id"] == "adopt"
    placeholders = result["description_placeholders"]
    assert int(placeholders["checked"]) > 40
    assert "chat/getMyChats: chats[].pinned" in placeholders["new_fields"]
    # Probe: every used procedure once, all with the new version, nothing applied.
    assert _sent_versions(api) == {"20"}
    labels = set(api.labels())
    assert {
        "parents/getChildTimetable",
        "message/getMessages",
        "sickLeaves/list",
        "notifications/getFeed",
    } <= labels
    assert loaded.paused
    assert loaded.client.protocol_version == "19"

    result = await flows.async_configure(result["flow_id"], {})
    assert result["type"] == "create_entry"
    await settle(hass)
    assert not loaded.paused
    assert loaded.store.state.rpc_version == "20"
    assert _sent_versions(api) == {"20"}

    # Survives a restart.
    assert await hass.config_entries.async_unload(entry.entry_id)
    hass.set_state(CoreState.starting)
    manager = await setup(hass, entry)
    hass.set_state(CoreState.running)
    assert manager.client.protocol_version == "20"
    assert not manager.paused


async def test_probe_finds_changed_field_and_stays_paused(
    hass: HomeAssistant, loaded: Any, api: FakeApi, freezer: Any
) -> None:
    flows, flow = await _bump_server(loaded, api, freezer)
    timetable = load("timetable.json")
    for e in timetable["json"]["entries"]:
        e["weekday"] = e.pop("dayOfWeek")
    api.set("parents/getChildTimetable", Reply(body=timetable))
    result = await flows.async_configure(flow["flow_id"], {})
    assert result["type"] == "abort"
    assert result["reason"] == "probe_failed"
    assert (
        "parents/getChildTimetable: entries[].dayOfWeek fehlt"
        in result["description_placeholders"]["problems"]
    )
    assert loaded.paused
    assert loaded.client.protocol_version == "19"
    assert loaded.store.state.rpc_version is None
    assert loaded.last_probe is not None
    assert not loaded.last_probe.ok
    issue = ir.async_get(hass).async_get_issue(
        DOMAIN, issue_id("rpc_protocol_outdated", loaded.entry.entry_id)
    )
    assert issue is not None


async def test_probe_reports_http_errors(
    hass: HomeAssistant, loaded: Any, api: FakeApi, freezer: Any
) -> None:
    flows, flow = await _bump_server(loaded, api, freezer)
    api.set(
        "calendar/getUserEvents",
        Reply(
            status=400,
            body={
                "json": {
                    "code": "BAD_REQUEST",
                    "data": {"zodError": {"fieldErrors": {"range": ["Required"]}}},
                }
            },
        ),
    )
    result = await flows.async_configure(flow["flow_id"], {})
    assert result["reason"] == "probe_failed"
    problems = result["description_placeholders"]["problems"]
    assert "HTTP 400 auf calendar/getUserEvents" in problems
    assert "range" in problems
    assert loaded.paused


async def test_contract_violation_pauses_with_field_names(
    hass: HomeAssistant, loaded: Any, api: FakeApi, freezer: Any
) -> None:
    chats = load("chats.json")
    for chat in chats["json"]["chats"]:
        chat["unread"] = chat.pop("unreadCount")
    api.set("chat/getMyChats", Reply(body=chats))
    freezer.tick(timedelta(minutes=5))
    await loaded.async_cycle()
    assert loaded.paused
    assert loaded.pause.kind == "api_data_changed"
    assert loaded.pause.placeholders["fields"] == "chats[].unreadCount fehlt"
    assert loaded.pause.procedure == "chat/getMyChats"
    # Entities keep their last value.
    assert hass.states.get("sensor.schoolboost_account_unread_messages").state == "2"


async def test_new_unused_fields_are_noted_not_paused(
    hass: HomeAssistant, loaded: Any, api: FakeApi, freezer: Any, caplog: Any
) -> None:
    feed = load("feed.json")
    feed["json"]["items"][0]["priority"] = "high"
    api.set("notifications/getFeed", Reply(body=feed))
    freezer.tick(timedelta(minutes=5))
    await loaded.async_cycle(force_feed=True)
    assert not loaded.paused
    changes = loaded.store.state.api_changes
    assert changes[-1]["procedure"] == "notifications/getFeed"
    assert changes[-1]["added"] == ["items[].priority"]
    assert "high" not in repr(changes)
    # Seen once -> not reported again.
    await loaded.async_cycle(force_feed=True)
    assert len(loaded.store.state.api_changes) == len(changes)


def test_effective_version() -> None:
    assert effective_rpc_version(None) == "19"
    assert effective_rpc_version("20") == "20"
    # A later update with a newer built-in version wins over an old adoption.
    assert effective_rpc_version("18") == "19"
    assert effective_rpc_version("x") == "19"


async def test_passed_probe_is_reused_when_reopened(
    hass: HomeAssistant, loaded: Any, api: FakeApi, freezer: Any
) -> None:
    flows, flow = await _bump_server(loaded, api, freezer)
    result = await flows.async_configure(flow["flow_id"], {})
    assert result["step_id"] == "adopt"
    # Dialog closed without OK, reopened 20 min later: no second probe.
    flows.async_abort(result["flow_id"])
    freezer.tick(timedelta(minutes=20))
    api.reset_calls()
    iid = issue_id("rpc_protocol_outdated", loaded.entry.entry_id)
    flow = await flows.async_init(DOMAIN, data={"issue_id": iid})
    result = await flows.async_configure(flow["flow_id"], {})
    assert result["step_id"] == "adopt"
    assert api.calls == []
    # Empty lists render inline, never as a bare "-" line (Markdown heading).
    assert result["description_placeholders"]["unchecked"] == "–"  # noqa: RUF001
    result = await flows.async_configure(result["flow_id"], {})
    assert result["type"] == "create_entry"
    assert loaded.store.state.passed_probe is None


async def test_stale_passed_probe_is_not_reused(
    hass: HomeAssistant, loaded: Any, api: FakeApi, freezer: Any
) -> None:
    flows, flow = await _bump_server(loaded, api, freezer)
    result = await flows.async_configure(flow["flow_id"], {})
    flows.async_abort(result["flow_id"])
    freezer.tick(timedelta(minutes=61))
    api.reset_calls()
    iid = issue_id("rpc_protocol_outdated", loaded.entry.entry_id)
    flow = await flows.async_init(DOMAIN, data={"issue_id": iid})
    await flows.async_configure(flow["flow_id"], {})
    assert api.count("parents/getChildren") == 1


async def _open_api_error(loaded: Any, api: FakeApi, freezer: Any) -> tuple[Any, Any]:
    """Pause on a maintenance 503 and open its repair dialog."""
    api.set(
        "chat/getMyChats", Reply(status=503, body={"json": {"code": "MAINTENANCE"}})
    )
    freezer.tick(timedelta(minutes=5))
    await loaded.async_cycle()
    assert loaded.pause.kind == "api_error"
    api.set("chat/getMyChats", Reply(body=load("chats.json")))
    flows = loaded.hass.data["repairs"]["flow_manager"]
    iid = issue_id("api_error", loaded.entry.entry_id)
    return flows, await flows.async_init(DOMAIN, data={"issue_id": iid})


async def test_api_error_dialog_continues_with_new_version(
    hass: HomeAssistant, loaded: Any, api: FakeApi, freezer: Any
) -> None:
    flows, flow = await _open_api_error(loaded, api, freezer)
    # Maintenance over, but the server came back with a new API version.
    api.server_version = "20"
    api.reset_calls()
    result = await flows.async_configure(flow["flow_id"], {})
    assert result["step_id"] == "version"
    assert result["description_placeholders"]["old"] == "19"
    assert result["description_placeholders"]["new"] == "20"
    # Only the test call so far; the probe needs its own click.
    assert _sent_versions(api) == {"19"}
    api.reset_calls()
    result = await flows.async_configure(result["flow_id"], {})
    assert result["step_id"] == "adopt"
    assert _sent_versions(api) == {"20"}
    assert loaded.paused
    result = await flows.async_configure(result["flow_id"], {})
    assert result["type"] == "create_entry"
    await settle(hass)
    assert not loaded.paused
    assert loaded.client.protocol_version == "20"
    assert not [i for i in ir.async_get(hass).issues.values() if i.domain == DOMAIN]


async def test_replaced_dialog_makes_no_request(
    hass: HomeAssistant, loaded: Any, api: FakeApi, freezer: Any
) -> None:
    flows, flow = await _open_api_error(loaded, api, freezer)
    api.server_version = "20"
    assert not await loaded.async_try_resume()
    api.reset_calls()
    result = await flows.async_configure(flow["flow_id"], {})
    assert result["step_id"] == "version"
    assert api.calls == []


async def test_dialog_points_to_new_issue_on_other_cause(
    hass: HomeAssistant, loaded: Any, api: FakeApi, freezer: Any
) -> None:
    flows, flow = await _open_api_error(loaded, api, freezer)
    api.set("chat/getTotalUnreadMessages", Reply(status=401))
    result = await flows.async_configure(flow["flow_id"], {})
    assert result["type"] == "abort"
    assert result["reason"] == "cause_changed"
    assert loaded.pause.kind == "auth_failed"
    issue = ir.async_get(hass).async_get_issue(
        DOMAIN, issue_id("auth_failed", loaded.entry.entry_id)
    )
    assert issue is not None
