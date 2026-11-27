"""Repair for python-xlib 0.33: Xlib.ext.randr.init registers its error classes under the raw
numbers 0, 1 and 2, without the extension's first_error. On every Gamescope Xwayland (it has
RandR) the ordinary X error BadValue (2) is therefore treated as BadRRModeError and BadRequest (1) as
BadRRCrtcError. Neither inherits from XError: when evaluating them python-xlib raises AttributeError
("… has no attribute 'sequence_number'") in the middle of reading, and the reply to the pending request
never arrives. Seen on 2026-10-22 at 20:21: a BadValue on focus change, Home hung for 25 s, the
supervisor restarted it. repair() restores the core error classes after opening.
"""
from __future__ import annotations

from typing import Any


def repair(d: Any) -> Any:
    """For a freshly opened Xlib.display.Display; returns it."""
    from Xlib import error
    classes = getattr(getattr(d, "display", None), "error_classes", None)
    if isinstance(classes, dict):
        classes.update(error.xerror_class)
    return d
