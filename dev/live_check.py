"""One-off live verification of the open points (spec section 14).

Prints only STRUCTURE (keys, types, counts) - never names or message texts.
About 12 requests, strictly sequential with the integration's own client.

Usage (credentials from the environment, never on the command line):

    SB_EMAIL=... SB_PASSWORD=... uv run python dev/live_check.py [--ws 120]

Before the first run: stay signed in on the phone app, run this, then check
that the app still works (concurrent-session question).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any

import aiohttp

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from custom_components.schoolboost.api import (  # noqa: E402
    SchoolboostClient,
    SchoolboostHttpError,
)
from custom_components.schoolboost.const import ORIGIN, USER_AGENT, WS_URL  # noqa: E402
from custom_components.schoolboost.websocket import SchoolboostRealtime  # noqa: E402

COOKIE_FILE = Path.home() / ".config" / "ha-schoolboost" / "dev-cookies.json"


def shape(value: Any, depth: int = 0) -> Any:
    """Keys and types only."""
    if depth > 4:  # noqa: PLR2004
        return "…"
    if isinstance(value, dict):
        return {k: shape(v, depth + 1) for k, v in value.items()}
    if isinstance(value, list):
        return [shape(value[0], depth + 1), f"×{len(value)}"] if value else []
    return type(value).__name__


def show(title: str, value: Any) -> None:
    print(f"\n== {title}")
    print(json.dumps(shape(value), indent=2, ensure_ascii=False))


async def main(ws_seconds: int) -> None:
    async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar()) as session:
        client = SchoolboostClient(session)
        if COOKIE_FILE.exists():
            client.import_cookies(json.loads(COOKIE_FILE.read_text()))
        auth = await client.get_session() if COOKIE_FILE.exists() else None
        if auth is None:
            print("Signing in (sign-in/email) …")
            await client.login(os.environ["SB_EMAIL"], os.environ["SB_PASSWORD"])
            auth = await client.get_session()
        if auth is None:
            sys.exit("No session after login")
        COOKIE_FILE.parent.mkdir(parents=True, exist_ok=True)
        COOKIE_FILE.write_text(json.dumps(client.export_cookies()))
        COOKIE_FILE.chmod(0o600)
        print("cookie names:", sorted(client.export_cookies()))
        show("get-session", auth)
        school = auth["session"]["activeSchoolId"]
        payload = {"schoolId": school}

        children = await client.rpc("parents/getChildren", payload)
        show("getChildren", children)
        if children:
            timetable = await client.rpc(
                "parents/getChildTimetable", {**payload, "childId": children[0]["id"]}
            )
            days = sorted({e.get("dayOfWeek") for e in timetable.get("entries", [])})
            print("\n== timetable dayOfWeek values:", days)
            show("getChildTimetable", timetable)
        show("sickLeaves/list", await client.rpc("sickLeaves/list", payload))
        try:
            show("listSchoolFreeDays", await client.rpc("holidays/listSchoolFreeDays", payload))
        except SchoolboostHttpError as err:
            print(f"\n== listSchoolFreeDays -> HTTP {err.status} {err.code}")
        chats = await client.rpc("chat/getMyChats", {**payload, "limit": 50})
        show("getMyChats", chats)
        if chats.get("chats"):
            show(
                "getMessages",
                await client.rpc(
                    "message/getMessages",
                    {**payload, "chatId": chats["chats"][0]["id"], "limit": 2},
                ),
            )
        if ws_seconds:
            await ws_probe(session, client, ws_seconds)


async def ws_probe(session: aiohttp.ClientSession, client: SchoolboostClient, seconds: int) -> None:
    """Connect stealthily and print received message TYPES for a while."""
    print(f"\n== WebSocket {WS_URL} for {seconds}s (types only)")
    seen: list[str] = []

    async def fatal(err: Exception) -> None:
        print("fatal:", err)

    rt = SchoolboostRealtime(
        session, client.one_time_token, seen.append, fatal, lambda: None
    )
    rt.start()
    await asyncio.sleep(seconds)
    await rt.stop()
    print("connected:", rt.connected, "last_error:", rt.last_error)
    print("received types:", [t for t, _ in rt.recent_types])
    print("headers sent: Origin", ORIGIN, "/ UA", USER_AGENT)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--ws", type=int, default=0, help="seconds to listen on the WS")
    asyncio.run(main(parser.parse_args().ws))
