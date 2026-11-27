"""Source "app": the console's fixed programs (tabs "Apps" and "Media", E140; Steam is under "Games").

Read-only, blocking. Normally only a few directory lookups; ``flatpak info <id>``
via ctx.run_read is only asked if none of the Flatpak folders exists (unusual installation).

Order and IDs are fixed (the order is the default of the rows in the Home, E140):
  app:bazaar     App Store  Bazaar, the system's Flathub store (/usr/bin/bazaar-daemon or bazaar, E140) – only if present
  app:browser    Browser    the console's browser (<app>/bin/couch-browser, E59), as long as browser.app
                            is "couch" (then always installed); with "chrome" the Flatpak com.google.Chrome
  app:desktop    Desktop    <app>/bin/couch-desktop – only if startplasma-wayland exists (E105)
  app:claude     Claude Code  <app>/bin/couch-terminal (E72) – only if claude is in PATH or in ~/.local/bin
  app:discord    Discord    Flatpak com.discordapp.Discord (E139) – only with discord.enabled and only if installed
  app:emudeck    EmuDeck    ~/Applications/EmuDeck.AppImage – only in the list if the file exists
  app:youtube    YouTube    Flatpak rocks.shy.VacuumTube
  app:kodi       Kodi       Flatpak tv.kodi.Kodi
  app:jellyfin   Jellyfin   Flatpak org.jellyfin.JellyfinDesktop – only if installed (E105)
  app:moonlight  Moonlight  Flatpak com.moonlight_stream.Moonlight – only if installed (E105)
Behind them, hidden: app:emu-<catalog-id> for each installed emulator from the wizard's
catalog (E105). They appear nowhere as a tile; "Open <Name>" under Settings › Games ›
Emulators starts them the normal way (mouse mode, for cores, BIOS and settings).

E140: Every fixed app carries the tag of its Home row (ROWS): "games-row" (Steam), "apps-row" or "media-row".
The page sorts only by that; there is no list of names there. Further Flatpaks are read by library/flatpaks.py.

Ergebnis: Entry(kind="app", source="app", badge="", installed, available=installed,
  detail={"app": "youtube", "launcher": "flatpak"|"script"|"appimage"|"browser"|"program",
          "flatpak": "<id>" or "path": "<path>", "description": "<German sentence>",
          "hint": “Kodi isn't installed.” (only when installed=False),
          "setup_id": "<catalog-id>" (only missing YouTube/Kodi: “Install” opens the wizard)})
Missing apps with setup_id additionally carry the tag "setup:<catalog-id>" (tags go to the page).
"""
from __future__ import annotations

import os
import shutil

from .model import Entry
from .sources import sort_title

# (id, title, kind, target, description). library/steam.py, settings/system.py and wiring_settings.py
# read only the first four fields of it (links to own apps, names for updates). The tile
# "Browser" is listed here with the Chrome Flatpak; as long as browser.app is "couch", the own browser starts.
# E140: order as in the Home: "Apps" (Bazaar first), then "Media"; "Files" is placed by the page behind the browser.
APPS = (
    ("bazaar", "App Store", "program", "bazaar", "Install and update apps and games from Flathub (Bazaar)."),
    ("browser", "Browser", "flatpak", "com.google.Chrome", "Google Chrome, operated with the controller as a mouse."),
    ("desktop", "Desktop", "script", "bin/couch-desktop", "The KDE desktop, using the controller as a mouse."),
    ("claude", "Claude Code", "script", "bin/couch-terminal", "Claude Code in a terminal, operated with the controller."),
    ("discord", "Discord", "flatpak", "com.discordapp.Discord",
     "Messages and voice chat with friends; keeps running in the background if you like."),
    ("emudeck", "EmuDeck", "appimage", "Applications/EmuDeck.AppImage", "Set up and manage emulators."),
    ("youtube", "YouTube", "flatpak", "rocks.shy.VacuumTube", "YouTube in its TV view."),
    ("kodi", "Kodi", "flatpak", "tv.kodi.Kodi", "Media center for movies, shows and music."),
    ("jellyfin", "Jellyfin", "flatpak", "org.jellyfin.JellyfinDesktop",
     "Movies and shows from your own Jellyfin server."),
    ("moonlight", "Moonlight", "flatpak", "com.moonlight_stream.Moonlight",
     "Stream games from another PC to this TV."),
)
# E140: row in the Home per fixed app (tag "<row>-row"); what is missing here is under "Apps"
ROWS = {"steam": "games", "youtube": "media", "kodi": "media", "jellyfin": "media", "moonlight": "media"}
# Bazaar (E140): system program (RPM on Bazzite). The desktop file entry starts bazaar-daemon, which
# opens the window as a child process; if that is missing, the program itself. Icon from /usr/share/icons (read only)
BAZAAR = ("bazaar-daemon", "bazaar")
BAZAAR_ICON = "io.github.kolunmi.Bazaar"
CHROME = "com.google.Chrome"
OWN_BROWSER = ("bin/couch-browser", "The console's browser, operated with the controller.")
# E105: tiles that appear only if present; missing ones with a catalog id show "Install"
ONLY_INSTALLED = ("bazaar", "jellyfin", "moonlight", "desktop", "emudeck", "claude", "discord")
# E139: tiles that appear only with their switch (off: no entry, even if the program is installed)
SWITCHED = {"discord": "discord.enabled"}
SETUP_IDS = {"youtube": "youtube", "kodi": "kodi"}


def flatpak_installed(ctx, app_id: str) -> bool:
    """Is the Flatpak set up? First the folders (fast), if necessary ``flatpak info``. Blocking."""
    roots = [d for d in ctx.flatpak_dirs if os.path.isdir(os.path.join(d, "app"))]
    for root in roots:
        # current -> <arch>/<branch>, inside it active -> <commit>; a half-removed Flatpak lacks that
        if os.path.isdir(os.path.join(root, "app", app_id, "current", "active")):
            return True
    if roots:
        return False
    try:
        code, _out, _err = ctx.run_read(["flatpak", "info", app_id], timeout=10)
    except Exception:
        return False
    return code == 0


def browser_app(ctx) -> str:
    """browser.app: "couch" (default) or "chrome"; overridable on the context (tests)."""
    value = getattr(ctx, "browser_app", None)
    if not isinstance(value, str):
        from .. import setup
        value = setup.text("browser.app") or "couch"
    return "chrome" if value == "chrome" else "couch"


def _which(ctx, name: str) -> str | None:
    fn = getattr(ctx, "which", None)
    return (fn if callable(fn) else shutil.which)(name)


def has_claude(ctx) -> bool:
    if _which(ctx, "claude"):
        return True
    own = os.path.join(ctx.home, ".local/bin/claude")
    return os.path.isfile(own) and os.access(own, os.X_OK)


def has_plasma(ctx) -> bool:
    return bool(_which(ctx, "startplasma-wayland"))


def bazaar_program(ctx) -> str | None:
    """E140: Path of bazaar-daemon, otherwise bazaar, otherwise None (controllable via ctx.which in dry-run mode)."""
    for name in BAZAAR:
        found = _which(ctx, name)
        if found:
            return found
    return None


def row_tag(key: str) -> str:
    """E140: Home row tag for a fixed app ("games-row", "apps-row", "media-row")."""
    return ROWS.get(key, "apps") + "-row"


def switched_on(ctx, key: str) -> bool:
    """E139: Is the switch of an app from SWITCHED on? Overridable on the context (ctx.switches, tests), otherwise the
    setting via setup.flag (bound config or settings.json)."""
    setting = SWITCHED.get(key)
    if setting is None:
        return True
    switches = getattr(ctx, "switches", None)
    if isinstance(switches, dict) and setting in switches:
        return switches[setting] is True
    from .. import setup
    return setup.flag(setting, False)


def load(ctx) -> list[Entry]:
    """The fixed apps with installed/available. Blocking; does not raise."""
    out = []
    for key, title, launcher, target, description in APPS:
        if not switched_on(ctx, key):
            continue                             # E139: switched off, there is no tile
        if key == "browser" and browser_app(ctx) != "chrome":
            launcher, (target, description) = "browser", OWN_BROWSER      # E59: the console's browser
        detail = {"app": key, "launcher": launcher, "description": description}
        if launcher == "flatpak":
            detail["flatpak"] = target
            installed = flatpak_installed(ctx, target)
        elif launcher == "program":
            detail["path"] = bazaar_program(ctx) or ""
            detail["icon_name"] = BAZAAR_ICON
            installed = bool(detail["path"])
        elif launcher in ("script", "browser"):
            # The script belongs to the own release; whether it is there is checked by the starter (LaunchError).
            detail["path"] = os.path.join(ctx.app_dir, target)
            installed = (key != "desktop" or has_plasma(ctx)) and (key != "claude" or has_claude(ctx))
        else:
            detail["path"] = os.path.join(ctx.home, target)
            installed = os.path.isfile(detail["path"])
        if not installed and key in ONLY_INSTALLED:
            continue                             # appears only if it is set up
        tags = [row_tag(key)]
        if not installed:
            detail["hint"] = "%s isn't installed." % title
            if key in SETUP_IDS:
                detail["setup_id"] = SETUP_IDS[key]
                tags.append("setup:" + SETUP_IDS[key])
        out.append(Entry(id="app:" + key, title=title, kind="app", source="app", badge="",
                         sort_title=sort_title(title), available=installed, installed=installed,
                         tags=tags, detail=detail))
    out.extend(emulator_apps(ctx))
    return out


def emulator_apps(ctx) -> list[Entry]:
    """Hidden entries app:emu-<id> of the installed emulators (E105, see above)."""
    from ..setup import catalog
    out = []
    roots = [d for d in ctx.flatpak_dirs if os.path.isdir(os.path.join(d, "app"))]
    for emu in catalog.EMULATORS:
        if not any(os.path.isdir(os.path.join(r, "app", emu["flatpak"], "current", "active")) for r in roots):
            continue
        out.append(Entry(id="app:emu-" + emu["id"], title=emu["title"], kind="app", source="app", badge="",
                         sort_title=sort_title(emu["title"]), hidden=True,
                         detail={"app": "emu-" + emu["id"], "launcher": "flatpak", "flatpak": emu["flatpak"],
                                 "description": "Emulator for cores, BIOS and settings, operated with the "
                                                "controller as a mouse.", "emulator": emu["id"]}))
    return out
