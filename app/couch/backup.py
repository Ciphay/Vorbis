"""Back up and restore settings (E106, part P11; blueprint docs/research/e103/SPEC.md 9.1).

For a new machine or a Steam Machine: "Vorbis OS Einstellungen <JJJJ-MM-TT HH-MM>.zip"
in ~/Games/backups/couch/einstellungen (like the savegames, E63) or on a mounted drive.

In the ZIP (only these names, all in couch-einstellungen.json with sha256 and size):
  settings.json        settings that are set, without secrets and without values of this machine (BLOCKED)
  library-meta.json    LibraryIndex.export_meta(): own names, favorites, hidden items, options,
                       play times of the transferable IDs (index.transferable)
  home-order.json      order of the Home page per row ({games, apps, media}, E141) and the hidden tiles of the
                       page (hidden: “Files”, “Media Gallery”), only transferable IDs; a backup from before E141
                       with only "games" remains readable
  sessions.json        session history, only transferable IDs
  art/choices.json     image matches chosen by hand, art/images.json + art/user/<n>-<art>.<jpg|png>: own images
  browser-prefs.json   browser preferences (favorites, start page, search, zoom, ad blocker)
  terminal-prefs.json  font size of the terminal
Never: SteamGridDB key, logins (*-token.json, Epic, cookies), WebKit data, <state>,
<config>/sicherung. Only what is explicitly named here is read; nothing is searched.

Restoring checks the ZIP completely before it changes anything (read_backup: at most 50 MB and 2000
entries, no "..", no absolute names, no links, no folders, only known names, format 1,
every checksum), then backs up the own state ("… before-apply.zip") and applies the chosen parts
through the running services (host, filled by wiring_backup.py): settings via config.set (only
keys from config.DEFAULTS, value typed as there and within the allowed range), library and
sessions via the index (only it writes library.json, E28), order via
wiring_home.write_orders (merged per row), own images via ArtResolver.set_user_art (checks the image). The image choice
(art/choices.json) and the preferences are written atomically as new files; they take effect after the
restart of Vorbis OS or the next time the browser and terminal are opened. Nothing is deleted;
what is already chosen here (image, image choice) stays. Restoring twice gives the same result.
Everything here blocks: call only in the worker thread.
"""
from __future__ import annotations

import copy
import hashlib
import io
import json
import os
import re
import stat
import tempfile
import time
import zipfile
from dataclasses import dataclass, field
from typing import Any, Callable

from . import PRODUCT, VERSION, config as config_mod, jsontext, log, paths, system
from .library.index import transferable

_log = log.get("backup")

FORMAT = 1
MANIFEST = "couch-settings.json"
LEGACY_MANIFEST = "couch-einstellungen.json"          # backups made before 2026-11-21
PREFIX = "Vorbis OS Einstellungen "
SAFETY_NOTE = "before-apply"
LEGACY_SAFETY_NOTE = "vor-übernahme"
MAX_ZIP = 50 * 1024 * 1024              # size of the file and sum of the unpacked entries
MAX_FILES = 2000
MAX_JSON = 8 * 1024 * 1024              # per JSON file in the ZIP
MAX_IMAGE = 8 * 1024 * 1024             # per own image; larger ones stay on the old machine
IMAGE_BUDGET = 40 * 1024 * 1024         # all images together (the ZIP stays below MAX_ZIP)
PARTS = ("settings", "games", "order", "sessions", "art", "prefs")
ORDER_ROWS = ("games", "apps", "media")                         # like wiring_home.ROWS
ORDER_HIDDEN = "hidden"                                         # like wiring_home.HIDDEN
ORDER_TILES = ("sys:files", "sys:gallery")                      # like wiring_home.TILES: tiles of the page, the same everywhere
ART_KINDS = ("tile", "cover", "hero", "logo", "icon")          # like library/art.py KINDS
USER_PREFIX = "user-"                                           # like library/art.py USER_PREFIX
TERMINAL_FONT = (14, 40)                                        # like terminal/window.py FONT_MIN, FONT_MAX

# Settings that never travel along: secrets and values tied to this machine (TV,
# disks, adapters). library.roms is set per machine by the existing-install migration or the wizard (E105).
BLOCKED_KEYS = frozenset((
    "library.sgdb_key", "input.bt_adapter", "audio.sink", "display.hdr", "display.hdr_confirmed",
    "display.sdr_brightness", "display.vrr", "display.area_scale", "library.games_disk", "emu.root",
    "install.games_root", "games.prefix_root", "library.roms",
    "ui.background_image"))                     # path on this machine (E121); if the file is missing, the game images apply
BLOCKED_PREFIXES = ("hints.",)
# Allowed values beyond the type. What is missing here is checked by the services themselves when reading (perf,
# accessories): numbers from, to …
RANGES: dict[str, tuple] = {
    "audio.ui_volume": (0.0, 1.0), "notify.seconds": (2, 30), "shell.launch_timeout": (10, 600),
    "shell.resume_delay_ms": (0, 5000), "install.reserve_gib": (0, 1000), "install.trash_days": (1, 365),
    "ui.saver_after": (0, 1440), "power.sleep_after": (0, 1440), "power.sleep_after_media": (0, 1440),
    "input.idle_off_minutes": (0, 1440), "input.ps_long_ms": (200, 5000), "input.ps_quit_ms": (1000, 10000),
    "input.mouse_speed": (0.25, 4.0), "perf.fps_limit": (0, 1000),
}
# … and choices
CHOICES: dict[str, tuple] = {
    "ui.scale": (1.0, 1.1, 1.2), "audio.ui_pack": ("couch", "vorbis"), "saves.keep": (5, 10, 20),
    "browser.app": ("couch", "chrome"), "input.capture_button": ("ps-create", "create"),
    "display.game_resolution": ("native", "1440p", "1080p"),
    "display.scaling_filter": ("linear", "nearest", "fsr", "nis"),
}
_NAMES = re.compile(r"(settings|library-meta|home-order|sessions|browser-prefs|terminal-prefs)\.json"
                    r"|art/(choices|images)\.json|art/user/\d{1,5}-(tile|cover|hero|logo|icon)\.(jpg|png)")
_URL = re.compile(r"https?://[^\s\x00-\x1f]{1,2040}")
_HEX32 = re.compile(r"[0-9a-f]{32}")
DAMAGED = "This backup is damaged or wasn't made by the Vorbis OS."


class BackupError(Exception):
    """Error with a German sentence for the UI; nothing was changed."""

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


@dataclass
class Host:
    """What backup.py needs from the running Home (wiring_backup.py fills it; tests with real services in the
    sandbox). Reading and writing of the index and the settings runs there in the main loop."""
    settings: Callable[[], dict]                        # config.all()
    set_setting: Callable[[str, Any], None]             # config.set
    export_meta: Callable[[], dict]
    import_meta: Callable[[dict], dict]
    export_sessions: Callable[[], list]
    import_sessions: Callable[[list], dict]
    known: Callable[[str], bool]                        # does the entry exist here (steam:<appid> always)?
    entry_ids: Callable[[], list]                       # IDs of the library (for own images)
    read_orders: Callable[[], dict]                     # wiring_home.read_orders: {games, apps, media, hidden}
    write_orders: Callable[[dict], Any]                 # wiring_home.write_orders: only the named lists
    art_dir: Callable[[], str]                          # <data>/art
    entry_art_dir: Callable[[str], str]                 # <data>/art/<safe_id>
    set_user_art: Callable[[str, str, str], Any] | None = None
    proton_exists: Callable[[str], bool] = lambda name: False
    running_apps: Callable[[], list] = lambda: []       # running apps whose preferences are taken over
    after_apply: Callable[[], Any] = lambda: None       # re-read the library (images)
    browser_prefs: str = ""
    terminal_prefs: str = ""


@dataclass
class Backup:
    path: str
    manifest: dict
    files: dict = field(default_factory=dict)           # name -> bytes (checked)

    def json(self, name: str, default: Any = None) -> Any:
        blob = self.files.get(name)
        if blob is None:
            return default
        try:
            return json.loads(blob.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError):
            raise BackupError(DAMAGED + " (%s)" % name) from None


# ---------------------------------------------------------------- Places
def default_dir() -> str:
    """~/Games/backups/couch/einstellungen; in test mode under <COUCH_TEST_ROOT>/home (paths.user_place)."""
    return paths.user_place(os.path.join("Games", "backups", "couch", "einstellungen"))


_NET_FS = ("cifs", "smb", "nfs", "9p", "sshfs", "fuse.sshfs", "davfs", "fuse.davfs", "afs", "ceph", "fuse.rclone")


def _mount_types(mountinfo: str = "/proc/self/mountinfo") -> dict[str, str]:
    out: dict[str, str] = {}
    try:
        with open(mountinfo, encoding="utf-8", errors="surrogateescape") as f:
            for line in f:
                left, _sep, right = line.partition(" - ")
                fields = left.split()
                if len(fields) >= 5 and right:
                    out[fields[4].replace("\\040", " ")] = right.split()[0]
    except OSError:
        pass
    return out


def drives() -> list[str]:
    """Mounted drives (top level): /run/media/<user>/*, /run/media/* (older SteamOS
    versions), /media/<user>/*; only real mount points, no network drives (they can hang).
    Never mounted by itself. In test mode the folders under <COUCH_TEST_ROOT>/media."""
    root = paths.test_root()
    if paths.test_mode():
        base = os.path.join(root, "media") if root else ""
        try:
            return sorted(os.path.join(base, n) for n in os.listdir(base)
                          if os.path.isdir(os.path.join(base, n)) and not os.path.islink(os.path.join(base, n)))
        except OSError:
            return []
    user = paths.user_name()
    types = _mount_types()
    found: list[str] = []
    for base in (os.path.join("/run/media", user), "/run/media", os.path.join("/media", user)):
        try:
            names = sorted(os.listdir(base))
        except OSError:
            continue
        for name in names:
            p = os.path.join(base, name)
            fs = types.get(p, "")
            if p not in found and fs and not fs.startswith(_NET_FS) and os.path.ismount(p):
                found.append(p)
    return found


def roots() -> list[str]:
    """Where backups lie and may go: the default folder (even if ~/Games is a link to another
    disk), the own home and the drives; in test mode only the sandbox."""
    if paths.test_mode():
        root = paths.test_root()
        return [os.path.realpath(root)] if root else []
    return [os.path.realpath(default_dir()), os.path.realpath(paths.home())] + [os.path.realpath(d) for d in drives()]


def allowed(path: str) -> bool:
    return isinstance(path, str) and os.path.isabs(path) and paths.is_under(path, roots())


def system_label() -> str:
    """Name of the system without host name ("Bazzite 43", "SteamOS 3.8 · Steam Machine")."""
    try:
        from . import sysdetect                 # E104 (part P2); if it is missing, os-release applies
        d = sysdetect.detect()
        name = " ".join(str(x) for x in (d["os"].get("name"), d["os"].get("version")) if x)
        device = {"steam-machine": "Steam Machine", "steam-deck": "Steam Deck"}.get(d.get("device") or "", "")
        if name:
            return name + (" · " + device if device else "")
    except Exception:
        pass
    try:
        with open("/etc/os-release", encoding="utf-8", errors="replace") as f:
            values = dict(line.strip().split("=", 1) for line in f if "=" in line)
        return (values.get("PRETTY_NAME") or values.get("NAME") or "").strip().strip('"')[:80]
    except (OSError, ValueError):
        return ""


# ---------------------------------------------------------------- Settings
def blocked(key: str) -> bool:
    return key in BLOCKED_KEYS or key.startswith(BLOCKED_PREFIXES)


def settings_of(values: dict) -> dict:
    """What from config.all() goes into the backup: known keys with their own value, without BLOCKED."""
    out = {}
    for key, default in config_mod.DEFAULTS.items():
        if key in values and not blocked(key) and values[key] != default:
            out[key] = copy.deepcopy(values[key])
    return out


def check_setting(key: str, value: Any, proton_exists: Callable[[str], bool] = lambda n: False) -> Any:
    """Bring a value from a backup into the form of config.DEFAULTS; ValueError if it does not fit."""
    if not isinstance(key, str) or key not in config_mod.DEFAULTS or blocked(key):
        raise ValueError("unknown or locked key")
    default = config_mod.DEFAULTS[key]
    if isinstance(default, bool):
        if not isinstance(value, bool):
            raise ValueError("On/Off expected")
    elif isinstance(default, int):
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value != int(value):
            raise ValueError("integer expected")
        value = int(value)
    elif isinstance(default, float):
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value:
            raise ValueError("Number expected")
        value = float(value)
    elif isinstance(default, str):
        if not isinstance(value, str) or len(value) > 4096 or "\x00" in value:
            raise ValueError("Text expected")
    elif isinstance(default, dict):
        if not isinstance(value, dict) or len(jsontext.dumps(value)) > 16384:
            raise ValueError("Object expected")
        value = copy.deepcopy(value)
    else:
        raise ValueError("Unknown value type")
    if key in RANGES and not RANGES[key][0] <= value <= RANGES[key][1]:
        raise ValueError("out of range")
    if key in CHOICES and value not in CHOICES[key]:
        raise ValueError("this selection doesn't exist")
    if key == "games.proton" and value and not proton_exists(value):
        raise ValueError("this Proton version doesn't exist here")
    if key == "store.itch_client_id" and value and not _HEX32.fullmatch(value):
        raise ValueError("no app ID")
    if key == "browser.home" and value and not _URL.fullmatch(value):
        raise ValueError("no address")
    if key == "browser.search" and value and ("%s" not in value or not _URL.fullmatch(value.replace("%s", "x"))):
        raise ValueError("no search address")
    if key == "input.lightbar" and not (set(value) <= {"color", "brightness"}
                                        and isinstance(value.get("color", ""), str)
                                        and isinstance(value.get("brightness", 100), (int, float))):
        raise ValueError("no light bar")
    return value


# ---------------------------------------------------------------- Backing up
def _dumps(data: Any) -> bytes:
    return (jsontext.dumps(data, indent=1, sort_keys=True) + "\n").encode("utf-8")


def _read_json_file(path: str) -> Any:
    try:
        st = os.lstat(path)
        if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_JSON:
            return None
        with open(path, "rb") as f:
            return json.loads(f.read().decode("utf-8", errors="replace"))
    except (OSError, ValueError, RecursionError):
        return None


def browser_prefs_of(path: str) -> dict | None:
    """Browser preferences in the form it stores itself (via its own check)."""
    if not path or not os.path.isfile(path) or os.path.islink(path):
        return None
    from .browser.prefs import Prefs
    p = Prefs(path)
    return {"zoom": p.zoom, "home": p.home, "search": p.search, "adblock": p.adblock, "favorites": p.favorites}


def terminal_prefs_of(path: str) -> dict | None:
    data = _read_json_file(path) if path else None
    font = data.get("font") if isinstance(data, dict) else None
    if isinstance(font, bool) or not isinstance(font, int) or not TERMINAL_FONT[0] <= font <= TERMINAL_FONT[1]:
        return None
    return {"font": font}


def _user_images(host: Host) -> list[tuple[str, str, str]]:
    """(ID, kind, path) of the own images of transferable entries; only real files, no links."""
    out = []
    budget = IMAGE_BUDGET
    for entry_id in sorted({i for i in host.entry_ids() if transferable(i)}):
        folder = host.entry_art_dir(entry_id)
        if not folder or os.path.islink(folder):
            continue
        for kind in ART_KINDS:
            for ext in (".jpg", ".png"):
                p = os.path.join(folder, USER_PREFIX + kind + ext)
                try:
                    st = os.lstat(p)
                except OSError:
                    continue
                if stat.S_ISREG(st.st_mode) and 0 < st.st_size <= min(MAX_IMAGE, budget):
                    budget -= st.st_size
                    out.append((entry_id, kind, p))
                    break
    return out


def collect(host: Host) -> tuple[dict[str, bytes], dict]:
    """Content of the backup: (name -> bytes, count per part)."""
    files: dict[str, bytes] = {}
    counts = {part: 0 for part in PARTS}
    settings = settings_of(host.settings())
    files["settings.json"] = _dumps(settings)
    counts["settings"] = len(settings)
    meta = {k: v for k, v in host.export_meta().items() if transferable(k)}
    files["library-meta.json"] = _dumps(meta)
    counts["games"] = len(meta)
    orders = order_lists(host.read_orders())
    files["home-order.json"] = _dumps(orders)
    counts["order"] = sum(len(ids) for ids in orders.values())
    sessions = [s for s in host.export_sessions() if isinstance(s, dict) and transferable(s.get("id"))]
    files["sessions.json"] = _dumps({"version": 1, "sessions": sessions})
    counts["sessions"] = len(sessions)
    choices = _read_json_file(os.path.join(host.art_dir(), "choices.json"))
    choices = {k: v for k, v in choices.items() if transferable(k) and isinstance(v, dict)} \
        if isinstance(choices, dict) else {}
    files["art/choices.json"] = _dumps(choices)
    images = []
    for n, (entry_id, kind, path) in enumerate(_user_images(host), 1):
        name = "art/user/%d-%s%s" % (n, kind, os.path.splitext(path)[1])
        try:
            with open(path, "rb") as f:
                files[name] = f.read(MAX_IMAGE + 1)
        except OSError:
            continue
        images.append({"id": entry_id, "kind": kind, "file": name})
    files["art/images.json"] = _dumps(images)
    counts["art"] = len(choices) + len(images)
    for name, value in (("browser-prefs.json", browser_prefs_of(host.browser_prefs)),
                        ("terminal-prefs.json", terminal_prefs_of(host.terminal_prefs))):
        if value is not None:
            files[name] = _dumps(value)
            counts["prefs"] += 1
    return files, counts


def file_name(now: float, note: str = "") -> str:
    stamp = time.strftime("%Y-%m-%d %H-%M", time.localtime(now))
    return PREFIX + stamp + (" " + note if note else "") + ".zip"


def export_zip(host: Host, folder: str | None = None, now: float | None = None, note: str = "") -> dict:
    """Builds the backup in folder (default default_dir()). Atomic: first a partial file next to it, then
    rename without replacing an existing backup (same minute: " (2)"). {path, size, counts}."""
    now = time.time() if now is None else now
    if folder is None:
        folder = default_dir()
        os.makedirs(folder, mode=0o700, exist_ok=True)
    if not allowed(folder) or not os.path.isdir(folder):
        raise BackupError("The Vorbis OS can't back up to that location.")
    files, counts = collect(host)
    manifest = {"format": FORMAT, "product": PRODUCT, "version": VERSION, "created": int(now),
                "system": system_label(), "counts": counts,
                "files": [{"name": n, "sha256": hashlib.sha256(b).hexdigest(), "size": len(b)}
                          for n, b in sorted(files.items())]}
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        stamp = time.localtime(now)[:6]
        for name, blob in [(MANIFEST, _dumps(manifest))] + sorted(files.items()):
            info = zipfile.ZipInfo(name, date_time=max(stamp, (1980, 1, 1, 0, 0, 0)))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = (stat.S_IFREG | 0o600) << 16
            zf.writestr(info, blob)
    blob = buf.getvalue()
    if len(blob) > MAX_ZIP:
        raise BackupError("The backup would be larger than 50 MB. Remove a few of your own images and try again.")
    base = file_name(now, note)
    for n in range(1, 100):
        target = os.path.join(folder, base if n == 1 else base[:-4] + " (%d).zip" % n)
        if os.path.lexists(target):
            continue
        try:
            system.write_atomic(target, blob, replace=False)    # never over an existing backup
        except FileExistsError:
            continue                            # just created (second backup in the same minute)
        except OSError as e:
            raise BackupError("Couldn't write the backup: %s" % (e.strerror or e)) from None
        break
    else:
        raise BackupError("The backup couldn't be written: there are already too many from this minute.")
    _log.info("Settings backed up: %s (%d bytes, %s)", target, len(blob), counts)
    return {"path": target, "size": len(blob), "counts": counts}


# ---------------------------------------------------------------- Checking
def _check_name(name: str) -> bool:
    if not name or len(name) > 255 or name.startswith("/") or "\\" in name or ":" in name:
        return False
    if any(ord(c) < 32 for c in name):
        return False
    parts = name.split("/")
    return all(p not in ("", ".", "..") for p in parts)


def read_backup(path: str) -> Backup:
    """Opens and checks a backup completely; BackupError with a reason if something is wrong."""
    if not isinstance(path, str) or not path.endswith(".zip") or not allowed(path):
        raise BackupError("This file isn't in an allowed location.")
    try:
        st = os.lstat(path)
    except OSError:
        raise BackupError("The backup no longer exists.") from None
    if stat.S_ISLNK(st.st_mode):
        raise BackupError("This backup is a link. The Vorbis OS only opens real files.")
    if not stat.S_ISREG(st.st_mode):
        raise BackupError(DAMAGED)
    if st.st_size > MAX_ZIP:
        raise BackupError("The backup is larger than 50 MB. The Vorbis OS doesn't create backups that large.")
    try:
        zf = zipfile.ZipFile(path)
    except (zipfile.BadZipFile, OSError, ValueError):
        raise BackupError(DAMAGED) from None
    with zf:
        infos = zf.infolist()
        if len(infos) > MAX_FILES:
            raise BackupError(DAMAGED + " (too many entries)")
        names: set[str] = set()
        total = 0
        for info in infos:
            name = info.filename
            if not _check_name(name):
                raise BackupError(DAMAGED + " (name “%s”)" % name[:80])
            if info.is_dir() or stat.S_ISDIR(info.external_attr >> 16):
                raise BackupError(DAMAGED + " (folder “%s”)" % name[:80])
            if stat.S_ISLNK(info.external_attr >> 16):
                raise BackupError(DAMAGED + " (symlink “%s”)" % name[:80])
            if name in names:
                raise BackupError(DAMAGED + " (duplicate: “%s”)" % name[:80])
            if name not in (MANIFEST, LEGACY_MANIFEST) and not _NAMES.fullmatch(name):
                raise BackupError(DAMAGED + " (unknown: “%s”)" % name[:80])
            names.add(name)
            total += info.file_size
            if info.file_size > MAX_ZIP or total > MAX_ZIP:
                raise BackupError("Unpacked, the backup is larger than 50 MB.")
        mname = MANIFEST if MANIFEST in names else LEGACY_MANIFEST
        if mname not in names:
            raise BackupError(DAMAGED)
        try:
            manifest = json.loads(_read_member(zf, mname, MAX_JSON).decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError):
            raise BackupError(DAMAGED) from None
        if not isinstance(manifest, dict) or manifest.get("product") != PRODUCT:
            raise BackupError(DAMAGED)
        if manifest.get("format") != FORMAT:
            raise BackupError("This backup comes from a newer version of the Vorbis OS. Update first.")
        listed = manifest.get("files")
        if not isinstance(listed, list) or not all(isinstance(f, dict) for f in listed):
            raise BackupError(DAMAGED)
        by_name = {f.get("name"): f for f in listed}
        if len(by_name) != len(listed) or set(by_name) != names - {mname}:
            raise BackupError(DAMAGED + " (table of contents)")
        files: dict[str, bytes] = {}
        for name, f in sorted(by_name.items()):
            limit = MAX_IMAGE if name.startswith("art/user/") else MAX_JSON
            blob = _read_member(zf, name, limit)
            if len(blob) != f.get("size") or hashlib.sha256(blob).hexdigest() != f.get("sha256"):
                raise BackupError(DAMAGED + " (checksum of “%s”)" % name)
            files[name] = blob
    return Backup(path=path, manifest=manifest, files=files)


def _read_member(zf: zipfile.ZipFile, name: str, limit: int) -> bytes:
    try:
        with zf.open(name) as f:
            blob = f.read(limit + 1)
    except (zipfile.BadZipFile, OSError, ValueError, RuntimeError, EOFError, NotImplementedError):
        raise BackupError(DAMAGED + " (“%s” can't be read)" % name) from None
    if len(blob) > limit:
        raise BackupError(DAMAGED + " (“%s” is too large)" % name)
    return blob


# ---------------------------------------------------------------- List and preview
def describe(path: str) -> dict:
    """A list entry; reads only the table of contents (ok False if it is no good)."""
    st = os.lstat(path)
    item = {"path": path, "name": os.path.basename(path)[:-4], "size": st.st_size, "created": int(st.st_mtime),
            "version": "", "system": "", "counts": {}, "safety": any(n in os.path.basename(path) for n in (SAFETY_NOTE, LEGACY_SAFETY_NOTE)), "ok": False}
    try:
        with zipfile.ZipFile(path) as zf:
            manifest = json.loads(_read_member(zf, MANIFEST if MANIFEST in zf.namelist() else LEGACY_MANIFEST,
                                               1024 * 1024).decode("utf-8"))
        if isinstance(manifest, dict) and manifest.get("product") == PRODUCT:
            created = manifest.get("created")
            if isinstance(created, int) and not isinstance(created, bool) and created > 0:
                item["created"] = created
            item["version"] = str(manifest.get("version") or "")[:40]
            item["system"] = str(manifest.get("system") or "")[:80]
            counts = manifest.get("counts")
            item["counts"] = {k: int(v) for k, v in counts.items() if k in PARTS and isinstance(v, int)} \
                if isinstance(counts, dict) else {}
            item["ok"] = manifest.get("format") == FORMAT
    except (zipfile.BadZipFile, OSError, ValueError, KeyError, UnicodeDecodeError, BackupError, RecursionError):
        pass
    return item


def list_backups(extra: str | None = None) -> list[dict]:
    """Backups in the default folder, on the top level of every drive and in extra; newest first."""
    mounted = drives()
    folders = [default_dir()] + mounted + ([extra] if extra and allowed(extra) else [])
    seen: set[str] = set()
    out = []
    for folder in folders:
        try:
            names = os.listdir(folder)
        except OSError:
            continue
        for name in names:
            if not (name.startswith(PREFIX) and name.endswith(".zip")):
                continue
            path = os.path.join(folder, name)
            real = os.path.realpath(path)
            try:
                st = os.lstat(path)
            except OSError:
                continue
            if real in seen or not stat.S_ISREG(st.st_mode) or st.st_size > MAX_ZIP:
                continue
            seen.add(real)
            item = describe(path)
            item["drive"] = os.path.basename(folder) if folder in mounted else ""
            out.append(item)
    out.sort(key=lambda i: (i["created"], i["name"]), reverse=True)
    return out


def _proton_filtered(meta: dict, proton_exists: Callable[[str], bool]) -> dict:
    """Own Proton version per game only if it exists here (otherwise the game would not start)."""
    out = {}
    for entry_id, rec in meta.items():
        if isinstance(rec, dict) and isinstance(rec.get("options"), dict) and rec["options"].get("proton"):
            name = rec["options"]["proton"]
            if not (isinstance(name, str) and proton_exists(name)):
                rec = {**rec, "options": {k: v for k, v in rec["options"].items() if k != "proton"}}
        out[entry_id] = rec
    return out


def _parts(backup: Backup) -> dict:
    """The parts of a checked backup in their form (missing parts empty)."""
    settings = backup.json("settings.json", {})
    meta = backup.json("library-meta.json", {})
    order = backup.json("home-order.json", {})
    sessions = backup.json("sessions.json", {})
    choices = backup.json("art/choices.json", {})
    images = backup.json("art/images.json", [])
    return {
        "settings": settings if isinstance(settings, dict) else {},
        "meta": meta if isinstance(meta, dict) else {},
        "order": order_lists(order),
        "sessions": (sessions.get("sessions") if isinstance(sessions, dict) else None) or [],
        "choices": choices if isinstance(choices, dict) else {},
        "images": [i for i in images if isinstance(i, dict) and i.get("file") in backup.files
                   and i.get("kind") in ART_KINDS and transferable(i.get("id"))] if isinstance(images, list) else [],
        "browser": backup.json("browser-prefs.json"),
        "terminal": backup.json("terminal-prefs.json"),
    }


def preview(backup: Backup, host: Host) -> dict:
    """What restoring would do (blueprint 4.3 backup.inspect: apply {settings, games, skipped, order,
    art, sessions}, plus prefs and per part whether there is anything)."""
    p = _parts(backup)
    settings = 0
    for key, value in p["settings"].items():
        try:
            check_setting(key, value, host.proton_exists)
            settings += 1
        except ValueError:
            pass
    games = [i for i, rec in p["meta"].items() if transferable(i) and isinstance(rec, dict) and host.known(i)]
    skipped = len(p["meta"]) - len(games)
    sessions = sum(1 for s in p["sessions"] if isinstance(s, dict) and transferable(s.get("id")) and host.known(s["id"]))
    art = sum(1 for i, rec in p["choices"].items() if transferable(i) and isinstance(rec, dict) and host.known(i)) \
        + sum(1 for i in p["images"] if host.known(i["id"]))
    prefs = int(isinstance(p["browser"], dict)) + int(isinstance(p["terminal"], dict))
    order = sum(len(ids) for ids in p["order"].values())
    apply = {"settings": settings, "games": len(games), "skipped": skipped, "order": order,
             "art": art, "sessions": sessions, "prefs": prefs}
    available = {"settings": settings, "games": len(games), "order": order, "sessions": sessions,
                 "art": art, "prefs": prefs}
    return {"apply": apply, "parts": [{"id": part, "count": available[part]} for part in PARTS if available[part]]}


# ---------------------------------------------------------------- Restoring
def _clean_choice(rec: Any) -> dict | None:
    """Remembered image match (library/artfetch.py set_choice) in checked form."""
    if not isinstance(rec, dict) or not isinstance(rec.get("source"), str) or not isinstance(rec.get("ref"), str):
        return None
    if not rec["source"] or not rec["ref"] or len(rec["source"]) > 40 or len(rec["ref"]) > 200:
        return None
    out = {"source": rec["source"], "ref": rec["ref"], "name": str(rec.get("name") or "")[:200]}
    t = rec.get("time")
    out["time"] = int(t) if isinstance(t, (int, float)) and not isinstance(t, bool) and t > 0 else 0
    images = rec.get("images")
    if isinstance(images, dict):
        clean = {}
        for kind, items in images.items():
            if kind in ART_KINDS and isinstance(items, list):
                good = [{"url": i["url"], "width": i.get("width") if isinstance(i.get("width"), int) else None,
                         "height": i.get("height") if isinstance(i.get("height"), int) else None}
                        for i in items[:3] if isinstance(i, dict) and isinstance(i.get("url"), str) and _URL.fullmatch(i["url"])]
                if good:
                    clean[kind] = good
        if clean:
            out["images"] = clean
    return out


def _has_user_image(folder: str, kind: str) -> bool:
    try:
        return any(n.startswith(USER_PREFIX + kind + ".") for n in os.listdir(folder))
    except OSError:
        return False


def _apply_art(p: dict, backup: Backup, host: Host) -> tuple[int, int]:
    applied = skipped = 0
    path = os.path.join(host.art_dir(), "choices.json")
    have = _read_json_file(path)
    have = have if isinstance(have, dict) else {}
    changed = False
    for entry_id, rec in sorted(p["choices"].items()):
        clean = _clean_choice(rec)
        if clean is None or not transferable(entry_id) or not host.known(entry_id):
            skipped += 1
            continue
        if entry_id in have:                                    # already chosen here: that stays
            continue
        have[entry_id] = clean
        changed = True
        applied += 1
    if changed:
        if os.path.islink(host.art_dir()) or os.path.islink(path):
            raise BackupError("The image folder is a symlink; the image choice wasn't applied.")
        system.write_atomic(path, jsontext.dumps(have, sort_keys=True))
    if not p["images"]:
        return applied, skipped
    if host.set_user_art is None:
        return applied, skipped + len(p["images"])
    work = tempfile.mkdtemp(prefix="couch-backup-")              # own throwaway folder (E99)
    own: list[str] = []
    try:
        for n, item in enumerate(p["images"]):
            if not host.known(item["id"]):
                skipped += 1
                continue
            folder = host.entry_art_dir(item["id"])
            if folder and _has_user_image(folder, item["kind"]):
                continue                                        # own image stays here
            tmp = os.path.join(work, "%d%s" % (n, os.path.splitext(item["file"])[1]))
            with open(tmp, "wb") as f:
                f.write(backup.files[item["file"]])
            own.append(tmp)
            try:
                host.set_user_art(item["id"], item["kind"], tmp)
                applied += 1
            except Exception as e:                              # not a readable image: skipped
                _log.warning("Image for %s (%s) not restored: %s", item["id"], item["kind"], e)
                skipped += 1
    finally:
        for f in own:                                           # only the own files, then the empty folder
            try:
                os.unlink(f)
            except OSError:
                pass
        try:
            os.rmdir(work)
        except OSError:
            _log.warning("Throwaway folder %s is not empty and is left in place", work)
    return applied, skipped


def _apply_prefs(p: dict, host: Host) -> tuple[int, int]:
    applied = skipped = 0
    if isinstance(p["browser"], dict) and host.browser_prefs:
        from .browser.prefs import Prefs
        work = tempfile.mkdtemp(prefix="couch-backup-")
        tmp = os.path.join(work, "prefs.json")
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(jsontext.dumps(p["browser"]))
            prefs = Prefs(tmp)                                  # the browser's own check
        finally:
            try:                                                # the own file, then the empty folder (E99)
                os.unlink(tmp)
            except OSError:
                pass
            try:
                os.rmdir(work)
            except OSError:
                pass
        data = {"zoom": prefs.zoom, "home": prefs.home, "search": prefs.search, "adblock": prefs.adblock,
                "favorites": prefs.favorites}
        system.write_atomic(host.browser_prefs, jsontext.dumps(data, indent=1))
        applied += 1
    elif p["browser"] is not None:
        skipped += 1
    terminal = p["terminal"]
    font = terminal.get("font") if isinstance(terminal, dict) else None
    if isinstance(font, int) and not isinstance(font, bool) and TERMINAL_FONT[0] <= font <= TERMINAL_FONT[1] \
            and host.terminal_prefs:
        system.write_atomic(host.terminal_prefs, json.dumps({"font": font}))
        applied += 1
    elif terminal is not None:
        skipped += 1
    return applied, skipped


def order_id(entry_id: Any) -> bool:
    """Does this identifier belong in the transferred order? Transferable entries and the tiles of the page (E141)."""
    return transferable(entry_id) or entry_id in ORDER_TILES


def order_lists(data: Any) -> dict:
    """{games, apps, media, hidden} from home-order.json (backup or this machine), only transferable identifiers.
    A file from before E141 with only "games" gives empty lists for the rest. hidden takes only ORDER_TILES."""
    data = data if isinstance(data, dict) else {}
    out = {}
    for row in ORDER_ROWS + (ORDER_HIDDEN,):
        ids = data.get(row) if isinstance(data.get(row), list) else []
        seen: set = set()
        keep = []
        for i in ids:
            ok = i in ORDER_TILES if row == ORDER_HIDDEN else (order_id(i) and (row != "games" or transferable(i)))
            if isinstance(i, str) and ok and i not in seen:
                seen.add(i)
                keep.append(i)
        out[row] = keep
    return out


def merge_order(saved: list, current: list) -> list:
    """Order of the backup, then the tiles of this machine that it does not know (in their sequence)."""
    first = [i for i in saved if isinstance(i, str) and order_id(i)]
    known = set(first)
    return first + [i for i in current if isinstance(i, str) and i not in known]


def apply(path: str, parts: Any, host: Host, now: float | None = None) -> dict:
    """Restores a backup. First check, then back up the own state (… before-apply.zip in the
    default folder), then the chosen parts (default all). BackupError as long as nothing is changed."""
    now = time.time() if now is None else now
    backup = read_backup(path)
    wanted = [x for x in (parts if isinstance(parts, list) else PARTS) if x in PARTS]
    if not wanted:
        raise BackupError("Select at least one part.")
    safety = export_zip(host, None, now, note=SAFETY_NOTE)["path"]
    p = _parts(backup)
    applied = {part: 0 for part in wanted}
    skipped = {part: 0 for part in wanted}
    try:
        if "settings" in wanted:
            for key, value in sorted(p["settings"].items()):
                try:
                    value = check_setting(key, value, host.proton_exists)
                except ValueError:
                    skipped["settings"] += 1
                    continue
                host.set_setting(key, value)
                applied["settings"] += 1
        if "games" in wanted:
            result = host.import_meta(_proton_filtered(p["meta"], host.proton_exists))
            applied["games"] = int(result.get("applied") or 0)
            skipped["games"] = len(result.get("skipped") or [])
        if "order" in wanted and any(p["order"].values()):
            # per row (E141): the sequence of the backup first, what is only here behind it; hidden tiles of the
            # page are added. Rows that the backup does not name (backup from before E141), stay as they are
            here = host.read_orders()
            changes = {row: merge_order(ids, here.get(row) or []) for row, ids in p["order"].items() if ids}
            host.write_orders(changes)
            applied["order"] = sum(len(ids) for ids in p["order"].values())
        if "sessions" in wanted:
            result = host.import_sessions(p["sessions"])
            applied["sessions"] = int(result.get("applied") or 0)
            skipped["sessions"] = int(result.get("skipped") or 0)
        if "art" in wanted:
            applied["art"], skipped["art"] = _apply_art(p, backup, host)
        if "prefs" in wanted:
            applied["prefs"], skipped["prefs"] = _apply_prefs(p, host)
    except BackupError as e:
        raise BackupError("%s Your previous state is backed up: %s" % (e.message, os.path.basename(safety))) from None
    except Exception as e:
        _log.exception("Applying backup from %s", path)
        raise BackupError("Applying failed partway through (%s). Your previous state is backed up: %s"
                          % (type(e).__name__, os.path.basename(safety))) from None
    try:
        host.after_apply()
    except Exception:
        _log.exception("After applying")
    later = [str(t) for t in host.running_apps() if t] if "prefs" in wanted and applied.get("prefs") else []
    message = "Applied. Some parts only take effect after the Vorbis OS restarts."
    if later:
        message += " %s will pick up the preferences the next time it opens." % " and ".join(later)
    _log.info("Backup %s restored: %s, skipped %s", path, applied, skipped)
    return {"ok": True, "applied": applied, "skipped": skipped, "safety": safety, "restart": True, "message": message}
