"""Playtime review "Your week" (E108, part P9): wiring, hooked in via wiring.PARTS.

RPC lib.stats {range: week|month|all, offset} -> LibraryIndex.stats() (blueprint 9.3). In addition, for each game in
top, added and longest the EntryView as entry (the page uses it to open the game page) and in top
its images as art (tile image as in the Home row). Fast and from memory only: runs
in the main loop like lib.get.

Weekly notification "Your week: 12 h 30 min played, most of all "Alan Wake 2"." (notify.weekly,
Settings › Notifications): after the ready signal and every 6 hours in the worker thread. Once per
calendar week (from Monday 0:00), only if the previous week has playtime; the week for which a decision
has been made is stored in <state>/weekly-shown.json {"week": "2026-W44"}. If the switch is off, nothing is
remembered: whoever switches it on mid-week still gets the review.
"""
from __future__ import annotations

import json
import os
import time
from typing import Any

from . import jsontext, log, paths, system
from .library.describe import human_time

_log = log.get("wiring.stats")

WEEKLY_FILE = "weekly-shown.json"
WEEKLY_AGAIN_S = 6 * 3600
WEEKLY_TITLE = "Your week"
CFG_WEEKLY = "notify.weekly"


def weekly_file() -> str:
    return os.path.join(paths.state_dir(), WEEKLY_FILE)


def week_key(now: float) -> str:
    """Calendar week per ISO 8601 ("2026-W44"); like the review, it starts on Monday."""
    return time.strftime("%G-W%V", time.localtime(now))


def shown_week() -> str:
    try:
        with open(weekly_file(), encoding="utf-8") as f:
            data = json.load(f)
        week = data.get("week") if isinstance(data, dict) else None
        return week if isinstance(week, str) else ""
    except (OSError, ValueError):
        return ""


def weekly_text(stats: dict) -> str | None:
    """Text of the notification for the previous week, or None (nothing played)."""
    total = int(stats.get("total") or 0)
    if total <= 0:
        return None
    named = [t for t in stats.get("top") or [] if isinstance(t, dict) and t.get("title")]
    if named:
        return "Played %s, mostly “%s”." % (human_time(total), named[0]["title"])
    return "%s played." % human_time(total)


def check_weekly(wiring: Any, now: float | None = None) -> bool:
    """Worker thread: notification for the previous week, if due. Returns whether one was sent."""
    now = time.time() if now is None else now
    app = wiring.app
    if not bool(wiring.config.get(CFG_WEEKLY, True)):
        return False
    key = week_key(now)
    if shown_week() == key:
        return False
    library = getattr(app, "library", None)
    if library is None:
        return False
    stats = wiring.main.call(library.stats, "week", 1, now)
    text = weekly_text(stats)
    try:
        system.write_atomic(weekly_file(), jsontext.dumps({"week": key}) + "\n")
    except OSError as e:
        # without a reminder note better no notification: it would otherwise come back every 6 hours
        _log.warning("Weekly review: %s cannot be saved (%s)", WEEKLY_FILE, e)
        return False
    if text is None:
        return False
    app.notify.push(WEEKLY_TITLE, text, icon="clock")
    _log.info("Weekly review %s shown", key)
    return True


def decorate(library: Any, out: dict, procs: Any = None) -> dict:
    """Extends the answer of stats() with entry (EntryView) and art (top only)."""
    views: dict[str, dict | None] = {}

    def view(entry_id: str) -> dict | None:
        if entry_id not in views:
            entry = library.get(entry_id)
            running = bool(procs and procs.by_entry(entry_id)) if entry is not None else False
            views[entry_id] = entry.view(running) if entry is not None else None
        return views[entry_id]
    for item in out.get("top") or []:
        v = view(item["id"])
        if v is not None:
            item["entry"] = v
            item["art"] = v.get("art")
    for item in (out.get("added") or []) + ([out["longest"]] if out.get("longest") else []):
        v = view(item["id"])
        if v is not None:
            item["entry"] = v
    return out


def extend(wiring: Any) -> None:
    from .rpc import RpcError
    app = wiring.app
    library = app.library

    def lib_stats(params: dict) -> dict:
        """{range: week|month|all, offset: periods back (0 = the current one)} -> review (E108)."""
        params = params or {}
        rng = params.get("range", "week")
        offset = params.get("offset", 0)
        if isinstance(offset, bool) or not isinstance(offset, (int, float)) or offset < 0:
            raise RpcError("offset is the number of periods back (0 = the current one).", "BadValue")
        try:
            out = library.stats(rng if isinstance(rng, str) else "", int(offset))
        except ValueError as e:
            raise RpcError(str(e), "BadValue") from None
        return decorate(library, out, getattr(app, "procs", None))

    app.rpc.register("lib.stats", lib_stats)

    timer = {"id": None}

    def run() -> None:
        try:
            check_weekly(wiring)
        except Exception:
            _log.exception("Weekly review")

    def tick() -> bool:
        wiring._bg(run)
        return True                                  # GLib: continue every 6 hours

    def arm() -> None:
        wiring._bg(run)
        from gi.repository import GLib
        timer["id"] = GLib.timeout_add_seconds(WEEKLY_AGAIN_S, tick)

    def disarm() -> None:
        if timer["id"] is not None:
            from gi.repository import GLib
            GLib.source_remove(timer["id"])
            timer["id"] = None

    wiring.after_ready.append(arm)
    wiring.shutdown_hooks.append(disarm)
