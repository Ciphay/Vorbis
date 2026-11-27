"""Source "local": games that the archive installer has created.

This module only reads (blocking: one JSON file, a few stat calls, the FSR scan). <data_dir>/library.json
is written only by the LibraryIndex.

The record of an archive game (the installer passes it on to add_local):

  {"id": "local:6f1c0a52c6f04d0d9c3d2d0f5a7b8e91",   Required. "local:" + uuid4().hex, stays forever
   "title": "Cool Game",                              Required. Display name
   "platform": "windows",                             Required. "windows" | "linux" | ROM system ("switch", "wiiu", ...)
   "install_dir": "/run/media/user/Games/Cool Game",  Required. Absolute path of the created folder
   "exe": "bin/CoolGame.exe",                         Required for windows/linux. Start file RELATIVE to install_dir, with "/"
   "exe_candidates": [                                 further start files for "Choose another start file"
      {"path": "bin/CoolGame.exe", "score": 106, "why": "Name = Spieltitel"},
      {"path": "Launcher.exe", "score": 41}],         (plain strings work too)
   "args": "",                                        Arguments as a string (shell notation) or a list
   "created": 1791900000.0,                           Unix time of the installation
   "archive": "/home/user/Downloads/Cool Game.zip",   Origin, for display only
   "marker": "9b0e6c1f52a84c0e",                      Random value of the job; also stored as field "token" in
                                                      <install_dir>/.couch-install.json (deletion protection per E17)
   "epic": "Fortnite",                                Epic games from the store only (E73): app name in legendary;
                                                      then started via bin/couch-epic-game
   "itch": {"id": "user/slug", "game_id": 341190,     itch.io games from the store only (E100, archive "itch.io"):
            "upload_id": 1, "build_id": 0,            origin of the installed file for the hint about a
            "updated_at": "…", "key_id": 2,           newer version; detail.store becomes "itchio" (STORE for umu)
            "page": "https://user.itch.io/slug"}}

Section "local" in library.json – all three forms are read:
  a) List of such records                             [ {record}, … ]
  b) Object ID -> record                              {"local:…": {record}}
  c) Object ID -> entry as an object, the fields of   {"local:…": {"id", "title", "source": "local", …,
     the record under "detail" (this is how             "detail": {"platform", "install_dir", "exe", …}}}
     LibraryIndex.add_local(entry) stores it today)
For c) record_to_entry(ctx, record) builds the matching entry; entry_to_record() is the way back.

Rules when reading:
  windows -> Entry(source="local", badge="PROTON"), linux -> badge "".
  ROM installations (every other platform) are left out here: the games appear via
  the emulator source; their record stays in the file for deletion.
  available = install_dir and the start file exist (re-checked on every read).
  A start file that points out of install_dir ("../…", absolute path, symlink) is not
  accepted. If the start file is still missing (the user has to choose first), the entry stays with
  available=False and the marker "needs-exe".
  The start file chosen by the user is in options["exe"]; the launcher evaluates it.

Result: detail={platform, install_dir, exe (relative), exe_path (absolute or ""), exe_candidates
  [{path, score, why}], args (list), created, archive, marker, marker_ok, fsr {…}}; plus for Epic
  epic/store, for launcher games launcher…/store and for itch.io (E100) itch/store "itchio".
"""
from __future__ import annotations

import json
import os
import shlex
import time
import uuid

from . import fsr as fsr_mod
from .model import Entry
from .sources import clean_text, err_text, read_json, sort_title, to_float

LIBRARY_FILE = "library.json"
SECTION = "local"
MARKER_FILE = ".couch-install.json"      # written by the installer (installer/trash.py MARKER_NAME)
RECORD_KEYS = ("platform", "install_dir", "exe", "exe_candidates", "args", "created", "archive", "marker", "epic",
               "launcher", "launcher_code", "folder_win", "launcher_prefix", "itch")
# Games via a vendor's launcher (E94): badge on the tile and STORE for umu/Proton
LAUNCHER_BADGES = {"battlenet": ("BATTLE.NET", "battlenet"), "ubisoft": ("UBISOFT", "ubisoft"), "rockstar": ("ROCKSTAR", "")}
PC_PLATFORMS = ("windows", "linux")
ITCH_ARCHIVE = "itch.io"                 # archive of the itch.io games from the store (E100)
ITCH_KEYS = {"id": str, "game_id": int, "upload_id": int, "build_id": int, "updated_at": str, "key_id": int, "page": str}


# ---------------------------------------------------------------- pure helpers (for installer and index)

def new_id() -> str:
    return "local:" + uuid.uuid4().hex


def make_record(title: str, platform: str, install_dir: str, exe: str = "", exe_candidates=(),
                args="", archive: str = "", marker: str = "", created: float | None = None,
                entry_id: str | None = None, epic: str = "", itch: dict | None = None) -> dict:
    """Builds a valid record for the "local" section. Pure, writes nothing."""
    rec = {
        "id": entry_id or new_id(), "title": title, "platform": platform,
        "install_dir": install_dir, "exe": exe.replace(os.sep, "/"),
        "exe_candidates": [dict(c) if isinstance(c, dict) else {"path": str(c)} for c in exe_candidates],
        "args": args, "created": time.time() if created is None else created,
        "archive": archive, "marker": marker,
    }
    if epic:
        rec["epic"] = epic
    if itch:
        rec["itch"] = itch_detail(itch)
    return rec


def itch_detail(value) -> dict:
    """Origin of an itch.io game (E100) in a fixed form: only known fields with a matching type. Pure."""
    out = {}
    for key, kind in ITCH_KEYS.items():
        raw = value.get(key) if isinstance(value, dict) else None
        if kind is int:
            if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 0:
                out[key] = raw
        elif isinstance(raw, str) and raw:
            out[key] = raw[:300]
    return out


def entry_to_record(entry: Entry) -> dict:
    """The record for an entry of this source (for LibraryIndex.add_local). Pure."""
    d = entry.detail
    rec = make_record(entry.title, d.get("platform", "windows"), d.get("install_dir", ""),
                      d.get("exe", ""), d.get("exe_candidates") or (), d.get("args") or "",
                      d.get("archive", ""), d.get("marker", ""), d.get("created"), entry.id, d.get("epic", ""),
                      d.get("itch") if isinstance(d.get("itch"), dict) else None)
    if d.get("launcher"):
        rec.update({k: d[k] for k in ("launcher", "launcher_code", "folder_win", "launcher_prefix") if k in d})
    return rec


def marker_valid(install_dir: str, marker: str) -> bool:
    """Does the folder carry this record's marker (field "token" in .couch-install.json)?
    Read-only and for display only; the installer's delete function checks itself and more strictly."""
    if not marker or not install_dir:
        return False
    path = os.path.join(install_dir, MARKER_FILE)
    try:
        if os.path.islink(path) or os.path.getsize(path) > 256 * 1024:
            return False
        with open(path, encoding="utf-8", errors="replace") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return False
    return isinstance(data, dict) and data.get("token") == marker


def resolve_exe(install_dir: str, exe: str) -> str | None:
    """Absolute path of the start file if it (resolved) stays inside install_dir; otherwise None."""
    if not install_dir or not exe or os.path.isabs(exe):
        return None
    path = os.path.normpath(os.path.join(install_dir, exe.replace("/", os.sep)))
    root = os.path.realpath(install_dir)
    real = os.path.realpath(path)
    if real != root and real.startswith(root.rstrip(os.sep) + os.sep):
        return path
    return None


def _args_list(value) -> list[str]:
    if isinstance(value, (list, tuple)):
        return [str(v) for v in value]
    if not value:
        return []
    try:
        return shlex.split(str(value))
    except ValueError:
        return str(value).split()


def _candidates(value) -> list[dict]:
    out = []
    for c in value if isinstance(value, (list, tuple)) else []:
        if isinstance(c, str) and c:
            out.append({"path": c, "score": None, "why": ""})
        elif isinstance(c, dict) and isinstance(c.get("path"), str) and c["path"]:
            out.append({"path": c["path"], "score": c.get("score"), "why": str(c.get("why") or "")})
    return out


# ---------------------------------------------------------------- Quelle

def read_records(ctx) -> list:
    """Raw records of the "local" section (also ROM installations). Blocking; does not raise."""
    path = os.path.join(ctx.data_dir, LIBRARY_FILE) if ctx.data_dir else ""
    if not path or not os.path.isfile(path):
        return []
    try:
        data = read_json(path)
    except (OSError, ValueError) as e:
        ctx.warn("local: %s not readable (%s)" % (LIBRARY_FILE, err_text(e)))
        return []
    records = data.get(SECTION) if isinstance(data, dict) else None
    if records is None:
        return []
    if isinstance(records, dict):
        return [as_record(value, key) for key, value in records.items()]
    if isinstance(records, list):
        return [as_record(value) for value in records]
    ctx.warn("local: section “local” in %s is neither a list nor an object" % LIBRARY_FILE)
    return []


def as_record(value, key: str | None = None):
    """Brings the three permitted forms to the flat record. Unusable data stays as it is
    (record_to_entry then reports it). Pure."""
    if not isinstance(value, dict):
        return value
    detail = value.get("detail")
    if isinstance(detail, dict) and "install_dir" not in value:
        # Form c): entry as an object, the fields of the record are under detail
        rec = {k: detail[k] for k in RECORD_KEYS if k in detail}
        rec["id"] = value.get("id") or key
        rec["title"] = value.get("title")
        return rec
    if key and not value.get("id"):
        return {**value, "id": key}
    return value


def record_to_entry(ctx, rec) -> Entry | None:
    """One record -> entry; None (with a warning) if it is unusable, None without a warning for ROMs."""
    if not isinstance(rec, dict):
        ctx.warn("local: entry skipped (not an object)")
        return None
    entry_id = rec.get("id")
    title = clean_text(rec.get("title"))
    if not isinstance(entry_id, str) or not entry_id.startswith("local:") or len(entry_id) <= 6:
        ctx.warn("local: entry “%s” skipped (ID missing or doesn't start with local:)" % (title or "?"))
        return None
    platform = str(rec.get("platform") or "").lower()
    if platform not in PC_PLATFORMS:
        return None                                  # ROM: appears via the emulator source
    install_dir = rec.get("install_dir")
    if not title or not isinstance(install_dir, str) or not os.path.isabs(install_dir):
        ctx.warn("local: entry %s skipped (title or folder missing)" % entry_id)
        return None
    exe = str(rec.get("exe") or "").replace("\\", "/").strip()
    tags = []
    if not exe:
        # The installer could not decide; the user chooses via “Choose executable”
        exe_path = ""
        tags.append("needs-exe")
    else:
        exe_path = resolve_exe(install_dir, exe)
        if exe_path is None:
            ctx.warn("local: %s skipped (executable “%s” is not in the game folder)" % (title, clean_text(exe)))
            return None
    available = bool(exe_path) and os.path.isdir(install_dir) and os.path.isfile(exe_path)
    scan = ctx.fsr.scan(install_dir) if platform == "windows" else None
    marker = str(rec.get("marker") or "")
    epic = clean_text(rec.get("epic")) if platform == "windows" else ""
    detail_epic = {"epic": epic, "store": "egs"} if epic else {}
    launcher = str(rec.get("launcher") or "") if platform == "windows" else ""
    badge = "EPIC" if epic else "PROTON" if platform == "windows" else ""
    if launcher in LAUNCHER_BADGES:
        badge, store = LAUNCHER_BADGES[launcher]
        detail_epic = {"launcher": launcher, "launcher_code": rec.get("launcher_code"),
                       "folder_win": str(rec.get("folder_win") or ""),
                       "launcher_prefix": str(rec.get("launcher_prefix") or ""), "store": store}
    elif not epic and str(rec.get("archive") or "") == ITCH_ARCHIVE:
        # itch.io from the store (E100): STORE for umu; the badge stays PROTON or empty (launch path)
        detail_epic = {"store": "itchio", "itch": itch_detail(rec.get("itch"))}
    return Entry(
        id=entry_id, title=title, kind="game", source="local",
        badge=badge,
        sort_title=sort_title(title), available=available, installed=True,
        tags=fsr_mod.tags_for(scan) + tags,
        detail={
            "platform": platform, "install_dir": install_dir, "exe": exe, "exe_path": exe_path,
            "exe_candidates": _candidates(rec.get("exe_candidates")), "args": _args_list(rec.get("args")),
            "created": to_float(rec.get("created")) or None, "archive": str(rec.get("archive") or ""),
            "marker": marker, "marker_ok": marker_valid(install_dir, marker),
            "fsr": fsr_mod.summary(scan), **detail_epic,
        })


def load(ctx) -> list[Entry]:
    """Archive games as entries. Blocking; does not raise, problems go into ctx.warnings."""
    out, seen = [], set()
    for rec in read_records(ctx):
        try:
            entry = record_to_entry(ctx, rec)
        except Exception as e:
            ctx.warn("local: entry skipped (%s)" % err_text(e))
            continue
        if entry is None:
            continue
        if entry.id in seen:
            ctx.warn("local: duplicate ID %s, second entry skipped" % entry.id)
            continue
        seen.add(entry.id)
        out.append(entry)
    return out
