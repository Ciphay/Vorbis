"""Source "flatpaks" (E140): every installed Flatpak app that does not yet have a fixed tile.

Request 2026-10-29: "I want Bazaar in the pc5 Launcher too; when I install something in it, it should also
appear in the pc5 launcher." Per installation (ctx.flatpak_dirs: /var/lib/flatpak and ~/.local/share/flatpak,
in check mode the dummy tree) only this is read:
  <root>/app/<id>/current/active                         the app is set up (like apps.flatpak_installed)
  <root>/exports/share/applications/<id>.desktop         Name, Comment, Categories, NoDisplay, Terminal, Exec, Icon
  <root>/exports/share/icons/hicolor/<size>/apps/<Icon>.png|.svg   image of the tile
Read-only and blocking (a few stats and one small file per app); never raises.

Skipped: apps without a desktop file, NoDisplay=true, Hidden=true, Terminal=true, Type != Application; everything with a
fixed tile (apps.APPS: YouTube, Kodi, Jellyfin, Moonlight, Discord; Chrome as long as it is the "Browser" tile);
the emulators from the assistant's catalog (they have their hidden entries app:emu-*); Steam as a Flatpak
(the "Steam" tile hands over to Steam itself); own helper Flatpaks (OWN_PREFIXES). Runtimes live under runtime/
and are not read at all.

Classification by Categories: "Game" without "Emulator", without a tool category (NOT_GAMES) and not a known launcher
(LAUNCHERS) → game (kind "game": games row, library, play time, images from the network); AudioVideo, Audio,
Video, Player, TV → media; everything else (emulators too) → apps.

Result: Entry(id="flatpak:<id>", source="flatpak", kind "game" | "app", tags ["apps-row" | "media-row"] for apps,
  detail={"flatpak", "installations": ["user", "system"] (the first one launches), "command": value of --command or "",
          "args": arguments from Exec without field codes, "description": Comment, "categories", "row", "launcher": "flatpak",
          "icon": largest PNG from 256 px, otherwise SVG, otherwise largest PNG, "icon_png": largest PNG, "icon_name", "created"})
"""
from __future__ import annotations

import os
import re
import shlex

from .model import Entry
from .sources import clean_text, sort_title

PREFIX = "flatpak:"
SYSTEM_ROOT = "/var/lib/flatpak"
STEAM = "com.valvesoftware.Steam"
# Own helper Flatpaks of Vorbis OS (none exist yet; they would never get a tile)
OWN_PREFIXES = ("org.couch.", "io.github.pc5launcher.")
# Launchers and tools with the Game category: under "Apps", not as a game
LAUNCHERS = ("net.lutris.Lutris", "com.heroicgameslauncher.hgl", "com.usebottles.bottles", "com.vysp3r.ProtonPlus",
             "net.davidotek.pupgui2", "com.github.Matoking.protontricks")
NOT_GAMES = {"Emulator", "Utility", "System", "Settings", "Development", "PackageManager"}
MEDIA = {"AudioVideo", "Audio", "Video", "Player", "TV"}
APP_ID = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]*(\.[A-Za-z0-9_-]+){2,}$")
_FIELD = re.compile(r"%[a-zA-Z]")
MAX_DESKTOP = 65536
MAX_ARGS = 16


def valid_id(app_id) -> bool:
    return isinstance(app_id, str) and len(app_id) <= 255 and bool(APP_ID.match(app_id))


def installation_kind(ctx, root: str) -> str:
    """"system" for /var/lib/flatpak (and what ctx.flatpak_system_dirs names, tests), otherwise "user"."""
    systems = [SYSTEM_ROOT] + list(getattr(ctx, "flatpak_system_dirs", None) or ())
    real = os.path.realpath(root)
    return "system" if any(real == os.path.realpath(s) for s in systems) else "user"


def roots(ctx) -> list:
    """[(root, "user"|"system")]: the user installation first (flatpak run prefers it over the system's)."""
    found = [(r, installation_kind(ctx, r)) for r in ctx.flatpak_dirs if os.path.isdir(os.path.join(r, "app"))]
    return sorted(found, key=lambda item: item[1] != "user")


def installed_in(ctx, app_id: str) -> list:
    """Installations ("user", "system") in which the app is set up; user first. Only stat."""
    if not valid_id(app_id):
        return []
    return [kind for root, kind in roots(ctx)
            if os.path.isdir(os.path.join(root, "app", app_id, "current", "active"))]


# ---------------------------------------------------------------- Desktop file
def _unescape(value: str) -> str:
    out, i = [], 0
    while i < len(value):
        ch = value[i]
        if ch == "\\" and i + 1 < len(value):
            out.append({"s": " ", "n": " ", "t": " ", "r": "", "\\": "\\"}.get(value[i + 1], value[i + 1]))
            i += 2
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def read_desktop(path: str) -> dict | None:
    """Keys of the [Desktop Entry] group (Name[de] stays a key of its own). None if unreadable."""
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            text = fh.read(MAX_DESKTOP)
    except OSError:
        return None
    out: dict = {}
    group = ""
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("[") and line.endswith("]"):
            group = line[1:-1]
            continue
        if group != "Desktop Entry" or "=" not in line:
            continue
        key, value = line.split("=", 1)
        out.setdefault(key.strip(), _unescape(value.strip()))
    return out if out else None


def localized(data: dict, key: str, lang: str) -> str:
    """Name or Comment in the UI language (de: Name[de_DE], Name[de], otherwise Name)."""
    region = {"de": "de_DE", "en": "en_US"}.get(lang, lang)
    for k in ("%s[%s]" % (key, region), "%s[%s]" % (key, lang), key):
        value = data.get(k)
        if isinstance(value, str) and value.strip():
            return value
    return ""


def _flag(data: dict, key: str) -> bool:
    return str(data.get(key, "")).strip().lower() == "true"


def split_list(value) -> list:
    return [p.strip() for p in str(value or "").split(";") if p.strip()]


def parse_exec(line: str, app_id: str) -> tuple:
    """(--command, arguments) from the Exec line of an exported desktop file:
    "/usr/bin/flatpak run --branch=stable --arch=x86_64 --command=haruna --file-forwarding org.kde.haruna @@u %U @@"
    -> ("haruna", []). Of the switches before the ID only --command counts (never --file-forwarding, E105); after it
    field codes (%U, %f ...) and the @@/@@u markers are dropped. Unreadable -> ("", [])."""
    try:
        tokens = shlex.split(line or "")
    except ValueError:
        return "", []
    if len(tokens) < 3 or os.path.basename(tokens[0]) != "flatpak" or "run" not in tokens:
        return "", []
    at = tokens.index("run") + 1
    command = ""
    while at < len(tokens) and tokens[at] != app_id:
        if tokens[at].startswith("--command="):
            command = tokens[at][len("--command="):]
        at += 1
    if at >= len(tokens):
        return "", []
    if "\0" in command or len(command) > 512 or command.startswith("-"):
        command = ""
    args = [t for t in tokens[at + 1:] if t not in ("@@", "@@u") and not _FIELD.search(t)]
    args = [a.replace("%%", "%") for a in args if "\0" not in a and len(a) < 512][:MAX_ARGS]
    return command, args


def classify(categories, app_id: str = "") -> str:
    """Row by categories: "games" | "media" | "apps" (see above)."""
    cats = set(categories or ())
    if "Game" in cats and not cats & NOT_GAMES and app_id not in LAUNCHERS:
        return "games"
    if cats & MEDIA:
        return "media"
    return "apps"


def find_icons(root: str, name: str) -> tuple:
    """(best image, largest PNG) under <root>/exports/share/icons/hicolor; "" = none. Best: PNG from 256 px,
    otherwise SVG (rendered large), otherwise the largest PNG."""
    base = os.path.join(root, "exports", "share", "icons", "hicolor")
    try:
        sizes = os.listdir(base)
    except OSError:
        return "", ""
    pngs, svg = [], ""
    for size in sizes:
        if size == "scalable":
            for ext in (".svg", ".svgz"):
                path = os.path.join(base, size, "apps", name + ext)
                if not svg and os.path.isfile(path):
                    svg = path
            continue
        m = re.fullmatch(r"(\d+)x(\d+)(@\d+)?", size)
        path = os.path.join(base, size, "apps", name + ".png")
        if m and os.path.isfile(path):
            pngs.append((int(m.group(1)) * (int(m.group(3)[1:]) if m.group(3) else 1), path))
    pngs.sort()
    big = pngs[-1][1] if pngs else ""
    best = big if pngs and pngs[-1][0] >= 256 else (svg or big)
    return best, big


# ---------------------------------------------------------------- Quelle
def _language(ctx) -> str:
    value = getattr(ctx, "language", None)
    if isinstance(value, str) and value:
        return value
    from .. import i18n, setup

    class _Config:
        @staticmethod
        def get(key, default=None):
            return setup.setting(key, default)
    return i18n.language(_Config)


def skipped_ids(ctx) -> set:
    """IDs that get no tile of their own (fixed tiles, catalog emulators, Steam)."""
    from ..setup import catalog
    from . import apps
    out = {a[3] for a in apps.APPS if a[2] == "flatpak" and a[0] != "browser"}
    if apps.browser_app(ctx) == "chrome":
        out.add(apps.CHROME)
    out.update(e["flatpak"] for e in catalog.EMULATORS)
    out.add(STEAM)
    return out


def describe_app(ctx, root: str, app_id: str, lang: str) -> dict | None:
    """What the desktop file says about an app, or None if it gets no tile."""
    data = read_desktop(os.path.join(root, "exports", "share", "applications", app_id + ".desktop"))
    if not data or data.get("Type", "Application") != "Application":
        return None
    if _flag(data, "NoDisplay") or _flag(data, "Hidden") or _flag(data, "Terminal"):
        return None
    title = clean_text(localized(data, "Name", lang))
    if not title:
        return None
    command, args = parse_exec(data.get("Exec", ""), app_id)
    icon_name = str(data.get("Icon") or "").strip()
    if not icon_name.startswith(app_id) or os.sep in icon_name:
        icon_name = app_id                      # Flatpak exports only icons with the ID in front
    icon, icon_png = find_icons(root, icon_name)
    if not icon and icon_name != app_id:
        icon_name = app_id
        icon, icon_png = find_icons(root, app_id)
    categories = split_list(data.get("Categories"))
    return {"title": title, "description": clean_text(localized(data, "Comment", lang)), "command": command,
            "args": args, "categories": categories, "row": classify(categories, app_id), "icon": icon,
            "icon_png": icon_png, "icon_name": icon_name}


def load(ctx) -> list[Entry]:
    """All detected Flatpak apps (see above), by title. Blocking; does not raise."""
    skip = skipped_ids(ctx)
    lang = _language(ctx)
    seen: dict[str, dict] = {}
    for root, kind in roots(ctx):
        try:
            ids = sorted(os.listdir(os.path.join(root, "app")))
        except OSError as e:
            ctx.warn("flatpaks: %s not readable (%s)" % (root, e.strerror or "Error"))
            continue
        for app_id in ids:
            if not valid_id(app_id) or app_id in skip or app_id.startswith(OWN_PREFIXES):
                continue
            active = os.path.join(root, "app", app_id, "current", "active")
            if not os.path.isdir(active):
                continue                        # half removed or just a branch without a selection
            if app_id in seen:
                seen[app_id]["installations"].append(kind)
                continue
            info = describe_app(ctx, root, app_id, lang)
            if info is None:
                seen[app_id] = {"installations": [kind], "skip": True}
                continue
            try:
                info["created"] = os.stat(active).st_mtime
            except OSError:
                info["created"] = None
            info["installations"] = [kind]
            seen[app_id] = info
    out = []
    for app_id, info in seen.items():
        if info.get("skip"):
            continue
        game = info["row"] == "games"
        detail = {"flatpak": app_id, "launcher": "flatpak", "installations": info["installations"],
                  "command": info["command"], "args": info["args"], "description": info["description"],
                  "categories": info["categories"], "row": info["row"], "icon": info["icon"],
                  "icon_png": info["icon_png"], "icon_name": info["icon_name"], "created": info["created"]}
        out.append(Entry(id=PREFIX + app_id, title=info["title"], kind="game" if game else "app", source="flatpak",
                         badge="FLATPAK" if game else "", sort_title=sort_title(info["title"]), available=True,
                         installed=True, tags=[] if game else [info["row"] + "-row"], detail=detail))
    out.sort(key=lambda e: (e.sort_title, e.id))
    return out
