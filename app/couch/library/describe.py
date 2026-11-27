"""What lib.get tells about an entry: details ("info"), notes ("note") and the possible
actions. Pure and fast (only the entry and a few values from ``env``); nothing here touches
the disk, which is why lib.get may answer in the main loop.

env (all optional, the wiring fills it via LibraryIndex.describe_env):
    games_disk      path of the games disk (for the display "Spiele-Platte/…")
    home            home folder (for "~/…")
    default_proton  folder name of the default Proton ("" = unknown)
    globals         {"fsr4": bool, "hdr": bool, "pad_auto": bool, "freeze": bool} (E41, E74)
    art             True: images can be changed (ArtResolver is present)
    fetch           True: images can be loaded from the network
    delete          True: the archive installer can delete its own games
    games_root      games folder of the installer (install.games_root): store games (GOG, itch.io)
                    outside their level <games_root>/<GOG|itch.io> get no “Uninstall”
                    (E99, E100; if it is missing, no check)

What disk space costs (location of the save games) is put in by the wiring when reading into
entry.detail["saves"]: {"path", "mode": "in-place"|"copy"|"own", "pending": bool}.
"""
from __future__ import annotations

import os
import time
from typing import Any

from ..installer.trash import STORE_LEVELS
from .model import Entry, source_title

SHORTCUT_PREFIX = "steam:shortcut:"

# Short notes on the source tags (tags)
TAG_NOTES = {
    "needs-exe": "Choose the executable first, then you can play the game.",
    "needs-steam": "Needs the Steam client and therefore does not run here.",
    "vr": "VR game: it won't start properly without a VR headset.",
    "battlenet": "Opens the Battle.net launcher. You need Mouse mode to sign in.",
    "fsr4-needs-cachyos": "FSR 4 only takes effect once you select Proton-CachyOS as the compatibility tool for "
                          "this game in Steam.",
}
_TAG_ORDER = ("needs-exe", "needs-steam", "battlenet", "vr", "fsr4-needs-cachyos")

_APP_SOURCES = {"flatpak": "Flatpak", "script": "Console", "appimage": "AppImage",
                "browser": "Console", "program": "System"}          # program: Bazaar (E140)
_EMULATORS = {"eden": "Eden", "cemu": "Cemu"}
_SYSTEMS = {"switch": "Nintendo Switch", "wiiu": "Wii U"}


def system_label(entry: Entry) -> str:
    """E105: Name of the system of a ROM entry from the catalog ("GameCube (Dolphin)")."""
    from ..setup import catalog
    d = entry.detail
    system = catalog.system_title(_text(d.get("system"))) or _text(d.get("system"))
    emu = catalog.emulator(_text(d.get("emulator")))
    return "%s (%s)" % (system, emu["title"]) if emu else system

FSR_ACTIVE = "active"
FSR_UPGRADE = "per Upgrade"
FSR_NEEDS = "needs Proton-CachyOS"
FSR_NONE = "not supported"


# ---------------------------------------------------------------- kleine Helfer
def human_time(seconds: int) -> str:
    if seconds < 60:
        return "less than a minute"
    hours, minutes = divmod(seconds // 60, 60)
    if hours == 0:
        return "%d Min." % minutes
    return "%d h %d min" % (hours, minutes) if minutes else "%d h" % hours


def human_date(stamp: float | None) -> str:
    if not stamp:
        return "never"
    days = (time.time() - stamp) // 86400
    if days < 1:
        return "today"
    if days < 2:
        return "yesterday"
    return time.strftime("%d.%m.%Y", time.localtime(stamp))


def human_size(size: Any) -> str:
    """Bytes as a German figure ("89,5 GB"). "" for 0 or nonsense."""
    if isinstance(size, bool) or not isinstance(size, (int, float)) or size <= 0:
        return ""
    value = float(size)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            text = "%d" % value if unit in ("B", "KB") else "%.1f" % value
            return "%s %s" % (text, unit)
        value /= 1024
    return ""


def is_shortcut(entry: Entry) -> bool:
    return entry.id.startswith(SHORTCUT_PREFIX) or aurelia_shortcut(entry)


def aurelia_shortcut(entry: Entry) -> bool:
    """Game added by hand, which Aurelia runs as a shortcut (aurelia shortcut add)."""
    return entry.source == "steam" and bool(isinstance(entry.detail, dict) and entry.detail.get("shortcut"))


def from_explorer(entry: Entry) -> bool:
    """Entry made by "Add to library" in the file explorer. Its folder is whatever folder the file was in (Downloads, a game folder of
    its own...), not one the console made: it can only be taken off the list, never uninstalled."""
    return entry.source == "local" and isinstance(entry.detail, dict) \
        and _text(entry.detail.get("archive")) in ("from the file explorer", "aus dem Datei-Explorer")


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _under(path: str, root: str) -> str | None:
    """The part of path below root ("" = root itself), None if it lies elsewhere.
    Text comparison of the resolved spellings only, no disk access."""
    if not path or not root:
        return None
    for a, b in ((path, root), (path, _var_home(root)), (_var_home(path), root)):
        a, b = os.path.normpath(a), os.path.normpath(b)
        if a == b:
            return ""
        if a.startswith(b.rstrip(os.sep) + os.sep):
            return a[len(b.rstrip(os.sep)) + 1:]
    return None


def _var_home(path: str) -> str:
    # /home is a link to /var/home here; both spellings occur
    if path.startswith("/var/home/"):
        return path[4:]
    if path.startswith("/home/"):
        return "/var" + path
    return path


def place(path: str, env: dict) -> str:
    """Path for display: "Spiele-Platte/Alan Wake 2", "~/Games/…", otherwise as it is."""
    if not path:
        return ""
    rel = _under(path, _text(env.get("games_disk")))
    if rel is not None:
        return "Games disk/" + rel if rel else "Games location"
    rel = _under(path, _text(env.get("home")))
    if rel is not None:
        return "~/" + rel if rel else "~"
    return path


def supports_fsr4(tool: str) -> bool:
    # like steam.supports_fsr4; repeated here so this module works without vdf
    return "cachyos" in (tool or "").lower()


# ---------------------------------------------------------------- Angaben
def windows_game(entry: Entry) -> bool:
    """Does this game run through Proton? (Only there is there a Proton version and FSR 4.)"""
    d = entry.detail
    if entry.kind != "game":
        return False
    if entry.source == "proton":
        return True
    if entry.source == "local":
        return _text(d.get("platform")) != "linux"
    if entry.source == "steam":
        if is_shortcut(entry):
            return bool(d.get("compat_tool")) or _text(d.get("exe")).lower().endswith(".exe")
        return bool(d.get("compat_tool")) or not d.get("native_linux")
    return False


_LAUNCHER_SOURCES = {"battlenet": "Battle.net", "ubisoft": "Ubisoft Connect", "rockstar": "Rockstar Games Launcher"}


def source_label(entry: Entry) -> str:
    d = entry.detail
    if entry.kind == "app":
        return _APP_SOURCES.get(_text(d.get("launcher")), "App")
    if entry.source == "steam":
        return "Steam shortcut" if is_shortcut(entry) else "Steam"
    if entry.source == "proton":
        return "Imported from Lutris (Windows)"        # E134: once imported, starts without Lutris
    if entry.source == "native":
        return "Imported from Lutris (Linux)"
    if entry.source in _SYSTEMS:
        emulator = _EMULATORS.get(_text(d.get("emulator")), _text(d.get("emulator")).capitalize())
        return "%s (%s)" % (_SYSTEMS[entry.source], emulator) if emulator else _SYSTEMS[entry.source]
    if entry.source == "rom":
        return system_label(entry)
    if entry.source == "flatpak":
        return "Flatpak"                                # E140: erkanntes Flatpak-Spiel
    if entry.source == "local":
        # From the store (E68, E73, E94) or by hand: say where from; otherwise the archive
        launcher = _LAUNCHER_SOURCES.get(_text(d.get("launcher")))
        if launcher:
            return launcher
        if _text(d.get("epic")):
            return "Epic Games Store"
        if _text(d.get("archive")) == "GOG":
            return "GOG"
        if _text(d.get("archive")) == "itch.io":
            return "itch.io"
        if _text(d.get("archive")) in ("from the file explorer", "aus dem Datei-Explorer"):
            return "Added manually"
        return "Archive (Linux)" if _text(d.get("platform")) == "linux" else "Archive (Windows)"
    if entry.source == "fixture":
        return "Test entry"
    return entry.badge or entry.source


def chosen_proton(entry: Entry, env: dict) -> str:
    """The build couch uses to start this game ("" = unknown)."""
    return _text(entry.option("proton")) or _text(env.get("default_proton"))


def proton_text(entry: Entry, env: dict) -> str:
    d = entry.detail
    if entry.source == "steam":
        tool = _text(d.get("compat_tool"))
        if tool:
            return tool
        if is_shortcut(entry):
            return "Steam default"
        return "Linux version (without Proton)" if d.get("native_linux") else "Steam default"
    own = _text(entry.option("proton"))
    if own:
        return own
    default = _text(env.get("default_proton"))
    return "Standard (%s)" % default if default else "Default"


def fsr_text(entry: Entry, env: dict) -> str:
    """"aktiv" (the game ships FSR 4), "per Upgrade" (Proton-CachyOS lifts FSR 3.1),
    "braucht Proton-CachyOS" or “not supported”; plus "aus" if a switch turns it off."""
    tags = entry.tags if isinstance(entry.tags, list) else []
    if "fsr4-needs-cachyos" in tags:
        return FSR_NEEDS
    if "fsr4" not in tags and "fsr4-upgrade" not in tags:
        return FSR_NONE
    if entry.source in ("proton", "local"):
        switches = env.get("globals") if isinstance(env.get("globals"), dict) else {}
        if switches.get("fsr4") is False:
            return "off (Settings › Games)"
        if entry.option("fsr4") == "off":
            return "off (for this game)"
        chosen = chosen_proton(entry, env)
        if chosen and not supports_fsr4(chosen):
            return FSR_NEEDS
    return FSR_ACTIVE if "fsr4" in tags else FSR_UPGRADE


def saves_text(entry: Entry, env: dict) -> str:
    """Where the save games of a Proton game are located (the prefix). "" = no information."""
    d = entry.detail
    saves = d.get("saves") if isinstance(d.get("saves"), dict) else None
    if saves and _text(saves.get("path")):
        where = place(saves["path"], env)
        mode = saves.get("mode")
        # E134: Lutris is no longer used; the prefix is the game's previous one (in place
        # or copied once, E10)
        if saves.get("pending"):
            return "will be copied once on first start"
        if mode == "in-place":
            return "%s (the game's previous prefix)" % where
        return where
    if entry.source == "proton" and _text(d.get("prefix")):
        return "%s (the game's previous prefix)" % place(d["prefix"], env)
    return ""


def location(entry: Entry) -> str:
    """The folder (or file) of the game, as far as the source knows it."""
    d = entry.detail
    if entry.kind == "app":
        return _text(d.get("flatpak")) or _text(d.get("path"))
    if entry.source in _SYSTEMS or entry.source == "rom":
        return _text(d.get("game_dir")) or _text(d.get("rom"))
    if entry.source == "native" or is_shortcut(entry):
        # Here the program is often just a launch script (~/.local/bin): no game folder
        return _text(d.get("game_dir"))
    for key in ("install_dir", "game_dir"):
        if _text(d.get(key)):
            return d[key]
    exe = _text(d.get("exe_path")) or _text(d.get("exe"))
    return os.path.dirname(exe) if os.path.isabs(exe) else ""


def info_rows(entry: Entry, env: dict | None = None) -> list[dict]:
    """Rows for "Informationen" and the cards in the hub (the first three appear there)."""
    env = env or {}
    d = entry.detail
    rows: list[dict] = []

    def add(label: str, value: str) -> None:
        if value:
            rows.append({"label": label, "value": value})

    # What prevents the start comes first
    if not entry.available and entry.installed:
        add("Status", "Files not reachable")
    elif not entry.installed:
        add("Status", "Not installed")
    add("Source", source_label(entry))
    if entry.kind == "app":
        add("Last opened", human_date(entry.last_played) if entry.last_played else "")
        return rows
    if windows_game(entry):
        add("Proton version", proton_text(entry, env))
        add("FSR 4", fsr_text(entry, env))
        if entry.source in ("proton", "local"):
            add("Saves", saves_text(entry, env))
    elif entry.source == "steam" and not is_shortcut(entry):
        add("Proton version", proton_text(entry, env))
    add("Play time", human_time(entry.playtime) if entry.playtime else "–")
    add("Last played", human_date(entry.last_played))
    add("Location", place(location(entry), env))
    add("Size", human_size(d.get("size_on_disk")))
    if entry.source == "steam" and d.get("update_pending"):
        add("Status", "Steam downloads an update before starting")
    if source_title(entry) != entry.title:
        add("Original name", source_title(entry))
    return rows


# ---------------------------------------------------------------- Hinweise
def notes(entry: Entry, env: dict | None = None) -> list[dict]:
    """[{"tag", "text"}]: short German sentences on the entry's tags."""
    out = []
    tags = entry.tags if isinstance(entry.tags, list) else []
    for tag in _TAG_ORDER:
        if tag in tags:
            out.append({"tag": tag, "text": TAG_NOTES[tag]})
    hint = _text(entry.detail.get("hint"))
    if hint and not entry.installed:
        out.append({"tag": "not-installed", "text": hint})
    return out


def note(entry: Entry, env: dict | None = None) -> str:
    """One line for the hub: the description for apps, the notes for games."""
    texts = [n["text"] for n in notes(entry, env)]
    if entry.kind == "app" and not texts:
        return _text(entry.detail.get("description"))
    return " ".join(texts)


# ---------------------------------------------------------------- Aktionen
def own_install(entry: Entry) -> bool:
    """A game created by the archive installer (only those may couch delete, E17)."""
    return entry.source == "local" and entry.id.startswith("local:") \
        and bool(_text(entry.detail.get("install_dir")))


def deletable(entry: Entry, env: dict | None = None) -> bool:
    """May the installer's trash take the folder? Games from a store with its own level
    (trash.STORE_LEVELS: GOG E99, itch.io E100) only with a marker in the folder; older installations without
    a marker do not get the menu item (it would always fail with "kein Marker gespeichert", E91).
    Likewise store games that ended up in ~/Games/<level> for lack of a games disk: the trash takes only
    <games folder>/<level>/<title>. Only a string comparison (the disk is not
    asked here); it only hides, the trash does the allowing."""
    level = STORE_LEVELS.get(_text(entry.detail.get("archive")))
    if level is not None:
        if not (_text(entry.detail.get("marker")) and entry.detail.get("marker_ok") is True):
            return False
        root = _text((env or {}).get("games_root"))
        install_dir = _text(entry.detail.get("install_dir"))
        if root and os.path.dirname(os.path.normpath(install_dir)) != os.path.join(os.path.normpath(root), level):
            return False
    return True


# E141: apps without “Hide” (Steam stays fixed at the front of “Games”, like Store, Install and Library)
NOT_HIDEABLE = frozenset()


def fetchable(entry: Entry) -> bool:
    return entry.kind == "game" and entry.source in ("steam", "proton", "native", "local",
                                                     "switch", "wiiu", "rom", "flatpak")


def actions(entry: Entry, running: bool = False, env: dict | None = None) -> list[dict]:
    """Identifiers for the main button and the options menu, in display order:
    launch | focus + close, settings, exe, art, art-fetch, rename, rename-reset, info, forget, hide | unhide,
    delete | uninstall (not if the folder is missing: env["gone"], E91). Every game gets settings,
    since E99 also Steam games and Steam shortcuts (the page shows there only what the console controls).
    E141: for apps the labels are “Hide” / “Show again” (games still “Hide from Library”); the tile
    "Steam" (NOT_HIDEABLE) has none."""
    env = env or {}
    game = entry.kind == "game"
    tags = entry.tags if isinstance(entry.tags, list) else []
    if running:
        out = [{"id": "focus", "label": "Resume"},
               {"id": "close", "label": "Close game" if game else "Close"}]
    else:
        out = [{"id": "launch", "label": "Play" if game else "Open"}]
    if game:
        out.append({"id": "settings", "label": "Game settings"})
    if "needs-exe" in tags and own_install(entry):
        out.append({"id": "exe", "label": "Choose executable"})
    if env.get("art"):
        out.append({"id": "art", "label": "Change image"})
        if env.get("fetch") and fetchable(entry):
            out.append({"id": "art-fetch", "label": "Reload artwork"})
    if game:
        out.append({"id": "rename", "label": "Rename"})      # E90
        if source_title(entry) != entry.title:
            out.append({"id": "rename-reset", "label": "Reset name"})
    out.append({"id": "info", "label": "Information"})
    if env.get("gone"):
        # Folder deleted by hand (E91): there is nothing left to uninstall, only the entry
        out.append({"id": "forget", "label": "Remove from list"})
    if game:
        out.append({"id": "unhide" if entry.hidden else "hide",
                    "label": "Unhide" if entry.hidden else "Hide from Library"})
    elif entry.id not in NOT_HIDEABLE:
        # E141: apps disappear from the Home (way back: Settings › Apps › Hidden apps); Steam stays
        out.append({"id": "unhide" if entry.hidden else "hide", "label": "Show again" if entry.hidden else "Hide"})
    if aurelia_shortcut(entry) or from_explorer(entry):
        out.append({"id": "remove-shortcut", "label": "Remove from library"})   # only the entry; the files stay
    if env.get("gone"):
        return out
    if own_install(entry) and entry.detail.get("launcher") and not running:
        # Battle.net, Ubisoft, Rockstar (E94): uninstalling happens in the launcher, the console cleans up afterwards
        out.append({"id": "uninstall", "label": "Uninstall", "store": str(entry.detail["launcher"])})
    elif own_install(entry) and entry.detail.get("epic") and not running:
        # Epic game from the store (E73): legendary cleans up the game folder and game list
        out.append({"id": "uninstall", "label": "Uninstall"})
    elif env.get("delete") and own_install(entry) and deletable(entry, env) and not running and not from_explorer(entry):
        out.append({"id": "delete", "label": "Uninstall"})
    elif entry.source == "steam" and not is_shortcut(entry) and entry.installed and game and not running:
        if entry.detail.get("aurelia") and entry.detail.get("update_pending"):
            out.append({"id": "update", "label": "Update"})
        # Steam games (E69): Steam is briefly quit for this, the files go to the trash
        out.append({"id": "uninstall", "label": "Uninstall"})
    return out


def detail(entry: Entry, running: bool = False, env: dict | None = None) -> dict:
    """Everything lib.get returns besides the entry itself."""
    env = env or {}
    out = {"info": info_rows(entry, env), "actions": actions(entry, running, env),
           "notes": notes(entry, env), "note": note(entry, env)}
    if isinstance(env.get("globals"), dict):
        # E41: a global off cannot be overridden per game; the page shows that
        out["globals"] = dict(env["globals"])
    if not entry.installed and _text(entry.detail.get("setup_id")):
        # E105: “Install” instead of “Not installed” opens the wizard with exactly this entry
        out["setupId"] = _text(entry.detail["setup_id"])
    return out
