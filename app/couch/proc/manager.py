"""AppManager: launched apps as children of a reaper (blueprint 4.5, E3 to E5).

Every app runs as `reaper SteamLaunch AppId=<id> -- <command>` on Xwayland 1. Everything
that belongs to it is a descendant of its reaper; freezing and terminating work only through
that (proc/tree.py), never by name, cgroups or foreign process groups.

Nothing here blocks the main loop: a pidfd reports the end of an app, and the stages
of shutting down run on timers. The only exception is shutdown(), which waits at most
COUCH_KILL_GRACE + 2 seconds; it is meant only for a hard process exit without a running
main loop. The shell closes apps via close() before power-off and handover.

Events go to on_change(fn(app, event)): "started" (after launch has returned, never
from inside launch), "visible", "frozen", "thawed", "exited" (app.exit_code, app.runtime;
runtime does not count the time the app was frozen).
"""
from __future__ import annotations

import json
import os
import select
import shutil
import signal
import subprocess
import time
from dataclasses import asdict, dataclass, field, fields
from typing import Any, Callable

import gi

gi.require_version("GLib", "2.0")
from gi.repository import GLib  # noqa: E402

from .. import APP_ID_BASE, jsontext, log, paths, system  # noqa: E402
from ..launch.spec import STEAM_LEFTOVERS, LaunchError, LaunchSpec, strip_env  # noqa: E402
from . import tree  # noqa: E402

try:                                    # GLib.unix_fd_add_full is deprecated in newer PyGObject
    gi.require_version("GLibUnix", "2.0")
    from gi.repository import GLibUnix
    _fd_add = GLibUnix.fd_add_full
except (ValueError, ImportError, AttributeError):
    _fd_add = GLib.unix_fd_add_full

_log = log.get("proc")

APP_ID_MAX = 0x7FFFFFFF
KILL_GRACE = 8.0            # seconds between the polite request and SIGKILL (E5)
POLITE_FOLLOWUP = 2.0       # after a polite_stop command: how long until the follow-up SIGTERM
POLITE_POLL = 0.05          # interval at which the end of the polite_stop command is checked
POLITE_PATIENCE = 0.75      # share of the grace period a still-running polite_stop command gets
POLITE_NOTHING = 3          # return value "found nothing to terminate" (couch-flatpak-stop, couch-desktop --logout)
LAST_RESORT = 1.7           # after SIGKILL to the descendants: then the reaper is hit as well
FREEZE_RECHECKS = (0.25, 1.0)
# Heartbeat (E137): games that talk to the DualSense themselves drop it when they have heard nothing
# from it for more than about 8 s (Alan Wake 2, The Last of Us; measured 2026-10-28: never up to 7.6 s,
# always from 8-9 s). When frozen they see exactly this gap after resuming. So while they are frozen,
# they run for HEARTBEAT_RUN seconds every HEARTBEAT_EVERY seconds (about 0.6 % of the time);
# their sound is muted for that period (wiring_settings.freeze_audio).
HEARTBEAT_EVERY = 5.0
HEARTBEAT_RUN = 0.03
HEARTBEAT_VENDOR = "054C"   # Sony: DualSense, DualSense Edge, DualShock 4

# Remove from the session environment before an app starts (03 section 5.3, 01 8.2 d):
# leftovers of a Steam or Lutris parent process (same list as in the launchers, spec.py)
# tip Proton into Steam mode, the session's IM/cursor variables only apply to Steam,
# MANGOHUD is managed by the session itself. "*" = pattern (spec.strip_env).
# ENABLE_GAMESCOPE_WSI, GAMESCOPE_WAYLAND_DISPLAY, QT_QPA_PLATFORM, DXVK_HDR stay;
# the home's DISABLE_GAMESCOPE_WSI does not (the desktop app sets it explicitly via spec.env).
SCRUB = STEAM_LEFTOVERS + (
    "LUTRIS_*",
    "GTK_IM_MODULE", "QT_IM_MODULE", "XCURSOR_THEME", "XCURSOR_SCALE",
    "MANGOHUD", "SRT_URLOPEN_PREFER_STEAM",
    "DISABLE_GAMESCOPE_WSI",            # couch-home sets this for itself only; games need the layer (HDR)
    "GSK_RENDERER", "WEBKIT_FORCE_VBLANK_TIMER",   # likewise (experiments and the UI's frame timer, respectively)
    "COUCH_SESSION_ENV", "COUCH_LOG_FILE",
)
# Set only by the AppManager itself; spec.env cannot override them either. WAYLAND_DISPLAY:
# apps speak X11 on Xwayland 1, and in tests the variable points to the user's desktop.
RESERVED = ("WAYLAND_DISPLAY", "DISPLAY", "COUCH_APP_ID", "COUCH_ENTRY_ID",
            "COUCH_PRELAUNCH", "COUCH_PRELAUNCH_TIMEOUT")

# In test mode only dummies are launched (SAFETY 12). These names are harmless building blocks for that.
_TEST_HARMLESS = frozenset({"sleep", "true", "false", "sh", "bash", "env", "python3",
                            "cat", "echo", "touch", "printf",
                            "couch-aurelia-game"})


def kill_grace() -> float:
    try:
        return max(0.0, float(os.environ.get("COUCH_KILL_GRACE", "") or KILL_GRACE))
    except ValueError:
        return KILL_GRACE


def build_env(session_env: dict, spec: LaunchSpec, display: str, app_id: int) -> dict[str, str]:
    """Environment of an app: cleaned session environment, minus spec.unset, plus spec.env.

    spec.unset acts on the inherited environment, names with "*" as patterns (like SCRUB; previously
    literal only here, E99); whatever spec.env sets explicitly wins.
    """
    kept = strip_env(session_env, SCRUB + tuple(spec.unset or ()))
    env: dict[str, str] = {str(key): str(value) for key, value in kept.items()}
    for key, value in (spec.env or {}).items():
        if value is None:
            env.pop(str(key), None)
        else:
            env[str(key)] = str(value)
    for key in RESERVED:
        env.pop(key, None)
    if "XDG_SESSION_TYPE" not in (spec.env or {}):
        # The real session exports x11 (gamescope-session-plus). If this says "wayland" (shell
        # of a desktop, test run), Electron programs pick Wayland and exit immediately.
        env["XDG_SESSION_TYPE"] = "x11"
    env["DISPLAY"] = display
    env["COUCH_APP_ID"] = str(app_id)
    env["COUCH_ENTRY_ID"] = spec.entry_id
    return env


def _tuning_game_on() -> bool:
    """Vorbis OS: `vorbis-tune enabled game` says whether the game part is on; without vorbis-tune it counts as on."""
    if shutil.which("vorbis-tune") is None:
        return True
    try:
        return subprocess.run(["vorbis-tune", "enabled", "game"], capture_output=True, timeout=3).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return True


def with_gamemode(argv: list, env: dict, part_on: Callable[[], bool] = _tuning_game_on) -> list:
    """argv under gamemoderun when it is installed, the game part of the tuning is on and VORBIS_NO_GAMEMODE is not 1."""
    if env.get("VORBIS_NO_GAMEMODE") == "1" or os.path.basename(argv[0]) == "gamemoderun":
        return argv
    exe = shutil.which("gamemoderun", path=env.get("PATH"))
    if exe is None or not part_on():
        return argv
    return [exe, *argv]


def find_executable(name: str, env: dict, cwd: str | None) -> str | None:
    if os.sep in name:
        path = name if os.path.isabs(name) else os.path.join(cwd or os.getcwd(), name)
        return path if os.path.isfile(path) and os.access(path, os.X_OK) else None
    return shutil.which(name, path=env.get("PATH") or os.defpath)


def test_mode_allows(exe: str) -> bool:
    """May this program run in test mode? Only dummies: name starts with "fake-",
    lies (after resolving all links) under COUCH_TEST_ROOT or in the test world
    COUCH_FIXTURES, is a harmless building block or is listed in COUCH_TEST_ALLOW_EXEC (names
    or paths separated by ":"). A link from the test world to a real program does not
    count: the resolved path is what gets compared."""
    base = os.path.basename(exe)
    if base.startswith("fake-") or base in _TEST_HARMLESS:
        return True
    real = os.path.realpath(exe)
    roots = [r for r in (paths.test_root(), paths.fixtures_dir()) if r]
    if roots and paths.is_under(real, roots):
        return True
    for item in os.environ.get("COUCH_TEST_ALLOW_EXEC", "").split(":"):
        if item and (item == base or os.path.realpath(item) == real):
            return True
    return False


def _spec_from_dict(raw: Any, entry_id: str) -> LaunchSpec:
    """LaunchSpec from running.json; unknown fields (other version) are dropped."""
    known = {f.name for f in fields(LaunchSpec)}
    data = {k: v for k, v in raw.items() if k in known} if isinstance(raw, dict) else {}
    data["entry_id"] = entry_id
    data.setdefault("argv", [])
    try:
        return LaunchSpec(**data)
    except TypeError:
        return LaunchSpec(entry_id=entry_id, argv=[])


@dataclass(eq=False)
class RunningApp:
    """A running app (interfaces.RunningApp). After "exited" it is for reference only."""
    app_id: int
    entry_id: str
    reaper_pid: int
    started: float                      # start time (time.time)
    spec: LaunchSpec
    frozen: bool = False
    visible: bool = False               # already had a window in GAMESCOPE_FOCUSABLE_APPS
    reaper_starttime: int = 0           # unique together with the PID (PID reuse)
    closing: bool = False               # close() or kill() is in progress
    exited: bool = False
    exit_code: int | None = None        # None for adopted apps (not our child)
    runtime: float = 0.0                # seconds, set on "exited"; excluding the frozen time
    frozen_total: float = 0.0           # seconds the app has been frozen so far
    frozen_since: float = 0.0           # time the current freeze began, 0 = running
    adopted: bool = False               # adopted from running.json
    heartbeat: bool = False             # frozen, but with a heartbeat (E137)
    log_path: str = ""
    _popen: Any = field(default=None, repr=False)
    _pidfd: int = field(default=-1, repr=False)
    _watch: int = field(default=0, repr=False)
    _timers: set = field(default_factory=set, repr=False)
    _polite: Any = field(default=None, repr=False)
    _announced: bool = field(default=False, repr=False)
    _beats: int = field(default=0, repr=False)     # heartbeat run; every freeze starts a new one


class AppManager:
    def __init__(self, gs, session_env: dict, *, reaper: str | None = None, adopt: bool = True):
        self._gs = gs
        self._session_env = dict(session_env)
        self._reaper = reaper or os.path.join(os.path.dirname(os.path.realpath(__file__)), "reaper")
        self._file = paths.running_file()
        self._apps: dict[int, RunningApp] = {}
        self._listeners: list[Callable[[RunningApp, str], None]] = []
        self._next_n = 1
        gs.watch(self._on_gs)
        if adopt:
            self.adopt()

    # ------------------------------------------------------------ queries
    def running(self) -> list[RunningApp]:
        return sorted(self._apps.values(), key=lambda a: (a.started, a.app_id))

    def by_entry(self, entry_id: str) -> RunningApp | None:
        # iterate over a copy: worker threads query too (backup, store) while the main loop adds entries
        for app in list(self._apps.values()):
            if app.entry_id == entry_id:
                return app
        return None

    def by_app_id(self, app_id: int) -> RunningApp | None:
        return self._apps.get(app_id)

    def on_change(self, fn: Callable[[RunningApp, str], None]) -> None:
        self._listeners.append(fn)

    # ------------------------------------------------------------ launching
    def launch(self, spec: LaunchSpec) -> RunningApp:
        current = self.by_entry(spec.entry_id)
        if current is not None:
            return current                      # at most one running app per entry
        title = spec.title or spec.entry_id
        argv = [str(a) for a in (spec.argv or [])]
        if not argv:
            raise LaunchError("No launch command is set for “%s”." % title)
        if getattr(self._gs, "closed", False):
            raise LaunchError("Gamescope can't be reached.", "X connection lost")
        try:
            display = self._gs.game_display()
        except Exception as e:
            raise LaunchError("Gamescope can't be reached.", str(e)) from e
        n = self._free_n()
        app_id = APP_ID_BASE + n
        if app_id in self._apps:
            raise LaunchError("“%s” is already running." % title, "App ID %d is taken" % app_id)
        env = build_env(self._session_env, spec, display, app_id)
        if spec.cwd and not os.path.isdir(spec.cwd):
            raise LaunchError("The folder of “%s” is missing." % title, spec.cwd)
        exe = find_executable(argv[0], env, spec.cwd)
        if exe is None:
            raise LaunchError("The program for “%s” wasn't found." % title, argv[0])
        if paths.test_mode() and not test_mode_allows(exe):
            raise LaunchError("Only mocks are started in test mode.", exe)
        if not (os.path.isfile(self._reaper) and os.access(self._reaper, os.X_OK)):
            raise LaunchError("The launch helper “reaper” is missing or isn't executable.", self._reaper)
        prelaunch = self._prelaunch(spec, env)
        if prelaunch:
            # Runs in the reaper before the actual command: this way the main loop does not wait,
            # and the pre-commands already belong to the app's tree (termination, log).
            env["COUCH_PRELAUNCH"] = json.dumps(prelaunch)
            limit = os.environ.get("COUCH_PRELAUNCH_TIMEOUT")
            if limit:
                env["COUCH_PRELAUNCH_TIMEOUT"] = limit
        try:
            log_path, logf = self._open_log(spec.entry_id, app_id, argv)
        except OSError as e:
            # The log is a nicety (disk full, folder locked): start without it
            _log.warning("cannot create log for %s (%s): output is discarded",
                         spec.entry_id, e)
            log_path, logf = os.devnull, open(os.devnull, "wb")
        started = time.time()
        try:
            popen = subprocess.Popen(
                [self._reaper, "SteamLaunch", "AppId=%d" % app_id, "--", *with_gamemode(argv, env)],
                env=env, cwd=spec.cwd or None, stdin=subprocess.DEVNULL, stdout=logf,
                stderr=subprocess.STDOUT, start_new_session=True)
        except OSError as e:
            raise LaunchError("“%s” couldn't be started." % title, str(e)) from e
        finally:
            logf.close()
        app = RunningApp(app_id=app_id, entry_id=spec.entry_id, reaper_pid=popen.pid,
                         started=started, spec=spec,
                         reaper_starttime=tree.starttime(popen.pid) or 0, log_path=log_path)
        app._popen = popen
        self._attach(app)
        self._apps[app_id] = app
        self._next_n = n + 1
        self._save()
        _log.info("started: %s AppId=%d reaper=%d", spec.entry_id, app_id, popen.pid)
        GLib.idle_add(self._announce, app, priority=GLib.PRIORITY_HIGH)
        return app

    def _free_n(self) -> int:
        n = self._next_n
        for _ in range(len(self._apps) + 2):
            if n < 1 or APP_ID_BASE + n > APP_ID_MAX:
                n = 1                           # range exhausted: start over from the beginning
            if APP_ID_BASE + n not in self._apps:
                break
            n += 1
        return n

    def _prelaunch(self, spec: LaunchSpec, env: dict) -> list[list[str]]:
        out = []
        for cmd in spec.prelaunch or []:
            cmd = [str(a) for a in cmd]
            if not cmd:
                continue
            if paths.test_mode():
                exe = find_executable(cmd[0], env, spec.cwd)
                if exe is None or not test_mode_allows(exe):
                    system.record_write(cmd, "proc: pre-command not run in test mode")
                    continue
            out.append(cmd)
        return out

    def _open_log(self, entry_id: str, app_id: int, argv: list[str]):
        path = paths.app_log(entry_id)
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        try:
            os.replace(path, path + ".1")       # exactly one previous run is kept
        except FileNotFoundError:
            pass
        f = open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb")
        # Arguments are not written to the log: the UI shows its tail on errors,
        # and some launchers carry credentials on the command line.
        head = "=== %s  %s  AppId=%d  %s (+%d Argumente)\n" % (
            time.strftime("%Y-%m-%d %H:%M:%S"), entry_id, app_id, argv[0], len(argv) - 1)
        f.write(head.encode("utf-8", "replace"))
        f.flush()
        return path, f

    # ------------------------------------------------------------ monitoring
    def _attach(self, app: RunningApp) -> None:
        if app._pidfd < 0:
            try:
                app._pidfd = os.pidfd_open(app.reaper_pid)
            except OSError as e:
                _log.warning("no pidfd for reaper %d (%s), polling instead", app.reaper_pid, e)
                self._poll_exit(app)
                return
        app._watch = _fd_add(GLib.PRIORITY_DEFAULT, app._pidfd,
                             GLib.IOCondition.IN | GLib.IOCondition.HUP | GLib.IOCondition.ERR,
                             self._on_pidfd, app)

    @staticmethod
    def _gone(app: RunningApp) -> bool:
        """Check without a pidfd whether the reaper has exited: via Popen if it is our own child, otherwise via /proc."""
        if app._popen is not None:
            return app._popen.poll() is not None
        return not tree.alive(app.reaper_pid, app.reaper_starttime or None)

    def _poll_exit(self, app: RunningApp) -> None:
        def check(a: RunningApp) -> None:
            if self._gone(a):
                self._finish(a)
            else:
                self._later(a, 0.5, check)
        self._later(app, 0.5, check)

    def _on_pidfd(self, _fd, _condition, app: RunningApp) -> bool:
        app._watch = 0                          # the source ends with this return value
        self._finish(app)
        return False

    def _finish(self, app: RunningApp) -> None:
        if app.exited:
            return
        code = None
        if app._popen is not None:
            code = app._popen.poll()
            if code is None:
                try:
                    code = app._popen.wait(timeout=0.2)
                except subprocess.TimeoutExpired:
                    code = None
            if code is not None and code < 0:
                code = 128 - code               # the reaper itself was terminated by a signal
        app.exited = True
        app.exit_code = code
        self._count_frozen(app)
        app.runtime = max(0.0, time.time() - app.started - app.frozen_total)
        app.frozen = False
        self._detach(app)
        self._apps.pop(app.app_id, None)
        self._save()
        _log.info("exited: %s AppId=%d code=%s after %.0f s", app.entry_id, app.app_id, code, app.runtime)
        self._emit(app, "exited")

    def _detach(self, app: RunningApp) -> None:
        for sid in list(app._timers):
            GLib.source_remove(sid)
        app._timers.clear()
        if app._watch:
            GLib.source_remove(app._watch)
            app._watch = 0
        if app._pidfd >= 0:
            try:
                os.close(app._pidfd)
            except OSError:
                pass
            app._pidfd = -1
        polite, app._polite = app._polite, None
        if polite is not None and polite.poll() is None:
            polite.kill()                       # own helper command that outlived the app
            try:
                polite.wait(timeout=0.2)
            except subprocess.TimeoutExpired:
                pass

    def _later(self, app: RunningApp, seconds: float, fn: Callable[[RunningApp], None]) -> None:
        """Timer that dies with the app (instead of sleep: the main loop keeps running)."""
        holder: list[int] = []

        def fire() -> bool:
            app._timers.discard(holder[0])
            if not app.exited:
                fn(app)
            return False

        holder.append(GLib.timeout_add(max(1, int(seconds * 1000)), fire))
        app._timers.add(holder[0])

    def _on_gs(self, kind: str) -> None:
        if kind != "apps" or not self._apps:
            return
        try:
            ids = set(self._gs.focusable_apps())
        except Exception:
            return
        for app in list(self._apps.values()):
            if not app.visible and app.app_id in ids:
                app.visible = True
                _log.info("visible: %s after %.1f s", app.entry_id, max(0.0, time.time() - app.started))
                self._emit(app, "visible")

    def _announce(self, app: RunningApp) -> bool:
        if not app._announced:
            app._announced = True
            self._call(app, "started")
        return False

    def _emit(self, app: RunningApp, event: str) -> None:
        self._announce(app)                     # "started" always comes first
        self._call(app, event)

    def _call(self, app: RunningApp, event: str) -> None:
        for fn in list(self._listeners):
            try:
                fn(app, event)
            except Exception:
                _log.exception("observer for %s (%s)", app.entry_id, event)

    # ------------------------------------------------------------ freezing
    @staticmethod
    def _count_frozen(app: RunningApp) -> None:
        """Add a running freeze to the frozen time (play time does not count it)."""
        if app.frozen_since:
            app.frozen_total += max(0.0, time.time() - app.frozen_since)
            app.frozen_since = 0.0

    def _tree(self, app: RunningApp, sig: int, include_root: bool = False) -> set[int]:
        sent = tree.signal_tree(app.reaper_pid, sig, include_root=include_root,
                                root_starttime=app.reaper_starttime or None)
        # A game started by a persistent Aurelia daemon lives outside the reaper's tree: its root is recorded by the helper
        for pid, start in tree.read_roots(app.reaper_pid):
            sent |= tree.signal_tree(pid, sig, include_root=True, root_starttime=start)
        return sent

    def pids_of(self, app: RunningApp) -> set[int]:
        """Every process of the app: the reaper, its descendants and the game tree of a persistent Aurelia daemon (recorded roots)."""
        return {app.reaper_pid, *self._all_descendants(app)}

    def _all_descendants(self, app: RunningApp) -> list[int]:
        pids = tree.descendants(app.reaper_pid)
        for pid, _start in tree.read_roots(app.reaper_pid):
            pids += [pid] + tree.descendants(pid)
        return pids

    def freeze(self, app: RunningApp) -> None:
        """SIGSTOP to all descendants, not to the reaper (it must stay responsive)."""
        if app.exited or app.closing:
            return
        if not app.spec.freeze:
            _log.info("%s must not be frozen (freeze=False)", app.entry_id)
            return
        self._tree(app, signal.SIGSTOP)
        if not app.frozen:
            pads = tree.open_hidraw(self._all_descendants(app), HEARTBEAT_VENDOR)
            app.heartbeat = bool(pads)
            if pads:
                _log.info("frozen: %s (heartbeat every %.0f s, holds %s open)",
                          app.entry_id, HEARTBEAT_EVERY, ", ".join(pads))
            else:
                _log.info("frozen: %s", app.entry_id)
            app.frozen = True
            app.frozen_since = time.time()
            self._save()
            # stragglers: a child that was just spawned at the moment of freezing
            for delay in FREEZE_RECHECKS:
                self._later(app, delay, self._refreeze)
            app._beats += 1                     # an older heartbeat ends here, even without a new one
            if app.heartbeat:
                self._later(app, HEARTBEAT_EVERY, self._beat_fn(app._beats, True))
            self._emit(app, "frozen")

    def _refreeze(self, app: RunningApp) -> None:
        if app.frozen and not app.closing:
            self._tree(app, signal.SIGSTOP)

    def _beat_fn(self, run: int, start: bool) -> Callable[[RunningApp], None]:
        """One step of the heartbeat: start lets the app run, otherwise it freezes it again. Only
        while it is still frozen and no newer freeze has replaced the run; thaw() resets
        frozen first, so a step after that does nothing."""
        def step(app: RunningApp) -> None:
            if not app.frozen or app.closing or app._beats != run:
                return
            if start:
                self._tree(app, signal.SIGCONT)
                self._later(app, HEARTBEAT_RUN, self._beat_fn(run, False))
            else:
                self._tree(app, signal.SIGSTOP)
                self._later(app, HEARTBEAT_EVERY - HEARTBEAT_RUN, self._beat_fn(run, True))
        return step

    def thaw(self, app: RunningApp) -> None:
        if app.exited or not app.frozen:
            return
        app.frozen = False                      # first: a pending straggler pass no longer freezes
        _log.info("resumed: %s", app.entry_id)
        self._count_frozen(app)
        self._tree(app, signal.SIGCONT)
        self._save()
        self._emit(app, "thawed")

    # ------------------------------------------------------------ terminating
    def close(self, app: RunningApp) -> None:
        """Stages per E5: thaw, ask politely, COUCH_KILL_GRACE seconds later SIGKILL
        to all descendants. Returns immediately; the end is reported as "exited"."""
        if app.exited or app.closing:
            return
        app.closing = True
        self._wake(app)
        self._polite_stop(app)
        self._later(app, self._grace(app), self._on_grace)

    @staticmethod
    def _grace(app: RunningApp) -> float:
        try:
            own = float(app.spec.kill_grace or 0)
        except (TypeError, ValueError):
            own = 0.0
        return own if own > 0 else kill_grace()

    def kill(self, app: RunningApp) -> None:
        if app.exited:
            return
        app.closing = True
        for sid in list(app._timers):
            GLib.source_remove(sid)
        app._timers.clear()
        was_frozen, app.frozen = app.frozen, False
        self._count_frozen(app)
        if self._tree(app, signal.SIGKILL):     # also works on frozen processes
            self._later(app, LAST_RESORT, self._on_last)
        else:
            # no child yet (reaper is just starting) or none left: then the reaper itself
            self._tree(app, signal.SIGKILL, include_root=True)
        if was_frozen:
            self._save()

    def _wake(self, app: RunningApp) -> None:
        # always, not only when frozen=True: stopped processes do not accept SIGTERM
        self._tree(app, signal.SIGCONT)
        if app.frozen:
            app.frozen = False
            self._count_frozen(app)
            self._save()
            self._emit(app, "thawed")

    def _term(self, app: RunningApp) -> None:
        """SIGTERM to the reaper: it passes it on to its main child (see proc/reaper)."""
        try:
            if app._pidfd >= 0:
                signal.pidfd_send_signal(app._pidfd, signal.SIGTERM)
            elif tree.alive(app.reaper_pid, app.reaper_starttime or None):
                os.kill(app.reaper_pid, signal.SIGTERM)
        except OSError:
            pass

    def _polite_stop(self, app: RunningApp) -> None:
        cmd = [str(a) for a in (app.spec.polite_stop or [])]
        if cmd and self._run_polite(app, cmd):
            # The command (SIGTERM into the Flatpak sandbox itself, log out of Plasma) ends the
            # app; leftovers of the start script get the usual request shortly after. How long
            # "shortly" is depends on how the command turns out (_polite_poll).
            grace = self._grace(app)
            now = time.monotonic()
            follow = now + min(POLITE_FOLLOWUP, grace / 2)
            limit = max(follow, now + grace * POLITE_PATIENCE)
            self._later(app, POLITE_POLL, lambda a: self._polite_poll(a, follow, limit))
        else:
            self._term(app)

    def _polite_poll(self, app: RunningApp, follow: float, limit: float) -> None:
        """Checks on the polite_stop command:
          still running   keep waiting, at most until limit (it logs out of Plasma, for example,
                          and waits for that to finish itself), then SIGTERM
          return value 0  it ended something: SIGTERM for the leftovers at time follow
          otherwise       found nothing (3) or failed: SIGTERM to the main child right away,
                          instead of waiting out the follow-up period"""
        polite = app._polite
        code = polite.poll() if polite is not None else POLITE_NOTHING
        now = time.monotonic()
        if code is None:
            if now >= limit:
                self._term(app)
            else:
                self._later(app, POLITE_POLL, lambda a: self._polite_poll(a, follow, limit))
        elif code == 0 and now < follow:
            self._later(app, follow - now, self._term)
        else:
            if code != 0:
                _log.info("polite_stop of %s ended with %s: SIGTERM to the main child", app.entry_id, code)
            self._term(app)

    def _run_polite(self, app: RunningApp, cmd: list[str]) -> bool:
        try:
            env = build_env(self._session_env, app.spec, self._gs.game_display(), app.app_id)
        except Exception:
            return False
        # This app's grace period: couch-flatpak-stop waits at most half of it for the
        # sandbox to end, SIGTERM and SIGKILL from here take care of the rest (E99)
        env["COUCH_KILL_GRACE"] = "%g" % self._grace(app)
        exe = find_executable(cmd[0], env, None)
        if exe is None:
            _log.warning("polite_stop of %s not found: %s", app.entry_id, cmd[0])
            return False
        if paths.test_mode() and not test_mode_allows(exe):
            system.record_write(cmd, "proc: polite_stop not run in test mode")
            return False
        try:
            out: Any = open(app.log_path, "ab") if app.log_path else subprocess.DEVNULL
        except OSError:
            out = subprocess.DEVNULL
        try:
            app._polite = subprocess.Popen(cmd, env=env, stdin=subprocess.DEVNULL, stdout=out,
                                           stderr=subprocess.STDOUT, start_new_session=True)
            return True
        except OSError as e:
            _log.warning("polite_stop of %s fails: %s", app.entry_id, e)
            return False
        finally:
            if out is not subprocess.DEVNULL:
                out.close()

    def _on_grace(self, app: RunningApp) -> None:
        hit = self._tree(app, signal.SIGKILL)
        _log.warning("%s does not react to the request, SIGKILL to %d processes", app.entry_id, len(hit))
        self._later(app, LAST_RESORT, self._on_last)

    def _on_last(self, app: RunningApp) -> None:
        # Should never be necessary: the reaper exits by itself once it has no children left.
        _log.error("reaper %d of %s is still alive, terminating it too", app.reaper_pid, app.entry_id)
        self._tree(app, signal.SIGKILL, include_root=True)

    def shutdown(self) -> None:
        """Thaw and close everything, without a running main loop. BLOCKS for up to
        COUCH_KILL_GRACE + 2 s: never call from the main loop while the home keeps running
        (the shell closes apps there via close() and waits for "exited")."""
        apps = [a for a in self._apps.values() if not a.exited]
        if not apps:
            return
        grace = kill_grace()
        t0 = time.monotonic()
        for app in apps:
            try:
                self.close(app)                 # thaw + polite stage
            except Exception:
                _log.exception("closing %s", app.entry_id)
        self._wait(apps, t0 + min(POLITE_FOLLOWUP, grace / 2))
        for app in apps:
            if not app.exited and app._polite is not None:
                self._term(app)
        self._wait(apps, t0 + grace)
        left = [a for a in apps if not a.exited]
        for app in left:
            self._tree(app, signal.SIGKILL)
        self._wait(left, t0 + grace + LAST_RESORT)
        for app in left:
            if not app.exited:
                self._tree(app, signal.SIGKILL, include_root=True)
        self._wait(left, t0 + grace + 2.0)
        for app in left:
            if not app.exited:
                _log.error("%s (reaper %d) could not be terminated", app.entry_id, app.reaper_pid)

    def _wait(self, apps: list[RunningApp], deadline: float) -> None:
        while True:
            pending = [a for a in apps if not a.exited]
            left = deadline - time.monotonic()
            if not pending or left <= 0:
                return
            poller = select.poll()
            by_fd = {}
            for app in pending:
                if app._pidfd >= 0:
                    poller.register(app._pidfd, select.POLLIN)
                    by_fd[app._pidfd] = app
            for fd, _event in poller.poll(min(left, 0.25) * 1000):
                self._finish(by_fd[fd])
            for app in pending:                 # without a pidfd: poll
                if app._pidfd < 0 and not app.exited and self._gone(app):
                    self._finish(app)

    # ------------------------------------------------------------ running.json
    def _record(self, app: RunningApp) -> dict:
        return {"app_id": app.app_id, "entry_id": app.entry_id, "reaper_pid": app.reaper_pid,
                "reaper_starttime": app.reaper_starttime, "spec": asdict(app.spec),
                "started": app.started, "frozen": app.frozen,
                "frozen_total": round(app.frozen_total, 1), "frozen_since": app.frozen_since}

    def _save(self) -> None:
        data = {"version": 1, "next_n": self._next_n, "apps": [self._record(a) for a in self.running()]}
        try:
            system.write_atomic(self._file, jsontext.dumps(data, indent=1, default=str) + "\n")
        except OSError as e:
            _log.error("running.json not writable: %s", e)

    def _load(self) -> dict | None:
        try:
            with open(self._file, encoding="utf-8") as f:
                data = json.load(f)
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as e:
            _log.warning("running.json not readable (%s), starting empty", e)
            return {}
        return data if isinstance(data, dict) else {}

    def adopt(self) -> list[RunningApp]:
        """Adopts live reapers from running.json (home restart, finding 23) and thaws all
        of them: a game must never stay frozen. Dead entries are dropped.
        Reports no events; the adopted apps are afterwards listed in running()."""
        data = self._load()
        if data is None:
            return []
        try:
            self._next_n = max(self._next_n, int(data.get("next_n") or 1))
        except (TypeError, ValueError):
            pass
        try:
            focusable = set(self._gs.focusable_apps())
        except Exception:
            focusable = set()
        apps = data.get("apps")
        adopted = []
        for item in apps if isinstance(apps, list) else []:
            app = self._adopt_one(item, focusable) if isinstance(item, dict) else None
            if app is not None:
                adopted.append(app)
        for app in self._apps.values():
            self._next_n = max(self._next_n, app.app_id - APP_ID_BASE + 1)
        self._save()
        return adopted

    def _adopt_one(self, item: dict, focusable: set) -> RunningApp | None:
        try:
            # Older versions wrote Steam's number to app_id for Steam games and the reaper's
            # to reaper_app_id (E57, discarded): the reaper's number always applies
            app_id = int(item.get("reaper_app_id") or item["app_id"])
            pid = int(item["reaper_pid"])
            start = int(item["reaper_starttime"])
            entry_id = str(item["entry_id"])
            started = float(item.get("started") or time.time())
        except (KeyError, TypeError, ValueError):
            return None
        if app_id in self._apps or self.by_entry(entry_id) is not None:
            return None
        if not (APP_ID_BASE < app_id <= APP_ID_MAX) or pid <= 1 or not start:
            return None
        try:
            fd = os.pidfd_open(pid)
        except OSError:
            return None
        try:
            # the PID alone is not enough: start time, owner, name and command line must match
            ok = (tree.alive(pid, start) and os.stat("/proc/%d" % pid).st_uid == os.getuid()
                  and tree.reaper_app_id(pid) == app_id)
        except OSError:
            ok = False
        if not ok:
            os.close(fd)
            _log.info("running.json: %s (reaper %d) is no longer running", entry_id, pid)
            return None
        app = RunningApp(app_id=app_id, entry_id=entry_id, reaper_pid=pid, started=started,
                         spec=_spec_from_dict(item.get("spec"), entry_id), reaper_starttime=start,
                         adopted=True, log_path=paths.app_log(entry_id))
        try:
            # carry over the frozen time from the old home; a running freeze ends now
            app.frozen_total = max(0.0, float(item.get("frozen_total") or 0.0))
            since = float(item.get("frozen_since") or 0.0)
            if 0 < since <= time.time():
                app.frozen_total += time.time() - since
        except (TypeError, ValueError):
            app.frozen_total = 0.0
        app._announced = True
        app._pidfd = fd
        self._attach(app)
        self._apps[app_id] = app
        self._tree(app, signal.SIGCONT)
        app.visible = app_id in focusable
        _log.info("adopted: %s AppId=%d reaper=%d", entry_id, app_id, pid)
        return app
