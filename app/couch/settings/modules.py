"""Area "Modules": the parts Vorbis OS runs on that come from outside it. For now one: Aurelia (the program that opens the Steam games).

The page lists the modules, directly under "Apps" in the left sidebar; each one opens its own page with its options:

  Modules
    Aurelia                modules.aurelia-page     opens the Aurelia page; its state in the note ("Up to date", "New version" ...)
  Aurelia (modules.aurelia)
    Aurelia                modules.aurelia          state in the value ("Up to date", "New version", "Downloading … 40 %"), the release
                                                    that is installed in the note
    Check for updates      modules.aurelia.check    asks GitHub now (it also happens on its own once a page is open and the last check is old)
    Update Aurelia         modules.aurelia.update   only with a new version: downloads, checks, swaps the program and restarts the service

The work belongs to couch/aurelia_update.py (deps.extra["aurelia_update"]); this page only shows its state and starts it.
"""
from __future__ import annotations

import logging

from . import rows as R
from .rows import AREA_ORDER, Page, SettingsError

log = logging.getLogger("couch.settings.modules")

PAGE = "modules"
AURELIA_PAGE = "modules.aurelia"
UNAVAILABLE = "That's not available right now."

HINT = ("Aurelia opens your Steam games without the Steam client. An update replaces the program (with the shim inside it) and "
        "restarts its service, so close games first. Downloads that are running continue by themselves afterwards.")


def _mb(size) -> int:
    return max(1, int(size or 0) // 1048576)


class ModulesArea:
    id = PAGE
    label = "Modules"
    icon = "archive"
    order = AREA_ORDER["modules"]

    def __init__(self, deps):
        self.deps = deps
        self._hooked = False

    def _updater(self):
        fn = self.deps.extra.get("aurelia_update")
        try:
            upd = fn() if callable(fn) else None
        except Exception:  # noqa: BLE001
            log.exception("aurelia_update() raised")
            return None
        if upd is not None and not self._hooked:
            upd.on_change(self._changed)                         # progress reaches the open page
            self._hooked = True
        return upd

    def _changed(self) -> None:
        self.deps.changed(PAGE)
        self.deps.changed(AURELIA_PAGE)

    def pages(self) -> list[str]:
        return [PAGE, AURELIA_PAGE]

    def page(self, page_id: str) -> Page:
        if page_id == PAGE:
            return Page(PAGE, "Modules", self._main_rows())
        if page_id == AURELIA_PAGE:
            return Page(AURELIA_PAGE, "Aurelia", self._rows())
        raise KeyError(page_id)

    def _main_rows(self) -> list:
        upd = self._updater()
        if upd is None:
            return [R.info("modules.gone", UNAVAILABLE, enabled=False)]
        return [R.link("modules.aurelia-page", "Aurelia", AURELIA_PAGE, note=self._state(upd)[0])]

    def _state(self, upd) -> tuple[str, str]:
        if upd.status()["phase"] == "idle":
            upd.check(force=False)              # opening a page asks GitHub, at most every few hours
        s = upd.status()
        phase = s["phase"]
        if not s["installed"] and phase not in ("checking", "downloading", "installing", "installed", "failed"):
            value, hint = "Not installed", "Aurelia wasn't found on this computer. Install it here."
        elif phase == "checking":
            value, hint = "Searching…", HINT
        elif phase == "downloading":
            value, hint = "Downloading … %d %%" % s["percent"], HINT
        elif phase == "installing":
            value, hint = "Installing …", HINT
        elif phase == "installed":
            value, hint = "Updated", "The new Aurelia is running."
        elif phase == "available":
            value, hint = "New version", HINT
        elif phase == "current":
            value, hint = "Up to date", HINT
        elif phase == "failed":
            value, hint = "Failed", s["error"] or HINT
        else:
            value, hint = "Not checked yet", HINT
        return value, hint

    def _rows(self) -> list:
        upd = self._updater()
        if upd is None:
            return [R.info("modules.gone", UNAVAILABLE, enabled=False)]
        value, hint = self._state(upd)
        s = upd.status()
        phase = s["phase"]
        release = s.get("release") or {}
        rows = [R.info("modules.aurelia", "Aurelia", value, note=s["tag"], hint=hint)]
        busy = upd.busy()
        rows.append(R.action("modules.aurelia.check", "Check for updates", enabled=not busy,
                             value="Searching…" if phase == "checking" else ""))
        if phase in ("available", "failed") and release:
            running = upd.games_running()
            fresh = not s["installed"]
            rows.append(R.confirm_action(
                "modules.aurelia.update", "Install Aurelia" if fresh else "Update Aurelia",
                title="Install Aurelia?" if fresh else "Update Aurelia?",
                text=("Downloads %s (%d MB), puts the Aurelia program in ~/.local/bin and starts its service."
                      if fresh else
                      "Downloads %s (%d MB), replaces the Aurelia program and restarts its service. "
                      "The previous program is kept in case something goes wrong.") % (release.get("tag", ""), _mb(release.get("size"))),
                ok="Install" if fresh else "Update", enabled=not busy and not running,
                note="Close the running game first" if running else ""))
        return rows

    def set(self, row_id: str, value):
        raise SettingsError("This setting doesn't exist.")

    def action(self, row_id: str, value=None):
        upd = self._updater()
        if upd is None:
            raise SettingsError(UNAVAILABLE)
        if row_id == "modules.aurelia.check":
            upd.check(force=True)
            return {}
        if row_id == "modules.aurelia.update":
            why = upd.install()
            if why:
                raise SettingsError(why)
            return {}
        raise SettingsError("This action doesn't exist.")


def make_area(deps) -> ModulesArea:
    return ModulesArea(deps)
