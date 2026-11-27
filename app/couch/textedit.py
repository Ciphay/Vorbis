"""Text editor of the file explorer (blueprint E99): open text files and save them safely.

Request 2026-10-23: "In the file manager I would like to be able to edit txt and ini files too." The
page (screens/text-editor.js) edits line by line with the pad; what touches the disk lives here:

- Only text files up to MAX_BYTES with a known extension (EXTENSIONS), without NUL bytes, only regular
  files under the explorer's locations (files.roots). The resolved path is always checked
  (realpath, /home is a link to /var/home); a link does not lead out of the locations,
  the file it points to is read and written.
- Encoding, BOM, line endings and the final line break stay exactly as they were:
  UTF-8 (with or without BOM), UTF-16 LE/BE with BOM (many Windows games write their ini this way),
  otherwise Windows-1252. Unchanged text yields the same file byte for byte; bytes that do not exist in
  Windows-1252 come back unchanged via surrogateescape. With mixed line endings,
  unchanged lines keep their own ending (line comparison, difflib).
- View only (readonly with a reason): Steam (also steamapps/ of every library, only the game folders
  under steamapps/common/<game>/ not), Lutris, EmuDeck and emulators, Flatpak apps (~/.var/app),
  the own folders of Vorbis OS (SAFETY.md rule 13: "read Steam, Lutris, EmuDeck and
  emulator files only"), plus the Game Mode session, umu, backups, write-protected
  files, folders and drives, files of other users or with hard links, and files
  with more than MAX_EDIT_LINES lines (the page would otherwise not stay smooth).
- Saving checks the state from opening (mtime_ns, size, SHA-256): if it differs, the result is "Die
  The file has changed in the meantime". Beforehand the old content goes as a backup to
  ~/Games/backups/couch/bearbeitet/<YYYYMMDD-HHMMSS>-<name> (in test mode in the cage); per file
  the last BACKUP_KEEP stay, older ones go to the trash (never permanently deleted). Which backup
  belongs to which file is recorded in the directory INDEX_NAME next to them; what is not listed there (put
  there by hand, older version) is never touched by the cleanup. Writing is atomic: temporary file in the
  same folder, permissions of the old file, fsync, os.replace. If anything fails, the old file stays
  as it was, and the backup just created is removed again.

Results are dictionaries as in files.py: {"ok": True, …} or {"ok": False, "code", "message"}
with a German sentence. mtime_ns goes out as a string: JavaScript numbers are exact only to
53 bits, a nanosecond time would come back falsified and every save attempt would be a conflict.

Standard library only; everything blocks (worker thread, wiring._bg). The names open/save at the end
are short forms of open_text/save_text; therefore this module itself uses only io.open and os.open.
"""
from __future__ import annotations

import difflib
import errno
import hashlib
import io
import json
import os
import re
import shutil
import stat
import threading
import time
import urllib.parse
import uuid
from typing import Any, Callable

from . import jsontext, log, paths

_log = log.get("textedit")

MAX_BYTES = 2 * 1024 * 1024
MAX_EDIT_LINES = 5000
BACKUP_KEEP = 10
# Same in screens/text-editor.js (EDITABLE): there it decides whether the explorer offers “Edit”
EXTENSIONS = frozenset(("txt", "ini", "cfg", "conf", "config", "log", "json", "xml", "yaml", "yml", "toml", "md",
                        "csv", "properties", "nfo", "lua", "rc"))
INDEX_NAME = ".couch-bearbeitet.json"     # backup -> file it belongs to
TMP_PREFIX = ".couch-edit-"               # temporary file next to the file, only while writing
SPACE_SLACK = 64 * 1024                   # the drive must have this much more free than the new content

BOM_UTF8 = b"\xef\xbb\xbf"
BOMS = {"utf-8": BOM_UTF8, "utf-16-le": b"\xff\xfe", "utf-16-be": b"\xfe\xff"}
# Way back for the characters that did not fit when reading (surrogateescape: bytes 0x80…0xff that do not exist in the
# encoding; surrogatepass: single surrogates in UTF-16)
ERRORS = {"utf-8": "surrogateescape", "cp1252": "surrogateescape", "utf-16-le": "surrogatepass", "utf-16-be": "surrogatepass"}
LABELS = {"utf-8": "UTF-8", "cp1252": "Windows-1252", "utf-16-le": "UTF-16 LE", "utf-16-be": "UTF-16 BE"}
EOL_NAMES = {"\r\n": "crlf", "\n": "lf", "\r": "cr"}
_EOL_SPLIT = re.compile(r"(\r\n|\r|\n)")
_EOL_ANY = re.compile(r"\r\n|\r|\n")
# Control characters that do not occur in text (tab, line feed, form feed, ESC and the old
# DOS end of file 0x1a do); many of them mean: this is a renamed binary file
_CONTROL = re.compile(r"[\x01-\x08\x0e-\x19\x1c-\x1f]")
_SETTING = re.compile(r"^\s*(emulationPath|romsPath|toolsPath|biosPath|savesPath|storagePath)\s*=\s*[\"']?([^\"'\n]*)", re.M)
_SHA = re.compile(r"^[0-9a-f]{64}$")

TEXT_OUTSIDE = "This location is outside the console."
TEXT_GONE = "This no longer exists."
TEXT_NOT_FILE = "That's not a regular file."
TEXT_TYPE = "This file type can't be edited. You can edit text files such as .txt, .ini, .cfg or .json."
TEXT_TOO_BIG = "The file is too large (%s). Text files up to 2 MB can be edited."
TEXT_BINARY = "This isn't a text file: it contains binary data."
TEXT_UTF32 = "This file is saved in UTF-32. It can't be edited here."
TEXT_BAD_UTF16 = "The file is marked as UTF-16 but is damaged."
TEXT_UNREADABLE = "The file can't be read."
TEXT_NO_READ = "The file can't be read: no permission."
TEXT_READ_IO = "The file can't be read: read error on the drive."
TEXT_CONFLICT = "The file has been changed in the meantime."
TEXT_NO_EXPECT = "The file's state from when it was opened is missing. Reload it."
TEXT_BAD_TEXT = "The text is missing."
TEXT_NEW_TOO_BIG = "The text is too large (2 MB max). Nothing was saved."
TEXT_CHAR = "The character “%s” doesn't exist in the %s encoding. Nothing was saved."
TEXT_NO_SPACE = "The drive is full. The file stays as it was."
TEXT_ROFS = "The drive is read-only. The file stays as it was."
TEXT_NO_RIGHTS = "No write permission for that. The file stays as it was."
TEXT_IO = "Write error on the drive. The file stays as it was."
TEXT_FAILED = "Saving didn't work. The file stays as it was."
TEXT_BACKUP = "Couldn't create the backup copy (%s). Nothing was saved."
TEXT_SAVED = "Saved."
TEXT_UNCHANGED = "There was nothing to save."

RO_STEAM = "Belongs to Steam. Steam files can only be viewed here."
RO_LUTRIS = "Belongs to Lutris. Lutris files can only be viewed here."
RO_EMUDECK = "Belongs to EmuDeck. EmuDeck files can only be viewed here."
RO_EMULATOR = "Belongs to an emulator. Its files can only be viewed here."
RO_FLATPAK = "Belongs to a Flatpak app (emulator, browser …). Its files can only be viewed here."
RO_OWN = "Belongs to the Vorbis OS itself. Its files can only be viewed here."
RO_SESSION = "Belongs to the Game Mode session. These files can only be viewed here."
RO_UMU = "Belongs to umu (Proton runtime). These files can only be viewed here."
RO_BACKUP = "This is a backup. Backups stay as they are."
RO_MOUNT = "The drive is mounted read-only."
RO_FILE = "The file is read-only."
RO_FOLDER = "The folder is read-only. The file can't be saved there safely."
RO_OWNER = "The file belongs to another user."
RO_LINKS = "The file has multiple hard links. Saving would separate them."
RO_LINES = "The file has more than %d lines and can only be viewed here." % MAX_EDIT_LINES
RO_TRASH = "The file is in the Trash. Restore it first."

# Locations in the personal folder, read only: (sections from ~, lower case, reason)
HOME_ZONES = (
    ((".local", "share", "steam"), RO_STEAM),
    ((".steam",), RO_STEAM),
    ((".config", "lutris"), RO_LUTRIS),
    ((".local", "share", "lutris"), RO_LUTRIS),
    ((".cache", "lutris"), RO_LUTRIS),
    ((".var", "app"), RO_FLATPAK),
    ((".config", "emudeck"), RO_EMUDECK),
    (("emudeck",), RO_EMUDECK),
    (("es-de",), RO_EMUDECK),                      # EmulationStation, set up by EmuDeck
    ((".emulationstation",), RO_EMUDECK),
    ((".config", "couch"), RO_OWN),
    ((".local", "share", "couch"), RO_OWN),
    ((".local", "state", "couch"), RO_OWN),
    ((".cache", "couch"), RO_OWN),
    # An error here would stop Game Mode from starting, and on the TV there would be no way out
    ((".config", "gamescope-session-plus"), RO_SESSION),
    ((".config", "gamescope"), RO_SESSION),
    ((".local", "share", "umu"), RO_UMU),
    (("games", "umu"), RO_UMU),
    (("games", "backups"), RO_BACKUP),
)
# Folders of emulators under ~/.config and ~/.local/share (lower case). Not "dolphin":
# that is also the name of KDE's file manager (~/.local/share/dolphin), the emulator is called dolphin-emu.
EMULATOR_DIRS = frozenset((
    "cemu", "ryujinx", "yuzu", "eden", "suyu", "sudachi", "citron", "citra-emu", "azahar-emu", "lime3ds-emu",
    "pcsx2", "rpcs3", "vita3k", "duckstation", "ppsspp", "retroarch", "dolphin-emu", "primehack", "xemu",
    "xenia", "melonds", "shadps4", "mame", "flycast", "scummvm", "mgba", "redream", "mednafen", "supermodel",
    "steam-rom-manager", "es-de",
))
HOME_EMULATOR_DIRS = frozenset((".supermodel", ".vita3k", ".citra-emu", ".yuzu"))
# The installer's own folders on the games disk (installer/trash.py) and trash folders of the drives
OWN_PARTS = (".couch-trash",)
OWN_PREFIXES = (".couch-staging-",)
TRASH_PARTS = re.compile(r"^\.trash(-\d+)?$")
# Steam's own tools under steamapps/common (not games)
STEAM_TOOLS = frozenset(("steam controller configs", "steamworks shared", "steamvr"))
_STEAM_TOOL = re.compile(r"^(steamlinuxruntime|proton( |-|$))")


class Refuse(Exception):
    """Rejection with a fixed code and a German sentence for the UI."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message

    def result(self) -> dict:
        return {"ok": False, "code": self.code, "message": self.message}


# ====================================================================== Name and location
def extension(name: str) -> str:
    """Extension without dot, lower case. ".bashrc" (hidden, no extension) and "file." have none."""
    base = os.path.basename(name or "")
    stem, dot, ext = base.lstrip(".").rpartition(".")
    return ext.lower() if dot and stem else ""


def editable_name(name: str) -> bool:
    return extension(name) in EXTENSIONS


def _explorer_roots() -> list[str]:
    from . import files                        # late: files pulls in more than this module needs
    return [r["path"] for r in files.roots()]


def _zone_home(home: str | None) -> str:
    """Reference of the zones in the personal folder. In test mode <COUCH_TEST_ROOT>/home (like
    paths.user_place); the real folders of Vorbis OS always apply in addition."""
    if home:
        return os.path.realpath(home)
    root = paths.test_root()
    return os.path.realpath(os.path.join(root, "home") if root else paths.home())


def _parts_below(real: str, base: str) -> list[str] | None:
    if real == base:
        return []
    prefix = base.rstrip("/") + "/"
    return real[len(prefix):].split("/") if real.startswith(prefix) else None


def _under(real: str, base: str) -> bool:
    return _parts_below(real, os.path.realpath(base)) is not None


def _own_dirs() -> list[str]:
    home = paths.home()
    own = [paths.config_dir(), paths.data_dir(), paths.state_dir(), paths.cache_dir(), paths.run_dir(),
           os.path.join(home, ".config", "couch"), os.path.join(home, ".local", "share", "couch"),
           os.path.join(home, ".local", "state", "couch"), os.path.join(home, ".cache", "couch")]
    return [os.path.realpath(p) for p in own]


def _steam_game_file(parts: list[str]) -> bool:
    """Does the path (sections, lower case) lie in a game folder steamapps/common/<game>/…?"""
    if "steamapps" not in parts:
        return False
    rest = parts[parts.index("steamapps") + 1:]
    return len(rest) >= 3 and rest[0] == "common" and rest[1] not in STEAM_TOOLS and not _STEAM_TOOL.match(rest[1])


def _emudeck_paths(home: str) -> list[str]:
    """Folders that EmuDeck names in its settings.sh (emulationPath, romsPath ...)."""
    out = []
    for rel in (("emudeck", "settings.sh"), (".config", "EmuDeck", "settings.sh")):
        try:
            with io.open(os.path.join(home, *rel), encoding="utf-8", errors="replace") as f:
                text = f.read(256 * 1024)
        except OSError:
            continue
        for _key, value in _SETTING.findall(text):
            value = value.strip()
            if value.startswith("/") and value.count("/") >= 2:
                out.append(os.path.realpath(value))
    return out


def _ancestor_reason(real: str, game_file: bool) -> str:
    """Reason from the folders above the path, without a location being fixed here:
    - an "Emulation" folder with the EmuDeck scaffold (roms and tools/saves/storage/bios), as
      on the games disk (/run/media/<user>/Spiele/Emulation, also the old Switch/Emulation);
    - a Steam installation (steamapps next to steam.sh, steam.exe or ubuntu12_32), also one
      from Windows on an NTFS drive; its game folders (game_file) excluded."""
    folder = os.path.dirname(real)
    while folder and folder != "/":
        if os.path.basename(folder).lower() == "emulation" and os.path.isdir(os.path.join(folder, "roms")) \
                and any(os.path.isdir(os.path.join(folder, sub)) for sub in ("tools", "saves", "storage", "bios")):
            return RO_EMUDECK
        if not game_file and os.path.isdir(os.path.join(folder, "steamapps")) \
                and any(os.path.exists(os.path.join(folder, n)) for n in ("steam.sh", "steam.exe", "ubuntu12_32")):
            return RO_STEAM
        folder = os.path.dirname(folder)
    return ""


def zone_reason(real: str, home: str | None = None) -> str:
    """Reason why this (resolved) path may only be read, or "" (folder rules)."""
    parts = [p.lower() for p in real.strip("/").split("/")]
    game_file = _steam_game_file(parts)
    if any(_under(real, d) for d in _own_dirs()) or any(p in OWN_PARTS or p.startswith(OWN_PREFIXES) for p in parts):
        return RO_OWN
    if any(TRASH_PARTS.match(p) for p in parts[:-1]):
        return RO_TRASH
    base = _zone_home(home)
    below = _parts_below(real, base)
    if below is not None:
        low = [p.lower() for p in below]
        if low[:3] == [".local", "share", "trash"]:
            return RO_TRASH
        for zone, reason in HOME_ZONES:
            if tuple(low[:len(zone)]) == zone:
                if reason == RO_STEAM and game_file:
                    continue                    # game files in Steam's own library
                return reason
        if low and low[0] in HOME_EMULATOR_DIRS:
            return RO_EMULATOR
        if len(low) > 1 and low[0] == ".config" and low[1] in EMULATOR_DIRS:
            return RO_EMULATOR
        if len(low) > 2 and low[0] == ".local" and low[1] == "share" and low[2] in EMULATOR_DIRS:
            return RO_EMULATOR
    if "steamapps" in parts and not game_file:
        return RO_STEAM                         # manifests, compatdata, workshop … of every library
    if any(_under(real, p) for p in _emudeck_paths(base)):
        return RO_EMUDECK
    return _ancestor_reason(real, game_file)


def access_reason(real: str, st: os.stat_result) -> str:
    """Reason from permissions and drive, or "" (the file can be replaced safely)."""
    try:
        if os.statvfs(real).f_flag & os.ST_RDONLY:
            return RO_MOUNT
    except OSError:
        pass
    if st.st_uid != os.getuid():
        return RO_OWNER                         # the new file would otherwise belong to us
    if not os.access(real, os.W_OK):
        return RO_FILE
    if not os.access(os.path.dirname(real) or "/", os.W_OK | os.X_OK):
        return RO_FOLDER                        # the temporary file has to be created next to it
    if st.st_nlink > 1:
        return RO_LINKS                         # os.replace puts a new file under just one name
    return ""


def readonly_reason(real: str, st: os.stat_result, home: str | None = None) -> str:
    return zone_reason(real, home) or access_reason(real, st)


# ====================================================================== Lesen
def _resolve(path: Any, roots: list[str] | None) -> tuple[str, os.stat_result]:
    if not isinstance(path, str) or not path or "\0" in path or not os.path.isabs(path):
        raise Refuse("outside", TEXT_OUTSIDE)
    places = roots if roots is not None else _explorer_roots()
    real = os.path.realpath(path)
    if not places or not paths.is_under(real, places):
        raise Refuse("outside", TEXT_OUTSIDE)
    if not editable_name(real):
        raise Refuse("type", TEXT_TYPE)
    try:
        st = os.stat(real, follow_symlinks=False)
    except (FileNotFoundError, NotADirectoryError):
        raise Refuse("gone", TEXT_GONE)
    except OSError as e:
        raise Refuse("unreadable", _read_reason(e))
    if not stat.S_ISREG(st.st_mode):
        raise Refuse("not-file", TEXT_NOT_FILE)
    if st.st_size > MAX_BYTES:
        raise Refuse("too-big", TEXT_TOO_BIG % _size_text(st.st_size))
    return real, st


def _read(real: str, st: os.stat_result) -> tuple[bytes, os.stat_result]:
    """Content and state via a descriptor: no link (O_NOFOLLOW), no FIFO (O_NONBLOCK,
    S_ISREG), the same file as checked (device and inode)."""
    try:
        fd = os.open(real, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError as e:
        if e.errno == errno.ELOOP:
            raise Refuse("outside", TEXT_OUTSIDE)
        if e.errno in (errno.ENOENT, errno.ENOTDIR):
            raise Refuse("gone", TEXT_GONE)
        raise Refuse("unreadable", _read_reason(e))
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode) or (fst.st_dev, fst.st_ino) != (st.st_dev, st.st_ino):
            raise Refuse("conflict", TEXT_CONFLICT)
        chunks, total = [], 0
        while True:
            try:
                chunk = os.read(fd, 1 << 20)
            except OSError as e:
                raise Refuse("unreadable", _read_reason(e))
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_BYTES:
                raise Refuse("too-big", TEXT_TOO_BIG % _size_text(total))
            chunks.append(chunk)
        return b"".join(chunks), fst
    finally:
        os.close(fd)


def decode(raw: bytes) -> dict:
    """Bytes -> text with format. The text has "\\n" as line ending and no final line break
    (final_newline says whether there was one); _lines/_ends/_eol is needed by encode for the way back."""
    if raw.startswith(b"\xff\xfe\x00\x00") or raw.startswith(b"\x00\x00\xfe\xff"):
        raise Refuse("encoding", TEXT_UTF32)
    bom = True
    if raw.startswith(BOM_UTF8):
        enc, body = "utf-8", raw[3:]
    elif raw.startswith(b"\xff\xfe"):
        enc, body = "utf-16-le", raw[2:]
    elif raw.startswith(b"\xfe\xff"):
        enc, body = "utf-16-be", raw[2:]
    else:
        enc, body, bom = "", raw, False
    if not enc:
        if b"\0" in body:
            raise Refuse("binary", TEXT_BINARY)
        try:
            text, enc = body.decode("utf-8"), "utf-8"
        except UnicodeDecodeError:
            text, enc = body.decode("cp1252", ERRORS["cp1252"]), "cp1252"
    elif enc == "utf-8":
        text = body.decode("utf-8", ERRORS["utf-8"])
    else:
        if len(body) % 2:
            raise Refuse("encoding", TEXT_BAD_UTF16)
        text = body.decode(enc, ERRORS[enc])
    if "\0" in text:
        raise Refuse("binary", TEXT_BINARY)
    controls = len(_CONTROL.findall(text))
    if controls > 8 and controls * 100 > len(text):
        raise Refuse("binary", TEXT_BINARY)
    pieces = _EOL_SPLIT.split(text)
    lines, ends = pieces[0::2], pieces[1::2]
    final = bool(ends) and lines[-1] == ""
    if final:
        lines.pop()
    counts = {e: ends.count(e) for e in EOL_NAMES}
    if ends:
        # Tie: CRLF before LF before CR (Windows games are the most common case)
        eol = max(EOL_NAMES, key=lambda e: (counts[e], -list(EOL_NAMES).index(e)))
    else:
        eol = "\r\n" if bom or enc != "utf-8" else "\n"
    return {"text": "\n".join(lines), "encoding": enc, "bom": bom, "eol": EOL_NAMES[eol],
            "eol_mixed": sum(1 for n in counts.values() if n) > 1, "final_newline": final, "lines": len(lines),
            "_lines": lines, "_ends": ends, "_eol": eol}


def encode(text: Any, doc: dict) -> bytes:
    """Text of the page -> bytes in the format of doc (from decode of the old content)."""
    if not isinstance(text, str):
        raise Refuse("bad-text", TEXT_BAD_TEXT)
    new = _EOL_ANY.split(text)
    eol = doc["_eol"]
    if doc["eol_mixed"]:
        ends = _carry_endings(doc["_lines"], doc["_ends"], doc["final_newline"], new, eol)
    else:
        ends = [eol] * (len(new) - 1) + ([eol] if doc["final_newline"] else [])
    body = "".join(line + (ends[i] if i < len(ends) else "") for i, line in enumerate(new))
    enc = doc["encoding"]
    try:
        data = body.encode(enc, ERRORS[enc])
    except UnicodeEncodeError as e:
        raise Refuse("encoding", TEXT_CHAR % (e.object[e.start:e.end][:1], LABELS[enc]))
    return (BOMS[enc] if doc["bom"] else b"") + data


def _carry_endings(old: list[str], old_ends: list[str], final: bool, new: list[str], eol: str) -> list[str]:
    """Mixed line endings: unchanged lines keep their own ending, new and changed ones
    get the most common. Result: endings after every new line (the last one only with final)."""
    after_old = list(old_ends) + ([] if final else [None])
    mine: list[str | None] = [None] * len(new)
    matcher = difflib.SequenceMatcher(None, old, new, autojunk=False)
    for tag, i1, i2, j1, _j2 in matcher.get_opcodes():
        if tag == "equal":
            for k in range(i2 - i1):
                mine[j1 + k] = after_old[i1 + k]
    ends = [e or eol for e in mine[:-1]]
    if final:
        ends.append(mine[-1] or (old_ends[-1] if old_ends else eol))
    return ends


def _stamp(st: os.stat_result, raw: bytes) -> dict:
    return {"mtime_ns": str(st.st_mtime_ns), "size": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}


def _public(doc: dict) -> dict:
    return {k: v for k, v in doc.items() if not k.startswith("_")}


def open_text(path: Any, *, roots: list[str] | None = None, home: str | None = None) -> dict:
    """RPC files.textOpen. roots: permitted locations (default: those of the explorer); home: reference of the
    zones in the personal folder (default: ~, in test mode <COUCH_TEST_ROOT>/home)."""
    try:
        real, st = _resolve(path, roots)
        raw, fst = _read(real, st)
        doc = decode(raw)
    except Refuse as e:
        return e.result()
    reason = readonly_reason(real, fst, home) or (RO_LINES if doc["lines"] > MAX_EDIT_LINES else "")
    stamp = _stamp(fst, raw)
    return dict(_public(doc), ok=True, path=path, real=real, name=os.path.basename(real),
                folder=os.path.dirname(path), label=LABELS[doc["encoding"]], expect=stamp, **stamp,
                readonly=bool(reason), readonly_reason=reason)


# ====================================================================== Speichern
_save_lock = threading.Lock()


def _parse_expect(expect: Any) -> tuple[int, int, str | None]:
    if isinstance(expect, dict):
        mtime, size, sha = expect.get("mtime_ns"), expect.get("size"), expect.get("sha256")
    elif isinstance(expect, (list, tuple)) and len(expect) in (2, 3):
        mtime, size, sha = (list(expect) + [None])[:3]
    else:
        raise Refuse("bad-expect", TEXT_NO_EXPECT)
    out = []
    for value in (mtime, size):
        if isinstance(value, bool) or not isinstance(value, (int, str)) or not str(value).isdigit():
            raise Refuse("bad-expect", TEXT_NO_EXPECT)
        out.append(int(value))
    return out[0], out[1], sha if isinstance(sha, str) and _SHA.match(sha) else None


def save_text(path: Any, text: Any, expect: Any = None, *, roots: list[str] | None = None,
              home: str | None = None, trash: Callable[[str], None] | None = None) -> dict:
    """RPC files.textSave. expect: {mtime_ns, size, sha256?} from open_text (or [mtime_ns, size]).
    Encoding, BOM and line endings come from the file itself, which according to expect is exactly the one from
    opening. trash(path) puts old backups into the trash (default files.gio_trash)."""
    with _save_lock:
        try:
            return _save(path, text, expect, roots, home, trash)
        except Refuse as e:
            if e.code not in ("conflict", "readonly"):
                _log.info("Speichern %s: %s", path, e.message)
            return e.result()
        except OSError as e:
            _log.warning("Speichern %s: %s", path, e)
            return {"ok": False, "code": _write_code(e), "message": _write_reason(e)}
        except Exception:  # noqa: BLE001 - the page gets one sentence, details are in the log
            _log.exception("Speichern %s", path)
            return {"ok": False, "code": "failed", "message": TEXT_FAILED}


def _save(path: Any, text: Any, expect: Any, roots: list[str] | None, home: str | None,
          trash: Callable[[str], None] | None) -> dict:
    want_mtime, want_size, want_sha = _parse_expect(expect)
    if not isinstance(text, str):
        raise Refuse("bad-text", TEXT_BAD_TEXT)
    real, st = _resolve(path, roots)
    raw, fst = _read(real, st)
    if (fst.st_mtime_ns, len(raw)) != (want_mtime, want_size) \
            or (want_sha and hashlib.sha256(raw).hexdigest() != want_sha):
        raise Refuse("conflict", TEXT_CONFLICT)
    reason = readonly_reason(real, fst, home)
    if reason:
        raise Refuse("readonly", reason)
    doc = decode(raw)
    if doc["lines"] > MAX_EDIT_LINES:
        raise Refuse("readonly", RO_LINES)
    data = encode(text, doc)
    if len(data) > MAX_BYTES:
        raise Refuse("too-big", TEXT_NEW_TOO_BIG)
    if data == raw:
        return _saved(doc, _stamp(fst, raw), unchanged=True, backup="", message=TEXT_UNCHANGED)
    _check_space(os.path.dirname(real), len(data))
    backup = _make_backup(real, raw)
    try:
        _write_atomic(real, data, fst)
    except BaseException:
        _drop_backup(backup)
        raise
    try:
        prune(real, trash)
    except Exception:  # noqa: BLE001 - saved; old backups simply stay around then
        _log.exception("Old backups of %s", real)
    _log.info("Saved: %s (%d bytes, backup %s)", real, len(data), backup)
    return _saved(decode(data), _stamp(os.stat(real), data), unchanged=False, backup=backup, message=TEXT_SAVED)


def _saved(doc: dict, stamp: dict, **extra: Any) -> dict:
    """New state after saving: format and expect for the next save, without the text."""
    out = _public(doc)
    out.pop("text", None)
    return dict(out, ok=True, label=LABELS[doc["encoding"]], expect=stamp, **stamp, **extra)


def _check_space(folder: str, need: int) -> None:
    try:
        free = shutil.disk_usage(folder).free
    except OSError:
        return
    if free < need + SPACE_SLACK:
        raise Refuse("no-space", TEXT_NO_SPACE)


def _fsync_dir(folder: str) -> None:
    try:
        fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass                                    # some file systems (vfat, FUSE) cannot do that
    finally:
        os.close(fd)


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view):]


def _write_atomic(real: str, data: bytes, st: os.stat_result) -> None:
    """New content via a temporary file in the same folder: first written completely and onto the
    disk (fsync), then moved into place of the old one via os.replace. A crash in the middle leaves the
    old file in place; the half-written temporary one (our own) is removed."""
    folder = os.path.dirname(real)
    tmp = os.path.join(folder, TMP_PREFIX + uuid.uuid4().hex[:12] + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    placed = False
    try:
        try:
            os.fchmod(fd, stat.S_IMODE(st.st_mode))
        except OSError as e:                    # NTFS/vfat: permissions come from the mount options
            _log.info("Permissions for %s not carried over: %s", real, e)
        if st.st_gid != os.getgid():
            try:
                os.fchown(fd, -1, st.st_gid)    # group as before, as far as we are a member
            except OSError:
                pass
        _write_all(fd, data)
        os.fsync(fd)
        os.close(fd)
        fd = -1
        # Last look: if another program (a game on exit) replaced or changed the file during
        # writing, its state applies
        now = os.stat(real, follow_symlinks=False)
        if (now.st_dev, now.st_ino, now.st_mtime_ns, now.st_size) != (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size):
            raise Refuse("conflict", TEXT_CONFLICT)
        os.replace(tmp, real)
        placed = True
        _fsync_dir(folder)
    finally:
        if fd >= 0:
            os.close(fd)
        if not placed:
            try:
                os.unlink(tmp)                  # only our own temporary file
            except OSError:
                pass


# ====================================================================== Sicherungen
def backup_dir() -> str:
    """~/Games/backups/couch/bearbeitet; in test mode <COUCH_TEST_ROOT>/home/… (paths.user_place)."""
    return paths.user_place(os.path.join("Games", "backups", "couch", "bearbeitet"))


def backup_name(name: str, stamp: str, n: int = 1) -> str:
    """<stamp>-<name>, from the second backup within the same second <stamp>-<n>-<name>; at most
    255 bytes (the name is shortened before the extension)."""
    head = stamp + ("-%d" % n if n > 1 else "") + "-"
    room = 255 - len(os.fsencode(head))
    if len(os.fsencode(name)) > room:
        stem, ext = os.path.splitext(name)
        if len(os.fsencode(ext)) > 16:
            ext = ""
        cut = os.fsencode(stem)[:room - len(os.fsencode(ext))]
        # a UTF-8 character cut off at the end is dropped; badly encoded names stay bytes
        broken = any(0xdc80 <= ord(c) <= 0xdcff for c in stem)
        name = (os.fsdecode(cut) if broken else cut.decode("utf-8", "ignore")) + ext
    return head + name


def _make_backup(real: str, raw: bytes) -> str:
    folder = backup_dir()
    try:
        os.makedirs(folder, mode=0o700, exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        for n in range(1, 1000):
            name = backup_name(os.path.basename(real), stamp, n)
            target = os.path.join(folder, name)
            try:
                fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
            except FileExistsError:
                continue
            break
        else:
            raise Refuse("backup", TEXT_BACKUP % "no free name")
        done = False
        try:
            _write_all(fd, raw)
            os.fsync(fd)
            done = True
        finally:
            os.close(fd)
            if not done:
                try:
                    os.unlink(target)           # our own half-written backup
                except OSError:
                    pass
        _fsync_dir(folder)
    except OSError as e:
        raise Refuse("backup", TEXT_BACKUP % _short_reason(e))
    try:
        items = _index_read(folder)
        items[name] = {"source": real, "at": time.time_ns()}
        _index_write(folder, items)
    except OSError as e:                        # the backup exists; it is just never cleaned up
        _log.warning("Backup directory not written: %s", e)
    return target


def _drop_backup(target: str) -> None:
    """Saving failed: the backup just created equals the file that stays."""
    folder, name = os.path.split(target)
    try:
        os.unlink(target)
    except OSError:
        return
    try:
        items = _index_read(folder)
        if items.pop(name, None) is not None:
            _index_write(folder, items)
    except OSError:
        pass


def _index_read(folder: str) -> dict:
    try:
        with io.open(os.path.join(folder, INDEX_NAME), encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        # Broken: start anew. What is then no longer listed, nobody cleans up (safe)
        _log.warning("Backup directory unreadable, starting anew: %s", e)
        return {}
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, dict):
        return {}
    return {k: v for k, v in items.items() if isinstance(k, str) and isinstance(v, dict)}


def _index_write(folder: str, items: dict) -> None:
    path = os.path.join(folder, INDEX_NAME)
    tmp = path + ".neu"
    with io.open(tmp, "w", encoding="utf-8") as f:
        f.write(jsontext.dumps({"version": 1, "items": items}, indent=1, sort_keys=True))
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def _mine(items: dict, real: str) -> list[str]:
    """Names of the backups of real according to the directory, the newest first."""
    return [k for _at, k in sorted(((v.get("at") or 0, k) for k, v in items.items() if v.get("source") == real),
                                   reverse=True)]


def backups_of(real: str) -> list[str]:
    """Backups of this file according to the directory, the newest first (only existing ones)."""
    folder = backup_dir()
    found = [os.path.join(folder, k) for k in _mine(_index_read(folder), real)]
    return [p for p in found if os.path.isfile(p)]


def prune(real: str, trash: Callable[[str], None] | None = None, keep: int = BACKUP_KEEP) -> list[str]:
    """Keeps the newest keep backups of this file; older ones go to the trash (never
    permanently deleted). Only what is listed in the directory for exactly this file and lies as an
    ordinary file directly in the backup folder is touched."""
    folder = backup_dir()
    items = _index_read(folder)
    put_away = trash or default_trash
    gone, changed = [], False
    for name in _mine(items, real)[max(0, int(keep)):]:
        if not name or "/" in name or name.startswith(".") or name in (INDEX_NAME,):
            continue
        target = os.path.join(folder, name)
        try:
            st = os.lstat(target)
        except FileNotFoundError:
            items.pop(name, None)               # already gone (by hand): only from the directory
            changed = True
            continue
        except OSError:
            continue
        if not stat.S_ISREG(st.st_mode):
            continue
        try:
            put_away(target)
        except (OSError, ValueError) as e:
            _log.warning("Old backup stays: %s (%s)", target, e)
            continue
        items.pop(name, None)
        changed = True
        gone.append(target)
    if changed:
        _index_write(folder, items)
    return gone


def default_trash(path: str) -> None:
    """Trash of the system (files.gio_trash). In test mode the trash in the cage
    (xdgtrash.home_trash), so that nothing ever ends up outside (Gio created its own in /tmp)."""
    if not paths.test_mode():
        from . import files
        files.gio_trash(path)
        return
    from . import xdgtrash
    if not paths.test_root():
        raise ValueError("Test mode without a sandbox: nothing moved to the Trash.")
    base = xdgtrash.home_trash()
    os.makedirs(os.path.join(base, "files"), exist_ok=True)
    os.makedirs(os.path.join(base, "info"), exist_ok=True)
    name = os.path.basename(path)
    target = os.path.join(base, "files", name)
    while os.path.lexists(target) or os.path.lexists(os.path.join(base, "info", os.path.basename(target) + ".trashinfo")):
        target = os.path.join(base, "files", "%s.%s" % (name, uuid.uuid4().hex[:6]))
    info = os.path.join(base, "info", os.path.basename(target) + ".trashinfo")
    with io.open(info, "x", encoding="utf-8") as f:
        f.write("[Trash Info]\nPath=%s\nDeletionDate=%s\n" % (
            urllib.parse.quote(os.fsencode(path)), time.strftime("%Y-%m-%dT%H:%M:%S")))
    os.rename(path, target)


# ====================================================================== Meldungen
def _size_text(n: int) -> str:
    return "%.1f MB" % (n / 1048576)


def _read_reason(e: OSError) -> str:
    if e.errno in (errno.EACCES, errno.EPERM):
        return TEXT_NO_READ
    if e.errno == errno.EIO:
        return TEXT_READ_IO
    return TEXT_UNREADABLE


def _write_code(e: OSError) -> str:
    return {errno.ENOSPC: "no-space", errno.EDQUOT: "no-space", errno.EROFS: "readonly", errno.EACCES: "no-rights",
            errno.EPERM: "no-rights", errno.EIO: "io", errno.ENOENT: "gone"}.get(e.errno, "failed")


def _write_reason(e: OSError) -> str:
    return {"no-space": TEXT_NO_SPACE, "readonly": TEXT_ROFS, "no-rights": TEXT_NO_RIGHTS, "io": TEXT_IO,
            "gone": TEXT_GONE}.get(_write_code(e), TEXT_FAILED)


def _short_reason(e: OSError) -> str:
    return {"no-space": "no space left", "readonly": "Drive is read-only", "no-rights": "no write permission",
            "io": "Write error"}.get(_write_code(e), e.strerror or "Error")


# Short forms, as named in the job (this module itself never calls the built-in open)
open = open_text  # noqa: A001
save = save_text
