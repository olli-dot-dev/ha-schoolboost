"""A timetable the school withholds (403) does not pause the integration."""

from typing import Any

from homeassistant.core import CoreState, HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry

from .conftest import FakeApi, Reply, load, setup

FORBIDDEN = Reply(
    status=403,
    body={
        "json": {
            "code": "FORBIDDEN",
            "message": "Der Stundenplan ist für Eltern noch nicht freigegeben.",
        }
    },
)


async def test_withheld_timetable_does_not_pause(
    hass: HomeAssistant, loaded: Any, api: FakeApi
) -> None:
    api.set("parents/getChildTimetable", FORBIDDEN)
    await loaded.async_cycle(daily=True)
    assert not loaded.paused
    assert api.count("chat/getMyChats") >= 1  # messages keep working
    today = hass.states.get("sensor.max_muster_lessons_today")
    assert today.state == "unknown"
    assert today.attributes["timetable_released"] is False
    assert hass.states.get("sensor.max_muster_next_lesson").state == "unknown"
    assert hass.states.get("sensor.max_muster_class").state == "5b"

    # Released again -> picked up with the next daily sync.
    api.set("parents/getChildTimetable", Reply(body=load("timetable.json")))
    await loaded.async_cycle(daily=True)
    today = hass.states.get("sensor.max_muster_lessons_today")
    assert today.state != "unknown"
    assert "timetable_released" not in today.attributes


async def test_withheld_state_survives_restart(
    hass: HomeAssistant, loaded: Any, api: FakeApi, entry: MockConfigEntry
) -> None:
    api.set("parents/getChildTimetable", FORBIDDEN)
    await loaded.async_cycle(daily=True)
    assert await hass.config_entries.async_unload(entry.entry_id)
    hass.set_state(CoreState.starting)
    await setup(hass, entry)
    hass.set_state(CoreState.running)
    today = hass.states.get("sensor.max_muster_lessons_today")
    assert today.attributes["timetable_released"] is False


async def test_other_timetable_errors_still_pause(
    hass: HomeAssistant, loaded: Any, api: FakeApi
) -> None:
    api.set("parents/getChildTimetable", Reply(status=500))
    await loaded.async_cycle(daily=True)
    assert loaded.paused
    assert loaded.pause.kind == "api_error"


async def test_403_elsewhere_still_pauses(
    hass: HomeAssistant, loaded: Any, api: FakeApi
) -> None:
    api.set("calendar/getUserEvents", FORBIDDEN)
    await loaded.async_cycle(daily=True)
    assert loaded.paused
    assert loaded.pause.placeholders["message"].endswith("freigegeben")
