"""Settings › Connected accounts.

The accounts the console is signed in to. Only Steam for now: the account Aurelia uses to download, play and sync
(deps.extra["steam_account"], read from Aurelia's own session; the Steam client is not involved). Opening the
row shows the profile screen (web/js/screens/steam-profile.js).
"""
from __future__ import annotations

import logging

from .rows import AREA_ORDER, Page, SettingsError, action, call_or_raise, info

log = logging.getLogger(__name__)

AREA_ID = "accounts"
ROW_STEAM = "accounts.steam"
ROW_SERVICE = "accounts.service"
ROW_CONNECTION = "accounts.connection"


class AccountsArea:
    id = AREA_ID
    label = "Connected accounts"
    icon = "user"
    order = AREA_ORDER.get(AREA_ID, 45)

    def __init__(self, deps):
        self.extra = getattr(deps, "extra", None) or {}

    def pages(self) -> list[str]:
        return [AREA_ID]

    def _steam(self) -> dict:
        fn = self.extra.get("steam_account")
        if not callable(fn):
            return {}
        try:
            acc = call_or_raise(fn)
        except Exception:  # noqa: BLE001  (display only)
            log.exception("Reading the Steam account")
            return {}
        if isinstance(acc, str):
            acc = {"name": acc}
        return acc if isinstance(acc, dict) else {}

    def page(self, page_id: str) -> Page:
        if page_id != AREA_ID:
            raise KeyError(page_id)
        acc = self._steam()
        name = acc.get("persona") or acc.get("name") or acc.get("account") or ""
        logged_in = acc.get("logged_in", bool(name))
        state = (name or "Not signed in") if logged_in or not name else "Signed out"
        rows = [
            action(ROW_STEAM, "Steam", note=state,
                   hint="Your Steam profile, and where you switch accounts or sign out."),
        ]
        service = self._note("bridge_service")
        if service:
            rows.append(action(ROW_SERVICE, "Aurelia background service", note=service,
                               hint="Keeps Steam ready in the background so games open faster, and lets them "
                                    "start without a connection. Select to turn it on."))
        connection = self._note("bridge_connection")
        if connection:
            rows.append(info(ROW_CONNECTION, "Game connection", connection))
        return Page(AREA_ID, self.label, rows)

    def _note(self, key: str) -> str:
        fn = self.extra.get(key)
        if not callable(fn):
            return ""
        try:
            return str(call_or_raise(fn) or "")
        except Exception:  # noqa: BLE001  (display only)
            log.exception("Reading %s", key)
            return ""

    def set(self, row_id: str, value):
        raise SettingsError("This setting can't be changed.")

    def action(self, row_id: str, value=None):
        if row_id == ROW_STEAM:
            return {"ui": "steam-profile"}
        if row_id == ROW_SERVICE:
            fn = self.extra.get("bridge_service_install")
            msg = call_or_raise(fn) if callable(fn) else "Aurelia isn't available."
            if msg:
                raise SettingsError(str(msg))
            return {}
        raise SettingsError("This action doesn't exist.")


def make_area(deps) -> AccountsArea:
    return AccountsArea(deps)
