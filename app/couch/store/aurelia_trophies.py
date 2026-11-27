"""Trophies from Aurelia (`aurelia --json achievements <id>`), when there are no Steam files under appcache/stats.

Same shape that trophies.Trophies.state() otherwise delivers from the schema: (entries, {key: time}, name)."""
from __future__ import annotations

import json
import subprocess
import threading
import time
from typing import Any

from .. import log
from . import aurelia_downloads as ad

_log = log.get("store.aurelia_trophies")
TTL_S = 120.0
SHORTCUT_MIN = 2 ** 31


def _file(url: Any) -> str:
    text = str(url or "").split("?", 1)[0]
    return text.rsplit("/", 1)[-1] if text else ""


def convert(data: dict) -> tuple[list[dict], dict[str, int]] | None:
    rows = data.get("achievements") if isinstance(data, dict) else None
    if not isinstance(rows, list) or not rows:
        return None
    items: list[dict] = []
    got: dict[str, int] = {}
    for n, r in enumerate(rows):
        if not isinstance(r, dict):
            continue
        key = str(r.get("achievement_key") or r.get("achievement_id") or n)
        name, desc = str(r.get("name") or "").strip(), str(r.get("description") or "").strip()
        items.append({"key": key, "stat": "", "bit": n, "api": key,
                      "names": {"english": name} if name else {}, "descs": {"english": desc} if desc else {},
                      "hidden": r.get("visible") is False,
                      "icon": _file(r.get("image_url_unlocked")), "icon_gray": _file(r.get("image_url_locked"))})
        if r.get("unlocked"):
            stamp = r.get("unlock_time")
            got[key] = int(stamp) if isinstance(stamp, (int, float)) and not isinstance(stamp, bool) and stamp > 0 else 0
    return (items, got) if items else None


class AureliaTrophies:
    def __init__(self, run=subprocess.run, clock=time.monotonic):
        self._run = run
        self._clock = clock
        self._memo: dict[int, tuple[float, Any]] = {}
        self._lock = threading.Lock()

    def forget(self) -> None:
        """Drop every remembered answer: they may come from a time the account was not connected (no achievements)."""
        with self._lock:
            self._memo.clear()

    def available(self) -> bool:
        return bool(ad.aurelia_binary())

    def appids(self) -> list[int]:
        """The account's games with play time (only for them is there progress to show); own shortcuts are left out."""
        return [g["app_id"] for g in ad.owned_games()
                if 0 < g["app_id"] < SHORTCUT_MIN and (g.get("playtime_forever_minutes") or g.get("is_installed"))]

    def peek(self, appid: int):
        """The last answer for this game if there is one (however old), without asking Aurelia."""
        with self._lock:
            hit = self._memo.get(appid)
        return hit[1] if hit else None

    def unlocked(self, appid: int) -> int | None:
        """How many achievements the last answer for this game says are unlocked; None if there is none yet."""
        with self._lock:
            hit = self._memo.get(appid)
        return len(hit[1][1]) if hit and hit[1] else None

    def fetch(self, appid: int, fresh: bool = False) -> tuple[list[dict], dict[str, int], str] | None:
        if not isinstance(appid, int) or not 0 < appid < SHORTCUT_MIN:
            return None
        now = self._clock()
        with self._lock:
            hit = self._memo.get(appid)
        if hit and not fresh and now - hit[0] < TTL_S:
            return hit[1]
        exe = ad.aurelia_binary()
        if not exe:
            return None
        try:
            from ..launch import aurelia_env
            done = self._run([exe, "--json", "achievements", str(appid)], stdin=subprocess.DEVNULL, env=aurelia_env(),
                             capture_output=True, text=True, timeout=45)
            data = json.loads(done.stdout) if done.returncode == 0 and done.stdout.strip() else None
        except (OSError, ValueError, subprocess.SubprocessError) as e:
            _log.info("achievements %d: %s", appid, e)
            return hit[1] if hit else None
        found = convert(data) if data else None
        result = (found[0], found[1], "") if found else None
        with self._lock:
            self._memo[appid] = (now, result)
        return result
