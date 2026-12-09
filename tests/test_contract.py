"""The contract table matches what the parsers really read.

All fixture responses are wrapped in access-tracking proxies, a full
setup plus a sync with a new message runs, and every field a parser
touched is compared with `contract.CONTRACT`. On a mismatch the test
prints the table to paste into contract.py.
"""

from __future__ import annotations

import pprint
from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.schoolboost import contract
from custom_components.schoolboost.contract import (
    ANY,
    CONTRACT,
    ITEM,
    OPTIONAL,
    check,
    join_path,
    kind_of,
    shape_paths,
)

from .conftest import FakeApi, Reply, load, settle, setup

_RANK = {OPTIONAL: 0, ANY: 1}


class Recorder:
    def __init__(self) -> None:
        self.seen: dict[str, dict[str, str]] = {}

    def note(self, procedure: str, path: str, kind: str) -> None:
        fields = self.seen.setdefault(procedure, {})
        old = fields.get(path)
        if old is None or _RANK.get(old, 2) < _RANK.get(kind, 2):
            fields[path] = kind


def track(value: Any, rec: Recorder, procedure: str, path: str = "") -> Any:
    if isinstance(value, dict):
        return TrackedDict(value, rec, procedure, path)
    if isinstance(value, list):
        return TrackedList(value, rec, procedure, path)
    return value


class TrackedDict(dict):  # type: ignore[type-arg]
    """Holds raw values; records every key a parser asks for."""

    def __init__(
        self, raw: Any = (), rec: Recorder | None = None, proc: str = "", path: str = ""
    ) -> None:
        super().__init__(raw)
        self._rec, self._proc, self._path = rec or Recorder(), proc, path

    def _child(self, key: str) -> Any:
        path = join_path(self._path, key)
        if not dict.__contains__(self, key):
            self._rec.note(self._proc, path, OPTIONAL)
            return None
        value = dict.__getitem__(self, key)
        self._rec.note(self._proc, path, kind_of(value))
        return track(value, self._rec, self._proc, path)

    def get(self, key: str, default: Any = None) -> Any:  # type: ignore[override]
        value = self._child(key)
        return default if value is None and not dict.__contains__(self, key) else value

    def __getitem__(self, key: str) -> Any:
        if not dict.__contains__(self, key):
            self._rec.note(self._proc, join_path(self._path, key), OPTIONAL)
            raise KeyError(key)
        return self._child(key)

    def __contains__(self, key: object) -> bool:
        if isinstance(key, str):
            self._child(key)
        return dict.__contains__(self, key)


class TrackedList(list):  # type: ignore[type-arg]
    def __init__(
        self, raw: Any = (), rec: Recorder | None = None, proc: str = "", path: str = ""
    ) -> None:
        super().__init__(raw)
        self._rec, self._proc, self._path = rec or Recorder(), proc, path

    def __iter__(self) -> Any:
        path = self._path + ITEM
        for item in list.__iter__(self):
            if not isinstance(item, (dict, list)):
                self._rec.note(self._proc, path, kind_of(item))
            yield track(item, self._rec, self._proc, path)

    def __getitem__(self, index: Any) -> Any:
        item = list.__getitem__(self, index)
        return (
            item
            if isinstance(index, slice)
            else track(item, self._rec, self._proc, self._path + ITEM)
        )


FREE_DAYS = [
    {"name": "Beweglicher Ferientag", "start": "2026-12-11", "end": "2026-12-11"}
]


def _tracked_api(api: FakeApi, rec: Recorder) -> None:
    api.set(
        "holidays/listSchoolFreeDays",
        Reply(body={"json": {"schoolFreeDays": FREE_DAYS}}),
    )
    for label, reply in list(api.defaults.items()):
        body = reply.body
        if isinstance(body, dict) and "json" in body:
            reply.body = {"json": track(body["json"], rec, label)}


async def _exercise(
    hass: HomeAssistant, api: FakeApi, entry: MockConfigEntry, rec: Recorder
) -> None:
    _tracked_api(api, rec)
    manager = await setup(hass, entry)
    assert not manager.paused
    # A newer message in the first chat -> getMessages is parsed as well.
    chats = load("chats.json")
    chats["json"]["chats"][0]["lastMessageAt"] = "2026-12-02T09:30:00.000Z"
    api.set(
        "chat/getMyChats",
        Reply(body={"json": track(chats["json"], rec, "chat/getMyChats")}),
    )
    await manager.async_cycle(daily=True, force_feed=True)
    await settle(hass)
    assert not manager.paused


def _contract_text(seen: dict[str, dict[str, str]]) -> str:
    table = {
        proc: dict(sorted(fields.items())) for proc, fields in sorted(seen.items())
    }
    return pprint.pformat(table, width=88, sort_dicts=False)


@pytest.mark.usefixtures("berlin", "sessions")
async def test_contract_matches_parsers(
    hass: HomeAssistant, api: FakeApi, entry: MockConfigEntry, freezer: Any
) -> None:
    freezer.move_to("2026-12-02T09:00:00+00:00")
    rec = Recorder()
    await _exercise(hass, api, entry, rec)
    assert rec.seen == CONTRACT, (
        "contract.CONTRACT is out of date - paste:\n" + _contract_text(rec.seen)
    )


def test_fixtures_pass_the_contract() -> None:
    from .conftest import DEFAULT_ROUTES

    for label, name in DEFAULT_ROUTES.items():
        if name and label in CONTRACT:
            report = check(label, load(name)["json"])
            assert report.ok, (label, report.problems())
            assert report.checked


def test_missing_field_is_reported() -> None:
    body = load("timetable.json")["json"]
    for entry in body["entries"]:
        entry["weekday"] = entry.pop("dayOfWeek")
    report = check("parents/getChildTimetable", body)
    assert report.missing == ["entries[].dayOfWeek"]
    assert "entries[].dayOfWeek fehlt" in report.problems()


def test_changed_type_and_meaning_are_reported() -> None:
    body = load("timetable.json")["json"]
    for entry in body["entries"]:
        entry["period"]["startTime"] = 480  # minutes instead of "08:00"
        entry["dayOfWeek"] = entry["dayOfWeek"] + 10
    report = check("parents/getChildTimetable", body)
    assert report.wrong_type == ["entries[].period.startTime"]
    assert report.implausible == ["entries[].dayOfWeek"]


def test_nulls_and_empty_lists_pass() -> None:
    body = load("chats.json")["json"]
    for chat in body["chats"]:
        chat["lastMessageAt"] = None
        chat["messages"] = []
    report = check("chat/getMyChats", body)
    assert report.ok
    assert "chats[].messages[].createdAt" in report.unchecked


def test_single_item_without_a_field_is_no_change() -> None:
    page = load("messages_page.json")["json"]
    page["messages"] = page["messages"][:1]
    del page["messages"][0]["sender"]
    assert check("message/getMessages", page).ok


def test_shape_paths_hide_keys_that_are_data() -> None:
    body = {
        "events": [{"id": "x", "visibleToLabels": {"Max Muster": 1, "a-b-c": 2}}],
        "Erika": {"x": 1},
    }
    paths = shape_paths(body)
    assert "events[].visibleToLabels.*" in paths
    assert "*.x" in paths
    assert not any("Max" in p or "Erika" in p for p in paths)


def test_contract_kinds_are_known() -> None:
    kinds = {"str", "number", "bool", "dict", "list", ANY, OPTIONAL}
    for fields in contract.CONTRACT.values():
        assert set(fields.values()) <= kinds
