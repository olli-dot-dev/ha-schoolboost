"""Constants for the schoolboost integration."""

from __future__ import annotations

from datetime import timedelta
from typing import Final

DOMAIN: Final = "schoolboost"
VERSION: Final = "0.1.0"

BASE_URL: Final = "https://schule.schoolboost.de"
ORIGIN: Final = BASE_URL
WS_URL: Final = "wss://ws.schoolboost.de/ws"
USER_AGENT: Final = f"ha-schoolboost/{VERSION} (Home Assistant)"

# oRPC protocol version sent as `x-schoolboost-rpc-version`. Never bump this
# automatically: a new server version may mean changed data structures. A
# newer one is only used after the user ran the repair probe and it passed.
RPC_PROTOCOL_VERSION: Final = "15"
RPC_VERSION_HEADER: Final = "x-schoolboost-rpc-version"
# Verified to yield AUTH_SUCCESS; the web client's own value is still open.
WS_PROTOCOL_VERSION: Final = "1"
WS_CAPABILITIES: Final = ("SCHOOL_DATA_CHANGED",)

# --- Account protection (spec 6a) ---
REQUEST_TIMEOUT: Final = 20
MIN_REQUEST_SPACING: Final = 0.5
MAX_REQUESTS_PER_HOUR: Final = 40
MAX_REQUESTS_PER_DAY: Final = 400
LOGIN_MIN_SPACING: Final = timedelta(hours=6)
MIN_POLL_SPACING: Final = timedelta(seconds=120)
MIN_INTERVAL_MINUTES: Final = 2
JITTER_FRACTION: Final = 0.15
DAILY_JITTER: Final = timedelta(minutes=10)
WS_DEBOUNCE_SECONDS: Final = 5.0
WS_BACKOFF_START: Final = 30.0
WS_BACKOFF_MAX: Final = 30 * 60.0
WS_MAX_RECONNECTS_PER_HOUR: Final = 6
WS_HEARTBEAT: Final = 30.0
NETWORK_BACKOFF_MAX: Final = timedelta(minutes=60)
NETWORK_FAILURES_BEFORE_PAUSE: Final = 3
DEBUG_SLOW_MIN_INTERVAL_MINUTES: Final = 30

MESSAGES_PAGE_LIMIT: Final = 20
MESSAGES_MAX_PAGES: Final = 3
CHATS_PAGE_LIMIT: Final = 50
CHATS_MAX_PAGES: Final = 3
SEEN_NOTIFICATIONS_KEEP: Final = 200
SICK_LEAVE_POLL: Final = timedelta(hours=1)
SICK_LEAVE_HOURS: Final = (6, 12)

# --- Config / options keys ---
CONF_USER_ID: Final = "user_id"
CONF_SCHOOL_ID: Final = "school_id"
CONF_COOKIES: Final = "cookies"

OPT_WINDOWS_SCHOOL: Final = "windows_school_day"
OPT_DEFAULT_SCHOOL: Final = "default_school_day"
OPT_WINDOWS_EVE: Final = "windows_eve_of_school_day"
OPT_DEFAULT_EVE: Final = "default_eve_of_school_day"
OPT_WINDOWS_FREE: Final = "windows_free_day"
OPT_DEFAULT_FREE: Final = "default_free_day"
OPT_DAILY_TIME: Final = "daily_time"
OPT_WS_ENABLED: Final = "websocket_enabled"
OPT_WS_MAX_INTERVAL: Final = "websocket_max_interval"
OPT_MAX_TEXT_LENGTH: Final = "max_text_length"
OPT_DEBUG_SLOW: Final = "debug_slow_mode"

DAY_SCHOOL: Final = "school_day"
DAY_EVE: Final = "eve_of_school_day"
DAY_FREE: Final = "free_day"
DAY_TYPES: Final = (DAY_SCHOOL, DAY_EVE, DAY_FREE)

# Conservative since the live test (2026-11-28): at most hourly, twice an hour
# before school; the WebSocket covers that morning window for instant news.
DEFAULT_OPTIONS: Final[dict[str, object]] = {
    OPT_WINDOWS_SCHOOL: "06:00-08:00=30, 08:00-16:00=60, 16:00-21:00=90",
    OPT_DEFAULT_SCHOOL: 60,
    OPT_WINDOWS_EVE: "08:00-17:00=60, 17:00-22:00=60",
    OPT_DEFAULT_EVE: 180,
    OPT_WINDOWS_FREE: "08:00-21:00=60",
    OPT_DEFAULT_FREE: 180,
    OPT_DAILY_TIME: "05:30:00",
    OPT_WS_ENABLED: True,
    OPT_WS_MAX_INTERVAL: 30,
    OPT_MAX_TEXT_LENGTH: 255,
    OPT_DEBUG_SLOW: False,
}

WINDOW_OPTION_KEYS: Final = {
    DAY_SCHOOL: (OPT_WINDOWS_SCHOOL, OPT_DEFAULT_SCHOOL),
    DAY_EVE: (OPT_WINDOWS_EVE, OPT_DEFAULT_EVE),
    DAY_FREE: (OPT_WINDOWS_FREE, OPT_DEFAULT_FREE),
}

# --- Events ---
EVENT_NEW_MESSAGE: Final = "schoolboost_new_message"
EVENT_NEW_NOTIFICATION: Final = "schoolboost_new_notification"
EVENT_PAUSED: Final = "schoolboost_paused"
EVENT_RESUMED: Final = "schoolboost_resumed"

# --- Repair issue kinds (translation keys) ---
ISSUE_RPC_PROTOCOL: Final = "rpc_protocol_outdated"
ISSUE_WS_PROTOCOL: Final = "ws_protocol_outdated"
ISSUE_AUTH_FAILED: Final = "auth_failed"
ISSUE_RATE_LIMITED: Final = "rate_limited"
ISSUE_SESSION_REVOKED: Final = "session_revoked"
ISSUE_BUDGET: Final = "request_budget_exceeded"
ISSUE_API_ERROR: Final = "api_error"
ISSUE_UNREACHABLE: Final = "api_unreachable"
ISSUE_WS_ERROR: Final = "websocket_error"
ISSUE_DATA_CHANGED: Final = "api_data_changed"
API_CHANGES_KEEP: Final = 20
PROBE_REUSE: Final = timedelta(hours=1)
REAUTH_ISSUES: Final = frozenset({ISSUE_AUTH_FAILED, ISSUE_SESSION_REVOKED})

SERVICE_REFRESH: Final = "refresh"
SCOPE_MESSAGES: Final = "messages"
SCOPE_ALL: Final = "all"
