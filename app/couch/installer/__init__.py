"""Archive installer (blueprint 4.10, E16, E17).

Installs games from archives that are already on the machine (zip, 7z, rar, also multi-part
and password-protected). No downloading, no shop integration.

Module:
  browse.py   File selection under fixed roots (read-only)
  probe.py    Inspect an archive and produce a plan (read-only)
  setupexe.py Detect Windows installers, name them, estimate space (E114, read-only)
  extract.py  Extractor: intermediate folder, bubblewrap, space guard, marker, rename to the target location
  jobs.py     JobManager: queue, subprocess, events, cleanup at start
  trash.py    Trash and the product's only deletion
  service.py  Installer(deps): facade for the RPC methods

Writing happens exclusively below the games folder (setting "install.games_root")
and in <state_dir> (job list, log). This module holds only shared small things and
imports no submodules (no import cycle).
"""
from __future__ import annotations

import os
import pwd
import threading
from typing import Any, Callable

CFG_GAMES_ROOT = "install.games_root"     # target root for PC games (version 1: only the games disk)
CFG_RESERVE_GIB = "install.reserve_gib"   # this much always stays free on the games disk
CFG_TRASH_DAYS = "install.trash_days"     # trash entries older than this are removed at start

DEFAULT_RESERVE_GIB = 5.0
DEFAULT_TRASH_DAYS = 14
GIB = 1 << 30
MAX_THREADS = 8                           # E30: 7z leaves the remaining cores to a running game


def thread_limit() -> int:
    """Number of threads for 7z (-mmt): at most MAX_THREADS, on small machines not more than cores."""
    return max(1, min(MAX_THREADS, os.cpu_count() or MAX_THREADS))


class InstallError(Exception):
    """Error with a German sentence for the UI (message) and a fixed short code (code)."""

    def __init__(self, code: str, message: str, **extra: Any):
        super().__init__(message)
        self.code = code
        self.message = message
        self.extra = extra

    def as_dict(self) -> dict:
        return {"ok": False, "code": self.code, "message": self.message, **self.extra}


def user_name() -> str:
    try:
        return pwd.getpwuid(os.getuid()).pw_name
    except KeyError:
        return os.environ.get("USER") or "user"


def default_games_root() -> str:
    """E104: the games location (paths.games_disk: library.games_disk, on the existing system /run/media/<user>/Spiele,
    otherwise ~/Games) instead of a fixed path."""
    from .. import paths
    return paths.games_disk()


def games_root(config) -> str:
    value = config.get(CFG_GAMES_ROOT, None) if config is not None else None
    return value if isinstance(value, str) and value else default_games_root()


def reserve_bytes(config) -> int:
    value = config.get(CFG_RESERVE_GIB, DEFAULT_RESERVE_GIB) if config is not None else DEFAULT_RESERVE_GIB
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        value = DEFAULT_RESERVE_GIB          # nonsense in the settings does not switch the guard off
    return int(value * GIB)


def trash_days(config) -> int:
    value = config.get(CFG_TRASH_DAYS, DEFAULT_TRASH_DAYS) if config is not None else DEFAULT_TRASH_DAYS
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        value = DEFAULT_TRASH_DAYS
    return int(value)                        # < 1 means: never permanently delete by itself


def test_mode_violation(path: str) -> str | None:
    """In test mode (COUCH_TEST_ROOT set) writing is allowed only below the test folder.

    Returns a German reason if path lies outside, otherwise None. So a test with
    default settings can never write to the user's real games disk."""
    root = os.environ.get("COUCH_TEST_ROOT")
    if not root:
        return None
    allowed = os.path.realpath(root)
    real = os.path.realpath(path)
    if real == allowed or real.startswith(allowed + os.sep):
        return None
    return "Test mode: %s is outside the test folder and won't be written to." % real


def human_size(n: float) -> str:
    """Size for the UI: "1,7 TB", "12 GB" (German comma, steps of 1024)."""
    n = float(max(0, n))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            if unit == "B":
                return "%d B" % n
            text = ("%.0f" if n >= 100 else "%.1f") % n
            return text + " " + unit
        n /= 1024.0
    return ""


class DictConfig:
    """Simple settings following the Config protocol (interfaces.py) for standalone runs and tests."""

    def __init__(self, values: dict | None = None):
        self._values = dict(values or {})
        self._watchers: list[tuple[str, Callable[[str, Any], None]]] = []

    def get(self, key: str, default: Any = None) -> Any:
        return self._values.get(key, default)

    def set(self, key: str, value: Any) -> None:
        self._values[key] = value
        for prefix, fn in list(self._watchers):
            if key.startswith(prefix):
                fn(key, value)

    def on_change(self, prefix: str, fn: Callable[[str, Any], None]) -> None:
        self._watchers.append((prefix, fn))


class ThreadScheduler:
    """Scheduler without GLib: background work in threads, callbacks directly in the calling thread.

    For tests and standalone runs. Callbacks (emit, add_local) then come from the
    job's worker thread."""

    def call_soon(self, fn: Callable, *args: Any) -> None:
        fn(*args)

    def run_in_thread(self, fn: Callable, *args: Any) -> None:
        threading.Thread(target=fn, args=args, name="couch-install", daemon=True).start()


class GLibScheduler:
    """Scheduler for the Home process: background work in threads, callbacks in the GLib main loop."""

    def __init__(self):
        from gi.repository import GLib      # only here, so tests run without gi
        self._glib = GLib

    def call_soon(self, fn: Callable, *args: Any) -> None:
        def once():
            fn(*args)
            return False                    # idle_add: do not repeat
        self._glib.idle_add(once, priority=self._glib.PRIORITY_DEFAULT)   # like main.on_main

    def run_in_thread(self, fn: Callable, *args: Any) -> None:
        threading.Thread(target=fn, args=args, name="couch-install", daemon=True).start()


def __getattr__(name: str):
    # Load Installer only on demand: service imports all submodules
    if name == "Installer":
        from .service import Installer
        return Installer
    raise AttributeError(name)
