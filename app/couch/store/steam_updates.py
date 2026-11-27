"""Update checks of the Steam games through Aurelia.

  aurelia --json update <app> --check     one installed game, quick (the page asks right before it opens a game)
  aurelia --json update                   every installed game with an update (the background search, 180 s after the start and
                                          then every 12 hours, see updates.UpdateWatch)

The Gate remembers the answers so that opening a game never waits twice for the same question: a fresh answer is reused for FRESH_S, a
game the person chose not to update is not asked about again for ASK_AGAIN_S, and the background search tells the Gate which games have
an update, so opening one of them asks at once, without a round trip to Steam.
"""
from __future__ import annotations

import json
import subprocess
import threading
import time
from typing import Any, Callable

from .. import log

_log = log.get("store.steam_updates")

FRESH_S = 300.0                 # an answer of the check is reused this long
KNOWN_S = 12 * 3600.0           # a game the background search found with an update stays "has an update" until the next search
ASK_AGAIN_S = 6 * 3600.0        # after "Not now" the same game is not asked about again for this long
CHECK_TIMEOUT_S = 8.0           # the check itself (Aurelia waits at most 4 s for Steam); past this: "no update known"
ALL_TIMEOUT_S = 180.0           # the search over the whole library


def _aurelia() -> str:
    from ..launch import aurelia_binary
    return aurelia_binary(None)


def _last_json(text: str) -> Any:
    from .aurelia_downloads import _last_json as last
    return last(text)


def check_game(appid: int, run: Callable = subprocess.run, exe: str = "") -> dict:
    """{"checked": bool, "update": bool, "title": str}. Never raises: whatever goes wrong is "no update known"."""
    exe = exe or _aurelia()
    if not exe:
        return {"checked": False, "update": False, "title": ""}
    try:
        from ..launch import aurelia_env
        done = run([exe, "--json", "update", str(appid), "--check"], stdin=subprocess.DEVNULL, env=aurelia_env(),
                   capture_output=True, text=True, timeout=CHECK_TIMEOUT_S)
        data = _last_json(done.stdout or "") if done.returncode == 0 else {}
    except subprocess.TimeoutExpired:
        _log.info("Update check of %s did not answer in %.0f s: no update known", appid, CHECK_TIMEOUT_S)
        return {"checked": False, "update": False, "title": ""}
    except (OSError, ValueError, subprocess.SubprocessError):
        _log.warning("Update check of %s did not work", appid, exc_info=True)
        return {"checked": False, "update": False, "title": ""}
    data = data if isinstance(data, dict) else {}
    return {"checked": bool(data.get("checked")), "update": bool(data.get("update_available")), "title": str(data.get("name") or "")}


def check_all(run: Callable = subprocess.run, exe: str = "") -> list[dict]:
    """[{"app", "title", "latest"}] for the installed games that have an update. Raises RuntimeError if the search did not work (so the
    last known state keeps applying)."""
    exe = exe or _aurelia()
    if not exe:
        raise RuntimeError("Aurelia was not found.")
    from ..launch import aurelia_env
    try:
        done = run([exe, "--json", "update"], stdin=subprocess.DEVNULL, env=aurelia_env(), capture_output=True, text=True,
                   timeout=ALL_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError) as e:
        raise RuntimeError(str(e)) from e
    data = _last_json(done.stdout or "") if done.returncode == 0 else None
    if not isinstance(data, dict) or not isinstance(data.get("updates"), list):
        raise RuntimeError("The update search did not answer.")
    return [{"app": int(u["app_id"]), "title": str(u.get("name") or ""), "latest": str(u.get("active_branch") or "")}
            for u in data["updates"] if isinstance(u, dict) and isinstance(u.get("app_id"), int)]


class Gate:
    def __init__(self, clock: Callable[[], float] = time.time, check: Callable[[int], dict] = check_game):
        self._clock, self._check = clock, check
        self._memo: dict[int, dict] = {}
        self._declined: dict[int, float] = {}
        self._lock = threading.Lock()
        self._inflight: dict[int, threading.Event] = {}

    def _memoed(self, appid: int) -> dict | None:
        """The answer to give without asking Steam: "no" while declined, the fresh memo, else None."""
        now = self._clock()
        with self._lock:
            if self._declined.get(appid, 0.0) > now:
                return {"update": False, "title": ""}
            memo = self._memo.get(appid)
            if memo is not None and now < memo["until"]:
                return {"update": memo["update"], "title": memo["title"]}
        return None

    def _run_check(self, appid: int) -> dict:
        result = self._check(appid)                         # outside the lock: it waits for the network
        if result.get("checked"):
            with self._lock:
                self._memo[appid] = {"update": bool(result.get("update")), "title": str(result.get("title") or ""),
                                     "until": self._clock() + FRESH_S}
        return {"update": bool(result.get("update")), "title": str(result.get("title") or "")}

    def prefetch(self, appid: int) -> threading.Event | None:
        """Start asking in the background (when a game is selected), once at a time per game. The event is set when the answer is in;
        None when there is nothing to ask (already known)."""
        if self._memoed(appid) is not None:
            return None
        with self._lock:
            ev = self._inflight.get(appid)
            if ev is not None:
                return ev
            ev = self._inflight[appid] = threading.Event()

        def work() -> None:
            try:
                self._run_check(appid)
            finally:
                with self._lock:
                    self._inflight.pop(appid, None)
                ev.set()
        threading.Thread(target=work, name="steam-update-check", daemon=True).start()
        return ev

    def ask(self, appid: int, wait: float | None = None) -> dict:
        """{"update": bool, "title": str} for opening this game now. With `wait` (seconds) the answer is whatever is known after at most
        that long: opening a game never waits for the network, a check started when the game was selected is usually done by then."""
        known = self._memoed(appid)
        if known is not None:
            return known
        if wait is None:
            return self._run_check(appid)
        ev = self.prefetch(appid)
        if ev is not None:
            ev.wait(wait)
        return self._memoed(appid) or {"update": False, "title": ""}

    def decline(self, appid: int) -> None:
        """The person chose "Not now": the game opens without updating and is not asked about again for a while."""
        with self._lock:
            self._declined[appid] = self._clock() + ASK_AGAIN_S

    def updated(self, appid: int) -> None:
        """The game was updated (or an update was started): forget what was known about it."""
        with self._lock:
            self._memo.pop(appid, None)
            self._declined.pop(appid, None)

    def feed(self, updates: list[dict]) -> None:
        """From the background search: these games have an update (the others have none right now)."""
        now = self._clock()
        with self._lock:
            known = {int(u["app"]): str(u.get("title") or "") for u in updates or [] if isinstance(u.get("app"), int)}
            for appid in list(self._memo):
                if appid not in known:
                    self._memo[appid] = {**self._memo[appid], "update": False, "until": now + FRESH_S}
            for appid, title in known.items():
                self._memo[appid] = {"update": True, "title": title, "until": now + KNOWN_S}
