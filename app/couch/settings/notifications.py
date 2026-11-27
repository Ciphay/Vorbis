"""Settings › Notifications: which pop-ups may appear.

Pure settings; the core's notification service (couch/notify.py) reads them before every
pop-up: notify.popups (off = only the list), notify.in_game (off = nothing over a
game or an app, except the battery warning), notify.battery (off = no battery warning).
E108: notify.weekly (weekly recap "Deine Woche …", wiring_stats.py) is read by the wiring itself.
E122: notify.wishlist (offers on the Steam wishlist, wiring_wishlist.py) likewise.
"""
from __future__ import annotations

from .rows import AREA_ORDER, Page, SettingsError, toggle

AREA_ID = "notifications"

DEFAULTS = {
    "notify.popups": True,
    "notify.in_game": True,
    "notify.battery": True,
    "notify.weekly": True,                  # E108
    "notify.wishlist": True,                # E122
}

# row -> (key, label, explanation)
_TOGGLES = {
    "notifications.popups": ("notify.popups", "Show pop-ups", ""),
    "notifications.in_game": ("notify.in_game", "Show during games",
                              "Off: While a game or app is in the foreground, notifications only appear in the "
                              "list. The battery warning still shows."),
    "notifications.battery": ("notify.battery", "Controller battery warning",
                              "Notifies you when the controller's battery is less than 15 % full."),
    # E108: also appears in the list without pop-ups, so never locked
    "notifications.weekly": ("notify.weekly", "Weekly recap",
                             "At the start of each week, a notification with your play time from the previous week."),
    # E122: like the weekly recap also in the list without pop-ups, so never locked
    "notifications.wishlist": ("notify.wishlist", "Wishlist deals",
                               "Once a day the Vorbis OS checks the prices on your Steam wishlist and reports each"
                               " new deal once. Only when you're signed in to Steam in the Store."),
}
_ALWAYS = ("notifications.popups", "notifications.weekly", "notifications.wishlist")


class NotificationsArea:
    id = AREA_ID
    label = "Notifications"
    icon = "bell"
    order = AREA_ORDER.get(AREA_ID, 90)

    def __init__(self, deps):
        self.config = deps.config

    def pages(self) -> list[str]:
        return [AREA_ID]

    def page(self, page_id: str) -> Page:
        if page_id != AREA_ID:
            raise KeyError(page_id)
        popups = bool(self.config.get("notify.popups", DEFAULTS["notify.popups"]))
        rows = []
        for row_id, (key, label, text) in _TOGGLES.items():
            # Without pop-ups the two other switches have nothing to switch.
            rows.append(toggle(row_id, label, self.config.get(key, DEFAULTS[key]), hint=text,
                               enabled=popups or row_id in _ALWAYS, default=DEFAULTS[key]))
        return Page(AREA_ID, self.label, rows)

    def set(self, row_id: str, value):
        if row_id not in _TOGGLES:
            raise SettingsError("This setting can't be changed.")
        self.config.set(_TOGGLES[row_id][0], bool(value))
        return {"refresh": True} if row_id == "notifications.popups" else None

    def action(self, row_id: str, value=None):
        raise SettingsError("This action doesn't exist.")


def make_area(deps) -> NotificationsArea:
    return NotificationsArea(deps)
