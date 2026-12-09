"""Read-only client for the schoolboost oRPC API and better-auth session."""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

import aiohttp
from homeassistant.util import dt as dt_util
from yarl import URL

from .const import (
    BASE_URL,
    MAX_REQUESTS_PER_DAY,
    MAX_REQUESTS_PER_HOUR,
    MIN_REQUEST_SPACING,
    ORIGIN,
    REQUEST_TIMEOUT,
    RPC_PROTOCOL_VERSION,
    RPC_VERSION_HEADER,
    USER_AGENT,
)
from .contract import Report, check

_LOGGER = logging.getLogger(__name__)

# The only oRPC procedures this integration may call. All of them are
# read-only; `rpc()` refuses anything else. Never add a mutation here.
READ_PROCEDURES: frozenset[str] = frozenset(
    {
        "parents/getChildren",
        "parents/getChildTimetable",
        "chat/getMyChats",
        "message/getMessages",
        "chat/getTotalUnreadMessages",
        "notifications/getFeed",
        "notifications/getUnreadCounts",
        "sickLeaves/list",
        "calendar/getUserEvents",
        "holidays/listPublicBySchool",
        "holidays/listSchoolFreeDays",
        "calendarFeeds/getSettings",
    }
)

PATH_SIGN_IN = "/api/auth/sign-in/email"
PATH_GET_SESSION = "/api/auth/get-session"
PATH_ONE_TIME_TOKEN = "/api/auth/one-time-token/generate"  # noqa: S105
PATH_RPC = "/api/rpc/"


class SchoolboostError(Exception):
    """Base error."""


class SchoolboostConnectionError(SchoolboostError):
    """No HTTP response at all (timeout, DNS, connection refused)."""


class SchoolboostTwoFactorRequiredError(SchoolboostError):
    """The account has 2FA enabled, which v1 does not support."""


class SchoolboostBudgetExceededError(SchoolboostError):
    """The local request cap was reached; nothing was sent."""

    def __init__(self, scope: str, retry_at: datetime) -> None:
        """Remember which cap and when it frees up."""
        super().__init__(f"request budget per {scope} exhausted")
        self.scope = scope
        self.retry_at = retry_at


def _zod_fields(zod: Any) -> list[str]:
    """Field paths from a zod error (flatten() or issues[]), never values."""
    if not isinstance(zod, dict):
        return []
    fields = zod.get("fieldErrors")
    if isinstance(fields, dict):
        return sorted(str(k) for k in fields)[:10]
    return []


def _zod_hints(zod: Any) -> list[str]:
    """Schema messages per field (zod messages describe the schema, not values)."""
    if not isinstance(zod, dict) or not isinstance(zod.get("fieldErrors"), dict):
        return []
    return [
        f"{field}: {str(msgs[0])[:80]}"
        for field, msgs in sorted(zod["fieldErrors"].items())
        if isinstance(msgs, list) and msgs
    ][:10]


def _zod_issue_fields(zod: Any) -> list[str]:
    if not isinstance(zod, dict):
        return []
    issues = zod.get("issues")
    if isinstance(issues, list):
        paths = {
            ".".join(str(p) for p in issue.get("path", []))
            for issue in issues
            if isinstance(issue, dict) and isinstance(issue.get("path"), list)
        }
        return sorted(paths)[:10]
    return []


class SchoolboostContractError(SchoolboostError):
    """A response lacks or changed a field the integration reads."""

    def __init__(self, report: Report) -> None:
        """Keep the report (field names only)."""
        super().__init__(f"{report.procedure}: {', '.join(report.problems())}")
        self.report = report


class SchoolboostHttpError(SchoolboostError):
    """The API answered with HTTP status >= 400."""

    def __init__(
        self,
        status: int,
        procedure: str,
        body: Any,
        headers: dict[str, str] | None = None,
    ) -> None:
        """Parse an oRPC or better-auth error body defensively."""
        self.status = status
        self.procedure = procedure
        headers = headers or {}
        inner = body.get("json", body) if isinstance(body, dict) else {}
        if not isinstance(inner, dict):
            inner = {}
        data: dict[str, Any] = (
            inner["data"] if isinstance(inner.get("data"), dict) else {}
        )
        self.code: str | None = _str_or_none(inner.get("code"))
        self.message: str = str(inner.get("message") or "")[:200]
        self.upgrade_required = bool(data.get("upgradeRequired"))
        self.server_version: str | None = _str_or_none(
            data.get("serverProtocolVersion") or headers.get(RPC_VERSION_HEADER)
        )
        self.session_missing = bool(data.get("sessionMissing"))
        self.zod_error = bool(data.get("zodError"))
        zod = data.get("zodError")
        self.invalid_fields: list[str] = _zod_fields(zod) or _zod_issue_fields(zod)
        self.zod_hints: list[str] = _zod_hints(zod)
        self.retry_after: int | None = _parse_retry_after(headers.get("Retry-After"))
        super().__init__(f"HTTP {status} on {procedure} ({self.code})")

    @property
    def is_protocol_outdated(self) -> bool:
        """412 + upgradeRequired: our oRPC protocol version is too old."""
        return self.status == 412 and self.upgrade_required  # noqa: PLR2004

    @property
    def is_auth(self) -> bool:
        """The session is missing or invalid."""
        return self.status == 401 or (  # noqa: PLR2004
            self.status == 403 and self.session_missing  # noqa: PLR2004
        )


def _str_or_none(value: Any) -> str | None:
    return None if value is None else str(value)


def _parse_retry_after(value: str | None) -> int | None:
    if not value:
        return None
    try:
        return max(0, int(value))
    except ValueError:
        parsed = dt_util.parse_datetime(value)
        if parsed is None:
            return None
        return max(0, int((parsed - dt_util.utcnow()).total_seconds()))


class RequestBudget:
    """Hard request cap per sliding hour and per local day (spec 6a)."""

    def __init__(
        self,
        per_hour: int = MAX_REQUESTS_PER_HOUR,
        per_day: int = MAX_REQUESTS_PER_DAY,
    ) -> None:
        """Start with empty counters."""
        self.per_hour = per_hour
        self.per_day = per_day
        self._hour: deque[datetime] = deque()
        self._day: date | None = None
        self._day_count = 0

    def _prune(self, now: datetime) -> None:
        cutoff = now - timedelta(hours=1)
        while self._hour and self._hour[0] <= cutoff:
            self._hour.popleft()
        today = dt_util.as_local(now).date()
        if self._day != today:
            self._day = today
            self._day_count = 0

    def consume(self, now: datetime | None = None) -> None:
        """Count one request or raise if a cap is reached."""
        now = now or dt_util.utcnow()
        self._prune(now)
        if self._day_count >= self.per_day:
            midnight = dt_util.start_of_local_day(
                dt_util.as_local(now).date() + timedelta(days=1)
            )
            raise SchoolboostBudgetExceededError("day", midnight)
        if len(self._hour) >= self.per_hour:
            raise SchoolboostBudgetExceededError(
                "hour", self._hour[0] + timedelta(hours=1)
            )
        self._hour.append(now)
        self._day_count += 1

    def hour_free_at(self, now: datetime | None = None) -> datetime | None:
        """When the next request is allowed again, None if allowed now."""
        now = now or dt_util.utcnow()
        self._prune(now)
        if self._day_count >= self.per_day:
            return dt_util.start_of_local_day(
                dt_util.as_local(now).date() + timedelta(days=1)
            )
        if len(self._hour) >= self.per_hour:
            return self._hour[0] + timedelta(hours=1)
        return None

    def requests_today(self, now: datetime | None = None) -> int:
        """Requests sent since local midnight."""
        self._prune(now or dt_util.utcnow())
        return self._day_count

    def requests_last_hour(self, now: datetime | None = None) -> int:
        """Requests sent in the sliding last hour."""
        self._prune(now or dt_util.utcnow())
        return len(self._hour)

    def to_dict(self) -> dict[str, Any]:
        """Serialize for the Store."""
        return {
            "hour": [ts.isoformat() for ts in self._hour],
            "day": self._day.isoformat() if self._day else None,
            "day_count": self._day_count,
        }

    def load(self, data: dict[str, Any] | None) -> None:
        """Restore counters from the Store."""
        if not data:
            return
        self._hour = deque(
            ts for raw in data.get("hour", []) if (ts := dt_util.parse_datetime(raw))
        )
        day = data.get("day")
        self._day = date.fromisoformat(day) if day else None
        self._day_count = int(data.get("day_count", 0))


@dataclass
class _Response:
    status: int
    headers: dict[str, str]
    body: Any


class SchoolboostClient:
    """Strictly sequential, read-only HTTP client."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        *,
        budget: RequestBudget | None = None,
        on_request: Callable[[], None] | None = None,
        spacing: float | None = None,
        on_response: Callable[[str, Any, Report], None] | None = None,
    ) -> None:
        """Wrap a session that owns its own cookie jar.

        With ``on_response`` every RPC result is checked against the
        contract; a violation raises unless ``strict`` is off (probe).
        """
        self._session = session
        self._on_response = on_response
        self.strict = True
        self.protocol_version = RPC_PROTOCOL_VERSION
        self._budget = budget
        self._on_request = on_request
        self._spacing = MIN_REQUEST_SPACING if spacing is None else spacing
        self._lock = asyncio.Lock()
        self._last_request: float | None = None

    # --- cookies -----------------------------------------------------------

    def export_cookies(self) -> dict[str, str]:
        """Cookies for schoolboost, to persist the session across restarts."""
        cookies = self._session.cookie_jar.filter_cookies(URL(BASE_URL))
        return {name: morsel.value for name, morsel in cookies.items()}

    def import_cookies(self, cookies: dict[str, str]) -> None:
        """Restore persisted cookies."""
        if cookies:
            self._session.cookie_jar.update_cookies(cookies, URL(BASE_URL))

    def clear_cookies(self) -> None:
        """Forget the session."""
        self._session.cookie_jar.clear()

    # --- transport ---------------------------------------------------------

    async def _request(
        self, method: str, path: str, label: str, payload: Any = None
    ) -> _Response:
        async with self._lock:
            loop = asyncio.get_running_loop()
            if self._last_request is not None:
                wait = self._last_request + self._spacing - loop.time()
                if wait > 0:
                    await asyncio.sleep(wait)
            if self._budget is not None:
                self._budget.consume()
            headers = {
                "Origin": ORIGIN,
                "User-Agent": USER_AGENT,
                "Accept": "application/json",
            }
            if path.startswith(PATH_RPC):
                headers[RPC_VERSION_HEADER] = self.protocol_version
            try:
                async with self._session.request(
                    method,
                    BASE_URL + path,
                    json=payload,
                    headers=headers,
                    timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT),
                    allow_redirects=False,
                ) as resp:
                    try:
                        body = await resp.json(content_type=None)
                    except ValueError:
                        body = None
                    result = _Response(resp.status, dict(resp.headers), body)
            except (TimeoutError, aiohttp.ClientError) as err:
                raise SchoolboostConnectionError(
                    f"{label}: {type(err).__name__}"
                ) from err
            finally:
                self._last_request = loop.time()
                if self._on_request is not None:
                    self._on_request()
        _LOGGER.debug("%s %s -> %s", method, label, result.status)
        if result.status >= 400:  # noqa: PLR2004
            raise SchoolboostHttpError(
                result.status, label, result.body, result.headers
            )
        return result

    # --- API ---------------------------------------------------------------

    async def rpc(self, procedure: str, payload: dict[str, Any] | None = None) -> Any:
        """Call a read-only oRPC procedure and return its `json` result."""
        if procedure not in READ_PROCEDURES:
            raise ValueError(f"procedure {procedure!r} is not allowlisted")
        body = {"json": payload} if payload is not None else {}
        resp = await self._request("POST", PATH_RPC + procedure, procedure, body)
        result = (
            resp.body["json"]
            if isinstance(resp.body, dict) and "json" in resp.body
            else resp.body
        )
        if self._on_response is not None:
            report = check(procedure, result)
            self._on_response(procedure, result, report)
            if self.strict and not report.ok:
                raise SchoolboostContractError(report)
        return result

    async def get_session(self) -> dict[str, Any] | None:
        """The current better-auth session, or None if not signed in."""
        resp = await self._request("GET", PATH_GET_SESSION, "auth/get-session")
        body = resp.body
        if not isinstance(body, dict) or not isinstance(body.get("user"), dict):
            return None
        return body

    async def login(self, email: str, password: str) -> None:
        """Sign in with e-mail and password; the jar keeps the cookie."""
        resp = await self._request(
            "POST",
            PATH_SIGN_IN,
            "auth/sign-in/email",
            {"email": email, "password": password},
        )
        body = resp.body if isinstance(resp.body, dict) else {}
        if body.get("twoFactorRedirect") or body.get("twoFactorRequired"):
            raise SchoolboostTwoFactorRequiredError

    async def one_time_token(self) -> str:
        """A single-use token for one WebSocket connection."""
        resp = await self._request(
            "GET", PATH_ONE_TIME_TOKEN, "auth/one-time-token/generate"
        )
        token = resp.body.get("token") if isinstance(resp.body, dict) else None
        if not isinstance(token, str) or not token:
            raise SchoolboostError("no one-time token in response")
        return token
