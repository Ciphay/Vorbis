"""Assembly of the Home process (blueprint 4.1): one Gtk.Application whose services are created
once and connected via the App object. Return values per blueprint 3.3:
0 = end session, 10 = handover to Steam, anything else counts as a crash for the supervisor.
"""
from __future__ import annotations

import faulthandler
import importlib
import logging
import os
import signal
import sys
import threading
import time
from typing import Any

from . import APP_ID, PRODUCT, VERSION, i18n, intro, log, paths, standalone, system

_log = log.get("main")
_STARTED = time.monotonic()         # import of this module = start of the Home process (for the startup times)

EXIT_SESSION_END = 0
EXIT_HANDOVER = 10
EXIT_CRASH = 1
EXIT_NO_DISPLAY = 3
EXIT_SIGNAL = 143

# How long the shutdown after quit() may take (stopping installers up to 7 s, saving up to 3 s, tearing
# down GTK); after that the process ends hard with the intended code. The supervisor waits longer for a
# Home with <run>/exiting (COUCH_EXIT_WAIT) so that it does not lose the code.
QUIT_DEADLINE_S = 15.0

# Session variables that only disturb GTK/WebKit in the Home (the supervisor already removes
# them; once more here in case the Home is started directly). Launched apps get
# the unchanged session environment from paths.session_env().
_OWN_ENV_DROP = ("GTK_IM_MODULE", "QT_IM_MODULE", "XCURSOR_THEME", "XCURSOR_SCALE", "MANGOHUD",
                 "WAYLAND_DISPLAY")

# Building blocks of other parts (real library sources and launchers, settings, archive installers):
# Each module named here may offer setup(app) and register sources and launchers in it
# (library.register_source, launch.register_launcher), add RPC methods (app.rpc.register)
# and set app.settings / app.jobs. If a module is missing, the Home runs without it.
PLUGINS = (
    "couch.wiring",
)


def fake_services() -> bool:
    """Dummies instead of Gamescope/focus/apps/input: test mode only."""
    return os.environ.get("COUCH_FAKE_SERVICES") == "1" and paths.test_mode()


class App:
    """Connects the services. Other parts access each other only through these attributes."""

    def __init__(self, session_env: dict[str, str]):
        self.session_env = session_env
        self.exit_code = EXIT_CRASH          # until an intended end, everything counts as a crash
        self.ready = False
        self.config: Any = None
        self.rpc: Any = None
        self.state: Any = None
        self.ui: Any = None
        self.gs: Any = None
        self.focus: Any = None
        self.procs: Any = None
        self.input: Any = None
        self.library: Any = None
        self.settings: Any = None
        self.jobs: Any = None
        self.shell: Any = None
        self.power: Any = None
        self.notify: Any = None
        self.control: Any = None
        self.wiring: Any = None             # set by couch.wiring.setup()
        self.loopwatch: Any = None          # couch.loopwatch: fine-grained in test mode, coarse in operation
        self.build_ms = 0.0                 # duration of the assembly (_build)
        self.times: dict[str, float] = {}   # ms since process start: first_frame, ready
        self.writer: Any = None             # system.WriteBehind for settings.json and library.json
        self.gtk: Any = None
        self.background = system.background
        self._first_home = False
        self._beat_since_frame = False      # sys.beat of the Home page since its last first frame
        self._input_ok = False
        self._quitting = False
        self._deadline: threading.Timer | None = None

    # ================================================================ Lauf
    def run(self) -> int:
        import gi
        gi.require_version("Gtk", "4.0")
        from gi.repository import Gio, GLib, Gtk

        # NON_UNIQUE: a second instance (test Gamescope next to the real session) must not
        # attach itself to the first one via the session bus and end immediately (08, pitfall 11).
        # Name towards the sound system (WebKit passes it on to its audio streams): under
        # "python3" PipeWire had 0 % saved, and the UI sounds stayed silent (2026-10-18)
        GLib.set_prgname("couch")
        GLib.set_application_name(PRODUCT)          # this is the audio stream's name in the mixer (OWN_NAMES)
        self.gtk = Gtk.Application(application_id=APP_ID,          # E104: a constant (couch.APP_ID)
                                   flags=Gio.ApplicationFlags.NON_UNIQUE)
        self.gtk.connect("activate", self._on_activate)
        for sig in (signal.SIGTERM, signal.SIGINT):
            GLib.unix_signal_add(GLib.PRIORITY_HIGH, sig, self._on_signal, sig)
        self.gtk.run(None)
        self._stop_wiring()                     # also after a failed start (without quit())
        self._flush_writes()
        # Cancel waiting jobs; running ones (daemon threads) do not hold up the shutdown
        dropped = system.shutdown_pool()
        if dropped:
            _log.info("%d waiting jobs cancelled at shutdown", dropped)
        if self._deadline is not None:
            self._deadline.cancel()
        return self.exit_code

    def _flush_writes(self) -> None:
        """Before the end: write whatever is not yet on disk (settings, play times)."""
        if self.writer is not None and not self.writer.flush(3.0):
            _log.error("Settings or library could not be saved before the end")

    def _stop_wiring(self) -> None:
        stop = getattr(self.wiring, "stop", None)
        if stop:
            try:
                stop()                          # stop helper processes, release waiting threads
            except Exception:
                _log.exception("wiring.stop")

    def _on_signal(self, sig: int) -> bool:
        # This is how the supervisor ends a hung Home. Running games are left alone;
        # it cleans them up itself or the next Home takes them over (running.json).
        _log.warning("Signal %d: Home ending", sig)
        self.quit(EXIT_SIGNAL)
        return False

    def _on_activate(self, gtk_app: Any) -> None:
        if self.ui is not None:
            return
        try:
            self._build()
        except Exception as e:
            # return value other than 0/10: the supervisor counts this as a failed start
            _log.critical("Start failed: %s", e, exc_info=True)
            self.exit_code = EXIT_CRASH
            self._quitting = True
            self.gtk.quit()

    # ================================================================ Assembly
    def _build(self) -> None:
        from gi.repository import GLib

        from .config import Config
        from .launch import fixture as launch_fixture
        from .library import fixture as library_fixture
        from .library import index as library_index
        from .notify import Notifications
        from .notify import store_file as notify_store
        from .power import Power
        from .rpc import Rpc
        from .shell import Shell
        from .state import StateStore
        from .ui.host import UiHost
        from .ui.testctl import TestControl

        def on_main(fn: Any) -> None:
            # Replies from worker threads with the priority of timers, not that of idle:
            # on 2026-10-19 idle callbacks did not get their turn for minutes (no launch worked any more)
            GLib.idle_add(lambda: fn() and False, priority=GLib.PRIORITY_DEFAULT)

        def later(seconds: float, fn: Any) -> Any:
            """Timer in the main loop; returns a function that cancels it."""
            box = {"id": 0}

            def fire() -> bool:
                box["id"] = 0
                fn()
                return False
            box["id"] = GLib.timeout_add(int(max(0.0, seconds) * 1000), fire)

            def cancel() -> None:
                if box["id"]:
                    GLib.source_remove(box["id"])
                    box["id"] = 0
            return cancel

        built = time.monotonic()
        # settings.json and library.json are written by a separate thread: no fsync in the main loop
        self.writer = system.WriteBehind()
        self.config = Config(writer=self.writer)
        # E104: lift existing data (older installation) once to the new keys, before anything else that could
        # write settings.json, library.json or home-order.json; never raises
        from . import portable
        portable.migrate(self.config, writer=self.writer)
        self.rpc = Rpc(defer=on_main, later=later)
        self._apply_language()                  # English: translate the bridge's output (i18n, 2026-10-25)
        if paths.test_mode() and os.environ.get("COUCH_RPC_TIMEOUT"):
            try:                                # for test runs only: shorter timeout for replies
                self.rpc.default_timeout = max(0.5, float(os.environ["COUCH_RPC_TIMEOUT"]))
            except ValueError:
                pass
        self.state = StateStore(self.rpc.emit)
        # The list survives a restart of the Home (E99); written behind the loop
        self.notify = Notifications(self.rpc, self.state, self.config, defer=on_main,
                                    store=notify_store(), writer=self.writer)

        if fake_services():
            from .shell import GLibScheduler
            from .ui import fakes
            _log.warning("COUCH_FAKE_SERVICES=1: Gamescope, focus, apps and input are dummies")
            self.gs, self.focus, self.procs, self.input = fakes.make(
                self.config, self.session_env, scheduler=GLibScheduler(), use_x=True)
        elif standalone.installer_mode():
            self.gs, self.focus, self.procs, self.input = standalone.make(self.config)
        else:
            from .gs.atoms import connect
            from .gs.focus import FocusManager
            from .input.service import InputService
            from .proc.manager import AppManager
            self.gs = connect()
            self.focus = FocusManager(self.gs, self.config)
            self.procs = AppManager(self.gs, self.session_env)
            # Launcher games (E94): the launcher's windows stay hidden at start
            self.focus.hide_windows = lambda app_id: getattr(
                getattr(self.procs.by_app_id(app_id), "spec", None), "hide_windows", ()) or ()
            self.input = InputService(self.config, self.gs)

        library_fixture.setup()
        launch_fixture.setup()
        self.library = library_index.LibraryIndex(on_main=on_main, writer=self.writer)

        self.shell = Shell(self)
        if self.focus is not None:
            self.focus.on_launcher = self.shell.launcher_progress
        self.notify.on_toast = self.shell.on_toast
        self.power = Power(self)

        self.ui = UiHost(self.gtk, self.rpc, root_size=self.gs.root_size)
        self.ui.splash_on_home = standalone.installer_mode()
        self.ui.on_realize = self.focus.tag_window
        attach = getattr(self.focus, "attach_windows", None)
        if attach:
            attach(self.ui.set_role_visible)    # a display without Gamescope's layers: the focus maps and unmaps the windows itself
        self.ui.on_first_frame = self._on_first_frame
        self.ui.on_beat = self._on_beat
        self.ui.on_page_failed = self._on_page_failed
        self.ui.on_crash_loop = self._on_crash_loop
        self.ui.want_intro = lambda: intro.due(self.config)
        self.ui.lang = lambda: i18n.language(self.config)
        self.config.on_change("ui.language", lambda _k, _v: self._language_changed())

        self._register_sys()
        library_index.register_rpc(self.rpc, self.library, self.procs)
        self.shell.register_rpc(self.rpc)
        self.power.register_rpc(self.rpc)
        self.notify.register_rpc(self.rpc)
        self._load_plugins()
        self._require_wiring()

        self.ui.start()                         # windows are created, on_realize marks them
        self.focus.start()
        self.focus.apply_session_defaults()
        self.shell.start()
        started = getattr(self.wiring, "started", None)
        if started:
            try:
                started()                       # building blocks that hook in behind the shell
            except Exception:
                _log.exception("wiring.started")
        self.gs.watch(self._on_gs)
        # only in test mode (or with COUCH_LOOP_WATCH=1): measure stalls of the main loop
        from . import loopwatch
        self.loopwatch = loopwatch.start() or loopwatch.start_quiet()
        self.control = TestControl(self)

        try:
            self.input.start()
            self._input_ok = True
        except Exception:
            # Without input the Home cannot be operated from the couch: no ready signal,
            # the supervisor falls back to the next stage after 30 s.
            _log.critical("Input does not start", exc_info=True)
        self.library.rescan()
        self._maybe_ready()
        # The assembly runs in one go in the main loop (before the first frame): keep an eye on it
        self.build_ms = round((time.monotonic() - built) * 1000.0, 1)
        _log.info("couch %s started in %.0f ms (test mode: %s, dummies: %s)", VERSION,
                  self.build_ms, paths.test_mode(), fake_services())

    def _load_plugins(self) -> None:
        for name in PLUGINS:
            try:
                module = importlib.import_module(name)
            except ModuleNotFoundError as e:
                # A missing module also belongs in the log: without wiring the Home is empty
                _log.error("%s could not be loaded: %s", name, e)
                continue
            except Exception:
                _log.exception("%s could not be loaded", name)
                continue
            setup = getattr(module, "setup", None)
            if setup is None:
                continue
            try:
                setup(self)
                _log.info("Building block %s hooked in", name)
            except Exception:
                _log.exception("%s.setup", name)

    def _require_wiring(self) -> None:
        """Without wiring there is neither a library nor settings nor a Steam tile, only
        an empty Home that the supervisor would consider healthy. Better to end as a failed start then:
        so previous or Steam takes over. Only with dummy services (test page) is this intended."""
        if self.wiring is not None or fake_services():
            return
        raise RuntimeError("The component wiring (couch.wiring) is missing or failed; without it, Home would be empty")

    def _apply_language(self) -> None:
        self.rpc.out_filter = i18n.filter_for(i18n.language(self.config))

    def _language_changed(self) -> None:
        """System language changed: core immediately, reload pages (they read ?lang= only on load)."""
        self._apply_language()
        for role in ("home", "overlay", "toast"):
            try:
                self.ui.reload(role)
            except Exception:
                _log.exception("Language: reloading %s", role)

    def _register_sys(self) -> None:
        def sys_state(params: dict) -> dict:
            state = self.state.get()
            state["role"] = params.get("_role")
            return state

        def sys_log(params: dict) -> dict:
            level = getattr(logging, str(params.get("level", "info")).upper(), logging.INFO)
            log.get("web.%s" % params.get("_role")).log(level, "%s", params.get("text", ""))
            return {}

        self.rpc.register("sys.state", sys_state)
        self.rpc.register("sys.log", sys_log)

    # ================================================================ Signals to the supervisor
    def _on_first_frame(self, role: str) -> None:
        self.shell.page_ready(role)             # newly loaded page: send the open view once more
        if role == "home":
            self.times.setdefault("first_frame", round((time.monotonic() - _STARTED) * 1000.0, 1))
            first = not self._first_home
            self._first_home = True
            # The first frame counts as a heartbeat: at startup, and after a reload only if
            # the page really beat before (a page that hung once, S25). In a crash loop
            # (frame, crash, reload, frame …) no sys.beat arrives: then
            # the file stays old and the supervisor steps in.
            if first or self._beat_since_frame:
                self._write_beat()
            self._beat_since_frame = False
            self._maybe_ready()

    def _on_crash_loop(self, role: str) -> None:
        """The web process of a page keeps dying without beating in between: that is
        a black screen without end. End as a crash so that the supervisor counts it and falls back to
        previous or Steam."""
        _log.critical("%s: web process in crash loop, Home ending as a crash", role)
        self.quit(EXIT_CRASH)

    def _on_page_failed(self, role: str, uri: str, text: str) -> None:
        """The Home page cannot be loaded. Before the first frame that means: this version
        never shows anything. End immediately as a failed start, so that the next stage takes over after
        seconds instead of after three times 30 s of black screen."""
        if role == "home" and not self._first_home:
            _log.critical("Home page cannot be loaded (%s): start aborted", text)
            self.quit(EXIT_CRASH)

    def _maybe_ready(self) -> None:
        """<run>/ready only once the Home page has shown a frame AND input is running."""
        if self.ready or not (self._first_home and self._input_ok):
            return
        try:
            system.write_atomic(paths.ready_file(), "%d %.3f\n" % (os.getpid(), time.time()))
            self.ready = True
            self.times["ready"] = round((time.monotonic() - _STARTED) * 1000.0, 1)
            _log.info("ready")
            _log.info("Start: first frame after %.0f ms, ready after %.0f ms (assembly %.0f ms)",
                      self.times.get("first_frame", 0.0), self.times["ready"], self.build_ms)
        except OSError:
            _log.critical("Ready signal not writable", exc_info=True)
            return
        ready = getattr(self.wiring, "ready", None)
        if ready:
            from gi.repository import GLib
            # only after this pass of the main loop: the ready signal waits for nothing.
            # Priority like timers (like on_main): idle jobs waited up to 212 s in operation,
            # and sound, HDR, network and the Bluetooth trial period depend on it (E99)
            GLib.idle_add(self._wiring_ready, ready, priority=GLib.PRIORITY_DEFAULT)

    @staticmethod
    def _wiring_ready(ready: Any) -> bool:
        try:
            ready()                             # building blocks catch up on what was allowed to wait at startup
        except Exception:
            _log.exception("wiring.ready")
        return False

    def _on_beat(self, role: str) -> None:
        if role != "home":
            return
        self._beat_since_frame = True
        self._write_beat()

    def _write_beat(self) -> None:
        # The value comes from the page (via the bridge), not from a Python timer: if
        # the web process hangs, the file stays old and the supervisor steps in.
        if self._quitting:
            return
        try:
            system.write_atomic(paths.beat_file(), "%.3f\n" % time.time())
        except OSError:
            _log.error("Heartbeat not writable", exc_info=True)

    def _on_gs(self, what: str) -> None:
        if what == "size":
            self.ui.resize(*self.gs.root_size())

    # ================================================================ End
    def quit(self, code: int = EXIT_SESSION_END) -> None:
        if self._quitting:
            return
        self._quitting = True
        self.exit_code = int(code)
        # First the marker for the supervisor: if the shutdown hangs afterwards (installers, saving, GTK),
        # it has to end hard and still knows it was a handover or a logout.
        # ready and beat stay in place (the supervisor's start_home removes them): a
        # handover shortly after the ready signal would otherwise count as a failed start.
        try:
            system.write_atomic(paths.exiting_file(), "%d %d %.3f\n" % (self.exit_code, os.getpid(), time.time()))
        except OSError:
            _log.error("Exit marker not writable", exc_info=True)
        _log.info("Home ending with %d", self.exit_code)
        self._arm_deadline(self.exit_code)
        stop = getattr(self.input, "stop", None)
        if stop:
            try:
                stop()
            except Exception:
                _log.exception("input.stop")
        if self.control:
            try:
                self.control.close()
            except Exception:
                # otherwise neither wiring.stop nor saving would run, and after QUIT_DEADLINE_S the
                # process would end hard without settings and play times being on disk
                _log.exception("control.close")
        self._stop_wiring()
        self._flush_writes()
        self.gtk.quit()

    def _arm_deadline(self, code: int) -> None:
        """Daemon timer: if the shutdown does not complete within QUIT_DEADLINE_S, the
        process ends hard with the intended code (never with a silent hang)."""
        def hard() -> None:
            _log.error("Shutdown takes longer than %.0f s: process ending hard with %d", QUIT_DEADLINE_S, code)
            hard_exit(code)
        self._deadline = threading.Timer(QUIT_DEADLINE_S, hard)
        self._deadline.daemon = True
        self._deadline.start()


def hard_exit(code: int) -> None:
    """End the process immediately (os._exit), flushing log and output first."""
    for handler in list(logging.getLogger().handlers):
        try:
            handler.flush()
        except Exception:
            pass
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except Exception:
            pass
    os._exit(int(code))


def finish(code: int) -> int:
    """After App.run: if a thread without the daemon flag still holds up the shutdown (a library that
    starts its own threads), the process ends hard with code instead of waiting. Otherwise normally, so that
    WebKit removes its sockets under $XDG_RUNTIME_DIR/webkitgtk at the end."""
    left = [t.name for t in threading.enumerate()
            if t is not threading.main_thread() and t.is_alive() and not t.daemon]
    if left:
        _log.warning("Threads without daemon flag still running (%s): process ending hard with %d",
                     ", ".join(left), code)
        hard_exit(code)
    return code


EXIT_BAD_TEST_SETUP = 2


def main(argv: list[str] | None = None) -> int:
    if paths.test_mode_incomplete():
        # before any folder is created or a log is opened
        sys.stderr.write("couch: COUCH_TEST=1 without COUCH_TEST_ROOT. Test mode needs its folder (otherwise all "
                         "locations point to the real ones); nothing started.\n")
        return EXIT_BAD_TEST_SETUP
    log.setup()
    # A crash in C (SIGSEGV in GLib) so far left no line in home.log: Python stacks
    # of all threads to stderr (app/couch-home redirects it to home.log; log.py rotates over
    # the same file number, so faulthandler always writes to the current file)
    try:
        faulthandler.enable(all_threads=True)
    except (RuntimeError, ValueError, OSError):
        _log.warning("faulthandler cannot be enabled", exc_info=True)
    # Keep the session environment before our own is adjusted
    session_env = paths.session_env()
    if not standalone.wayland():                # under Gamescope we are an X11 client (the installer in cage is a Wayland client)
        os.environ["GDK_BACKEND"] = "x11"
    # A console interface driven by the pad has no screen reader to talk to. Without this GTK connects to the accessibility bus, and where that
    # one does not answer (the KDE session of the installed system) GLib aborts the whole process: "Connection: failed to receive credentials".
    os.environ.setdefault("GTK_A11Y", "none")
    os.environ.setdefault("NO_AT_BRIDGE", "1")
    for name in _OWN_ENV_DROP:
        if name == "WAYLAND_DISPLAY" and standalone.wayland():
            continue                            # the installer's window is a Wayland window: this is its compositor
        os.environ.pop(name, None)
    for missing in paths.ensure_dirs():
        _log.error("Folder cannot be created: %s", missing)
    # E104: record what already existed before this start (existing data) before the Home writes anything
    from . import portable
    portable.snapshot()
    for stale in (paths.ready_file(), paths.beat_file(), paths.exiting_file()):
        try:
            os.unlink(stale)                    # leftovers of an earlier run would be a false signal
        except OSError:
            pass
    _log.info("couch %s starting, pid %d, DISPLAY=%s", VERSION, os.getpid(), os.environ.get("DISPLAY"))
    # Before importing GTK (which already connects to $DISPLAY): the Home runs only
    # in Gamescope and never opens a window on a desktop (SAFETY 13)
    from .ui import DisplayError, require_display
    try:
        require_display()
    except DisplayError as e:
        _log.critical("Start aborted: %s", e)
        return EXIT_NO_DISPLAY
    return finish(App(session_env).run())


if __name__ == "__main__":
    sys.exit(main())
