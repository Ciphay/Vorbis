"""The fixed apps: YouTube, Kodi, Jellyfin, Moonlight, browser, desktop, EmuDeck, Claude Code, Discord (E139), Bazaar
(E140), the emulators themselves (blueprint 4.8, E14, E15, E72, E105; 06) and the detected Flatpaks (flatpak:<id>, E140).

app:steam does not belong here: Steam is a handover that the core handles itself.

Blocking: before starting, the browser queries "flatpak ps" via ctx.run_read (is Chrome
already running elsewhere?). Everything else is a few stat calls.
"""
from __future__ import annotations

import os
import time

from . import flatpak
from .spec import LaunchError, LaunchSpec, pad_mode

YOUTUBE = "rocks.shy.VacuumTube"
KODI = "tv.kodi.Kodi"
CHROME = "com.google.Chrome"
JELLYFIN = "org.jellyfin.JellyfinDesktop"
MOONLIGHT = "com.moonlight_stream.Moonlight"
DISCORD = "com.discordapp.Discord"      # E139 (= discord.FLATPAK)
EMU_PREFIX = "app:emu-"
FLATPAK_PREFIX = "flatpak:"            # E140: = library.flatpaks.PREFIX

TEXT_CHROME_RUNNING = ("Chrome is already running somewhere else, for example on the desktop. Close it there, then"
                       " open the browser again.")
TEXT_KODI_MISSING = "Kodi isn't installed."
TEXT_UNKNOWN_APP = "This app can't be started here."


def browser_scale(width: int, height: int) -> str:
    """--force-device-scale-factor: 1 up to 1080p, 1.5 up to below 2160p, 2 from 2160p."""
    if height <= 1080:
        return "1"
    if height < 2160:
        return "1.5"
    return "2"


def _screen(ctx) -> tuple:
    try:
        width, height = ctx.screen_size() if callable(ctx.screen_size) else ctx.screen_size
        width, height = int(width), int(height)
    except Exception:                      # the snapshot comes from outside (wiring_launch, E99)
        width, height = 0, 0
    if width < 320 or height < 240:
        width, height = 1920, 1080
    return width, height


def _youtube(entry, ctx, check: bool) -> LaunchSpec:
    # Do not export SteamOS=1 with SteamGamepadUI=1: VacuumTube would think it was started by Steam,
    # would only take Steam's virtual pad and would append --no-sandbox (06 2.1)
    # mouse="keys": couch translates the pad into arrow keys, Enter, Escape (padmouse.KEYS_TV). VacuumTube's
    # own pad polling (Gamepad API at frame rate) did not arrive in Game Mode, keys via XTEST did
    # (verified on the TV 2026-10-15). Mouse mode can still be chosen in the Control Center.
    spec = flatpak.build(entry, ctx, YOUTUBE, ("--fullscreen",), kind="media", label="YouTube",
                         unset=("SteamOS", "SteamGamepadUI"), mouse="keys", check=check)
    # Otherwise VacuumTube also reads the pad itself: every direction arrived twice (2026-10-15)
    spec.prelaunch = [[ctx.bin("couch-vacuumtube-prep")]]
    return spec


# File that the next Kodi session plays (file explorer, E62): id -> (path, time).
# Valid for OPEN_TTL seconds; do not delete on read, otherwise the pre-check alone would consume it
PENDING_OPEN: dict = {}
OPEN_TTL = 30.0


def _kodi(entry, ctx, check: bool) -> LaunchSpec:
    if check and not flatpak.is_installed(KODI, ctx):
        raise LaunchError(TEXT_KODI_MISSING, "Flatpak %s is missing" % KODI, reason="not-installed")
    # Without --standalone: Kodi is one program among many, "Quit" should lead to the home screen
    # and not shut down the machine (06 1.2)
    args = ["-fs", "--windowing=x11"]
    path, when, *_rest = PENDING_OPEN.get(str(entry.id), ("", 0.0))
    if path and time.monotonic() - when < OPEN_TTL and os.path.isfile(path) and not path.startswith("-"):
        args.append(path)
    return flatpak.build(entry, ctx, KODI, tuple(args), kind="media", label="Kodi", check=False)


def browser_args(ctx) -> list:
    width, height = _screen(ctx)
    args = [
        "--window-position=0,0",
        "--window-size=%d,%d" % (width, height),
        "--force-device-scale-factor=%s" % browser_scale(width, height),
        "--no-first-run",
        "--no-default-browser-check",
        # If Chrome does not react to the request (couch-flatpak-stop), SIGKILL follows after the
        # grace period; without the switch it then asks on the next start whether the pages
        # should be restored (E29)
        "--hide-crash-restore-bubble",
    ]
    url = str(ctx.config.get("browser.home", "") or "").strip()
    if url and not url.startswith("-"):    # never pass on to Chrome as a switch
        args.append(url)
    return args


def _lang(ctx) -> str:
    from .. import i18n
    return i18n.language(getattr(ctx, "config", None))


def _browser(entry, ctx, check: bool) -> LaunchSpec:
    """Console browser (E59, request 2026-10-18: "a browser optimized for a game console
    ... The current one is simply Chrome in desktop mode"). Chrome stays with browser.app="chrome"."""
    if str(ctx.config.get("browser.app", "couch") or "couch") == "chrome":
        return _chrome(entry, ctx, check)
    width, height = _screen(ctx)
    env = {"COUCH_BROWSER_SCALE": "2" if height >= 2000 else "1", "COUCH_LANG": _lang(ctx),
           "COUCH_BROWSER_DOWNLOADS": os.path.join(ctx.state_dir, "downloads.json")}
    for key, name in (("browser.home", "COUCH_BROWSER_HOME"), ("browser.search", "COUCH_BROWSER_SEARCH")):
        value = str(ctx.config.get(key, "") or "").strip()
        if value:
            env[name] = value
    url, when, *rest = PENDING_OPEN.get(str(entry.id), ("", 0.0))
    if url and time.monotonic() - when < OPEN_TTL and url.startswith("https://"):
        env["COUCH_BROWSER_OPEN"] = url           # Store (E68): Kaufen, Anmelden
        if rest and rest[0]:
            env["COUCH_BROWSER_CLOSE_AFTER"] = str(rest[0])   # close after login (E69)
    exe = ctx.bin("couch-browser")
    if check and not os.access(exe, os.X_OK):
        raise LaunchError("The console's browser is missing in this version.", exe, reason="not-installed")
    return LaunchSpec(entry_id=entry.id, argv=[exe], env=env, cwd=ctx.home, kind="browser", freeze=False,
                      mouse=True, title=entry.title)


def _chrome(entry, ctx, check: bool) -> LaunchSpec:
    spec = flatpak.build(entry, ctx, CHROME, browser_args(ctx), kind="browser", label="Chrome",
                         mouse=True, check=check)
    if check:
        # Chrome uses the user's normal profile, and a profile tolerates only one instance: if
        # Chrome is already running (e.g. in the nested desktop), the new window would open there and
        # the tile would seem dead (critique finding 15)
        instances = flatpak.running(ctx, CHROME)
        if instances:
            raise LaunchError(TEXT_CHROME_RUNNING, "Instances: %s"
                              % ", ".join(r["instance"] for r in instances), reason="already-running")
    return spec


def desktop_stop_argv(ctx) -> list:
    """Command for LaunchSpec.polite_stop of the desktop. Return values of couch-desktop --logout:
    0 = Plasma logged out (or the logout is in progress), 3 = no own session found (then
    SIGTERM to the main child is enough), 1 = the call failed, 2 = call error."""
    return [ctx.bin("couch-desktop"), "--logout"]


def _desktop(entry, ctx, check: bool) -> LaunchSpec:
    script = ctx.bin("couch-desktop")
    if check:
        if not os.path.isfile(script) or not os.access(script, os.X_OK):
            raise LaunchError("The desktop can't start: the start script is missing.", script,
                              reason="not-installed")
        if not ctx.which("startplasma-wayland"):
            raise LaunchError("The desktop can't start: Plasma wasn't found.",
                              reason="not-installed")
    return LaunchSpec(
        entry_id=entry.id,
        argv=[script],
        # A nested compositor runs only here: Gamescope's Vulkan layer would find no
        # Gamescope surface in it and trigger an avalanche of zenity processes (06 7.2)
        env={"DISABLE_GAMESCOPE_WSI": "1"},
        unset=["ENABLE_GAMESCOPE_WSI"],
        cwd=ctx.home,
        kind="desktop",
        freeze=False,
        mouse=True,
        # Log Plasma out via the bus of its own session (E29); a SIGTERM to the script
        # would let its cleanup run while Plasma is still alive
        polite_stop=desktop_stop_argv(ctx),
        title=entry.title,
    )


def _emudeck(entry, ctx, check: bool) -> LaunchSpec:
    image = os.path.join(ctx.home, "Applications", "EmuDeck.AppImage")
    if check and (not os.path.isfile(image) or not os.access(image, os.X_OK)):
        raise LaunchError("EmuDeck isn't installed.", image, reason="not-installed")
    return LaunchSpec(
        entry_id=entry.id,
        argv=[image],
        env={},
        unset=[],
        cwd=ctx.home,
        kind="tool",
        freeze=False,
        mouse=True,
        polite_stop=None,
        title=entry.title,
    )


def _claude(entry, ctx, check: bool) -> LaunchSpec:
    """Terminal for Claude Code (E72, request 2026-10-19: "... so that I don't always have to go to the desktop
    to open the terminal there. Adapted to the controller"). The pad arrives as fixed keys
    (padmouse, profile "term"); what they do is decided by the terminal's page."""
    exe = ctx.bin("couch-terminal")
    if check and not os.access(exe, os.X_OK):
        raise LaunchError("The terminal is missing in this version.", exe, reason="not-installed")
    _width, height = _screen(ctx)
    return LaunchSpec(entry_id=entry.id, argv=[exe], env={"COUCH_TERM_SCALE": "2" if height >= 2000 else "1",
                                                                    "COUCH_LANG": _lang(ctx)},
                      cwd=ctx.home, kind="tool", freeze=False, mouse="term", title=entry.title)


def _jellyfin(entry, ctx, check: bool) -> LaunchSpec:
    """E105: Jellyfin Desktop, with the pad as a mouse (own pad polling unconfirmed), never paused."""
    return flatpak.build(entry, ctx, JELLYFIN, (), kind="media", label="Jellyfin", mouse=True, check=check)


def _moonlight(entry, ctx, check: bool) -> LaunchSpec:
    """E105: Moonlight streams games from another PC; pad as a mouse for the menus, never paused."""
    return flatpak.build(entry, ctx, MOONLIGHT, (), kind="media", label="Moonlight", mouse=True, check=check)


def _discord(entry, ctx, check: bool) -> LaunchSpec:
    """E139: the official Discord client (Flatpak), with the pad as a mouse, never paused: voice chat keeps running
    while a game is in front. In the background wiring_discord starts it via Shell.launch_background
    (discord.BACKGROUND_ARGS); via the tile without extras. With “Messages as notifications”
    couch-discord-prep first allows its sandbox the notification service (otherwise it sends none in this session)."""
    from .. import discord
    spec = flatpak.build(entry, ctx, DISCORD, (), kind="tool", label="Discord", mouse=True, check=check)
    if discord.flag(ctx.config, "discord.notify"):
        spec.prelaunch = [[ctx.bin("couch-discord-prep")]]
    return spec


def _bazaar(entry, ctx, check: bool) -> LaunchSpec:
    """E140: Bazaar, the system's Flathub store (request 2026-10-29: "I'd like Bazaar in the pc5 Launcher too"). Like
    the desktop file bazaar-daemon (opens the window as a child; this way both belong to our own reaper), otherwise bazaar.
    Pad as a mouse, never paused: an installation would otherwise not continue while the home screen is in front. GTK 4 should
    use X11 (the games' Xwayland); the AppManager removes WAYLAND_DISPLAY anyway."""
    from ..library import apps as lib_apps
    exe = lib_apps.bazaar_program(ctx)
    if exe is None:
        if check:
            raise LaunchError("The App Store (Bazaar) is not installed.", "neither bazaar-daemon nor bazaar in PATH",
                              reason="not-installed")
        exe = lib_apps.BAZAAR[0]
    return LaunchSpec(entry_id=entry.id, argv=[exe], env={"GDK_BACKEND": "x11"}, cwd=ctx.home, kind="tool",
                      freeze=False, mouse=True, title=entry.title)


def _detected(entry, ctx, check: bool) -> LaunchSpec:
    """E140: a detected Flatpak (library/flatpaks.py) with --command and arguments from its desktop file.
    Games like other Linux games (paused, the pad as a controller or per "Controller" of the game settings),
    apps with the pad as a mouse and never paused like the fixed apps. Chrome gets the browser's switches."""
    from ..library import flatpaks
    d = entry.detail if isinstance(entry.detail, dict) else {}
    app_id = str(d.get("flatpak") or "")
    if not flatpaks.valid_id(app_id) or str(entry.id) != FLATPAK_PREFIX + app_id:
        raise LaunchError(TEXT_UNKNOWN_APP, "no Flatpak ID for %s" % entry.id, reason="no-launcher")
    if app_id == CHROME:
        return _chrome(entry, ctx, check)
    command = d.get("command") if isinstance(d.get("command"), str) else ""
    args = [str(a) for a in d.get("args") or () if isinstance(a, str)] if isinstance(d.get("args"), list) else []
    extra = ("--command=" + command,) if command and not command.startswith("-") else ()
    if entry.kind == "game":
        return flatpak.build(entry, ctx, app_id, args, kind="game", label=entry.title, freeze=True,
                             mouse=pad_mode(entry), check=check, flatpak_args=extra)
    kind = "media" if d.get("row") == "media" else "tool"
    return flatpak.build(entry, ctx, app_id, args, kind=kind, label=entry.title, mouse=True, check=check,
                         flatpak_args=extra)


def _emulator_app(entry, ctx, check: bool) -> LaunchSpec:
    """E105: an emulator itself (Settings › Games › Emulators › "Open <Name>"): for cores, BIOS and
    settings, with the pad as a mouse, never paused. Only Flatpaks from the setup assistant's catalog."""
    from ..setup import catalog
    emu = catalog.emulator(str(entry.id)[len(EMU_PREFIX):])
    if emu is None:
        raise LaunchError(TEXT_UNKNOWN_APP, "no emulator for %s" % entry.id, reason="no-launcher")
    return flatpak.build(entry, ctx, emu["flatpak"], (), kind="tool", label=emu["title"], mouse=True, check=check)


_APPS = {
    "app:youtube": _youtube,
    "app:kodi": _kodi,
    "app:jellyfin": _jellyfin,
    "app:moonlight": _moonlight,
    "app:browser": _browser,
    "app:desktop": _desktop,
    "app:emudeck": _emudeck,
    "app:claude": _claude,
    "app:discord": _discord,
    "app:bazaar": _bazaar,
}


def build(entry, ctx, *, check: bool = True) -> LaunchSpec:
    """Entry of the source "app" or "flatpak" -> LaunchSpec. Media, browser, desktop, EmuDeck and Bazaar are never
    paused (freeze=False), detected Flatpak games are."""
    fn = _APPS.get(str(entry.id)) or (_emulator_app if str(entry.id).startswith(EMU_PREFIX) else None) \
        or (_detected if str(entry.id).startswith(FLATPAK_PREFIX) else None)
    if fn is None:
        raise LaunchError(TEXT_UNKNOWN_APP, "no launcher for %s" % entry.id, reason="no-launcher")
    return fn(entry, ctx, check)


def preflight(entry, ctx) -> list:
    """Like build(check=True); apps have no hints, only hard errors."""
    build(entry, ctx, check=True)
    return []
