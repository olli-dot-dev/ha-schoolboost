"""Daily data is cached so restarts stay cheap."""

import json
from typing import Any

from homeassistant.core import CoreState, HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry

from .conftest import FakeApi, setup

DAILY = (
    "parents/getChildren",
    "parents/getChildTimetable",
    "calendar/getUserEvents",
    "holidays/listPublicBySchool",
    "holidays/listSchoolFreeDays",
    "calendarFeeds/getSettings",
)


async def _restart(hass: HomeAssistant, entry: MockConfigEntry, api: FakeApi) -> Any:
    assert await hass.config_entries.async_unload(entry.entry_id)
    api.reset_calls()
    hass.set_state(CoreState.starting)
    manager = await setup(hass, entry)
    hass.set_state(CoreState.running)
    return manager


async def test_restart_reuses_fresh_cache(
    hass: HomeAssistant, loaded: Any, api: FakeApi, entry: MockConfigEntry
) -> None:
    cache = loaded.store.state.daily_cache
    assert cache is not None
    assert "secret" not in json.dumps(cache)  # no ICS URL on disk
    lessons = hass.states.get("sensor.max_muster_lessons_today").state
    manager = await _restart(hass, entry, api)
    assert not any(api.count(label) for label in DAILY)
    assert api.count("sickLeaves/list") == 1
    assert api.count("chat/getMyChats") == 1
    assert len(api.calls) <= 6  # was 13 with a full daily fetch
    assert hass.states.get("sensor.max_muster_lessons_today").state == lessons
    assert hass.states.get("sensor.schoolboost_account_day_type").state == "school_day"
    assert manager.next_daily is not None


async def test_restart_after_daily_slot_refetches(
    hass: HomeAssistant,
    loaded: Any,
    api: FakeApi,
    entry: MockConfigEntry,
    freezer: Any,
) -> None:
    # Cache from Wednesday 10:00; Thursday 07:00 is past the 05:30 slot.
    freezer.move_to("2026-12-03T06:00:00+00:00")
    await _restart(hass, entry, api)
    assert api.count("parents/getChildren") == 1
    assert api.count("calendarFeeds/getSettings") == 1


async def test_broken_cache_refetches(
    hass: HomeAssistant, loaded: Any, api: FakeApi, entry: MockConfigEntry
) -> None:
    loaded.store.state.daily_cache = {"fetched_at": "garbage"}
    await loaded.store.async_save()
    await _restart(hass, entry, api)
    assert api.count("parents/getChildren") == 1


async def test_request_counter_survives_restart_without_dip(
    hass: HomeAssistant, loaded: Any, api: FakeApi, entry: MockConfigEntry
) -> None:
    before = loaded.budget.requests_today()
    assert before > 0
    seen: list[str] = []

    def _record(event: Any) -> None:
        if (
            event.data["entity_id"].endswith("requests_today")
            and event.data["new_state"]
        ):
            seen.append(event.data["new_state"].state)

    hass.bus.async_listen("state_changed", _record)
    await _restart(hass, entry, api)
    await hass.async_block_till_done()
    assert seen
    assert all(int(s) >= before for s in seen if s.isdigit())
