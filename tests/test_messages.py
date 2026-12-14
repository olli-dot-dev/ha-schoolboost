"""Message/notification sync, events and entities."""

import copy
from datetime import timedelta
from typing import Any

from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import async_capture_events

from custom_components.schoolboost.const import (
    EVENT_NEW_MESSAGE,
    EVENT_NEW_NOTIFICATION,
)

from .conftest import FakeApi, Reply, load, settle


def _chats_with_new_last(at: str = "2026-12-02T08:10:00.000Z") -> dict[str, Any]:
    body = load("chats.json")
    chat = body["json"]["chats"][0]
    chat["lastMessageAt"] = at
    chat["unreadCount"] = 4
    chat["messages"] = [load("messages_page.json")["json"]["messages"][0]]
    return body


async def test_first_run_records_without_events(
    hass: HomeAssistant,
    berlin: None,
    sessions: Any,
    entry: Any,
    freezer: Any,
    api: FakeApi,
) -> None:
    events = async_capture_events(hass, EVENT_NEW_MESSAGE)
    notes = async_capture_events(hass, EVENT_NEW_NOTIFICATION)
    freezer.move_to("2026-12-02T09:00:00+00:00")
    from .conftest import setup

    manager = await setup(hass, entry)
    assert events == []
    assert notes == []
    assert api.count("message/getMessages") == 0
    assert manager.store.state.chats["chat-channel-1"]["id"] == "m-3"
    # Account sensors.
    assert hass.states.get("sensor.schoolboost_account_unread_messages").state == "2"
    last = hass.states.get("sensor.schoolboost_account_last_message")
    assert last.state.startswith("Elternbrief: Wandertag")
    assert "\n" not in last.state
    assert last.attributes["chat_name"] == "Elternbriefe 5b"
    assert (
        hass.states.get("binary_sensor.schoolboost_account_new_messages").state == "on"
    )
    note = hass.states.get("sensor.schoolboost_account_last_notification")
    assert note.state == "Schulfest"
    assert (
        note.attributes["text"] == "Am Samstag ist Schulfest.\nAlle sind eingeladen !"
    )
    # Chat devices.
    assert hass.states.get("sensor.elternbriefe_5b_unread").state == "2"
    assert (
        hass.states.get("sensor.lehrkraft_b_last_message").state
        == "Danke für die Info."
    )


async def test_new_messages_fire_events_in_order(
    hass: HomeAssistant, loaded: Any, api: FakeApi, freezer: Any
) -> None:
    events = async_capture_events(hass, EVENT_NEW_MESSAGE)
    api.set("chat/getMyChats", Reply(body=_chats_with_new_last()))
    api.reset_calls()
    freezer.tick(timedelta(minutes=5))
    await loaded.async_refresh("messages")
    await settle(hass)
    assert [e.data["message_id"] for e in events] == ["m-4", "m-5"]  # no sys/deleted
    first = events[0].data
    assert first["chat_name"] == "Elternbriefe 5b"
    assert first["chat_type"] == "CHANNEL"
    assert first["has_attachments"] is True
    assert first["attachment_count"] == 1
    assert first["entry_id"] == loaded.entry.entry_id
    assert api.count("message/getMessages") == 1
    payload = next(c[1] for c in api.calls if c[0] == "message/getMessages")
    assert payload["json"]["limit"] == 20
    assert loaded.store.state.chats["chat-channel-1"]["id"] == "m-5"
    # Event entity mirrors the bus event.
    state = hass.states.get("event.schoolboost_account_new_message")
    assert state.attributes["message_id"] == "m-5"
    # Unchanged lastMessageAt -> no getMessages next time.
    api.reset_calls()
    freezer.tick(timedelta(minutes=5))
    await loaded.async_refresh("messages")
    assert api.count("message/getMessages") == 0
    assert len(events) == 2


async def test_regular_sync_makes_two_calls(
    hass: HomeAssistant, loaded: Any, api: FakeApi, freezer: Any
) -> None:
    api.reset_calls()
    freezer.tick(timedelta(minutes=5))
    await loaded.async_refresh("messages")
    assert sorted(api.labels()) == [
        "chat/getMyChats",
        "notifications/getFeed",  # refresh service forces the feed
        "notifications/getUnreadCounts",
    ]
    api.reset_calls()
    freezer.tick(timedelta(minutes=5))
    await loaded.async_cycle()
    assert sorted(api.labels()) == ["chat/getMyChats", "notifications/getUnreadCounts"]


async def test_paging_until_known_id(
    hass: HomeAssistant, loaded: Any, api: FakeApi, freezer: Any
) -> None:
    events = async_capture_events(hass, EVENT_NEW_MESSAGE)
    api.set(
        "chat/getMyChats", Reply(body=_chats_with_new_last("2026-12-02T09:30:00.000Z"))
    )

    def page(ids: list[tuple[str, int]], cursor: str | None) -> Reply:
        base = load("messages_page.json")["json"]["messages"][0]
        msgs = []
        for mid, minute in ids:
            m = copy.deepcopy(base)
            m["id"] = mid
            m["createdAt"] = f"2026-12-02T09:{minute:02d}:00.000Z"
            msgs.append(m)
        return Reply(
            body={
                "json": {
                    "messages": msgs,
                    "nextCursor": cursor,
                    "hasMore": bool(cursor),
                }
            }
        )

    first = page([("p1", 25), ("p2", 24)], "c1")
    second = page([("p3", 23), ("p4", 22)], "c2")
    second.body["json"]["messages"].append(
        load("messages_page.json")["json"]["messages"][-1]  # m-3 = known
    )
    api.queue("message/getMessages", first, second)
    freezer.tick(timedelta(minutes=5))
    await loaded.async_cycle()
    calls = [c[1]["json"] for c in api.calls if c[0] == "message/getMessages"]
    assert len(calls) == 2
    assert calls[1]["cursor"] == "c1"
    assert [e.data["message_id"] for e in events] == ["p4", "p3", "p2", "p1"]


async def test_paging_max_three_pages(
    hass: HomeAssistant, loaded: Any, api: FakeApi, freezer: Any
) -> None:
    api.set(
        "chat/getMyChats", Reply(body=_chats_with_new_last("2026-12-02T09:30:00.000Z"))
    )
    endless = Reply(
        body={
            "json": {
                "messages": [load("messages_page.json")["json"]["messages"][0]],
                "nextCursor": "more",
                "hasMore": True,
            }
        }
    )
    api.set("message/getMessages", endless)
    freezer.tick(timedelta(minutes=5))
    api.reset_calls()
    await loaded.async_cycle()
    assert api.count("message/getMessages") == 3


async def test_new_notification(
    hass: HomeAssistant, loaded: Any, api: FakeApi, freezer: Any
) -> None:
    notes = async_capture_events(hass, EVENT_NEW_NOTIFICATION)
    feed = load("feed.json")
    feed["json"]["items"].insert(
        0,
        {
            "type": "announcement",
            "id": "n-2",
            "title": "Hitzefrei",
            "body": "Heute ab <i>11:30</i>.",
            "occurredAt": "2026-12-02T09:10:00.000Z",
            "isRead": False,
        },
    )
    api.set("notifications/getFeed", Reply(body=feed))
    api.set("notifications/getUnreadCounts", Reply(body={"json": {"count": 2}}))
    freezer.tick(timedelta(minutes=5))
    await loaded.async_cycle()
    assert [n.data["notification_id"] for n in notes] == ["n-2"]
    assert notes[0].data["text"] == "Heute ab 11:30."
    assert (
        hass.states.get("sensor.schoolboost_account_unread_notifications").state == "2"
    )
    assert (
        hass.states.get("sensor.schoolboost_account_last_notification").state
        == "Hitzefrei"
    )


async def test_new_chat_after_setup(
    hass: HomeAssistant, loaded: Any, api: FakeApi, freezer: Any
) -> None:
    events = async_capture_events(hass, EVENT_NEW_MESSAGE)
    chats = load("chats.json")
    new_chat = copy.deepcopy(chats["json"]["chats"][0])
    new_chat.update(
        id="chat-new", name="Klassenfahrt", lastMessageAt="2026-12-02T09:20:00.000Z"
    )
    chats["json"]["chats"].append(new_chat)
    api.set("chat/getMyChats", Reply(body=chats))
    msg = copy.deepcopy(load("messages_page.json")["json"]["messages"][0])
    msg.update(id="k-1", chatId="chat-new", createdAt="2026-12-02T09:20:00.000Z")
    old = copy.deepcopy(msg)
    old.update(id="k-0", createdAt="2026-11-20T09:20:00.000Z")
    api.set(
        "message/getMessages",
        Reply(body={"json": {"messages": [msg, old], "hasMore": False}}),
    )
    freezer.tick(timedelta(minutes=5))
    await loaded.async_cycle()
    await settle(hass)
    assert [e.data["message_id"] for e in events] == ["k-1"]
    assert hass.states.get("sensor.klassenfahrt_unread") is not None


async def test_vanished_chat_unavailable(
    hass: HomeAssistant, loaded: Any, api: FakeApi, freezer: Any
) -> None:
    chats = load("chats.json")
    chats["json"]["chats"] = chats["json"]["chats"][:1]
    api.set("chat/getMyChats", Reply(body=chats))
    freezer.tick(timedelta(minutes=5))
    await loaded.async_cycle()
    assert hass.states.get("sensor.lehrkraft_b_unread").state == "unavailable"


async def test_child_and_calendar_entities(
    hass: HomeAssistant, loaded: Any, api: FakeApi
) -> None:
    # Wednesday 10:00 Berlin; dayOfWeek 3 = Wednesday (Mon=1).
    assert hass.states.get("sensor.max_muster_class").state == "5b"
    assert hass.states.get("sensor.max_muster_class").attributes["ogs"] is True
    today = hass.states.get("sensor.max_muster_lessons_today")
    assert today.state == "3"
    assert today.attributes["lessons"][0]["subject"] == "Mathe"
    assert today.attributes["lessons"][0]["subject_short"] == "M"
    assert (
        hass.states.get("sensor.max_muster_school_start_today").state
        == "2026-12-02T07:00:00+00:00"
    )
    assert (
        hass.states.get("sensor.max_muster_school_end_today").state
        == "2026-12-02T12:15:00+00:00"
    )
    nxt = hass.states.get("sensor.max_muster_next_lesson")
    assert nxt.state == "Sport"
    assert nxt.attributes["room"] == "Halle"
    tomorrow = hass.states.get("sensor.max_muster_lessons_next_school_day")
    assert tomorrow.state == "1"
    assert tomorrow.attributes["date"] == "2026-12-03"
    holiday = hass.states.get("sensor.schoolboost_account_next_holidays")
    assert holiday.state == "2026-12-22T23:00:00+00:00"
    assert holiday.attributes["name"] == "Weihnachtsferien"
    assert hass.states.get("sensor.schoolboost_account_day_type").state == "school_day"
    assert hass.states.get("sensor.schoolboost_account_poll_interval").state == "10"
    cal = hass.states.get("calendar.schoolboost_account_events")
    assert cal.attributes["message"] == "Elternabend"
    assert loaded.store.state.free_days_supported is False
    body = next(c[1] for c in api.calls if c[0] == "holidays/listSchoolFreeDays")
    payload = body["json"]
    assert payload["from"] == "2026-12-02"
    assert payload["to"] == "2027-12-03"


async def test_sick_leaves_hourly_in_school_morning(
    hass: HomeAssistant, loaded: Any, api: FakeApi, freezer: Any
) -> None:
    assert hass.states.get("sensor.schoolboost_account_sick_leaves").state == "0"
    first = api.count("sickLeaves/list")
    freezer.tick(timedelta(minutes=10))
    await loaded.async_cycle()
    assert api.count("sickLeaves/list") == first
    freezer.tick(timedelta(minutes=55))
    await loaded.async_cycle()
    assert api.count("sickLeaves/list") == first + 1


async def test_sick_leave_attributes_carry_only_child_and_dates(
    hass: HomeAssistant, loaded: Any, api: FakeApi, freezer: Any
) -> None:
    record = {
        "id": "sl-1",
        "student": {"id": "child-1", "fullName": "Kind Eins"},
        "startDate": "2026-12-02",
        "endDate": "2026-12-03T23:30:00.000Z",
        "reason": "Fieber",
        "note": "Arzttermin am Nachmittag",
        "contactPhone": "0123 456789",
    }
    api.set(
        "sickLeaves/list",
        Reply(body={"json": {"data": [record], "pageInfo": {"hasNextPage": False}}}),
    )
    freezer.tick(timedelta(hours=1))
    await loaded.async_cycle()
    state = hass.states.get("sensor.schoolboost_account_sick_leaves")
    assert state.state == "1"
    # endDate is late evening UTC -> the next calendar day in Berlin.
    assert state.attributes["items"] == [
        {"child_id": "child-1", "start": "2026-12-02", "end": "2026-12-04"}
    ]
    for secret in ("Fieber", "Arzttermin", "0123", "Kind Eins", "sl-1"):
        assert secret not in repr(state.attributes)


def test_sick_leave_summary_without_known_child() -> None:
    from custom_components.schoolboost.models import sick_leave_summary

    summary = sick_leave_summary({"from": 1765000000000, "x": "other"}, ["child-1"])
    assert summary["child_id"] is None
    assert summary["start"] is not None
    assert summary["end"] is None
