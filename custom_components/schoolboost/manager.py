"""Orchestration: session, scheduling, pause/repair and the WebSocket."""

from __future__ import annotations

import asyncio
import logging
import random
from datetime import datetime, time, timedelta
from typing import Any

import aiohttp
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import CALLBACK_TYPE, CoreState, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import (
    async_call_later,
    async_track_point_in_time,
    async_track_time_change,
)
from homeassistant.util import dt as dt_util

from .api import (
    RequestBudget,
    SchoolboostBudgetExceededError,
    SchoolboostClient,
    SchoolboostConnectionError,
    SchoolboostContractError,
    SchoolboostError,
    SchoolboostHttpError,
    SchoolboostTwoFactorRequiredError,
)
from .const import (
    API_CHANGES_KEEP,
    CONF_COOKIES,
    CONF_SCHOOL_ID,
    DAILY_JITTER,
    DAY_SCHOOL,
    DEFAULT_OPTIONS,
    DOMAIN,
    EVENT_NEW_MESSAGE,
    EVENT_NEW_NOTIFICATION,
    EVENT_PAUSED,
    EVENT_RESUMED,
    ISSUE_API_ERROR,
    ISSUE_AUTH_FAILED,
    ISSUE_BUDGET,
    ISSUE_DATA_CHANGED,
    ISSUE_RATE_LIMITED,
    ISSUE_RPC_PROTOCOL,
    ISSUE_SESSION_REVOKED,
    ISSUE_UNREACHABLE,
    ISSUE_WS_ERROR,
    ISSUE_WS_PROTOCOL,
    LOGIN_MIN_SPACING,
    MIN_POLL_SPACING,
    NETWORK_BACKOFF_MAX,
    NETWORK_FAILURES_BEFORE_PAUSE,
    OPT_DAILY_TIME,
    OPT_MAX_TEXT_LENGTH,
    OPT_WS_ENABLED,
    PROBE_REUSE,
    SCOPE_ALL,
    SICK_LEAVE_HOURS,
    SICK_LEAVE_POLL,
    WS_DEBOUNCE_SECONDS,
    WS_PROTOCOL_VERSION,
)
from .contract import Report, shape_paths
from .coordinator import DailyCoordinator, DailyData, MessagesCoordinator, NewItems
from .probe import ProbeResult, async_probe, effective_rpc_version
from .scheduler import Scheduler, SchoolCalendar
from .storage import PauseInfo, StateStore
from .websocket import RealtimeFatalError, SchoolboostRealtime

_LOGGER = logging.getLogger(__name__)

ALL_ISSUES = (
    ISSUE_RPC_PROTOCOL,
    ISSUE_WS_PROTOCOL,
    ISSUE_AUTH_FAILED,
    ISSUE_RATE_LIMITED,
    ISSUE_SESSION_REVOKED,
    ISSUE_BUDGET,
    ISSUE_API_ERROR,
    ISSUE_DATA_CHANGED,
    ISSUE_UNREACHABLE,
    ISSUE_WS_ERROR,
)


class LoginThrottledError(SchoolboostError):
    """An automatic login was due but the 6 h gate forbids it."""


def issue_id(kind: str, entry_id: str) -> str:
    """Issue id per kind and entry."""
    return f"{kind}_{entry_id}"


def merged_options(entry: ConfigEntry) -> dict[str, Any]:
    """Options with defaults filled in."""
    return {**DEFAULT_OPTIONS, **entry.options}


class SchoolboostManager:
    """Owns everything that happens at runtime for one config entry."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        session: aiohttp.ClientSession,
        store: StateStore,
        *,
        rng: random.Random | None = None,
    ) -> None:
        """Wire client, coordinators, scheduler and WebSocket."""
        self.hass = hass
        self.entry = entry
        self.session = session
        self.store = store
        self.school_id: str = entry.data[CONF_SCHOOL_ID]
        self._rng = rng or random.Random()  # noqa: S311 - jitter only
        self.budget = RequestBudget()
        # Before the platforms are set up: the counter sensors must never
        # show 0 for a moment (would start a new statistics cycle).
        self.budget.load(store.state.budget)
        self.client = SchoolboostClient(
            session,
            budget=self.budget,
            on_request=self._on_request,
            on_response=self._on_response,
        )
        self.client.protocol_version = effective_rpc_version(store.state.rpc_version)
        # Set while a version probe runs; collects the contract reports.
        self.probe_sink: ProbeResult | None = None
        self.last_probe: ProbeResult | None = None
        self.messages = MessagesCoordinator(
            hass, entry, self.client, store, self.school_id
        )
        self.daily = DailyCoordinator(hass, entry, self.client, store, self.school_id)
        self.options = merged_options(entry)
        self.scheduler = Scheduler(self.options, rng=self._rng)
        self.realtime = SchoolboostRealtime(
            session,
            self._ws_token,
            self._on_ws_trigger,
            self._on_ws_fatal,
            self._notify,
        )
        self.signal = f"{DOMAIN}_{entry.entry_id}_status"
        self.next_update: datetime | None = None
        self.next_daily: datetime | None = None
        self.current_interval: int | None = None
        self.last_poll: datetime | None = None
        self.network_failures = 0
        self.session_checked = False
        self.session_expires_at: datetime | None = None
        self.sick_leaves: list[dict[str, Any]] | None = None
        self._sick_fetched_at: datetime | None = None
        self._cycle_lock = asyncio.Lock()
        self._poll_unsub: CALLBACK_TYPE | None = None
        self._daily_unsub: CALLBACK_TYPE | None = None
        self._change_unsub: CALLBACK_TYPE | None = None
        self._trigger_unsub: CALLBACK_TYPE | None = None
        self._tick_unsub: CALLBACK_TYPE | None = None
        self._pending_force_feed = False
        self._stopped = False

    # --- properties ------------------------------------------------------

    @property
    def pause(self) -> PauseInfo | None:
        """Current pause, if any."""
        return self.store.state.pause

    @property
    def paused(self) -> bool:
        """The integration is paused."""
        return self.store.state.pause is not None

    @property
    def max_text_length(self) -> int:
        """Max sensor state length."""
        return min(255, int(self.options[OPT_MAX_TEXT_LENGTH]))

    # --- lifecycle -------------------------------------------------------

    async def async_start(self) -> None:
        """Restore state and start syncing in the background."""
        state = self.store.state
        if CONF_COOKIES in self.entry.data:
            # Hand-off from the config/reauth flow: fresh session cookies.
            state.cookies = dict(self.entry.data[CONF_COOKIES])
            state.last_login = dt_util.utcnow().isoformat()
            data = {k: v for k, v in self.entry.data.items() if k != CONF_COOKIES}
            self.hass.config_entries.async_update_entry(self.entry, data=data)
            await self.store.async_save()
        self.client.import_cookies(state.cookies)
        if state.pause is not None and self.hass.state is CoreState.running:
            # A reload (not a restart) lifts the pause.
            _LOGGER.info("Reload lifts the pause (%s)", state.pause.kind)
            await self._async_clear_pause(fire=True)
        self._tick_unsub = async_track_time_change(self.hass, self._on_tick, second=0)
        if self.paused:
            self._create_issue(self.store.state.pause)  # type: ignore[arg-type]
            self._notify()
            return
        cached = self.daily.restore(self._last_daily_slot())
        if cached is not None:
            _LOGGER.debug("Using cached daily data from %s", cached.fetched_at)
            self._apply_daily(cached)
            self._schedule_daily()
        self.entry.async_create_background_task(
            self.hass,
            self.async_cycle(daily=cached is None),
            f"{DOMAIN} initial sync",
        )

    async def async_stop(self) -> None:
        """Cancel timers, close WS, save state (HA detaches the HTTP session)."""
        self._stopped = True
        self._cancel_timers()
        if self._tick_unsub:
            self._tick_unsub()
            self._tick_unsub = None
        await self.realtime.stop()
        self._persist_cookies()
        await self.store.async_save()

    def _cancel_timers(self) -> None:
        for name in ("_poll_unsub", "_daily_unsub", "_change_unsub", "_trigger_unsub"):
            unsub = getattr(self, name)
            if unsub is not None:
                unsub()
                setattr(self, name, None)
        self.next_update = None

    async def async_options_updated(self) -> None:
        """Re-plan without restart."""
        self.options = merged_options(self.entry)
        calendar = self.scheduler.calendar
        self.scheduler = Scheduler(self.options, calendar, rng=self._rng)
        if self.paused or self._stopped:
            self._notify()
            return
        await self.realtime.stop()
        self._schedule_next()
        self._schedule_daily()
        self._update_ws()

    # --- sync cycle ------------------------------------------------------

    async def async_cycle(
        self, *, daily: bool = False, force_feed: bool = False
    ) -> None:
        """One sync. Never raises; errors pause or back off."""
        async with self._cycle_lock:
            if self.paused or self._stopped:
                return
            self._cancel_poll()
            try:
                if not self.session_checked:
                    await self._async_ensure_session()
                if daily or self.daily.data.fetched_at is None:
                    await self._async_daily()
                self.last_poll = dt_util.utcnow()
                data, new = await self.messages.async_fetch(force_feed=force_feed)
                if self._sick_due():
                    self.sick_leaves = await self.messages.async_fetch_sick_leaves()
                    self._sick_fetched_at = dt_util.utcnow()
                self.messages.async_set_updated_data(data)
                self._fire_events(new)
                self.network_failures = 0
            except SchoolboostConnectionError as err:
                self.network_failures += 1
                _LOGGER.warning(
                    "schoolboost unreachable (%s), attempt %s",
                    err,
                    self.network_failures,
                )
                if self.network_failures >= NETWORK_FAILURES_BEFORE_PAUSE:
                    await self.async_pause(ISSUE_UNREACHABLE, message=str(err))
                    return
            except SchoolboostError as err:
                await self.async_pause_for(err)
                return
            finally:
                self._persist_cookies()
            self._schedule_next()
            self._update_ws()

    def _apply_daily(self, data: DailyData) -> None:
        self.scheduler.calendar = SchoolCalendar(data.off_ranges)
        self.daily.async_set_updated_data(data)

    async def _async_daily(self) -> None:
        data = await self.daily.async_fetch()
        self._apply_daily(data)
        if not self._sick_window(dt_util.now()):
            self.sick_leaves = await self.messages.async_fetch_sick_leaves()
            self._sick_fetched_at = dt_util.utcnow()
        self._schedule_daily()

    def _sick_window(self, now: datetime) -> bool:
        local = dt_util.as_local(now)
        start, end = SICK_LEAVE_HOURS
        return (
            self.scheduler.day_type(local) == DAY_SCHOOL and start <= local.hour < end
        )

    def _sick_due(self) -> bool:
        now = dt_util.utcnow()
        if self._sick_fetched_at is None:
            return True  # after a start that reused the daily cache
        if not self._sick_window(now):
            return False
        return now - self._sick_fetched_at >= SICK_LEAVE_POLL

    async def _async_ensure_session(self) -> None:
        session = await self.client.get_session() if self.store.state.cookies else None
        if session is None:
            await self._async_auto_login()
            session = await self.client.get_session()
            if session is None:
                raise LoginThrottledError("no session after login")
        info = session.get("session")
        expires = info.get("expiresAt") if isinstance(info, dict) else None
        self.session_expires_at = dt_util.parse_datetime(expires) if expires else None
        self.session_checked = True

    async def _async_auto_login(self) -> None:
        """One login if the stored session is gone - at most every 6 h."""
        state = self.store.state
        last = dt_util.parse_datetime(state.last_login) if state.last_login else None
        now = dt_util.utcnow()
        if last is not None and now - last < LOGIN_MIN_SPACING:
            raise LoginThrottledError("login attempted less than 6 h ago")
        state.last_login = now.isoformat()
        await self.store.async_save()
        _LOGGER.info("Stored schoolboost session invalid, signing in once")
        self.client.clear_cookies()
        try:
            await self.client.login(
                self.entry.data[CONF_EMAIL], self.entry.data[CONF_PASSWORD]
            )
        except SchoolboostHttpError as err:
            raise LoginThrottledError(f"login failed with HTTP {err.status}") from err

    def _persist_cookies(self) -> None:
        cookies = self.client.export_cookies()
        if cookies and cookies != self.store.state.cookies:
            self.store.state.cookies = cookies
            self.store.schedule_save()

    @callback
    def _on_request(self) -> None:
        self.store.state.budget = self.budget.to_dict()
        self.store.schedule_save()
        self._notify()

    @callback
    def _on_response(self, procedure: str, body: Any, report: Report) -> None:
        """Remember new (unused) fields; feed a running probe."""
        state = self.store.state
        paths = shape_paths(body)
        known = set(state.api_paths.get(procedure, []))
        added = sorted(paths - known)
        probe = self.probe_sink
        if added:
            if known:
                # Not used by us -> no pause, only a note (names only).
                _LOGGER.info("API %s has new fields: %s", procedure, added[:20])
                state.api_changes = [
                    *state.api_changes,
                    {
                        "at": dt_util.utcnow().isoformat(),
                        "version": self.client.protocol_version,
                        "procedure": procedure,
                        "added": added[:50],
                    },
                ][-API_CHANGES_KEEP:]
                if probe is not None:
                    probe.new_paths.setdefault(procedure, []).extend(added)
            state.api_paths[procedure] = sorted(known | paths)
            self.store.schedule_save()
        if probe is not None:
            probe.reports.append(report)

    def _fire_events(self, new: NewItems) -> None:
        entry_id = self.entry.entry_id
        for chat, msg in new.messages:
            self.hass.bus.async_fire(
                EVENT_NEW_MESSAGE,
                {
                    "entry_id": entry_id,
                    "chat_id": chat.id,
                    "chat_name": chat.name,
                    "chat_type": chat.type,
                    "message_id": msg.id,
                    "sender": msg.sender,
                    "text": msg.text,
                    "created_at": msg.created_at.isoformat()
                    if msg.created_at
                    else None,
                    "has_attachments": msg.has_attachments,
                    "attachment_count": msg.attachment_count,
                },
            )
        for note in new.notifications:
            self.hass.bus.async_fire(
                EVENT_NEW_NOTIFICATION,
                {
                    "entry_id": entry_id,
                    "notification_id": note.id,
                    "title": note.title,
                    "text": note.text,
                    "occurred_at": note.occurred_at.isoformat()
                    if note.occurred_at
                    else None,
                },
            )

    # --- scheduling ------------------------------------------------------

    def _cancel_poll(self) -> None:
        if self._poll_unsub is not None:
            self._poll_unsub()
            self._poll_unsub = None

    def _schedule_next(self) -> None:
        if self.paused or self._stopped:
            return
        self._cancel_poll()
        now = dt_util.utcnow()
        plan = self.scheduler.plan(now, self.last_poll)
        when = plan.when
        if self.network_failures:
            backoff = min(
                timedelta(minutes=plan.interval * 2**self.network_failures),
                NETWORK_BACKOFF_MAX,
            )
            when = max(when, now + backoff)
        self.current_interval = plan.interval
        self.next_update = when
        self._poll_unsub = async_track_point_in_time(
            self.hass, self._on_poll_timer, when
        )
        if self._change_unsub is not None:
            self._change_unsub()
        self._change_unsub = async_track_point_in_time(
            self.hass, self._on_change_timer, self.scheduler.next_change(now)
        )
        self._notify()

    def _daily_time(self) -> time:
        try:
            return time.fromisoformat(str(self.options[OPT_DAILY_TIME]))
        except ValueError:
            return time(5, 30)

    def _last_daily_slot(self) -> datetime:
        """Earliest time the most recent scheduled daily sync could have run."""
        at = self._daily_time()
        now = dt_util.now()
        slot = now.replace(hour=at.hour, minute=at.minute, second=0, microsecond=0)
        if slot - DAILY_JITTER > now:
            slot -= timedelta(days=1)
        return slot - DAILY_JITTER

    def _schedule_daily(self) -> None:
        if self._daily_unsub is not None:
            self._daily_unsub()
        at = self._daily_time()
        now = dt_util.now()
        target = now.replace(hour=at.hour, minute=at.minute, second=0, microsecond=0)
        if target <= now + DAILY_JITTER:
            target += timedelta(days=1)
        jitter = self._rng.uniform(-1, 1) * DAILY_JITTER.total_seconds()
        self.next_daily = target + timedelta(seconds=jitter)
        self._daily_unsub = async_track_point_in_time(
            self.hass, self._on_daily_timer, self.next_daily
        )

    @callback
    def _on_poll_timer(self, _now: datetime) -> None:
        self._poll_unsub = None
        self._spawn(daily=False)

    @callback
    def _on_daily_timer(self, _now: datetime) -> None:
        self._daily_unsub = None
        self._spawn(daily=True)

    @callback
    def _on_change_timer(self, now: datetime) -> None:
        self._change_unsub = None
        if self.paused or self._stopped:
            return
        self._update_ws()
        self._change_unsub = async_track_point_in_time(
            self.hass, self._on_change_timer, self.scheduler.next_change(now)
        )
        self._notify()

    @callback
    def _on_tick(self, _now: datetime) -> None:
        async_dispatcher_send(self.hass, f"{self.signal}_tick")

    def _spawn(self, *, daily: bool, force_feed: bool = False) -> None:
        self.entry.async_create_background_task(
            self.hass,
            self.async_cycle(daily=daily, force_feed=force_feed),
            f"{DOMAIN} sync",
        )

    async def async_refresh(self, scope: str) -> None:
        """Service call: refuse while paused or within 120 s of the last sync."""
        if self.paused:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="paused"
            )
        now = dt_util.utcnow()
        if self.last_poll is not None and now - self.last_poll < MIN_POLL_SPACING:
            wait = int((self.last_poll + MIN_POLL_SPACING - now).total_seconds()) + 1
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="too_soon",
                translation_placeholders={"seconds": str(wait)},
            )
        await self.async_cycle(daily=scope == SCOPE_ALL, force_feed=True)

    # --- WebSocket -------------------------------------------------------

    def _update_ws(self) -> None:
        want = (
            bool(self.options[OPT_WS_ENABLED])
            and not self.paused
            and not self._stopped
            and self.session_checked
            and self.scheduler.websocket_allowed(dt_util.utcnow())
        )
        if want and not self.realtime.running:
            self.realtime.start()
        elif not want and self.realtime.running:
            self.entry.async_create_background_task(
                self.hass, self.realtime.stop(), f"{DOMAIN} ws stop"
            )

    async def _ws_token(self) -> str:
        return await self.client.one_time_token()

    @callback
    def _on_ws_trigger(self, msg_type: str) -> None:
        if msg_type.startswith("NOTIFICATION"):
            self._pending_force_feed = True
        if self._trigger_unsub is not None:
            self._trigger_unsub()
        delay = WS_DEBOUNCE_SECONDS
        if self.last_poll is not None:
            earliest = self.last_poll + MIN_POLL_SPACING
            delay = max(delay, (earliest - dt_util.utcnow()).total_seconds())
        self._trigger_unsub = async_call_later(self.hass, delay, self._on_trigger_fire)

    @callback
    def _on_trigger_fire(self, _now: datetime) -> None:
        self._trigger_unsub = None
        force, self._pending_force_feed = self._pending_force_feed, False
        self._spawn(daily=False, force_feed=force)

    async def _on_ws_fatal(self, err: Exception) -> None:
        if isinstance(err, SchoolboostError):
            await self.async_pause_for(err)
            return
        if not isinstance(err, RealtimeFatalError):
            return
        kind = {
            "protocol": ISSUE_WS_PROTOCOL,
            "auth": ISSUE_AUTH_FAILED,
            "session": ISSUE_SESSION_REVOKED,
            "rate": ISSUE_RATE_LIMITED,
        }.get(err.kind, ISSUE_WS_ERROR)
        await self.async_pause(
            kind,
            procedure="websocket",
            code=err.code,
            placeholders={"old": WS_PROTOCOL_VERSION, "new": "?"},
        )

    # --- pause / repair --------------------------------------------------

    async def async_pause_for(self, err: SchoolboostError) -> None:
        """Map an error to a pause + repair issue."""
        if isinstance(err, SchoolboostBudgetExceededError):
            await self.async_pause(ISSUE_BUDGET, code=err.scope, retry_at=err.retry_at)
        elif isinstance(err, (LoginThrottledError, SchoolboostTwoFactorRequiredError)):
            await self.async_pause(
                ISSUE_AUTH_FAILED, procedure="auth/sign-in", message=str(err)
            )
        elif isinstance(err, SchoolboostContractError):
            await self.async_pause(
                ISSUE_DATA_CHANGED,
                procedure=err.report.procedure,
                code="contract",
                placeholders={
                    "fields": ", ".join(err.report.problems())[:300],
                },
            )
        elif isinstance(err, SchoolboostHttpError):
            retry_at = (
                dt_util.utcnow() + timedelta(seconds=err.retry_after)
                if err.retry_after is not None
                else None
            )
            if err.is_protocol_outdated:
                kind = ISSUE_RPC_PROTOCOL
            elif err.is_auth:
                kind = ISSUE_AUTH_FAILED
            elif err.status == 429:  # noqa: PLR2004
                kind = ISSUE_RATE_LIMITED
            else:
                kind = ISSUE_API_ERROR
            await self.async_pause(
                kind,
                http_status=err.status,
                procedure=err.procedure,
                code=err.code,
                message=err.message,
                retry_at=retry_at,
                placeholders={
                    "old": self.client.protocol_version,
                    "new": err.server_version or "?",
                    "zod": " (zodError)" if err.zod_error else "",
                },
            )
        else:
            await self.async_pause(ISSUE_API_ERROR, message=type(err).__name__)

    async def async_pause(  # noqa: PLR0913
        self,
        kind: str,
        *,
        http_status: int | None = None,
        procedure: str | None = None,
        code: str | None = None,
        message: str | None = None,
        retry_at: datetime | None = None,
        placeholders: dict[str, str] | None = None,
    ) -> None:
        """Stop all traffic and raise a repair issue."""
        values = {
            "status": str(http_status or "-"),
            "procedure": procedure or "-",
            "message": (message or code or "-").rstrip(". "),
            "retry_after": dt_util.as_local(retry_at).strftime("%d.%m.%Y %H:%M")
            if retry_at
            else "-",
            "old": self.client.protocol_version,
            "new": "?",
            "zod": "",
            "fields": "-",
            **(placeholders or {}),
        }
        pause = PauseInfo(
            kind=kind,
            since=dt_util.utcnow().isoformat(),
            http_status=http_status,
            procedure=procedure,
            code=code,
            message=message,
            retry_at=retry_at.isoformat() if retry_at else None,
            placeholders=values,
        )
        was_paused = self.paused
        self.store.state.pause = pause
        await self.store.async_save()
        if http_status is not None:
            _LOGGER.warning(
                "schoolboost paused: %s (HTTP %s on %s, %s)",
                kind,
                http_status,
                procedure,
                code,
            )
        else:
            _LOGGER.warning(
                "schoolboost paused: %s (%s, retry not before %s)",
                kind,
                code,
                pause.retry_at,
            )
        self._cancel_timers()
        self.session_checked = self.session_checked and kind not in (
            ISSUE_AUTH_FAILED,
            ISSUE_SESSION_REVOKED,
        )
        await self.realtime.stop()
        self._create_issue(pause)
        if not was_paused:
            self.hass.bus.async_fire(
                EVENT_PAUSED, {"entry_id": self.entry.entry_id, "reason": kind}
            )
        self._notify()

    def _create_issue(self, pause: PauseInfo) -> None:
        for kind in ALL_ISSUES:
            if kind != pause.kind:
                ir.async_delete_issue(
                    self.hass, DOMAIN, issue_id(kind, self.entry.entry_id)
                )
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            issue_id(pause.kind, self.entry.entry_id),
            is_fixable=True,
            is_persistent=False,
            severity=ir.IssueSeverity.ERROR,
            translation_key=pause.kind,
            translation_placeholders={"title": self.entry.title, **pause.placeholders},
            data={"entry_id": self.entry.entry_id, "kind": pause.kind},
        )

    async def _async_clear_pause(self, *, fire: bool) -> None:
        pause = self.store.state.pause
        self.store.state.pause = None
        self.network_failures = 0
        await self.store.async_save()
        for kind in ALL_ISSUES:
            ir.async_delete_issue(
                self.hass, DOMAIN, issue_id(kind, self.entry.entry_id)
            )
        if fire and pause is not None:
            self.hass.bus.async_fire(
                EVENT_RESUMED, {"entry_id": self.entry.entry_id, "reason": pause.kind}
            )
        self._notify()

    def retry_blocked_until(self) -> datetime | None:
        """Retry-After / budget window still running."""
        pause = self.pause
        if pause is None or pause.retry_at is None:
            return None
        retry_at = dt_util.parse_datetime(pause.retry_at)
        if retry_at is None or retry_at <= dt_util.utcnow():
            return None
        return retry_at

    async def async_try_resume(self) -> bool:
        """Repair 'retry': one test call; success lifts the pause."""
        if not self.paused:
            return True
        if self.retry_blocked_until() is not None:
            return False
        try:
            session = await self.client.get_session()
            if session is None:
                raise SchoolboostHttpError(
                    401, "auth/get-session", {"json": {"code": "UNAUTHORIZED"}}
                )
            await self.client.rpc(
                "chat/getTotalUnreadMessages", {"schoolId": self.school_id}
            )
        except SchoolboostConnectionError as err:
            await self.async_pause(ISSUE_UNREACHABLE, message=str(err))
            return False
        except SchoolboostError as err:
            await self.async_pause_for(err)
            return False
        finally:
            self._persist_cookies()
        self.session_checked = True
        await self._async_clear_pause(fire=True)
        self._spawn(daily=self.daily.data.fetched_at is None)
        self._schedule_daily()
        return True

    async def async_probe_version(self, version: str) -> ProbeResult:
        """Repair: check a new API version without applying anything."""
        result = await async_probe(self, version)
        self.last_probe = result
        self.store.state.passed_probe = (
            {
                "version": version,
                "at": dt_util.utcnow().isoformat(),
                "placeholders": result.placeholders(),
            }
            if result.ok
            else None
        )
        await self.store.async_save()
        self._notify()
        return result

    def recent_passed_probe(self, version: str) -> dict[str, str] | None:
        """Placeholders of a passed probe of ``version`` within the last hour.

        Lets the repair dialog be reopened (or survive a restart) without
        spending another ~12 requests.
        """
        probe = self.store.state.passed_probe
        if not probe or probe.get("version") != version:
            return None
        at = dt_util.parse_datetime(str(probe.get("at") or ""))
        if at is None or dt_util.utcnow() - at > PROBE_REUSE:
            return None
        return dict(probe.get("placeholders") or {})

    async def async_adopt_version(self, version: str) -> None:
        """Repair: use a probed version from now on and resume."""
        self.store.state.rpc_version = version
        self.store.state.passed_probe = None
        self.client.protocol_version = version
        await self.store.async_save()
        _LOGGER.info("Using API version %s from now on", version)
        self.session_checked = True
        await self._async_clear_pause(fire=True)
        # Fresh daily data in the new version (the cache is from the old one).
        self._spawn(daily=True)
        self._schedule_daily()

    # --- misc ------------------------------------------------------------

    def _notify(self) -> None:
        async_dispatcher_send(self.hass, self.signal)
