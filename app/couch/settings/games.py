"""Settings › Games.

The global defaults live here. Per game, entry.options can only additionally switch things off
(E41: a global off applies to all; the UI sets that via lib.setOption, not
this section). Steam, Lutris and EmuDeck files are not
written; only the folder of the Proton builds is read.

What the core plugs in (deps.extra, all optional; if a callback is missing, its row is dropped):
    "rescan"()               re-read the library (returns immediately)
    "steam_account"()        -> {"name": "…", "logged_in": bool} or None
    "emudeck_info"()         -> {"path": "…", "available": bool, "systems": [{"id", "label", "count"}]}
    "launch"(entry_id)       start an app; here only "app:emudeck"
    "has_entry"(entry_id)    -> bool: is there this entry in the library? Without an entry
                             "app:emudeck" the row “Open EmuDeck” is dropped (E20)
    "compat_tools_dirs"      list of folders instead of ~/.local/share/Steam/compatibilitytools.d

For the launcher (launch/proton.py): resolve_proton(config.get("games.proton", "")) returns the
build that “Automatic” means.

Saves (E99): “Back up saves automatically” (saves.auto) and how many automatic
backups per game are kept (saves.keep); what they do is in wiring_saves.py.

Trailers (E123): “Trailer in the background” (games.trailers) and “Game music in the Home” (games.music, default off) are
among the switches; the wiring sends them as sys.state.trailers and sys.state.game_music to the page
(wiring_gameinfo.py), where components/trailer.js decides.

"""
from __future__ import annotations

import logging
import os
import re

from .rows import (AREA_ORDER, Page, SettingsError, action, call_or_raise, confirm_action, info, late_part, link,
                   option, select, text, toggle)

log = logging.getLogger("couch.settings.games")

AREA_ID = "games"
PAGE_STEAM = "games.steam"
PAGE_EMULATORS = "games.emulators"

COMPAT_TOOLS_DIR = "~/.local/share/Steam/compatibilitytools.d"
FSR4_MARKER = b"PROTON_FSR4_UPGRADE"      # is in the start script of builds that upgrade to FSR 4

DEFAULTS = {
    "games.proton": "",            # folder name of the build; empty = automatic (resolve_proton)
    "games.fsr4": True,
    "games.hdr": True,
    "games.freeze": False,         # removed (2026-11-20), only the value remains; Shell._may_freeze is always False
    "games.pad_auto": True,
    "games.trailers": False,       # E123 (off by default: no background videos): goes to the page as sys.state.trailers (wiring_gameinfo.py)
    "games.music": False,          # E123: game music in the Home, as sys.state.game_music
}

# Saves (E99): own table, because the keys do not start with "games."
SAVES_DEFAULTS = {
    "saves.auto": True,
    "saves.keep": 5,
}
KEEP_CHOICES = (5, 10, 20)
ROW_SAVES_AUTO = "games.saves.auto"     # row IDs of the section start with "games."
ROW_SAVES_KEEP = "games.saves.keep"

# Switches: row -> (key, label, explanation)
_TOGGLES = {
    "games.fsr4": (
        "games.fsr4", "FSR 4",
        "Works with games that have FSR 3.1 or newer. FSR must be selected in the game's graphics options."),
    "games.hdr": (
        "games.hdr", "HDR in games",
        "Games may output HDR as long as HDR is turned on under “Screen and video”."),
    "games.pad_auto": (
        "games.pad_auto", "Adjust controllers automatically",
        "Games that only know Xbox controllers see your controller as an Xbox controller (with Xbox button icons);"
        " games with native support get it directly. Adjustable per game under Game settings › Controller."),
    # E123: if the selection rests for a few seconds on a Steam game, its trailer plays muted behind the Hub
    "games.trailers": (
        "games.trailers", "Trailer in the background",
        "When the selection rests on a game for a few seconds, its Steam trailer plays silently behind the hub "
        "instead of the picture. Only with “Animated background” on and “Reduce motion” off; each trailer "
        "downloads a few MB."),
    # E123 (wish: “Game music in the Home”): the same trailer, its sound quiet; without the trailer switch only the sound
    "games.music": (
        "games.music", "Game music in the Home",
        "When the selection rests on a game for a while, the sound of its Steam trailer plays quietly, as loud as "
        "the interface sounds. Never while a game or an app is running. With “Trailer in the background” off, only"
        " the sound."),
}
# “Download artwork automatically” (library.fetch_art) is under Home screen: each row exactly once (E22)

# Emulators (E105, part P6)
ROW_EMU_ROMS = "games.emulators.roms"
ROW_EMU_ROOT = "games.emulators.root"
ROW_EMU_APP = "games.emulators.app:"

_HEX32 = re.compile(r"[0-9a-f]{32}")


def _natural(name: str) -> list:
    return [int(p) if p.isdigit() else p.casefold() for p in re.split(r"(\d+)", name)]


def pretty_name(folder: str, display_name: str = "") -> str:
    """Lesbarer Name eines Builds: "Proton-CachyOS 11.0 (2026-07-03)"."""
    if display_name and display_name != folder:
        return display_name
    m = re.match(r"proton-cachyos-(\d+(?:\.\d+)*)-(\d{4})(\d{2})(\d{2})", folder, re.I)
    if m:
        return "Proton-CachyOS %s (%s-%s-%s)" % m.groups()
    # Since GE-Proton11-4 the folder carries the build type in its name (GE-Proton11-11-x86_64, E101)
    m = re.match(r"GE-Proton(\d+)-(\d+)(?:-x86_64)?$", folder)
    if m:
        return "GE-Proton %s-%s" % m.groups()
    return folder


def _rank(build: dict) -> tuple:
    """Order for “Automatic” (E102): FSR 4 first, within that the family in catalog order
    (Proton-CachyOS first, unknown last), within that the newest. By folder name alone
    proton-EM-10.0-30 came before proton-cachyos-11.0-…: one click on “Install” would have put all games without their own
    selection on the experimental Proton-EM."""
    from .. import proton_repair as pr
    order = {c["family"]: i for i, c in enumerate(pr.CATALOG)}
    return (not build["fsr4"], order.get(pr.family_of(build["id"]), len(order)),
            tuple(-n for n in pr.version_key(build["id"])))


def list_proton_builds(dirs: list | None = None) -> list[dict]:
    """Proton builds = subfolders with a file "proton". Blocking (reads the start scripts).

    -> [{"id": folder name, "label", "path", "fsr4": bool}], first those with FSR 4, within that Proton-CachyOS before
    the other families (_rank), within that the newest.
    """
    found: dict[str, dict] = {}
    for base in (dirs if dirs is not None else [COMPAT_TOOLS_DIR]):
        base = os.path.expanduser(str(base))
        try:
            names = sorted(os.listdir(base))
        except OSError:
            continue
        for name in names:
            path = os.path.join(base, name)
            script = os.path.join(path, "proton")
            # hidden: intermediate folders and backups from proton_repair (.couch-proton-*, E101)
            if name in found or name.startswith(".") or not os.path.isfile(script):
                continue
            fsr4, display = False, ""
            try:
                with open(script, "rb") as f:
                    fsr4 = FSR4_MARKER in f.read(4 << 20)
            except OSError:
                pass
            try:
                with open(os.path.join(path, "compatibilitytool.vdf"), encoding="utf-8", errors="replace") as f:
                    m = re.search(r'"display_name"\s+"([^"]+)"', f.read(65536))
                    display = m.group(1) if m else ""
            except OSError:
                pass
            found[name] = {"id": name, "label": pretty_name(name, display), "path": path, "fsr4": fsr4}
    builds = sorted(found.values(), key=lambda b: _natural(b["id"]), reverse=True)
    return sorted(builds, key=_rank)                        # stable: on a tie the folder name


def resolve_proton(wanted: str, builds: list | None = None, dirs: list | None = None) -> dict | None:
    """The build for a setting: the named one, otherwise (empty or missing) the first in the list."""
    builds = list_proton_builds(dirs) if builds is None else builds
    for b in builds:
        if b["id"] == wanted:
            return b
    return builds[0] if builds else None


def _plural(n: int) -> str:
    return "No games" if n == 0 else ("1 game" if n == 1 else "%d games" % n)


class GamesArea:
    id = AREA_ID
    label = "Games"
    icon = "library"
    order = AREA_ORDER.get(AREA_ID, 50)

    def __init__(self, deps):
        self.deps = deps
        self.config = deps.config
        self.extra = getattr(deps, "extra", None) or {}
        self._dirs = self.extra.get("compat_tools_dirs")

    # --- Contract --------------------------------------------------------------------------

    def pages(self) -> list[str]:
        return [AREA_ID, PAGE_STEAM] + ([PAGE_EMULATORS] if self._has_emulators() else [])

    def _has_emulators(self) -> bool:
        return callable(self.extra.get("emudeck_info")) or callable(self.extra.get("launch")) \
            or self._setup_part() is not None

    def _setup_part(self):
        """E105: the „setup“ part (wiring_setup.SetupPart), bound late; None without it."""
        return late_part(self.extra, "setup_part", log)


    def page(self, page_id: str) -> Page:
        """Blocking: reads the folder of the Proton builds or calls the core's callbacks."""
        if page_id == AREA_ID:
            return Page(AREA_ID, self.label, self._main_rows())
        if page_id == PAGE_STEAM:
            return Page(PAGE_STEAM, "Steam", self._steam_rows())
        raise KeyError(page_id)

    def set(self, row_id: str, value):
        if row_id in _TOGGLES:
            self.config.set(_TOGGLES[row_id][0], bool(value))
            return None
        if row_id == ROW_SAVES_AUTO:
            self.config.set("saves.auto", bool(value))
            return None
        if row_id == ROW_SAVES_KEEP:
            try:
                keep = int(value)
            except (TypeError, ValueError):
                keep = 0
            if keep not in KEEP_CHOICES:
                raise SettingsError("You can't choose that many backups.")
            self.config.set("saves.keep", keep)
            return None
        if row_id == "games.proton":
            value = "" if value is None else str(value)
            if value and not any(b["id"] == value for b in self._builds()):
                raise SettingsError("This Proton build no longer exists.")
            self.config.set("games.proton", value)
            return None
        if row_id == ROW_EMU_ROMS:
            self.config.set("library.roms", bool(value))
            if callable(self.extra.get("rescan")):
                self._call("rescan")
            return {"message": "Rescanning the Library.", "refresh": True}
        raise SettingsError("This setting can't be changed.")

    def action(self, row_id: str, value=None):
        if row_id == "games.rescan":
            self._call("rescan")
            return {"message": "Rescanning the Library."}
        if row_id == "games.emulators.open":
            self._call("launch", "app:emudeck")
            return None
        if row_id.startswith(ROW_EMU_APP):
            emu_id = row_id[len(ROW_EMU_APP):]
            data = self._emu_data()
            if not any(e.get("id") == emu_id for e in data.get("emulators") or []):
                raise SettingsError("This emulator isn't installed.")
            self._call("launch", "app:emu-" + emu_id)
            return None
        raise SettingsError("This action doesn't exist.")

    # --- Rows ---------------------------------------------------------------------------

    def _cfg(self, key: str):
        return self.config.get(key, DEFAULTS[key])

    def _builds(self) -> list[dict]:
        return list_proton_builds(self._dirs)

    def _main_rows(self) -> list:
        builds = self._builds()
        wanted = self._cfg("games.proton") or ""
        auto = resolve_proton("", builds)
        known = any(b["id"] == wanted for b in builds)
        hint = "Applies to all games without their own choice."
        if wanted and not known:
            hint = "The selected build “%s” is missing. “Automatic” applies until you choose again." % wanted
        rows = [select(
            "games.proton", "Default Proton", wanted if known else "",
            [option("", "Automatic", auto["label"] if auto else "")]
            + [option(b["id"], b["label"], "FSR 4" if b["fsr4"] else "") for b in builds],
            enabled=bool(builds), note="" if builds else "No Proton found", hint=hint,
            default=DEFAULTS["games.proton"])]
        for row_id, (key, label, text) in _TOGGLES.items():
            rows.append(toggle(row_id, label, self._cfg(key), hint=text, default=DEFAULTS[key]))
        rows.extend(self._saves_rows())
        if callable(self.extra.get("rescan")):
            rows.append(action("games.rescan", "Rescan Library"))
        rows.append(link(PAGE_STEAM, "Steam", PAGE_STEAM))
        return rows

    def _saves_rows(self) -> list:
        keep = self.config.get("saves.keep", SAVES_DEFAULTS["saves.keep"])
        keep = keep if keep in KEEP_CHOICES else SAVES_DEFAULTS["saves.keep"]
        return [
            toggle(ROW_SAVES_AUTO, "Back up saves automatically",
                   bool(self.config.get("saves.auto", SAVES_DEFAULTS["saves.auto"])),
                   hint="After every session of about 2 minutes or longer, the Vorbis OS zips the save to "
                        "~/Games/backups/couch if it has changed. You'll only get a notification if that fails.",
                   default=SAVES_DEFAULTS["saves.auto"]),
            select(ROW_SAVES_KEEP, "Automatic backups to keep", keep,
                   [option(n, "The last %d" % n) for n in KEEP_CHOICES],
                   hint="Per game. Older automatic backups go to the Trash; the ones you create yourself are kept.",
                   default=SAVES_DEFAULTS["saves.keep"]),
        ]

    def _steam_rows(self) -> list:
        rows = []
        capable = [b["label"] for b in self._builds() if b["fsr4"]]
        rows.append(info(
            "games.steam.fsr4", "FSR 4 in Steam games",
            ", ".join(capable) if capable else "No matching compatibility tool found",
            hint="Aurelia starts Steam games. FSR 4 only works there with this compatibility tool: choose it for "
                 "the game under Game settings › Proton version."))
        return rows






    def _emu_data(self) -> dict:
        part = self._setup_part()
        fn = getattr(part, "emulator_rows", None)
        if not callable(fn):
            return {}
        try:
            data = fn()
        except Exception:  # noqa: BLE001  (display only)
            log.exception("emulator_rows()")
            return {}
        return data if isinstance(data, dict) else {}

    def _emulator_rows(self) -> list:
        """E105: the switch “Scan ROM folders”, the emulator folder, per installed emulator „Open <Name>“;
        then as before EmuDeck (folder, systems, “Open EmuDeck”)."""
        rows = []
        data = self._emu_data()
        if data:
            rows.append(toggle(ROW_EMU_ROMS, "Scan ROM folders", bool(data.get("roms", True)),
                               hint="Games in the roms/<System> folders inside the emulator folder appear in the "
                                    "Library, even without EmuDeck. Switch and Wii U still come through EmuDeck if"
                                    " it's set up.", default=True))
            root = str(data.get("root") or "")
            note = "" if not root or data.get("available") else "Unreachable"
            hint = "Detected (EmuDeck)." if data.get("emudeck") else ("Detected." if data.get("auto") else
                                                                      "Chosen during setup.")
            rows.append(info(ROW_EMU_ROOT, "Emulator folder", root or "Not set", note=note,
                             hint=hint + " It contains roms/ and bios/. You can change it in Settings › Vorbis OS "
                                         "› Setup."))
            for emu in data.get("emulators") or []:
                if not isinstance(emu, dict) or not emu.get("id"):
                    continue
                if callable(self.extra.get("launch")):
                    rows.append(action(ROW_EMU_APP + str(emu["id"]), "Open %s" % emu.get("title", emu["id"]),
                                       hint="For cores, BIOS files and settings. The controller acts as the mouse "
                                            "there."))
        if callable(self.extra.get("emudeck_info")):
            data = self._call("emudeck_info")
            data = data if isinstance(data, dict) else {}
            path = data.get("path") or ""
            available = bool(data.get("available", bool(path)))
            rows.append(info("games.emulators.folder", "EmuDeck folder", path or "Not found",
                             note="" if available or not path else "Not mounted"))
            systems = data.get("systems") or []
            if isinstance(systems, dict):
                systems = [{"id": k, "label": k, "count": v} for k, v in systems.items()]
            for s in systems:
                sid = str(s.get("id") or s.get("label") or "")
                if not sid:
                    continue
                try:
                    count = int(s.get("count") or 0)
                except (TypeError, ValueError):
                    count = 0
                rows.append(info("games.emulators.system:" + sid, str(s.get("label") or sid), _plural(count)))
        if callable(self.extra.get("launch")) and self._has_entry("app:emudeck"):
            rows.append(action("games.emulators.open", "Open EmuDeck"))
        if not rows:
            rows.append(info("games.emulators.none", "No emulators set up.", enabled=False))
        return rows

    def _has_entry(self, entry_id: str) -> bool:
        fn = self.extra.get("has_entry")
        if not callable(fn):
            return True                       # the core says nothing about it: show the row
        try:
            return bool(fn(entry_id))
        except Exception:  # noqa: BLE001
            log.exception("has_entry() raises")
            return False

    # --- internal ---------------------------------------------------------------------------

    def _call(self, name: str, *args):
        fn = self.extra.get(name)
        if not callable(fn):
            raise SettingsError("That's not available right now.")
        return call_or_raise(fn, *args)         # LaunchError and similar carry a German sentence in .message


def make_area(deps) -> GamesArea:
    return GamesArea(deps)
