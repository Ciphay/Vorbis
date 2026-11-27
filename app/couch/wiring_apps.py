"""Apps in Home (E140): detected Flatpaks live, uninstalling, showing Bazaar again. Hooked in via wiring.PARTS.

Request 2026-10-29: "I want Bazaar in the Vorbis OS too; when I install something in it, it should also appear in the vorbis
launcher. ... The tiles should also be movable for sorting and uninstalling etc".

  Live            Gio.FileMonitor per installation (source flatpaks: ctx.flatpak_dirs, in check mode only the
                  dummy tree) on <root>/exports/share/applications; if the folder is missing, on the next existing one
                  up to the parent folder of <root>, until it appears. Debounced (DEBOUNCE_S), then the
                  library re-reads (wiring_library.rescan, the page receives lib.changed). Bazaar installs while
                  it is open: the tile appears or goes without a restart.
  Uninstalling    lib.get names for every tile with a Flatpak behind it (detected ones and the fixed YouTube, Kodi,
                  Jellyfin, Moonlight, Discord, Chrome) the action uninstall {flatpak}. RPC apps.uninstall {id} ->
                  {ok, message} in the worker thread: `flatpak uninstall --noninteractive -y --user|--system <id>`, only
                  exactly this ID and only in the installation it launches from; never --delete-data, never
                  runtimes, never --unused. Not while it is running (not elsewhere either, flatpak ps). Without
                  a password: --noninteractive keeps flatpak from asking (Polkit without a prompt, e.g. via a rule for
                  wheel), a session of its own without a terminal (setsid) likewise; if the system demands a login, it
                  aborts with one sentence (SAFETY 13). Afterwards the library re-reads. Check mode: never the real flatpak,
                  only the dummy from COUCH_FLATPAK_UNINSTALL (fake-..., tools/fake-flatpak-uninstall; like the
                  setup takes its own from COUCH_SETUP_FLATPAK), otherwise just a line in writes.log.
  Bazaar          If Bazaar keeps running without a window (service after closing), the tile starts it once more with
                  the app's environment (Shell.reveal, like Discord E139); bazaar-daemon passes that on to the running
                  one. Unconfirmed on the device.

E141 (request 2026-10-30):
  App Store off   "When I close it, it should be quit; only if a download or update is running should it ask
                  first". As long as Bazaar runs, the part checks every POLL_S (main loop): if it already had a
                  window (app.visible) and has had none for WINDOW_GONE_S (X, "Quit Bazaar"; the service would stay
                  without a window), it is ended via the normal path (Shell.close_app: politely, after the grace period SIGKILL
                  to the tree of its own reaper; never by name). Not shortly after the start (never had a window yet) and after
                  showing (reveal, REVEAL_GRACE_S). If a Flatpak transfer is running (flatpaklock: lock on
                  repo/.lock of an installation or revokefs-fuse), it waits until none has been seen for QUIET_S
                  (pauses between two steps of a transfer), and then ends it without a window.
                  Shell.close_guards[app:bazaar]: with a running transfer app.close (page: app.closeNote) and
                  PS + Options only ask afterwards; busy_checks: power on/off, restart and handover name the transfer.
  Hidden          hidden_apps()/show_app() for Settings > Apps > Hidden apps (settings/apps.py): apps
                  of the library with meta.hidden (lib.hide) and the page's tiles from home-order.json (wiring_home)
  Claude Code     "Add a switch so Claude Code starts after a restart and loads the last conversation":
                  with claude.autostart once per session after the ready signal or the first read, only with the
                  tile (claude installed), not if it is already running: Shell.launch_background(app:claude) with
                  COUCH_TERM_RUN=continue (bin/couch-terminal then starts `claude --continue` without a selection in the
                  home folder; the child does not inherit the traits of a Claude session, as since E72). Check mode: never the
                  real claude (the part only starts via the shell, a dummy in tests).
"""
from __future__ import annotations

import os
import threading
import time
from typing import Any

from . import flatpaklock, log, paths, system
from .library import flatpaks

_log = log.get("wiring.apps")

DEBOUNCE_S = 2.0
UNINSTALL_TIMEOUT_S = 300.0
REVEAL_WAIT_S = 30.0
BAZAAR_ID = "app:bazaar"
EMU_PREFIX = "app:emu-"
# E141: quit the App Store on closing
POLL_S = 2.0                # tick while the App Store is running
WINDOW_GONE_S = 4.0         # this long without a window before it is ended (a dialog replaces the window only briefly)
REVEAL_GRACE_S = 20.0       # after showing (reveal): its window may still stay absent this long
QUIET_S = 6.0               # this long without a lock until a transfer counts as finished
TEXT_BAZAAR_BUSY = "A download or update is running in the App Store. Closing it cancels it."
TEXT_BAZAAR_POWER = "A download or update is running in the App Store."   # power on/off already names it under "closed"
# E141: Claude Code mitstarten
CLAUDE_ID = "app:claude"
CLAUDE_ENV = {"COUCH_TERM_RUN": "continue"}     # start mode of bin/couch-terminal (terminal/window.py)
DEFAULTS = {"claude.autostart": False}         # like settings/apps.py DEFAULTS and config.DEFAULTS
# E141: tiles of the page that know "Hide" via home-order.json (wiring_home.TILES): name and row
TILE_TITLES = {"sys:files": ("Files", "apps"), "sys:gallery": ("Media Gallery", "media")}
TEXT_GONE = "This app no longer exists."
TEXT_NOT_FLATPAK = "This app can't be uninstalled here."
TEXT_BUSY = "An app is already being uninstalled. Wait until that is done."
TEXT_RUNNING = "Close “%s” first, then it can be uninstalled."
TEXT_RUNNING_ELSEWHERE = "“%s” is running somewhere else right now, for example on the desktop. Close it there first."
TEXT_UNCHECKED = "Couldn't check whether “%s” is running somewhere else right now. Try again in a moment."
TEXT_NOT_INSTALLED = "“%s” is no longer installed."
TEXT_DONE = "“%s” was uninstalled."
TEXT_DONE_OTHER = "“%s” was uninstalled. It is still present in the other Flatpak installation."
TEXT_NO_AUTH = ("Permission to uninstall “%s” from the system installation is missing, and the Vorbis OS never "
                "asks for a password. Uninstall it in Desktop Mode, for example in Bazaar.")
TEXT_TIMEOUT = "Uninstalling “%s” took too long and was cancelled."
TEXT_FAILED = "“%s” could not be uninstalled: %s"
TEXT_NO_FAKE = "The Flatpak mock is missing in test mode."
TEXT_BUSY_CHECK = "“%s” is being uninstalled right now."
# Words by which flatpak (language C) reports a missing permission
_AUTH_WORDS = ("not allowed", "not authorized", "authoriz", "authentication", "polkit", "permission denied")


def flatpak_of(entry: Any) -> str:
    """The Flatpak ID behind a tile that can be uninstalled, otherwise "" (E140): detected Flatpaks and
    fixed apps that start a Flatpak (YouTube, Kodi, Jellyfin, Moonlight, Discord, Chrome as "Browser"). Not the
    hidden emulator entries app:emu-* (the setup manages those)."""
    detail = getattr(entry, "detail", None)
    app_id = detail.get("flatpak") if isinstance(detail, dict) else None
    if not flatpaks.valid_id(app_id):
        return ""
    source = getattr(entry, "source", "")
    if source == "flatpak":
        return app_id
    if source == "app" and detail.get("launcher") == "flatpak" and not str(entry.id).startswith(EMU_PREFIX) \
            and not getattr(entry, "hidden", False):
        return app_id
    return ""


def uninstall_argv(app_id: str, installation: str) -> list | None:
    """The one allowed command (SAFETY 13, E140). None for anything that does not match exactly."""
    if not flatpaks.valid_id(app_id) or installation not in ("user", "system"):
        return None
    return ["flatpak", "uninstall", "--noninteractive", "-y", "--" + installation, app_id]


def fake_tool() -> str | None:
    """Check mode: the dummy from COUCH_FLATPAK_UNINSTALL (file name fake-...), otherwise none."""
    fake = os.environ.get("COUCH_FLATPAK_UNINSTALL") or ""
    if fake and os.path.basename(fake).startswith("fake-") and os.access(fake, os.X_OK):
        return fake
    return None


def failure_text(title: str, output: str) -> str:
    low = (output or "").lower()
    if any(word in low for word in _AUTH_WORDS):
        return TEXT_NO_AUTH % title
    lines = [line.strip() for line in (output or "").splitlines() if line.strip()]
    last = lines[-1] if lines else "unknown error"
    return TEXT_FAILED % (title, last[:200])


class AppsPart:
    def __init__(self, wiring: Any):
        self.wiring = wiring
        self.app = wiring.app
        self._lock = threading.Lock()
        self._busy = ""                         # title of the app currently being uninstalled
        self._monitors: dict[str, tuple] = {}   # root -> (watched folder, Gio.FileMonitor)
        self._timer: threading.Timer | None = None
        self._stopped = False
        # E141: App Store
        self._bazaar_timer: Any = 0
        self._gone_since: float | None = None   # since when it has had no window
        self._revealed_at = -1e9                # zuletzt gezeigt (reveal)
        self._busy_at: float | None = None      # last time a transfer was seen
        self._waiting_said = False
        # E141: Claude Code
        self._claude_done = False

    # ------------------------------------------------------------ Hilfen
    def ctx(self) -> Any:
        return getattr(self.wiring, "sources", None)

    def roots(self) -> list:
        ctx = self.ctx()
        return list(getattr(ctx, "flatpak_dirs", None) or [])

    def rescan(self) -> None:
        fn = getattr(self.wiring, "apps_rescan", None)
        if fn is not None:
            fn()
            return
        from . import wiring_library
        try:
            wiring_library.rescan(self.app)
        except Exception:
            _log.exception("Re-read the library")

    def main_call(self, fn: Any, *args: Any) -> Any:
        main = getattr(self.wiring, "main", None)
        return main.call(fn, *args) if main is not None else fn(*args)

    # ------------------------------------------------------------ Live
    @staticmethod
    def chain(root: str) -> list:
        """Folders from <root>/exports/share/applications upwards to the parent folder of <root>."""
        target = os.path.join(root, "exports", "share", "applications")
        return [target, os.path.dirname(target), os.path.join(root, "exports"), root, os.path.dirname(root)]

    def watch(self) -> None:
        """Create the watcher or move it to a deeper folder. Main loop."""
        for root in self.roots():
            self._arm(root)

    def _arm(self, root: str) -> None:
        if self._stopped:
            return
        path = next((p for p in self.chain(root) if os.path.isdir(p)), None)
        old = self._monitors.get(root)
        if old is not None and old[0] == path:
            return
        if old is not None:
            old[1].cancel()
            self._monitors.pop(root, None)
        if path is None:
            return
        try:
            from gi.repository import Gio
            monitor = Gio.File.new_for_path(path).monitor_directory(Gio.FileMonitorFlags.NONE, None)
        except Exception as e:  # noqa: BLE001 (GLib.Error)
            _log.warning("Flatpaks: cannot watch %s: %s", path, e)
            return
        monitor.connect("changed", lambda *_args, r=root: self._changed(r))
        self._monitors[root] = (path, monitor)
        _log.info("Flatpaks: beobachte %s", path)

    def _changed(self, root: str) -> None:
        """Something changed in the watched folder. Main loop."""
        before = self._monitors.get(root, (None,))[0]
        self._arm(root)
        target = self.chain(root)[0]
        now = self._monitors.get(root, (None,))[0]
        if before == target or now == target:
            self.later()

    def later(self) -> None:
        """Re-read debounced: an installation writes several files one after the other."""
        with self._lock:
            if self._timer is not None:
                self._timer.cancel()
            if self._stopped:
                return
            self._timer = threading.Timer(DEBOUNCE_S, self._fire)
            self._timer.daemon = True
            self._timer.start()

    def _fire(self) -> None:
        with self._lock:
            self._timer = None
        if not self._stopped:
            _log.info("Flatpaks changed, re-reading the library")
            self.rescan()

    def stop(self) -> None:
        self._stopped = True
        self._unwatch_bazaar()
        with self._lock:
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None
        for _path, monitor in self._monitors.values():
            try:
                monitor.cancel()
            except Exception:  # noqa: BLE001
                pass
        self._monitors.clear()

    # ------------------------------------------------------------ lib.get
    def detail_hook(self, entry: Any, out: dict) -> None:
        """"Uninstall" at the end of the options menu of every tile with a Flatpak behind it (main loop)."""
        app_id = flatpak_of(entry)
        actions = out.get("actions")
        if not app_id or not getattr(entry, "installed", False) or not isinstance(actions, list):
            return
        if any(isinstance(a, dict) and a.get("id") in ("uninstall", "delete") for a in actions):
            return
        actions.append({"id": "uninstall", "label": "Uninstall", "flatpak": app_id})

    # ------------------------------------------------------------ Deinstallieren
    def busy_text(self) -> str | None:
        return TEXT_BUSY_CHECK % self._busy if self._busy else None

    def uninstall_rpc(self, params: dict) -> Any:
        entry_id = str((params or {}).get("id") or "")
        run = getattr(self.wiring, "_bg", None) or self.app.background
        return run(self.uninstall, entry_id)

    def uninstall(self, entry_id: str) -> dict:
        """apps.uninstall in the worker thread. Does not raise."""
        entry = self.main_call(self.app.library.get, entry_id) if entry_id else None
        if entry is None:
            return {"ok": False, "message": TEXT_GONE}
        app_id = flatpak_of(entry)
        if not app_id:
            return {"ok": False, "message": TEXT_NOT_FLATPAK}
        title = str(entry.title or app_id)
        with self._lock:
            if self._busy:
                return {"ok": False, "message": TEXT_BUSY}
            self._busy = title
        try:
            return self._uninstall(entry_id, app_id, title)
        except Exception:
            _log.exception("Uninstalling %s", app_id)
            return {"ok": False, "message": TEXT_FAILED % (title, "unexpected error")}
        finally:
            with self._lock:
                self._busy = ""

    def _uninstall(self, entry_id: str, app_id: str, title: str) -> dict:
        procs = getattr(self.app, "procs", None)
        if procs is not None and self.main_call(procs.by_entry, entry_id) is not None:
            return {"ok": False, "message": TEXT_RUNNING % title}
        ctx = self.ctx()
        where = flatpaks.installed_in(ctx, app_id) if ctx is not None else []
        if not where:
            self.rescan()
            return {"ok": True, "message": TEXT_NOT_INSTALLED % title}
        elsewhere = self.running_elsewhere(app_id)
        if elsewhere is None:                   # flatpak ps failed: when in doubt, no (SAFETY 13, E140)
            return {"ok": False, "message": TEXT_UNCHECKED % title}
        if elsewhere:
            return {"ok": False, "message": TEXT_RUNNING_ELSEWHERE % title}
        installation = where[0]                 # the one the tile launches from (user before system)
        argv = uninstall_argv(app_id, installation)
        if argv is None:
            return {"ok": False, "message": TEXT_NOT_FLATPAK}
        _log.info("Deinstalliere %s (%s, %s)", app_id, installation, title)
        code, output = self.run(argv)
        if code is None:
            return {"ok": False, "message": TEXT_NO_FAKE}
        left = flatpaks.installed_in(ctx, app_id)
        self.rescan()
        if installation in left:
            # What counts is what is on disk afterwards, not the return value alone
            _log.warning("flatpak uninstall %s: %s %s", app_id, code, (output or "").strip()[-400:])
            if code == 124:
                return {"ok": False, "message": TEXT_TIMEOUT % title}
            return {"ok": False, "message": failure_text(title, output or "It is still installed afterwards.")}
        return {"ok": True, "message": (TEXT_DONE_OTHER if left else TEXT_DONE) % title}

    def run(self, argv: list) -> tuple:
        """(return value, output); (None, "") in check mode without a dummy. Blocking."""
        env = dict(os.environ, LC_ALL="C.UTF-8", LANG="C.UTF-8")
        if paths.test_mode():
            fake = fake_tool()
            if fake is None:
                system.record_write(argv, "E140 uninstall (no mock)")
                return None, ""
            result = system.run_read([fake, *argv[1:]], timeout=60, env=env)
        else:
            result = system.run_write(argv, timeout=UNINSTALL_TIMEOUT_S, env=env, note="E140 uninstall",
                                      new_session=True)
        return result.returncode, (result.stdout or "") + (result.stderr or "")

    def running_elsewhere(self, app_id: str) -> bool | None:
        """Does the app run outside Vorbis OS (flatpak ps, read only)? None if that could not be checked
        (flatpak ps fails or hangs). In check mode never asked."""
        if paths.test_mode():
            return False
        from types import SimpleNamespace

        from . import wiring as wiring_mod
        from .launch import flatpak as launch_flatpak
        rows = launch_flatpak.running(SimpleNamespace(run_read=wiring_mod.read3), app_id)
        return None if rows is None else bool(rows)

    # ------------------------------------------------------------ Bazaar
    def reveal(self, app: Any) -> None:
        """Bazaar without a window: start the same program once more (main loop, like wiring_discord.reveal)."""
        self._revealed_at = self._now()          # E141: do not end it until the window comes
        argv = list(getattr(app.spec, "argv", None) or [])
        if not argv:
            return
        try:
            display = self.app.gs.game_display()
        except Exception as e:  # noqa: BLE001
            _log.warning("Showing Bazaar: no display (%s)", e)
            return
        from .proc import manager
        env = manager.build_env(getattr(self.app, "session_env", {}) or {}, app.spec, display, app.app_id)
        exe = manager.find_executable(argv[0], env, app.spec.cwd)
        if exe is None or (paths.test_mode() and not manager.test_mode_allows(exe)):
            _log.info("Showing Bazaar: %s is not started", argv[0])
            return
        spawn = getattr(self.wiring, "apps_spawn", None) or self._spawn
        threading.Thread(target=spawn, args=([exe, *argv[1:]], env, app.spec.cwd), name="bazaar-show",
                         daemon=True).start()

    def _spawn(self, argv: list, env: dict, cwd: Any) -> None:
        import subprocess
        from . import wiring as wiring_mod
        try:
            proc = wiring_mod._popen_bound(argv, env=env, cwd=cwd or None, stdin=subprocess.DEVNULL,
                                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                           start_new_session=True)
        except OSError as e:
            _log.warning("Show Bazaar: %s", e)
            return
        try:
            proc.wait(timeout=REVEAL_WAIT_S)
        except subprocess.TimeoutExpired:
            # Do not end it: if the first one is gone meanwhile, this start is the real Bazaar
            _log.warning("Showing Bazaar: the second start does not end by itself, it keeps running")

    # ------------------------------------------------------------ Quitting the App Store on closing (E141)
    @staticmethod
    def _now() -> float:
        return time.monotonic()

    def bazaar(self) -> Any:
        procs = getattr(self.app, "procs", None)
        return procs.by_entry(BAZAAR_ID) if procs is not None else None

    def transfer_now(self) -> bool:
        """Is a Flatpak transfer running right now? Read only (flatpaklock); in check mode only the dummy tree."""
        fn = getattr(self.wiring, "apps_transfer", None)            # Tests
        if callable(fn):
            return bool(fn())
        ctx = self.ctx()
        home = getattr(ctx, "home", None) or paths.home()
        try:
            return flatpaklock.transfer_running(self.roots(), home)
        except Exception:
            _log.exception("Checking the Flatpak transfer")
            return False

    def transfer(self) -> bool:
        """Like transfer_now, but with a trailing period: a transfer only counts as finished QUIET_S after the last lock
        (between two steps of an update the lock can briefly be free)."""
        now = self._now()
        if self.transfer_now():
            self._busy_at = now
            return True
        return self._busy_at is not None and now - self._busy_at < QUIET_S

    def close_guard(self, app: Any) -> str | None:
        """Shell.close_guards: what an explicit closing of the App Store would abort right now (main loop)."""
        return TEXT_BAZAAR_BUSY if self.transfer() else None

    def bazaar_busy_text(self) -> str | None:
        """busy_checks (power on/off, restart, handover): only while the App Store is running and something is transferring."""
        if self.main_call(self.bazaar) is None:
            return None
        return TEXT_BAZAAR_POWER if self.transfer() else None

    def _has_window(self, app: Any) -> bool:
        try:
            return app.app_id in set(self.app.gs.focusable_apps())
        except Exception:
            return True                         # when in doubt: do not end it

    def bazaar_tick(self) -> None:
        """Look once (main loop): window closed and nothing more to transfer -> end it."""
        app = self.bazaar()
        if app is None or getattr(app, "closing", False) or getattr(app, "exited", False):
            return
        busy = self.transfer()                  # even with a window: the confirmation and power on/off know about it then
        if self._has_window(app):
            self._gone_since = None
            self._waiting_said = False
            return
        if not getattr(app, "visible", False):
            return                              # shortly after the start: never had a window yet
        now = self._now()
        if self._gone_since is None:
            self._gone_since = now
        if now - self._gone_since < WINDOW_GONE_S or now - self._revealed_at < REVEAL_GRACE_S:
            return
        if busy:
            if not self._waiting_said:
                self._waiting_said = True
                _log.info("App Store without a window, a transfer is running: it keeps running until it is done")
            return
        shell = getattr(self.app, "shell", None)
        if shell is None:
            return
        _log.info("App Store has no window any more and transfers nothing: it is ended")
        try:
            shell.close_app(app)
        except Exception:
            _log.exception("End App Store")

    def on_proc(self, app: Any, event: str) -> None:
        """Process manager (main loop): as long as the App Store runs, the part checks."""
        if getattr(app, "entry_id", "") != BAZAAR_ID:
            return
        if event == "started":
            self._gone_since = None
            self._busy_at = None
            self._waiting_said = False
            self._watch_bazaar()
        elif event == "exited":
            self._gone_since = None
            self._busy_at = None
            self._unwatch_bazaar()

    def _watch_bazaar(self) -> None:
        if self._bazaar_timer or self._stopped:
            return
        every = getattr(self.wiring, "apps_every", None)            # tests: own tick
        if callable(every):
            self._bazaar_timer = every(POLL_S, self._bazaar_fire) or 1
            return
        if getattr(self.wiring, "main", None) is None:
            return                              # without a main loop no tick (tests call bazaar_tick themselves)
        from gi.repository import GLib
        self._bazaar_timer = GLib.timeout_add(int(POLL_S * 1000), self._bazaar_fire)

    def _bazaar_fire(self) -> bool:
        try:
            self.bazaar_tick()
        except Exception:
            _log.exception("App Store nachsehen")
        if self._stopped or self.bazaar() is None:
            self._bazaar_timer = 0
            return False
        return True

    def _unwatch_bazaar(self) -> None:
        timer, self._bazaar_timer = self._bazaar_timer, 0
        # GLib hands out sources from 1; the placeholder "or 1" of the tests only occurs with apps_every
        if isinstance(timer, int) and timer > 0 and getattr(self.wiring, "apps_every", None) is None:
            try:
                from gi.repository import GLib
                GLib.source_remove(timer)
            except Exception:  # noqa: BLE001 (schon abgelaufen)
                pass

    # ------------------------------------------------------------ Ausgeblendete Apps (E141)
    def hidden_apps(self) -> list[dict]:
        """Einstellungen › Apps › Ausgeblendete Apps: [{id, title, row}] (Arbeits-Thread)."""
        from . import wiring_home
        from .library import describe

        def collect() -> list[dict]:
            out = []
            library = getattr(self.app, "library", None)
            fn = getattr(library, "hidden_by_user", None)
            for e in (fn("app") if callable(fn) else []):
                if e.id in describe.NOT_HIDEABLE or str(e.id).startswith(EMU_PREFIX):
                    continue
                tags = e.tags if isinstance(e.tags, list) else []
                row = "media" if "media-row" in tags else "games" if "games-row" in tags else "apps"
                out.append({"id": e.id, "title": e.title, "row": row})
            return out
        items = self.main_call(collect)
        for tile in wiring_home.read_orders()[wiring_home.HIDDEN]:
            title, row = TILE_TITLES.get(tile, (tile, "apps"))
            items.append({"id": tile, "title": title, "row": row})
        return items

    def show_app(self, entry_id: str) -> str:
        """"Show again": lib.hide false or show the page's tile again. Returns the title; KeyError
        if it does not exist (any more)."""
        from . import wiring_home
        if entry_id in TILE_TITLES:
            wiring_home.set_tile_hidden(entry_id, False)
            changed = getattr(self.wiring, "home_changed", None)
            if callable(changed):
                self.main_call(changed)
            _log.info("Tile %s shown again", entry_id)
            return TILE_TITLES[entry_id][0]

        def show() -> str:
            library = self.app.library
            entry = library.get(entry_id)
            if entry is None or entry.kind != "app":
                raise KeyError(entry_id)
            library.set_hidden(entry_id, False)
            return entry.title
        title = self.main_call(show)
        _log.info("%s shown again", entry_id)
        return title

    # ------------------------------------------------------------ Claude Code mitstarten (E141)
    def _config(self) -> Any:
        return getattr(self.wiring, "config", None) or getattr(self.app, "config", None)

    def after_ready(self) -> None:
        library = getattr(self.app, "library", None)
        pending = getattr(library, "first_scan_pending", lambda: None)()
        if pending is not None and hasattr(pending, "add_done_callback"):
            main = getattr(self.wiring, "main", None)
            pending.add_done_callback(lambda _f: main.post(self.claude_autostart) if main is not None
                                      else self.claude_autostart())
        else:
            self.claude_autostart()

    def claude_autostart(self) -> None:
        """Once per session: switch on, tile there (claude installed), not running -> in the background with
        "continue". Main loop."""
        if self._claude_done:
            return
        config = self._config()
        if config is None or config.get("claude.autostart", False) is not True:
            return
        library = getattr(self.app, "library", None)
        entry = library.get(CLAUDE_ID) if library is not None else None
        if entry is None or not getattr(entry, "installed", False):
            _log.info("Starting Claude Code along: no tile (claude not installed)")
            return
        procs = getattr(self.app, "procs", None)
        if procs is not None and procs.by_entry(CLAUDE_ID) is not None:
            self._claude_done = True            # already running (via the tile or adopted)
            return
        shell = getattr(self.app, "shell", None)
        if shell is None or not hasattr(shell, "launch_background"):
            return
        self._claude_done = True
        _log.info("Claude Code starts with Vorbis OS (last conversation)")
        work = shell.launch_background(CLAUDE_ID, (), env=dict(CLAUDE_ENV))
        add = getattr(work, "add_done_callback", None)
        if callable(add):
            add(self._claude_started)

    def start_claude(self) -> str:
        """E143: Turning the switch on starts Claude Code right away (settings worker thread). "started",
        "running" (already running) or "missing" (no tile, no shell)."""
        def run() -> str:
            library = getattr(self.app, "library", None)
            entry = library.get(CLAUDE_ID) if library is not None else None
            if entry is None or not getattr(entry, "installed", False):
                return "missing"
            procs = getattr(self.app, "procs", None)
            if procs is not None and procs.by_entry(CLAUDE_ID) is not None:
                self._claude_done = True
                return "running"
            shell = getattr(self.app, "shell", None)
            if shell is None or not hasattr(shell, "launch_background"):
                return "missing"
            self._claude_done = True            # no second start after the first read
            _log.info("Claude Code starts (switch turned on, last conversation)")
            work = shell.launch_background(CLAUDE_ID, (), env=dict(CLAUDE_ENV))
            add = getattr(work, "add_done_callback", None)
            if callable(add):
                add(self._claude_started)
            return "started"
        return self.main_call(run)

    @staticmethod
    def _claude_started(work: Any) -> None:
        try:
            work.result()
        except Exception as e:  # noqa: BLE001
            _log.warning("Claude Code in the background: %s", getattr(e, "message", e))


def extend(wiring: Any) -> None:
    app = wiring.app
    part = AppsPart(wiring)
    wiring.apps_part = part
    app.rpc.register("apps.uninstall", part.uninstall_rpc)
    hooks = getattr(getattr(app, "library", None), "detail_hooks", None)
    if isinstance(hooks, list):
        hooks.append(part.detail_hook)
    if isinstance(getattr(wiring, "busy_checks", None), list):
        wiring.busy_checks.append(part.busy_text)
    reveal = getattr(getattr(app, "shell", None), "reveal", None)
    if isinstance(reveal, dict):
        reveal[BAZAAR_ID] = part.reveal
    guards = getattr(getattr(app, "shell", None), "close_guards", None)
    if isinstance(guards, dict):
        guards[BAZAAR_ID] = part.close_guard                     # E141
    if isinstance(getattr(wiring, "busy_checks", None), list):
        wiring.busy_checks.append(part.bazaar_busy_text)
    procs = getattr(app, "procs", None)
    if procs is not None and hasattr(procs, "on_change"):
        procs.on_change(part.on_proc)
    add = getattr(getattr(app, "config", None), "add_defaults", None)
    if callable(add):
        add(dict(DEFAULTS))
    if isinstance(getattr(wiring, "after_ready", None), list):
        wiring.after_ready.append(part.after_ready)
    if isinstance(getattr(wiring, "shutdown_hooks", None), list):
        wiring.shutdown_hooks.append(part.stop)
    main = getattr(wiring, "main", None)
    if main is not None:
        main.post(part.watch)
    else:
        part.watch()
    if part.bazaar() is not None:               # adopted after a restart of Home: keep checking
        part._watch_bazaar()
