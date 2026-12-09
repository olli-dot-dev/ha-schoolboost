"""Probe a new oRPC protocol version before adopting it.

Only started by the user from the repair issue. One read-only pass over
every procedure the integration uses (~12 requests), with the new version
header; each response is checked against the contract. Nothing is applied
to entities or caches, so a failed probe leaves everything as it was.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from .api import (
    SchoolboostBudgetExceededError,
    SchoolboostConnectionError,
    SchoolboostError,
    SchoolboostHttpError,
)
from .const import CHATS_PAGE_LIMIT, MESSAGES_PAGE_LIMIT, RPC_PROTOCOL_VERSION
from .contract import Report
from .models import Child, as_dict, as_list, parse_dt

if TYPE_CHECKING:
    from .manager import SchoolboostManager

_LOGGER = logging.getLogger(__name__)

MAX_LISTED = 12


def effective_rpc_version(adopted: str | None) -> str:
    """The adopted version if it is newer than the built-in one."""
    if adopted and adopted.isdigit() and int(adopted) > int(RPC_PROTOCOL_VERSION):
        return adopted
    return RPC_PROTOCOL_VERSION


@dataclass
class ProbeResult:
    """What a probe found (field names only)."""

    version: str
    reports: list[Report] = field(default_factory=list)
    new_paths: dict[str, list[str]] = field(default_factory=dict)
    error: str | None = None

    @property
    def ok(self) -> bool:
        """No request failed and every used field is unchanged."""
        return (
            self.error is None
            and bool(self.reports)
            and all(r.ok for r in self.reports)
        )

    @property
    def checked(self) -> set[str]:
        """Distinct `procedure: path` pairs that could be checked."""
        return {f"{r.procedure}: {p}" for r in self.reports for p in r.checked}

    @property
    def unchecked(self) -> set[str]:
        """Used fields without data in this probe (e.g. no sick leave)."""
        done = self.checked
        return {
            name
            for r in self.reports
            for p in r.unchecked
            if (name := f"{r.procedure}: {p}") not in done
        }

    @property
    def problems(self) -> list[str]:
        """Changed used fields, deduplicated."""
        seen: dict[str, None] = {}
        for report in self.reports:
            for problem in report.problems():
                seen[f"{report.procedure}: {problem}"] = None
        return list(seen)

    def summary(self) -> dict[str, Any]:
        """Diagnostics view."""
        return {
            "version": self.version,
            "ok": self.ok,
            "error": self.error,
            "checked": len(self.checked),
            "problems": self.problems,
            "unchecked": sorted(self.unchecked),
            "new_fields": self.new_paths,
        }

    def placeholders(self) -> dict[str, str]:
        """Markdown snippets for the repair dialog."""
        return {
            "new": self.version,
            "checked": str(len(self.checked)),
            "procedures": str(len({r.procedure for r in self.reports})),
            "problems": _bullets(([self.error] if self.error else []) + self.problems),
            "unchecked": _bullets(sorted(self.unchecked)),
            "new_fields": _bullets(
                [
                    f"{proc}: {p}"
                    for proc, paths in self.new_paths.items()
                    for p in paths
                ]
            ),
        }


def _bullets(items: list[str]) -> str:
    """Inline dash when empty, else a list on its own paragraph.

    Never a bare "-" line after text: Markdown reads that as a heading.
    """
    if not items:
        return "–"  # noqa: RUF001
    lines = [f"- {item}" for item in items[:MAX_LISTED]]
    if len(items) > MAX_LISTED:
        lines.append(f"- … (+{len(items) - MAX_LISTED})")
    return "\n\n" + "\n".join(lines)


def _describe(err: SchoolboostError, version: str) -> str:
    if isinstance(err, SchoolboostHttpError):
        if err.is_protocol_outdated:
            return (
                f"Server lehnt Version {version} ab "
                f"(erwartet {err.server_version or '?'})"
            )
        fields = (
            f", Felder: {', '.join(err.invalid_fields)}" if err.invalid_fields else ""
        )
        return f"HTTP {err.status} auf {err.procedure} ({err.code or '-'}){fields}"
    if isinstance(err, SchoolboostBudgetExceededError):
        return f"Anfrage-Deckel pro {err.scope} erreicht"
    if isinstance(err, SchoolboostConnectionError):
        return "schoolboost nicht erreichbar"
    return type(err).__name__


async def async_probe(manager: SchoolboostManager, version: str) -> ProbeResult:
    """Run the probe; the client is restored afterwards in any case."""
    result = ProbeResult(version)
    client = manager.client
    old_version, old_strict = client.protocol_version, client.strict
    client.protocol_version, client.strict = version, False
    manager.probe_sink = result
    try:
        if await client.get_session() is None:
            result.error = "Nicht angemeldet - bitte neu anmelden"
            return result
        await _walk(manager)
    except SchoolboostError as err:
        result.error = _describe(err, version)
    finally:
        client.protocol_version, client.strict = old_version, old_strict
        manager.probe_sink = None
    _LOGGER.info(
        "Probe of API version %s: %s (%s fields checked, problems: %s)",
        version,
        "ok" if result.ok else "not ok",
        len(result.checked),
        result.problems or result.error or "none",
    )
    return result


async def _walk(manager: SchoolboostManager) -> None:
    client = manager.client
    school = {"schoolId": manager.school_id}
    for raw in as_list(await client.rpc("parents/getChildren", school)):
        child = Child.parse(raw)
        if child is None:
            continue
        try:
            await client.rpc(
                "parents/getChildTimetable", {**school, "childId": child.id}
            )
        except SchoolboostHttpError as err:
            if err.status != 403:  # noqa: PLR2004 - not released, see coordinator
                raise
    await client.rpc("calendar/getUserEvents", school)
    await client.rpc("holidays/listPublicBySchool", school)
    if manager.store.state.free_days_supported:
        await client.rpc(
            "holidays/listSchoolFreeDays", manager.daily.free_days_payload()
        )
    await client.rpc("calendarFeeds/getSettings", school)
    chats = as_dict(
        await client.rpc("chat/getMyChats", {**school, "limit": CHATS_PAGE_LIMIT})
    )
    await client.rpc("notifications/getUnreadCounts")
    await client.rpc("notifications/getFeed", {})
    await client.rpc("sickLeaves/list", school)
    newest = max(
        (as_dict(c) for c in as_list(chats.get("chats")) if as_dict(c).get("id")),
        key=lambda c: (
            parse_dt(c.get("lastMessageAt")) is not None,
            str(c.get("lastMessageAt") or ""),
        ),
        default=None,
    )
    if newest is not None:
        await client.rpc(
            "message/getMessages",
            {**school, "chatId": newest["id"], "limit": MESSAGES_PAGE_LIMIT},
        )
