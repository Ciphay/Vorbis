"""An entry of the library. Contract between sources, index, launchers and UI."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field

KINDS = ("game", "app")
SOURCES = ("steam", "proton", "native", "switch", "wiiu", "app", "local", "fixture",
           "rom",                    # E105: ROM folders without Steam ROM Manager (library/roms.py)
           "flatpak")                # E140: detected Flatpak apps and games (library/flatpaks.py)

# Per-game defaults of the settings; only what deviates from them is stored
OPTION_DEFAULTS = {
    "proton": "",            # folder name of the Proton build, empty = default from the settings
    "runner": "proton",      # "proton" | "wine-run": start the Windows game with the wine-run script (launch/winerun.py, 2026-10-28)
    "fsr4": "auto",          # "auto" | "off"
    "hdr": "auto",           # "auto" | "off"
    "optiscaler": "off",     # "off" | "on": PROTON_USE_OPTISCALER (request 2026-10-24, on and off per game)
    "dxvk": "on",            # "on" | "off": off = PROTON_USE_WINED3D, Direct3D via WineD3D (request 2026-10-28)
    "freeze": True,          # pause while our UI is in front
    "prefer_sdl": True,      # PROTON_PREFER_SDL
    "gameid": "umu-default",
    "env": {},
    "args": "",
    "exe": "",               # archive games only: chosen launch file
    "resolution": "native",  # "native" | "1440p" | "1080p"
    "fps_limit": 0,
    "perf_overlay": "",      # empty = global setting
    "saves": "",             # save game folder (E63), empty = found automatically
    "pad": "auto",           # "auto" | "xbox" | "direct" (controller for the game, E74) | "kbm" (keyboard and mouse, E64) | "mouse" (pointer, E97)
    "pad_look": 1.0,         # game mode: look-around speed (factor, PAD_LOOKS)
    "pad_spots": {},         # pointer mode: own jump spots {button: {x, y, w, h}} (E99, pad_spots_value)
    "pad_keys": {},          # game mode: own key mapping {button: target} (E109, pad_keys_value); {} = E64
    "logo": {},              # position and size of the logo in the hub {x, y, s} (E127, logo_value); {} = as delivered
}

# E127: Adjust the logo per game. x and y in heights of the logo box (--hub-logo-h, so the same value applies in 1080p
# and 4K), positive = to the right or down; s = factor on the delivered size. Limits such that the logo stays
# in the hub: downward only until shortly before the subline, upward until below the tile row, to the left barely beyond the
# edge of the content. The page (components/hub.js) has the same limits.
LOGO_LIMITS = {"x": (-0.5, 4.0), "y": (-1.2, 0.1), "s": (0.5, 1.6)}
LOGO_DEFAULT = {"x": 0.0, "y": 0.0, "s": 1.0}


def logo_value(value) -> dict:
    """Validate option logo and bring it into its stored form (E127): x, y, s as numbers within LOGO_LIMITS, to three
    decimal places. Missing parts count as the default; if everything equals the default, {} remains (so
    “Reset” gives the same as never adjusted). ValueError if it is not a mapping or a number is missing or
    outside the limits."""
    if not isinstance(value, dict) or any(k not in LOGO_LIMITS for k in value):
        raise ValueError("The logo's position consists of x, y and size.")
    out = {}
    for key, (lo, hi) in LOGO_LIMITS.items():
        raw = value.get(key, LOGO_DEFAULT[key])
        if isinstance(raw, bool) or not isinstance(raw, (int, float)) or raw != raw or not lo <= raw <= hi:
            raise ValueError("The logo can't be moved or enlarged that far.")
        out[key] = round(float(raw), 3)
    return {} if out == LOGO_DEFAULT else out

# E109: Key mapping per game for “As keyboard and mouse” (profile game). Pad buttons by position as on the
# DualSense (padmouse.PAD_KEY_CODES), targets by position of the key on the keyboard (padmouse.TARGET_CODES, E64:
# "y" is the key KEY_Y, labelled "Z" on QWERTZ; only the page does the labelling)
PAD_KEY_BUTTONS = ("cross", "circle", "square", "triangle", "l1", "r1", "l2", "r2", "l3", "r3", "options", "create",
                   "dpad_up", "dpad_down", "dpad_left", "dpad_right")
PAD_KEY_TARGETS = (tuple("abcdefghijklmnopqrstuvwxyz") + tuple("0123456789")
                   + tuple("f%d" % n for n in range(1, 13))
                   + ("space", "enter", "esc", "tab", "backspace", "shift", "ctrl", "alt", "up", "down", "left", "right",
                      "mouse_left", "mouse_right", "mouse_middle", "wheel_up", "wheel_down", "none"))
# Mapping of E64 (padmouse.KEYS_GAME, BUTTONS_GAME, triggers as mouse buttons, D-pad as arrows)
PAD_KEYS_DEFAULT = {"cross": "space", "circle": "c", "square": "r", "triangle": "e", "l1": "q", "r1": "f",
                    "l2": "mouse_right", "r2": "mouse_left", "l3": "shift", "r3": "mouse_middle", "options": "esc",
                    "create": "tab", "dpad_up": "up", "dpad_down": "down", "dpad_left": "left", "dpad_right": "right"}
# Presets (suggestions, open question 7). What a preset does not name stays as in E64. The page
# (screens/game-settings.js) has the same tables; tests/unit/input/test_padmouse_keys.py compares them
PAD_KEY_PRESETS = {
    "standard": {},
    "shooter": {"cross": "space", "circle": "ctrl", "square": "r", "triangle": "e", "l1": "q", "r1": "f", "l3": "shift",
                "r3": "v", "dpad_up": "1", "dpad_right": "2", "dpad_down": "3", "dpad_left": "4", "options": "esc",
                "create": "tab", "r2": "mouse_left", "l2": "mouse_right"},
    "racing": {"r2": "w", "l2": "s", "cross": "space", "circle": "c", "square": "r", "triangle": "enter", "l1": "q",
               "r1": "e", "options": "esc", "create": "tab"},
    "adventure": {"cross": "space", "circle": "esc", "square": "e", "triangle": "i", "l1": "q", "r1": "tab",
                  "dpad_up": "m", "dpad_down": "j", "dpad_left": "left", "dpad_right": "right", "options": "esc",
                  "create": "tab", "r2": "mouse_left", "l2": "mouse_right"},
}


def pad_keys_value(value) -> dict:
    """Validate option pad_keys and bring it into its stored form (E109): per button from PAD_KEY_BUTTONS one
    target from PAD_KEY_TARGETS. Unknown buttons and targets are dropped, as are pairs that equal the mapping of E64
    ({} = default; so “Default” and “Reset” give the same, and applying twice
    changes nothing). Order as PAD_KEY_BUTTONS. ValueError if value is not a mapping at all."""
    if not isinstance(value, dict):
        raise ValueError("The button mapping consists of button–target pairs.")
    out = {}
    for button in PAD_KEY_BUTTONS:
        target = value.get(button)
        if isinstance(target, str) and target in PAD_KEY_TARGETS and target != PAD_KEYS_DEFAULT[button]:
            out[button] = target
    return out

# Buttons with their own jump spot (padmouse.SPOT_BUTTONS): D-pad, L1, R1
PAD_SPOT_KEYS = ("up", "down", "left", "right", "l1", "r1")
PAD_SPOT_MAX_SIZE = 16384    # pixels; larger is not a window


def pad_spots_value(value) -> dict:
    """Validate option pad_spots and bring it into its stored form: per button the spot as a fraction
    of the window (x, y: 0...1, four decimal places) and its size when remembered (w, h in pixels;
    padmouse takes the spot only with the same aspect ratio). ValueError if it does not fit."""
    if not isinstance(value, dict):
        raise ValueError("Jump points are pairs of button and position.")
    out = {}
    for key, spot in value.items():
        if key not in PAD_SPOT_KEYS or not isinstance(spot, dict):
            raise ValueError("This jump point doesn't exist.")
        x, y, w, h = (spot.get(k) for k in ("x", "y", "w", "h"))
        if any(isinstance(v, bool) or not isinstance(v, (int, float)) for v in (x, y, w, h)) \
                or not (0.0 <= x <= 1.0 and 0.0 <= y <= 1.0) \
                or not (1 <= w <= PAD_SPOT_MAX_SIZE and 1 <= h <= PAD_SPOT_MAX_SIZE) or w != int(w) or h != int(h):
            raise ValueError("This jump point isn't on screen.")
        out[key] = {"x": round(float(x), 4), "y": round(float(y), 4), "w": int(w), "h": int(h)}
    return out


@dataclass
class Entry:
    id: str                              # "steam:1091500", "lutris:alan-wake-2", "emu:switch:<hash>", "app:youtube", "local:<uuid>"
    title: str
    kind: str = "game"
    source: str = "local"
    badge: str = ""                      # badge on the tile: "STEAM", "PROTON", "SWITCH", "WII U"
    sort_title: str = ""
    # {"tile","cover","cover_full","hero","logo","icon"} -> couch://art/... or None. tile =
    # square, fully cropped (E27); cover = version for the grid (at most 640x960),
    # cover_full = the same cover in best size for a large single view (E34)
    art: dict = field(default_factory=dict)
    available: bool = True               # files/media present
    installed: bool = True               # False e.g. for Kodi while the Flatpak is missing
    tags: list = field(default_factory=list)      # "fsr4", "fsr4-upgrade", "hdr" ...
    last_played: float | None = None
    # When Home first saw the game installed (Unix time; None = always been there):
    # Newly installed games come first in Home (request 2026-10-21), then "last played" applies
    added: float | None = None
    playtime: int = 0                    # seconds
    hidden: bool = False
    # Favorite (E99): meta.favorite, otherwise Steam's collection “Favorites” (detail.steam_favorite, read only)
    favorite: bool = False
    options: dict = field(default_factory=dict)   # only deviations from OPTION_DEFAULTS
    detail: dict = field(default_factory=dict)    # source-specific; does NOT go to the page

    def option(self, key: str):
        return self.options.get(key, OPTION_DEFAULTS.get(key))

    def view(self, running: bool = False) -> dict:
        """Version for the UI (without detail, with filled-in options)."""
        d = asdict(self)
        d.pop("detail")
        d["options"] = {**OPTION_DEFAULTS, **self.options}
        d["sort_title"] = self.sort_title or self.title.casefold()
        d["running"] = running
        d["origin"] = origin(self)
        return d


# Origin for the library filter (E99): source "local" covers store, launcher and own
# games, the page does not see detail. Values: steam, proton and native (taken over from Lutris, E134), switch,
# wiiu, epic, gog, itch (E100), battlenet, ubisoft, rockstar, own-windows, own-linux (archive and file explorer),
# otherwise the source (flatpak: detected Flatpak games, E140).
_LAUNCHER_ORIGINS = ("battlenet", "ubisoft", "rockstar")
_STORE_ORIGINS = {"GOG": "gog", "itch.io": "itch"}     # archive of the store games with their own folder


def origin(entry) -> str:
    source = str(getattr(entry, "source", "") or "")
    if source != "local":
        return source
    detail = getattr(entry, "detail", None)
    detail = detail if isinstance(detail, dict) else {}
    launcher = detail.get("launcher")
    if launcher in _LAUNCHER_ORIGINS:
        return launcher
    if detail.get("epic"):
        return "epic"
    archive = detail.get("archive")
    if isinstance(archive, str) and archive in _STORE_ORIGINS:
        return _STORE_ORIGINS[archive]
    return "own-linux" if detail.get("platform") == "linux" else "own-windows"


def source_title(entry) -> str:
    """Title as the source delivers it. If the user renamed the entry (meta.title, E90), the
    own name is in title and that of the source in detail.original_title. Save games, their
    backups and the sync with Steam shortcuts go by this title."""
    detail = getattr(entry, "detail", None)
    original = detail.get("original_title") if isinstance(detail, dict) else None
    return original if isinstance(original, str) and original else str(getattr(entry, "title", "") or "")
