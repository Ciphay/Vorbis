"""Is Aurelia there? The Steam games, the store, the friends and the overlay all depend on it, and without it they simply do not appear or
start. This part looks at it and says so instead of staying silent. Hooked in via wiring.PARTS.

State (sys.state.aurelia {"state", "path"}): "ok" (found, and `aurelia --version` answers), "missing" (not found), "broken" (found, does not
answer), "unknown" (not looked yet, or test mode without COUCH_AURELIA_CMD).
Warnings, each once per state and session: a notification that also shows over a game (important) when it is missing or broken; when it comes
back, a notice and a rescan of the library so the Steam games show up.
Looked at: once the console is ready, then every RECHECK_S while it is not ok (an install or a repair while the session runs is noticed), and
on RPC aurelia.check. RPC aurelia.status answers the state without looking.
"""
from __future__ import annotations

import os
import subprocess
import threading
from typing import Any, Callable

from . import log, paths

_log = log.get("wiring.aurelia")

RECHECK_S = 60.0
VERSION_TIMEOUT_S = 8.0

OK, MISSING, BROKEN, UNKNOWN = "ok", "missing", "broken", "unknown"
TITLE_MISSING = "Aurelia isn't installed"
BODY_MISSING = "Steam games can't be shown or started without it. See Settings > Modules."
TITLE_BROKEN = "Aurelia doesn't answer"
BODY_BROKEN = "It was found at %s but doesn't start. Steam games won't work until it is fixed or installed again."
TITLE_BACK = "Aurelia is ready"
BODY_BACK = "Your Steam games are loading."


def probe(exe: str, run: Callable = subprocess.run) -> tuple[str, str]:
    """-> (state, version text). exe "" = missing."""
    if not exe or (os.sep in exe and not os.path.exists(exe)):
        return MISSING, ""                        # nothing there (a path that is configured but gone counts as missing too)
    try:
        done = run([exe, "--version"], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=VERSION_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError):
        return BROKEN, ""
    return (OK, (done.stdout or "").strip()[:60]) if done.returncode == 0 else (BROKEN, "")


class AureliaWatch:
    def __init__(self, wiring: Any, run: Callable = subprocess.run, exe: Callable[[], str] | None = None):
        self.wiring = wiring
        self.app = wiring.app
        self._run = run
        self._exe = exe
        self.state = UNKNOWN
        self._warned: set[str] = set()
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def find(self) -> str:
        if self._exe is not None:
            return self._exe()
        from .launch import aurelia_binary
        return aurelia_binary(self.app)

    def check(self) -> dict:
        """Looks now (blocking: runs `aurelia --version`); worker thread only."""
        if paths.test_mode() and self._exe is None and not self.find():
            return self.status()                  # a test run never looks for the real Aurelia
        exe = self.find()
        state, version = probe(exe, self._run)
        self._apply(state, exe, version)
        return self.status()

    def status(self) -> dict:
        return {"state": self.state, "path": getattr(self, "_path", "")}

    def _apply(self, state: str, exe: str, version: str) -> None:
        with self._lock:
            before = self.state
            self.state, self._path = state, exe
        self.app.state.update(aurelia={"state": state, "path": exe, "version": version})
        if state == before:
            return
        _log.info("Aurelia: %s (%s)", state, exe or "not found")
        if state in (MISSING, BROKEN):
            if state not in self._warned:
                self._warned.add(state)
                self._notify(*((TITLE_MISSING, BODY_MISSING) if state == MISSING else (TITLE_BROKEN, BODY_BROKEN % exe)), warn=True)
        elif state == OK and before in (MISSING, BROKEN):
            self._warned.clear()
            self._notify(TITLE_BACK, BODY_BACK, warn=False)
            self.wiring.main.post(self._rescan)

    def _notify(self, title: str, body: str, warn: bool) -> None:
        notify = getattr(self.app, "notify", None)
        if notify is None:
            return
        try:
            notify.push(title, body, icon="warn" if warn else "info", important=warn)
        except Exception:                         # noqa: BLE001
            _log.exception("Aurelia notice")

    def _rescan(self) -> None:
        try:
            from .wiring_library import rescan
            rescan(self.app)
        except Exception:                         # noqa: BLE001
            _log.exception("Library rescan after Aurelia came back")

    def _loop(self) -> None:
        self.check()
        while not self._stop.wait(RECHECK_S):
            if self.state != OK:
                self.check()

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, name="couch-aurelia-watch", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()


def extend(wiring: Any) -> None:
    if os.environ.get("COUCH_MODE") == "osinstall":
        return                                  # the system installer has no Steam games to open: no warning about Aurelia
    part = AureliaWatch(wiring)
    wiring.aurelia_watch = part
    rpc = wiring.app.rpc
    rpc.register("aurelia.status", lambda p: part.status())
    rpc.register("aurelia.check", lambda p: wiring._bg(lambda _p: part.check(), p or {}))
    wiring.shutdown_hooks.append(part.stop)
    wiring.after_ready.append(part.start)
