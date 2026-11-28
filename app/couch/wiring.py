"""Wiring of the building blocks (blueprint 4.1): attaches library sources, images, launchers, performance,
sound, settings and the archive installer to the core.

main.py loads this module via PLUGINS and calls setup(app) once, after assembling the
services and before the first window. Each block attaches on its own: if one fails, Home
keeps running without it (it appears in the log).

Larger parts live in their own modules wiring_<part>.py (PARTS). Each offers extend(wiring)
and hooks in at the end of Wiring.run(), again each on its own. For them there are four lists:
  wiring.after_ready     functions that run once after the ready signal (everything slow
                         at start-up belongs there, and there in a worker thread: wiring._bg)
  wiring.shutdown_hooks  run in wiring.stop(), each only briefly
  wiring.busy_checks     functions without parameters that return None or a German sentence
                         saying why now is not a good time to power off, log out or hand over to Steam;
                         wiring.busy() collects the sentences
  wiring.resume_hooks    E142: functions without parameters that run after waking from sleep
                         (ResumeWatch, main loop; slow work in its own thread)

This module balances two things:
- The blocks work with (rc, stdout, stderr) and may run in worker threads. The
  X connection (gs) and the settings observers, however, belong to the main loop. They
  therefore get proxies that carry such calls over there (_Main).
- Everything that writes goes through system.run_write and is only logged in test mode.
"""
from __future__ import annotations

import importlib
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
from concurrent.futures import Future
from typing import Any, Callable

from . import log, paths, system

_log = log.get("wiring")

MAIN_TIMEOUT_S = 10.0
SLOW_STEP_MS = 50.0             # from here the duration of a block appears as a warning in the log

# Extensions in their own modules (wiring_<part>.py with extend(wiring)), in this order
# E100: "itch" (itch.io) directly after "store", whose routes it extends
# E101/E102: "proton" after "store" (cancel under Downloads via its route store.cancel)
# E103 (blueprint docs/research/e103/SPEC.md 4.5): the new parts at the end, because they use attributes of the
# existing ones (store_routes, proton_jobs, idle, library): setup (E105), backup and
# restore (E106), sleep timer (E107), look-back (E108), free up space (E110)
# E116: "selfupdate" (self-update from GitHub) last, it only needs core services
# E120/E121: "gallery" (media gallery, custom background) after it: needs only core and settings
# E122/E123: "wishlist" (wishlist deals, needs store_steam_account) and "gameinfo" (game info,
# news, trailers; needs art and store_open_url) at the end
# E124/E126: "trophies" (Steam trophies, takes the dummy of gameinfo) and "widgets" (widget bar in Home) after it
# E130: "videos" (boot and suspend videos from steamdeckrepo.com; hooks into power)
# E140: "apps" (detected Flatpaks live, uninstall, Bazaar) before it: needs library, shell and process manager
# E139: "discord" (Discord in the background, default off) last: needs shell, process manager and library
# E142: "tv" (control the TV, default off) after it: hooks into power (before_system) and resume_hooks
# "overlay": overlay requests from the Aurelia games (on-screen keyboard, later pages and purchases); needs Shell and notify
PARTS = ("library", "art", "launch", "settings", "install", "files", "saves", "store", "proton",
         "home", "setup", "backup", "sleeptimer", "stats", "cleanup", "selfupdate", "gallery", "wishlist", "gameinfo",
         "trophies", "widgets", "videos", "apps", "discord", "friends", "diskgames", "tv", "accounts", "bridge", "overlay", "aurelia",
         "osinstall")

UNAVAILABLE = "That's not available right now."
# RPC methods per block of Wiring.run(): if it fails, they answer with UNAVAILABLE
STEP_METHODS = {
    "Performance": ("perf.get", "perf.set"),
    "Sound": ("audio.get", "audio.setVolume", "audio.setMuted", "audio.setSink"),
    "Settings": ("settings.categories", "settings.page", "settings.set", "settings.action", "settings.reset"),
    "Archiv-Installer": ("install.browse", "install.probe", "install.start", "install.cancel", "install.jobs",
                         "install.setExe", "install.delete", "install.trashList", "install.restore",
                         "install.purge"),
    "Library": ("lib.setArt", "lib.resetArt", "lib.fetchArt", "lib.artCandidates", "lib.artPreview",
                   "lib.artBrowse"),
}


# ---------------------------------------------------------------- Commands as tuples
def read3(argv: Any, timeout: float = 10) -> tuple[int, str, str]:
    r = system.run_read([str(a) for a in argv], timeout=float(timeout))
    return r.returncode, r.stdout or "", r.stderr or ""


def write3(argv: Any, timeout: float = 30) -> tuple[int, str, str]:
    r = system.run_write([str(a) for a in argv], timeout=float(timeout), note="wiring")
    return r.returncode, r.stdout or "", r.stderr or ""


class _Spawner:
    """Starts helper processes from a thread that lives as long as Home. PR_SET_PDEATHSIG applies to the
    thread that forks, not to the process (prctl(2)): started from a worker thread, the child would get
    SIGTERM as soon as that thread ends (surplus pool threads after 30 s without work, "discord-show" and
    "bazaar-show" after their wait time), not only with Home."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._jobs: queue.SimpleQueue = queue.SimpleQueue()
        self._thread: threading.Thread | None = None

    def popen(self, argv: list, kwargs: dict) -> subprocess.Popen:
        if threading.current_thread() is threading.main_thread():
            return subprocess.Popen(argv, **kwargs)
        with self._lock:
            if self._thread is None:
                self._thread = threading.Thread(target=self._loop, name="couch-spawn", daemon=True)
                self._thread.start()
        done: Future = Future()
        self._jobs.put((done, argv, kwargs))
        return done.result()

    def _loop(self) -> None:
        while True:
            done, argv, kwargs = self._jobs.get()
            try:
                done.set_result(subprocess.Popen(argv, **kwargs))
            except BaseException as e:      # goes to the waiting thread
                done.set_exception(e)


_spawner = _Spawner()


def _popen_bound(argv: list, **kwargs: Any) -> subprocess.Popen:
    """Helper process that ends with Home, even if Home is killed hard (otherwise
    it would hang on the supervisor until the session ends). Callable from any thread."""
    setpriv = shutil.which("setpriv")
    if setpriv:
        argv = [setpriv, "--pdeathsig", "TERM", *argv]
    return _spawner.popen(argv, kwargs)


# ---------------------------------------------------------------- into the main loop
class _Main:
    """Runs calls in the GLib main loop and waits for the result."""

    def __init__(self) -> None:
        self.ident = threading.get_ident()
        self.closed = threading.Event()     # Home is ending: nobody waits for the main loop any more

    def call(self, fn: Callable, *args: Any, **kwargs: Any) -> Any:
        if threading.get_ident() == self.ident:
            return fn(*args, **kwargs)
        if self.closed.is_set():
            raise RuntimeError("Home is closing")
        from gi.repository import GLib
        done = threading.Event()
        box: dict = {}
        lock = threading.Lock()

        def run() -> bool:
            # If the caller has already given up (error reported), the job must not run
            # after all: the settings reported "did not work", and shortly afterwards
            # the machine shut down or the game started
            with lock:
                if box.get("abandoned"):
                    return False
                box["started"] = True
            try:
                box["value"] = fn(*args, **kwargs)
            except BaseException as e:      # goes to the waiting thread
                box["error"] = e
            done.set()
            return False
        GLib.idle_add(run, priority=GLib.PRIORITY_DEFAULT)  # same priority as timers: idle priority starved on 2026-10-19 (loopwatch)
        waited = 0.0
        while not done.wait(0.1):
            waited += 0.1
            # When Home ends, the main loop no longer runs: worker threads must not
            # hold up process exit then
            if self.closed.is_set() or waited >= MAIN_TIMEOUT_S:
                with lock:
                    started = box.get("started", False)
                    if not started:
                        box["abandoned"] = True
                if not started or self.closed.is_set():
                    raise RuntimeError("The main loop isn't responding")
                # already running in the main loop: wait for the result
        if "error" in box:
            raise box["error"]
        return box.get("value")

    def post(self, fn: Callable, *args: Any) -> None:
        """Without waiting (for callbacks from threads)."""
        if threading.get_ident() == self.ident:
            fn(*args)
            return
        from gi.repository import GLib
        GLib.idle_add(lambda: fn(*args) and False, priority=GLib.PRIORITY_DEFAULT)


class _MainProxy:
    """Proxy: every method of the target runs in the main loop (X is not built for
    multiple threads, and the services' callbacks expect the main loop)."""

    def __init__(self, target: Any, main: _Main):
        self._target = target
        self._main = main

    def __getattr__(self, name: str) -> Any:
        value = getattr(self._target, name)
        if not callable(value):
            return value
        return lambda *args, **kwargs: self._main.call(value, *args, **kwargs)


class _ConfigProxy:
    """Settings for blocks in threads: reading directly (Config locks itself), writing
    in the main loop, because the observers (focus, input) have to run there."""

    def __init__(self, config: Any, main: _Main):
        self._config = config
        self._main = main

    def get(self, key: str, default: Any = None) -> Any:
        return self._config.get(key, default)

    def set(self, key: str, value: Any) -> None:
        self._main.call(self._config.set, key, value)

    def reset(self, key: str) -> None:
        self._main.call(self._config.reset, key)

    def on_change(self, prefix: str, fn: Callable[[str, Any], None]) -> None:
        self._config.on_change(prefix, fn)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._config, name)


# ---------------------------------------------------------------- Zusammenbau
class Wiring:
    def __init__(self, app: Any):
        self.app = app
        self.main = _Main()
        self.config = _ConfigProxy(app.config, self.main)
        self.gs = _MainProxy(app.gs, self.main)
        self.sources: Any = None            # SourceContext
        self.art: Any = None                # ArtResolver
        self.perf: Any = None
        self.audio: Any = None
        self.tree: Any = None
        self.installer: Any = None
        self.launch: Any = None             # LaunchContext of the launchers (wiring_launch.setup_launchers)
        self.after_ready: list[Callable[[], Any]] = []
        self.shutdown_hooks: list[Callable[[], Any]] = []
        self.account_online_hooks: list[Callable[[], Any]] = []   # the Steam account (Aurelia) is connected (again): data is re-read
        self.busy_checks: list[Callable[[], str | None]] = []
        self.resume_hooks: list[Callable[[], Any]] = []     # E142: after waking (main loop)
        self.failed: list[str] = []         # parts that could not be attached
        self.timings: dict[str, float] = {} # duration of attaching per block in ms
        self._ready_done = False
        self._front: int | None = None
        self._snapshot = {"hdr": False, "size": (1920, 1080)}

    def run(self) -> None:
        for name, step in (("Settings to the page", self._ui_settings),
                           ("Library", self._library),
                           ("Starter", self._launchers),
                           ("Performance", self._perf),
                           ("Sound", self._audio),
                           ("Archiv-Installer", self._installer),
                           ("Settings", self._settings),
                           ("Status", self._state)):
            began = time.monotonic()
            try:
                self._break(name)
                step()
            except Exception:
                _log.exception("Block \"%s\" cannot be attached", name)
                self.failed.append(name)
            self._timed(name, began)
        self._extend()
        self._stubs()

    def _stubs(self) -> None:
        """For failed blocks: their methods answer the page with a German sentence
        instead of "Unknown method". Only what is really missing after all parts are attached
        (some parts register late in extend())."""
        from .rpc import RpcError
        rpc = getattr(self.app, "rpc", None)
        if rpc is None or not self.failed:
            return
        try:
            known = set(rpc.names())
        except Exception:
            return

        def unavailable(params: dict) -> dict:
            raise RpcError(UNAVAILABLE, "Unavailable")
        for name in self.failed:
            for method in STEP_METHODS.get(name, ()):
                if method not in known:
                    rpc.register(method, unavailable)
                    _log.warning("%s: not available (block \"%s\" has failed)", method, name)

    def _timed(self, name: str, began: float) -> None:
        """Attaching runs in the main loop before the first frame: anything that dawdles there
        delays the start and belongs in after_ready."""
        spent = (time.monotonic() - began) * 1000.0
        self.timings[name] = round(spent, 1)
        if spent >= SLOW_STEP_MS:
            # Without bytecode (test runs with PYTHONDONTWRITEBYTECODE) Python recompiles every
            # module here: that alone costs about 100 ms and is not a finding
            level = _log.info if sys.dont_write_bytecode else _log.warning
            level("Hooking up “%s” took %.0f ms", name, spent)

    @staticmethod
    def _break(name: str) -> None:
        """Test mode only: COUCH_TEST_BREAK=<name>[,<name>…] makes attaching this
        block or part fail. This lets you check that Home starts anyway
        and reports the failure."""
        if not paths.test_mode():
            return
        wanted = [n.strip() for n in os.environ.get("COUCH_TEST_BREAK", "").split(",") if n.strip()]
        if name in wanted:
            raise RuntimeError("COUCH_TEST_BREAK: component “%s” is set to fail" % name)

    def _extend(self) -> None:
        """Attaches the modules wiring_<part>.py. If one is missing, nothing happens; if one raises,
        the rest keeps running (a Home with fewer functions is better than none)."""
        for part in PARTS:
            name = "%s.wiring_%s" % (__package__, part)
            try:
                module = importlib.import_module(name)
            except ModuleNotFoundError as e:
                if e.name == name:
                    continue                # this part does not exist (yet)
                _log.exception("Part %s cannot be loaded", part)
                self.failed.append(part)
                continue
            except Exception:
                _log.exception("Part %s cannot be loaded", part)
                self.failed.append(part)
                continue
            extend = getattr(module, "extend", None)
            if extend is None:
                continue
            began = time.monotonic()
            try:
                self._break(part)
                extend(self)
                _log.info("Part %s attached", part)
            except Exception:
                _log.exception("part %s: extend failed", part)
                self.failed.append(part)
            self._timed("Teil " + part, began)

    def ready(self) -> None:
        """Called by main, once after the ready signal (main loop)."""
        if self._ready_done:
            return
        self._ready_done = True
        for fn in list(self.after_ready):
            try:
                fn()
            except Exception:
                _log.exception("After start: %r", fn)
        if self.failed:
            # make visible instead of hiding
            try:
                self.app.notify.push("Part of the console didn't load",
                                     "Affected: %s. See the log for details."
                                     % ", ".join(self.failed), icon="warn")
            except Exception:
                _log.exception("Notification about failed parts")

    def busy(self) -> list[str]:
        """Sentences of all busy_checks that currently have something to report."""
        out: list[str] = []
        for fn in list(self.busy_checks):
            try:
                text = fn()
            except Exception:
                _log.exception("busy_check %r", fn)
                continue
            if text:
                out.append(str(text))
        return out

    def _bg(self, fn: Callable, *args: Any) -> Any:
        return self.app.background(fn, *args)

    # ============================================================ Settings for the page
    # The "settings" part (settings, sound, performance, sys.state) lives in wiring_settings.py;
    # the methods here only forward there (imported late, so that an error there only hits this
    # block).
    def _ui_settings(self) -> None:
        """What the page itself needs (sounds, motion, text size, clock, background) goes out
        as sys.state.ui on every change. Every setting has exactly one key (E22)."""
        from . import wiring_settings
        wiring_settings.ui_settings(self)

    # ============================================================ Library and images
    def _library(self) -> None:
        """Sources and images (wiring_library.py): creates self.sources (in test mode the
        context only points at the dummy tree, never at the real library), fetches the
        resolver into self.art via _make_art and registers the sources including shortcuts (E25) with the index."""
        from . import wiring_library
        wiring_library.setup(self)
        self._art_rpc()

    def _art_rpc(self) -> None:
        """lib.setArt {id, kind, path} and lib.resetArt {id} (E27): custom image choice per entry.
        Lives in wiring_library.py (which also holds lib.fetchArt, lib.artCandidates, lib.artPreview,
        lib.artBrowse)."""
        from . import wiring_library
        wiring_library.register_art_rpc(self)

    def _make_art(self) -> None:
        """The resolver for images (local sources, network fetch, thumbnails).
        Lives in wiring_art.py."""
        from . import wiring_art
        self.art = wiring_art.make_art(self)

    # ============================================================ Starter
    def _launchers(self) -> None:
        """Register launchers (wiring_launch.py); the LaunchContext is then in self.launch."""
        from . import wiring_launch
        wiring_launch.setup_launchers(self)

    def _refresh_snapshot(self) -> None:
        from . import wiring_launch
        wiring_launch.refresh_snapshot(self)

    # ============================================================ Leistung
    def _perf(self) -> None:
        """PerfService, RPC perf.get / perf.set, per-game frame-rate limit with divisors only (E23)."""
        from . import wiring_settings
        wiring_settings.setup_perf(self)

    def _front_changed(self) -> None:
        """Frame-rate limit and performance display per game apply only while it is in front."""
        from . import wiring_settings
        wiring_settings.front_changed(self)

    def _proc_changed(self, running: Any, what: str) -> None:
        """Register the game resolution per game at start, restore it at the end."""
        from . import wiring_settings
        wiring_settings.proc_changed(self, running, what)

    # ============================================================ Ton
    def _audio(self) -> None:
        """The single AudioService, RPC audio.get / setVolume / setMuted / setSink (own
        worker thread). Observers and TV choice start after the ready signal."""
        from . import wiring_settings
        wiring_settings.setup_audio(self)

    def _audio_changed(self) -> None:
        from . import wiring_settings
        wiring_settings.audio_changed(self)

    # ============================================================ Archive installer
    def _installer(self) -> None:
        # Setup, RPC install.* and the event path live in wiring_install.py. Its
        # extend() then registers the hooks (cleanup after the ready signal, end, busy).
        from . import wiring_install
        wiring_install.setup(self)              # sets self.installer and app.jobs

    def _push_jobs(self) -> None:
        from . import wiring_install
        wiring_install.push_jobs(self)

    # ============================================================ Einstellungen
    def _settings(self) -> None:
        """SettingsTree with deps and deps.extra, RPC settings.categories / page / set / action.
        Results of the areas go to the page unchanged (including error and trial)."""
        from . import wiring_settings
        wiring_settings.setup_settings(self)

    def started(self) -> None:
        """Called by main after the shell has attached its callbacks."""
        from . import wiring_settings
        wiring_settings.started(self)

    # ============================================================ sys.state
    def _state(self) -> None:
        """sys.state: ui, sound, network, HDR (and the installer's jobs)."""
        from . import wiring_settings
        wiring_settings.setup_state(self)

    # ============================================================ Ende
    def stop(self) -> None:
        """At the end of Home (also after a failed start). May be called several times."""
        if self.main.closed.is_set():
            return
        self.main.closed.set()
        for fn in list(self.shutdown_hooks):
            try:
                fn()
            except Exception:
                _log.exception("On shutdown: %r", fn)
        if self.audio is not None:
            try:
                self.audio.stop_watch()
            except Exception:
                _log.exception("End sound observer")
        if self.installer is not None:
            try:
                if self.installer.busy():
                    # brief: the supervisor does not wait long for a Home that is supposed to end.
                    # What is left over, the installer cleans up at the next start.
                    self.installer.shutdown(5.0)
            except Exception:
                _log.exception("End archive installer")


def setup(app: Any) -> Wiring:
    Wiring._break("wiring")         # test mode only: let the whole wiring fail
    wiring = Wiring(app)
    wiring.run()
    app.wiring = wiring
    return wiring
