"""Section "Vorbis OS" (until 2026-10-19 "Konsolen-Modus"): everything that concerns this interface itself.

Version, installed release and its folder, state of the fallback layer (backups and
failed starts of the supervisor from <state>, read-only), switch to the desktop, restart of the
UI (deps.extra["power"] with "desktop" or "restart-session"), explanation of the
emergency handle, locations of the logs, reset settings. “Setup” (E105) and "Einstellungen
sichern und übernehmen" (E106) only open the UI's own screens ({"ui": …}).
Only the own settings folder is written to (deps.paths.config_dir): settings.json – nothing else. The hard emergency switch <config>/disabled is only
meant for repair from the desktop and deliberately does not appear here: there would be
no way back from it on the TV.

deps.extra (all optional):
    "power"(id)          like power.do; here "desktop", "restart-session"
    "busy"()             -> [German sentences], what a switch would currently end or disturb
                         (running games, installations); they appear in the confirmation prompts (E31)
    "reset_settings"()   resets all settings and applies them
    "release_dir"        folder the UI is currently running from
"""
from __future__ import annotations

import copy
import json
import logging
import os
import time

from . import rows as R
from .backends import fmt_bytes
from .rows import AREA_ORDER, Page, SettingsError

log = logging.getLogger("couch.settings.session")

try:
    from .. import VERSION
except Exception:  # noqa: BLE001
    VERSION = "unknown"


# row -> action of the on/off service (power.do)
_POWER = {"session.desktop": "desktop", "session.restart": "restart-session"}
# row -> own screen of the UI (E103: screens/settings.js opens result.ui if there is one)
_SCREENS = {"session.setup": {"ui": "setup-welcome", "params": {"from": "settings"}},     # E105
            "session.backup": {"ui": "backup"}}                                         # E106


class SessionArea:
    id = "session"
    label = "Vorbis OS"
    icon = "info"
    order = AREA_ORDER["session"]

    def __init__(self, deps):
        self.deps = deps

    # --- Locations ----------------------------------------------------------------------------

    def _settings_file(self) -> str:
        return os.path.join(self.deps.paths.config_dir, "settings.json")

    def _release(self, name: str) -> str | None:
        """Name of the release behind the link <data>/<name> (current | previous), otherwise None."""
        link = os.path.join(self.deps.paths.data_dir, name)
        if not os.path.exists(link):
            return None
        return os.path.basename(os.path.realpath(link))

    def _release_dir(self) -> str:
        """Folder this UI runs from (<release> above app/couch/settings/)."""
        given = self.deps.extra.get("release_dir")
        if isinstance(given, str) and given:
            return os.path.realpath(given)
        here = os.path.realpath(__file__)
        for _ in range(4):
            here = os.path.dirname(here)
        return here

    def _running_from_release(self) -> bool:
        cur = os.path.join(self.deps.paths.data_dir, "current")
        if not os.path.exists(cur):
            return False
        return os.path.realpath(cur) == self._release_dir()

    # --- Fallback layer (read-only; the files belong to the supervisor) ---------------------

    def _fuses(self) -> list[tuple[str, str]]:
        """Backups that are set: [(name, line with time and reason)]."""
        out = []
        for name in ("fuse-current", "fuse-launcher"):
            path = os.path.join(self.deps.paths.state_dir, name)
            if not os.path.lexists(path):
                continue
            why = ""
            try:
                with open(path, encoding="utf-8", errors="replace") as f:
                    lines = f.read(2000).splitlines()
                why = lines[1].strip() if len(lines) > 1 else ""
            except OSError:
                pass
            out.append((name, why))
        return out

    def _failed_starts(self) -> list[float]:
        try:
            with open(os.path.join(self.deps.paths.state_dir, "failed-starts"), encoding="utf-8") as f:
                data = json.loads(f.read(20000))
        except (OSError, ValueError):
            return []
        stamps = data.get("fails") if isinstance(data, dict) else None
        return [float(t) for t in stamps or []
                if isinstance(t, (int, float)) and not isinstance(t, bool)]

    def _fallback_rows(self) -> list:
        fuses = self._fuses()
        names = {"fuse-current": "Previous version instead of the new one",
                 "fuse-launcher": "Steam Big Picture instead of this interface"}
        if fuses:
            value = " · ".join(names[n] for n, _ in fuses)
            hint = " ".join(why for _, why in fuses if why) or \
                "A safeguard stays in effect until a new version is installed."
        else:
            value, hint = "None set", ""
        rows = [R.info("session.fuses", "Safeguards", value, hint=hint,
                       note="Fallback active" if fuses else "")]
        fails = self._failed_starts()
        if fuses:
            state = "Kicked in last time"
        elif fails:
            last = time.strftime("%d.%m.%Y, %H:%M", time.localtime(max(fails)))
            n = len(fails)
            state = ("1 failed start" if n == 1 else "%d failed starts" % n) + ", last at %s" % last
        else:
            state = "Hasn't kicked in"
        rows.append(R.info("session.fallback", "Fallback", state,
                           hint="If this interface fails to start three times, the console uses the previous "
                                "version, then Steam Big Picture."))
        return rows

    def _busy_text(self) -> str:
        """What a switch would end, as appended sentences (E31)."""
        fn = self.deps.extra.get("busy")
        if not callable(fn):
            return ""
        try:
            lines = [str(t).strip() for t in (fn() or []) if str(t).strip()]
        except Exception:  # noqa: BLE001 - the prompt also works without these sentences
            log.exception("busy() raises")
            return ""
        return (" " + " ".join(lines)) if lines else ""

    # --- Pages --------------------------------------------------------------------------

    def pages(self) -> list[str]:
        return ["session", "session.logs"]

    def page(self, page_id: str) -> Page:
        if page_id == "session":
            return Page(page_id, "Vorbis OS", self._main_rows())
        if page_id == "session.logs":
            return Page(page_id, "Logs", self._log_rows())
        raise KeyError(page_id)

    def _main_rows(self) -> list:
        power = callable(self.deps.extra.get("power"))
        off = "" if power else "Not available"
        cur, prev = self._release("current"), self._release("previous")
        busy = self._busy_text()
        rows = [
            R.info("session.version", "Version", VERSION),
            R.info("session.release", "Installed version", cur or "Not installed",
                   note="" if not cur else ("Active" if self._running_from_release() else "Running from the development folder")),
            R.info("session.release-dir", "Release folder", self._release_dir()),
            R.info("session.previous", "Previous version", prev or "None",
                   hint="If the installed version fails to start three times, the console switches to the previous one on its own."),
        ]
        rows += self._fallback_rows()
        rows += [
            R.confirm_action("session.desktop", "Switch to desktop", title="Switch to desktop?",
                             text="The console will quit and the desktop will start on the monitors at the desk. "
                                  "Running games will be closed. You can only return from there."
                                  + busy,
                             ok="Switch", enabled=power, note=off),
            R.confirm_action("session.restart", "Restart interface", title="Restart interface?",
                             text="The interface will close and reload right away; the PC stays on. Running games "
                                  "and apps will be closed." + busy,
                             ok="Restart", enabled=power, note=off),
            R.info("session.rescue", "Emergency shortcut", "Hold PS + Create + Options for 5 seconds",
                   hint="If this interface freezes, the emergency shortcut switches to Steam Big Picture – and "
                        "back again the same way."),
            # E105/E106: open own screens (settings.action -> {"ui": <screen-id>, "params"})
            R.action("session.setup", "Setup", hint="Set up or add emulators, apps and the games location."),
            R.action("session.backup", "Back up and transfer settings",
                     hint="For a new PC or a Steam Machine."),
            R.link("session.logs-page", "Logs", "session.logs"),
            R.confirm_action("session.reset", "Reset settings", title="Reset settings?",
                             text="All settings of this interface go back to their defaults, including a saved "
                                  "SteamGridDB key. Games, saves and the Library stay untouched.",
                             ok="Reset"),
        ]
        return rows

    def _log_rows(self) -> list:
        state = self.deps.paths.state_dir
        rows = []
        for rid, label, rel in (("home", "Interface", "home.log"), ("supervisor", "Session", "supervisor.log"),
                                ("apps", "Games and apps", "apps")):
            path = os.path.join(state, rel)
            if os.path.isfile(path):
                note = fmt_bytes(os.path.getsize(path))
            elif os.path.isdir(path):
                try:
                    note = f"{len(os.listdir(path))} files"
                except OSError:
                    note = ""
            else:
                note = "Doesn't exist yet"
            rows.append(R.info(f"session.log.{rid}", label, path, note=note))
        rows.append(R.info("session.log.hint", "View", "In Desktop Mode with a text editor",
                           hint="The logs help with troubleshooting. They can't be opened here."))
        return rows

    # --- Writing -----------------------------------------------------------------------

    def set(self, row_id: str, value):
        raise SettingsError("This setting doesn't exist.")

    def action(self, row_id: str, value=None):
        if row_id in _POWER:
            fn = self.deps.extra.get("power")
            if not callable(fn):
                raise SettingsError("That's not available right now.")
            R.call_or_raise(fn, _POWER[row_id])     # the core reports "an operation is already running" etc. as a sentence
            return None
        if row_id == "session.reset":
            return self._reset()
        if row_id in _SCREENS:
            return copy.deepcopy(_SCREENS[row_id])
        raise SettingsError("This action doesn't exist.")

    def _reset(self) -> dict:
        cfg = self.deps.config
        fn = self.deps.extra.get("reset_settings")
        if callable(fn):
            fn()
        elif callable(getattr(cfg, "all", None)) and callable(getattr(cfg, "reset", None)):
            # Via the config object: observers learn of every change, nothing only applies after a restart.
            for key in list(cfg.all()):
                cfg.reset(key)
        else:
            path = self._settings_file()
            if os.path.islink(path):
                raise SettingsError("The settings file is a symlink and won't be touched.")
            if os.path.isfile(path):
                os.replace(path, path + ".bak")     # one backup so that nothing is gone for good
            return {"message": "Settings reset. Takes effect the next time the interface starts.",
                    "refresh": True}
        return {"message": "Settings reset.", "refresh": True}


def make_area(deps) -> SessionArea:
    return SessionArea(deps)
