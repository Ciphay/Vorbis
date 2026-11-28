"""The installer's own services: a display that is not Gamescope's.

The installer of the live system (COUCH_MODE=osinstall) runs in cage (a compositor with one window), not in Gamescope: it needs no layers, no
overlays and no app switching, and cage works with any GPU. So Home gets a plain X display here instead of the Gamescope properties, a focus
that only remembers what was asked, and a process manager that starts nothing. Input is the real InputService (the installer is operated by the
pad, too); it only gets no Gamescope display, so the pad stays off the "mouse" mode of games and no text is typed into other windows.

Home may open a window only on a display where that is safe: the live system (a session of its own, no desktop), or a simulated machine
(COUCH_OSINSTALL_FAKE=1: nothing real is done, a window on the developer's desktop is the point).
"""
from __future__ import annotations

import os
from typing import Any, Callable

from . import HOME_APPID, log
from .launch.spec import LaunchError

_log = log.get("standalone")

LIVE_MARKER = "/run/archiso"                     # exists in the live system of the ISO (archiso)


def installer_mode() -> bool:
    return os.environ.get("COUCH_MODE") == "osinstall"


def wayland() -> bool:
    """The installer talks to its compositor (cage) directly, without Xwayland: GDK_BACKEND=wayland in the live session's unit."""
    return installer_mode() and os.environ.get("GDK_BACKEND") == "wayland"


def display_allowed() -> bool:
    return os.path.isdir(LIVE_MARKER) or os.environ.get("COUCH_OSINSTALL_FAKE") == "1"


class StandaloneDisplay:
    """interfaces.Gamescope for a display without Gamescope: there are no Gamescope properties and no game server. The size comes from
    the monitor GTK reports, so it is the same on a Wayland and on an X11 display."""

    def __init__(self, name: str | None = None):
        self._name = name or os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY", "")
        self._watchers: list[Callable[[str], None]] = []
        self._monitors: Any = None
        self._attach()

    def _attach(self) -> None:
        """Tells the watchers when the size of the output changes."""
        try:
            from gi.repository import Gdk
            display = Gdk.Display.get_default()
            if display is None:
                return
            self._monitors = display.get_monitors()

            def changed(*_args: Any) -> None:
                for fn in list(self._watchers):
                    fn("size")
            self._monitors.connect("items-changed", changed)
            for i in range(self._monitors.get_n_items()):
                self._monitors.get_item(i).connect("notify::geometry", changed)
        except Exception:
            _log.exception("no display to watch")
            self._monitors = None

    def get(self, name: str, window: int | None = None, server: int = 0) -> list[int] | None:
        return None

    def set(self, name: str, values: list[int], window: int | None = None, server: int = 0) -> None:
        pass

    def delete(self, name: str, window: int | None = None, server: int = 0) -> None:
        pass

    def focused_app(self) -> int:
        return HOME_APPID

    def focusable_apps(self) -> list[int]:
        return [HOME_APPID]

    def focusable_windows(self) -> list[tuple[int, int, int]]:
        return []

    def root_size(self) -> tuple[int, int]:
        if self._monitors is not None and self._monitors.get_n_items():
            geometry = self._monitors.get_item(0).get_geometry()
            return geometry.width, geometry.height
        return 1920, 1080

    def game_root_size(self) -> tuple[int, int]:
        return self.root_size()

    def game_display(self) -> str:
        return self._name

    def hdr_output_active(self) -> bool:
        return False

    def watch(self, callback: Callable[[str], None]) -> None:
        self._watchers.append(callback)


class StandaloneFocus:
    """interfaces.FocusManager without Gamescope's layers. Home is the only app. The overlay and the notification window are transparent
    windows the size of the screen: Gamescope keeps them invisible and without input through window properties, but on a plain display
    server they would sit on top of Home and take the keyboard and the pointer. So they stay unmapped, and are mapped only while they are
    in use. The overlay takes all the input whenever it is shown: Gamescope's "passive" mode means "the app in front keeps the input", but
    here there is no app beneath it, and the on-screen keyboard (passive in the installer) needs the pointer and the physical keyboard.
    The notification window never takes input."""

    def __init__(self) -> None:
        self.foreground: int | None = None
        self.overlay_mode = "hidden"
        self.pending: tuple = ()
        self.hide_windows: Callable[[int], tuple] | None = None        # set by Home like on the real one: there is nothing to hide here
        self.on_launcher: Callable[[int, bool], None] | None = None
        self._observers: list[Callable[[], None]] = []
        self._show: Callable[[str, bool, bool], None] | None = None

    def attach_windows(self, show: Callable[[str, bool, bool], None]) -> None:
        """show(role, visible, take_input) maps or unmaps a window of Home (UiHost.set_role_visible)."""
        self._show = show

    def _window(self, role: str, visible: bool, take_input: bool = True) -> None:
        if self._show is not None:
            self._show(role, visible, take_input)

    def tag_window(self, role: str, xid: int) -> None:
        if role in ("overlay", "toast") and self._show is not None:
            from gi.repository import GLib
            GLib.idle_add(lambda: self._window(role, False) or False)      # after the first map: the page has started by then

    def start(self) -> None:
        pass

    def set_foreground(self, app_id: int | None) -> None:
        self.foreground = app_id
        self._changed()

    def overlay(self, mode: str) -> None:
        self.overlay_mode = mode
        self._window("overlay", mode != "hidden", True)
        self._changed()

    def toast_visible(self, on: bool) -> None:
        self._window("toast", bool(on), False)
        if on:
            self._window("home", True)              # the notification must not keep the keyboard from Home

    def apply_session_defaults(self) -> None:
        pass

    def on_change(self, fn: Callable[[], None]) -> None:
        self._observers.append(fn)

    def set_app_options(self, app_id: int, fps_limit: int | None = None, resolution: str | None = None) -> None:
        pass

    def set_hdr(self, on: bool) -> None:
        pass

    def set_pending(self, app_ids: tuple) -> None:
        self.pending = tuple(app_ids)

    # The blur behind the overlay is an effect of Gamescope's compositor: here there is none, so these only have to exist.
    def fade_blur(self, ms: int = 180) -> None:
        pass

    def refresh_blur(self) -> None:
        pass

    # No app is ever started, so there is no launcher, no game window and nothing to wait for.
    def waits_for_game(self, app_id: int) -> bool:
        return False

    def game_window_pids(self, app_id: int) -> list[int]:
        return []

    def game_seen(self, app_id: int) -> bool | None:
        return None

    def _changed(self) -> None:
        for fn in list(self._observers):
            fn()


class NoApps:
    """interfaces.AppManager of a system that is being installed: no app is started."""

    def __init__(self) -> None:
        self._observers: list[Callable[[Any, str], None]] = []

    def launch(self, spec: Any) -> Any:
        raise LaunchError("Apps cannot be started while the system is being installed.")

    def running(self) -> list[Any]:
        return []

    def by_entry(self, entry_id: str) -> None:
        return None

    def by_app_id(self, app_id: int) -> None:
        return None

    def freeze(self, app: Any) -> None:
        pass

    def thaw(self, app: Any) -> None:
        pass

    def close(self, app: Any) -> None:
        pass

    def kill(self, app: Any) -> None:
        pass

    def shutdown(self) -> None:
        pass

    def adopt(self) -> list[Any]:
        return []                                   # no app of an earlier Home is running while the system is being installed

    def on_change(self, fn: Callable[[Any, str], None]) -> None:
        self._observers.append(fn)


def make(config: Any) -> tuple:
    """-> (gs, focus, procs, input) for the installer: standalone display, focus and apps, and the real input service."""
    from .input.service import InputService
    gs = StandaloneDisplay()
    return gs, StandaloneFocus(), NoApps(), InputService(config, None)
