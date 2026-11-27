"""Saves of an entry (blueprint E63): find folders, back up, restore.

Wish 2026-10-18: "I would also like to be able to back up the savegames of a game entry. And have it
show me in which folder they are. So the whole path."

Windows games save in the prefix (Proton/Wine) under drive_c/users/<name>/… in a different place
depending on the game. find() searches the usual places (AppData Local/LocalLow/Roaming, Documents,
Documents/My Games, Saved Games, subfolders "Save…" in the game folder) and rates every folder:
words of the title in the path, save files in it, size, latest change. Linux games: in the
home folder (~/.local/share, ~/.config), only folders with a word of the title. Steam games: plus
userdata/<account>/<AppID> (Steam Cloud). The best one with enough points applies if nothing
else is chosen in the entry (option "saves").

Emulator games (E99): Eden stores saves under <nand>/user/save/0000000000000000/<profile>/<TitleID>,
Cemu under <mlc01>/usr/save/<TitleID upper>/<TitleID lower>. Both are only read (settings,
launched.json, the folders); the TitleID comes from the entry or is learned after a session.

Backups: ZIP files in ~/Games/backups/couch/<title>/<date>.zip with couch-backup.json
(entry, title, folder). Automatic backups after playing are named "auto-<date>" (E99).
Restoring first unpacks the backup completely into a staging folder, then makes a
backup of the current state, moves the folder to the trash (never deleted permanently) and puts
the unpacked state in its place.
Standard library only, except Gio for the trash (files.gio_trash).
"""
from __future__ import annotations

import errno
import json
import os
import re
import shutil
import stat
import tempfile
import time
import zipfile
import zlib

from . import jsontext, log, paths

_log = log.get("saves")

MANIFEST = "couch-backup.json"
LEGACY_MANIFEST = "couch-sicherung.json"          # backups made before 2026-11-21
MIN_SCORE = 6
SCAN_FILES = 600                 # look at no more than this many files per folder
LOCATIONS = (("AppData/Local", 2), ("AppData/LocalLow", 2), ("AppData/Roaming", 2), ("Documents/My Games", 1),
             ("Documents", 2), ("Saved Games", 1))
NOISE = {"microsoft", "temp", "tmp", "cache", "caches", "crashdumps", "d3dscache", "nvidia", "nvidia corporation",
         "amd", "openvr", "vulkan", "packages", "unrealengine", "steam", "valve", "programs", "history",
         "mesa_shader_cache", "fontconfig", "pip", "gtk-3.0", "my games", "documents", "desktop", "downloads",
         "pictures", "music", "videos", "templates", "favorites", "links", "contacts", "searches",
         "application data", "local settings", "start menu", "recent", "sendto", "nethood", "printhood",
         "cookies", "temporary internet files", "comms", "connecteddevicesplatform", "epicgameslauncher",
         "ubisoft game launcher", "electronic arts", "ea desktop", "origin", "gog.com", "battle.net", "blizzard entertainment",
         "unity", "squirreltemp", "crashreportclient", "ms-playwright", "nuget", "wine_gecko", "openal"}
STOP = {"the", "and", "edition", "remastered", "remaster", "definitive", "complete", "game", "goty", "deluxe",
        "ultimate", "enhanced", "directors", "cut", "collection", "of", "der", "die", "das", "und"}
SAVE_NAME = re.compile(r"(sav|save|slot|profile|progress|checkpoint|\.dat$|\.sl2$|\.json$)", re.I)
SAVE_DIRS = {"saves", "save", "savegames", "savegame", "saved", "savedata", "storage"}
# Linux games: in the home folder; there a folder only counts if a word of the title is in the path
HOME_LOCATIONS = ((".local/share", 2), (".config", 2), (".config/unity3d", 2))
RECENT = 180 * 86400             # modified in this time: one point more
AUTO_PREFIX = "auto-"            # Name automatischer Sicherungen (E99)
SAFETY_NOTE = "before-restore"
LEGACY_SAFETY_NOTE = "vor-wiederherstellung"
TEXT_BROKEN = "The backup is damaged."
TEXT_NOT_OURS = "This ZIP file isn't a Vorbis OS backup."
TEXT_FAILED = "That didn't work. See the log for details."
TEXT_NO_SPACE = "The drive is full."
TEXT_LEFTOVER = "The extracted files are still next to it in the hidden folder “%s”."
STALE_PART_S = 86400             # half-written ZIP made by hand ("*.zip.neu"), this old: left over from a crash
# What zipfile raises when reading a broken or foreign ZIP (bit errors, half copied, packed
# with a method zipfile does not know): becomes TEXT_BROKEN
_ZIP_ERRORS = (zipfile.BadZipFile, zipfile.LargeZipFile, zlib.error, EOFError, NotImplementedError)


def reason(e: BaseException) -> str:
    """German sentence for the page and the notification (E99). ValueError already carries one here;
    for OSError never the system's English text with a technical path, details go to the log."""
    if isinstance(e, ValueError):
        return str(e)
    if isinstance(e, OSError):
        if e.errno in (errno.ENOSPC, errno.EDQUOT):
            return TEXT_NO_SPACE
        if e.errno == errno.EROFS:
            return "The drive is read-only."
        if e.errno in (errno.EACCES, errno.EPERM):
            return "The Vorbis OS doesn't have permission for that."
    return TEXT_FAILED


def tokens(title: str) -> list[str]:
    words = re.findall(r"[a-z0-9]+", (title or "").lower().replace("ß", "ss"))
    return [w for w in words if len(w) >= 3 and w not in STOP]


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (text or "").lower())


def user_dirs(prefix: str) -> list[str]:
    base = os.path.join(prefix, "drive_c", "users")
    try:
        names = sorted(os.listdir(base))
    except OSError:
        return []
    # "Public" last: some games save under C:\Users\Public\Documents
    names.sort(key=lambda n: n.lower() == "public")
    return [os.path.join(base, n) for n in names if os.path.isdir(os.path.join(base, n))
            and not os.path.islink(os.path.join(base, n))]


def _children(path: str) -> list[str]:
    try:
        return [os.path.join(path, n) for n in sorted(os.listdir(path))
                if os.path.isdir(os.path.join(path, n)) and not os.path.islink(os.path.join(path, n))]
    except OSError:
        return []


def stats(path: str) -> dict:
    """Files, bytes, latest change, save files (at most SCAN_FILES files, without links)."""
    files = size = hits = 0
    newest = 0.0
    save_dir = False
    for base, dirs, names in os.walk(path, followlinks=False):
        dirs[:] = [d for d in dirs if not os.path.islink(os.path.join(base, d))]
        if any(d.lower() in SAVE_DIRS for d in dirs) or os.path.basename(base).lower() in SAVE_DIRS:
            save_dir = True
        for n in names:
            try:
                st = os.lstat(os.path.join(base, n))
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode):
                continue
            files += 1
            size += st.st_size
            newest = max(newest, st.st_mtime)
            if SAVE_NAME.search(n):
                hits += 1
            if files >= SCAN_FILES:
                return {"files": files, "size": size, "mtime": newest, "hits": hits, "save_dir": save_dir}
    return {"files": files, "size": size, "mtime": newest, "hits": hits, "save_dir": save_dir}


def contents(path: str) -> dict:
    """All files of a folder without an upper limit (without links): {"files", "size", "mtime"}.
    For the automatic backup (E99): whether anything changed since the last backup
    and how big it will be must be right for the whole folder, not only for the first files."""
    files = size = 0
    newest = 0.0
    for base, dirs, names in os.walk(path, followlinks=False):
        dirs[:] = [d for d in dirs if not os.path.islink(os.path.join(base, d))]
        for n in names:
            try:
                st = os.lstat(os.path.join(base, n))
            except OSError:
                continue
            if stat.S_ISREG(st.st_mode):
                files += 1
                size += st.st_size
                newest = max(newest, st.st_mtime)
    return {"files": files, "size": size, "mtime": newest}


def score(path: str, rel: str, title_words: list[str], info: dict, now: float | None = None) -> int:
    rel_norm = _norm(rel)
    points = 0
    for w in title_words:
        if w in rel_norm:
            points += 5
    if title_words and _norm("".join(title_words)) in rel_norm:
        points += 3
    if info["hits"]:
        points += 4
    if info["save_dir"]:
        points += 2
    if info["mtime"] and (now if now is not None else time.time()) - info["mtime"] < RECENT:
        points += 1
    if info["files"] == 0:
        points -= 6
    elif info["size"] < 512:
        points -= 2
    return points


def find(title: str, prefix: str = "", game_dir: str = "", home: str = "",
         extra: list | None = None) -> list[dict]:
    """Kandidaten [{path, score, files, size, mtime}], bester zuerst.

    prefix  Wine-/Proton-Prefix (Windows-Spiele)
    home    home folder (Linux games: ~/.local/share, ~/.config)
    extra   [(path, points)]: places the source knows (Steam: userdata/<account>/<AppID>)"""
    words = tokens(title)
    seen: set[str] = set()
    out: list[dict] = []

    def consider(path: str, rel: str, bonus: int = 0, need_word: bool = False) -> None:
        real = os.path.realpath(path)
        if real in seen:
            return
        if need_word and not any(w in _norm(rel) for w in words):
            return
        seen.add(real)
        info = stats(path)
        pts = score(path, rel, words, info) + bonus
        if pts > 0 and info["files"]:
            out.append({"path": path, "score": pts, "files": info["files"], "size": info["size"],
                        "mtime": int(info["mtime"])})

    for user in user_dirs(prefix) if prefix else []:
        for loc, depth in LOCATIONS:
            base = os.path.join(user, loc)
            for child in _children(base):
                if os.path.basename(child).lower() in NOISE:
                    continue
                rel = os.path.relpath(child, user)
                consider(child, rel)
                if depth >= 2:
                    for grand in _children(child):
                        if os.path.basename(grand).lower() in NOISE:
                            continue
                        consider(grand, os.path.relpath(grand, user), bonus=1)
    if home:
        for loc, depth in HOME_LOCATIONS:
            for child in _children(os.path.join(home, loc)):
                if os.path.basename(child).lower() in NOISE:
                    continue
                consider(child, os.path.relpath(child, home), need_word=True)
                if depth >= 2:
                    for grand in _children(child):
                        consider(grand, os.path.relpath(grand, home), bonus=1, need_word=True)
    if game_dir and os.path.isdir(game_dir):
        for child in _children(game_dir):
            if os.path.basename(child).lower() in SAVE_DIRS:
                consider(child, os.path.basename(child), bonus=3)
    for path, bonus in extra or []:
        if os.path.isdir(path):
            consider(path, "", bonus=bonus)
    # A parent and a subfolder with the same meaning: the more specific one (subfolder) only wins
    # if it has more points; otherwise the parent stays (it contains everything). For equally long
    # paths (Eden's profiles, E99): the most recently modified
    out.sort(key=lambda c: (-c["score"], len(c["path"]), -c["mtime"]))
    return out[:12]


def best(candidates: list[dict], chosen: str = "") -> dict | None:
    if chosen:
        hit = next((c for c in candidates if c["path"] == chosen), None)
        if hit:
            return hit
        if os.path.isdir(chosen):
            info = stats(chosen)
            return {"path": chosen, "score": 0, "files": info["files"], "size": info["size"], "mtime": int(info["mtime"])}
    top = candidates[0] if candidates else None
    return top if top and top["score"] >= MIN_SCORE else None


# ---------------------------------------------------------------- Emulatoren (E99)
# Per location: (settings file, default for the folder, launched.json). Flatpak first (this is how
# eden-launch and cemu-launch start), then EmuDeck's AppImage variant. Read only.
EDEN_PLACES = ((".var/app/dev.eden_emu.eden/config/eden/qt-config.ini", ".var/app/dev.eden_emu.eden/data/eden/nand",
                ".var/app/dev.eden_emu.eden/cache/eden/launched.json"),
               (".config/eden/qt-config.ini", ".local/share/eden/nand", ".cache/eden/launched.json"))
CEMU_PLACES = ((".var/app/info.cemu.Cemu/config/Cemu/settings.xml", ".var/app/info.cemu.Cemu/data/Cemu/mlc01"),
               (".config/Cemu/settings.xml", ".local/share/Cemu/mlc01"))
# Folders of the emulators themselves (settings, keys, installed games): restore() never brings anything back
# there or into any folder that contains one of them (SAFETY 13, E99)
EMU_APP_DIRS = (".var/app/dev.eden_emu.eden", ".config/eden", ".local/share/eden", ".cache/eden",
                ".var/app/info.cemu.Cemu", ".config/Cemu", ".local/share/Cemu", ".cache/Cemu")
EDEN_SAVE_USER = "0000000000000000"          # storage area of the saves (user saves)
SWITCH_ID = re.compile(r"^01[0-9A-F]{14}$")
WIIU_ID = re.compile(r"^[0-9A-F]{16}$")
LEARN_SLACK_S = 10.0                         # clock of start and end: this much play time on both sides


def _read_text(path: str, limit: int = 1 << 20) -> str:
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return fh.read(limit)
    except OSError:
        return ""


def _unique_dirs(candidates: list[str], existing: bool = True) -> list[str]:
    out, seen = [], set()
    for path in candidates:
        if not path or (existing and not os.path.isdir(path)):
            continue
        real = os.path.realpath(path)
        if real not in seen:
            seen.add(real)
            out.append(path)
    return out


def eden_nands(home: str, existing: bool = True) -> list[str]:
    """Eden's NAND folder: nand_directory from qt-config.ini, otherwise the default.
    existing=False: also those that do not (currently) exist (for the lock when restoring)."""
    found = []
    for config, default, _launched in EDEN_PLACES:
        m = re.search(r"^nand_directory=(.*)$", _read_text(os.path.join(home, config)), re.M)
        value = m.group(1).strip().strip('"') if m else ""
        found.append(os.path.expanduser(value) if value else os.path.join(home, default))
        if value and not existing:
            found.append(os.path.join(home, default))   # the default remains an emulator location
    return _unique_dirs(found, existing)


def cemu_mlcs(home: str, existing: bool = True) -> list[str]:
    """Cemu's mlc01 folder: mlc_path from settings.xml, otherwise the default (existing as above)."""
    found = []
    for config, default in CEMU_PLACES:
        m = re.search(r"<mlc_path>([^<]*)</mlc_path>", _read_text(os.path.join(home, config)))
        value = m.group(1).strip() if m else ""
        found.append(os.path.expanduser(value) if value else os.path.join(home, default))
        if value and not existing:
            found.append(os.path.join(home, default))   # the default remains an emulator location
    return _unique_dirs(found, existing)


def emulator_save_roots(home: str) -> list[str]:
    """Folders under which Eden and Cemu store saves (also those that do not exist yet)."""
    return ([os.path.join(n, "user", "save") for n in eden_nands(home, existing=False)]
            + [os.path.join(m, "usr", "save") for m in cemu_mlcs(home, existing=False)])


def emulator_data_roots(home: str) -> list[str]:
    """All data locations of Eden and Cemu: NAND, mlc01 (from setting and default, whether they exist
    or not) and the app folders. For the lock when restoring (E99)."""
    return (eden_nands(home, existing=False) + cemu_mlcs(home, existing=False)
            + [os.path.join(home, d) for d in EMU_APP_DIRS])


def _rel_parts(path: str, root: str) -> list[str] | None:
    full, base = os.path.realpath(path), os.path.realpath(root).rstrip(os.sep)
    if not full.startswith(base + os.sep):
        return None
    return full[len(base) + 1:].split(os.sep)


def emulator_title_dir(folder: str, home: str) -> bool:
    """Is folder exactly the save folder of one game (Eden: …/user/save/0000000000000000/
    <profile>/<TitleID>, Cemu: …/usr/save/<upper>/<lower>), not a folder above it? Only the shape counts,
    the folder does not have to exist."""
    for nand in eden_nands(home, existing=False):
        parts = _rel_parts(folder, os.path.join(nand, "user", "save"))
        if parts is not None:
            return len(parts) == 3 and parts[0] == EDEN_SAVE_USER and bool(SWITCH_ID.match(parts[2].upper()))
    for mlc in cemu_mlcs(home, existing=False):
        parts = _rel_parts(folder, os.path.join(mlc, "usr", "save"))
        if parts is not None:
            return len(parts) == 2 and bool(WIIU_ID.match((parts[0] + parts[1]).upper()))
    return False


def title_dirs(system: str, home: str) -> list[tuple[str, str]]:
    """[(TitleID, folder)] of all save folders of a system; Eden one per profile."""
    out: list[tuple[str, str]] = []
    if system == "switch":
        for nand in eden_nands(home):
            for profile in _children(os.path.join(nand, "user", "save", EDEN_SAVE_USER)):
                for folder in _children(profile):
                    tid = os.path.basename(folder).upper()
                    if SWITCH_ID.match(tid):
                        out.append((tid, folder))
    elif system == "wiiu":
        for mlc in cemu_mlcs(home):
            for high in _children(os.path.join(mlc, "usr", "save")):
                for folder in _children(high):
                    tid = (os.path.basename(high) + os.path.basename(folder)).upper()
                    if WIIU_ID.match(tid):
                        out.append((tid, folder))
    return out


def emulator_folders(system: str, home: str, title_id: str) -> list[str]:
    tid = (title_id or "").upper()
    return [folder for t, folder in title_dirs(system, home) if t == tid] if tid else []


def eden_launched(home: str) -> dict[str, float]:
    """{TitleID: time of last launch} from Eden's launched.json (read only)."""
    out: dict[str, float] = {}
    for _config, _default, launched in EDEN_PLACES:
        try:
            data = json.loads(_read_text(os.path.join(home, launched)) or "{}")
        except ValueError:
            continue
        for tid, item in (data.items() if isinstance(data, dict) else []):
            stamp = item.get("timestamp") if isinstance(item, dict) else None
            if isinstance(stamp, (int, float)) and SWITCH_ID.match(str(tid).upper()):
                out[str(tid).upper()] = max(float(stamp), out.get(str(tid).upper(), 0.0))
    return out


def learn_title(system: str, home: str, started: float, ended: float) -> str:
    """TitleID of the game that ran between started and ended, "" = not unambiguous.

    For games without a TitleID in the file name (the header data of an XCI is encrypted, Vorbis OS
    does not touch prod.keys). Hints: save folders in which something changed
    during that time, and for Eden the start time from launched.json. Only what gives exactly one hit
    counts; two games in one session learn nothing. Both hints only count within the
    session (also bounded above: a game played later does not count), and if they contradict
    each other, nothing is learned (E99)."""
    lo, hi = started - LEARN_SLACK_S, ended + LEARN_SLACK_S
    changed = {tid for tid, folder in title_dirs(system, home) if lo <= contents(folder)["mtime"] <= hi}
    launched = {tid for tid, at in eden_launched(home).items() if lo <= at <= hi} if system == "switch" else set()
    group = (changed & launched) if changed and launched else (changed or launched)
    return next(iter(group)) if len(group) == 1 else ""


# ---------------------------------------------------------------- Sicherungen
def backup_root() -> str:
    """~/Games/backups/couch. In test mode <COUCH_TEST_ROOT>/home/Games/backups/couch (E99,
    paths.user_place): since the automation, a test run backs up after every longer dummy game;
    that otherwise landed in the user's real backup folder."""
    return paths.user_place(os.path.join("Games", "backups", "couch"))


def safe_title(title: str) -> str:
    name = re.sub(r"[^\w .,()+-]+", "_", title or "game", flags=re.U).strip(" .") or "game"
    return name[:80]


def backup_dir(title: str) -> str:
    return os.path.join(backup_root(), safe_title(title))


def kind_of(name: str) -> str:
    """"auto" (after playing, E99), "safety" (before restoring) or "manual"."""
    if name.startswith(AUTO_PREFIX):
        return "auto"
    return "safety" if "_" + SAFETY_NOTE in name or "_" + LEGACY_SAFETY_NOTE in name else "manual"


def list_backups(title: str) -> list[dict]:
    folder = backup_dir(title)
    out = []
    try:
        names = os.listdir(folder)
    except OSError:
        return []
    for n in names:
        if not n.endswith(".zip"):
            continue
        p = os.path.join(folder, n)
        try:
            st = os.stat(p)
        except OSError:
            continue
        out.append({"name": n[:-4], "path": p, "size": st.st_size, "created": int(st.st_mtime), "kind": kind_of(n)})
    # Newest first; within the same second the name decides (timestamp, "_2")
    out.sort(key=lambda b: (b["created"], b["name"]), reverse=True)
    return out


def _arc_name(rel: str) -> str | None:
    """Replacement name in the ZIP for a path with badly encoded bytes (surrogates from os.fsdecode,
    E80): ZIP names are UTF-8, such names made the whole backup fail. None = fine."""
    try:
        rel.encode("utf-8")
        return None
    except UnicodeEncodeError:
        return os.fsencode(rel).decode("utf-8", "backslashreplace")


def make_backup(title: str, entry_id: str, folder: str, note: str = "", clock=time.time,
                auto: bool = False, pause=None) -> dict:
    """ZIP of the folder. Returns {path, files, size}.

    auto   automatic backup after playing (name "auto-…", in the manifest "auto": true)
    pause  is called before every file and once after the last; holds (while a game
           is in front) or raises (end of home, restart of the game): then no ZIP

    File names that are not UTF-8 are stored in the ZIP under a replacement name;
    the real bytes are in the manifest under "raw" (replacement name -> bytes as hex), restore() takes them back.

    The time of the backup is its start (manifest "created" and the ZIP's modification time, E99):
    what the game writes while the backup is still running is then newer and triggers the next one
    instead of counting as already backed up."""
    if not os.path.isdir(folder):
        raise ValueError("The save folder doesn't exist (anymore).")
    target_dir = backup_dir(title)
    os.makedirs(target_dir, exist_ok=True)
    started = clock()
    stamp = time.strftime("%Y-%m-%d_%H-%M-%S", time.localtime(started))
    name = (AUTO_PREFIX if auto else "") + stamp + ("_" + note if note else "")
    path = os.path.join(target_dir, name + ".zip")
    n = 2
    while os.path.exists(path):
        path = os.path.join(target_dir, "%s_%d.zip" % (name, n))
        n += 1
    top = os.path.basename(folder.rstrip("/"))
    files = 0
    raw: dict[str, str] = {}
    used: set[str] = set()

    def member(rel: str, is_dir: bool = False) -> str:
        alt = _arc_name(rel)
        arc = rel if alt is None else alt
        if alt is None and arc not in used:
            used.add(arc)
            return arc + ("/" if is_dir else "")
        base, k = arc, 2
        while arc in used:                       # replacement name already exists: make it unique
            arc = "%s~%d" % (base, k)
            k += 1
        used.add(arc)
        raw[arc + ("/" if is_dir else "")] = os.fsencode(rel).hex()
        return arc + ("/" if is_dir else "")

    tmp = path + ".neu"
    try:
        with open(tmp, "wb") as fh:
            # strict_timestamps=False: files from before 1980 (from archives without a timestamp) get
            # 1980-01-01, instead of making the whole backup fail (E99)
            with zipfile.ZipFile(fh, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6,
                                 strict_timestamps=False) as z:
                for base, dirs, names in os.walk(folder, followlinks=False):
                    dirs[:] = [d for d in dirs if not os.path.islink(os.path.join(base, d))]
                    rel_base = os.path.relpath(base, folder)
                    arc_base = top if rel_base == "." else os.path.join(top, rel_base)
                    if not names and not dirs:
                        z.writestr(member(arc_base, is_dir=True), "")
                    for n_ in names:
                        full = os.path.join(base, n_)
                        if os.path.islink(full) or not os.path.isfile(full):
                            continue
                        if pause is not None:
                            pause()
                        z.write(full, member(os.path.join(arc_base, n_)))
                        files += 1
                if pause is not None:
                    pause()                      # also after the last file (restart in between, E99)
                manifest = {"entry": entry_id, "title": title, "folder": folder, "top": top, "created": int(started)}
                if auto:
                    manifest["auto"] = True
                if raw:
                    manifest["raw"] = raw
                z.writestr(MANIFEST, jsontext.dumps(manifest, indent=1))
            # First on disk, then under the real name (E99): right afterwards older
            # automatic backups go to the trash; after a power failure the new one
            # must not be empty
            fh.flush()
            os.fsync(fh.fileno())
        os.utime(tmp, (started, started))
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    return {"path": path, "files": files, "size": os.path.getsize(path)}


def _own(title: str, entry_id: str) -> list[tuple[dict, dict]]:
    """[(backup, manifest)] of this entry with a readable manifest, newest first. Two
    Entries with the same title (Steam and Lutris) share the folder, not their backups."""
    out = []
    for b in list_backups(title):
        try:
            info = read_manifest(b["path"])
        except (OSError, ValueError):
            continue
        if info.get("entry") == entry_id:
            out.append((b, info))
    return out


def last_backup(title: str, entry_id: str) -> float:
    """Start of this entry's most recent readable backup (time of day), 0 = none (E99)."""
    newest = 0.0
    for b, info in _own(title, entry_id):
        at = info.get("created")
        newest = max(newest, float(at) if isinstance(at, (int, float)) else float(b["created"]))
    return newest


def stale_parts(title: str, now: float | None = None) -> list[str]:
    """Half ZIP files ("*.zip.neu") that a crash or the end of home left behind. Those of the
    automation are written only by its own thread, one after another: if it calls this before its backup,
    every "auto-…zip.neu" is left over. Others only after STALE_PART_S (one made by hand is still running)."""
    folder = backup_dir(title)
    now = time.time() if now is None else now
    out = []
    try:
        names = sorted(os.listdir(folder))
    except OSError:
        return []
    for n in names:
        if not n.endswith(".zip.neu"):
            continue
        p = os.path.join(folder, n)
        try:
            st = os.lstat(p)
        except OSError:
            continue
        if stat.S_ISREG(st.st_mode) and (n.startswith(AUTO_PREFIX) or now - st.st_mtime > STALE_PART_S):
            out.append(p)
    return out


def prune_auto(title: str, keep: int, trash, entry_id: str) -> list[str]:
    """Keeps the most recent keep automatic backups of this entry; older ones go to the
    trash (trash, never deleted permanently). Hand-made ones, "vor-wiederherstellung", foreign
    ZIP files with a matching name and those of another entry with the same title stay: only
    what the manifest lists as automatic and belonging to this entry counts (E99)."""
    autos = [b for b, info in _own(title, entry_id) if b["kind"] == "auto" and info.get("auto") is True]
    gone = []
    for b in autos[max(0, int(keep)):]:
        try:
            trash(b["path"])
            gone.append(b["path"])
        except (OSError, ValueError) as e:
            _log.warning("Old automatic backup stays: %s (%s)", b["path"], e)
    return gone


def _manifest(z: zipfile.ZipFile) -> dict:
    try:
        blob = z.read(MANIFEST if MANIFEST in z.namelist() else LEGACY_MANIFEST)
    except KeyError as e:
        raise ValueError(TEXT_NOT_OURS) from e
    try:
        info = json.loads(blob.decode("utf-8"))
    except ValueError as e:                      # also UnicodeDecodeError
        raise ValueError(TEXT_BROKEN) from e
    if not isinstance(info, dict):
        raise ValueError(TEXT_BROKEN)
    return info


def read_manifest(zip_path: str) -> dict:
    """Manifest of a backup. Broken or foreign ZIP files: ValueError with a German sentence."""
    try:
        with zipfile.ZipFile(zip_path) as z:
            return _manifest(z)
    except _ZIP_ERRORS as e:
        raise ValueError(TEXT_BROKEN) from e


def _members(z: zipfile.ZipFile, info: dict, top: str) -> list[tuple[str, str, bool]]:
    """[(entry in the ZIP, path under the staging folder, is folder)]. Everything must lie under top,
    otherwise the backup counts as damaged and nothing happens."""
    raw = info.get("raw") if isinstance(info.get("raw"), dict) else {}
    out = []
    for m in z.namelist():
        if m in (MANIFEST, LEGACY_MANIFEST):
            continue
        is_dir = m.endswith("/")
        rel = m
        if m in raw:
            try:
                rel = os.fsdecode(bytes.fromhex(str(raw[m])))
            except ValueError as e:
                raise ValueError(TEXT_BROKEN) from e
        norm = os.path.normpath(rel)
        if "\0" in norm or norm.startswith(("..", "/")) or not (norm == top or norm.startswith(top + os.sep)) \
                or (norm == top and not is_dir):
            raise ValueError(TEXT_BROKEN)
        out.append((m, norm, is_dir))
    return out


def _unpack(z: zipfile.ZipFile, members: list[tuple[str, str, bool]], tmp: str) -> None:
    """Unpacks into the fresh staging folder (there are no links there that point anywhere)."""
    for m, rel, is_dir in members:
        target = os.path.join(tmp, rel)
        if is_dir:
            os.makedirs(target, exist_ok=True)
            continue
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with z.open(m) as src, open(target, "wb") as dst:
            shutil.copyfileobj(src, dst, 1 << 20)


def _drop(tmp: str, trash) -> bool:
    """Staging folder to the trash after a failure (no second deletion site, E99).
    False = it is still there (drive without a trash)."""
    if not os.path.lexists(tmp):
        return True
    try:
        trash(tmp)
    except Exception as e:  # noqa: BLE001 – the actual error counts, not this one
        _log.warning("Staging folder stays: %s (%s)", tmp, e)
    return not os.path.lexists(tmp)


def restore(zip_path: str, title: str, entry_id: str, trash, clock=time.time, current: str = "",
            refuse=None) -> dict:
    """Restores a backup to its place. Returns {folder, safety}.

    Order (E99): check the backup and unpack it completely into a staging folder next to the target;
    only then back up the current state ("vor-wiederherstellung"), move it to the trash
    and put the unpacked state in its place. If unpacking fails (bit errors,
    full disk), the save stays as it was; the staging folder goes to the trash.

    current: where the search finds the save today. If the folder has the same name as in the backup,
    it applies instead of the place from back then: after taking over a Lutris prefix (E10/E24) restoring
    wrote into the old prefix otherwise, and nothing changed in the game.
    refuse(folder) -> "" or a sentence why nothing is restored there (before any change)."""
    if not paths.is_under(zip_path, [backup_root()]):
        raise ValueError("This backup isn't in the backup folder.")
    try:
        with zipfile.ZipFile(zip_path) as z:
            info = _manifest(z)
            folder, top = str(info.get("folder") or ""), str(info.get("top") or "")
            if info.get("entry") != entry_id or not folder or not top or "/" in top:
                raise ValueError("This backup belongs to a different game.")
            if current and os.path.basename(current.rstrip("/")) == top:
                folder = current
            why = refuse(folder) if refuse is not None else ""
            if why:
                raise ValueError(why)
            members = _members(z, info, top)
            if z.testzip() is not None:
                raise ValueError(TEXT_BROKEN)
            parent = os.path.dirname(folder.rstrip("/"))
            os.makedirs(parent, exist_ok=True)
            tmp = tempfile.mkdtemp(prefix=".couch-wiederherstellung-", dir=parent)
            try:
                _unpack(z, members, tmp)
            except BaseException:
                _drop(tmp, trash)
                raise
    except _ZIP_ERRORS as e:
        raise ValueError(TEXT_BROKEN) from e
    # Only now, with the backup fully unpacked, is the current state touched
    safety = None
    try:
        if os.path.isdir(folder):
            safety = make_backup(title, entry_id, folder, note=SAFETY_NOTE, clock=clock)["path"]
            trash(folder)
            if os.path.lexists(folder):
                raise ValueError("Couldn't move the old save to the Trash.")
        unpacked = os.path.join(tmp, top)
        if os.path.isdir(unpacked):
            os.rename(unpacked, folder)
        else:
            os.makedirs(folder)                  # empty folder in the backup
    except Exception as e:
        # If the drive has no trash, trash(folder) and _drop both fail: then the user
        # should know where the unpacked copy is (it used to be created only after trash)
        if not _drop(tmp, trash):
            raise ValueError("%s %s" % (reason(e), TEXT_LEFTOVER % os.path.basename(tmp))) from e
        raise
    except BaseException:
        _drop(tmp, trash)
        raise
    try:
        os.rmdir(tmp)
    except OSError:
        _drop(tmp, trash)
    return {"folder": folder, "safety": safety}
