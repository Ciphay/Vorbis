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
    # The installer of the live system (no desktop, no overlays, no app switching) runs on the X server of cage when the machine has no
    # GPU that Gamescope's DRM backend takes (a virtual machine): the live unit sets both variables, nothing else does
    if os.environ.get("COUCH_MODE") == "osinstall" and os.environ.get("COUCH_DISPLAY") == "cage":
        return name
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
