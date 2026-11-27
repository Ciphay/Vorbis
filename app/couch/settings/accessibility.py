"""Settings › Accessibility.

Only what the UI implements: reduce motion and text size. Both are pure
settings; the page reads them via sys.state and the config change event respectively.
"""
from __future__ import annotations

from .rows import AREA_ORDER, Page, SettingsError, option, select, toggle

AREA_ID = "accessibility"

DEFAULTS = {
    "ui.reduce_motion": False,
    "ui.scale": 1.0,
}

TEXT_SIZES = ((1.0, "Normal"), (1.1, "Large"), (1.2, "Very large"))


def nearest_scale(value) -> float:
    """Snap the stored value to one of the offered steps (JSON turns 1.0 into 1)."""
    try:
        v = float(value)
    except (TypeError, ValueError):
        v = DEFAULTS["ui.scale"]
    return min((s for s, _ in TEXT_SIZES), key=lambda s: abs(s - v))


class AccessibilityArea:
    id = AREA_ID
    label = "Accessibility"
    icon = "access"
    order = AREA_ORDER.get(AREA_ID, 100)

    def __init__(self, deps):
        self.config = deps.config

    def pages(self) -> list[str]:
        return [AREA_ID]

    def page(self, page_id: str) -> Page:
        if page_id != AREA_ID:
            raise KeyError(page_id)
        return Page(AREA_ID, self.label, [
            toggle("accessibility.reduce_motion", "Reduce motion",
                   self.config.get("ui.reduce_motion", DEFAULTS["ui.reduce_motion"]),
                   hint="Turns off interface transitions and animations.",
                   default=DEFAULTS["ui.reduce_motion"]),
            select("accessibility.text_size", "Text size",
                   nearest_scale(self.config.get("ui.scale", DEFAULTS["ui.scale"])),
                   [option(s, label) for s, label in TEXT_SIZES], default=DEFAULTS["ui.scale"]),
        ])

    def set(self, row_id: str, value):
        if row_id == "accessibility.reduce_motion":
            self.config.set("ui.reduce_motion", bool(value))
            return None
        if row_id == "accessibility.text_size":
            try:
                v = float(value)
            except (TypeError, ValueError):
                raise SettingsError("This text size doesn't exist.") from None
            if min(abs(s - v) for s, _ in TEXT_SIZES) > 0.005:
                raise SettingsError("This text size doesn't exist.")
            self.config.set("ui.scale", nearest_scale(v))
            return None
        raise SettingsError("This setting can't be changed.")

    def action(self, row_id: str, value=None):
        raise SettingsError("This action doesn't exist.")


def make_area(deps) -> AccessibilityArea:
    return AccessibilityArea(deps)
