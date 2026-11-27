"""Area "Updates" (E133, request 2026-10-27: "In Vorbis OS settings there should be a separate
update area, no longer under System. It should become clearer here, I have to go through too many submenus
to see all updates. There should also be a changelog for Vorbis OS.").

One page for everything, in the left sidebar under "Games" (AREA_ORDER 55, request 2026-10-27; visible without roles,
dot included). One row per area; if something is pending, the row itself is the button:

  Update all                   updates.all     Apps and Epic games (whatever works without a confirmation today)
  Check for updates now        updates.check   System software, apps, Proton, games and Vorbis OS at once
  System software              system.os.install | system.os.reboot | link to system.software
  Vorbis OS                    system.launcher.update | system.launcher.restart | link to system.launcher
  What's new                   updates.notes   Changelog in the paging dialog (result {"notes": ...}, changelog.py)
  Apps and runtimes            system.apps.update | link to system.apps (list)
  Proton-CachyOS               system.updates.proton.install | state; below it "Proton versions" (system.proton)
  (no row for games: removed 2026-11-24 on request; a game updates from its own page)

State, flows, confirmations and locks still belong to the system area (settings/system.py, building blocks
update_*): rows with "system." are routed by the tree to it according to their prefix, also from this page; their IDs and
confirmations are the same as on the subpages. The subpages remain for details (list of apps, of
Proton versions, version of the system). This page fetches the system area via the tree (attach).
"""
from __future__ import annotations

import logging

from . import rows as R
from .rows import AREA_ORDER, Page, SettingsError
from .system import ASK_HINT, NOTES_HINT, NOTES_HINT_NEW

log = logging.getLogger("couch.settings.updates")

PAGE = "updates"
UNAVAILABLE = "That's not available right now."


class UpdatesArea:
    id = PAGE
    label = "Updates"
    icon = "update"
    order = AREA_ORDER["updates"]

    def __init__(self, deps):
        self.deps = deps
        self._tree = None

    def attach(self, tree) -> None:
        """Called by the tree after all areas are loaded: state and actions live in the system area."""
        self._tree = tree

    def _system(self):
        area = self._tree.area("system") if self._tree is not None else None
        return area if callable(getattr(area, "update_os_row", None)) else None

    # --- Page ---------------------------------------------------------------------------

    def pages(self) -> list[str]:
        return [PAGE]

    def page(self, page_id: str) -> Page:
        if page_id != PAGE:
            raise KeyError(page_id)
        return Page(PAGE, "Updates", self._rows())

    def _rows(self) -> list:
        sysa = self._system()
        if sysa is None:
            return [R.info("updates.gone", UNAVAILABLE, enabled=False)]
        rows = []
        rows += self._head_rows(sysa)
        rows.append(self._safe(sysa.update_os_row, "updates.os.failed", "System software"))
        launcher = self._safe(sysa.update_launcher_row, "updates.launcher.failed", "Vorbis OS")
        if launcher is not None:
            rows.append(launcher)
            rows.append(self._notes_row(sysa))
        rows.append(self._safe(sysa.update_apps_row, "updates.apps.failed", "Apps and runtimes"))
        rows += self._safe_list(sysa.update_proton_rows, "updates.proton.failed", "Proton")
        return rows

    def _head_rows(self, sysa) -> list:
        try:
            s = sysa.update_summary()
        except Exception:  # noqa: BLE001  (a broken source must not cost us the overview)
            log.exception("Updates overview")
            s = {"auto": 0, "ask": [], "checking": False}
        n = s["auto"]
        if n:
            value, hint = ("%d updates" % n if n != 1 else "1 update"), ASK_HINT
        else:
            value = ""
            hint = ("There's nothing to update right now without asking first. Update system software, Vorbis OS "
                    "and Proton with the button in their row." if s["ask"] else "There's nothing to update right now.")
        return [
            R.action("updates.all", "Update everything", value=value, enabled=bool(n), hint=hint),
            R.action("updates.check", "Check for updates now", value="Searching…" if s["checking"] else "",
                     hint="Checks everything at once: system software, Vorbis OS, apps, Proton and games. This "
                          "also happens on its own every 12 hours, and once a day for Vorbis OS."),
        ]

    def _notes_row(self, sysa) -> R.Row:
        s = sysa.launcher_status() or {}
        new = s.get("pending") or s.get("available") or ""
        return R.action("updates.notes", "What's new", value=new or str(s.get("own") or ""),
                        hint=NOTES_HINT_NEW if new else NOTES_HINT)

    @staticmethod
    def _safe(fn, fail_id: str, label: str):
        try:
            return fn()
        except Exception:  # noqa: BLE001
            log.exception("Updates: row %s", label)
            return R.info(fail_id, label, "Can't be read right now", enabled=False)

    @classmethod
    def _safe_list(cls, fn, fail_id: str, label: str) -> list:
        out = cls._safe(fn, fail_id, label)
        return out if isinstance(out, list) else [out]

    # --- Actions ------------------------------------------------------------------------

    def set(self, row_id: str, value):
        raise SettingsError("This setting doesn't exist.")

    def action(self, row_id: str, value=None):
        sysa = self._system()
        if sysa is None:
            raise SettingsError(UNAVAILABLE)
        if row_id == "updates.all":
            return sysa.update_all()
        if row_id == "updates.check":
            return sysa.check_all()
        if row_id == "updates.notes":
            return sysa.launcher_notes()
        raise SettingsError("This action doesn't exist.")


def make_area(deps) -> UpdatesArea:
    return UpdatesArea(deps)
