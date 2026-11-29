"""The data of the Steam profile page (Settings › Connected accounts › Steam).

build_local() merges what is always there (Aurelia's `user me` and `list`, Vorbis' own history, the trophies); fetch_web()
adds the level and the hours of the last two weeks from the public community profile when the network answers.
Nothing here raises for missing data: the page must look complete from the local part alone.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
import xml.etree.ElementTree as ET
from typing import Any, Callable

RIBBON_MAX = 6
RECENT_MAX = 6
ACTIVITY_MAX = 8
GAMES_FOR_RIBBON = 8
RIBBON_TIMEOUT_S = 20.0          # the trophy reads may be slow (cold cache, network); the page must not wait longer
STATUS = {0: "offline", 1: "online", 2: "busy", 3: "away"}
_LEVEL = re.compile(r'friendPlayerLevelNum">\s*(\d{1,4})\s*<')
_COMMUNITY = "https://steamcommunity.com/profiles/%d"


def signed_out() -> dict:
    return {"signedIn": False}


def _ribbon(summary: dict, trophy_items: Callable[[str], list], timeout: float = RIBBON_TIMEOUT_S) -> list[dict]:
    games = (summary.get("games") if isinstance(summary, dict) else None) or []
    games = games[:GAMES_FOR_RIBBON]
    results: dict[int, list] = {}
    lock = threading.Lock()

    def read(i: int, game: dict) -> None:
        try:
            items = trophy_items(game.get("id")) or []
        except Exception:  # noqa: BLE001  (a game's trophies failing must not cost the page)
            return
        with lock:
            results[i] = items

    threads = [threading.Thread(target=read, args=(i, g), daemon=True, name="couch-ribbon") for i, g in enumerate(games)]
    for t in threads:
        t.start()
    deadline = time.monotonic() + timeout
    for t in threads:
        t.join(max(0.0, deadline - time.monotonic()))
    with lock:
        done = dict(results)
    found: list[dict] = []
    for i, game in enumerate(games):
        for it in done.get(i, []):
            if it.get("unlocked") and it.get("time"):
                found.append({"icon": it.get("icon") or "", "name": it.get("name") or "", "game": game.get("title") or "",
                              "time": int(it["time"])})
    found.sort(key=lambda r: r["time"], reverse=True)
    return found[:RIBBON_MAX]


def load_ribbon(path: str, steam_id: int) -> tuple[list, float] | None:
    """(ribbon, age in seconds) from the cache file, or None: no file, a broken one, or another account's."""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        if int(data.get("steamId") or 0) != int(steam_id) or not isinstance(data.get("ribbon"), list):
            return None
        return data["ribbon"], max(0.0, time.time() - float(data.get("saved") or 0))
    except (OSError, ValueError, TypeError, AttributeError):
        return None


def save_ribbon(path: str, steam_id: int, ribbon: list) -> None:
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"steamId": int(steam_id), "saved": time.time(), "ribbon": ribbon}, f)
        os.replace(tmp, path)
    except OSError:
        pass                                # the cache is a nicety


def build_local(user_me: dict, games: list, history: dict, trophy_summary: dict,
                trophy_items: Callable[[str], list], ribbon_timeout: float = RIBBON_TIMEOUT_S,
                ribbon: list | None = None) -> dict:
    """ribbon: the trophy ribbon already known (cache); given, the trophies are not asked for, so the page does not wait on the network."""
    games = games or []
    history = history or {}
    if ribbon is None:
        ribbon = _ribbon(trophy_summary or {}, trophy_items, ribbon_timeout)
    events = list(history.get("events") or [])
    events += [{"kind": "unlocked", "title": r["game"] + " · " + r["name"], "time": r["time"]} for r in ribbon]
    events.sort(key=lambda e: e.get("time") or 0, reverse=True)
    minutes = sum(int(g.get("playtime_forever_minutes") or 0) for g in games)
    return {
        "signedIn": True,
        "steamId": int(user_me.get("steam_id") or 0),
        "name": str(user_me.get("persona_name") or ""),
        "avatar": str(user_me.get("avatar_url") or ""),
        "status": STATUS.get(user_me.get("persona_state"), "offline"),
        "country": str(user_me.get("location") or ""),
        "since": int(user_me.get("created") or 0),
        "bio": str(user_me.get("summary") or ""),
        "public": bool(user_me.get("is_public")),
        "totals": {"games": len(games), "installed": sum(1 for g in games if g.get("is_installed")), "hours": minutes // 60},
        "recent": list(history.get("recent") or [])[:RECENT_MAX],
        "activity": events[:ACTIVITY_MAX],
        "ribbon": ribbon,
    }


def parse_web(xml_text: str, html_text: str = "") -> dict:
    """{"level": int?, "hours2w": {title: hours}} from the community profile (XML) and its page (HTML); {} if unusable."""
    out: dict[str, Any] = {}
    try:
        root = ET.fromstring(xml_text) if xml_text else None
    except ET.ParseError:
        root = None
    if root is not None:
        hours = {}
        for g in root.iter("mostPlayedGame"):
            name = (g.findtext("gameName") or "").strip()
            try:
                hours[name] = float(g.findtext("hoursPlayed") or 0)
            except ValueError:
                continue
        if hours:
            out["hours2w"] = hours
    m = _LEVEL.search(html_text or "")
    if m:
        out["level"] = int(m.group(1))
    return out


def fetch_web(steam_id: int, get: Callable[[str], str]) -> dict:
    """Public profiles only; any error gives {} (silent)."""
    try:
        base = _COMMUNITY % int(steam_id)
        xml_text = get(base + "?xml=1")
        if "<privacyState>public</privacyState>" not in (xml_text or ""):
            return {}
        try:
            html_text = get(base)
        except Exception:  # noqa: BLE001  (the level is optional)
            html_text = ""
        return parse_web(xml_text, html_text)
    except Exception:  # noqa: BLE001
        return {}
