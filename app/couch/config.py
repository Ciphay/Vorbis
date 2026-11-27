"""Settings in settings.json: flat, keys with dots ("audio.ui_volume").

Only what someone has set is stored; everything else comes from the DEFAULTS table.
Writing is atomic. A broken file is set aside and the app starts with defaults:
the Home must come up even with wrecked settings.
"""
from __future__ import annotations

import copy
import json
import threading
import time
from typing import Any, Callable

from . import jsontext, log, paths, system

_log = log.get("config")

# Defaults; the names per blueprint E22: ONE table, every key exactly once. The settings
# sections additionally keep their defaults as DEFAULTS in their module (so that they also
# run without the core); tests/wiring/settings checks that both match. Whoever builds a
# component registers its keys with add_defaults(); what is written here wins.
# The names from before that time no longer exist (tests/wiring/settings/test_keys.py looks for them).
DEFAULTS: dict[str, Any] = {
    # --- UI (sent as sys.state.ui to the page, which evaluates them)
    "ui.reduce_motion": False,
    "ui.clock_24h": True,
    "ui.scale": 1.0,                   # Text size: 1.0 | 1.1 | 1.2
    "ui.live_background": True,        # animated Home background (E33)
    "ui.language": "",                 # "de" | "en"; empty = follow the system language (i18n.language, 2026-10-25)
    "ui.intro": True,                  # startup animation with sound when the Home starts (E92)
    "ui.intro_style": "own",           # E130: "own" own animation | "video" video from steamdeckrepo.com (wiring_videos)
    "ui.suspend_video": "off",         # E130: "off" | "video": short video before sleep mode is chosen
    "ui.theme": "",                    # Theme (E113): "" default | built-in ID | "file:<name>" (themes.py)
    # Home background (E121, gallery.py): "game" game images | "image" own image | "slideshow" slideshow
    "ui.background": "game",
    "ui.background_image": "",         # path of the own image (screenshots or Pictures › Backgrounds)
    "ui.background_slides": "all",     # slideshow from "all" | "wallpapers" | "screenshots"
    "ui.background_interval": 60,      # seconds per slideshow image: 30 | 60 | 300 | 900
    # Widget bar in the Home (E126, wiring_widgets.py; Settings › Home screen › Widgets), one switch per widget
    "ui.widget_storage": True,         # free space of the games disk
    "ui.widget_trophies": True,        # trophies total (E124)
    "ui.widget_deals": True,           # wishlist deals (E122)
    "ui.widget_recent": True,          # recently played
    # --- Sound
    "audio.ui_sounds": True,
    "audio.ui_volume": 0.6,            # fraction 0..1
    # UI sound pack: "couch" (own sounds) | "vorbis" (web/sounds/vorbis, E58; only if the
    # folder exists, never in the package). E104: default "couch" instead of "vorbis"
    "audio.ui_pack": "couch",
    "audio.sink": "",                  # "" = TV as soon as it is there; otherwise name of the chosen sink
    "audio.controller_mic": False,     # the controller's microphone becomes the input as soon as it is there (E75; GuliKit dongle: silence only)
    "audio.controller_output": False,  # sound and vibration via the controller's audio output (E75; off = WirePlumber rule)
    # --- Notifications (notify.py)
    "notify.popups": True,             # show notifications (otherwise only in the list)
    "notify.in_game": True,            # also show while a game or an app is in front
    "notify.battery": True,            # battery warning of the controller
    "notify.seconds": 5,
    "notify.weekly": True,             # E108: weekly review „Deine Woche …“ on Mondays
    "notify.wishlist": True,           # E122: report new Steam wishlist deals once a day (wiring_wishlist)
    # --- Self-update (E116, selfupdate.py)
    "update.check": True,              # once a day ask GitHub for a new version and report it
    # --- Shell
    "shell.launch_timeout": 90,        # seconds until "no picture" (blueprint 4.5)
    "shell.resume_delay_ms": 150,      # wait after a neutral pad before a game continues
    # --- Games and launchers
    "games.freeze": False,             # removed (2026-11-20): games are never paused (Shell._may_freeze)
    "games.fsr4": True,                # FSR 4 for Proton launches; can be switched off per game
    "games.hdr": True,                 # DXVK_HDR, as long as the session outputs HDR
    "games.pad_auto": True,            # controller per game as Xbox pad or direct (E74, launch/proton.controller)
    "games.trailers": False,           # E123 (off by default: no background videos): Steam trailer muted behind the Hub when the selection rests (sys.state.trailers)
    "games.music": False,              # E123: game music in the Home, the sound of the same trailer, quiet (sys.state.game_music)
    "games.proton": "",                # "" = automatic (wiring_settings.resolve_proton)
    "games.prefix_root": "",           # "" = ~/Games/prefixes/couch
    "games.locale": "",                # "" = set nothing
    "saves.auto": True,                # back up saves automatically after every play session (E99, wiring_saves)
    "saves.keep": 5,                   # this many automatic backups per game are kept: 5 | 10 | 20
    "browser.home": "",                # browser start page, "" = the own one (tiles)
    "browser.app": "couch",            # "couch" = the console's browser (E59) | "chrome" = Chrome as before
    "browser.search": "",              # search address with %s, "" = Google
    # --- Library and images
    "library.fetch_art": True,         # load covers and backgrounds from the network in the background (E34)
    "library.sgdb_key": "",            # own SteamGridDB key; never appears in the log
    "library.games_disk": "",          # E104: games location; "" = automatic (paths.games_disk: existing
                                       # /run/media/<user>/Spiele, new ~/Games)
    "library.roms": True,              # E105: read ROM folders without Steam ROM Manager (source "rom");
                                       # for existing installs portable.migrate sets False once
    # --- Emulators (E105)
    "emu.root": "",                    # emulator folder; "" = EmuDeck folder (emulationPath), otherwise <games location>/Emulation
    # --- Discord (E139, wiring_discord.py; Settings › Apps › Discord). Without discord.enabled none of the others has any effect
    "discord.enabled": False,          # use Discord: tile, icon in the Control Center, background start, notifications
    "discord.autostart": True,         # start in the background with the session (--start-minimized)
    "discord.notify": True,            # messages from Discord as a notification (read on the session bus)
    "discord.presence": True,          # "Now playing …" via Discord's local RPC interface
    "discord.app_id": "",              # Application ID from the Discord Developer Portal; "" = no display
    # --- TV (E142, wiring_tv.py; Settings › Screen and video › Control TV). Without tv.enabled none
    "tv.enabled": False,               # control the TV (Google TV / Android TV over the home network)
    "tv.off_with_pc": "never",         # on sleep mode and shutdown: never | pc (only if it shows the PC) | always
    "tv.wake_with_pc": False,          # on wake-up and after the PC is switched on: TV on, switch to the PC
    # --- Apps (E141, wiring_apps.py; Settings › Apps)
    "claude.autostart": False,         # Claude Code in the background after startup, with the last conversation (continue)
    # --- Store
    "store.itch_client_id": "",        # itch.io (E100): public ID of the own OAuth app, 32 hex characters, not a secret
    # --- Archive installer
    "install.games_root": "",          # "" = the games disk
    "install.reserve_gib": 5,
    "install.trash_days": 14,
    # --- Idle (idle.py): minutes without controller input, 0 = never
    "ui.saver_after": 10,              # screensaver in the Home and in games
    "power.sleep_after": 60,           # sleep mode in the Home and in games
    "power.sleep_after_media": 180,    # sleep mode while YouTube, Kodi or the browser is in front
    # --- Input (input/service.py)
    "input.idle_off_minutes": 0,       # 0 = never; otherwise the Home disconnects an unused Bluetooth pad
    "input.rumble": True,
    "input.cable_pair": True,          # USB DualSense pairs itself via Bluetooth with this PC (E78)
    "input.bt_adapter": "",            # address of the Bluetooth adapter; "" = the one with a paired controller
    "input.capture_button": "ps-create",   # screenshot: "ps-create" (hold PS + Create) | "create" (capture.py)
    "input.lightbar": {"color": "blue", "brightness": 100},     # shape of the “Accessories” (accessories) section
    "input.ps_long_ms": 800,           # PS long press
    "input.ps_quit_ms": 3000,          # PS + Options until closing
    "input.mouse_speed": 1.0,          # factor 0.25 … 4 for mouse mode
    # --- Display (settings/display.py, gs/focus.py)
    "display.game_resolution": "native",
    "display.scaling_filter": "linear",
    "display.overlay_blur": True,      # blur behind the active overlay
    "display.force_composition": False,  # force composition, for Sunshine streaming (0.3.2)
    "display.hdr": False,
    "display.hdr_confirmed": False,    # HDR was confirmed once on screen (E12)
    "display.sdr_brightness": 200,     # Nits
    "display.vrr": False,
    "display.area_scale": 100,         # display area: percent of the screen area for Home and overlay (90..100)
    # --- Performance (perf.py)
    "perf.overlay": "off",
    "perf.font_scale": "auto",
    "perf.fps_limit": 0,               # only divisors of the refresh rate, only while an app is in front (E23)
}


class Config:
    def __init__(self, path: str | None = None, defaults: dict[str, Any] | None = None,
                 writer: Any = None):
        self.path = path or paths.settings_file()
        # writer (system.WriteBehind): the Home writes the file in its own thread so that
        # the fsync never holds up the main loop. Without writer it is written immediately (tests).
        self._writer = writer
        self._defaults = dict(DEFAULTS if defaults is None else defaults)
        self._values: dict[str, Any] = {}
        self._observers: list[tuple[str, Callable[[str, Any], None]]] = []
        self._lock = threading.RLock()
        self.broken_copy: str | None = None      # path of the backup, if the file was broken
        # The file was there at startup but not readable (permissions, disk error): then the
        # defaults apply only in memory and nothing is ever saved. Otherwise the first save would replace
        # the user's settings with the defaults without a backup.
        self.read_failed = False
        self._refused_logged = False
        self._load()

    # ------------------------------------------------------------ load / save
    def _load(self) -> None:
        try:
            with open(self.path, "rb") as f:
                blob = f.read()
        except FileNotFoundError:
            return
        except OSError as e:
            self.read_failed = True
            _log.error("Settings not readable (%s): defaults apply only until restart, "
                       "the file stays unchanged", e)
            return
        raw, bad_bytes = decode_lenient(blob)
        try:
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise ValueError("top level is not an object")
        except (ValueError, RecursionError) as e:
            self._keep_broken(blob)
            _log.error("Settings broken (%s); backup: %s; starting with defaults",
                       e, self.broken_copy)
            return
        if bad_bytes:
            # Single bytes are not UTF-8 (disk error, edited with Latin-1): the rest
            # still applies, the original stays around as a backup
            self._keep_broken(blob)
            _log.error("Settings contain invalid characters; backup: %s", self.broken_copy)
        self._values = {str(k): v for k, v in data.items()}

    def _keep_broken(self, blob: bytes) -> None:
        self.broken_copy = "%s.broken-%s" % (self.path, time.strftime("%Y%m%d-%H%M%S"))
        try:
            system.write_atomic(self.broken_copy, blob)
        except OSError:
            self.broken_copy = None

    def _save(self) -> None:
        if self.read_failed:
            if not self._refused_logged:
                self._refused_logged = True
                _log.error("Settings will not be saved: %s was not readable at startup", self.path)
            return
        text = jsontext.dumps(self._values, indent=1, sort_keys=True) + "\n"
        if self._writer is not None:
            self._writer.write(self.path, text)
            return
        try:
            system.write_atomic(self.path, text)
        except OSError as e:
            # full disk or similar: the value stays valid until restart, the Home keeps running
            _log.error("Settings cannot be saved: %s", e)

    # ------------------------------------------------------------ Schnittstelle (interfaces.Config)
    def get(self, key: str, default: Any = None) -> Any:
        with self._lock:
            if key in self._values:
                return copy.deepcopy(self._values[key])
            if key in self._defaults:
                return copy.deepcopy(self._defaults[key])
        return default

    def set(self, key: str, value: Any) -> None:
        json.dumps(value)                       # reject values that cannot be stored right away
        with self._lock:
            old = self.get(key, _MISSING)
            if key in self._values and self._values[key] == value:
                return
            self._values[key] = copy.deepcopy(value)
            self._save()
            observers = list(self._observers)
        if old == value:
            return                              # same value as the default: nothing to report
        _tell(observers, key, value)

    def on_change(self, prefix: str, fn: Callable[[str, Any], None]) -> None:
        with self._lock:
            self._observers.append((prefix, fn))

    # ------------------------------------------------------------ Extras
    def reset(self, key: str) -> None:
        """Back to the default."""
        with self._lock:
            if key not in self._values:
                return
            old = self._values.pop(key)
            self._save()
            observers = list(self._observers)
        new = self.get(key)
        if new != old:
            _tell(observers, key, new)

    def reset_all(self) -> list[str]:
        """Everything back to the defaults, with a single write. Observers learn of
        every key whose value changes as a result; those keys are returned."""
        with self._lock:
            old = self._values
            if not old:
                return []
            self._values = {}
            self._save()
            observers = list(self._observers)
        changed = []
        for key, was in old.items():
            new = self.get(key)
            if new == was:
                continue
            changed.append(key)
            _tell(observers, key, new)
        return changed

    def add_defaults(self, table: dict[str, Any]) -> None:
        with self._lock:
            for k, v in table.items():
                self._defaults.setdefault(k, v)

    def all(self) -> dict[str, Any]:
        with self._lock:
            return copy.deepcopy({**self._defaults, **self._values})


_MISSING = object()


def _tell(observers: list, key: str, value: Any) -> None:
    """Notify observers whose prefix matches, without holding the lock; each gets its own copy, and an
    error in one does not stop the others."""
    for prefix, fn in observers:
        if key.startswith(prefix):
            try:
                fn(key, copy.deepcopy(value))
            except Exception:
                _log.exception("Observer for %s", key)


def decode_lenient(blob: bytes) -> tuple[str, bool]:
    """Read UTF-8 without failing on single broken bytes: (text, had_broken_bytes).
    A file with one wrong byte must not stop the Home from starting."""
    try:
        return blob.decode("utf-8"), False
    except UnicodeDecodeError:
        return blob.decode("utf-8", errors="replace"), True
