"""Config, reauth and options flow."""

from typing import Any

import pytest
from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.schoolboost.const import CONF_COOKIES, CONF_SCHOOL_ID, DOMAIN

from .conftest import SCHOOL_ID, FakeApi, Reply, load

USER = {"email": " parent@example.invalid ", "password": "pw"}


@pytest.fixture(autouse=True)
def no_setup() -> Any:
    from unittest.mock import patch

    with patch("custom_components.schoolboost.async_setup_entry", return_value=True):
        yield


async def _start(hass: HomeAssistant) -> dict[str, Any]:
    return await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )


async def test_success(hass: HomeAssistant, sessions: list[Any], api: FakeApi) -> None:
    flow = await _start(hass)
    result = await hass.config_entries.flow.async_configure(flow["flow_id"], USER)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "schoolboost (Erika Muster)"
    assert result["result"].unique_id == "user-parent-1"
    data = result["data"]
    assert data["email"] == "parent@example.invalid"
    assert data[CONF_SCHOOL_ID] == SCHOOL_ID
    assert data[CONF_COOKIES] == {"better-auth.session_token": "sess-new"}
    assert api.labels() == [
        "auth/sign-in/email",
        "auth/get-session",
        "parents/getChildren",
    ]
    assert api.calls[0][1] == {"email": "parent@example.invalid", "password": "pw"}
    assert all(s.closed for s in sessions)


@pytest.mark.parametrize(
    ("label", "reply", "error"),
    [
        (
            "auth/sign-in/email",
            Reply(status=401, body={"code": "INVALID_EMAIL_OR_PASSWORD"}),
            "invalid_auth",
        ),
        (
            "auth/sign-in/email",
            Reply(body={"twoFactorRedirect": True}),
            "two_factor_unsupported",
        ),
        ("auth/sign-in/email", Reply(exc=TimeoutError()), "cannot_connect"),
        ("auth/sign-in/email", Reply(status=500), "cannot_connect"),
        ("auth/get-session", Reply(body=None), "invalid_auth"),
        (
            "parents/getChildren",
            Reply(
                status=412,
                body={
                    "json": {
                        "code": "PRECONDITION_FAILED",
                        "data": {"upgradeRequired": True},
                    }
                },
            ),
            "protocol_outdated",
        ),
        ("parents/getChildren", Reply(status=500), "unknown"),
    ],
)
async def test_errors(
    hass: HomeAssistant,
    sessions: Any,
    api: FakeApi,
    label: str,
    reply: Reply,
    error: str,
) -> None:
    api.set(label, reply)
    flow = await _start(hass)
    result = await hass.config_entries.flow.async_configure(flow["flow_id"], USER)
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": error}


async def test_not_a_parent(hass: HomeAssistant, sessions: Any, api: FakeApi) -> None:
    session = load("session.json")
    session["user"]["role"] = "teacher"
    api.set("auth/get-session", Reply(body=session))
    flow = await _start(hass)
    result = await hass.config_entries.flow.async_configure(flow["flow_id"], USER)
    assert result["errors"] == {"base": "not_a_parent"}
    assert "parents/getChildren" not in api.labels()


async def test_already_configured(
    hass: HomeAssistant, sessions: Any, entry: MockConfigEntry
) -> None:
    flow = await _start(hass)
    result = await hass.config_entries.flow.async_configure(flow["flow_id"], USER)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_reauth(
    hass: HomeAssistant, sessions: Any, api: FakeApi, entry: MockConfigEntry
) -> None:
    flow = await entry.start_reauth_flow(hass)
    assert flow["step_id"] == "reauth_confirm"
    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"], {"password": "new"}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert entry.data["password"] == "new"
    assert entry.data[CONF_COOKIES] == {"better-auth.session_token": "sess-new"}
    assert api.calls[0][1]["email"] == "parent@example.invalid"


async def test_reauth_wrong_account(
    hass: HomeAssistant, sessions: Any, api: FakeApi, entry: MockConfigEntry
) -> None:
    session = load("session.json")
    session["user"]["id"] = "someone-else"
    api.set("auth/get-session", Reply(body=session))
    flow = await entry.start_reauth_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"], {"password": "x"}
    )
    assert result["reason"] == "wrong_account"


async def test_options(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    flow = await hass.config_entries.options.async_init(entry.entry_id)
    base = {k: v for k, v in entry.options.items()}
    bad = base | {"windows_school_day": "06:00-08:00=1"}
    result = await hass.config_entries.options.async_configure(flow["flow_id"], bad)
    assert result["errors"] == {"windows_school_day": "window_interval_too_small"}
    assert result["description_placeholders"]["detail"] == "06:00-08:00=1"
    good = base | {"windows_school_day": "07:00-08:00=3", "default_school_day": 45.0}
    result = await hass.config_entries.options.async_configure(flow["flow_id"], good)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options["windows_school_day"] == "07:00-08:00=3"
    assert entry.options["default_school_day"] == 45
