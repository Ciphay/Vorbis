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


def display_allowed() -> bool:
    return os.path.isdir(LIVE_MARKER) or os.environ.get("COUCH_OSINSTALL_FAKE") == "1"


class StandaloneDisplay:
    """interfaces.Gamescope for a display without Gamescope: there are no Gamescope properties and no game server."""

    def __init__(self, name: str | None = None):
        self._name = name or os.environ.get("DISPLAY", "")
        self._watchers: list[Callable[[str], None]] = []
        self._x: Any = None
        self._attach()

    def _attach(self) -> None:
        """Reads the size of the root window and tells the watchers when it changes (the output was resized)."""
        try:
            from gi.repository import GLib
            from Xlib import X, display as xdisplay
            d = xdisplay.Display(self._name)
            root = d.screen().root
            root.change_attributes(event_mask=X.StructureNotifyMask)
            d.sync()
            self._x = d

            def readable(*_args: Any) -> bool:
                changed = False
                while d.pending_events():
                    event = d.next_event()
                    if event.type == X.ConfigureNotify and event.window == root:
                        changed = True
                if changed:
                    for fn in list(self._watchers):
                        fn("size")
                return True
            GLib.io_add_watch(d.fileno(), GLib.PRIORITY_DEFAULT, GLib.IOCondition.IN, readable)
        except Exception:
            _log.exception("no X connection to %s", self._name)
            self._x = None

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
        if self._x is not None:
            geometry = self._x.screen().root.get_geometry()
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
    """interfaces.FocusManager: Home is the only app; what is asked is remembered and reported, nothing is written anywhere."""

    def __init__(self) -> None:
        self.foreground: int | None = None
        self.overlay_mode = "hidden"
        self._observers: list[Callable[[], None]] = []

    def tag_window(self, role: str, xid: int) -> None:
        pass

    def start(self) -> None:
        pass

    def set_foreground(self, app_id: int | None) -> None:
        self.foreground = app_id
        self._changed()

    def overlay(self, mode: str) -> None:
        self.overlay_mode = mode
        self._changed()

    def toast_visible(self, on: bool) -> None:
        pass

    def apply_session_defaults(self) -> None:
        pass

    def on_change(self, fn: Callable[[], None]) -> None:
        self._observers.append(fn)

    def set_app_options(self, app_id: int, fps_limit: int | None = None, resolution: str | None = None) -> None:
        pass

    def set_hdr(self, on: bool) -> None:
        pass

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

    def on_change(self, fn: Callable[[Any, str], None]) -> None:
        self._observers.append(fn)


def make(config: Any) -> tuple:
    """-> (gs, focus, procs, input) for the installer: standalone display, focus and apps, and the real input service."""
    from .input.service import InputService
    gs = StandaloneDisplay()
    return gs, StandaloneFocus(), NoApps(), InputService(config, None)
