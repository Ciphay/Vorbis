"""Window and bridge to the interface (host), test control (testctl), stand-ins for the services (fakes).

This module itself does not load GTK: the display check must run before GTK opens
a connection to $DISPLAY on import.
"""
from __future__ import annotations

import os


class DisplayError(RuntimeError):
    pass


def require_gamescope_display() -> str:
    """Aborts if DISPLAY is not a Gamescope Xwayland. The Home must never open a window on
    a desktop (SAFETY 13); Gamescope is recognized only by GAMESCOPE_XWAYLAND_SERVER_ID
    (Steam also sets other GAMESCOPE_* properties on the KDE desktop)."""
    name = os.environ.get("DISPLAY", "")
    if not name:
        raise DisplayError("DISPLAY isn't set")
    from Xlib import X, display as xdisplay
    from .. import xfix
    try:
        d = xfix.repair(xdisplay.Display(name))
    except Exception as e:
        raise DisplayError("no connection to %s: %s" % (name, e)) from None
    try:
        prop = d.screen().root.get_full_property(
            d.intern_atom("GAMESCOPE_XWAYLAND_SERVER_ID"), X.AnyPropertyType)
    finally:
        d.close()
    if prop is None:
        raise DisplayError("%s isn't a Gamescope Xwayland; Home only starts in Game Mode" % name)
    return name


def require_display() -> str:
    """The check before Home opens a window: in the game mode DISPLAY must be a Gamescope Xwayland (require_gamescope_display); in the
    installer it is the compositor it was started in (a Wayland socket, or an X server that can be reached), but only where a window is
    safe (standalone.display_allowed)."""
    from .. import standalone
    if not standalone.installer_mode():
        return require_gamescope_display()
    if not standalone.display_allowed():
        raise DisplayError("the installer opens a window only in the live system (or on a simulated machine)")
    if standalone.wayland():
        socket_name = os.environ.get("WAYLAND_DISPLAY", "")
        if not socket_name:
            raise DisplayError("WAYLAND_DISPLAY isn't set")
        path = socket_name if os.path.isabs(socket_name) else os.path.join(os.environ.get("XDG_RUNTIME_DIR", ""), socket_name)
        if not os.path.exists(path):
            raise DisplayError("no Wayland socket at %s" % path)
        return socket_name
    name = os.environ.get("DISPLAY", "")
    if not name:
        raise DisplayError("DISPLAY isn't set")
    import time
    from Xlib import display as xdisplay
    from .. import xfix
    deadline, error = time.monotonic() + 20.0, None
    while time.monotonic() < deadline:
        try:
            xfix.repair(xdisplay.Display(name)).close()
            return name
        except Exception as e:
            error = e
            time.sleep(0.5)
    raise DisplayError("no connection to %s: %s" % (name, error))


def _splash_overlay(host, view):
    """Home's page with the boot screen on top of it (installer): the screen is never empty between the session's start and the first
    page. Tells the boot screen of its own (python3 -m couch.splash) that Home's window is up."""
    from gi.repository import Gtk
    from .. import splash
    try:
        area = splash.make_area()
    except Exception:                       # the boot screen is only decoration: Home must start without it
        from .. import log
        log.get("ui").exception("no boot screen in Home's window")
        return view
    overlay = Gtk.Overlay()
    overlay.set_child(view)
    overlay.add_overlay(area)
    host._splash = area
    def on_map(*_args):
        try:
            open(splash.visible_marker(), "w").close()
        except OSError:
            pass
    overlay.connect("map", on_map)
    return overlay
