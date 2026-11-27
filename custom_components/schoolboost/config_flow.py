"""Config, reauth and options flow."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

try:
    import probatio as vol
except ImportError:  # pragma: no cover - Home Assistant before 2026.10
    import voluptuous as vol  # type: ignore[no-redef]
from aiohttp import CookieJar
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.selector import (
    BooleanSelector,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
    TimeSelector,
)

from .api import (
    SchoolboostClient,
    SchoolboostConnectionError,
    SchoolboostError,
    SchoolboostHttpError,
    SchoolboostTwoFactorRequiredError,
)
from .const import (
    CONF_COOKIES,
    CONF_SCHOOL_ID,
    CONF_USER_ID,
    DEFAULT_OPTIONS,
    DOMAIN,
    MIN_INTERVAL_MINUTES,
    OPT_DAILY_TIME,
    OPT_DEBUG_SLOW,
    OPT_DEFAULT_EVE,
    OPT_DEFAULT_FREE,
    OPT_DEFAULT_SCHOOL,
    OPT_MAX_TEXT_LENGTH,
    OPT_WINDOWS_EVE,
    OPT_WINDOWS_FREE,
    OPT_WINDOWS_SCHOOL,
    OPT_WS_ENABLED,
    OPT_WS_MAX_INTERVAL,
)
from .scheduler import WindowParseError, parse_windows

_LOGGER = logging.getLogger(__name__)


class FlowError(Exception):
    """Carries a translation key for the form."""

    def __init__(self, key: str) -> None:
        """Remember the error key."""
        super().__init__(key)
        self.key = key


def _login_error_key(err: SchoolboostHttpError) -> str:
    if err.is_protocol_outdated:
        return "protocol_outdated"
    if 400 <= err.status < 500:  # noqa: PLR2004
        return "invalid_auth"
    return "cannot_connect"


async def async_validate_login(
    hass: HomeAssistant, email: str, password: str
) -> tuple[dict[str, Any], dict[str, str]]:
    """Login -> get-session -> role -> getChildren. Returns session + cookies."""
    # Short-lived; HA forbids close() on its sessions -> detach() when done.
    session = async_create_clientsession(
        hass, auto_cleanup=False, cookie_jar=CookieJar()
    )
    client = SchoolboostClient(session)
    try:
        try:
            await client.login(email, password)
        except SchoolboostHttpError as err:
            raise FlowError(_login_error_key(err)) from err
        auth = await client.get_session()
        if auth is None:
            raise FlowError("invalid_auth")
        user = auth.get("user") or {}
        if user.get("role") != "parent":
            raise FlowError("not_a_parent")
        school_id = (auth.get("session") or {}).get("activeSchoolId")
        if not school_id:
            raise FlowError("not_a_parent")
        await client.rpc("parents/getChildren", {"schoolId": school_id})
        return auth, client.export_cookies()
    except SchoolboostTwoFactorRequiredError as err:
        raise FlowError("two_factor_unsupported") from err
    except SchoolboostConnectionError as err:
        raise FlowError("cannot_connect") from err
    except SchoolboostHttpError as err:
        raise FlowError(
            "protocol_outdated" if err.is_protocol_outdated else "unknown"
        ) from err
    except SchoolboostError as err:
        raise FlowError("unknown") from err
    finally:
        session.detach()


class SchoolboostConfigFlow(ConfigFlow, domain=DOMAIN):
    """Set up a parent account."""

    VERSION = 1

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> SchoolboostOptionsFlow:
        """Options."""
        return SchoolboostOptionsFlow()

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """E-mail and password."""
        errors: dict[str, str] = {}
        if user_input is not None:
            email = user_input[CONF_EMAIL].strip()
            try:
                auth, cookies = await async_validate_login(
                    self.hass, email, user_input[CONF_PASSWORD]
                )
            except FlowError as err:
                errors["base"] = err.key
            else:
                user = auth["user"]
                await self.async_set_unique_id(str(user["id"]))
                self._abort_if_unique_id_configured()
                return self.async_create_entry(
                    title=f"schoolboost ({user.get('name') or email})",
                    data={
                        CONF_EMAIL: email,
                        CONF_PASSWORD: user_input[CONF_PASSWORD],
                        CONF_USER_ID: str(user["id"]),
                        CONF_SCHOOL_ID: auth["session"]["activeSchoolId"],
                        CONF_COOKIES: cookies,
                    },
                    options=dict(DEFAULT_OPTIONS),
                )
        schema = vol.Schema(
            {
                vol.Required(
                    CONF_EMAIL, default=(user_input or {}).get(CONF_EMAIL, "")
                ): TextSelector(TextSelectorConfig(type=TextSelectorType.EMAIL)),
                vol.Required(CONF_PASSWORD): TextSelector(
                    TextSelectorConfig(type=TextSelectorType.PASSWORD)
                ),
            }
        )
        return self.async_show_form(step_id="user", data_schema=schema, errors=errors)

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Session lost."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Re-enter the password."""
        entry = self._get_reauth_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                auth, cookies = await async_validate_login(
                    self.hass, entry.data[CONF_EMAIL], user_input[CONF_PASSWORD]
                )
            except FlowError as err:
                errors["base"] = err.key
            else:
                if str(auth["user"]["id"]) != entry.unique_id:
                    return self.async_abort(reason="wrong_account")
                return self.async_update_reload_and_abort(
                    entry,
                    data_updates={
                        CONF_PASSWORD: user_input[CONF_PASSWORD],
                        CONF_SCHOOL_ID: auth["session"]["activeSchoolId"],
                        CONF_COOKIES: cookies,
                    },
                )
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_PASSWORD): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.PASSWORD)
                    )
                }
            ),
            description_placeholders={"email": entry.data[CONF_EMAIL]},
            errors=errors,
        )


def _minutes(
    minimum: int = MIN_INTERVAL_MINUTES, maximum: int = 1440
) -> NumberSelector:
    return NumberSelector(
        NumberSelectorConfig(
            min=minimum,
            max=maximum,
            step=1,
            mode=NumberSelectorMode.BOX,
            unit_of_measurement="min",
        )
    )


class SchoolboostOptionsFlow(OptionsFlow):
    """Poll windows, daily time, WebSocket, text length."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """One form."""
        errors: dict[str, str] = {}
        placeholders = {"detail": ""}
        current = {**DEFAULT_OPTIONS, **self.config_entry.options}
        if user_input is not None:
            for key in (OPT_WINDOWS_SCHOOL, OPT_WINDOWS_EVE, OPT_WINDOWS_FREE):
                try:
                    parse_windows(user_input[key])
                except WindowParseError as err:
                    errors[key] = f"window_{err.reason}"
                    placeholders["detail"] = err.detail
            if not errors:
                data = {**current, **user_input}
                for key in (
                    OPT_DEFAULT_SCHOOL,
                    OPT_DEFAULT_EVE,
                    OPT_DEFAULT_FREE,
                    OPT_WS_MAX_INTERVAL,
                    OPT_MAX_TEXT_LENGTH,
                ):
                    data[key] = int(data[key])
                return self.async_create_entry(data=data)
            current = {**current, **user_input}
        text = TextSelector(TextSelectorConfig(multiline=False))
        schema = vol.Schema(
            {
                vol.Required(
                    OPT_WINDOWS_SCHOOL, default=current[OPT_WINDOWS_SCHOOL]
                ): text,
                vol.Required(
                    OPT_DEFAULT_SCHOOL, default=current[OPT_DEFAULT_SCHOOL]
                ): _minutes(),
                vol.Required(OPT_WINDOWS_EVE, default=current[OPT_WINDOWS_EVE]): text,
                vol.Required(
                    OPT_DEFAULT_EVE, default=current[OPT_DEFAULT_EVE]
                ): _minutes(),
                vol.Required(OPT_WINDOWS_FREE, default=current[OPT_WINDOWS_FREE]): text,
                vol.Required(
                    OPT_DEFAULT_FREE, default=current[OPT_DEFAULT_FREE]
                ): _minutes(),
                vol.Required(
                    OPT_DAILY_TIME, default=current[OPT_DAILY_TIME]
                ): TimeSelector(),
                vol.Required(
                    OPT_WS_ENABLED, default=current[OPT_WS_ENABLED]
                ): BooleanSelector(),
                vol.Required(
                    OPT_WS_MAX_INTERVAL, default=current[OPT_WS_MAX_INTERVAL]
                ): _minutes(),
                vol.Required(
                    OPT_MAX_TEXT_LENGTH, default=current[OPT_MAX_TEXT_LENGTH]
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=20, max=255, step=1, mode=NumberSelectorMode.BOX
                    )
                ),
                vol.Required(
                    OPT_DEBUG_SLOW, default=current[OPT_DEBUG_SLOW]
                ): BooleanSelector(),
            }
        )
        return self.async_show_form(
            step_id="init",
            data_schema=schema,
            errors=errors,
            description_placeholders=placeholders,
        )
