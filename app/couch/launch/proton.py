"""Windows games with umu-run and Proton-CachyOS (blueprint 4.8, E10 to E12; 03 section 5.3).

From an entry of source "proton" (taken over from Lutris, E134) or "local" with platform "windows", a
LaunchSpec is built: argv ["umu-run", exe, *args], environment block, prefix per E10. Nothing is started.

Blocking: build() with check=True and preflight() check files and read /proc (leftover
Wineserver). Usually a few milliseconds, longer on a sleeping USB disk;
so call it in a thread. build(check=False) only reads the Proton folder and the prefix folder.

Status: The environment block is derived from the sources of umu 1.4.4 and Proton (03); this is how
many games have been started on the TV since E55, E74 and E77. On SIGTERM umu-run ends together with the game (in real
runs with return value 241).

E101: After the build is chosen, the plan checks it with proton_repair.check (cached, fresh on a
real start). Damaged: start this time with proton_repair.healthy_alternative (nothing is
switched permanently), put a note into the launch notes, and on every real run (start, also just the environment for an
installer or launcher) call PROTON_DAMAGED (the wiring queues the repair
and reports itself); without a healthy alternative a LaunchError. Prevention: no start while a
Wine process runs in the prefix, even a foreign one (prefix.wine_processes); if another console game holds the
prefix, it must use the same Proton version. prefix_free() offers the same check to the wirings
that start umu-run themselves (installers, launchers).
"""
from __future__ import annotations

import fnmatch
import glob
import json
import os
import re
import threading
import time
from collections import OrderedDict

from .. import log
from . import prefix as prefixes
from .native import clean_env, expand, local_exe, require_exe, split_args
from .prefix import TEXT_WINESERVER, AdoptionRequired, wineserver_pids
from .spec import STEAM_LEFTOVERS, LaunchError, LaunchSpec, pad_mode

_log = log.get("launch.proton")

# Version of the FSR 4 driver DLL (amdxcffx64.dll). Maintain together with the Proton build: with a
# fixed version Proton does not fetch a newer one on its own (03 section 5.3).
FSR4_VERSION = "4.1.1"

# Leftovers of a Steam or Lutris parent process: the shared list from spec.py (E99)
LEFTOVERS = STEAM_LEFTOVERS

# We never set these; an inherited value is removed. This build does not evaluate PROTON_FSR3_UPGRADE
# and PROTON_ENABLE_HDR, ENABLE_HDR_WSI belongs to a layer that is not installed,
# SteamDeck=1 sets games to 1280x800, UMU_USE_STEAM starts via steam.exe.
NEVER_SET = ("PROTON_FSR3_UPGRADE", "PROTON_ENABLE_HDR", "ENABLE_HDR_WSI", "SteamDeck",
             "UMU_USE_STEAM")

# Switches that are set or removed depending on an option, together with their alias names in Proton:
# an inherited value must not override the per-game choice.
SWITCHES = ("PROTON_FSR4_UPGRADE", "FSR4_UPGRADE", "PROTON_PREFER_SDL", "PROTON_USE_SDL",
            "PROTON_USE_WAYLAND", "PROTONFIXES_DISABLE", "STORE", "DXVK_NO_HDR", "PROTON_USE_OPTISCALER",
            "PROTON_USE_WINED3D", "PROTON_USE_WINED3D11")

# These belong to the prefix and Proton choice; neither Lutris' env nor the option env may change them
# (a different WINEPREFIX would bypass the adoption and Wineserver checks).
PROTECTED = ("WINEPREFIX", "PROTONPATH", "GAMEID", "PROTON_VERB")

# Runtime that a Proton build requires according to toolmanifest.vdf -> folder under ~/.local/share/umu
_RUNTIMES = {"1391110": "steamrt2", "1628350": "steamrt3", "4183110": "steamrt4"}
_GAMEID = re.compile(r"^umu-[A-Za-z0-9._-]+$")
_CACHYOS = re.compile(r"^proton-cachyos-")


# E101: A real run found the Proton build damaged. fn(name: str, tool_dir: str, result: dict) -> bool,
# result as proton_repair.check() plus "alternative" (folder name to start with this time, "" = none)
# and "note" ("This time the game starts with ...", "" without alternative; for the notification). Returns True if
# a repair is queued or already running: only then does the start say "is being reloaded". Must not
# block; exceptions are logged here with their type only. Set by the wiring (wiring_proton:
# repair into the Proton queue, origin "launch"); None = only fall back.
PROTON_DAMAGED = None

HEALTH_TTL_S = 60.0       # how long a check stays valid in the plan (a real start always checks fresh)
SETTLE_S = 3.0            # how long a leftover without Wineserver (umu-run, script) may still end on a real start

# "foreign" means: not started by Home or our reaper. These are mostly Steam or Lutris on the desktop,
# but also an installer or launcher of the console that survived a restart of Home (own session)
TEXT_FOREIGN_WINE = ("A Wine program that the console didn't start itself is running in this game's prefix (for "
                     "example from Steam or Lutris on the desktop, or from before a restart of Vorbis OS). Close "
                     "it first or wait until it ends: two launches at once in one prefix can damage Proton.")
TEXT_OTHER_BUILD = ("Another game is still running with %s in the same prefix; this one starts with %s. Close the "
                    "other game first: two Proton versions at once in one prefix can damage Proton.")
TEXT_DAMAGED_SWITCH = "%s is damaged and is being downloaded again in the background. This time the game will start with %s."
TEXT_DAMAGED_SWITCH_ONLY = "%s is damaged. This time the game will start with %s."
TEXT_DAMAGED_WAIT = "%s is damaged and is being downloaded again. Try again in a moment."
TEXT_DAMAGED_NONE = ("%s is damaged, and there's no intact Proton version the game could start with instead.")
TEXT_THIS_TIME = "This time the game starts with %s."


# ---------------------------------------------------------------------------------------------
# Proton-Build

def _version_key(name: str) -> tuple:
    return tuple(int(n) for n in re.findall(r"\d+", name))


def newest_cachyos(compat_dir: str) -> str | None:
    """Newest proton-cachyos folder with an existing file "proton" (full path) or None."""
    try:
        names = [n for n in os.listdir(compat_dir) if _CACHYOS.match(n)]
    except OSError:
        return None
    names = [n for n in names if os.path.isfile(os.path.join(compat_dir, n, "proton"))]
    if not names:
        return None
    return os.path.join(compat_dir, max(names, key=_version_key))


def _default_proton(ctx) -> str:
    """Default Proton from the settings (row "Standard-Proton" set to "Automatisch"): The
    wiring plugs in ctx.default_proton for this (wiring_settings.resolve_proton). If the
    query is missing, fails, or names a build that does not exist, our own search applies."""
    ask = getattr(ctx, "default_proton", None)
    if not callable(ask):
        return ""
    try:
        name = str(ask() or "").strip()
    except Exception:                      # comes from outside (another component)
        return ""
    if not name:
        return ""
    path = expand(name, ctx.home)
    if not os.path.isabs(path):
        if os.sep in name or name in (".", ".."):
            return ""
        path = os.path.join(ctx.compat_tools_dir(), name)
    return path if os.path.isfile(os.path.join(path, "proton")) else ""


def find_proton(entry, ctx) -> str:
    """Full path of the Proton build: the game's option "proton", else config "games.proton",
    else the default Proton from the settings (ctx.default_proton), else the newest
    proton-cachyos. A name without a path would be a download order for umu (03 1.2)."""
    compat = ctx.compat_tools_dir()
    name = str(entry.option("proton") or ctx.config.get("games.proton", "") or "").strip()
    if name:
        path = expand(name, ctx.home)
        if not os.path.isabs(path):
            if os.sep in name or name in (".", ".."):
                raise LaunchError("Proton not found: %s" % name, reason="proton-missing")
            path = os.path.join(compat, name)
        if not os.path.isfile(os.path.join(path, "proton")):
            raise LaunchError("Proton not found: %s" % path, reason="proton-missing")
        return path
    path = _default_proton(ctx) or newest_cachyos(compat)
    if not path:
        raise LaunchError("Proton not found: no proton-cachyos in %s" % compat,
                          reason="proton-missing")
    return path


def required_runtime(protonpath: str) -> str | None:
    """Folder name of the runtime under ~/.local/share/umu that this build requires."""
    try:
        with open(os.path.join(protonpath, "toolmanifest.vdf"), encoding="utf-8",
                  errors="replace") as fh:
            found = re.search(r'"require_tool_appid"\s+"(\d+)"', fh.read())
    except OSError:
        return None
    return _RUNTIMES.get(found.group(1)) if found else None


# ---------------------------------------------------------------------------------------------
# State of the build (E101)

_health: dict = {}                 # realpath -> (key, time, result)
_health_lock = threading.Lock()    # plans are computed by several worker threads


def _health_key(real: str, manifest_dir: str) -> tuple | None:
    """What invalidates a check: a different folder (a repair puts a new one in place), a change in
    files/lib/wine (new, removed entries) or in the manifest. Overwriting in place does not change
    any folder time; that is what HEALTH_TTL_S and the fresh check on a real start are for."""
    try:
        st = os.stat(real)
    except OSError:
        return None
    key = [st.st_dev, st.st_ino]
    for path in (os.path.join(real, "files", "lib", "wine"),
                 os.path.join(manifest_dir, os.path.basename(real) + ".json") if manifest_dir else ""):
        try:
            key.append(os.stat(path).st_mtime_ns if path else None)
        except OSError:
            key.append(None)
    return tuple(key)


def proton_health(path: str, *, fresh: bool = False) -> dict | None:
    """proton_repair.check(path, manifest_dir()) with a per-build cache (HEALTH_TTL_S, key
    _health_key). fresh=True always checks anew (real start, ~8 ms). None if the check itself
    fails: then the build is considered usable as before. Blocking (stat), in the worker thread."""
    from .. import proton_repair
    real = os.path.realpath(path)
    try:
        manifest_dir = proton_repair.manifest_dir()
    except Exception:                      # locations come from paths (cage, home)
        manifest_dir = ""
    key = _health_key(real, manifest_dir)
    now = time.monotonic()
    if not fresh and key is not None:
        with _health_lock:
            hit = _health.get(real)
        if hit is not None and hit[0] == key and now - hit[1] < HEALTH_TTL_S:
            return hit[2]
    try:
        result = proton_repair.check(real, manifest_dir or None)
    except Exception:                      # the check must not abort a start
        _log.exception("Proton check %s", real)
        return None
    with _health_lock:
        _health[real] = (key, now, result)
    return result


def health_clear() -> None:
    """Empty the cache (tests, after a repair)."""
    with _health_lock:
        _health.clear()
        _alt_cache.clear()


def is_damaged(result: dict | None) -> bool:
    """Only a real finding counts: overwritten, differing or missing files according to the manifest or
    timestamps. If files/lib/wine is missing entirely (foreign layout, dummies), the previous path stays."""
    return (bool(result) and not result.get("ok") and result.get("method") in ("manifest", "timestamp")
            and int(result.get("files") or 0) > 0)


def build_label(name: str) -> str:
    """'Proton-CachyOS 11.0-20261015' instead of the folder name."""
    try:
        from .. import proton_repair
        label = str(proton_repair.label(name) or name)      # same naming as the settings
    except Exception:
        label = name
    return label if "proton" in label.lower() else "Proton " + label


_alt_cache: dict = {}              # (compat, broken name) -> (key, time, path)


def _alt_key(compat: str, broken: str, manifest_dir: str) -> tuple | None:
    """What invalidates the choice of the alternative: new or removed versions (time of compat), a
    manifest for it (time of the manifest folder); the state of the candidates themselves via HEALTH_TTL_S."""
    try:
        key = [os.stat(compat).st_mtime_ns, broken]
    except OSError:
        return None
    try:
        key.append(os.stat(manifest_dir).st_mtime_ns if manifest_dir else None)
    except OSError:
        key.append(None)
    return tuple(key)


def _alternative(ctx, broken: str, *, fresh: bool = False) -> str:
    """Full path of a healthy other Proton version (proton_repair.healthy_alternative) or "".
    Cached like proton_health (otherwise it checks all builds per plan); fresh=True on a real start."""
    from .. import proton_repair
    compat = ctx.compat_tools_dir()
    try:
        mdir = proton_repair.manifest_dir()
    except Exception:                      # locations come from paths (cage, home)
        mdir = ""
    key = _alt_key(compat, broken, mdir)
    now = time.monotonic()
    if not fresh and key is not None:
        with _health_lock:
            hit = _alt_cache.get((compat, broken))
        if hit is not None and hit[0] == key and now - hit[1] < HEALTH_TTL_S:
            return hit[2]
    try:
        name = proton_repair.healthy_alternative(compat, broken, mdir or None)
    except Exception:
        _log.exception("Fallback Proton for %s", broken)
        return ""
    path = os.path.join(compat, name) if name else ""
    if path and not (os.path.isfile(os.path.join(path, "proton"))
                     and os.path.isfile(os.path.join(path, "toolmanifest.vdf"))):
        path = ""
    if key is not None:
        with _health_lock:
            _alt_cache[(compat, broken)] = (key, now, path)
    return path


def _report_damaged(name: str, tool_dir: str, result: dict, alternative: str) -> bool:
    """Call PROTON_DAMAGED; True if the wiring queued a repair or one is running."""
    fn = PROTON_DAMAGED
    if fn is None:
        return False
    alt = os.path.basename(alternative) if alternative else ""
    note = TEXT_THIS_TIME % build_label(alt) if alt else ""
    try:
        return fn(name, tool_dir, dict(result, alternative=alt, note=note)) is True
    except Exception as e:                 # comes from outside (wiring); the start continues
        _log.warning("Repair of %s could not be triggered (%s)", name, type(e).__name__)
        return False


def _heal(p, ctx, start: bool, report: bool = False) -> None:
    """E101: If the chosen build is damaged, the game starts this time with a healthy
    alternative (p.protonpath, note in p.notes). Only a real start (start=True) checks fresh. Every
    real run (report=True: start, also just the environment for installers and launchers) reports the damage
    via PROTON_DAMAGED, even if there is no alternative (then LaunchError). The sentence says "is being reloaded"
    only if the hook confirms a repair; a plan (without calling the hook) assumes that
    the wiring repairs as soon as it exists."""
    result = proton_health(p.protonpath, fresh=start)
    if not is_damaged(result):
        return
    name = os.path.basename(os.path.realpath(p.protonpath))
    alternative = _alternative(ctx, name, fresh=start)
    if report:
        _log.info("Proton %s damaged (%s); this time: %s", name, result.get("reason"),
                  os.path.basename(alternative) or "no start")
        repairing = _report_damaged(name, p.protonpath, result, alternative)
    else:
        repairing = PROTON_DAMAGED is not None
    if alternative:
        note = (TEXT_DAMAGED_SWITCH if repairing else TEXT_DAMAGED_SWITCH_ONLY) % (
            build_label(name), build_label(os.path.basename(alternative)))
    else:
        note = (TEXT_DAMAGED_WAIT if repairing else TEXT_DAMAGED_NONE) % build_label(name)
    if not alternative:
        raise LaunchError(note, str(result.get("reason") or ""), reason="proton-damaged")
    p.damaged = {"name": name, "path": p.protonpath, "alternative": alternative,
                 "reason": str(result.get("reason") or "")}
    p.protonpath = alternative
    p.notes.append(note)


# ---------------------------------------------------------------------------------------------
# Translation of the Lutris fields

def overrides_env(overrides) -> str:
    """Lutris-Schreibweise {dll: native|builtin|disabled|n,b|…} -> WINEDLLOVERRIDES.

    Same bundling as Lutris (util/wine/wine.py, get_overrides_env), but without its
    addition for winemenubuilder: Proton handles that itself.
    """
    buckets = OrderedDict((key, []) for key in ("n,b", "b,n", "b", "n", "d", ""))
    for dll, mode in (overrides or {}).items():
        mode = str(mode or "").replace(" ", "")
        mode = mode.replace("builtin", "b").replace("native", "n").replace("disabled", "")
        if mode in buckets:
            buckets[mode].append(str(dll))
    return ";".join("%s=%s" % (",".join(sorted(dlls)), mode)
                    for mode, dlls in buckets.items() if dlls)


def _is_off(value) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        return value.strip().lower() in ("false", "off", "no", "0")
    return not value


def _store(entry) -> str:
    """STORE for umu/Proton. battlenet turns on WINE_SIMULATE_WRITECOPY in Proton (03 1.2)."""
    d = entry.detail
    store = str(d.get("store") or "").strip().lower()
    if store:
        return store
    slug = str(d.get("slug") or "").lower()
    exe = os.path.basename(str(d.get("exe") or "")).lower()
    if slug in ("battle-net", "battlenet") or exe.startswith("battle.net"):
        return "battlenet"
    return ""


def _gameid(entry, notes: list) -> str:
    raw = str(entry.option("gameid") or "umu-default").strip()
    if raw.isdigit():
        raw = "umu-" + raw
    if not _GAMEID.match(raw):
        notes.append("The game ID “%s” is invalid; using umu-default." % raw)
        return "umu-default"
    return raw


def _prelaunch(entry, ctx, prefix: str, notes: list) -> list:
    command = entry.detail.get("prelaunch_command") if entry.source == "proton" else None
    argv = split_args(command)
    if not argv:
        return []
    if os.path.basename(argv[0]) == "tombraider-display-sync":
        # The user script only knows its hard-coded prefix; our version gets the
        # prefix of this start (after an adoption that is the copy).
        return [[ctx.bin("couch-display-sync"), prefix]]
    argv[0] = expand(argv[0], ctx.home)
    if os.path.isabs(argv[0]) and not os.path.isfile(argv[0]):
        notes.append("The game's imported pre-launch command is missing and will be skipped: %s" % argv[0])   # E134
        return []
    return [argv]


def global_switch(ctx, key: str) -> bool:
    """Switch from Settings > Games; if it is missing or not a boolean, On applies."""
    try:
        value = ctx.config.get(key, True)
    except Exception:                      # the settings come from outside (stand-in)
        return True
    return value if isinstance(value, bool) else True


# Sony's pad library: if it is in the game folder, the game reads the controller itself (PC versions
# of console games; button glyphs, vibration and triggers only work this way). E74
NATIVE_PAD_LIB = re.compile(r"^libscepad.*\.dll$", re.I)


def native_pad(*folders: str, depth: int = 2, limit: int = 5000) -> bool:
    """Does the game bring its own controller support (NATIVE_PAD_LIB)? Searches only
    a few levels deep and at most limit entries (the start must not wait). Blocking."""
    seen = 0
    for top in folders:
        if not top or not os.path.isdir(top):
            continue
        base = top.rstrip(os.sep).count(os.sep)
        for root, dirs, files in os.walk(top):
            if any(NATIVE_PAD_LIB.match(f) for f in files):
                return True
            seen += len(files) + len(dirs)
            if root.count(os.sep) - base >= depth or seen > limit:
                dirs[:] = []
    return False


# Executables that know DualSense by name support it themselves (Alan Wake 2, Silent Hill
# Townfall: touchpad, adaptive triggers only this way; request 2026-10-20). Games that only know XInput (Hatred)
# do not name it. The search covers the launch file and, for Unreal games with a small launch file, the
# actual <Name>-Win64-Shipping.exe below it
NATIVE_PAD_TEXT = (b"DualSense", "DualSense".encode("utf-16-le"))
# Sony's controller module for Unreal (Silent Hill Townfall, Silent Hill f, Jedi Survivor, Bodycam): sets up
# sound and haptics over XAudio2 for a wired DualSense (also USB dongle). Wine's XAudio2 ignores
# the device ID and reports success although the output is missing; Townfall crashed in
# CreateSourceVoice because of it (E77). Remedy: Microsoft's XAudio2 (launch/xaudio.py)
SONY_AUDIO_TEXT = (b"WinDualShock",)
SCAN_MAX_BYTES = 1 << 30
SCAN_CHUNK = 16 << 20


def file_contains(path: str, needles: tuple = NATIVE_PAD_TEXT) -> bool:
    """Is one of the texts in the file? Reads in chunks (with overlap). Blocking."""
    try:
        if os.path.getsize(path) > SCAN_MAX_BYTES:
            return False
        overlap = max(len(t) for t in needles) - 1
        with open(path, "rb") as fh:
            tail = b""
            while True:
                chunk = fh.read(SCAN_CHUNK)
                if not chunk:
                    return False
                buf = tail + chunk
                if any(t in buf for t in needles):
                    return True
                tail = buf[-overlap:]
    except OSError:
        return False


def game_binaries(exe: str) -> list[str]:
    """The launch file and Unreal's *-Shipping.exe up to two levels below (<Name>/Binaries/Win64)."""
    out = [exe] if exe and os.path.isfile(exe) else []
    base = os.path.dirname(exe) if exe else ""
    for pattern in ("*/Binaries/Win64/*-Shipping.exe", "Binaries/Win64/*-Shipping.exe"):
        out += sorted(glob.glob(os.path.join(glob.escape(base), pattern)))[:3] if base else []
    return list(dict.fromkeys(out))


def knows_pad_cached(paths: list[str], cache_file: str) -> bool:
    """Is NATIVE_PAD_TEXT in one of the files (file_contains)? Remembered per file (size, mtime)
    in cache_file: a large executable is only searched on the first start."""
    return bool(scan_cached(paths, cache_file))


def scan_cached(paths: list[str], cache_file: str, tag: str = "dualsense", needles: tuple = NATIVE_PAD_TEXT) -> str:
    """The first file from paths that contains one of the texts ("" = none). Remembered per file and search
    (key "<tag>|<path>", for the DualSense search only the path) by size and modification time."""
    cache: dict = {}
    if cache_file:
        try:
            with open(cache_file, encoding="utf-8") as fh:
                cache = json.load(fh)
            if not isinstance(cache, dict):
                cache = {}
        except (OSError, ValueError):
            cache = {}
    found, changed = "", False
    for path in paths:
        try:
            st = os.stat(path)
        except OSError:
            continue
        key = [st.st_size, st.st_mtime_ns]
        name = path if tag == "dualsense" else "%s|%s" % (tag, path)
        hit = cache.get(name)
        if isinstance(hit, list) and hit[:2] == key and len(hit) == 3:
            known = bool(hit[2])
        else:
            known = file_contains(path, needles)
            cache[name] = key + [known]
            changed = True
        if known:
            found = path
            break
    if changed and cache_file:
        try:
            os.makedirs(os.path.dirname(cache_file), exist_ok=True)
            tmp = cache_file + ".neu"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(cache, fh)
            os.replace(tmp, cache_file)
        except OSError:
            pass
    return found


def scan_cache_file(ctx) -> str:
    state = getattr(ctx, "state_dir", "") or ""
    return os.path.join(state, "pad-scan.json") if state else ""      # never write into the game folder


def sony_audio_binary(exe: str, ctx) -> str:
    """The executable with Sony's controller module (SONY_AUDIO_TEXT) or ""."""
    return scan_cached(game_binaries(exe), scan_cache_file(ctx), "sony-audio", SONY_AUDIO_TEXT)


def controller(entry, ctx, exe: str = "") -> str:
    """How the game gets the controller (E74, request 2026-10-19: "In the game Hatred you can see that there are
    options for a controller. But the game does not recognise it"):
      "xbox"    PROTON_PREFER_SDL: Wine reports it as an Xbox controller; all games with
                XInput understand that (most, Unreal Engine 4 etc.), they then show Xbox glyphs.
      "direct"  hidraw (Proton's default without Steam): the game gets the device itself, with touchpad,
                adaptive triggers and glyphs. Only games with their own support (native_pad,
                knows_pad_cached) see it, all others see no controller at all.
    Option pad per game: "auto" (default) chooses accordingly as long as games.pad_auto is on. The
    GuliKit dongle (USB) is the same: its missing L2/R2 button bits are added by an HID-BPF filter
    (tools/hid-bpf), the Townfall crash is prevented by Microsoft's XAudio2 (E77)."""
    pad = entry.option("pad")
    if pad in ("xbox", "direct"):
        return pad
    if pad in ("kbm", "mouse") or entry.options.get("prefer_sdl") is False:    # alte Einstellung je Spiel (bis E73)
        return "direct"
    if pad_mode(entry) == "cards":
        return "direct"             # game with mouse only (E97): no Xbox pad next to the pointer
    if not global_switch(ctx, "games.pad_auto"):
        return "direct"
    folders = [os.path.dirname(exe)] if exe else []
    if entry.source == "local" and entry.detail.get("install_dir"):
        folders.append(str(entry.detail["install_dir"]))
    if native_pad(*folders):
        return "direct"
    return "direct" if knows_pad_cached(game_binaries(exe), scan_cache_file(ctx)) else "xbox"


def build_env(entry, ctx, prefix: str, protonpath: str, notes: list | None = None, exe: str = "") -> tuple:
    """(env, unset) for a start. Order, later ones win: Lutris' env, translated
    Lutris switches, our block (03 5.3), finally the game's option env."""
    notes = notes if notes is not None else []
    d = entry.detail if entry.source == "proton" else {}
    env = {}

    for key, val in clean_env(d.get("env")).items():
        if key in PROTECTED or key in NEVER_SET:
            continue
        env[key] = val
    overrides = overrides_env(d.get("dll_overrides"))
    if overrides:
        env["WINEDLLOVERRIDES"] = ";".join(p for p in (overrides, env.get("WINEDLLOVERRIDES")) if p)
    if _is_off(d.get("esync")):
        env["PROTON_NO_ESYNC"] = "1"
    if _is_off(d.get("fsync")):
        env["PROTON_NO_FSYNC"] = "1"
    locale = str(d.get("locale") or ctx.config.get("games.locale", "") or "")
    if locale:
        # Proton sets LC_ALL anew from HOST_LC_ALL (proton 1669 ff.), therefore both
        env["LC_ALL"] = locale
        env["HOST_LC_ALL"] = locale

    gameid = _gameid(entry, notes)
    env.update({
        "GAMEID": gameid,
        "PROTONPATH": protonpath,
        "WINEPREFIX": prefix,
        "PROTON_VERB": "waitforexitandrun",
        # No runtime update in the middle of a game start (17 s measured), short network wait
        "UMU_RUNTIME_UPDATE": "0",
        "UMU_HTTP_TIMEOUT": "3",
        "UMU_HTTP_RETRIES": "0",
        "PROTON_LOCAL_SHADER_CACHE": "1",
        # In Gamescope there is only Xwayland for games; HDR comes via the WSI layer
        "PROTON_ENABLE_WAYLAND": "0",
    })
    if gameid == "umu-default":
        # There are no fixes for umu-default; this also removes the Zenity dialog of protonfixes
        env["PROTONFIXES_DISABLE"] = "1"
    else:
        env.pop("PROTONFIXES_DISABLE", None)
    # The switches under Settings > Games (games.fsr4, games.hdr; games.pad_auto in controller()) are
    # the default for all games; per game it can additionally be turned off. Off is off:
    # a global off cannot be overridden by a single game.
    if entry.option("fsr4") == "off" or not global_switch(ctx, "games.fsr4"):
        # Only FSR4_UPGRADE=0 turns it off; PROTON_FSR4_UPGRADE=0 would leave the automatic mode on (03 2.2)
        env.pop("PROTON_FSR4_UPGRADE", None)
        env["FSR4_UPGRADE"] = "0"
    else:
        env.pop("FSR4_UPGRADE", None)
        env["PROTON_FSR4_UPGRADE"] = FSR4_VERSION
    # OptiScaler per game (request 2026-10-24: "switch on and off system-wide ... for games"): Proton-CachyOS
    # (from 11.0-20260506) and GE-Proton 11 download it themselves to <prefix>/drive_c/windows/system32/umu and
    # inject it (protonfixes/upscalers.py); the game folder stays untouched
    if entry.option("optiscaler") == "on":
        env["PROTON_USE_OPTISCALER"] = "1"
    else:
        env.pop("PROTON_USE_OPTISCALER", None)
    # DXVK per game (request 2026-10-28: "be able to choose what a game starts with, DXVK or not"). Off =
    # PROTON_USE_WINED3D: Proton then uses Wine's own Direct3D (WineD3D) for Direct3D 9 to 12 and DXGI and
    # swaps the files in the prefix itself on the next start (config_info); PROTON_USE_WINED3D11 is an
    # alias name
    env.pop("PROTON_USE_WINED3D11", None)
    if entry.option("dxvk") == "off":
        env["PROTON_USE_WINED3D"] = "1"
    else:
        env.pop("PROTON_USE_WINED3D", None)
    if controller(entry, ctx, exe) == "xbox":
        env["PROTON_PREFER_SDL"] = "1"
    else:
        env.pop("PROTON_PREFER_SDL", None)
    try:
        # hdr_active reads the snapshot of the main loop (wiring_launch), never Gamescope itself:
        # the worker thread runs here (E99). A finished value is also accepted
        active = ctx.hdr_active() if callable(ctx.hdr_active) else ctx.hdr_active
        hdr = entry.option("hdr") != "off" and global_switch(ctx, "games.hdr") and bool(active)
    except Exception:                      # the snapshot comes from outside (wirer)
        hdr = False
    env["DXVK_HDR"] = "1" if hdr else "0"
    store = _store(entry)
    if store:
        env["STORE"] = store
    else:
        env.pop("STORE", None)
    for alias in ("PROTON_USE_WAYLAND", "PROTON_USE_SDL", "DXVK_NO_HDR"):
        env.pop(alias, None)               # alias names from Lutris' env would override our choice

    for key, val in clean_env(entry.option("env")).items():
        if key in PROTECTED:
            notes.append("The variable %s can't be changed per game and is ignored." % key)
            continue
        env[key] = val

    unset = []
    for name in LEFTOVERS + NEVER_SET + SWITCHES:
        if name in env or name in unset:
            continue
        if "*" in name and any(fnmatch.fnmatchcase(key, name) for key in env):
            continue          # the pattern would hit a variable that is set: the individual names suffice
        unset.append(name)
    return env, unset


# ---------------------------------------------------------------------------------------------
# Plan, checks, LaunchSpec

class _Plan:
    def __init__(self):
        self.exe = ""
        self.args = []
        self.cwd = ""
        self.protonpath = ""
        self.prefix = None            # prefixes.PrefixPlan
        self.env = {}
        self.unset = []
        self.prelaunch = []
        self.notes = []               # notes from the computation (German sentences)
        self.damaged = None           # E101: {name, path, alternative, reason}, if a fallback is used


def game_paths(entry, ctx, notes: list | None = None) -> tuple:
    """(exe, args, cwd) for Lutris and archive games. Only computes."""
    notes = notes if notes is not None else []
    d = entry.detail
    if entry.source == "local":
        exe, args, folder = local_exe(entry, ctx)
        cwd = os.path.dirname(exe) or folder
    else:
        exe = expand(d.get("exe") or "", ctx.home)
        if not exe:
            raise LaunchError("No executable is set for this game.", reason="no-exe")
        workdir = expand(d.get("working_dir") or "", ctx.home)
        if not os.path.isabs(exe):
            if not workdir:
                raise LaunchError("The executable is given without a folder: %s" % exe, reason="no-exe")
            exe = os.path.join(workdir, exe)
        args = split_args(d.get("args"))
        cwd = workdir or os.path.dirname(exe)
    args = args + split_args(entry.option("args"))
    return exe, args, cwd


def _plan(entry, ctx, start: bool = False, report: bool = False) -> _Plan:
    """start=True only for the real start (build with check=True, planning=False): fresh check
    of the build. report=True for every real run (build with planning=False): PROTON_DAMAGED (E101)."""
    if entry.source == "local" and str(entry.detail.get("platform") or "") != "windows":
        raise LaunchError("This game isn't a Windows game.", "platform=%r"
                          % entry.detail.get("platform"), reason="no-launcher")
    p = _Plan()
    p.exe, p.args, p.cwd = game_paths(entry, ctx, p.notes)
    p.protonpath = find_proton(entry, ctx)
    _heal(p, ctx, start, report)
    p.prefix = prefixes.decide(entry, ctx)
    p.env, p.unset = build_env(entry, ctx, p.prefix.path, p.protonpath, p.notes, p.exe)
    p.prelaunch = _prelaunch(entry, ctx, p.prefix.path, p.notes)
    _native_xaudio(p, ctx)
    return p


def _native_xaudio(p: _Plan, ctx) -> None:
    """Game with Sony's controller module, controller direct (E77): Microsoft's XAudio2 instead of Wine's. The
    pre-command puts it next to the executable (launch/xaudio.py), the environment lets Wine take it."""
    if p.env.get("PROTON_PREFER_SDL") == "1":
        return                                  # as an Xbox controller the module sets up no sound
    binary = sony_audio_binary(p.exe, ctx)
    if not binary:
        return
    p.env["WINEDLLOVERRIDES"] = ";".join(x for x in (p.env.get("WINEDLLOVERRIDES"), "xaudio2_9=n,b") if x)
    p.unset = [u for u in p.unset if u != "WINEDLLOVERRIDES"]
    p.prelaunch.append([ctx.bin("couch-native-xaudio2"), os.path.dirname(binary)])


def _writable(folder: str) -> bool:
    """Is the folder writable or can it be created (first existing parent folder)?"""
    probe = os.path.abspath(folder)
    while not os.path.lexists(probe):
        parent = os.path.dirname(probe)
        if parent == probe:
            return False
        probe = parent
    return os.path.isdir(probe) and os.access(probe, os.W_OK | os.X_OK)


def _describe(found: list) -> str:
    return ", ".join("%d %s%s" % (x["pid"], x["comm"], " (fremd)" if x["own"] is False else "") for x in found)


UMU_RUN = "umu-run"


def umu_run(ctx=None) -> str | None:
    """Invocation for umu-run (E104/E105, like paths.tool): If it is in PATH (system package, e.g.
    /usr/bin/umu-run), it stays with the name "umu-run" (argv as before); otherwise the ZIP app of the
    setup assistant <data>/tools/umu/umu-run with full path (link not resolved);
    None if there is none. ctx (LaunchContext): its which and data_dir, otherwise shutil.which and
    paths.data_dir()."""
    import shutil
    which = getattr(ctx, "which", None) or shutil.which
    if which(UMU_RUN):
        return UMU_RUN
    data = getattr(ctx, "data_dir", "") or ""
    if not data:
        from .. import paths
        data = paths.data_dir()
    own = os.path.join(data, "tools", "umu", UMU_RUN)
    return own if os.path.isfile(own) and os.access(own, os.X_OK) else None


def prefix_free(prefix_path: str, protonpath: str = "", proc_root: str = "/proc", held: bool = False,
                settle: bool = True) -> None:
    """Prevention E101: no start while a Wine process runs in the prefix, even a foreign one
    (desktop Steam, Lutris). Two Proton versions at once on one prefix destroyed a build on 2026-10-23:
    Wine's prefix sync writes through the absolute system32 links into
    the build the prefix currently points to. held: another console game holds the prefix
    (the shell closes it); then it must use the same version (protonpath). settle (real start):
    leftovers without Wineserver (umu-run, Proton's script) may still end until SETTLE_S. Raises LaunchError
    (reason "wineserver" or "proton-mismatch"). Reads /proc, blocking. Also for installers and
    launchers that the wiring starts itself with umu-run (wiring_store, wiring_install)."""
    found = prefixes.wine_processes(prefix_path, proc_root)
    if settle and not held:
        # only our own leftovers without Wineserver get the grace period; foreign ones and a Wineserver immediately
        until = time.monotonic() + SETTLE_S
        if found and all(x["own"] is not False and not x["wineserver"] for x in found):
            # log what is being waited for: a helper that never ends can be spotted on the TV this way
            _log.info("Waiting up to %.0f s for leftovers in %s: %s", SETTLE_S, prefix_path, _describe(found))
        while (found and all(x["own"] is not False and not x["wineserver"] for x in found)
               and time.monotonic() < until):
            time.sleep(0.2)
            found = prefixes.wine_processes(prefix_path, proc_root)
    if not found:
        return
    detail = "Wine processes in %s: %s" % (prefix_path, _describe(found))
    _log.info("Prefix in use: %s", detail)
    if any(x["own"] is False for x in found):
        raise LaunchError(TEXT_FOREIGN_WINE, detail, reason="wineserver")
    if not held:
        # waitforexitandrun otherwise silently waits for the old Wineserver (03 1.6, wait trap)
        raise LaunchError(TEXT_WINESERVER, detail, reason="wineserver")
    mine = os.path.realpath(protonpath)
    # only a folder that exists here: a path that only a container sees counts as unknown
    other = [x["build"] for x in found
             if x["build"] and os.path.isdir(x["build"]) and os.path.realpath(x["build"]) != mine]
    if other:
        raise LaunchError(TEXT_OTHER_BUILD % (build_label(os.path.basename(other[0].rstrip("/"))),
                                              build_label(os.path.basename(mine))),
                          detail + "; Proton %s instead of %s" % (other[0], mine), reason="proton-mismatch")


def _prefix_free(p: _Plan, proc_root: str, held: bool, settle: bool) -> None:
    prefix_free(p.prefix.path, p.protonpath, proc_root, held, settle)


def _check(p: _Plan, entry, ctx, planning: bool, room=None, start: bool = False) -> list:
    """room(): makes room in the prefix of a launcher before the Wineserver check (_make_room, only
    after the other checks: if the start fails anyway, the launcher stays open). True = the
    prefix is held by another console game that the shell closes before the start: its
    Wineserver is not a leftover but must belong to the same Proton version (E101). start: real
    start (waits briefly for leftovers in the prefix, _prefix_free)."""
    warnings = list(p.notes)
    if umu_run(ctx) is None:
        raise LaunchError("umu-run was not found. Without umu-launcher, Windows games won't start.",
                          reason="umu-missing")
    if not os.path.isfile(os.path.join(p.protonpath, "proton")):
        raise LaunchError("Proton not found: %s" % p.protonpath, reason="proton-missing")
    if not os.path.isfile(os.path.join(p.protonpath, "toolmanifest.vdf")):
        raise LaunchError("Proton is incomplete (toolmanifest.vdf missing): %s" % p.protonpath,
                          reason="proton-missing")
    require_exe(entry, p.exe, ctx)
    if p.cwd and not os.path.isdir(p.cwd):
        warnings.append("The working folder is missing (%s); starting in the executable's folder." % p.cwd)

    if p.prefix.adopt:
        src, dst = p.prefix.adopt
        if not planning:
            raise AdoptionRequired(src, dst)
        if wineserver_pids(src, ctx.proc_root):
            raise LaunchError(TEXT_WINESERVER, "Wineserver in %s" % src, reason="wineserver")
        warnings.append(prefixes.TEXT_ADOPT_HINT)
    if not _writable(p.prefix.path):
        raise LaunchError("The prefix folder isn't writable: %s" % p.prefix.path,
                          reason="prefix-readonly")
    held = bool(room()) if room is not None else False
    _prefix_free(p, ctx.proc_root, held, settle=start)

    if not p.prefix.adopt and not os.path.isdir(p.prefix.path):
        warnings.append("On first launch, Proton sets up the prefix; this takes a bit longer.")
    runtime = required_runtime(p.protonpath)
    if runtime and not os.path.isdir(os.path.join(ctx.home, ".local/share/umu", runtime)):
        warnings.append("The Proton runtime (%s) is still missing; the first start will download it."
                        % runtime)
    return warnings


def preflight(entry, ctx, *, planning: bool = False) -> list:
    """Preflight checks. Returns: notes (German sentences). Hard errors as LaunchError:
    umu-run missing, PROTONPATH/proton or toolmanifest.vdf missing, launch file missing or disk
    not mounted, adoption pending (AdoptionRequired), prefix folder not writable,
    Wine process in the prefix (even a foreign one, E101), Proton damaged without a healthy alternative
    (proton-damaged). planning=True reports the pending adoption only as a note. A
    damaged build with an alternative is included as a note; PROTON_DAMAGED is called only by build().
    Blocking (disk, /proc)."""
    return _check(_plan(entry, ctx), entry, ctx, planning)


def build(entry, ctx, *, check: bool = True, planning: bool = False) -> LaunchSpec:
    """Entry -> LaunchSpec for umu-run.

    check=True     runs the preflight checks (blocking) and raises LaunchError.
    planning=True  only for plan and tests: also returns the spec while the adoption of the
                   prefix is still pending. Otherwise AdoptionRequired is always raised, so that a
                   game never starts in a freshly created empty prefix without its save states.
    Only check=True with planning=False is a real start: fresh check of the build. Every
    planning=False reports damage via PROTON_DAMAGED (E101; check=False takes the check from
    the cache for this). Otherwise too a damaged build never starts (alternative or LaunchError).
    """
    start = check and not planning
    # check=False without planning is also a real run with umu-run (installer, launcher): call the hooks
    p = _plan(entry, ctx, start=start, report=not planning)
    if check:
        _check(p, entry, ctx, planning, None, start=start)
    elif p.prefix.adopt and not planning:
        raise AdoptionRequired(*p.prefix.adopt)
    cwd = p.cwd
    if not cwd or (check and not os.path.isdir(cwd)):
        cwd = os.path.dirname(p.exe)
    # E104: umu from PATH (name) or the own ZIP app (full path); without a check it stays with the name
    argv_umu = umu_run(ctx) or UMU_RUN
    argv = [argv_umu, p.exe, *p.args]
    env = p.env
    return LaunchSpec(
        entry_id=entry.id,
        argv=argv,
        env=env,
        unset=p.unset,
        cwd=cwd,
        kind="game",
        freeze=bool(entry.option("freeze")),
        mouse=pad_mode(entry),
        polite_stop=None,             # SIGTERM an umu-run reicht es an alle Nachfahren weiter (03 1.6)
        prelaunch=p.prelaunch,
        title=entry.title,
    )








__all__ = ["FSR4_VERSION", "LEFTOVERS", "NEVER_SET", "SWITCHES", "PROTECTED", "TEXT_WINESERVER",
           "TEXT_FOREIGN_WINE", "TEXT_OTHER_BUILD", "TEXT_THIS_TIME", "PROTON_DAMAGED", "AdoptionRequired", "build",
           "build_env", "build_label", "find_proton", "game_paths", "health_clear", "is_damaged",
           "newest_cachyos", "overrides_env", "prefix_free", "preflight", "proton_health", "required_runtime",
           "wineserver_pids"]
