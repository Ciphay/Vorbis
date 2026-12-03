"""Flow rules of the Home (blueprint 4.5): who is in front, what the overlay shows, where the
keys go, when a game is paused.

The shell knows the services only through interfaces.py and time only through a scheduler; that is why
it runs completely with dummies in tests/unit/test_shell.py.

Three things are computed from the state (_apply), never set individually by hand:
  overlay mode  = mode of the topmost view, otherwise "passive" for a notification, otherwise "hidden"
  paused        = every pausable app that is not in front, and the front one under an active overlay
  input route   = "overlay" if the topmost view needs keys; otherwise "app"/"mouse" with
                   an app in front; otherwise "home"
Resuming and the mouse route only happen once all pads are neutral and 150 ms have
passed: the press that closes a menu must not arrive in the game.
"""
from __future__ import annotations

import os
import itertools
import json
import re
import subprocess
import threading
import time
from concurrent.futures import Future
from dataclasses import dataclass, field
from typing import Any, Callable

from . import HOME_APPID, lifecycle, log, oskdirect, paths, standalone, system
from .launch import build_spec
from .launch.prefix import TEXT_ADOPT_HINT, AdoptCancelled, AdoptionRequired, size_text
from .launch.spec import LaunchError, LaunchSpec, apply_pad_keys
from .proc import tree
from .rpc import RpcError, chain

_log = log.get("shell")

HIDDEN, PASSIVE, ACTIVE = "hidden", "passive", "active"
GAME_KINDS = ("game", "emulator")

SETTLE_POLL_MS = 30         # interval at which a neutral pad is waited for
SETTLE_MAX_S = 3.0          # if a key sticks, the game continues anyway afterwards
CLOSE_GRACE_MS = 250        # for this long the page may show its closing before the window disappears
# Only these may be paused by the per-game switch (4.5). Today the same kinds as GAME_KINDS, but
# a different question ("may stand still" instead of "counts as a game"); hence its own name, one source (E99)
FREEZABLE_KINDS = GAME_KINDS
FORCE_STOP_TRIES = 45                       # cancelling a launch: how often (one a second) Aurelia is asked to kill the game that has not shown up yet
LAUNCH_SETTLE_S = 8.0                      # after Play, switching to another running app is ignored this long while the loading screen shows
# ui.open screens only the Home page has or that need it (the end of the console, starting a program): they bring the Home to the front.
# Every other screen opens in the overlay's screen host, over the running game, and falls back to the Home only if that page lacks it.
HOME_SCREENS = frozenset({"power-ending", "launch"})
_SCREEN = re.compile(r"^[a-z][a-z0-9-]{0,39}$")     # ui.open: name of a page screen
OWN_WORDS = "MESSAGE: "        # this is how the sentence of a launch helper begins in the log (E57)
CLOSE_OTHER_S = 15.0        # wait for the other game to end, then SIGKILL
CLOSE_KILL_S = 5.0
AFTER_GAME_EXTRA_S = 10.0   # follow-up of a launcher game (E99): wait this much longer than its deadline
SHUTDOWN_S = 12.0           # wait for all apps to end before session end
EARLY_EXIT_S = 15.0         # ending with an error this soon after start counts as a crash
# SIGILL, SIGABRT, SIGBUS, SIGFPE, SIGSEGV: as a signal (negative) or as 128 + number
CRASH_CODES = frozenset({-4, -6, -7, -8, -11, 132, 134, 135, 136, 139})

ADOPT_TITLE = "Transfer saves?"
ADOPT_LEAD = "“%s” used to run through Lutris."         # before it; the hint itself is prefix.TEXT_ADOPT_HINT
ADOPT_SIZE = "The copy is about %s."
ADOPT_SMALL = "The copy is smaller than 1 MB."
ADOPT_COPYING = "Transferring saves…"
# Own apps that accept on-screen keyboard text directly (oskdirect): entry -> name of the input
OSK_DIRECT = {"app:browser": "browser", "app:claude": "terminal"}
UI_OPEN_WAIT_MS = 300      # longest wait for the Home page to confirm the screen before it comes to the front anyway
OSK_DIRECT_WAIT_MS = 15     # interval while earlier typed XTEST keys are still in flight
HINT_SECONDS = 8.0          # for this long the overlay stays visible for an operating hint
HINT_MOUSE = "mouse-mode"
HINT_CARDS = "cards-mode"
HINT_CARDS_SECONDS = 12.0   # mapping of the pointer mode: more rows than in mouse mode
HINT_OPTI = "opti-mode"     # mapping in the OptiScaler menu (E118) …
OPTI_HINT_TIMES = 3         # … so oft insgesamt
CARDS_HINT_STARTS = 3       # so oft je Spiel
OWN_PROFILES = ("keys", "game", "term", "cards")     # an app's own mapping (spec.mouse), not mouse mode
# Own jump points (E99): this is what the keys are called in the notification "Jump point for R1 saved"
SPOT_LABELS = {"up": "D-pad ↑", "down": "D-pad ↓", "left": "D-pad ←", "right": "D-pad →",
               "l1": "L1", "r1": "R1"}
# OptiScaler menu (E118): key (OptiScaler default, ShortcutKey=auto), how long after the Control
# Center it still applies and how long after the game resumes it arrives
OPTISCALER_KEY = "Insert"
OPTISCALER_WAIT_S = 10.0
OPTISCALER_DELAY_MS = 250
# E141: confirmation prompt when closing would abort something (close_guards, e.g. a download in the App Store)
CLOSE_BUSY_TITLE = "Close “%s” anyway?"
CLOSE_BUSY_OK = "Close anyway"

# Identifiers in the app.error event (field code), as far as the shell assigns them itself. Those of the
# launchers are in LaunchError.reason in couch/launch (needs-exe, missing-file, disk-missing,
# umu-missing, proton-missing, wineserver, not-installed, already-running …).
CODE_GENERIC = "launch-failed"      # launch failed, cause without its own identifier
CODE_NO_WINDOW = "no-window"        # ended before a picture came
CODE_TIMEOUT = "timeout"            # no picture within the wait time
CODE_CRASHED = "crashed"            # was already running and ended with an error
PHASE_START, PHASE_RUN = "start", "run"


# Keys that the pages may inject through input.inject (the buttons of a pad, no sticks)
PAGE_KEYS = frozenset(("up", "down", "left", "right", "cross", "circle", "square", "triangle", "l1", "r1", "l2", "r2", "l3", "r3",
                       "options", "create", "touchpad", "ps", "ps-long"))

class _Timer:
    __slots__ = ("source", "done")

    def __init__(self) -> None:
        self.source = 0
        self.done = False


class GLibScheduler:
    """Time and alarm from the GLib main loop. Tests use a hand clock instead."""

    def now(self) -> float:
        return time.monotonic()

    def later(self, ms: float, fn: Callable[[], None]) -> _Timer:
        from gi.repository import GLib
        timer = _Timer()

        def fire() -> bool:
            timer.done = True
            fn()
            return False
        timer.source = GLib.timeout_add(max(0, int(ms)), fire)
        return timer

    def cancel(self, timer: _Timer | None) -> None:
        if timer is not None and not timer.done:
            from gi.repository import GLib
            timer.done = True
            GLib.source_remove(timer.source)

    def soon(self, fn: Callable[[], None]) -> None:
        from gi.repository import GLib
        GLib.idle_add(lambda: fn() and False, priority=GLib.PRIORITY_DEFAULT)   # like main.on_main


@dataclass
class View:
    """A view in the overlay window. The topmost determines mode and key target."""
    name: str                               # "cc" | "osk" | "confirm" | "disconnected" | "quit-progress" | "saver"
    params: dict = field(default_factory=dict)
    mode: str = ACTIVE                      # ACTIVE pauses the app, PASSIVE lets it run
    takes_input: bool = True                # pad keys go to the overlay page
    app_id: int | None = None               # belongs to this app and ends with it
    on_close: Callable[[Any], None] | None = None
    timer: Any = None
    serial: int = 0                         # the page sends it back with overlay.close


@dataclass
class _Launch:
    entry_id: str
    title: str
    timer: Any = None


class Shell:
    def __init__(self, app: Any, scheduler: Any = None):
        self.app = app
        self.rpc = app.rpc
        self.state = app.state
        self.config = app.config
        self.gs = app.gs
        self.focus = app.focus
        self.procs = app.procs
        self.input = app.input
        self.library = app.library
        self.sched = scheduler or GLibScheduler()
        self._background = getattr(app, "background", None) or system.background

        self._front_id: int | None = None       # app that should be in front (None = Home)
        self._return_to: dict[str, int] = {}    # entry (browser) -> app that is in front again after it ends (E94)
        self._detached = False                  # it should be in front, but Gamescope shows the Home
        self._views: list[View] = []
        self._hold_mode: str | None = None      # window stays briefly while the page closes
        self._hold_timer: Any = None
        self._toast_until = 0.0
        self._toast_shown = False
        self._game_pids: dict[int, dict[int, int]] = {}   # game -> {process number: start time} of its own window's process and children
        self._game_watch: dict[tuple, int] = {}           # (app, pid) -> the GLib source that wakes us when that process ends
        self._scene_memo: Any = None                    # the scene while one _apply_once runs
        self._toast_timer: Any = None
        self._launching: dict[int, _Launch] = {}
        self._preparing: set[str] = set()       # entries whose launch job is being built right now
        self._starting_dismissed: str | None = None   # the person left the launch screen of this entry: it is not shown again for it
        self._ui_open_token: object | None = None     # ui.open waits for the Home page (ui.ready) before it comes to the front
        self._ui_open_show: Any = None
        self._web_pointer_on = False                  # the pad is the mouse over the small web window
        self._web_pointer_failed = False
        self._home_muted = False                      # the Home page is silent while an app is in front
        self._launch_clicked = 0.0                  # when the person last pressed Play (app.launch)
        self._preparing_front: str | None = None    # the one the person started by hand (app.launch): its loading screen shows at once
        self._cancel_wanted: set[str] = set()   # davon: Start abgebrochen, bevor er so weit war
        self._tail_waits: dict[str, dict] = {}  # entry -> waiting for the follow-up of a launcher game (E99)
        self._adopt_questions: dict[str, str] = {}      # entry -> identifier of the confirmation prompt (E24)
        self._adopting: dict[str, Any] = {}     # entry -> abort marker of the running prefix copy
        self._adopt_percent: dict[str, int] = {}        # entry -> state of the copy in percent
        # Set by the wiring: fn(entry, cancel) copies the prefix (blocking, in a
        # thread). Without it a launch that needs an adoption fails with its hint.
        # It reports progress via adopt_progress() (from the main loop).
        self.adopt_prefix: Callable[[Any, Any], Any] | None = None
        self._closing: set[int] = set()         # Apps, deren Ende wir selbst verlangt haben
        self._syncing: set[int] = set()         # games that ended by themselves while Aurelia still syncs their cloud saves
        self._shown: set[int] = set()           # apps that already had a picture (counts as played)
        self._mouse: dict[int, bool] = {}       # Maus-Modus je App, falls umgeschaltet
        # Mouse of the launcher that became visible (E94) -> state before (None = never switched); with
        # the first game window this state applies again, unless the user has switched themselves meanwhile
        self._reveal_mouse: dict[int, bool | None] = {}
        self._mouse_hinted = False              # hint about the mapping already shown (or seen earlier)
        self._cards_hinted: set[int] = set()    # pointer mode: hint already shown for this launch
        self._key: tuple | None = None          # situation for which a neutral pad was last waited for
        self._settled = False
        self._settle_timer: Any = None
        self._settle_started = 0.0
        self._neutral_since: float | None = None
        self._waiters: list[dict] = []          # "when these apps are gone, then …"
        self._had_pads = False
        self._known_pads: dict[Any, str] = {}   # id -> name, for "connected"/"disconnected"
        self._pads_settle_until = 0.0           # until then a pad reports without "connected" (start)
        self._low_battery: set = set()          # pads for which a warning was already given
        self._applying = False
        self._dirty = False
        self._last_running: list | None = None
        self._ids = itertools.count(1)
        self._serials = itertools.count(1)
        self._web: dict | None = None            # small web window over the game (web_open): {fut, view, steam}
        self._osk: View | None = None
        self._osk_direct: list = []             # (Eingang, Text), wartet hinter XTEST-Tasten
        self._osk_direct_timer: Any = None
        self.osk_send = oskdirect.send          # Tests: Attrappe
        self.ending = False
        self.capture: Callable[[str], Any] | None = None     # Bildschirmfoto (wiring_settings.start_capture)
        self._resume_until = 0.0                    # until when a pad that drops out belongs to waking up
        # Switch "Pause in background" per game (lib.setOption freeze), for running apps:
        self._freeze_opts: dict[int, bool] = {}     # last seen value per app
        self._freeze_wait: dict[int, tuple] = {}    # switched on: only from the next change
        self._key_after: tuple | None = None        # (app, key, until when): key as soon as the app continues (E118)
        self._run_after: tuple | None = None        # E139: (app, function, until when), like _key_after (when_running)
        # E139: entry_id -> fn(app): lets a running app without a window show its window before it comes to the front
        # (Discord in the background, wiring_discord)
        self.reveal: dict[str, Callable[[Any], None]] = {}
        # E141: entry_id -> fn(app) -> sentence or None: what an explicit closing of this app would abort (App Store
        # with a running download, wiring_apps). With a sentence, app.close and PS + Options first ask
        self.close_guards: dict[str, Callable[[Any], str | None]] = {}
        self._close_asked: set[int] = set()         # apps for which the prompt from PS + Options is currently open
        self._opti: set[int] = set()                # apps whose OptiScaler menu we opened: the pad operates it

    # ================================================================ Start
    def start(self) -> None:
        """Register callbacks, overlay hidden, Home in front. Adopted apps (restart of the Home
        during operation, finding 23) stay in the background and are paused again."""
        self.procs.on_change(self._on_proc)
        self.focus.on_change(self._on_focus)
        self.gs.watch(self._on_gs)
        self.input.on_button = self.on_button
        self.input.on_ps = self.on_ps
        self.input.on_pads_changed = self.on_pads_changed
        self.input.on_spot = self.on_spot
        # The switch "Pause games in the background" takes effect immediately, also on a game that
        # is currently paused in the background
        self.config.on_change("games.freeze", lambda key, value: self._apply())
        # … and likewise the per-game switch (game settings), also for a running game
        on_change = getattr(self.library, "on_change", None)
        if on_change is not None:
            on_change(lambda: self.sched.soon(self._freeze_options_changed))
            # … and own jump points that someone has reset in the game settings (E99)
            on_change(lambda: self.sched.soon(self._spots_changed))
        pads = self._pads()
        # The input finds a pad that was already on, often only shortly after start: the first report after that is
        # not a "Controller connected" (2026-10-27 on every restart of the Home, e.g. after the update to 0.4.0)
        self._pads_settle_until = 0.0 if pads else self.sched.now() + self.PADS_SETTLE_S
        self._had_pads = bool(pads)
        self._known_pads = {p.get("id"): str(p.get("name", "")) for p in pads}
        self.state.update(pads=pads)
        self._shown = {a.app_id for a in self.procs.running() if a.visible}
        self.focus.overlay(HIDDEN)
        self.focus.set_foreground(None)
        self._apply()
        self._emit_running(force=True)

    # ================================================================ kleine Helfer
    def _pads(self) -> list:
        try:
            return list(self.input.pads())
        except Exception:
            _log.exception("input.pads")
            return []

    def _neutral(self) -> bool:
        try:
            return bool(self.input.all_neutral())
        except Exception:
            _log.exception("input.all_neutral")
            return True

    def _front_app(self) -> Any:
        return self.procs.by_app_id(self._front_id) if self._front_id is not None else None

    def _on_screen(self, app: Any) -> bool:
        """Does Gamescope show this app's window right now? (An app with a window but without the switch yet has the launch screen.)"""
        try:
            gfx = self.gs.get("GAMESCOPE_FOCUSED_APP_GFX")
            shown = gfx[0] if gfx else self.gs.focused_app()
        except Exception:                   # noqa: BLE001
            return True                     # cannot tell: do not hold the launch screen
        return shown == app.app_id

    def _front_facts(self) -> "lifecycle.AppFacts | None":
        """Facts about the app the person wants in front (None = the Home)."""
        app = self._front_app()
        if app is not None:
            return lifecycle.AppFacts(
                app.entry_id, app.app_id, is_game=getattr(app.spec, "kind", "") in GAME_KINDS,
                launching=app.app_id in self._launching, closing=app.app_id in self._closing,
                has_window=self._has_window(app), on_screen=self._on_screen(app), gone_home=self._detached)
        if self._front_id is None and self._preparing_front in self._preparing:
            return lifecycle.AppFacts(self._preparing_front, None, preparing=True)
        return None

    def _scene(self) -> "lifecycle.Scene":
        # within one _apply_once the facts are read from Gamescope once (several readers ask for the scene)
        if self._scene_memo is not None:
            return self._scene_memo
        return lifecycle.scene_of(self._front_facts(), self._starting_dismissed)

    def _effective_front(self) -> Any:
        """The app that is really in front (None while the Home or the launch screen shows)."""
        app_id = self._scene().front_app_id
        return self.procs.by_app_id(app_id) if app_id is not None else None

    def _starting_entry(self) -> str | None:
        """The entry whose launch screen with text (preparing, starting) is showing."""
        scene = self._scene()
        return scene.splash_entry if scene.splash_text else None

    def _top(self) -> View | None:
        return self._views[-1] if self._views else None

    def _title(self, entry_id: str, fallback: str = "") -> str:
        entry = self.library.get(entry_id)
        return entry.title if entry else (fallback or entry_id)

    def _app_title(self, app: Any) -> str:
        return self._title(app.entry_id, getattr(app.spec, "title", ""))

    def _may_freeze(self, app: Any) -> bool:
        # Request 2026-11-20: games are never paused any more. Online games lose the connection (Control Center or
        # something else in front = server kicks the player). The switch has been removed from the settings; a running,
        # still paused game is released again via the branch below (procs.thaw).
        return False

    def _has_window(self, app: Any) -> bool:
        try:
            return app.app_id in set(self.gs.focusable_apps())
        except Exception:
            return True

    def _game_seen(self, app: Any) -> bool | None:
        """Game via a launcher (spec.hide_windows, E94): did the game itself already have a window?
        None if it is not a launcher game or the focus does not know the launch (restart of the Home):
        then what would apply without this question applies (E99)."""
        if not getattr(app.spec, "hide_windows", ()):
            return None
        seen = getattr(self.focus, "game_seen", None)
        if seen is None:
            return None
        try:
            return seen(app.app_id)
        except Exception:
            _log.exception("focus.game_seen")
            return None

    def _after_game(self, app: Any) -> bool:
        """Launcher game in follow-up (E99): the game had a window, now the app has none any more,
        the helper is still reconciling save games (Ubisoft, Rockstar). Does not count as a running game
        for "… is still running - close?": a Yes would abort exactly the reconciliation."""
        return self._game_seen(app) is True and not self._has_window(app)

    @staticmethod
    def _after_game_seconds(apps: list) -> float:
        """Wait at most this long for the end of the follow-up: that of the launcher (COUCH_LAUNCHER_AFTER,
        proton._launcher_spec) plus AFTER_GAME_EXTRA_S."""
        longest = 0.0
        for app in apps:
            try:
                longest = max(longest, float((getattr(app.spec, "env", None) or {}).get("COUCH_LAUNCHER_AFTER") or 0))
            except (TypeError, ValueError):
                pass
        return longest + AFTER_GAME_EXTRA_S

    def _entry_freeze(self, app: Any) -> bool | None:
        """Option freeze of the entry (game settings); None if it does not exist."""
        try:
            entry = self.library.get(app.entry_id)
        except Exception:
            _log.exception("library.get")
            return None
        option = getattr(entry, "option", None) if entry is not None else None
        return bool(option("freeze")) if option is not None else None

    def _switch_sig(self) -> tuple:
        """What changes on a switch: app in front, Home instead of app, topmost view."""
        top = self._top()
        return (self._front_id, self._detached, top.serial if top is not None else None)

    def _freeze_options_changed(self) -> None:
        """The library has changed: did someone flip the per-game switch of a running app?
        Off: thaw immediately like the global switch. On: only pause from the next
        switch (not in the middle of the game settings)."""
        changed = False
        for app in list(self.procs.running()):
            now = self._entry_freeze(app)
            if now is None:
                continue
            before = self._freeze_opts.get(app.app_id)
            self._freeze_opts[app.app_id] = now
            if before is None or before == now:
                continue
            changed = True
            if now:
                if getattr(app.spec, "kind", "") in FREEZABLE_KINDS:
                    app.spec.freeze = True      # started with "never pause": allowed from now on
                    self._freeze_wait[app.app_id] = self._switch_sig()
            else:
                self._freeze_wait.pop(app.app_id, None)
        if changed:
            self._apply()

    def _mouse_on(self, app: Any) -> bool:
        return app.app_id in self._opti or self._mouse.get(app.app_id, bool(app.spec.mouse))

    def _pad_profile(self, app: Any) -> str:
        """What the pad does in the route "mouse": "keys" (only arrows, Enter, Escape) for apps with
        TV interface (spec.mouse == "keys", e.g. YouTube), "game" (keyboard and mouse, E64)
        for games without a controller (game setting "Controller"), "cards" (pointer, E97) for games
        that are only played with the mouse, in each case as long as nobody has switched mouse mode on in
        the Control Center; otherwise "mouse". Before everything else "opti" (E118), as long as the OptiScaler menu
        is open that optiscaler_menu opened."""
        if app.app_id in self._opti:
            return "opti"
        own = app.spec.mouse if app.spec.mouse in OWN_PROFILES else None
        return own if own and app.app_id not in self._mouse else "mouse"

    def _pad_look(self, app: Any) -> float:
        """Game mode: speed of looking around from the game settings (option pad_look)."""
        entry = self.library.get(app.entry_id) if app.entry_id else None
        try:
            return float(entry.option("pad_look")) if entry is not None else 1.0
        except (TypeError, ValueError):
            return 1.0

    def _pad_layout(self, app: Any) -> str:
        """Zeiger-Modus: Sprungstellen des Spiels (launch.spec.pad_layout, z. B. Hearthstone)."""
        from .launch.spec import pad_layout
        entry = self.library.get(app.entry_id) if app.entry_id else None
        try:
            return pad_layout(entry) if entry is not None else ""
        except Exception:
            _log.exception("Jump points for %s", app.entry_id)
            return ""

    def _pad_spots(self, app: Any) -> dict:
        """Pointer mode: the game's own jump points (option pad_spots, E99), via _pad_layout."""
        from .launch.spec import pad_spots
        entry = self.library.get(app.entry_id) if app.entry_id else None
        try:
            return pad_spots(entry) if entry is not None else {}
        except Exception:
            _log.exception("Own jump points for %s", app.entry_id)
            return {}

    @staticmethod
    def _pad_keys(app: Any) -> dict:
        """Game mode: key mapping of the game (E109), fixed at launch in spec.pad_keys
        (launch.spec.apply_pad_keys): a change in the game settings applies from the next launch."""
        keys = getattr(getattr(app, "spec", None), "pad_keys", None)
        return dict(keys) if isinstance(keys, dict) else {}

    def _spots_changed(self) -> None:
        """The library has changed: do the same own jump points still apply to the game in front?"""
        if self.input.route != "mouse" or getattr(self.input, "mouse_profile", "") != "cards":
            return
        front = self._front_app()
        held = getattr(self.input, "mouse_spots", None)
        if front is not None and held is not None and held != self._pad_spots(front):
            self._apply()

    @staticmethod
    def _optiscaler(app: Any) -> bool:
        """Did the launch run with OptiScaler (E118)? Proton only loads it with PROTON_USE_OPTISCALER=1 (launch/proton.py,
        steam_game_env); the switch in the game settings only applies from the next launch."""
        env = getattr(getattr(app, "spec", None), "env", None)
        return isinstance(env, dict) and env.get("PROTON_USE_OPTISCALER") == "1"

    def _real_mouse(self, app: Any) -> bool:
        """Mouse mode in the sense of the Control Center (key mode does not count as mouse)."""
        return self._mouse_on(app) and self._pad_profile(app) == "mouse"

    def _entry_view(self, app: Any) -> dict:
        entry = self.library.get(app.entry_id)
        if entry:
            return entry.view(True)
        return {"id": app.entry_id, "title": self._app_title(app), "running": True}

    def running_view(self) -> list[dict]:
        return [{"entryId": a.entry_id, "appId": a.app_id, "title": self._app_title(a),
                 "kind": a.spec.kind, "frozen": bool(a.frozen), "started": a.started,
                 "launching": a.app_id in self._launching,
                 # is being ended right now: do not offer "Resume" any more
                 "closing": a.app_id in self._closing,
                 # the game is gone and Aurelia is still uploading its cloud saves: the page says so instead of "Closing"
                 "syncing": a.app_id in self._syncing,
                 "optiscaler": self._optiscaler(a)}
                for a in self.procs.running()]

    def _emit_running(self, force: bool = False) -> None:
        running = self.running_view()
        if force or running != self._last_running:
            self._last_running = running
            self.rpc.emit("app.changed", {"running": running})
        self.state.update(running=running)

    def _emit_launching(self, entry_id: str, phase: str, text: str = "",
                        percent: int | None = None) -> None:
        payload: dict = {"id": entry_id, "phase": phase, "text": text, "title": self._title(entry_id)}
        if percent is not None:
            payload["percent"] = int(percent)       # only for "prepare" with measurable progress
        self.rpc.emit("app.launching", payload)

    def _emit_error(self, app: Any, title: str, message: str, code: str = CODE_GENERIC,
                    phase: str = PHASE_RUN) -> None:
        """app.error for an app that existed: with the end of its log. phase tells the
        page whether the launch failed ("start") or a running game ended ("run")."""
        path = getattr(app, "log_path", None) or paths.app_log(app.entry_id)
        self.rpc.emit("app.error", {"id": app.entry_id, "title": title, "message": message,
                                    "log": log.tail(path, 20), "code": code, "phase": phase})

    def report_launch_error(self, entry_id: str, exc: BaseException, title: str = "") -> None:
        """app.error for a launch that never came about (pre-checks of the
        launchers, disk gone, launch file missing …). code is LaunchError.reason; for "needs-exe"
        the UI opens the launch file picker. There is no log here."""
        if isinstance(exc, LaunchError):
            message = exc.message
            code = getattr(exc, "reason", "") or CODE_GENERIC
        else:
            _log.error("start of %s: %s: %s", entry_id, type(exc).__name__, exc, exc_info=exc)
            message = "Something went wrong while preparing the launch."
            code = CODE_GENERIC
        self.rpc.emit("app.error", {"id": entry_id, "title": title or self._title(entry_id),
                                    "message": message, "log": "", "code": code,
                                    "phase": PHASE_START})

    # ================================================================ Compute and apply
    def _apply(self) -> None:
        """Brings overlay, pausing, route and sys.state in line with the internal state."""
        if self._applying:              # callbacks of the services land here again
            self._dirty = True
            return
        self._applying = True
        try:
            for _ in range(8):
                self._dirty = False
                self._apply_once()
                if not self._dirty:
                    break
        finally:
            self._applying = False

    def _apply_once(self) -> None:
        self._scene_memo = None
        self._scene_memo = self._scene()
        try:
            self._apply_scene_once()
        finally:
            self._scene_memo = None

    def _apply_scene_once(self) -> None:
        top = self._top()
        if top is not None:
            mode = top.mode
        elif self._hold_mode is not None:
            mode = self._hold_mode
        else:
            mode = HIDDEN
        if self.focus.overlay_mode != mode:
            self.focus.overlay(mode)
        # The notification window stays on screen above the overlay (the focus manager keeps it a hair less opaque than the overlay,
        # so Gamescope draws it as a notification next to the overlay)
        toast_on = self.sched.now() < self._toast_until
        if toast_on != self._toast_shown:
            self._toast_shown = toast_on
            self.focus.toast_visible(toast_on)          # notifications and hints are a layer of their own, not part of the overlay

        set_pending = getattr(self.focus, "set_pending", None)
        if set_pending is not None:
            set_pending(tuple(self._launching))      # windows of starting apps stay focusable behind the front one
        intended = self._front_app()
        front = self._effective_front()
        blocked = mode == ACTIVE
        takes_input = bool(top and top.takes_input)

        if self._freeze_wait:
            sig = self._switch_sig()
            for app_id, at in list(self._freeze_wait.items()):
                if at != sig:
                    del self._freeze_wait[app_id]   # switched: the per-game switch applies now
        for app in list(self.procs.running()):
            if app.app_id not in self._freeze_opts:
                opt = self._entry_freeze(app)
                if opt is not None:
                    self._freeze_opts[app.app_id] = opt
            if (app.app_id in self._launching or app.app_id in self._closing
                    or app.entry_id in self._preparing):
                continue                # still loading or is about to end
            if not self._may_freeze(app):
                if app.frozen:
                    self.procs.thaw(app)    # must not be (or no longer be) paused: switch off
                continue
            if app.frozen:
                continue
            if getattr(app.spec, "freeze_needs_window", False) and not self._has_window(app):
                continue                # Steam without a game window (E57): is ending right now, do not hold on
            if self._game_seen(app) is False:
                continue                # launcher uncovered, game not there yet: login, patch continue (E99)
            is_intended = intended is not None and app.app_id == intended.app_id
            is_front = front is not None and app.app_id == front.app_id
            if not is_intended or (blocked and is_front):
                self._freeze(app)

        key = (front.app_id, blocked, takes_input) if front is not None else None
        if key != self._key:
            self._key = key
            self._settled = False
            self.sched.cancel(self._settle_timer)
            self._settle_timer = None
            if front is not None and not blocked:
                self._begin_settle()

        web_pointer = self._web_on_top() and not self._web_pointer_failed
        if self._web is not None and (web_pointer, self._web_pointer_failed) != getattr(self, "_traced_web", None):
            self._traced_web = (web_pointer, self._web_pointer_failed)
            _log.info("Small web window: pointer %s, failed %s, top view %s", web_pointer, self._web_pointer_failed,
                      getattr(self._top(), "name", None))
        scene = self._scene()
        mouse_ready = front is not None and self._settled and not blocked and self._mouse_on(front)
        route = lifecycle.route_of(scene, overlay_takes_input=takes_input, web_pointer=web_pointer, mouse_ready=mouse_ready)
        profile = self._pad_profile(front) if route == "mouse" and not web_pointer else "mouse"
        # If the Home or the Control Center lies over a running app, only couch reads the pad
        # (Kodi, YouTube, browser would otherwise read along and react to operating the overlay); likewise in the
        # OptiScaler menu (E118), as far as the game does not read the pad via hidraw
        exclusive = lifecycle.exclusive_of(route, any_running=any(True for _ in self.procs.running()), profile=profile,
                                           web_pointer=web_pointer)
        set_exclusive = getattr(self.input, "set_exclusive", None)
        if set_exclusive is not None:
            set_exclusive(exclusive)
        look = self._pad_look(front) if profile == "game" else 1.0
        layout = self._pad_layout(front) if profile == "cards" else ""
        spots = self._pad_spots(front) if route == "mouse" and profile == "cards" else {}
        keys = self._pad_keys(front) if profile == "game" else {}      # E109; mouse mode has none
        if web_pointer != self._web_pointer_on or self.input.route != route or (route == "mouse" and (getattr(self.input, "mouse_profile", profile) != profile
                                                               or getattr(self.input, "mouse_look", look) != look
                                                               or getattr(self.input, "mouse_layout", layout) != layout
                                                               or getattr(self.input, "mouse_keys", keys) != keys)):
            self._web_pointer_on = web_pointer
            display = (self.gs.display_name() if web_pointer else self.gs.game_display()) if route == "mouse" else None
            self.input.set_route(route, display, profile=profile, look=look, layout=layout, keys=keys)
            sink = getattr(self.input, "_sink", None)
            if web_pointer:
                _log.info("Small web window: pad as mouse on %s (sink %s, front %s)", display, type(sink).__name__,
                          front.entry_id if front is not None else None)
            if web_pointer and sink is None:        # no pointer possible here: the pad drives the page as before
                self._web_pointer_failed = True
                self.input.set_route("overlay")
                self._web_pointer_on = False
            elif web_pointer and hasattr(sink, "warp"):
                try:
                    sink.warp(0.5, 0.5)             # the arrow starts in the middle of the page
                except Exception:                   # noqa: BLE001
                    _log.exception("Pointer to the middle of the small web window")
            if route == "mouse" and profile == "mouse" and not web_pointer and front is not None and front.spec.mouse is True:
                self._mouse_hint(front)
            elif route == "mouse" and profile == "cards":
                self._cards_hint(front, layout, spots)
            elif route == "mouse" and profile == "opti":
                self._opti_hint(front)
        # Own jump points (E99) separately: they change in the game (saved, reset), and that
        # must not rebuild the mouse (a held click would drop)
        set_spots = getattr(self.input, "set_spots", None)
        if set_spots is not None and route == "mouse" and getattr(self.input, "mouse_spots", spots) != spots:
            set_spots(spots)

        if not scene.splash_text and self._starting_dismissed is not None and self._preparing_front not in self._preparing \
                and not any(l.entry_id == self._starting_dismissed for l in self._launching.values()):
            self._starting_dismissed = None             # that launch is over: a new one for the same entry shows again
        view = (scene.phase, scene.base, scene.splash_entry, scene.splash_text, front.entry_id if front is not None else None, self._detached)
        if view != getattr(self, "_traced_view", None):
            self._traced_view = view
            _log.info("scene: phase=%s base=%s splash=%s text=%s foreground=%s detached=%s front_id=%s launching=%s preparing=%s views=%s", *view,
                      self._front_id, [self._launching[a].entry_id for a in self._launching], sorted(self._preparing), [v.name for v in self._views])
        self.state.update(
            foreground=front.entry_id if front is not None else None,
            # What the Home window shows: the launch screen while a game is starting, running or without a window (the
            # screen under the game), otherwise the Home. text: title, progress and cancel hint (preparing, starting).
            base={"kind": scene.base, "entry": scene.splash_entry, "text": scene.splash_text, "under": scene.splash_under},
            starting=self._starting_entry(),
            overlay=mode,
            # The mouse mode wanted for the app in front, not the currently applying route: under the
            # Control Center the route is "overlay", and its switch must know the state
            mouseMode=bool(front is not None and self._real_mouse(front)),
            visible=front is None or mode != HIDDEN or self._toast_shown,
            # Saver open (E99): it is passive like a notification, but covers the Home completely;
            # the Home page then counts as invisible and rests (core/store.js)
            saver=self.saver_open(),
        )
        self._emit_running()
        home_muted = front is not None              # an app in front covers the Home: the Home page makes no sound
        if home_muted != self._home_muted:
            self._home_muted = home_muted
            ui = getattr(self.app, "ui", None)
            if ui is not None and hasattr(ui, "set_role_muted"):
                ui.set_role_muted("home", home_muted)

    def _freeze(self, app: Any) -> None:
        try:
            self.input.rumble("stop")   # otherwise the pad keeps rumbling while the game stands still
        except Exception:
            _log.exception("rumble stop")
        self.procs.freeze(app)

    # ---------------------------------------------------------------- neutral + 150 ms
    def _begin_settle(self) -> None:
        now = self.sched.now()
        self._settle_started = now
        self._neutral_since = now if self._neutral() else None
        self._settle_wait(now)

    def _settle_delay(self) -> float:
        return float(self.config.get("shell.resume_delay_ms", 150)) / 1000.0

    def _settle_wait(self, now: float) -> None:
        # check on a timer; the last check falls exactly at the end of the wait time
        wait = float(SETTLE_POLL_MS)
        if self._neutral_since is not None:
            left = (self._neutral_since + self._settle_delay() - now) * 1000.0
            wait = min(wait, max(1.0, left))
        self._settle_timer = self.sched.later(wait, self._settle_tick)

    def _settle_tick(self) -> None:
        self._settle_timer = None
        if self._key is None or self._settled:
            return
        now = self.sched.now()
        if self._neutral():
            if self._neutral_since is None:
                self._neutral_since = now
            if now - self._neutral_since >= self._settle_delay() - 1e-6:
                self._settle_done()
                return
        else:
            self._neutral_since = None
        if now - self._settle_started >= SETTLE_MAX_S:
            _log.warning("Pad does not become neutral; the app continues anyway")
            self._settle_done()
            return
        self._settle_wait(now)

    def _settle_done(self) -> None:
        self._settled = True
        front = self._effective_front()
        if front is not None and front.frozen and self.focus.overlay_mode != ACTIVE:
            self.procs.thaw(front)
        self._apply()
        self._key_when_running()

    # ================================================================ Views in the overlay
    def open_view(self, name: str, params: dict | None = None, mode: str = ACTIVE,
                  takes_input: bool = True, app_id: int | None = None,
                  on_close: Callable[[Any], None] | None = None) -> View:
        top = self._top()
        if top is not None and top.name == name and name != "confirm":
            top.params = dict(params or {})         # the same view: only new details
            view = top
        else:
            view = View(name, dict(params or {}), mode, takes_input, app_id, on_close,
                        serial=next(self._serials))
            self._views.append(view)
        self._end_hold()
        self._emit_open(view)
        self._apply()
        return view

    def _emit_open(self, view: View) -> None:
        if self._web is not None:                   # the small web window only appears under its own view, never under another
            ui = getattr(self.app, "ui", None)
            if ui is not None:
                ui.web_show(self._web.get("view") in (None, view))
        _log.info("OVTRACE open %s serial=%s views=%s", view.name, view.serial, [v.name for v in self._views])
        self.rpc.emit("overlay.open", {"view": view.name, "params": view.params,
                                       "serial": view.serial}, target="overlay")

    def close_view(self, view: View | None = None, result: Any = None, hold: bool = True) -> None:
        """Closes a view (default: the topmost). hold=False if the page itself
        reported that it is done."""
        view = view or self._top()
        if view is None or view not in self._views:
            return
        self._remove_views([view], result, hold)
        self._apply()

    def _remove_views(self, views: list[View], result: Any = None, hold: bool = True) -> None:
        if not views:
            return
        old_top = self._top()
        _log.info("OVTRACE remove %s hold=%s (views before: %s)", [v.name for v in views], hold, [v.name for v in self._views])
        for view in views:
            if view not in self._views:
                continue
            self._views.remove(view)
            self.sched.cancel(view.timer)
            if view is self._osk:
                self._osk = None
            if view.on_close:
                try:
                    view.on_close(result)
                except Exception:
                    _log.exception("on_close of %s", view.name)
        top = self._top()
        if top is old_top:
            return
        if top is not None:
            self._emit_open(top)
            self.focus.refresh_blur()
        else:
            self.rpc.emit("overlay.close", {}, target="overlay")
            if hold and old_top is not None:
                self.focus.fade_blur(CLOSE_GRACE_MS - 70)
            if hold and old_top is not None:
                self._hold_mode = old_top.mode
                self.sched.cancel(self._hold_timer)
                self._hold_timer = self.sched.later(CLOSE_GRACE_MS, self._hold_over)

    def _drop_views(self, keep: Callable[[View], bool] = lambda v: False, hold: bool = True) -> None:
        self._remove_views([v for v in self._views if not keep(v)], None, hold)

    def _end_hold(self) -> None:
        self.sched.cancel(self._hold_timer)
        self._hold_timer = None
        self._hold_mode = None

    def _hold_over(self) -> None:
        self._hold_timer = None
        self._hold_mode = None
        self._apply()

    def page_ready(self, role: str) -> None:
        """A page has (again) reported its first picture. After a crash of the
        web process the overlay page no longer knows what it should show."""
        top = self._top()
        if role == "overlay" and top is not None:
            self._emit_open(top)

    def page_closed(self, name: str | None = None, serial: Any = None) -> None:
        """RPC overlay.close: the page reports that it is done. It names the name and
        sequence number of the view: a late report for an already closed
        view must not close a same-named view that has meanwhile been newly opened."""
        _log.info("OVTRACE page_closed %s serial=%s views=%s hold=%s", name, serial, [v.name for v in self._views], self._hold_mode)
        if not self._views and self._hold_mode is not None:
            self._end_hold()            # answer to our overlay.close: hide window now
            self._apply()
            return
        top = self._top()
        if top is None or (name and name != top.name):
            return
        if serial is not None and serial != top.serial:
            return
        self.close_view(top, None, hold=False)

    # ---------------------------------------------------------------- Confirmation prompts
    def confirm(self, title: str, text: str = "", buttons: list[dict] | None = None,
                default: Any = "no", timeout: float = 0, app_id: int | None = None,
                extra: dict | None = None) -> Future:
        """Confirmation prompt in the overlay. The Future delivers the value of the chosen button; circle,
        PS key and timeout deliver default. extra: additional information for the page
        (e.g. powerKey: the power button's prompt, E38)."""
        fut: Future = Future()
        cid = "c%d" % next(self._ids)
        buttons = buttons or [{"value": "yes", "label": "Yes"}, {"value": "no", "label": "No"}]

        def closed(result: Any) -> None:
            if not fut.done():
                fut.set_result(default if result is None else result)
        params = {**(extra or {}), "id": cid, "title": title, "text": text, "buttons": buttons,
                  "default": default, "timeout": timeout}
        view = self.open_view("confirm", params, mode=ACTIVE, takes_input=True, app_id=app_id,
                              on_close=closed)
        if timeout and timeout > 0:
            view.timer = self.sched.later(timeout * 1000, lambda: self.close_view(view, default))
        fut.cid = cid                               # type: ignore[attr-defined]
        return fut

    def confirm_result(self, cid: str, value: Any) -> None:
        for view in self._views:
            if view.name == "confirm" and view.params.get("id") == cid:
                self.close_view(view, value, hold=False)
                return

    # ---------------------------------------------------------------- Mitteilungen
    def on_toast(self, item: dict | None = None) -> None:
        """Notification: show the notification layer as long as it is up (no input, app keeps running). The duration is
        the same that goes to the page with the toast event (Notifications.seconds, limited to 2 to 30 s):
        with a hand-set value outside that, the overlay would otherwise disappear before the fade-in."""
        self._show_passive(self._toast_seconds() + 0.8)   # plus exit animation

    def _toast_seconds(self) -> float:
        same = getattr(getattr(self.app, "notify", None), "seconds", None)
        return same() if callable(same) else float(self.config.get("notify.seconds", 5))

    def ui_toast(self, p: dict) -> None:
        """A notification a page made itself (Control Center, Home): it goes to the toast window like all the others. Every page keeps
        its own stack, so two windows drawing notifications would put the second one on top of the first."""
        item = {k: p[k] for k in ("title", "body", "icon", "sound", "id") if p.get(k) is not None}
        if not (item.get("title") or item.get("body")):
            return
        self.rpc.emit("toast", {**item, "seconds": self._toast_seconds()})
        self.on_toast(item)

    def _show_passive(self, seconds: float) -> None:
        """Keep the notification layer visible for seconds (its own window: no input, the overlay is not involved)."""
        until = self.sched.now() + seconds
        if until <= self._toast_until:
            self._apply()                   # a longer fade-in is already running
            return
        self._toast_until = until
        self.sched.cancel(self._toast_timer)
        self._toast_timer = self.sched.later(seconds * 1000 + 20, self._toast_over)
        self._apply()

    def _toast_over(self) -> None:
        self._toast_timer = None
        self._apply()

    def _mouse_hint(self, app: Any) -> None:
        """The very first time in mouse mode (browser, desktop, EmuDeck) the page learns that
        it should explain the mapping: event hint {id: "mouse-mode"}. This is remembered in
        the settings so that the hint does not come back at every start."""
        if self._mouse_hinted:
            return
        self._mouse_hinted = True
        try:
            if self.config.get("hints.mouse_mode_seen", False):
                return
            self.rpc.emit("hint", {"id": HINT_MOUSE, "entryId": app.entry_id,
                                   "seconds": HINT_SECONDS})
            self.config.set("hints.mouse_mode_seen", True)
            self._show_passive(HINT_SECONDS + 0.8)
        except Exception:
            _log.exception("Mouse mode hint")

    def _cards_hint(self, app: Any, layout: str, spots: dict | None = None) -> None:
        """Pointer mode (E97): on the first launches of a game the page shows the mapping
        (event hint {id: "cards-mode", layout, spots?}); counted per game in hints.cards_seen.
        spots: keys with their own jump point (E99), only if there are any."""
        if app.app_id in self._cards_hinted:
            return
        self._cards_hinted.add(app.app_id)
        try:
            seen = self.config.get("hints.cards_seen", {})
            seen = seen if isinstance(seen, dict) else {}
            count = int(seen.get(app.entry_id, 0) or 0)
            if count >= CARDS_HINT_STARTS:
                return
            hint = {"id": HINT_CARDS, "entryId": app.entry_id, "layout": layout, "seconds": HINT_CARDS_SECONDS}
            if spots:
                hint["spots"] = sorted(spots)
            self.rpc.emit("hint", hint)
            self.config.set("hints.cards_seen", {**seen, app.entry_id: count + 1})
            self._show_passive(HINT_CARDS_SECONDS + 0.8)
        except Exception:
            _log.exception("Pointer mode hint")

    def _opti_hint(self, app: Any) -> None:
        """OptiScaler menu (E118): the page shows the mapping (event hint {id: "opti-mode"}), the first
        OPTI_HINT_TIMES times; counted in hints.opti_seen."""
        try:
            count = int(self.config.get("hints.opti_seen", 0) or 0)
            if count >= OPTI_HINT_TIMES:
                return
            self.rpc.emit("hint", {"id": HINT_OPTI, "entryId": app.entry_id, "seconds": HINT_SECONDS})
            self.config.set("hints.opti_seen", count + 1)
            self._show_passive(HINT_SECONDS + 0.8)
        except Exception:
            _log.exception("OptiScaler menu hint")

    # ================================================================ Eingabe
    def on_spot(self, name: str, spot: dict) -> None:
        """Pointer mode (E99): Create held + jump key has saved the pointer position. Store it per game as
        option pad_spots (applies immediately and at every launch) and confirm briefly."""
        from .library.model import pad_spots_value
        front = self._front_app()
        if front is None or not front.entry_id or self.input.route != "mouse" or self._pad_profile(front) != "cards":
            self._spots_back()
            return
        try:
            value = pad_spots_value({**self._pad_spots(front), name: spot})
            self.library.set_option(front.entry_id, "pad_spots", value)
        except (KeyError, ValueError) as e:
            _log.warning("Jump point %s for %s not saved: %s", name, front.entry_id, e)
            self._spots_back()
            return
        notify = getattr(self.app, "notify", None)
        if notify is not None:
            try:
                # important: answer to the player's own gesture, even if notifications in the game are off
                notify.push("Jump point for %s saved" % SPOT_LABELS.get(name, name), self._app_title(front),
                            icon="gamepad", important=True)
            except Exception:
                _log.exception("Jump point notification")

    def _spots_back(self) -> None:
        """Not saved: the input service has already taken the position and gets back the state
        that _apply_once would give it (the library or none). Otherwise R1 would jump to a position
        that is stored nowhere and is missing at the next launch (E99)."""
        set_spots = getattr(self.input, "set_spots", None)
        if set_spots is None:
            return
        front = self._effective_front()
        cards = front is not None and self.input.route == "mouse" and self._pad_profile(front) == "cards"
        try:
            set_spots(self._pad_spots(front) if cards else {})
        except Exception:
            _log.exception("Returning jump points")

    # ---------------------------------------------------------------- Small web window (overlay of pages and purchases)
    def web_open(self, url: str) -> Future:
        """Shows the page in a small window over the game, like the Steam overlay (ui.web_open). The pad drives it: arrows move the
        focus, Cross activates (text field: keyboard), L/R scroll, Circle closes. The Future ends when it closes, with
        {"ok": True, "url": <steam://… where the page ended, or None>}; {"ok": False} if it could not be opened."""
        fut: Future = Future()
        ui = getattr(self.app, "ui", None)
        if ui is None or not hasattr(ui, "web_open") or self.ending:
            fut.set_result({"ok": False})
            return fut
        if self._web is not None:
            self._web_done(None)
        state: dict = {"fut": fut, "steam": None, "view": None}
        self._web = state
        self._web_pointer_failed = False
        front = self._effective_front()
        width, height = ui.web_size()
        # The view (darkened background, ring around it, caption) opens right away; the small window itself follows shortly after, with the account's cookies
        state["view"] = self.open_view("web", {"url": url, "w": width, "h": height}, mode=ACTIVE, takes_input=True,
                                       app_id=front.app_id if front is not None else None,
                                       on_close=lambda result: self._web_closed(state))
        from . import steamweb
        if not steamweb.is_steam_url(url):
            self._web_start(state, url, ())
        else:
            cookies = steamweb.cached()
            if cookies:
                self._web_start(state, url, cookies)
            else:                                   # primeira vez (ou token vencido): o Aurelia entrega em ~2 s
                work = self._background(steamweb.fetch)
                work.add_done_callback(lambda f: self.sched.soon(lambda: self._web_start(state, url, f.result() if not f.exception() else ())))
        return fut

    def _web_start(self, state: dict, url: str, cookies: Any) -> None:
        if self._web is not state:
            return
        ui = self.app.ui
        if not ui.web_open(url, lambda uri: self._web_done(uri, state), cookies, lambda: self._web_done(None, state)):
            state["failed"] = True
            self._web_done(None, state)

    def web_cancel(self) -> None:
        """The game that asked for the page has ended: the small window closes."""
        if self._web is not None:
            self._web_done(None)

    def _web_done(self, uri: str | None, state: dict | None = None) -> None:
        st = state or self._web
        if st is None or st is not self._web:
            return
        if uri:
            st["steam"] = uri
        view = st.get("view")
        if view is not None and view in self._views:
            self.close_view(view)                   # on_close → _web_closed
        else:
            self._web_closed(st)

    def _web_closed(self, st: dict) -> None:
        if self._web is not st:
            return
        self._web = None
        ui = getattr(self.app, "ui", None)
        if ui is not None:
            ui.web_close()
        fut = st.get("fut")
        if fut is not None and not fut.done():
            fut.set_result({"ok": not st.get("failed"), "url": st.get("steam")})

    def _web_on_top(self) -> bool:
        top = self._top()
        return self._web is not None and top is not None and top.name == "web"

    def _web_button(self, button: str, repeat: bool) -> None:
        ui = self.app.ui
        if button in ("up", "down", "left", "right"):
            ui.web_call("__vorbis.move(%s)" % json.dumps(button))
        elif button in ("l1", "l2"):
            ui.web_call("__vorbis.scroll(-420)")
        elif button in ("r1", "r2"):
            ui.web_call("__vorbis.scroll(420)")
        elif repeat:
            return
        elif button == "cross":
            ui.web_call("__vorbis.activate()", self._web_activated)
        elif button in ("circle", "options"):
            self._web_done(None)

    def _web_activated(self, info: Any) -> None:
        if not isinstance(info, dict) or info.get("kind") != "edit" or self._web is None:
            return
        ui = self.app.ui
        ui.web_show(False)                          # the keyboard covers the area of the small window
        fut = self.osk_open("field", str(info.get("value") or ""), str(info.get("label") or "")[:80], bool(info.get("secret")))

        def finished(f: Future) -> None:
            def apply() -> None:
                if self._web is None:
                    return
                ui.web_show(True)
                try:
                    result = f.result()
                except Exception:                   # noqa: BLE001
                    result = {"cancelled": True}
                if isinstance(result, dict) and not result.get("cancelled"):
                    ui.web_call("__vorbis.setText(%s)" % json.dumps(str(result.get("text") or "")))
            self.sched.soon(apply)
        if hasattr(fut, "add_done_callback"):
            fut.add_done_callback(finished)


    def on_button(self, button: str, repeat: bool = False) -> None:
        if self._web_on_top():                      # the small web window drives the pad on its own
            self._web_button(button, repeat)
            return
        route = self.input.route
        if self._osk is not None and not repeat and button in ("l1", "r1", "l2", "r2", "l3", "r3", "square", "triangle", "options"):
            _log.info("Keyboard: pad %s (route %s)", button, route)      # permanent: pad keys of the keyboard
        if route in ("home", "overlay"):
            self.rpc.emit("pad", {"button": button, "repeat": bool(repeat)}, target=route)
        elif route == "mouse" and button == "triangle" and not repeat:
            # In mouse mode the input service only passes through Triangle: on-screen keyboard
            # for the app in front (browser, desktop; blueprint E14)
            try:
                self.osk_open("app")
            except RpcError as e:
                _log.info("On-screen keyboard: %s", e.message)
        elif route == "mouse" and button == "options" and not repeat:
            # OptiScaler menu (E118): Options pressed Insert and closed the menu
            front = self._effective_front()
            if front is not None and front.app_id in self._opti:
                self._opti.discard(front.app_id)
                self._apply()

    def on_ps(self, kind: str, progress: float = 0.0) -> None:
        if standalone.installer_mode():
            return          # the system is being installed: no Control Center, no power menu, no screenshots; the installer has its own screens
        if kind in ("short", "long") and self.ending:
            # The panel "The console is shutting down …" blocks input: PS would otherwise close the
            # Control Center together with the panel or lead the Home underneath back (it became operable)
            _log.info("PS %s skipped: the console is shutting down", kind)
            return
        if kind == "short":
            self.rpc.emit("ps", {"kind": "short"})
            self._ps_short()
        elif kind == "long":
            self.rpc.emit("ps", {"kind": "long"})
            self._ps_long()
        elif kind == "options":
            self._ps_options(float(progress))
        elif kind == "options-done":            # the input service reports the end of the 3 s separately
            self._ps_options(1.0)
        elif kind == "options-cancel":
            self._ps_options_cancel()
        elif kind == "keyboard":
            self._ps_keyboard()
        elif kind in ("create", "create-solo"):
            # Bildschirmfoto (capture.py): PS + Create bzw. Create allein, in jeder Route
            if self.capture is not None:
                self.capture(kind)

    def _ps_keyboard(self) -> None:
        """PS + Square (like Steam + X): opens or closes the keyboard that types into the app in front. Only with an
        app in front; in the Home there is nothing to type (the fields open their own keyboard there)."""
        if self.ending or self._effective_front() is None:
            return
        if self._osk is not None:
            self.close_view(self._osk, None, hold=False)
            return
        try:
            self.osk_open("app")
        except RpcError as e:
            _log.info("PS + Square: no keyboard (%s)", e)

    def front_title(self) -> str | None:
        """Title of the app in front (for file names), None in the Home."""
        front = self._front_app()
        return self._app_title(front) if front is not None else None

    def _ps_short(self) -> None:
        top = self._top()
        if top is not None and top.name == "screens":
            # A screen that the Control Center opened (Settings …): opening it dropped the Control Center, so closing the screen would leave
            # nothing. PS over it brings the Control Center back (it replaces the screen).
            self.open_control_center()
            return
        if top is not None and top.takes_input:
            self.close_view(top)                    # PS closes whatever is open (prompt = default)
            return
        self.open_control_center()

    def open_control_center(self, section: str = "", by_power_key: bool = False, chat_with: dict | None = None) -> None:
        front = self._effective_front()
        self._drop_views(lambda v: v.name != "quit-progress", hold=False)
        params: dict = {"entryId": front.entry_id if front is not None else None}
        if section:
            params["section"] = section
        if chat_with:
            params["panel"] = "friends"             # the Friends panel, straight into this friend's conversation ({id, name})
            params["chatWith"] = chat_with
        if by_power_key:
            params["byPowerKey"] = True
        self.open_view("cc", params, mode=ACTIVE, takes_input=True,
                       app_id=front.app_id if front is not None else None)

    # ------------------------------------------------------------ Bildschirmschoner (idle.py)
    def open_saver(self) -> bool:
        """Passive over Home or game (the game keeps running, E82), but takes the pad: the first
        press closes it. evdev/joydev readers do not get it (grab), hidraw readers like Proton
        in controller mode "direct" do (E56). Never over prompts, keyboard, power."""
        top = self._top()
        if self.ending or (top is not None and top.name not in ("cc", "saver")):
            return False
        front = self._effective_front()
        # Over the Control Center it stays active: otherwise the saver would thaw the game that
        # stands under the Control Center, and it would keep running unattended (E99)
        mode = ACTIVE if top is not None and top.mode == ACTIVE else PASSIVE
        self.open_view("saver", {}, mode=mode, takes_input=True,
                       app_id=front.app_id if front is not None else None)
        return True

    def close_saver(self) -> None:
        views = [v for v in self._views if v.name == "saver"]
        if views:
            self._remove_views(views, None, False)
            self._apply()

    def saver_open(self) -> bool:
        return any(v.name == "saver" for v in self._views)

    def front_kind(self) -> str | None:
        """Kind of the app in front (LaunchSpec.kind), None in the Home."""
        front = self._front_app()
        return getattr(getattr(front, "spec", None), "kind", None) if front is not None else None

    def key_menu_open(self) -> bool:
        """Is the power menu that the power button opened on top (E38)?"""
        top = self._top()
        return top is not None and top.name == "cc" and bool(top.params.get("byPowerKey"))

    def _ps_long(self) -> None:
        if self._front_app() is not None:
            self.go_home()
        else:
            self._drop_views()                      # Home is already in front: only close menus
            self._apply()

    def _ps_options(self, progress: float) -> None:
        front = self._effective_front()
        top = self._top()
        if front is None or (top is not None and top.takes_input):
            return
        progress = max(0.0, min(1.0, progress))
        if top is None or top.name != "quit-progress":
            self.open_view("quit-progress", {"entryId": front.entry_id,
                                             "title": self._app_title(front), "progress": progress},
                           mode=PASSIVE, takes_input=False, app_id=front.app_id)
        self.rpc.emit("ps", {"kind": "options", "progress": progress})
        if progress >= 1.0 and front.app_id not in self._closing:
            if self._ask_before_close(front):
                return
            self.close_app(front)

    def close_note(self, app: Any) -> str | None:
        """E141: the sentence of a close_guard (what closing would abort right now), otherwise None. Does not raise."""
        guard = self.close_guards.get(getattr(app, "entry_id", ""))
        if guard is None:
            return None
        try:
            text = guard(app)
        except Exception:
            _log.exception("close_guard of %s", app.entry_id)
            return None
        return str(text) if text else None

    def _ask_before_close(self, app: Any) -> bool:
        """PS + Options (E141): if a close_guard reports something, ask first (focus on "Cancel"); True = asked."""
        if app.app_id in self._close_asked:
            return True
        note = self.close_note(app)
        if not note:
            return False
        self._close_asked.add(app.app_id)
        self._remove_views([v for v in self._views if v.name == "quit-progress" and v.app_id == app.app_id])
        title = self._app_title(app)
        asked = self.confirm(CLOSE_BUSY_TITLE % title, note, [{"value": "yes", "label": CLOSE_BUSY_OK},
                                                              {"value": "no", "label": "Cancel"}],
                             default="no", app_id=app.app_id)

        def answered(fut: Future) -> None:
            self._close_asked.discard(app.app_id)
            still = self.procs.by_app_id(app.app_id)
            if fut.result() == "yes" and still is not None and still.app_id not in self._closing:
                self.close_app(still)
        asked.add_done_callback(answered)
        return True

    def _ps_options_cancel(self) -> None:
        self.rpc.emit("ps", {"kind": "options", "progress": 0.0, "cancelled": True})
        self._remove_views([v for v in self._views if v.name == "quit-progress"
                            and v.app_id not in self._closing])
        self._apply()

    # ------------------------------------------------------------ after waking up
    RESUME_WINDOW_MS = 30_000
    PADS_SETTLE_S = 5.0                 # pads that show up this soon after start were already connected
    RESUME_HINT_MS = 90_000

    def after_resume(self) -> None:
        """Woke up (idle.ResumeWatch). On waking, the PC restarts all USB devices, including
        the Bluetooth chip; the connection with which the PS button woke it breaks off and
        the controller goes off (2026-10-21). Without a controller, therefore a hint to press
        PS once more; the pad may also only drop out a few seconds after waking."""
        self._resume_until = self.sched.now() + self.RESUME_WINDOW_MS / 1000
        self.sched.later(4000, self._resume_check)

    def _resume_check(self) -> None:
        if self._pads() or self.ending or any(v.name == "disconnected" for v in self._views):
            return
        top = self._top()
        if top is not None and top.takes_input:
            return
        self.open_view("disconnected", {"resume": True, "connected": False}, mode=PASSIVE, takes_input=False)
        self.sched.later(self.RESUME_HINT_MS, self._resume_hint_done)

    def _resume_hint_done(self) -> None:
        views = [v for v in self._views if v.name == "disconnected" and v.params.get("resume")]
        if views:
            self._remove_views(views, None, False)
            self._apply()

    def on_pads_changed(self) -> None:
        pads = self._pads()
        self.state.update(pads=pads)
        front = self._effective_front()
        shown = next((v for v in self._views if v.name == "disconnected"), None)
        if shown is not None and shown.params.get("resume") and pads:
            # connected again after waking: hint gone, the notification "Controller connected" suffices
            self._remove_views([shown], None, False)
            self._apply()
            shown = None
        elif not pads and self.sched.now() < self._resume_until and shown is None:
            self.sched.later(1500, self._resume_check)       # only dropped out after waking
        if not pads and self._had_pads and front is not None and front.spec.kind in GAME_KINDS:
            # last pad gone, game in front (finding 24): pause and show hint
            if shown is None and (self._top() is None or not self._top().takes_input):
                self._drop_views(hold=False)
                self.open_view("disconnected", {"entryId": front.entry_id, "connected": False},
                               mode=ACTIVE, takes_input=True, app_id=front.app_id)
        elif pads and shown is not None:
            shown.params = {**shown.params, "connected": True}
            if shown is self._top():
                self._emit_open(shown)
        self._had_pads = bool(pads)
        self._pad_toasts(pads, quiet=any(v.name == "disconnected" for v in self._views))

    def _pad_toasts(self, pads: list, quiet: bool) -> None:
        """Notifications about the pads: connected, disconnected, battery below 15 % (finding 24).
        quiet: the "Controller disconnected" hint is already shown large in the overlay."""
        notify = getattr(self.app, "notify", None)
        now = {p.get("id"): p for p in pads}
        before = self._known_pads
        settling = self.sched.now() < self._pads_settle_until
        self._pads_settle_until = 0.0           # only the first report after start
        self._known_pads = {pid: str(p.get("name", "")) for pid, p in now.items()}
        if notify is None:
            return
        for pid, pad in now.items():
            name = str(pad.get("name", ""))
            if pid not in before and not quiet and not settling:
                notify.push("Controller connected", name, icon="gamepad")
            battery = pad.get("battery")
            if isinstance(battery, (int, float)) and not pad.get("charging"):
                if battery <= 15 and pid not in self._low_battery:
                    self._low_battery.add(pid)
                    notify.push("Controller battery low", "%s: %d %% left" % (name, battery),
                                icon="battery")
                elif battery >= 25:
                    self._low_battery.discard(pid)
            else:
                self._low_battery.discard(pid)
        for pid, name in before.items():
            if pid not in now:
                # _low_battery stays: a pad that is switched off and on again with an empty battery does not report
                # itself anew every time (2026-10-27 three times in one evening); only charging or 25 % resets it
                if not quiet:
                    notify.push("Controller disconnected", name, icon="gamepad")

    # ================================================================ Vordergrund
    def go_home(self) -> None:
        """Back to the Home; the app stays (paused) in the background."""
        if self._starting_entry() is not None:
            self._starting_dismissed = self._starting_entry()       # the launch goes on behind the Home
        self._front_id = None
        self._set_detached(False)
        self._drop_views()
        self.focus.set_foreground(None)
        self._apply()

    def focus_app(self, app: Any, explicit: bool = False) -> None:
        """Tile of a running app: to the front, continue only with a neutral pad. explicit: the person chose it in the
        Control Center, so the guard against a stray press after a launch does not apply."""
        starting = self._starting_entry()
        if (starting is not None and app.entry_id != starting and not explicit
                and time.monotonic() - self._launch_clicked < LAUNCH_SETTLE_S):
            return                          # a press that was meant for the launch (it lands on another card meanwhile) must not pull the loading screen away
        if app.app_id in self._launching:
            # Still loading: its loading screen is its screen. Switching to it shows that screen again (the page follows
            # state.starting); the window comes to the front by itself when it appears
            self._bring_front(app)
            return
        if app.app_id in self._closing:
            # Otherwise the game would run on for a few more seconds and then be killed hard
            raise RpcError("“%s” is closing." % self._app_title(app), "Closing")
        reveal = self.reveal.get(app.entry_id)
        if reveal is not None and not self._has_window(app):
            # E139: in the background without a window (Discord with --start-minimized): have it show first. The app is in front
            # right away anyway; when its window comes, Gamescope shows it by itself (otherwise after DETACH_MS the Home again)
            try:
                reveal(app)
            except Exception:
                _log.exception("Showing window of %s", app.entry_id)
        self._bring_front(app)

    def _bring_front(self, app: Any) -> None:
        if self._starting_dismissed == app.entry_id:
            self._starting_dismissed = None         # the person came back to it: its launch screen shows again
        self._front_id = app.app_id
        self._set_detached(False)
        self._shown.add(app.app_id)
        self._drop_views(lambda v: v.name == "confirm")
        self.focus.set_foreground(app.app_id)
        self._key = None                    # wait for a neutral pad again even for the same app
        self._apply()

    def _set_detached(self, value: bool) -> None:
        self._detached = value

    def _check_reality(self) -> None:
        """If Gamescope shows the Home although an app should be in front (its window is gone, but
        it is still alive), the Home becomes operable. The order at the root stays: if
        a new window of the app comes, it is in front again by itself."""
        app = self._front_app()
        if app is not None and app.app_id in self._launching:
            return                          # starting: the Home shows its loading screen, nothing is "detached"
        if app is None:
            if self._detached:
                self._set_detached(False)
            return
        try:
            focused = self.gs.focused_app()
        except Exception:
            _log.exception("gs.focused_app")
            return
        home_focused = focused == HOME_APPID
        if home_focused and self.focus.overlay_mode != ACTIVE:
            if self._detached:
                pass
            elif app.app_id in self._closing:
                # We asked for its end and its window is gone: no new one will come
                # that would be worth waiting for. The Home is operable immediately, even if the
                # process is still cleaning up. (What is still pressed at the switch only applies in the Home
                # after release: slip-through protection of the input service.)
                _log.info("%s is being ended and has no window any more; Home is operable", app.entry_id)
                self._set_detached(True)
                self._apply()
            elif not self._has_window(app) and getattr(app.spec, "kind", "") not in GAME_KINDS:
                # An app that is not a game lost its window: the Home is shown and operable at once. With a window that is only not
                # shown yet (the switch to it is under way) nothing is lost. A game keeps the art under it whatever its windows do (a
                # launcher closing before the game's window, a login, a patch): it leaves with the Control Center, or when it ends.
                _log.info("%s has no window any more; Home is operable", app.entry_id)
                self._set_detached(True)
                self._apply()
        elif focused and self.focus.overlay_mode != ACTIVE:
            # A window of the app is in front again. Under an active overlay FOCUSED_APP is
            # 0 (STEAM_INPUT_FOCUS=1, docs/research/01): that means nothing, otherwise the Control
            # Center would bind a detached app again, and after closing the Home would be deaf for 1.5 s (E99)
            was = self._detached
            self._set_detached(False)
            if was:
                self._key = None
                self._apply()

    # ================================================================ Services report in
    def _on_focus(self) -> None:
        self._check_reality()
        self._apply()

    def _on_gs(self, what: str) -> None:
        if what == "apps":
            visible = set(self.gs.focusable_apps())
            for app_id in list(self._launching):
                app = self.procs.by_app_id(app_id)
                if app is not None and app_id in visible:
                    self._on_visible(app)
        if what in ("apps", "focus"):
            self._check_reality()
            self._track_game()

    # ---------------------------------------------------------------- is the game's own process alive?
    def _track_game(self) -> None:
        """A game is told from its launcher by its own window: the process of that window (and what it started) is the game. While the
        game has a window its processes are remembered; when it has none, those processes tell whether it only handed over to another
        window (they live on) or quit (they are gone, even if a launcher stays alive). The wake-up when one ends is a pidfd, not a timer."""
        app = self._front_app()
        if app is None or getattr(app.spec, "kind", "") not in GAME_KINDS or app.app_id in self._launching:
            return
        pids = self.focus.game_window_pids(app.app_id) if hasattr(self.focus, "game_window_pids") else []
        if pids:
            known = self._game_pids.setdefault(app.app_id, {})
            snap = tree.snapshot()
            for pid in pids:
                for p in (pid, *tree.descendants(pid, snap)):
                    info = snap.get(p)
                    if info is not None and p not in known and (p == pid or not self._not_the_game(app, tree.cmdline(p))):
                        known[p] = info.starttime
                        self._watch_exit(app.app_id, p)
            return
        self._check_game_exit(app.app_id)

    def _watch_exit(self, app_id: int, pid: int) -> None:
        try:
            from gi.repository import GLib
            fd = os.pidfd_open(pid)
        except (ImportError, OSError):
            return

        def woke(fd_: int, _cond: Any) -> bool:
            self._game_watch.pop((app_id, pid), None)
            try:
                os.close(fd_)
            except OSError:
                pass
            self._check_game_exit(app_id)
            return False
        self._game_watch[(app_id, pid)] = GLib.unix_fd_add_full(GLib.PRIORITY_DEFAULT, fd, GLib.IOCondition.IN, woke)

    def _check_game_exit(self, app_id: int) -> None:
        known = self._game_pids.get(app_id)
        app = self.procs.by_app_id(app_id)
        if not known or app is None or app_id in self._closing:
            return
        if any(tree.alive(p, start) for p, start in known.items()):
            return
        if self.focus.game_window_pids(app_id):
            return                              # another window of the game itself came meanwhile: it lives on under it
        others = self._other_game_processes(app)
        if others:
            # Something that is neither the launcher nor a helper is still running (the next window's process on its way, the game's
            # own process under a different number): the game is not over. Woken when each of them ends.
            for pid, start in others.items():
                if pid not in known:
                    known[pid] = start
                    self._watch_exit(app_id, pid)
            return
        _log.info("%s: the process of its window and everything else of the game are gone (a launcher may live on): the game quit", app.entry_id)
        self.game_ended(app.entry_id)

    # Never counted as "the game is still running": the console's own helpers, Aurelia, Wine's server and helpers
    _NOT_THE_GAME = frozenset({"aurelia", "reaper", "wineserver", "wine", "wine64", "wine64-preloader", "wine-preloader"})

    def _other_game_processes(self, app: Any) -> dict[int, int]:
        """Living processes of the app that could be the game, besides the ones of its window. Never: the reaper, Aurelia, the console's helper
        scripts, Wine's server and helpers, installers, the publishers' launchers. Under Wine/Proton (some .exe is running) only .exe
        programs count: the Proton script, pressure-vessel and the sandbox around the game live as long as anything inside lives, a launcher
        included, so they say nothing about the game. A native game has no such wrapper that outlives it: every process counts."""
        pids_of = getattr(self.procs, "pids_of", None)
        if pids_of is None:
            return {}
        try:
            pids = set(pids_of(app))
        except Exception:                       # noqa: BLE001
            _log.exception("pids_of")
            return {}
        living: list[tuple[int, int, list[str]]] = []
        for pid in pids:
            if pid == getattr(app, "reaper_pid", None):
                continue
            info = tree.read_stat(pid)
            argv = tree.cmdline(pid)
            if info is None or info.state in ("Z", "X") or not argv:
                continue
            living.append((pid, info.starttime, argv))
        wine = any(self._program(argv).endswith(".exe") for _p, _s, argv in living)
        out: dict[int, int] = {}
        for pid, start, argv in living:
            if self._not_the_game(app, argv):
                continue
            if wine and not self._program(argv).endswith(".exe"):
                continue
            out[pid] = start
        return out

    @staticmethod
    def _program(argv: list[str]) -> str:
        return argv[0].replace("\\", "/").rsplit("/", 1)[-1].lower() if argv else ""

    def _not_the_game(self, app: Any, argv: list[str]) -> bool:
        from .gs.focus import LAUNCHER_PROGRAMS, SETUP_HELPERS, WINE_HELPERS
        if not argv:
            return True
        launcher = set(getattr(app.spec, "hide_windows", ()) or ()) | LAUNCHER_PROGRAMS
        program = argv[0].replace("\\", "/").rsplit("/", 1)[-1].lower()
        if (program in self._NOT_THE_GAME or program in WINE_HELPERS or program in SETUP_HELPERS or program in launcher
                or program.startswith("couch-")):
            return True
        return any(a.rsplit("/", 1)[-1].startswith("couch-") for a in argv[:3])      # a script run by the console's helpers

    def _forget_game(self, app_id: int) -> None:
        self._game_pids.pop(app_id, None)
        for key in [k for k in self._game_watch if k[0] == app_id]:
            try:
                from gi.repository import GLib
                GLib.source_remove(self._game_watch.pop(key))
            except Exception:                   # noqa: BLE001
                pass

    def _on_proc(self, app: Any, what: str) -> None:
        if what == "visible":
            self._on_visible(app)
        elif what == "exited":
            self._on_exited(app)
        else:
            self._apply()

    def _on_visible(self, app: Any) -> None:
        waits = getattr(self.focus, "waits_for_game", None)
        if app.app_id in self._launching and waits is not None and waits(app.app_id):
            return                          # only a window of the launcher (hidden): the loading screen stays
        _log.info("visible: %s counts as arrived (launching=%s)", app.entry_id, app.app_id in self._launching)
        self.sched.soon(self._track_game)
        launch = self._launching.pop(app.app_id, None)
        if launch is None:
            return                          # further window of a running app: switch nothing
        self.sched.cancel(launch.timer)
        if app.app_id in self._closing:
            self._emit_launching(launch.entry_id, "cancelled")
            return                          # was cancelled during loading
        self._emit_launching(launch.entry_id, "done")
        if self._front_id == app.app_id:
            self._bring_front(app)          # its screen was the one showing: now the window
        else:
            self._apply()                   # the user went elsewhere meanwhile: the game runs on in the background

    def _on_exited(self, app: Any) -> None:
        launch = self._launching.pop(app.app_id, None)
        self._freeze_opts.pop(app.app_id, None)
        self._freeze_wait.pop(app.app_id, None)
        self._syncing.discard(app.app_id)
        self._forget_game(app.app_id)
        # An end that we asked for ourselves is never an error, no matter with which
        # return value and after what runtime the reaper ends (seen: 241 after SIGTERM
        # to umu-run, 143, 137). app.closing is set by the AppManager in close() and kill(): so
        # a closing that was requested directly there, bypassing the shell, counts too.
        requested = app.app_id in self._closing or bool(getattr(app, "closing", False))
        self._closing.discard(app.app_id)
        title = self._app_title(app)
        if launch is not None:
            self.sched.cancel(launch.timer)
            if requested:
                self._emit_launching(launch.entry_id, "cancelled")
            else:
                self._emit_launching(launch.entry_id, "failed")
                self._emit_error(app, title, self._own_words(app) or "“%s” closed before showing a picture." % title,
                                 CODE_NO_WINDOW, PHASE_START)
        elif not requested and getattr(app, "exit_code", None) not in (0, None):
            # The loading screen already ended (uncovered launcher, Steam's window), the launch helper gave up
            # afterwards: its sentence concerns the launch (couch-launcher-game after 15 minutes without a game,
            # E99). Without a sentence, as before, only a crash counts as an error
            words = self._own_words(app)
            if words:
                self._emit_error(app, title, words, CODE_GENERIC, PHASE_START)
            elif self._looks_crashed(app):
                self._emit_error(app, title, "“%s” closed unexpectedly." % title,
                                 CODE_CRASHED, PHASE_RUN)
        if app.app_id in self._shown:
            self._shown.discard(app.app_id)
            try:
                self.library.record_play(app.entry_id, int(self._runtime(app)))
            except Exception:
                _log.exception("record_play")
        try:
            # A game that hangs or is being ended does not give back its trigger resistance any more
            # (2026-10-28: L2 stayed stiff after Alan Wake 2)
            if self.input.release_triggers():
                _log.info("Trigger released after %s", app.entry_id)
        except Exception:
            _log.exception("Trigger freigeben")
        self._mouse.pop(app.app_id, None)
        self._reveal_mouse.pop(app.app_id, None)
        self._opti.discard(app.app_id)
        # What pointed to the ended app goes with it; the Control Center (where the game was closed) closes along with
        # the usual animation: hold keeps the overlay until the end of the fade-out (request 2026-11-20: it disappeared
        # without animation because hold=False hid the overlay immediately)
        gone = [v for v in self._views if v.app_id == app.app_id]
        self._remove_views(gone, None, hold=any(v.name == "cc" for v in gone))
        back = self.procs.by_app_id(self._return_to.pop(app.entry_id, 0) or 0)
        if self._front_id == app.app_id and back is not None and back.app_id not in self._closing:
            self._bring_front(back)         # browser of a launcher login closes: back to the launcher
        elif self._front_id == app.app_id:
            self._front_id = None           # Gamescope shows the Home by itself
            self._set_detached(False)
        # Rewrite the list at the root so that the ended app does not remain in it
        self.focus.set_foreground(self._front_id)
        self._apply()
        for waiter in list(self._waiters):
            waiter["ids"].discard(app.app_id)
            if not waiter["ids"]:
                self._finish_waiter(waiter)

    @staticmethod
    def _own_words(app: Any) -> str:
        """The sentence with which a launch helper explains its giving up (line "MELDUNG: …" at the end of
        its log, couch-aurelia-game), otherwise ""."""
        path = getattr(app, "log_path", None) or paths.app_log(app.entry_id)
        for line in reversed(log.tail(path, 20).splitlines()):
            if line.startswith(OWN_WORDS):
                return line[len(OWN_WORDS):].strip()[:300]
        return ""

    @staticmethod
    def _runtime(app: Any) -> float:
        runtime = getattr(app, "runtime", 0) or 0
        return float(runtime) if runtime > 0 else max(0.0, time.time() - app.started)

    def _looks_crashed(self, app: Any) -> bool:
        """Many games end with a non-zero return value even on a normal exit.
        Therefore only an end by an error signal or an end with an error
        right after start counts as a crash."""
        code = getattr(app, "exit_code", None)
        if code in (0, None):
            return False
        if code in CRASH_CODES:
            return True
        return self._runtime(app) < EARLY_EXIT_S

    # ================================================================ Starten
    def _games_running(self, except_entry: str = "") -> list:
        return [a for a in self.procs.running()
                if a.spec.kind in GAME_KINDS and a.entry_id != except_entry
                and a.app_id not in self._closing]

    def launch(self, entry_id: str, close_other: bool = False, confirmed: bool = False) -> Any:
        """Starts an entry or brings it to the front. Returns {ok, appId},
        {needsConfirm: "close-other", other} or a Future for it; LaunchError carries the text
        for the UI (and in .reason the identifier of the cause).

        Errors that only show up during preparation (Future) additionally go as event
        app.error to the page. What is thrown immediately here is reported by the caller itself: the
        RPC app.launch as app.error, other callers (settings) in their own way."""
        entry = self.library.get(entry_id)
        if entry is None:
            raise LaunchError("This entry no longer exists.", entry_id, reason="not-found")
        if entry_id in self._preparing:
            return {"ok": True, "pending": True}
        running = self.procs.by_entry(entry_id)
        if running is not None and running.app_id in self._closing:
            if self.ending:
                raise LaunchError("The console is quitting.", reason="ending")
            return self._launch_after_close(entry, running, close_other, confirmed)
        if running is not None:
            self.focus_app(running)
            return {"ok": True, "appId": running.app_id}
        if self.ending:
            raise LaunchError("The console is quitting.", reason="ending")
        if not entry.installed:
            raise LaunchError("“%s” is not installed." % entry.title, reason="not-installed")
        if not entry.available:
            if "needs-exe" not in (entry.tags or ()):
                raise LaunchError("The files of “%s” can't be reached right now. Is the drive with your games "
                                  "connected?" % entry.title,
                                  reason="unavailable")
            # Archive game where the installer could not decide on a launch file:
            # that is not the disk's fault. If one has been chosen meanwhile, the launcher
            # checks it; otherwise the page opens the picker for this identifier.
            if not entry.option("exe"):
                raise LaunchError("No executable has been chosen for “%s” yet." % entry.title,
                                  reason="needs-exe")
        # Steam games hand over to Steam and close everything in the process (own prompt). A
        # launcher game in follow-up does not ask: _spec_ready waits for its end (E99)
        others = [a for a in self._games_running(entry_id) if not self._after_game(a)] \
            if entry.kind == "game" and entry.source != "steam" else []
        if others and not close_other:
            return {"needsConfirm": "close-other", "other": self._entry_view(others[0])}

        # Another game is running (or still starting): the question "close the other game?" comes first, right here, with the Control Center
        # and the running game left as they are. The loading screen (a page of the Home) opens only for a launch that really goes ahead.
        if entry.kind == "game" and not close_other:
            running = [a for a in self._games_running(entry_id) if not self._after_game(a)]
            if running:
                return {"needsConfirm": "close-other", "other": self._entry_view(running[0])}

        result: Future = Future()
        self._preparing.add(entry_id)
        self._preparing_front = entry_id
        self._launch_clicked = time.monotonic()
        self._emit_launching(entry_id, "prepare", "Preparing “%s”…" % entry.title)
        if self._front_id is not None:
            # Another app (Desktop ...) in front hides the Home, where the loading screen is: the Home comes up for it at once
            self._front_id = None
            self._set_detached(False)
            self.focus.set_foreground(None)
        self._drop_views(lambda v: v.name != "cc", hold=False)     # the Control Center the click came from gives way to the loading screen
        self._apply()                           # state.starting now: the loading screen opens on the click
        work = self._background(build_spec, entry, self.app)
        work.add_done_callback(lambda f: self.sched.soon(
            lambda: self._spec_ready(entry, f, close_other, confirmed, result)))
        return result

    def launch_background(self, entry_id: str, args: tuple = (), env: dict | None = None) -> Future:
        """E139: start an entry in the background (Discord with the session, wiring_discord): without loading screen, without
        prompt, without coming to the front; args are appended to the launch command (--start-minimized), env is added to the
        job's environment (E141: Claude Code with COUCH_TERM_RUN=continue). The app is in running like any
        other (card in the Control Center) and only comes to the front via focus_app. Returns a Future for the running
        app; errors are only in it (no app.error to the page: nobody pressed anything)."""
        result: Future = Future()
        entry = self.library.get(entry_id)
        running = self.procs.by_entry(entry_id)
        if running is not None:
            result.set_result(running)
            return result
        if entry is None or not entry.installed or self.ending or entry_id in self._preparing:
            result.set_exception(LaunchError("“%s” can't be started in the background right now." % (
                entry.title if entry is not None else entry_id), reason="unavailable"))
            return result
        work = self._background(build_spec, entry, self.app)

        def ready(f: Future) -> None:
            try:
                spec: LaunchSpec = f.result()
                if self.ending:
                    raise LaunchError("The console is quitting.", reason="ending")
                if self.procs.by_entry(entry_id) is not None or entry_id in self._preparing:
                    result.set_result(self.procs.by_entry(entry_id))   # meanwhile started via the tile
                    return
                spec.background = True
                spec.argv = [*spec.argv, *[str(a) for a in args]]
                if env:
                    spec.env = {**(spec.env or {}), **{str(k): str(v) for k, v in env.items()}}
                app = self.procs.launch(spec)
            except BaseException as e:
                _log.warning("background start of %s: %s", entry_id, e)
                result.set_exception(e)
                return
            _log.info("%s runs in the background", entry_id)
            self._apply()
            result.set_result(app)
        work.add_done_callback(lambda f: self.sched.soon(lambda: ready(f)))
        return result

    def _launch_after_close(self, entry: Any, old: Any, close_other: bool, confirmed: bool) -> Future:
        """The entry is being ended right now (grace period running) and should restart: wait for its
        end, then start fresh. The dying app is never brought to the front."""
        result: Future = Future()
        self._preparing.add(entry.id)
        self._emit_launching(entry.id, "closing-other", "“%s” is still closing…" % entry.title)

        def again() -> None:
            self._preparing.discard(entry.id)
            if entry.id in self._cancel_wanted or self.ending:
                self._launch_cancelled(entry, result)
                return
            try:
                value = self.launch(entry.id, close_other, confirmed)
            except BaseException as e:
                self._launch_failed(entry, result, e)
                return
            if isinstance(value, Future):
                value.add_done_callback(lambda f: chain(f, result))
            else:
                if not (isinstance(value, dict) and value.get("ok")):
                    # e.g. the prompt "close other game?": the loading screen from just now
                    # ("is still being ended") has thereby been settled
                    self._emit_launching(entry.id, "cancelled")
                result.set_result(value)
        self._when_gone([old.app_id], CLOSE_OTHER_S, then=again,
                        failed=lambda: self._launch_failed(
                            entry, result, LaunchError("“%s” couldn't be closed." % entry.title,
                                                       reason="close-failed")))
        return result

    def _launch_failed(self, entry: Any, result: Future, exc: BaseException) -> None:
        self._preparing.discard(entry.id)
        self._cancel_wanted.discard(entry.id)
        self._emit_launching(entry.id, "failed")
        self._apply()
        # The caller from just now is long back (Future): the page learns the reason as an
        # event, with identifier (e.g. needs-exe -> launch file picker)
        self.report_launch_error(entry.id, exc, entry.title)
        if not result.done():
            result.set_exception(exc)

    def _launch_cancelled(self, entry: Any, result: Future) -> None:
        self._preparing.discard(entry.id)
        self._cancel_wanted.discard(entry.id)
        self._emit_launching(entry.id, "cancelled")
        self._apply()
        if not result.done():
            result.set_result({"ok": False, "cancelled": True})

    def cancel_launch(self, entry_id: str) -> bool:
        """"Cancel" in the loading screen while there is no app yet: answer the adoption prompt
        with no, abort a running prefix copy, otherwise mark the launch as cancelled.
        False if nothing is currently being prepared for the entry."""
        if entry_id not in self._preparing:
            return False
        cid = self._adopt_questions.get(entry_id)
        if cid:
            self.confirm_result(cid, "no")
            return True
        cancel = self._adopting.get(entry_id)
        if cancel is not None:
            cancel.set()                    # the copy cleans up itself and reports AdoptCancelled
            self._emit_launching(entry_id, "prepare", "Canceling the import…")
            return True
        self._cancel_wanted.add(entry_id)
        waiter = self._tail_waits.pop(entry_id, None)
        if waiter is not None:
            self._finish_waiter(waiter)     # waiting for a follow-up: cancel right away, not only after it
        return True

    def cancel_preparing(self) -> int:
        """Aborts everything that is currently preparing a launch (prompts, prefix copies,
        launchers in the worker thread). Before shutdown and handover and at the end of the Home: a
        copy must not hold up the end of the process by minutes. Returns how many there were."""
        entries = list(self._preparing)
        for cancel in list(self._adopting.values()):
            cancel.set()                    # first and without detour: the copies
        for entry_id in entries:
            try:
                self.cancel_launch(entry_id)
            except Exception as e:
                # e.g. Gamescope is already gone and the prompt can no longer be
                # closed: the remaining aborts must not get stuck on it
                _log.warning("Launch of %s could not be aborted cleanly: %s", entry_id, e)
        return len(entries)

    def is_preparing(self, entry_id: str) -> bool:
        """Is a launch currently being prepared for this entry (build job, prompt, prefix copy,
        waiting for another game)? For the wiring instead of the field _preparing (E99)."""
        return entry_id in self._preparing

    def adopting_count(self) -> int:
        """Prefix adoptions that are currently running or waiting for their prompt (for the
        prompt before shutdown, restart and handover, E31)."""
        return len(set(self._adopting) | set(self._adopt_questions))

    def adopt_progress(self, entry_id: str, done: int, total: int) -> None:
        """State of a running prefix copy, reported by the wiring from the main loop:
        goes as app.launching {phase: "prepare", text, percent} to the loading screen."""
        cancel = self._adopting.get(entry_id)
        if cancel is None or cancel.is_set() or not total or total <= 0:
            return                          # no copy (any more) or already cancelled
        percent = max(0, min(100, int(100 * done / total)))
        if self._adopt_percent.get(entry_id) == percent:
            return
        self._adopt_percent[entry_id] = percent
        self._emit_launching(entry_id, "prepare", "%s %d %%" % (ADOPT_COPYING, percent), percent)

    def copy_sentence(self) -> str | None:
        """Sentence for wiring.busy_checks: if a prefix copy is running, shutdown, logout
        or the handover to Steam would abort it."""
        if not self._adopting:
            return None
        entry_id = next(iter(self._adopting))
        percent = self._adopt_percent.get(entry_id)
        text = "Still importing the saves of “%s”" % self._title(entry_id)
        if percent is not None:
            text += " (%d %%)" % percent
        more = len(self._adopting) - 1
        if more > 0:
            text += " and %d more" % more
        return text + "."

    def busy_sentences(self) -> list[str] | None:
        """Sentences of all busy_checks of the wiring: what is currently running and would be interrupted by shutdown,
        logout or the handover to Steam (E31). None if there is no
        wiring (then what the shell itself knows applies)."""
        busy = getattr(getattr(self.app, "wiring", None), "busy", None)
        if not callable(busy):
            return None
        try:
            return [str(text) for text in busy() if text]
        except Exception:
            _log.exception("wiring.busy")
            return []

    def _spec_ready(self, entry: Any, work: Future, close_other: bool, confirmed: bool,
                    result: Future, adopted: bool = False, waited: bool = False) -> None:
        cancelled = entry.id in self._cancel_wanted or self.ending
        try:
            spec: LaunchSpec = work.result()
        except AdoptionRequired as e:
            # E24: never copy without a prompt; after a copy do not ask a second time
            if cancelled:
                self._launch_cancelled(entry, result)
            elif adopted or self.adopt_prefix is None:
                self._launch_failed(entry, result, e)
            else:
                self._ask_adoption(entry, e, close_other, confirmed, result)
            return
        except BaseException as e:
            self._launch_failed(entry, result, e)
            return
        if cancelled:
            self._launch_cancelled(entry, result)
            return
        others = self._games_running(entry.id) if spec.kind in GAME_KINDS else []
        # Launcher game in follow-up (E99): do not ask, wait for its end. Without SIGKILL: if it is
        # still there afterwards (or has a window again), it counts like any game on the second pass
        tail = [] if waited else [a for a in others if self._after_game(a)]
        others = [a for a in others if a not in tail]
        if others and not close_other:
            self._preparing.discard(entry.id)
            self._emit_launching(entry.id, "cancelled")
            self._apply()
            result.set_result({"needsConfirm": "close-other", "other": self._entry_view(others[0])})
            return
        if tail:
            names = ", ".join("“%s”" % self._app_title(a) for a in tail)
            self._emit_launching(entry.id, "closing-other", "%s is still closing …" % names)

            def again() -> None:
                self._tail_waits.pop(entry.id, None)
                self._spec_ready(entry, work, close_other, confirmed, result, adopted, waited=True)
            waiter = self._when_gone([a.app_id for a in tail], self._after_game_seconds(tail), kill=False, then=again)
            if waiter is not None:
                self._tail_waits[entry.id] = waiter     # "Cancel" in the loading screen does not wait until the end
            return
        if others:
            names = ", ".join("“%s”" % self._app_title(a) for a in others)
            self._emit_launching(entry.id, "closing-other", "Closing %s …" % names)
            for other in others:
                self._end_game(other)
            self._when_gone(
                [a.app_id for a in others], CLOSE_OTHER_S,
                then=lambda: self._start(entry, spec, result),
                failed=lambda: self._launch_failed(
                    entry, result, LaunchError("%s couldn't be closed." % names,
                                               reason="close-failed")))
            return
        self._start(entry, spec, result)

    # ---------------------------------------------------------------- Prefix adoption (E24)
    @staticmethod
    def adoption_text(title: str, info: Any = None) -> str:
        """Text of the prompt before the adoption: game name, the launchers' hint
        (prefix.TEXT_ADOPT_HINT) and the size of the copy, if it could be measured quickly
        (info = prefix.copy_estimate, attached by the launcher to AdoptionRequired)."""
        text = "%s %s" % (ADOPT_LEAD % title, TEXT_ADOPT_HINT)
        if isinstance(info, dict) and info.get("complete") and info.get("bytes"):
            try:
                size = int(info["bytes"])
                text += "\n" + (ADOPT_SIZE % size_text(size) if size >= 1000 ** 2 else ADOPT_SMALL)
            except (TypeError, ValueError):
                pass
        return text

    def _ask_adoption(self, entry: Any, needed: Any, close_other: bool, confirmed: bool,
                      result: Future) -> None:
        self._emit_launching(entry.id, "confirm")
        asked = self.confirm(ADOPT_TITLE, self.adoption_text(entry.title, getattr(needed, "info", None)),
                             [{"value": "yes", "label": "Copy and play"},
                              {"value": "no", "label": "Cancel"}], default="no")
        self._adopt_questions[entry.id] = getattr(asked, "cid", "")

        def answered(fut: Future) -> None:
            self._adopt_questions.pop(entry.id, None)
            if fut.result() != "yes" or self.ending or self.adopt_prefix is None:
                self._launch_cancelled(entry, result)
                return
            cancel = threading.Event()
            self._adopting[entry.id] = cancel
            self._adopt_percent.pop(entry.id, None)
            self._emit_launching(entry.id, "prepare", ADOPT_COPYING)
            work = self._background(self.adopt_prefix, entry, cancel)
            work.add_done_callback(lambda f: self.sched.soon(
                lambda: self._adopted(entry, f, close_other, confirmed, result)))
        asked.add_done_callback(answered)

    def adopt_answer(self, entry_id: str, ok: bool) -> dict:
        """RPC app.adopt {id, ok} (E27): the page's answer to the adoption prompt."""
        cid = self._adopt_questions.get(entry_id)
        if not cid:
            raise RpcError("There's no open question for this right now.", "NoQuestion")
        self.confirm_result(cid, "yes" if ok else "no")
        return {"ok": True}

    def _adopted(self, entry: Any, work: Future, close_other: bool, confirmed: bool,
                 result: Future) -> None:
        self._adopting.pop(entry.id, None)
        self._adopt_percent.pop(entry.id, None)
        try:
            work.result()
        except AdoptCancelled:
            self._launch_cancelled(entry, result)
            return
        except BaseException as e:
            self._launch_failed(entry, result, e)
            return
        if self.ending or entry.id in self._cancel_wanted:
            self._launch_cancelled(entry, result)
            return
        # The copy is in place: the launch job is rebuilt and now points to it
        self._emit_launching(entry.id, "prepare", "Preparing “%s”…" % entry.title)
        again = self._background(build_spec, entry, self.app)
        again.add_done_callback(lambda f: self.sched.soon(
            lambda: self._spec_ready(entry, f, close_other, confirmed, result, adopted=True)))

    def _start(self, entry: Any, spec: LaunchSpec, result: Future) -> None:
        if entry.id in self._cancel_wanted or self.ending:
            self._launch_cancelled(entry, result)
            return
        try:
            # E109: keep the game mode key mapping from the option (only spec.mouse == "game")
            apply_pad_keys(spec, entry)
            # entry stays in _preparing until the app is registered as "loading": the manager
            # reports "started" already during launch(), and it must not be paused meanwhile
            app = self.procs.launch(spec)
        except BaseException as e:
            self._launch_failed(entry, result, e)
            return
        seconds = self._start_seconds(spec)
        app_id = app.app_id
        self._launching[app_id] = _Launch(
            entry.id, spec.title or entry.title,
            self.sched.later(seconds * 1000, lambda: self._launch_timeout(app_id)))
        self._preparing.discard(entry.id)
        touch = getattr(self.library, "touch", None)
        if touch:
            touch(entry.id)                 # tile moves to the front immediately
        self._emit_launching(entry.id, "starting", "Starting “%s”…" % (spec.title or entry.title))
        # The starting app is in front from the first moment (its loading screen is its screen): whatever happens
        # meanwhile (Control Center, Home), its window comes to the front the moment it appears
        self._front_id = app_id
        self._set_detached(False)
        # Gamescope keeps the Home as the base layer until the window exists (_on_visible brings the app forward): switching to an
        # app that has no window yet showed a black picture between the Home and the loading screen
        self._apply()
        result.set_result({"ok": True, "appId": app_id})
        if app.visible:
            self._on_visible(app)

    def _start_seconds(self, spec: Any) -> float:
        """Deadline until the first picture: the launcher's (Steam games, E57), otherwise the setting."""
        try:
            own = float(getattr(spec, "start_timeout", None) or 0)
        except (TypeError, ValueError):
            own = 0.0
        return own if own > 0 else float(self.config.get("shell.launch_timeout", 90))

    def _launch_timeout(self, app_id: int) -> None:
        launch = self._launching.pop(app_id, None)
        app = self.procs.by_app_id(app_id)
        if launch is None or app is None:
            return
        seconds = int(self._start_seconds(getattr(app, "spec", None)))
        self._emit_launching(launch.entry_id, "failed")
        self._emit_error(app, launch.title, "“%s” didn't show a picture after %d seconds and was closed." % (launch.title, seconds),
                         CODE_TIMEOUT, PHASE_START)
        self.close_app(app)

    def _end_game(self, app: Any) -> None:
        """Ends a game the person gave up on or replaced. One that is still starting (no window yet) has nothing to save: it ends at once,
        like a console, and Aurelia is asked to kill it too (it starts games outside the helper's process tree). One that already has a
        window is closed politely: it is asked to leave and its saves are synced."""
        if app.app_id in self._launching or app.entry_id in self._preparing:
            self._force_stop_aurelia(app.entry_id)
            self.close_app(app, kill=True)
        else:
            self.close_app(app)

    def _force_stop_aurelia(self, entry_id: str) -> None:
        """Cancel on the starting screen of a Steam game: like a console, the game ends at once. The game is started by the Aurelia
        service, outside the helper's process tree, so ending the helper alone lets it keep loading. Aurelia is asked to kill it
        (`stop --force`, no polite wait). Early in the start it has not recorded the launch yet ("not running"): the request is repeated
        every second until it takes, and gives up when the game is started again by the person or after FORCE_STOP_TRIES."""
        m = re.match(r"^steam:(\d+)$", entry_id)
        if not m:
            return
        from .launch import aurelia_binary
        exe = aurelia_binary(self.app)
        if not exe:
            return

        def stop() -> None:
            for attempt in range(FORCE_STOP_TRIES):
                if attempt:
                    time.sleep(1.0)
                    if entry_id in self._preparing or self.procs.by_entry(entry_id) is not None:
                        return                      # started again meanwhile: that launch is not ours to end
                try:
                    done = subprocess.run([exe, "--json", "stop", "--force", m.group(1)], stdin=subprocess.DEVNULL,
                                          capture_output=True, text=True, timeout=15)
                except (OSError, subprocess.SubprocessError):
                    _log.warning("forced stop of %s failed", entry_id, exc_info=True)
                    continue
                if done.returncode == 0:
                    _log.info("launch of %s cancelled: Aurelia stopped the game (attempt %d)", entry_id, attempt + 1)
                    return
            _log.info("launch of %s cancelled: Aurelia never reported the game running", entry_id)
        threading.Thread(target=stop, name="aurelia-force-stop", daemon=True).start()

    def close_app(self, app: Any, kill: bool = False) -> None:
        self._closing.add(app.app_id)
        if app.frozen:
            self.procs.thaw(app)            # a paused process cannot answer SIGTERM
        (self.procs.kill if kill else self.procs.close)(app)
        if self._front_id == app.app_id and app.app_id not in self._launching:
            # The game exits politely and its cloud saves are synced afterwards, which can take a while: its window is no longer shown nor
            # focused from now on, the Home is in front at once (the process just finishes in the background)
            self.go_home()
        elif self.procs.by_app_id(app.app_id) is not None:
            self._check_reality()           # its window may already be gone: Home operable right away
        self._apply()

    def cloud_state(self, entry_id: str, uploading: bool) -> None:
        """Aurelia uploads the cloud saves of a game that has ended (exact: its own event). While it does, the page says so."""
        app = self.procs.by_entry(entry_id)
        if app is None:
            return
        if uploading:
            self.game_ended(entry_id)                   # the game is gone, whichever signal came first
            self._syncing.add(app.app_id)
        else:
            self._syncing.discard(app.app_id)
        self._apply()

    def game_ended(self, entry_id: str) -> None:
        """The game quit by itself (menu, crash) but its process lingers (cloud sync, cleanup): same as closing it from the UI, the
        launch screen under it goes and the Home shows."""
        app = self.procs.by_entry(entry_id)
        if app is None or app.app_id in self._closing or app.app_id in self._launching:
            return
        _log.info("%s ended by itself, the process is finishing; Home", entry_id)
        self._closing.add(app.app_id)
        if self._front_id == app.app_id:
            self.go_home()
        self._apply()

    # ---------------------------------------------------------------- wait until apps are gone
    def _when_gone(self, app_ids: list[int], seconds: float, then: Callable[[], None],
                   failed: Callable[[], None] | None = None, kill: bool = True) -> dict | None:
        """then() as soon as all are gone. After seconds: with kill SIGKILL and another CLOSE_KILL_S, then
        failed(); without kill (just wait, E99) failed() right away, or then() if failed is missing.
        Returns the waiter (for _finish_waiter), None if then() already ran."""
        alive = {i for i in app_ids if self.procs.by_app_id(i) is not None}
        if not alive:
            then()
            return None
        waiter = {"ids": alive, "then": then, "failed": failed, "killed": not kill, "timer": None}
        waiter["timer"] = self.sched.later(seconds * 1000, lambda: self._waiter_timeout(waiter))
        self._waiters.append(waiter)
        return waiter

    def _finish_waiter(self, waiter: dict, ok: bool = True) -> None:
        if waiter not in self._waiters:
            return
        self._waiters.remove(waiter)
        self.sched.cancel(waiter["timer"])
        fn = waiter["then"] if ok or waiter["failed"] is None else waiter["failed"]
        fn()

    def _waiter_timeout(self, waiter: dict) -> None:
        waiter["timer"] = None
        if waiter not in self._waiters:
            return
        waiter["ids"] = {i for i in waiter["ids"] if self.procs.by_app_id(i) is not None}
        if not waiter["ids"]:
            self._finish_waiter(waiter)
        elif not waiter["killed"]:
            waiter["killed"] = True         # polite was not enough
            for app_id in list(waiter["ids"]):
                app = self.procs.by_app_id(app_id)
                if app is not None:
                    self.close_app(app, kill=True)
            waiter["timer"] = self.sched.later(CLOSE_KILL_S * 1000,
                                               lambda: self._waiter_timeout(waiter))
        else:
            self._finish_waiter(waiter, ok=False)

    # ================================================================ Session end and handover
    def after_shutdown(self, then: Callable[[], None]) -> None:
        """Closes all running apps and then calls then() (even if one gets stuck:
        shutting down must not fail because of one game). Returns immediately: the stages of
        ending run via timers, the main loop stays free (picture, pad, RPC)."""
        self.ending = True
        try:
            self.cancel_preparing()                 # running prefix copies end too
            apps = list(self.procs.running())
            for app in apps:
                if app.app_id not in self._closing:
                    self.close_app(app)
            self._when_gone([a.app_id for a in apps], SHUTDOWN_S, then=then, failed=then)
        except BaseException:
            self.ending = False                     # sonst startete danach nie wieder etwas
            raise

    def interruptions(self) -> tuple[list[str], list[str]]:
        """What an action that closes everything ends (shutdown, restart, logout,
        desktop; E31): (sentences about running games and apps, sentences of the
        busy_checks). Queries every busy_check of the wiring; without wiring, what
        the shell itself knows counts (installations per sys.state, prefix copies)."""
        closing: list[str] = []
        apps = [a for a in self.procs.running() if a.app_id not in self._closing]
        if apps:
            names = ", ".join("“%s”" % self._app_title(a) for a in apps[:3])
            if len(apps) > 3:
                names += " and %d more" % (len(apps) - 3)
            closing.append("Running games and apps will be closed first: %s." % names)
        busy = self.busy_sentences()
        if busy is None:
            busy = []
            if self.jobs_running():
                busy.append("A running installation will be canceled.")
            copy = self.copy_sentence()
            if copy:
                busy.append(copy)
        elif busy:
            _log.info("still running: %s", " | ".join(busy))
        return closing, busy

    def jobs_running(self) -> int:
        """Archive installations per sys.state (the wiring keeps the list) that a
        shutdown would abort: waiting, running, those in finalization and running installers
        (E114, "installing"). An open question
        about the launch file (needs-choice) does not count, it survives a restart."""
        try:
            jobs = self.state.get().get("jobs") or []
            return sum(1 for j in jobs if isinstance(j, dict)
                       and j.get("state") in ("queued", "running", "finishing", "installing"))
        except Exception:
            return 0

    # ================================================================ Bildschirmtastatur, Maus
    def osk_open(self, purpose: str, initial: str = "", title: str = "", secret: bool = False,
                 learn: bool = True, on_close: Callable[[], None] | None = None) -> Any:
        """purpose "app": types via XTEST into the front app (it keeps running meanwhile).
        purpose "field": returns the text to the caller (Future). secret: the keyboard
        hides the input (password, key); the text is never in the log. learn=False:
        the keyboard does not remember words (lines in the text editor, E99); suggestions stay."""
        if self._osk is not None:
            self.close_view(self._osk, None, hold=False)
        front = self._effective_front()
        params = {"purpose": purpose, "initial": initial, "title": title, "secret": secret is True,
                  "learn": learn is not False}
        if purpose == "app":
            if front is None:
                raise RpcError("There's no app in front to type into.", "NoApp")
            self._drop_views(lambda v: v.name == "confirm", hold=False)
            self._osk = self.open_view("osk", params, mode=PASSIVE, takes_input=True,
                                       app_id=front.app_id,
                                       on_close=(lambda _r: on_close()) if on_close is not None else None)
            return {"ok": True}
        fut: Future = Future()
        top = self._top()
        mode = ACTIVE if (top is not None and top.mode == ACTIVE) else PASSIVE

        def closed(result: Any) -> None:
            if not fut.done():
                fut.set_result({"text": initial, "cancelled": True} if result is None
                               else {"text": str(result), "cancelled": False})
        self._osk = self.open_view("osk", params, mode=mode, takes_input=True, on_close=closed)
        return fut

    def ui_open(self, screen: Any, params: Any = None, handover: bool = False) -> dict:
        """RPC ui.open {screen, params?, handover?}: the overlay (e.g. the Control Center) opens a system screen. It opens in the
        overlay's screen host, over whatever is running; the Home does not come to the front. Screens of the Home itself (HOME_SCREENS) and
        a screen the overlay page does not have (handover) go to the Home: it comes to the front like with "Home" in the
        Control Center, then the ui.open event goes to the Home page."""
        if not isinstance(screen, str) or not _SCREEN.match(screen):
            raise RpcError("This screen doesn't exist.", "BadRequest")
        if params is None:
            params = {}
        if not isinstance(params, dict):
            raise RpcError("Invalid call.", "BadRequest")
        if screen not in HOME_SCREENS and not handover:
            self._drop_views(hold=False)
            self.open_view("screens", {"screen": screen, "params": params}, mode=ACTIVE, takes_input=True)
            return {}
        # The page changes to the screen while it is still behind; only when it confirms (ui.ready) does the Home come to the
        # front, so the board never shows for a moment before the screen
        started = time.monotonic()
        token = object()
        self._ui_open_token = token

        def show(how: str) -> None:
            if self._ui_open_token is not token:
                return
            self._ui_open_token = None
            self._ui_open_show = None
            self.sched.cancel(timer)
            _log.info("ui.open %s: Home to the front after %d ms (%s)", screen, (time.monotonic() - started) * 1000, how)
            self.go_home()
        self._ui_open_show = show
        self.rpc.emit("ui.open", {"screen": screen, "params": params}, target="home")
        timer = self.sched.later(UI_OPEN_WAIT_MS, lambda: show("timeout"))
        return {}

    def ui_ready(self) -> dict:
        show = getattr(self, "_ui_open_show", None)
        if show is not None:
            show("page ready")
        return {}

    def osk_done(self, text: str | None) -> None:
        if self._osk is not None:
            # The page closes itself with its exit animation right after sending this: the overlay window and the blur stay up for the
            # grace time (hold) instead of going away at once, which is what cut the animation off.
            self.close_view(self._osk, text, hold=True)

    def _osk_for_app(self) -> bool:
        return self._osk is not None and self._osk.params.get("purpose") == "app"

    def type_for_app(self, text: str) -> None:
        """Text of the on-screen keyboard to the app in front. Own apps (OSK_DIRECT) get it directly,
        because Gamescope does not pass Shift/AltGr from XTEST on to GTK windows ("@" became "2")."""
        if not text:
            return
        front = self._front_app()
        name = OSK_DIRECT.get(front.entry_id) if front is not None else None
        if name is None:
            self.input.type_text(text)
            return
        self._osk_direct.append((name, text))
        if self._osk_direct_timer is None:
            self._osk_direct_flush()

    def _osk_direct_flush(self) -> None:
        self._osk_direct_timer = None
        if self.input.typing_busy():        # first the backspace before it (XTEST), then the text
            self._osk_direct_timer = self.sched.later(OSK_DIRECT_WAIT_MS, self._osk_direct_flush)
            return
        while self._osk_direct:
            name, text = self._osk_direct.pop(0)
            if not self.osk_send(paths.osk_socket(name), text):
                self.input.type_text(text)  # input missing (Chrome, older version): as before

    def return_after(self, entry_id: str) -> None:
        """The app that is in front now comes to the front again when entry_id ends (browser for the
        login of a launcher, E94: afterwards back to the launcher, not to the Home)."""
        front = self._front_app()
        if front is not None and front.entry_id != entry_id:
            self._return_to[entry_id] = front.app_id

    def launcher_progress(self, app_id: int, revealed: bool) -> None:
        """Game via a launcher (E94): the game shows its first window, or the launcher
        becomes visible because it wants something (then with mouse). Only now does the loading screen end."""
        app = self.procs.by_app_id(app_id)
        if app is None:
            return
        if revealed:
            if app_id not in self._reveal_mouse:
                self._reveal_mouse[app_id] = self._mouse.get(app_id)
            self._mouse[app_id] = True
        elif app_id in self._reveal_mouse:
            # The mouse only applied to the launcher (login, update). If it stayed on, the pad would also steer
            # the game via XTEST: stick = mouse, circle = Escape (E99)
            before = self._reveal_mouse.pop(app_id)
            if before is None:
                self._mouse.pop(app_id, None)
            else:
                self._mouse[app_id] = before
        if app_id in self._launching and self._has_window(app):
            self._on_visible(app)
        self._apply()

    def optiscaler_menu(self) -> dict:
        """Control Center > Performance > "OptiScaler menu" (E118). OptiScaler's menu is opened and closed
        by a single key (Insert); when open it can be operated with the controller (OptiScaler switches on ImGui's
        gamepad control for that, which does not see the DualSense under Proton though). The page then closes
        the Control Center; the key goes to the game as soon as it keeps running (_settle_done): under the overlay it is
        paused and without focus. On opening, the pad operates the menu (padmouse profile "opti": D-pad,
        Cross = Space, Circle = Escape), Options or this entry close it again."""
        front = self._front_app()
        if front is None or not self._optiscaler(front):
            raise RpcError("This game is running without OptiScaler.", "NoOptiScaler")
        self._key_after = (front.app_id, OPTISCALER_KEY, self.sched.now() + OPTISCALER_WAIT_S)
        return {}

    def when_running(self, fn: Callable[[Any], None], wait_s: float = OPTISCALER_WAIT_S) -> bool:
        """E139: fn(app) once, as soon as the app in front keeps running after the overlay closes (like the key for
        OptiScaler): under the Control Center the overlay holds the keyboard focus, a key via XTEST would land there.
        Without an app in front: False, nothing planned. A new job replaces an old one that is still waiting."""
        front = self._front_app()
        if front is None:
            return False
        if self.focus.overlay_mode != ACTIVE and self._settled and self._top() is None:
            # no overlay in between (call not from the Control Center): right away, after the short pause
            app_id = front.app_id
            self.sched.later(OPTISCALER_DELAY_MS, lambda: self._run_for(app_id, fn))
            return True
        self._run_after = (front.app_id, fn, self.sched.now() + wait_s)
        return True

    def _run_for(self, app_id: int, fn: Callable[[Any], None]) -> None:
        front = self._effective_front()
        if front is None or front.app_id != app_id or front.frozen or self._top() is not None:
            return                          # meanwhile switched or in the overlay again
        try:
            fn(front)
        except Exception:
            _log.exception("Job for %s after the overlay", front.entry_id)

    def _key_when_running(self) -> None:
        later, self._run_after = self._run_after, None
        if later is not None:
            app_id, fn, until = later
            front = self._effective_front()
            if self.sched.now() <= until and front is not None and front.app_id == app_id and self._top() is None:
                self.sched.later(OPTISCALER_DELAY_MS, lambda: self._run_for(app_id, fn))
        pending, self._key_after = self._key_after, None
        if pending is None:
            return
        app_id, key, until = pending
        front = self._effective_front()
        if self.sched.now() > until or front is None or front.app_id != app_id or self._top() is not None:
            return
        self.sched.later(OPTISCALER_DELAY_MS, lambda: self._press_for(app_id, key))

    def _press_for(self, app_id: int, key: str) -> None:
        front = self._effective_front()
        if front is None or front.app_id != app_id or front.frozen or self._top() is not None:
            return                          # meanwhile switched or in the overlay again
        try:
            self.input.press_key(key)
        except Exception:
            _log.exception("Key %s for %s", key, front.entry_id)
            return
        # The same key opens and closes the menu: with it the pad switches between menu and game
        if app_id in self._opti:
            self._opti.discard(app_id)
        else:
            self._opti.add(app_id)
        self._apply()

    def set_mouse(self, on: bool) -> dict:
        front = self._front_app()
        if front is None:
            raise RpcError("Mouse mode only works when an app is in the foreground.", "NoApp")
        self._reveal_mouse.pop(front.app_id, None)     # the user decided themselves: that applies, also in the game
        self._opti.discard(front.app_id)               # also with respect to the OptiScaler menu (E118)
        if not on and front.spec.mouse in OWN_PROFILES:
            self._mouse.pop(front.app_id, None)        # back to the app's key or game mode, not "nothing at all"
        else:
            self._mouse[front.app_id] = bool(on)
        self._apply()
        return {"mouseMode": self._real_mouse(front)}

    # ================================================================ RPC
    def register_rpc(self, rpc: Any) -> None:
        def need_app(params: dict) -> Any:
            app = self.procs.by_entry(str(params.get("id", "")))
            if app is None:
                raise RpcError("That isn't running right now.", "NotRunning")
            return app

        def app_focus(params: dict) -> dict:
            app = need_app(params)
            self.focus_app(app, explicit=params.get("explicit") is True)
            return {"ok": True, "appId": app.app_id}

        def app_close(params: dict) -> dict:
            # E141: if closing would abort something (download in the App Store), first with confirmed: the page asks itself with
            # app.closeNote beforehand; if the state has changed since, the sentence comes back here
            app = need_app(params)
            note = None if params.get("confirmed") is True else self.close_note(app)
            if note:
                return {"needsConfirm": "busy", "title": CLOSE_BUSY_TITLE % self._app_title(app), "text": note,
                        "ok": CLOSE_BUSY_OK}
            self.close_app(app)
            return {}

        def app_close_note(params: dict) -> dict:
            app = self.procs.by_entry(str(params.get("id", "")))
            return {"note": (self.close_note(app) if app is not None else None) or ""}

        def app_kill(params: dict) -> dict:
            # "Cancel" in the loading screen: as long as preparation is still going on (building the job, copying
            # the prefix), there is no app that could be ended
            cancelled = self.cancel_launch(str(params.get("id", "")))
            app = self.procs.by_entry(str(params.get("id", "")))
            if app is not None:
                self._end_game(app)
            elif not cancelled:
                need_app(params)
            return {"cancelled": True} if cancelled else {}

        def osk_type(params: dict) -> dict:
            if self._osk_for_app():
                self.type_for_app(str(params.get("text", "")))
            return {}

        def osk_key(params: dict) -> dict:
            if self._osk_for_app():
                self.input.press_key(str(params.get("name", "")))
            return {}

        def app_launch(params: dict) -> Any:
            entry_id = str(params.get("id", ""))
            try:
                return self.launch(entry_id, bool(params.get("closeOther")),
                                   bool(params.get("confirmed")))
            except LaunchError as e:
                # rejected immediately (not installed, disk gone, launch file missing): the
                # page gets the same message as for errors that only show up later
                self.report_launch_error(entry_id, e)
                raise

        rpc.register("app.launch", app_launch)
        rpc.register("app.focus", app_focus)
        def app_home(params: dict) -> dict:
            self.go_home()
            self.rpc.emit("ui.home", {}, target="home")         # also leaves the screen the Home page is on (Settings, Library ...)
            return {}

        rpc.register("app.home", app_home)
        rpc.register("app.close", app_close)
        rpc.register("app.closeNote", app_close_note)
        rpc.register("app.kill", app_kill)
        rpc.register("app.adopt", lambda p: self.adopt_answer(str(p.get("id", "")), bool(p.get("ok"))))
        rpc.register("app.optiscaler", lambda p: self.optiscaler_menu())
        rpc.register("overlay.close", lambda p: self.page_closed(p.get("view"), p.get("serial")) or {})
        # If a view remains underneath (keyboard over the Control Center), the background should stay blurred
        rpc.register("overlay.closing", lambda p: (self.focus.fade_blur(int(p.get("ms") or 180)) if len(self._views) <= 1 else None) or {})
        rpc.register("overlay.confirmResult",
                     lambda p: self.confirm_result(str(p.get("id", "")), p.get("value")) or {})
        rpc.register("osk.open", lambda p: self.osk_open(
            str(p.get("purpose") or "field"), str(p.get("initial") or ""), str(p.get("title") or ""),
            p.get("secret") is True, p.get("learn") is not False))
        rpc.register("ui.open", lambda p: self.ui_open(p.get("screen"), p.get("params"), p.get("handover") is True))
        rpc.register("ui.ready", lambda p: self.ui_ready())
        rpc.register("ui.toast", lambda p: self.ui_toast(p) or {})
        rpc.register("osk.type", osk_type)
        rpc.register("osk.key", osk_key)
        rpc.register("osk.done", lambda p: self.osk_done(
            None if p.get("cancelled") else str(p.get("text", ""))) or {})
        rpc.register("mouse.set", lambda p: self.set_mouse(bool(p.get("on"))))

        def input_inject(p: dict) -> dict:
            """The keyboard of the pages (web/js/main.js) and the right mouse button: a key as if it came from the pad, so that it is
            routed like one (Home, overlay, app) and handled like one (long and short PS, the combinations). Only the keys of a pad."""
            button = str(p.get("button") or "")
            if button not in PAGE_KEYS:
                return {"ok": False}
            self.input.inject(button, "press")
            return {"ok": True}
        rpc.register("input.inject", input_inject)
