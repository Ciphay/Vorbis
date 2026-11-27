"""Area "System": system software and updates, console information, clock, language, power.

Write paths:
    Operating system update    backends/osupdate.py (Bazzite's helper, encapsulated, off in test mode)
    Flatpak updates            run_write: flatpak update --system|--user -y --noninteractive (E104: in the
                               installation where the app lives; backends/flatpak.update_cmds)
    Time zone                  run_write: /usr/bin/steamos-polkit-helpers/steamos-set-timezone <zone>
                               (calls itself via pkexec --disable-internal-agent)
    Shutdown/restart/sleep     deps.extra["power"](id) with id in off | reboot | suspend
    Screensaver/sleep after idle  config ui.saver_after, power.sleep_after(_media) (idle.py)
None of this ever asks for a password. Whether the controller may wake the PC from sleep
is shown by the row system.power.wake (power/wakeup of the Bluetooth adapter including hubs, set up via a
udev rule with the user's confirmation). Setting the clock and changing the language would need a password and
are therefore omitted (05 section 10).

deps.extra: power, game_running (games and emulators only), running_kinds (kinds of all running
apps, for the text of the confirmation prompts), busy (-> sentences for the confirmation prompts); for tests os_update_helper, os_update_marker, os_update_fixup,
os_update_bazzite, os_release, ostree_lister, ostree_root, ostree_booted, hwmon_root, zoneinfo_root, tz_helper.
E104: The system image (ostree: new version waiting for the restart) is only read where /run/ostree-booted
exists (Bazzite and other Atomic systems; not on SteamOS).

For the wiring code: call area.updater.check_if_due() once after the Home start in a thread
(daily check; replaces the disabled uupd.timer), area.update_badge() for the display.

Proton versions (E102): Under Updates the row “Proton versions” opens the page system.proton
(installed versions with state, default and size, below them the available ones per family) and for each
installed version system.proton.build:<folder> (Use as default, Repair or Reload,
Remove to the trash). Everything comes from deps.extra["proton"]() (wiring_proton.ProtonJobs);
if it is missing, row and page are omitted. The default stays the single key games.proton (E22).

Vorbis OS (E116): Under Updates the row "Vorbis OS" opens the page system.launcher (version,
state, Update with confirmation, then Restart as in the power menu, What's new, Check now, switch
update.check). The service is selfupdate.SelfUpdate, late-bound via deps.extra["late"]("self_update")
(wiring_selfupdate); if it is missing, row and page are omitted.

Updates (E133, request 2026-10-27: "a separate update area, no longer under System"): The overview is the
area updates (settings/updates.py); it draws with the building blocks update_*_row(s) below. State, flows,
confirmation prompts, locks and row IDs of the actions stay here (system.os.install, system.launcher.update,
system.apps.update, system.updates.proton.install, system.updates.game:<app>): The tree routes them by their
prefix here, even if they appear on the overview. Under System only the system software remains (versions,
own check); system.apps is the list "Apps and runtimes".
"""
from __future__ import annotations

import datetime
import logging
import math
import os
import re
import time
import zoneinfo

from .. import i18n, sysadmin
from . import rows as R
from .backends import TtlCache, flatpak, fmt_bytes, osupdate, ostree, silent_helper, sysinfo, test_mode
from .rows import AREA_ORDER, Page, SettingsError

log = logging.getLogger("couch.settings.system")

# Idle (idle.py): row -> (key, choice in minutes, label, hint)
_SAVER = [(5, "5 minutes"), (10, "10 minutes"), (20, "20 minutes"), (30, "30 minutes"), (0, "Never")]
_SLEEP = [(20, "20 minutes"), (60, "1 hour"), (120, "2 hours"), (180, "3 hours"), (0, "Never")]
_SLEEP_MEDIA = [(60, "1 hour"), (120, "2 hours"), (180, "3 hours"), (300, "5 hours"), (0, "Never")]
IDLE_ROWS = {
    "system.power.saver": ("ui.saver_after", _SAVER, "Screensaver after",
                           "When the controller isn't used, on Home and in games. Any button ends it."),
    "system.power.sleep": ("power.sleep_after", _SLEEP, "Sleep after",
                           "When idle on Home and in games. You'll get a notification one minute before; downloads"
                           " and installations keep the console awake."),
    "system.power.sleep_media": ("power.sleep_after_media", _SLEEP_MEDIA, "Sleep during media",
                                 "While YouTube, Kodi or the browser is in the foreground."),
}
IDLE_DEFAULTS = {"ui.saver_after": 10, "power.sleep_after": 60, "power.sleep_after_media": 180}


def _app_titles() -> dict:
    """Flatpak ID -> tile name (rocks.shy.VacuumTube -> YouTube)."""
    try:
        from ..library.apps import APPS, CHROME
    except Exception:  # noqa: BLE001
        return {}
    # only the first four fields: library/apps.APPS grows (E105 appends more at the end)
    titles = {app[3]: app[1] for app in APPS if app[2] == "flatpak"}
    # The "Browser" tile has been the own browser since E59 (browser.app "couch"); Chrome is called by its name
    titles[CHROME] = "Google Chrome"
    return titles


def bt_wake_state(sys_root: str = "/sys", hci: str = "hci0") -> bool | None:
    """May the Bluetooth adapter wake the PC from sleep? For that power/wakeup must be enabled on the
    USB device and on every hub up to the root hub. None: no adapter."""
    dev = os.path.join(sys_root, "class", "bluetooth", hci or "hci0", "device")
    if not os.path.exists(dev):
        return None
    states = []
    path = os.path.realpath(dev)
    while path and path not in ("/", os.path.realpath(sys_root)):
        wakeup = os.path.join(path, "power", "wakeup")
        if os.path.isfile(os.path.join(path, "idVendor")) and os.path.isfile(wakeup):
            try:
                with open(wakeup) as f:
                    states.append(f.read().strip() == "enabled")
            except OSError:
                return None
        path = os.path.dirname(path)
    return all(states) if states else None

try:
    from .. import VERSION
except Exception:  # noqa: BLE001 - the version line must not take the area down
    VERSION = "unknown"

TZ_HELPER = "/usr/bin/steamos-polkit-helpers/steamos-set-timezone"
_ZONE = re.compile(r"^[A-Za-z0-9_+\-]+(/[A-Za-z0-9_+\-]+){0,2}$")
ZONES = [
    ("Europe/Berlin", "Berlin"), ("Europe/Vienna", "Vienna"), ("Europe/Zurich", "Zurich"),
    ("Europe/Paris", "Paris"), ("Europe/Amsterdam", "Amsterdam"), ("Europe/Brussels", "Brussels"),
    ("Europe/Rome", "Rome"), ("Europe/Madrid", "Madrid"), ("Europe/Warsaw", "Warsaw"),
    ("Europe/Prague", "Prague"), ("Europe/Copenhagen", "Copenhagen"), ("Europe/Stockholm", "Stockholm"),
    ("Europe/London", "London"), ("Europe/Lisbon", "Lisbon"), ("Europe/Athens", "Athens"),
    ("Europe/Helsinki", "Helsinki"), ("Europe/Kyiv", "Kyiv"), ("Europe/Istanbul", "Istanbul"),
    ("Asia/Tbilisi", "Tbilisi"), ("Asia/Dubai", "Dubai"), ("Asia/Kolkata", "Kolkata"),
    ("Asia/Shanghai", "Shanghai"), ("Asia/Tokyo", "Tokyo"), ("Australia/Sydney", "Sydney"),
    ("America/Sao_Paulo", "São Paulo"), ("America/New_York", "New York"), ("America/Chicago", "Chicago"),
    ("America/Denver", "Denver"), ("America/Los_Angeles", "Los Angeles"), ("UTC", "UTC (Weltzeit)"),
]
_DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
_MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September",
           "October", "November", "December"]
FLATPAK_TTL = 1800.0
GAME_KINDS = ("game", "emulator")       # LaunchSpec.kind values that count as a game (savegames)

# Proton versions (E102): page and subpage per installed version; data and jobs from
# deps.extra["proton"]() (wiring_proton.ProtonJobs)
PROTON_PAGE = "system.proton"
ADMIN_PAGE = "system.admin"                 # system permissions (sysadmin.py)
PROTON_BUILD = "system.proton.build:"
PROTON_PHASES = {"queued": "Waiting", "download": "Downloading", "verify": "Verifying", "extract": "Extracting",
                 "swap": "Installing", "done": "Done"}
PROTON_DOING = {"repair": "redownloading", "install": "installing"}
PROTON_BACKUP_TEXT = "The previous folder goes to ~/Games/backups/proton and stays there until you delete it."
# Updating Vorbis OS (E116, selfupdate.py)
LAUNCHER_PAGE = "system.launcher"
UPDATE_CHECK_KEY = "update.check"           # automatically check for a new version (config.DEFAULTS)
# Updates (E133): the overview is the area updates (settings/updates.py); it draws with the building blocks below
UPDATES_PAGE = "updates"
NOTES_HINT = "Changes in the installed version and earlier ones."
NOTES_HINT_NEW = "First what the update brings, then the changes in the installed version and earlier ones."
ASK_HINT = ("Starts apps and games. System software, Vorbis OS and Proton ask first: use the button in their row.")


def format_datetime(dt: datetime.datetime) -> str:
    """“Saturday, November 21, 2026, 17:30”; the German UI gets it converted by i18n (dates_de)."""
    return f"{_DAYS[dt.weekday()]}, {_MONTHS[dt.month - 1]} {dt.day}, {dt.year}, {dt:%H:%M}"


def utc_offset(zone: str, now: datetime.datetime | None = None) -> str:
    """"UTC+2" for the choice; empty if the zone is unknown here."""
    try:
        tz = zoneinfo.ZoneInfo(zone)
    except Exception:  # noqa: BLE001 - unknown or broken zone
        return ""
    off = (now or datetime.datetime.now(datetime.timezone.utc)).astimezone(tz).utcoffset()
    if off is None:
        return ""
    minutes = int(off.total_seconds() // 60)
    sign = "+" if minutes >= 0 else "−"
    h, m = divmod(abs(minutes), 60)
    return f"UTC{sign}{h}" + (f":{m:02d}" if m else "")


def ram_label(total: int | None) -> str:
    if not total:
        return "Unknown"
    gib = total / 2 ** 30
    # MemTotal is somewhat below the installed amount (reservations): round up to DIMM sizes.
    shown = math.ceil(gib / 4) * 4 if gib >= 8 else math.ceil(gib)
    return f"{shown} GB"


class SystemArea:
    id = "system"
    label = "System"
    icon = "system"
    order = AREA_ORDER["system"]

    def __init__(self, deps):
        self.deps = deps
        x = deps.extra
        helper = x.get("os_update_helper")
        self.updater = osupdate.OsUpdater(
            helper=helper,
            marker=x.get("os_update_marker", osupdate.MARKER),
            fixup=x.get("os_update_fixup", None if helper else osupdate.FIXUP),
            bazzite=x.get("os_update_bazzite"),   # E104: default osupdate.on_bazzite (sysdetect)
            online=self._online, game_running=self._game_running,
            on_change=lambda: self._changed("system.software"),
            state_file=os.path.join(deps.paths.state_dir, "os-update.json"),
            # In test mode never the real helper (pkexec); a plugged-in dummy script yes.
            enabled=bool(helper) or not test_mode())
        self._static: dict = {}                 # versions do not change within a session
        self._cache = TtlCache(5.0)
        self._flatpak: dict = {"at": None, "updates": [], "error": "", "phase": "unknown"}
        self.sudo_runner = x.get("sudo_runner")  # system permissions: tests plug in a dummy
        # In test mode never read the real /etc (the state of the system permissions would otherwise depend on the machine)
        self.admin_root = x.get("admin_root") or (
            os.path.join(os.environ.get("COUCH_TEST_ROOT") or "/nonexistent", "admin") if test_mode() else "/")

    # --- Helpers --------------------------------------------------------------------------

    def _changed(self, *pages: str) -> None:
        """Have pages with update state redrawn, plus always the overview of the Updates area (E133): the
        page only reloads on its own ID."""
        for page in pages + (UPDATES_PAGE,):
            self.deps.changed(page)

    def _game_running(self) -> bool:
        fn = self.deps.extra.get("game_running")
        try:
            return bool(fn()) if callable(fn) else False
        except Exception:  # noqa: BLE001
            log.exception("game_running() raised")
            return True            # when in doubt do nothing that could disturb a game

    def _online(self) -> bool:
        rc, out, _ = self.deps.run_read(["nmcli", "-t", "networking", "connectivity"], timeout=5)
        word = out.strip()
        return not (rc == 0 and word in ("none", "limited", "portal"))

    def _power(self, power_id: str):
        fn = self.deps.extra.get("power")
        if not callable(fn):
            raise SettingsError("That's not available right now.")
        fn(power_id)
        return None

    def _os(self) -> dict:
        if "os" not in self._static:
            rel = ostree.read_os_release(self.deps.extra.get("os_release", "/etc/os-release"))
            name = rel.get("NAME") or rel.get("PRETTY_NAME") or "Linux"
            version = rel.get("OSTREE_VERSION") or rel.get("VERSION") or rel.get("VERSION_ID") or ""
            self._static["os"] = {"name": name, "version": version, "label": f"{name} {version}".strip()}
        return self._static["os"]

    def _versions(self) -> dict:
        """Kernel, Mesa, Gamescope, graphics card: read once (together about 100 ms)."""
        if "versions" not in self._static:
            vk = sysinfo.read_vulkan(self.deps.run_read)
            self._static["versions"] = {
                "kernel": os.uname().release, "mesa": vk["mesa"], "gpu": vk["gpu"],
                "gamescope": sysinfo.read_gamescope_version(self.deps.run_read)}
        return self._static["versions"]

    def _ostree(self) -> dict:
        x = self.deps.extra
        if "ostree_lister" not in x and not ostree.booted(x.get("ostree_booted", ostree.BOOTED)):
            return ostree.no_ostree()             # E104: no Atomic system (SteamOS etc.): do not query libostree
        return self._cache.get("ostree", lambda: ostree.update_state(
            x.get("ostree_lister", ostree.list_deployments), x.get("ostree_root", "/ostree/deploy")))

    def _reboot_needed(self) -> tuple[bool, str]:
        st = self.updater.status()
        tree = self._ostree()
        if st["phase"] == "installed" or tree["reboot_pending"]:
            nxt = tree["next_version"]
            return True, (f"Version {nxt} is waiting for a restart." if nxt and tree["reboot_pending"] else
                          "The update takes effect on the next start.")
        return False, ""

    def update_badge(self) -> dict:
        """For displays outside the settings: {"state": "none"|"available"|"reboot", "text"}."""
        reboot, _ = self._reboot_needed()
        if reboot:
            return {"state": "reboot", "text": "Restart required"}
        if self.updater.status()["phase"] == "available":
            return {"state": "available", "text": "Update available"}
        return {"state": "none", "text": ""}

    def busy_text(self) -> str | None:
        """For the confirmation prompts before shutdown and logout: one sentence while an update is running
        that should not be interrupted; otherwise None. Fast (reads nothing)."""
        st = self.updater.status()
        if st["phase"] == "installing":
            done = " (%d %%)" % st["progress"] if st["progress"] is not None else ""
            return "A system update is being installed%s." % done
        if self._flatpak.get("phase") == "updating":
            return "Apps are being updated."
        return None

    # --- Pages --------------------------------------------------------------------------

    def pages(self) -> list[str]:
        out = ["system", "system.software", "system.apps", "system.info", "system.datetime", "system.power",
               ADMIN_PAGE]
        out += [LAUNCHER_PAGE] if self._launcher() is not None else []
        return out + ([PROTON_PAGE] if self._proton() is not None else [])

    def page(self, page_id: str) -> Page:
        if page_id == PROTON_PAGE or page_id.startswith(PROTON_BUILD):
            return self._proton_page(page_id)
        if page_id == LAUNCHER_PAGE:
            if self._launcher() is None:
                raise KeyError(page_id)
            return Page(LAUNCHER_PAGE, "Vorbis OS", self._launcher_rows())
        builders = {"system": ("System", self._main_rows),
                    "system.software": ("System software", self._software_rows),
                    "system.apps": ("Apps and runtimes", self._apps_rows),
                    "system.info": ("Console information", self._info_rows),
                    "system.datetime": ("Date and time", self._datetime_rows),
                    "system.power": ("Power", self._power_rows),
                    ADMIN_PAGE: ("System permissions", self._admin_rows)}
        if page_id not in builders:
            raise KeyError(page_id)
        title, fn = builders[page_id]
        return Page(page_id, title, fn())

    def _main_rows(self) -> list:
        badge = self.update_badge()
        return [
            R.link("system.software-page", "System software", "system.software",
                   note=badge["text"] or self._os()["label"]),
            R.link("system.info-page", "Console information", "system.info"),
            R.link("system.datetime-page", "Date and time", "system.datetime"),
            # English (2026-10-25): takes effect immediately, the pages reload (main._language_changed)
            R.select("system.language", "System language", i18n.language(self.deps.config),
                     [{"value": code, "label": i18n.NAMES[code]} for code in i18n.LANGS]),
            R.link("system.power-page", "Power", "system.power"),
            R.link("system.admin-page", "System permissions", ADMIN_PAGE, note=self._admin_note(),
                   hint="Set up system settings that need your password (sudo) with the controller."),
        ]

    # --- System permissions (2026-10-24: all sudo steps in the launcher, with the controller) -----------

    def _admin_states(self) -> dict:
        out = {}
        for aid, act in sysadmin.ACTIONS.items():
            try:
                out[aid] = sysadmin.status(act, self.admin_root)
            except (OSError, ValueError):
                out[aid] = "unknown"
        return out

    def _admin_note(self) -> str:
        states = self._admin_states()
        # withdrawn ones only count while still set up (then: remove)
        open_ = sum(1 for aid, s in states.items() if (s != "off") == sysadmin.ACTIONS[aid].retired)
        return f"{open_} open" if open_ else "All set up"

    def _admin_rows(self) -> list:
        texts = {"on": "Set up", "off": "Not set up", "changed": "Outdated",
                 "unknown": "Unknown"}
        rows = []
        for aid, state in self._admin_states().items():
            act = sysadmin.ACTIONS[aid]
            if act.retired and state != "on":
                continue                        # no longer set up: nothing to do
            text = "No longer needed" if act.retired else texts.get(state, state)
            rows.append(R.info(f"system.admin.state:{aid}", act.title, text, hint=act.purpose))
            if state == "unknown":
                continue
            what = "remove" if state == "on" else "install"
            label = "Remove" if what == "remove" else ("Set up again" if state == "changed" else "Set up now")
            rows.append(R.text(f"system.admin.{what}:{aid}", label, "", secret=True, learn=False,
                               hint="With your system password (sudo). It's only passed to sudo and never stored."))
        return rows

    def _admin_set(self, row_id: str, value) -> dict:
        head, _, aid = row_id.partition(":")
        act = sysadmin.ACTIONS.get(aid)
        if act is None:
            raise SettingsError("This system permission doesn't exist.")
        mode = "install" if head == "system.admin.install" else "remove"
        ok, text = sysadmin.run(act, mode, str(value or ""), runner=self.sudo_runner)
        if not ok:
            raise SettingsError(text)
        self.deps.changed("system")
        return {"message": text, "refresh": True}

    def _software_rows(self) -> list:
        st = self.updater.status()
        v = self._versions()
        reboot, reboot_text = self._reboot_needed()
        status = "Restart required" if reboot else st["text"]
        hint = reboot_text if reboot else st["message"]
        if not hint and st["checked_at"] and st["phase"] in ("current", "available"):
            hint = "Last checked: " + format_datetime(datetime.datetime.fromtimestamp(st["checked_at"]))
        supported = self.updater.supported()
        if not supported and not reboot:
            status, hint = "Not supported", ""
        rows = [
            R.info("system.os", "System software", self._os()["label"]),
            R.info("system.os.status", "System software update", status, hint=hint),
        ]
        if reboot:
            rows.append(self._os_reboot_row("Restart now"))
        else:
            rows.append(R.action("system.os.check", "Check for updates", enabled=supported and not st["busy"]))
            why = self.updater.can_install()
            rows.append(self._os_install_row(
                "Install update", why,
                note="Game running" if why and self._game_running() and st["phase"] == "available" else ""))
        # E133: "Updates" is an area of its own in the settings (settings/updates.py); here only the software remains
        rows += [
            R.info("system.kernel", "Kernel", v["kernel"]),
            R.info("system.mesa", "Graphics driver (Mesa)", v["mesa"] or "Unknown"),
            R.info("system.gamescope", "Gamescope", v["gamescope"] or "Unknown"),
            R.info("system.couch", "Vorbis OS", VERSION),
        ]
        return rows

    def _os_reboot_row(self, label: str, **kw) -> R.Row:
        """"Restart" after an installed system update; the same confirmation on the page and under Updates."""
        return R.confirm_action(
            "system.os.reboot", label, title="Restart console?",
            text="The update takes effect on restart." + self._game_warning(), ok="Restart",
            enabled=callable(self.deps.extra.get("power")), **kw)

    def _os_install_row(self, label: str, why: str, **kw) -> R.Row:
        """"Install update" (why: reason it is not possible right now, otherwise "")."""
        return R.confirm_action(
            "system.os.install", label, title="Update system software?",
            text="The update is downloading in the background. A restart is needed afterwards. Don't turn off the "
                 "console in the meantime.",
            ok="Install", enabled=not why, **kw)

    def _running_kinds(self) -> list[str]:
        """Kinds of the running apps (game, emulator, media …). Without a callback game_running counts."""
        fn = self.deps.extra.get("running_kinds")
        if not callable(fn):
            return ["game"] if self._game_running() else []
        try:
            return [str(k) for k in (fn() or [])]
        except Exception:  # noqa: BLE001
            log.exception("running_kinds() raised")
            return ["game"]            # when in doubt warn about savegames

    def _game_warning(self) -> str:
        # Only talk about the "running game" if one is running; open apps alone are only
        # closed (finding 2026-10-14). Which ones they are is named by the core's sentences ("Noch offen").
        kinds = self._running_kinds()
        games = any(k in GAME_KINDS for k in kinds)
        others = any(k not in GAME_KINDS for k in kinds)
        if games and others:
            text = " Running games and apps will be closed; unsaved progress will be lost."
        elif games:
            text = " The running game will be closed; unsaved progress will be lost."
        elif others:
            text = " Running apps will be closed."
        else:
            text = ""
        # What else is running (installations, copies) is named by the core as ready-made sentences (E31)
        fn = self.deps.extra.get("busy")
        if callable(fn):
            try:
                lines = [str(t).strip() for t in (fn() or []) if str(t).strip()]
            except Exception:  # noqa: BLE001
                log.exception("busy() raised")
                lines = []
            if lines:
                text += " " + " ".join(lines)
        return text

    def _flatpak_fresh(self) -> dict:
        """State of the Flatpak updates; older than FLATPAK_TTL: re-read in the background (the page shows “Searching…”)."""
        fp = self._flatpak
        now = time.monotonic()
        if fp["phase"] not in ("loading", "updating") and (fp["at"] is None or now - fp["at"] > FLATPAK_TTL):
            self._flatpak_load()
        return self._flatpak

    @staticmethod
    def _apps_status(fp: dict) -> str:
        n = len(fp["updates"])
        if fp["phase"] == "loading":
            return "Searching…"
        if fp["phase"] == "updating":
            return "Updating …"
        if fp["error"]:
            return "Search failed"
        return "All up to date" if n == 0 else (f"{n} updates available" if n != 1 else "1 update available")

    def _apps_rows(self) -> list:
        """Page "Apps and runtimes" (until E132 the page "Updates"; system software, Vorbis OS, Proton and games
        have been in the Updates area's overview since E133)."""
        fp = self._flatpak_fresh()
        n = len(fp["updates"])
        busy = fp["phase"] in ("loading", "updating")
        rows = [
            R.info("system.apps.status", "Apps and runtimes", self._apps_status(fp), hint=fp["error"]),
            R.action("system.apps.update", "Update apps", enabled=n > 0 and not busy,
                     hint="Updates all Flatpak apps. Close running apps first."),
            R.action("system.apps.check", "Check for updates", enabled=not busy,
                     hint="Checks for updates for apps, Proton and games. This also happens automatically every 12 hours."),
        ]
        titles = _app_titles()
        for u in fp["updates"][:40]:
            rows.append(R.info(f"system.apps.item:{u['id']}/{u['branch']}", titles.get(u["id"], u["name"]),
                               u["version"] or u["branch"], note="Runtime" if u["runtime"] else ""))
        return rows

    def _watch(self):
        fn = self.deps.extra.get("updates")
        try:
            return fn() if callable(fn) else None
        except Exception:  # noqa: BLE001
            return None

    # --- Updating Vorbis OS (E116) ---------------------------------------------------

    def _launcher(self):
        """The service selfupdate.SelfUpdate (wiring_selfupdate) or None: then row and page are omitted."""
        svc = R.late_part(self.deps.extra, "self_update", log)
        return svc if callable(getattr(svc, "status", None)) else None

    def _launcher_status(self) -> dict | None:
        svc = self._launcher()
        if svc is None:
            return None
        try:
            return svc.status()
        except Exception:  # noqa: BLE001  (a broken state file must not cost us the page)
            log.exception("Self-update: state")
            return None

    @staticmethod
    def _launcher_text(s: dict) -> tuple[str, str]:
        """(state on the page, short state in the row under Updates)."""
        phase = s["phase"]
        if phase == "downloading":
            return "Downloading … %d %%" % s["percent"], "Downloading %d %%" % s["percent"]
        if phase == "installing":
            return "Installing …", "Installing …"
        if phase == "installed":
            return "%s installed, restart to use it" % s["pending"], "Restart"
        if phase == "failed":
            return "Update failed", "Failed"
        if phase == "available":
            text = "%s available" % s["available"]
            return text, text
        if phase == "current":
            return "Up to date", "Up to date"
        text = "Unknown" if s["error"] else "Not checked yet"
        return text, text

    def _launcher_update_row(self, s: dict, label: str, **kw) -> R.Row:
        """"Update" with confirmation; the same on the Vorbis OS page and under Updates."""
        version = s["available"]
        return R.confirm_action(
            "system.launcher.update", label, title="Install Vorbis OS %s?" % version,
            text="Downloads version %s (%s) from GitHub, verifies the checksum and installs it next to the running"
                 " one. Nothing that is running gets replaced: the new version takes effect after the Vorbis OS "
                 "restarts."
                 % (version, fmt_bytes(s["size"])),
            ok="Update", enabled=s["phase"] in ("available", "failed"), **kw)

    def _launcher_restart_row(self, s: dict, label: str, **kw) -> R.Row:
        """"Restart" after installing, as in the power menu."""
        return R.confirm_action(
            "system.launcher.restart", label, title="Restart Vorbis OS?",
            text=("The interface closes and restarts with version %s; the PC stays on."
                  % s["pending"]) + self._game_warning(),
            ok="Restart", enabled=callable(self.deps.extra.get("power")), **kw)

    def _launcher_rows(self) -> list:
        s = self._launcher_status()
        if s is None:
            return [R.info("system.launcher.gone", "That's not available right now.", enabled=False)]
        package = s["kind"] == "package"
        state, _short = self._launcher_text(s)
        phase = s["phase"]
        if phase == "failed":
            hint = s["job_error"]
        elif not package and s["available"]:
            hint = s["why"]
        elif s["error"] and phase in ("unknown", "current"):
            hint = s["error"]
        elif isinstance(s["checked_at"], (int, float)) and phase in ("current", "available"):
            hint = "Last checked: " + format_datetime(datetime.datetime.fromtimestamp(s["checked_at"]))
        else:
            hint = ""
        rows = [R.info("system.launcher.version", "Installed version", s["own"],
                       note="" if package else "Not from the package"),
                R.info("system.launcher.status", "Status", state, hint=hint)]
        version = s["available"]
        if phase == "downloading":
            rows.append(R.action("system.launcher.cancel", "Cancel",
                                 hint="What has been downloaded so far is discarded; trying again downloads the package from the start."))
        elif phase == "installed":
            power = callable(self.deps.extra.get("power"))
            rows.append(self._launcher_restart_row(s, "Restart", note="" if power else "Not available"))
        elif version and package and phase != "installing":
            rows.append(self._launcher_update_row(s, "Update",
                                                  hint="The current version is kept as a fallback."))
        elif version and not package:
            rows.append(R.info("system.launcher.dev", "Update", "Not possible", hint=s["why"]))
        # E133: changelog; with a found update, its changes first
        rows.append(R.action("system.launcher.notes", "What's new", value=version or s["own"],
                             hint=NOTES_HINT_NEW if version else NOTES_HINT))
        busy = phase in ("downloading", "installing")
        rows.append(R.action("system.launcher.check", "Check for updates now", enabled=not busy and not s["checking"],
                             note="Searching…" if s["checking"] else "",
                             hint="Asks GitHub right away for a new version of the Vorbis OS."))
        rows.append(R.toggle("system.launcher.auto", "Check for updates automatically",
                             bool(self.deps.config.get(UPDATE_CHECK_KEY, True)), default=True,
                             hint="Once a day the Vorbis OS asks GitHub for a new version and tells you with a "
                                  "notification. Nothing is installed unless you confirm it here."))
        return rows

    def _launcher_action(self, row_id: str):
        svc = self._launcher()
        if svc is None:
            raise SettingsError("That's not available right now.")
        if row_id == "system.launcher.restart":
            return self._launcher_restart()
        if row_id == "system.launcher.notes":
            return self.launcher_notes()
        from ..selfupdate import UpdateError
        try:
            if row_id == "system.launcher.check":
                s = svc.check(force=True, quiet=True)       # the page shows it itself, no notification for it
                if s["available"]:
                    message = "Vorbis OS %s is available." % s["available"]
                elif s["error"]:
                    message = s["error"]
                else:
                    message = "The Vorbis OS is up to date."
            elif row_id == "system.launcher.update":
                message = svc.start_update()
            elif row_id == "system.launcher.cancel":
                message = svc.cancel()
            else:
                raise SettingsError("This action doesn't exist.")
        except UpdateError as e:
            raise SettingsError(e.message) from None
        self._changed("system.apps")
        return {"message": message, "refresh": True}

    def _launcher_restart(self):
        """Like "Restart Vorbis OS" in the power menu (power.do restart-session): the session starts anew
        and takes the version that current now points to."""
        fn = self.deps.extra.get("power")
        if not callable(fn):
            raise SettingsError("That's not available right now.")
        R.call_or_raise(fn, "restart-session")
        return None

    def _proton_update_rows(self) -> list:
        watch = self._watch()
        if watch is None:
            return []
        found = watch.found or {}
        rel = found.get("proton")
        job = watch.proton_job
        installed = ""
        for d in self.deps.extra.get("compat_tools_dirs") or []:
            try:
                names = sorted(n for n in os.listdir(d) if n.startswith("proton-cachyos-"))
            except OSError:
                names = []
            installed = names[-1] if names else installed
        short = lambda n: n.replace("proton-cachyos-", "").replace("-x86_64_v3", "").replace("-x86_64", "")  # noqa: E731
        if job["phase"] == "loading":
            value = "Loading … %d %%" % job["percent"]
        elif rel:
            value = "New: " + short(rel["name"])
        else:
            value = "Up to date" if found else "Not checked yet"
        rows = [R.info("system.updates.proton", "Proton-CachyOS", value,
                       note=short(installed) if installed else "", hint=job["error"] or
                       "Runs your Windows games. The new version is installed next to the current one; with "
                       "“Default Proton: Automatic”, games use the new one from their next start.")]
        if rel:
            rows.append(R.confirm_action(
                "system.updates.proton.install", "Update Proton-CachyOS", title="Update Proton-CachyOS?",
                text="Downloads %s (%d MB) and installs the version next to the current one." % (short(rel["name"]), rel.get("size", 0) // 1048576),
                ok="Update", enabled=job["phase"] != "loading"))
        return rows

    # --- Proton versions (E102) -----------------------------------------------------------

    def _proton(self):
        """The Proton queue (wiring_proton.ProtonJobs) or None: then the page is omitted."""
        fn = self.deps.extra.get("proton")
        try:
            return fn() if callable(fn) else None
        except Exception:  # noqa: BLE001
            log.exception("proton() raised")
            return None

    def _proton_link(self) -> list:
        jobs = self._proton()
        if jobs is None:
            return []
        try:
            s = jobs.summary()
        except Exception:  # noqa: BLE001
            log.exception("Proton overview")
            s = {}
        job = s.get("job")
        if job:
            note = "%s %d %%" % (PROTON_PHASES.get(job.get("phase"), "Downloading"), int(job.get("percent") or 0))
        elif s.get("damaged"):
            note = "%d damaged" % s["damaged"]
        else:
            note = "%d installed" % s["installed"] if s.get("installed") else ""
        return [R.link("system.updates.proton-versions", "Proton versions", PROTON_PAGE, note=note,
                       hint="Download more Proton versions (Proton-CachyOS, GE-Proton, UMU-Proton), and check, "
                            "repair and remove installed ones.")]

    def _proton_default(self, compat: str) -> tuple[str, str]:
        """(fixed chosen build or "", which "Automatisch" means): the single key games.proton (E22)."""
        from .games import list_proton_builds, resolve_proton
        dirs = self.deps.extra.get("compat_tools_dirs") or ([compat] if compat else [])
        builds = list_proton_builds(dirs)
        wanted = str(self.deps.config.get("games.proton", "") or "").strip()
        auto = resolve_proton("", builds)
        return (wanted if any(b["id"] == wanted for b in builds) else ""), (auto["id"] if auto else "")

    def _proton_page(self, page_id: str) -> Page:
        from .. import proton_repair as pr
        jobs = self._proton()
        if jobs is None:
            raise KeyError(page_id)
        ov = jobs.overview()
        wanted, auto = self._proton_default(ov["compat"])
        if page_id == PROTON_PAGE:
            return Page(PROTON_PAGE, "Proton versions", self._proton_main(ov, wanted, auto))
        name = page_id[len(PROTON_BUILD):]
        entry = next((e for e in ov["installed"] if e["name"] == name), None)
        if entry is None:
            return Page(page_id, pr.label(name), [R.info(page_id + ".gone", "This version isn't installed (anymore).",
                                                         enabled=False)])
        return Page(page_id, entry["label"], self._proton_build(jobs, ov, entry, wanted, auto))

    def _proton_main(self, ov: dict, wanted: str, auto: str) -> list:
        from .. import proton_repair as pr
        rows = []
        job = ov["job"]
        if job:
            rows.append(R.info("system.proton.job", "%s %s" % (job["label"], PROTON_DOING.get(job["action"], "")),
                               "%d %%" % job["percent"], note=PROTON_PHASES.get(job["phase"], ""),
                               hint="You can also see the progress in Downloads in the Control Center."))
            rows.append(R.action("system.proton.cancel", "Cancel",
                                 hint="Trying again resumes the download where it stopped."))
        for q in ov["queue"]:
            rows.append(R.info("system.proton.queued:" + q["name"], "%s %s" % (q["label"], PROTON_DOING.get(q["action"], "")),
                               "Waiting",
                               hint="Runs as soon as the current Proton job is done."))
        if wanted:
            value = pr.label(wanted)
            hint = ("Set manually; applies to all games without their own choice. You can change it on any version"
                    " below or under Games › Default Proton.")
        else:
            value = "Automatic" + (" · " + pr.label(auto) if auto else "")
            # games.list_proton_builds: FSR 4 first, within that Proton-CachyOS before the other families (E102)
            hint = ("Automatic uses the newest version with FSR 4, preferring Proton-CachyOS; a newly installed "
                    "one applies from the next game launch. You can choose one permanently at each version below.")
        rows.append(R.info("system.proton.default", "Default Proton", value, hint=hint))
        if wanted:
            rows.append(R.action("system.proton.auto", "Choose automatically",
                                 hint="Then every game without its own choice uses the newest version with FSR 4, "
                                      "preferring Proton-CachyOS."))
        inst = ov["installed"]
        damaged = sum(1 for e in inst if not e["ok"])
        rows.append(R.info("system.proton.installed", "Installed",
                           ("%d versions" % len(inst) if len(inst) != 1 else "1 version") if inst else "None",
                           note="%d damaged" % damaged if damaged else "",
                           hint="In ~/.local/share/Steam/compatibilitytools.d; Steam sees them too."))
        for e in inst:
            notes = []
            if e["name"] == (wanted or auto):
                notes.append("Default")
            if e["name"] in ov["jobs"]:
                notes.append("Reloading")
            elif not e["ok"]:
                notes.append("Damaged")
            if e.get("size_bytes") is not None:
                notes.append(fmt_bytes(e["size_bytes"]))
            rows.append(R.link("system.proton.open:" + e["name"], e["label"], PROTON_BUILD + e["name"],
                               note=" · ".join(notes), hint=e["reason"] if not e["ok"] else ""))
        return rows + self._proton_available(ov)

    def _proton_available(self, ov: dict) -> list:
        from .. import proton_repair as pr
        cat = ov["catalog"]
        items = cat.get("items") or []
        when = datetime.datetime.fromtimestamp(cat["checked_at"]).strftime("%d.%m.%Y %H:%M") \
            if cat.get("checked_at") else ""
        if cat.get("loading") and not items:
            value, hint = "Searching …", ""
        elif cat.get("error") and items:
            value = "Last known state"
            hint = "No connection to GitHub; this is the status from %s. %s" % (when or "last time", cat["error"])
        elif cat.get("error"):
            value, hint = "Unreachable", cat["error"]
        else:
            value = "As of: " + when if when else ""
            hint = "From GitHub, the newest versions of each family with checksums. Only what's listed here gets downloaded."
        rows = [R.info("system.proton.available", "Available", value, hint=hint),
                R.action("system.proton.refresh", "Search again", enabled=not cat.get("loading"),
                         note="Searching…" if cat.get("loading") else "",
                         hint="Asks GitHub again right away instead of using the cache (6 hours).")]
        for fam in pr.CATALOG:
            if not fam["listed"] and not ov["show_em"]:
                continue
            mine = [i for i in items if i.get("family") == fam["family"]]
            if not mine:
                continue
            rows.append(R.info("system.proton.family:" + fam["family"], fam["label"],
                               "Recommended" if fam.get("default") else "", hint=pr.family_text(fam)))
            for it in mine:
                rows.append(self._proton_item(it, ov))
        em = next(c for c in pr.CATALOG if c["family"] == "proton-em")
        rows.append(R.action("system.proton.em", "Hide Proton-EM" if ov["show_em"] else "Show Proton-EM",
                             hint=pr.family_text(em)))
        return rows

    def _proton_item(self, it: dict, ov: dict):
        name, label = str(it.get("name") or ""), str(it.get("label") or it.get("name") or "")
        size = fmt_bytes(it["size"]) if it.get("size") else ""
        date = ""
        m = re.match(r"^(\d{4})-(\d{2})-(\d{2})$", str(it.get("date") or ""))
        if m:
            date = "%s.%s.%s" % (m.group(3), m.group(2), m.group(1))
        hint = str(it.get("notes") or "")
        rid = "system.proton.get:" + name
        job = ov["jobs"].get(name)
        if job:
            value = "Waiting" if not job["running"] else "%s %d %%" % (PROTON_PHASES.get(job["phase"], "Downloading"), job["percent"])
            return R.info(rid, label, value, hint=hint)
        if it.get("installed"):
            return R.info(rid, label, "Installed", note=date, hint=hint)
        return R.confirm_action(
            rid, label, title="%s installieren?" % label,
            text="Downloads %s from GitHub, verifies the checksum and installs the version next to the existing "
                 "ones. Then you can choose it as the default or per game." % (size or "the version"),
            ok="Install", note=" · ".join(x for x in (date, size) if x), hint=hint)

    def _proton_build(self, jobs, ov: dict, e: dict, wanted: str, auto: str) -> list:
        from .. import proton_repair as pr
        name, label = e["name"], e["label"]
        job = ov["jobs"].get(name)
        if job:
            state = "Waiting to reload" if not job["running"] else \
                "Reloading … %d %%" % job["percent"]
        else:
            state = "Intact" if e["ok"] else "Damaged"
        fam = next((c for c in pr.CATALOG if c["family"] == e.get("family")), None)
        size = fmt_bytes(e["size_bytes"]) if e.get("size_bytes") is not None else "Calculating …"
        path = os.path.join(ov["compat"], name)
        rows = [R.info(PROTON_BUILD.replace(":", ".state:") + name, "Status", state, hint=e.get("reason") or ""),
                R.info(PROTON_BUILD.replace(":", ".family:") + name, "Family", fam["label"] if fam else "Unknown",
                       hint=pr.family_text(fam) if fam else (e.get("display_name") or "")),
                R.info(PROTON_BUILD.replace(":", ".size:") + name, "Size", size),
                R.info(PROTON_BUILD.replace(":", ".folder:") + name, "Folder", name, hint=path)]
        is_default = wanted == name
        rows.append(R.action(
            "system.proton.build.use:" + name, "Set as default", enabled=e["ok"] and not is_default and not job,
            note="Default" if is_default else ("Chosen automatically" if not wanted and auto == name else ""),
            hint="Applies to all games without their own choice (Games › Default Proton)." if e["ok"] else
                 "Damaged: repair it first."))
        can_fix = bool(e.get("source")) and not job
        why_fix = "" if e.get("source") else "No source is known for this version; it can only be removed."
        if not e["ok"]:
            rows.append(R.action(
                "system.proton.build.repair:" + name, "Repair", enabled=can_fix, note="Not possible" if why_fix else "",
                hint=why_fix or "Downloads the version again from GitHub and swaps the folder as soon as no game "
                                "is using it. " + PROTON_BACKUP_TEXT))
        else:
            rows.append(R.confirm_action(
                "system.proton.build.reload:" + name, "Reload", title="Reload %s?" % label,
                text="Downloads the version again from GitHub (a few hundred MB) and swaps the folder as soon as "
                     "no game is using it. " + PROTON_BACKUP_TEXT, ok="Reload", enabled=can_fix,
                note="Not possible" if why_fix else "",
                hint=why_fix or "Only needed if a game shows errors with this version but the check finds nothing."))
        try:
            why = jobs.can_remove(name)
        except Exception:  # noqa: BLE001
            log.exception("Proton removal check")
            why = "That can't be checked right now."
        rows.append(R.confirm_action(
            "system.proton.build.remove:" + name, "Remove", title="Remove %s?" % label,
            text="The version goes to the Trash. You can restore or permanently delete it in the File Explorer "
                 "under Trash.", ok="Remove", enabled=not why,
            note="Not possible" if why else "", hint=why or "Games without their own choice then use the default."))
        return rows

    def _proton_action(self, row_id: str, value=None):
        jobs = self._proton()
        if jobs is None:
            raise SettingsError("That's not available right now.")
        head, _sep, name = row_id.partition(":")
        page = None
        if row_id == "system.proton.cancel":
            out = jobs.cancel()
        elif row_id == "system.proton.refresh":
            out = jobs.refresh()
        elif row_id == "system.proton.em":
            jobs.set_show_em(not jobs.show_em)
            out = {"ok": True}
        elif row_id == "system.proton.auto":
            out = jobs.set_default("")
        elif head == "system.proton.get" and name:
            out = jobs.install(name)
        elif head == "system.proton.build.use" and name:
            out = jobs.set_default(name)
        elif head in ("system.proton.build.repair", "system.proton.build.reload") and name:
            out = jobs.repair(name)
        elif head == "system.proton.build.remove" and name:
            out = jobs.remove(name)
            page = PROTON_PAGE              # back to the list: this subpage no longer exists afterwards
        else:
            raise SettingsError("This action doesn't exist.")
        out = out if isinstance(out, dict) else {}
        if not out.get("ok"):
            raise SettingsError(str(out.get("message") or "That didn't work."))
        result = {"page": page} if page else {"refresh": True}
        if out.get("message"):
            result["message"] = str(out["message"])
        return result

    def _game_update_rows(self) -> list:
        watch = self._watch()
        if watch is None:
            return []
        found = watch.found or {}
        games = found.get("games") or []
        busy = {j.get("app") for j in (self._call_extra("epic_jobs") or []) if j.get("kind") == "update"}
        rows = [R.info("system.updates.games", "Games",
                       ("%d updates" % len(games) if len(games) != 1 else "1 update") if games else
                       ("All up to date" if found else "Not checked yet"),
                       # itch.io (E100): only a hint on the game page (updateHint), no search here
                       hint="Epic games from the Store. Steam updates its games itself; there's no update check "
                            "for GOG games yet. For itch.io games, the game's Store page shows a newer file.")]
        for g in games:
            rows.append(R.action("system.updates.game:" + g["app"], g["title"], enabled=g["app"] not in busy,
                                 note="Updating …" if g["app"] in busy else "Update",
                                 hint="Installed: %s · New: %s" % (g["installed"][:24], g["latest"][:24])))
        return rows

    # --- Building blocks for the Updates area (E133, settings/updates.py) -------------------------
    # One row per area: if something is pending it is the button (same ID, confirmation and lock as before on
    # the subpage), otherwise it shows the state and leads to the details.

    def update_os_row(self) -> R.Row:
        st = self.updater.status()
        reboot, reboot_text = self._reboot_needed()
        os_label = self._os()["label"]
        if reboot:
            return self._os_reboot_row("System software", value="Restart", note=reboot_text,
                                       hint="Restarts the console; then the update takes effect.")
        supported = self.updater.supported()
        if supported and st["phase"] == "available":
            why = self.updater.can_install()
            return self._os_install_row("System software", why, value="Install",
                                        note="Update available · %s" % os_label,
                                        hint=why or "Downloads the update in the background; a restart is needed afterwards.")
        status = st["text"] if supported else "Not supported"
        hint = st["message"] if supported else ""
        if not hint and st["checked_at"] and st["phase"] == "current":
            hint = "Last checked: " + format_datetime(datetime.datetime.fromtimestamp(st["checked_at"]))
        return R.link("system.updates.os", "System software", "system.software", value=status, note=os_label, hint=hint)

    def launcher_status(self) -> dict | None:
        """State of the self-update (selfupdate.SelfUpdate.status) or None if the service is missing."""
        return self._launcher_status()

    def update_launcher_row(self) -> R.Row | None:
        s = self._launcher_status()
        if s is None:
            return None
        phase, package = s["phase"], s["kind"] == "package"
        if phase == "installed":
            power = callable(self.deps.extra.get("power"))
            return self._launcher_restart_row(
                s, "Vorbis OS", value="Restart", note="%s installed" % s["pending"],
                hint="Restarts the interface with the new version; the computer stays on." if power else "Not available")
        if s["available"] and package and phase in ("available", "failed"):
            failed = phase == "failed"
            return self._launcher_update_row(
                s, "Vorbis OS", value="Update",
                note="Update failed" if failed else "%s available · installed: %s" % (s["available"], s["own"]),
                hint=s["job_error"] if failed and s["job_error"] else "The current version is kept as a fallback.")
        _state, short = self._launcher_text(s)
        if s["available"] and not package:
            hint = s["why"]
        elif s["error"] and phase in ("unknown", "current"):
            hint = s["error"]
        else:
            hint = "New versions of the Vorbis OS from GitHub."
        return R.link("system.updates.launcher", "Vorbis OS", LAUNCHER_PAGE, value=short,
                      note="Installed: %s" % s["own"], hint=hint)

    def launcher_notes(self) -> dict:
        """"What's new": result {"notes": changelog.payload} for the page (settings.js shows it for paging)."""
        svc = self._launcher()
        if svc is None or not callable(getattr(svc, "notes", None)):
            raise SettingsError("That's not available right now.")
        return {"notes": svc.notes(lang=i18n.language(self.deps.config), which="all")}

    def update_apps_row(self) -> R.Row:
        fp = self._flatpak_fresh()
        status = self._apps_status(fp)
        if fp["updates"] and fp["phase"] not in ("loading", "updating"):
            titles = _app_titles()
            names = [titles.get(u["id"], u["name"]) for u in fp["updates"]]
            shown = ", ".join(names[:12]) + (" …" if len(names) > 12 else "")
            return R.action("system.apps.update", "Apps and runtimes", value="Update", note=status,
                            hint="New: %s. Close running apps first." % shown)
        return R.link("system.updates.apps", "Apps and runtimes", "system.apps", value=status,
                      hint=fp["error"] or "YouTube, Kodi, emulators and their runtimes (Flatpak).")

    def update_proton_rows(self) -> list:
        """Proton-CachyOS in one row (with a new version: "Aktualisieren"), below it "Proton-Versionen"."""
        rows = self._proton_update_rows()
        if len(rows) == 2:
            info, ask = rows
            ask.label, ask.value, ask.note, ask.hint = "Proton-CachyOS", "Update", str(info.value), info.hint
            rows = [ask]
        return rows + self._proton_link()

    def update_game_rows(self) -> list:
        return self._game_update_rows()

    def _pending_games(self) -> list:
        watch = self._watch()
        games = ((watch.found or {}).get("games") or []) if watch is not None else []
        busy = {j.get("app") for j in (self._call_extra("epic_jobs") or []) if j.get("kind") == "update"}
        return [g for g in games if g.get("app") not in busy]

    def update_summary(self) -> dict:
        """For the overview's header rows: what "Update all" would start (auto), what only works with confirmation
        (ask), whether a search is currently running."""
        fp = self._flatpak
        apps = len(fp["updates"]) if fp["phase"] not in ("loading", "updating") else 0
        games = self._pending_games()
        st = self.updater.status()
        reboot, _ = self._reboot_needed()
        s = self._launcher_status() or {}
        watch = self._watch()
        ask = []
        if reboot or (st["phase"] == "available" and self.updater.supported()):
            ask.append("os")
        if s.get("phase") == "installed" or (s.get("available") and s.get("kind") == "package"
                                             and s.get("phase") in ("available", "failed")):
            ask.append("launcher")
        if watch is not None and (watch.found or {}).get("proton"):
            ask.append("proton")
        checking = st["phase"] == "checking" or fp["phase"] == "loading" or bool(s.get("checking")) \
            or bool(getattr(watch, "checking", False))
        return {"auto": apps + len(games), "apps": apps, "games": len(games), "ask": ask, "checking": checking}

    def update_all(self) -> dict:
        """"Update all": starts what works today without confirmation (apps, Epic games), via the same paths and
        locks as their rows (running game, open apps, game open). What needs a confirmation
        (system software, Vorbis OS, Proton-CachyOS) stays with the button in its row."""
        started, refused = [], []
        fp = self._flatpak
        if fp["updates"] and fp["phase"] not in ("loading", "updating"):
            try:
                self._flatpak_update()
                started.append("Apps")
            except SettingsError as e:
                refused.append(e.message)
        fn = self.deps.extra.get("epic_update")
        for g in self._pending_games() if callable(fn) else []:
            try:
                fn(g["app"])
                started.append(str(g.get("title") or g["app"]))
            except SettingsError as e:
                refused.append(e.message)
            except Exception:  # noqa: BLE001
                log.exception("Epic update %s", g.get("app"))
                refused.append("“%s” couldn't be updated." % (g.get("title") or g["app"]))
        refused = list(dict.fromkeys(refused))
        if not started:
            if refused:
                raise SettingsError(" ".join(refused))
            raise SettingsError("There's nothing to update right now without asking first."
                                if self.update_summary()["ask"] else "There's nothing to update.")
        self._changed("system.apps")
        # The sentences can be translated individually (i18n: sentence by sentence), the one with the names last
        return {"message": " ".join(refused + ["Updating: %s." % ", ".join(started)]), "refresh": True}

    def check_all(self) -> dict:
        """"Check for updates now": all sources at once, each in the background like their own buttons
        (system software via its helper, apps, Proton and games via the update check, Vorbis OS at GitHub)."""
        st = self.updater.status()
        if self.updater.supported() and not st["busy"]:
            self.deps.scheduler.background(self.updater.check)
        if self._flatpak["phase"] not in ("loading", "updating"):
            self._flatpak_load()
        watch = self._watch()
        if watch is not None:
            self.deps.scheduler.background(watch.check)
        svc = self._launcher()
        if svc is not None and callable(getattr(svc, "check", None)):
            def launcher() -> None:
                try:
                    svc.check(force=True, quiet=True)    # the overview shows it itself, no notification for it
                except Exception:  # noqa: BLE001
                    log.exception("Self-update: check")
            self.deps.scheduler.background(launcher)
        self._changed()
        return {"message": "Checking for updates.", "refresh": True}

    def _call_extra(self, name: str):
        fn = self.deps.extra.get(name)
        try:
            return fn() if callable(fn) else None
        except Exception:  # noqa: BLE001
            log.exception("%s() raised", name)
            return None

    def _flatpak_load(self) -> None:
        self._flatpak = {**self._flatpak, "phase": "loading"}

        def job():
            updates, error = flatpak.read_updates(self.deps.run_read)
            self._flatpak = {"at": time.monotonic(), "updates": updates, "error": error, "phase": "ready"}
            self._changed("system.apps")
        self.deps.scheduler.background(job)

    def _info_rows(self) -> list:
        v = self._versions()
        if "hw" not in self._static:
            self._static["hw"] = {"cpu": sysinfo.cpu_model(), "ram": sysinfo.mem_total()}
        hw = self._static["hw"]
        s = sysinfo.sensors(self.deps.extra.get("hwmon_root", "/sys/class/hwmon"))
        rows = [
            R.info("system.cpu", "Processor", hw["cpu"] or "Unknown"),
            R.info("system.gpu", "Graphics card", re.sub(r"\s*\(RADV[^)]*\)", "", v["gpu"]) or "Unknown"),
            R.info("system.ram", "Memory", ram_label(hw["ram"])),
        ]
        if s["cpu_temp"] is not None:
            rows.append(R.info("system.cpu-temp", "CPU temperature", f"{s['cpu_temp']:.0f} °C"))
        if s["gpu_temp"] is not None:
            rows.append(R.info("system.gpu-temp", "GPU temperature", f"{s['gpu_temp']:.0f} °C"))
        return rows

    def _datetime_rows(self) -> list:
        td = self._cache.get("time", lambda: sysinfo.read_time(self.deps.run_read))
        tz = td["timezone"]
        options = [R.option(z, label, utc_offset(z)) for z, label in ZONES if self._zone_exists(z)]
        if tz and tz not in [o["value"] for o in options]:
            options.insert(0, R.option(tz, tz.split("/")[-1].replace("_", " "), utc_offset(tz)))
        can_set = silent_helper(self._tz_helper())
        return [
            R.info("system.time", "Date and time", format_datetime(datetime.datetime.now())),
            R.info("system.ntp", "Set automatically", "On" if td["ntp"] else "Off",
                   hint="The time is taken from the internet." if td["ntp"] else ""),
            R.select("system.timezone", "Time zone", tz, options, enabled=can_set,
                     note="" if can_set else "Not supported"),
        ]

    def _tz_helper(self) -> str:
        return self.deps.extra.get("tz_helper", TZ_HELPER)

    def _zone_exists(self, zone: str) -> bool:
        root = self.deps.extra.get("zoneinfo_root", "/usr/share/zoneinfo")
        return bool(_ZONE.match(zone)) and os.path.isfile(os.path.join(root, zone))

    def _power_rows(self) -> list:
        ok = callable(self.deps.extra.get("power"))
        note = "" if ok else "Not available"
        warn = self._game_warning()
        can_suspend = self._cache.get("suspend", lambda: sysinfo.logind_can(self.deps.run_read, "CanSuspend"))
        # The adapter the controller is attached to (two adapters since 2026-10-21: dongle and Intel chip)
        hci = self._call_extra("bt_hci") or "hci0"
        wake = bt_wake_state(self.deps.extra.get("sys_root", "/sys"), str(hci))
        wake_text = ("Wake with the PS button on the controller or the power button on the PC." if wake else
                     "Wake with the power button on the PC. Waking with the controller isn't set up yet.")
        return [
            R.confirm_action("system.power.off", "Turn off console", title="Turn off console?",
                             text=("The console is shutting down." + warn).strip(), ok="Turn off",
                             enabled=ok, note=note),
            R.confirm_action("system.power.reboot", "Restart console", title="Restart console?",
                             text=("The console is restarting." + warn).strip(), ok="Restart",
                             enabled=ok, note=note),
            R.confirm_action("system.power.suspend", "Go to sleep", title="Go to sleep?",
                             text=wake_text, ok="Sleep", enabled=ok and can_suspend,
                             note=note or ("" if can_suspend else "Not supported"), hint=wake_text),
        ] + self._idle_rows(can_suspend, wake)

    def _idle_rows(self, can_suspend: bool, wake: bool | None) -> list:
        """Idle (idle.py): screensaver and sleep after minutes without input."""
        cfg = self.deps.config
        rows = []
        for rid, (key, choices, label, hint) in IDLE_ROWS.items():
            if key.startswith("power.") and not can_suspend:
                continue
            value = cfg.get(key, IDLE_DEFAULTS[key])
            if value not in [v for v, _ in choices]:
                value = IDLE_DEFAULTS[key]
            rows.append(R.select(rid, label, value, [R.option(v, text) for v, text in choices],
                                 default=IDLE_DEFAULTS[key], hint=hint))
        if can_suspend:
            rows.append(R.info("system.power.wake", "Wake with controller",
                               "Set up" if wake else "Not set up" if wake is False else "Unknown",
                               hint="Wake from sleep with the PS button on the Bluetooth controller. When fully "
                                    "turned off, only the power button on the PC wakes it."))
        return rows

    # --- Writing -----------------------------------------------------------------------

    def set(self, row_id: str, value):
        if row_id == "system.language":
            if value not in i18n.LANGS:
                raise SettingsError("This language doesn't exist.")
            self.deps.config.set("ui.language", value)
            return {"refresh": True}
        if row_id.startswith(("system.admin.install:", "system.admin.remove:")):
            return self._admin_set(row_id, value)
        if row_id == "system.launcher.auto":
            if not isinstance(value, bool):
                raise SettingsError("Invalid value.")
            self.deps.config.set(UPDATE_CHECK_KEY, value)
            return None
        if row_id in IDLE_ROWS:
            key, choices, _label, _hint = IDLE_ROWS[row_id]
            if isinstance(value, bool) or value not in [v for v, _ in choices]:
                raise SettingsError("Invalid value.")
            self.deps.config.set(key, value)
            return None
        if row_id == "system.timezone":
            zone = str(value)
            if not self._zone_exists(zone):
                raise SettingsError("This time zone doesn't exist.")
            if not silent_helper(self._tz_helper()):
                raise SettingsError("The time zone can't be changed on this system.")
            rc, _out, err = self.deps.run_write([self._tz_helper(), zone], timeout=20)
            self._cache.drop("time")
            if rc != 0:
                log.warning("Time zone: rc=%s %s", rc, (err or "").strip())
                raise SettingsError("Couldn't change the time zone.")
            try:
                time.tzset()          # switch own clock to the new zone
            except AttributeError:
                pass
            return {"refresh": True}
        raise SettingsError("This setting doesn't exist.")

    def action(self, row_id: str, value=None):
        if row_id == "system.os.check":
            st = self.updater.check()
            return {"message": st["message"] or st["text"], "refresh": True}
        if row_id == "system.os.install":
            why = self.updater.can_install()
            if why:
                raise SettingsError(why)
            self.deps.scheduler.background(self._install_job)
            return {"message": "Installing the update …", "refresh": True}
        if row_id == "system.os.reboot":
            return self._power("reboot")
        if row_id == "system.apps.check":
            if self._flatpak["phase"] in ("loading", "updating"):
                raise SettingsError("An operation is already running.")
            self._flatpak_load()
            watch = self._watch()
            if watch is not None:
                self.deps.scheduler.background(watch.check)     # Proton and games too
            return {"refresh": True}
        if row_id == "system.updates.proton.install":
            watch = self._watch()
            if watch is None:
                raise SettingsError("That's not available right now.")
            try:
                return {"message": watch.start_proton(), "refresh": True}
            except ValueError as e:
                raise SettingsError(str(e)) from None
        if row_id.startswith("system.proton."):
            return self._proton_action(row_id, value)
        if row_id.startswith("system.launcher."):
            return self._launcher_action(row_id)
        if row_id.startswith("system.updates.game:"):
            fn = self.deps.extra.get("epic_update")
            if not callable(fn):
                raise SettingsError("That's not available right now.")
            return {"message": fn(row_id.split(":", 1)[1]), "refresh": True}
        if row_id == "system.apps.update":
            return self._flatpak_update()
        if row_id in ("system.power.off", "system.power.reboot", "system.power.suspend"):
            return self._power(row_id.rsplit(".", 1)[1])
        raise SettingsError("This action doesn't exist.")

    def _install_job(self) -> None:
        ok = self.updater.install()
        self._cache.drop("ostree")
        st = self.updater.status()
        try:
            if ok:
                self.deps.notify("System software updated", "Restart the console to use the update.", "update")
            else:
                self.deps.notify("Update failed", st["message"], "warn")
        except Exception:  # noqa: BLE001
            log.exception("notify")
        self._changed("system.software", "system")

    def _flatpak_update(self):
        fp = self._flatpak
        if fp["phase"] in ("loading", "updating"):
            raise SettingsError("An operation is already running.")
        if not fp["updates"]:
            raise SettingsError("There's nothing to update.")
        if self._game_running():
            raise SettingsError("Close the running game first.")
        running = flatpak.read_running(self.deps.run_read)
        if running:
            # A running app would lose its files in the middle of operation.
            raise SettingsError("Close these first: " + ", ".join(r.split(".")[-1] for r in running[:3]) + ".")
        self._flatpak = {**fp, "phase": "updating"}

        cmds = flatpak.update_cmds(fp["updates"])

        def job():
            rc = 0
            for cmd in cmds:                     # E104: system and user each separately, the first one first
                code, _out, err = self.deps.run_write(cmd, timeout=3600)
                if code != 0:
                    log.warning("%s: rc=%s %s", " ".join(cmd[:3]), code, (err or "").strip()[-300:])
                    rc = rc or code
            updates, error = flatpak.read_updates(self.deps.run_read)
            self._flatpak = {"at": time.monotonic(), "updates": updates, "phase": "ready",
                             "error": error or ("" if rc == 0 else "The update failed.")}
            try:
                self.deps.notify("Apps updated" if rc == 0 else "App updates failed", "",
                                 "update" if rc == 0 else "warn")
            except Exception:  # noqa: BLE001
                log.exception("notify")
            self._changed("system.apps")
            watch = self._watch()
            if watch is not None:
                watch.check()                    # found app updates and the dot on the gear anew
        self.deps.scheduler.background(job)
        return {"message": "Updating apps …", "refresh": True}


def make_area(deps) -> SystemArea:
    return SystemArea(deps)
