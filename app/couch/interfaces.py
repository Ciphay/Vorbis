"""Interfaces between the services of the Home process.

Description only (typing.Protocol), no behaviour. Whoever builds a service keeps to these signatures;
whoever uses one relies on them alone. Changes here only by the main agent.
All services run in the GLib main loop; callbacks arrive there. Nothing blocks for longer
than about 50 ms: anything longer runs in a thread and reports back via GLib.idle_add.
"""
from __future__ import annotations

from concurrent.futures import Future
from typing import Any, Callable, Protocol

from .launch.spec import LaunchSpec
from .library.model import Entry

Role = str          # "home" | "overlay" | "toast"
OverlayMode = str   # "hidden" | "passive" | "active"
Route = str         # "home" | "overlay" | "app" | "mouse"


class Config(Protocol):
    """Settings in settings.json. Keys with dots ("audio.ui_volume")."""
    def get(self, key: str, default: Any = None) -> Any: ...
    def set(self, key: str, value: Any) -> None: ...            # calls observers; in Home a dedicated thread writes the file (E43)
    def on_change(self, prefix: str, fn: Callable[[str, Any], None]) -> None: ...
    def reset(self, key: str) -> None: ...                      # back to the default
    def reset_all(self) -> list[str]: ...                       # everything back to the defaults; returns the changed keys
    def add_defaults(self, table: dict[str, Any]) -> None: ...  # register a component's defaults (E22)
    def all(self) -> dict[str, Any]: ...


class Rpc(Protocol):
    def method(self, name: str) -> Callable: ...                 # decorator: fn(params: dict) -> dict | Future | None
    def register(self, name: str, fn: Callable[[dict], Any]) -> None: ...
    def emit(self, event: str, payload: dict | None = None, target: Role | None = None) -> None: ...
    def dispatch(self, role: Role, name: str, params: dict) -> Any: ...   # calls the method; an exception = error to the page
    def names(self) -> list[str]: ...
    # Reply to the page; meta gets "deferred" if the method returned a Future
    def handle(self, role: Role, message: Any, reply: Callable[[dict], None], meta: dict | None = None) -> None: ...


class StateStore(Protocol):
    """The state that sys.state returns. update() sends the "state" event with the subset."""
    def get(self) -> dict: ...
    def value(self, key: str, default: Any = None) -> Any: ...
    def update(self, **partial: Any) -> None: ...


class UiHost(Protocol):
    def start(self) -> None: ...                                 # create windows, load pages
    def emit(self, role: Role | None, event: str, payload: dict | None) -> None: ...
    def eval(self, role: Role, js: str, callback: Callable[[Any], None] | None = None) -> None: ...
    def snapshot(self, role: Role, path: str, callback: Callable[[bool], None] | None = None) -> None: ...
    def reload(self, role: Role) -> None: ...
    def xid(self, role: Role) -> int: ...                        # X window ID, 0 while not realized
    def frames(self, reset: bool = False) -> dict: ...           # frames drawn per role since the last reset
    def resize(self, width: int | None = None, height: int | None = None) -> None: ...   # follow the root
    on_realize: Callable[[Role, int], None] | None               # set by main; runs BEFORE fading in (mark the window)
    on_first_frame: Callable[[Role], None] | None
    on_beat: Callable[[Role], None] | None
    on_page_failed: Callable[[Role, str, str], None] | None      # (role, address, text): page cannot be loaded
    on_crash_loop: Callable[[Role], None] | None                 # web process of a role keeps crashing


class Gamescope(Protocol):
    """X properties of the Gamescope session (root of Xwayland 0, windows on both servers).
    server: 0 = Xwayland 0 (Home, overlay), 1 = Xwayland 1 (games; Home finds it itself, E36)."""
    def get(self, name: str, window: int | None = None, server: int = 0) -> list[int] | None: ...
    def set(self, name: str, values: list[int], window: int | None = None, server: int = 0) -> None: ...
    def delete(self, name: str, window: int | None = None, server: int = 0) -> None: ...
    def focused_app(self) -> int: ...
    def focusable_apps(self) -> list[int]: ...
    def focusable_windows(self) -> list[tuple[int, int, int]]: ...   # (xid, app_id, pid)
    def root_size(self) -> tuple[int, int]: ...                 # root of Xwayland 0 (Home, overlay)
    def game_root_size(self) -> tuple[int, int]: ...            # root of Xwayland 1 (game resolution)
    def game_display(self) -> str: ...                           # DISPLAY of Xwayland 1 (":N")
    def hdr_output_active(self) -> bool: ...                     # GAMESCOPE_HDR_OUTPUT_FEEDBACK == 1
    def watch(self, callback: Callable[[str], None]) -> None: ...   # "focus" | "apps" | "size" | "baselayer"


class FocusManager(Protocol):
    foreground: int | None                                       # our app ID in front, None = Home
    overlay_mode: OverlayMode
    def tag_window(self, role: Role, xid: int) -> None: ...       # home: STEAM_GAME=HOME_APPID; overlay: STEAM_OVERLAY=1, opacity 0; toast: STEAM_OVERLAY=1, no input, opacity 0
    def start(self) -> None: ...                                 # observers on, write list [HOME]
    def set_foreground(self, app_id: int | None) -> None: ...    # list [app_id, HOME] or [HOME] (E35)
    def overlay(self, mode: OverlayMode) -> None: ...
    def toast_visible(self, on: bool) -> None: ...                # the notification layer (its own window) shows or hides
    def apply_session_defaults(self) -> None: ...                # ITM off, game resolution; never GAMESCOPE_FPS_LIMIT (E23)
    def on_change(self, fn: Callable[[], None]) -> None: ...     # foreground or overlay has changed
    def set_app_options(self, app_id: int, fps_limit: int | None = None,
                        resolution: str | None = None) -> None: ...   # applies while this app is in front
    def set_hdr(self, on: bool) -> None: ...


class RunningApp(Protocol):
    app_id: int
    entry_id: str
    reaper_pid: int
    started: float
    frozen: bool
    spec: LaunchSpec
    visible: bool                                                # already has a window in GAMESCOPE_FOCUSABLE_APPS
    closing: bool                                                # is being terminated: do not resume (E40)
    exited: bool
    exit_code: int | None                                        # of the reaper; no statement after closing it ourselves
    runtime: float                                               # seconds without the paused time
    frozen_total: float
    frozen_since: float
    adopted: bool                                                # adopted after a Home restart
    log_path: str


class AppManager(Protocol):
    def launch(self, spec: LaunchSpec) -> RunningApp: ...        # LaunchError on failure
    def running(self) -> list[RunningApp]: ...
    def by_entry(self, entry_id: str) -> RunningApp | None: ...
    def by_app_id(self, app_id: int) -> RunningApp | None: ...
    def freeze(self, app: RunningApp) -> None: ...
    def thaw(self, app: RunningApp) -> None: ...
    def close(self, app: RunningApp) -> None: ...                # stages: polite, 8 s, SIGKILL to descendants
    def kill(self, app: RunningApp) -> None: ...
    def shutdown(self) -> None: ...                              # blocking; Home closes via shell.after_shutdown (E39)
    def adopt(self) -> list[RunningApp]: ...                     # adopt running apps of an earlier Home (running.json)
    def on_change(self, fn: Callable[[RunningApp, str], None]) -> None: ...   # "started" | "visible" | "exited" | "frozen" | "thawed"


class InputService(Protocol):
    route: Route
    def start(self) -> None: ...
    def stop(self) -> None: ...
    def set_route(self, route: Route, display: str | None = None, profile: str = "mouse",
                  look: float = 1.0, layout: str = "", keys: dict | None = None) -> None: ...   # only for "mouse": display, profile
    # ("mouse"/"keys"/"game"/"term"/"cards"), look (look around, "game"), layout (jump spots, "cards"),
    # keys (E109: the game's key mapping {key: target} from the pad_keys option, "game" only; None = E64)
    # The front game's own jump spots ({name: {x, y, w, h}}, option pad_spots, E99) on top of the
    # layout; takes effect immediately, without rebuilding the mouse. set_route resets them to {}.
    def set_spots(self, spots: dict) -> None: ...
    @property
    def mouse_spots(self) -> dict: ...                           # the own spots currently in effect (copy)
    def set_exclusive(self, on: bool) -> None: ...               # pads via EVIOCGRAB only for couch (overlay over app)
    def inject(self, button: str, phase: str = "press") -> None: ...            # "press" | "down" | "up"; also for tests
    def all_neutral(self) -> bool: ...
    def pads(self) -> list[dict]: ...                            # [{id, name, battery, charging, type, slot}]
    def idle_seconds(self) -> float: ...
    def rumble(self, kind: str) -> None: ...
    def release_triggers(self) -> int: ...                      # adaptive triggers released (after a game)
    def type_text(self, text: str) -> None: ...                  # XTEST into the front app
    def press_key(self, name: str) -> None: ...                  # "Return", "BackSpace", "Escape", "Tab", arrows
    def press_combo(self, names: Any) -> None: ...               # E139: held combination, e.g. Ctrl+Shift+Alt+F11
    # Callbacks, set by main:
    on_button: Callable[[str, bool], None] | None                # (key, repeat) for route home/overlay
    on_ps: Callable[[str, float], None] | None                   # ("short"|"long"|"options"|"options-done"|"options-cancel"|"keyboard", fortschritt)
    on_pads_changed: Callable[[], None] | None
    on_type_error: Callable[[str], None] | None                  # typing failed (German sentence)
    on_idle_off: Callable[[dict], None] | None                   # {id, name, slot}: pad unused for as long as input.idle_off_minutes
    on_cable_pad: Callable[[dict], None] | None                  # {id, name, hidraw}: DualSense plugged in via USB (cable pairing)
    on_spot: Callable[[str, dict], None] | None                  # (key, {x, y, w, h}): Create held + jump key has remembered the pointer spot (E99)


class LibraryIndex(Protocol):
    def entries(self) -> list[Entry]: ...
    def get(self, entry_id: str) -> Entry | None: ...
    def rescan(self) -> Future: ...
    def set_option(self, entry_id: str, key: str, value: Any) -> None: ...
    def set_hidden(self, entry_id: str, hidden: bool) -> None: ...
    def set_favorite(self, entry_id: str, favorite: bool) -> None: ...   # E99; KeyError for an unknown entry
    def record_play(self, entry_id: str, seconds: int) -> None: ...
    def week_playtime(self, entry_id: str, now: float | None = None) -> int: ...   # seconds since Monday 0:00 (local time)
    def touch(self, entry_id: str) -> None: ...                  # last started = now
    def add_local(self, entry: Entry) -> None: ...               # from the archive installer
    def remove_local(self, entry_id: str) -> bool: ...
    def update_art(self, arts: dict[str, dict], notify: bool = False) -> list[str]: ...   # add images later; returns the changed ids
    def add_volume(self, path: str, mount: bool | None = None) -> None: ...   # register a volume: if it is missing, everything stays as available=False
    def missing_volumes(self) -> list[str]: ...
    def position(self, entry_id: str) -> int: ...                # rank by "last played"
    def first_scan_pending(self) -> Future | None: ...           # the first run, while it is still running
    describe_env: Callable[[], dict] | None                      # environment for lib.get (Proton version, global switches)
    detail_hooks: list[Callable[[Entry, dict], None]]            # supplement the result of lib.get (e.g. choices)
    def on_change(self, fn: Callable[[], None]) -> None: ...
    def on_rename(self, fn: Callable[[Entry], None]) -> None: ...  # after lib.rename, when the effective name changed (E99)
    def with_own_title(self, entry: Entry) -> Entry: ...         # entry of a source with its own name (E90); otherwise itself
    # E108: playtime review purely from storage; range "week" | "month" | "all", offset 0 = the
    # current period, other values page back (shape of the result: docs/research/e103/SPEC.md 9.3)
    def stats(self, range: str = "week", offset: int = 0, now: float | None = None) -> dict: ...
    # E106: transferable metadata per entry (names, favourites, hidden items, options, playtime)
    def export_meta(self) -> dict: ...
    def import_meta(self, data: dict, now: float | None = None) -> dict: ...   # -> {applied: n, skipped: [ids]}
    def export_sessions(self) -> list: ...                       # E106: session history of the transferable entries
    def import_sessions(self, items: Any) -> dict: ...           # E106: -> {applied, skipped}
    inactive_sources: Callable[[], Any] | None                   # E108: switched-off sources (seen_sources)
