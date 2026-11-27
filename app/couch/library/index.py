"""The library: merges the entries of all sources and keeps what couch itself knows about
a game (options, playtime, last played, hidden, own entries).

Sources are pluggable: register_source(name, fn) with fn() -> list[Entry]. They run in the
worker thread and write nothing. Their last result is stored in library-cache.json, so that
Home shows tiles immediately and so that entries of a removed disk stay as "not
available" instead of disappearing.

Imported games (E134): library.json "imported" holds, per source, a snapshot of entries that a
source once imported and afterwards only reads from (the games from Lutris, library/imported.py).
It is only written via keep_imported; the source reads it from the file like "local".

Disk gone: What a source no longer reports stays as available=False if its
location is on a missing volume (volume_missing) or as long as a registered
volume (add_volume, e.g. the games disk) is missing. A source that currently cannot read
raises SourceSkipped: then its last state stays unchanged.
"""
from __future__ import annotations

import calendar
import copy
import dataclasses
import json
import os
import re
import threading
import time
from concurrent.futures import Future
from typing import Any, Callable

from .. import jsontext, log, paths, system
from . import describe
from .model import OPTION_DEFAULTS, Entry, logo_value, pad_keys_value, pad_spots_value, source_title

_log = log.get("library")

SourceFn = Callable[[], list]

# Order = precedence for duplicate IDs (the source registered first wins)
_SOURCES: dict[str, SourceFn] = {}

_ENTRY_FIELDS = {f.name for f in dataclasses.fields(Entry)}
# Fields of detail in which sources store the location of a game (for "disk missing")
_PATH_KEYS = ("volume", "path", "dir", "install_dir", "exe", "rom", "file", "prefix")


class SourceSkipped(Exception):
    """A source cannot read right now (database locked, file being rewritten).
    Its last state stays; the log gets one line, no traceback."""


# Recently played games for the Home row (lib.list filter=recent without limit)
RECENT_LIMIT = 12
TITLE_MAX = 120                 # own name (E90), characters
# Session history (E99): <data>/sessions.json next to library.json, the oldest go first
SESSIONS_FILE = "sessions.json"
SESSIONS_MAX = 1000
# Games from Steam's library: Steam counts their playtime itself (localconfig.vdf)
_STEAM_APP = re.compile(r"steam:\d+")
# Very first start without a cache: this is how long lib.list waits at most for the first run
# of the sources, instead of showing the page an empty library
FIRST_LIST_WAIT_S = 1.5
# E106: IDs that mean the same game on another machine (Steam AppID, Lutris slug,
# fixed app tile). local:, emu:, rom:, shortcuts (steam:shortcut:…) and lutris:<slug>~<row>
# (row number of the Lutris database) are tied to the machine and are never transferred.
# E141: plus detected Flatpaks (flatpak:<id>, E140): the Flathub ID means the same app everywhere
# (hidden, order, playtime travel along)
TRANSFER_ID = re.compile(r"steam:\d{1,10}|lutris:[A-Za-z0-9][A-Za-z0-9._-]{0,199}|app:[A-Za-z0-9][A-Za-z0-9._-]{0,99}"
                         r"|flatpak:[A-Za-z_][A-Za-z0-9_-]{0,80}(\.[A-Za-z0-9_-]{1,80}){2,8}")
# E106: options with paths of this machine (savegame folder, start file) do not travel along. Neither do
# environment variables and start arguments: from a foreign backup (ZIP from a drive) they could
# load code at the next start (LD_PRELOAD on a file of the stick, follow-up fix E106)
LOCAL_OPTIONS = ("saves", "exe", "env", "args")
# E106: longest session a backup may bring along (more is an error in the file)
SESSION_MAX_S = 7 * 86400
# E108: look back, lists at most this long
STATS_TOP = 5
STATS_ADDED = 10
STATS_RANGES = ("week", "month", "all")
STATS_OFFSET_MAX = 520                  # ten years of weeks back
_MONTHS = ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
           "November", "December")
_MONTHS_SHORT = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def transferable(entry_id: Any) -> bool:
    """E106: Does this ID mean the same on every machine (backup and import)?"""
    return isinstance(entry_id, str) and TRANSFER_ID.fullmatch(entry_id) is not None


def is_steam_app(entry_id: Any) -> bool:
    """steam:<appid>: a game from Steam's library (not a shortcut). E106: its meta stays on
    import, even if it is not installed here yet."""
    return isinstance(entry_id, str) and _STEAM_APP.fullmatch(entry_id) is not None


def _midnight(year: int, month: int, day: int) -> float:
    """Midnight local time of this day; mktime itself converts days beyond the month end (32nd = 1st of
    the next month, 0th = last of the previous month) and knows daylight saving changes (tm_isdst = -1)."""
    return time.mktime((year, month, day, 0, 0, 0, 0, 0, -1))


def _date_of(stamp: float) -> time.struct_time:
    return time.localtime(stamp)


def _overlap(a_from: float, a_to: float, b_from: float, b_to: float) -> float:
    return max(0.0, min(a_to, b_to) - max(a_from, b_from))


def _period(kind: str, offset: int, now: float) -> tuple[list[float], list[str], str]:
    """Boundaries of the period (start of each day or month and the end), the names of the sections
    ("2026-10-21" or "2026-10") and the heading (E108)."""
    today = time.localtime(now)
    if kind == "week":
        first = today.tm_mday - today.tm_wday - 7 * offset
        bounds = [_midnight(today.tm_year, today.tm_mon, first + i) for i in range(8)]
        days = [_date_of(b) for b in bounds[:7]]
        dates = [time.strftime("%Y-%m-%d", d) for d in days]
        a, b = days[0], days[6]
        if (a.tm_year, a.tm_mon) == (b.tm_year, b.tm_mon):
            label = "%d–%d %s" % (a.tm_mday, b.tm_mday, _MONTHS_SHORT[b.tm_mon - 1])
        elif a.tm_year == b.tm_year:
            label = "%d %s – %d %s" % (a.tm_mday, _MONTHS_SHORT[a.tm_mon - 1], b.tm_mday, _MONTHS_SHORT[b.tm_mon - 1])
        else:
            label = "%d %s %d – %d %s %d" % (a.tm_mday, _MONTHS_SHORT[a.tm_mon - 1], a.tm_year,
                                               b.tm_mday, _MONTHS_SHORT[b.tm_mon - 1], b.tm_year)
        return bounds, dates, label
    if kind == "month":
        year, month = divmod(today.tm_year * 12 + today.tm_mon - 1 - offset, 12)
        month += 1
        length = calendar.monthrange(year, month)[1]
        bounds = [_midnight(year, month, 1 + i) for i in range(length + 1)]
        dates = ["%04d-%02d-%02d" % (year, month, 1 + i) for i in range(length)]
        return bounds, dates, "%s %d" % (_MONTHS[month - 1], year)
    # all: the last twelve months (the current one last) as sections
    months = []
    for back in range(11, -2, -1):
        year, month = divmod(today.tm_year * 12 + today.tm_mon - 1 - back, 12)
        months.append((year, month + 1))
    bounds = [_midnight(y, m, 1) for y, m in months]
    return bounds, ["%04d-%02d" % ym for ym in months[:12]], "Total"


def register_source(name: str, fn: SourceFn) -> None:
    """Registers a source for all future LibraryIndex objects."""
    _SOURCES[name] = fn


def unregister_source(name: str) -> None:
    _SOURCES.pop(name, None)


def _number(value: Any) -> float | None:
    """Number or None. bool, texts, lists and NaN/infinity do not count."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if value == value and abs(value) < 1e15 else None


_STR_FIELDS = ("kind", "source", "badge", "sort_title")
_CONTAINERS = {"art": dict, "options": dict, "detail": dict, "tags": list}
_BOOL_FIELDS = ("available", "installed", "hidden", "favorite")


def entry_from_dict(data: dict) -> Entry:
    """Unknown fields (older/newer version of the file) are ignored. The file may have been
    edited by hand or written by another version: without a usable id and
    title there is no entry (ValueError); all other fields with a wrong type fall back to
    their default, so that a single value never empties the whole library."""
    if not isinstance(data, dict):
        raise ValueError("Entry isn't an object")
    if not isinstance(data.get("id"), str) or not data["id"]:
        raise ValueError("Entry without a usable id")
    if not isinstance(data.get("title"), str):
        raise ValueError("entry %s without a usable title" % data["id"])
    clean: dict = {}
    for key, value in data.items():
        if key not in _ENTRY_FIELDS:
            continue
        if key in _STR_FIELDS and not isinstance(value, str):
            continue
        if key in _CONTAINERS and not isinstance(value, _CONTAINERS[key]):
            continue
        if key in _BOOL_FIELDS and not isinstance(value, bool):
            continue
        if key == "playtime":
            number = _number(value)
            if number is None or number < 0:
                continue
            value = int(number)
        elif key in ("last_played", "added"):
            number = _number(value)
            value = number if number is not None and number > 0 else None
        clean[key] = copy.deepcopy(value)
    return Entry(**clean)


def sane_entry(entry: Any) -> bool:
    """What a source delivers must have at least id and title as text (otherwise even
    sorting fails, and lib.list would stay empty forever)."""
    return isinstance(entry, Entry) and isinstance(entry.id, str) and bool(entry.id) \
        and isinstance(entry.title, str) and isinstance(entry.sort_title, str)


def clean_title(value: Any) -> str:
    """Own name (E90), cleaned like the titles of the sources. Load sources only here: the package
    loads index, and `python -m couch.library.sources` must not find sources in memory beforehand."""
    from .sources import clean_text
    return clean_text(value)[:TITLE_MAX] if isinstance(value, str) else ""


def clean_meta(record: dict) -> tuple[dict, bool]:
    """Record from library.json "meta" with checked types: (record, something discarded).
    Unknown keys (future version) stay."""
    out: dict = {}
    dropped = False
    for key, value in record.items():
        if key == "options":
            if not isinstance(value, dict):
                dropped = True
                continue
            value = {str(k): v for k, v in value.items()}
        elif key == "playtime":
            number = _number(value)
            if number is None or number < 0:
                dropped = True
                continue
            value = int(number)
        elif key == "last_played":
            number = _number(value)
            if number is None or number <= 0:
                dropped = dropped or value is not None
                continue
            value = number
        elif key == "hidden":
            if not isinstance(value, bool):
                dropped = True
                continue
        elif key in ("forgotten", "favorite"):
            if not isinstance(value, bool):
                dropped = True
                continue
        elif key == "title":
            value = clean_title(value)
            if not value:
                dropped = True
                continue
        out[str(key)] = value
    return out, dropped


def entry_to_dict(entry: Entry) -> dict:
    return dataclasses.asdict(entry)


def local_form(key: str, record: dict) -> dict:
    """Own entry from library.json in the form the index keeps (Entry as object).
    If the installer's flat record (library/local.py: install_dir, exe … at the
    top level) is found there, its fields move to detail; otherwise an entry without folder and start file
    would stay until the first run of the "local" source."""
    if isinstance(record.get("detail"), dict) or "install_dir" not in record:
        return record
    return {"id": record.get("id") or key, "title": record.get("title"), "kind": "game", "source": "local",
            "detail": {k: v for k, v in record.items() if k not in ("id", "title")}}


def volume_of(path: str) -> str | None:
    """Mount point of a removable drive on which path lies (otherwise None)."""
    parts = path.split(os.sep)
    if path.startswith("/run/media/") and len(parts) >= 5:
        return os.sep.join(parts[:5])
    if path.startswith(("/media/", "/mnt/")) and len(parts) >= 3:
        return os.sep.join(parts[:3])
    return None


def volume_missing(entry: Entry) -> bool:
    """True if the entry lies on a volume that is currently not mounted."""
    for key in _PATH_KEYS:
        value = entry.detail.get(key)
        if isinstance(value, str) and value.startswith(os.sep):
            vol = value if key == "volume" else volume_of(value)
            if vol and not os.path.ismount(vol):
                return True
    return False


class LibraryIndex:
    def __init__(self, path: str | None = None, cache_path: str | None = None,
                 sources: dict[str, SourceFn] | None = None,
                 on_main: Callable[[Callable[[], None]], None] | None = None,
                 missing: Callable[[Entry], bool] = volume_missing, writer: Any = None):
        self.path = path or paths.library_file()
        # writer (system.WriteBehind): library.json and the cache are written in a
        # thread of their own (no fsync in the main loop). Without writer immediately (tests).
        self._writer = writer
        self.cache_path = cache_path or paths.library_cache_file()
        self._own_sources = sources                 # None = the globally registered ones
        self._on_main = on_main or (lambda fn: fn())
        self._missing = missing
        self._lock = threading.RLock()
        self._observers: list[Callable[[], None]] = []
        self._meta: dict[str, dict] = {}            # id -> {options, playtime, last_played, hidden}
        self._local: dict[str, dict] = {}           # id -> Entry as dict (own entries)
        self._imported: dict[str, list[dict]] = {}  # source -> imported entries as dict (E134)
        self._scanned: dict[str, list[Entry]] = {}  # source -> entries of the last run
        self._dropped: set[str] = set()             # entries the user removed at the source (Atalho)
        self._entries: dict[str, Entry] = {}
        self._order: dict[str, int] = {}            # id -> position in the order of the sources
        self._volumes: list[tuple[str, bool]] = []  # (root, must be a mount point)
        # Images that were re-resolved after reading the sources: id -> (time, art)
        self._art_patch: dict[str, tuple[float, dict]] = {}
        self._scan: Future | None = None
        self._scan_again = False
        self.broken_copy: str | None = None
        # library.json was there at start, but not readable (permissions, disk error): never save,
        # otherwise the first save would replace playtimes, options and the records of the
        # archive games without a backup
        self.read_failed = False
        self._seen_since: float | None = None       # since when newly installed items are detected (_mark_seen)
        # E108 (E85): sources that have already run completely once (even empty). If a source delivers
        # something for the first time (ROM folder switched on), its inventory does not count as "new"
        self._seen_sources: set[str] | None = None
        # Names of the sources that are currently switched off (ROM folder with library.roms off; the
        # wiring sets the function). Their empty result does not enter them into seen_sources.
        self.inactive_sources: Callable[[], Any] | None = None
        self._refused_logged = False
        self.last_scan: float = 0.0
        self.errors: dict[str, str] = {}            # source -> error text of the last run
        self._warned: set[str] = set()
        self.option_validators: dict[str, Callable[[Any], Any]] = {}    # see register_rpc
        # What lib.get needs besides the entry (describe.py): the wiring sets a
        # function -> dict; detail_hooks(entry, result) may add to the result
        self.describe_env: Callable[[], dict] | None = None
        self.detail_hooks: list[Callable[[Entry, dict], None]] = []
        self._rename_hooks: list[Callable[[Entry], None]] = []
        self.sessions_path = os.path.join(os.path.dirname(self.path), SESSIONS_FILE)
        self._sessions: list[dict] | None = None    # only read on first use
        self._sessions_failed = False
        self._load()
        self._load_cache()
        self._rebuild()

    # ------------------------------------------------------------ Files
    def _load(self) -> None:
        try:
            with open(self.path, "rb") as f:
                blob = f.read()
        except FileNotFoundError:
            return
        except OSError as e:
            self.read_failed = True
            _log.error("library.json not readable (%s): changes only apply until restart, "
                       "the file stays unchanged", e)
            return
        # individual bytes that are not UTF-8 must not keep Home from starting
        try:
            raw, damaged = blob.decode("utf-8"), False
        except UnicodeDecodeError:
            raw, damaged = blob.decode("utf-8", errors="replace"), True
        try:
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise ValueError("top level is not an object")
            meta = data.get("meta", {})
            local = data.get("local", {})
            imported = data.get("imported", {})
            if not isinstance(meta, dict) or not isinstance(local, dict):
                raise ValueError("meta/local have the wrong shape")
        except (ValueError, RecursionError) as e:
            # Playtimes and own entries are user data: never overwrite silently
            self._keep_broken(blob)
            _log.error("library.json broken (%s); backup: %s", e, self.broken_copy)
            return
        since = _number(data.get("seen_since"))
        self._seen_since = since if since is not None and since > 0 else None
        listed = data.get("seen_sources")
        if isinstance(listed, list):
            self._seen_sources = {str(n) for n in listed if isinstance(n, str) and n}
        elif listed is not None:
            damaged = True
        # Valid JSON with wrong types (edited by hand, other version): discard single
        # values instead of letting the start fail; the original version stays in place
        self._meta = {}
        for key, record in meta.items():
            if not isinstance(record, dict):
                damaged = True
                continue
            self._meta[str(key)], dropped = clean_meta(record)
            damaged = damaged or dropped
        self._local = {}
        for key, record in local.items():
            if isinstance(record, dict):
                self._local[str(key)] = local_form(str(key), record)
            else:
                damaged = True
        # E134: imported entries. An unusable record is dropped (the original version stays as a backup),
        # the rest stay; a broken shape otherwise loses nothing from meta and local
        self._imported = {}
        if isinstance(imported, dict):
            for name, records in imported.items():
                if not isinstance(records, list):
                    damaged = True
                    continue
                good = [r for r in records if isinstance(r, dict) and isinstance(r.get("id"), str) and r["id"]
                        and isinstance(r.get("title"), str)]
                damaged = damaged or len(good) != len(records)
                self._imported[str(name)] = good
        else:
            damaged = True
        if damaged:
            self._keep_broken(blob)
            _log.error("library.json contains unusable values, they are skipped; "
                       "backup of the original version: %s", self.broken_copy)

    def _keep_broken(self, blob: bytes) -> None:
        self.broken_copy = "%s.broken-%s" % (self.path, time.strftime("%Y%m%d-%H%M%S"))
        try:
            system.write_atomic(self.broken_copy, blob)
        except OSError as e:
            # Never overwrite without a backup: playtimes, options and archive games would be gone
            _log.error("Backup of library.json failed (%s); the file stays untouched until the next start", e)
            self.broken_copy = None
            self.read_failed = True

    def _save(self) -> None:
        if self.read_failed:
            if not self._refused_logged:
                self._refused_logged = True
                _log.error("library.json is not saved: it was not readable at start (%s)", self.path)
            return
        data = {"version": 1, "meta": self._meta, "local": self._local}
        with self._lock:
            if self._imported:
                data["imported"] = copy.deepcopy(self._imported)
        if self._seen_since is not None:
            data["seen_since"] = self._seen_since
        if self._seen_sources is not None:
            data["seen_sources"] = sorted(self._seen_sources)
        text = jsontext.dumps(data, indent=1, sort_keys=True) + "\n"
        if self._writer is not None:
            self._writer.write(self.path, text)
            return
        try:
            system.write_atomic(self.path, text)
        except OSError as e:
            _log.error("library.json cannot be saved: %s", e)

    def _load_cache(self) -> None:
        try:
            with open(self.cache_path, encoding="utf-8", errors="replace") as f:
                data = json.load(f)
            for name, items in data.get("sources", {}).items():
                entries = []
                for item in items:
                    if isinstance(item, dict) and item.get("id") in ("app:steam",):
                        continue                    # tile removed (apps.REMOVED): not from the cache either
                    try:
                        entries.append(entry_from_dict(item))
                    except (ValueError, TypeError) as e:
                        _log.warning("library-cache.json: entry from %s skipped (%s)", name, e)
                self._scanned[str(name)] = entries
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError, AttributeError, RecursionError) as e:
            _log.warning("library-cache.json discarded: %s", e)     # just a cache
            self._scanned = {}

    def _save_cache(self) -> None:
        data = {"version": 1, "time": time.time(),
                "sources": {n: [entry_to_dict(e) for e in items]
                            for n, items in self._scanned.items()}}
        text = jsontext.dumps(data) + "\n"
        if self._writer is not None:
            self._writer.write(self.cache_path, text)
            return
        try:
            system.write_atomic(self.cache_path, text)
        except OSError as e:
            _log.warning("library-cache.json cannot be saved: %s", e)

    # ------------------------------------------------------------ Merging
    def _sources(self) -> dict[str, SourceFn]:
        return dict(_SOURCES if self._own_sources is None else self._own_sources)

    def _apply_meta(self, entry: Entry) -> Entry:
        meta = self._meta.get(entry.id)
        # Installed since: what Home has seen (_mark_seen), otherwise the time from the
        # installer's record (archive, Epic, GOG)
        seen = _number(meta.get("seen")) if isinstance(meta, dict) else None
        created = _number(entry.detail.get("created")) if isinstance(entry.detail, dict) else None
        entry.added = seen if seen is not None else (created if created and created > 0 else None)
        entry.added = entry.added if entry.added and entry.added > 0 else None
        # Favorite (E99): Steam's collection “Favorites” applies until the user sets it here themselves
        entry.favorite = isinstance(entry.detail, dict) and entry.detail.get("steam_favorite") is True
        if not isinstance(meta, dict) or not meta:
            return entry
        if isinstance(meta.get("favorite"), bool):
            entry.favorite = meta["favorite"]
        options = meta.get("options")
        if isinstance(options, dict):
            entry.options = {**(entry.options if isinstance(entry.options, dict) else {}), **options}
        # Steam counts its playtime itself; ours is added for own launches. For games from
        # Steam's library record_play no longer adds anything since E99 (otherwise double); what is
        # in meta.playtime up to then stays and still counts.
        # Only numbers count: a text at this spot must not cost us the start.
        entry.playtime = int(max(0.0, _number(entry.playtime) or 0.0)
                             + max(0.0, _number(meta.get("playtime")) or 0.0))
        stamps = [t for t in (_number(entry.last_played), _number(meta.get("last_played"))) if t and t > 0]
        entry.last_played = max(stamps) if stamps else None
        hidden = meta.get("hidden", entry.hidden)
        entry.hidden = hidden if isinstance(hidden, bool) else bool(entry.hidden is True)
        # Own name (E90): tile, search and sorting use it, the source's stays in detail
        title = meta.get("title")
        if isinstance(title, str) and title and title != entry.title:
            from .sources import sort_title
            entry.detail = {**(entry.detail if isinstance(entry.detail, dict) else {}), "original_title": entry.title}
            entry.title = title
            entry.sort_title = sort_title(title)
        return entry

    def _rebuild(self) -> None:
        try:
            merged = self._merge()
        except Exception:
            # Last safety net: better an empty library than a Home that does not start
            _log.exception("Library could not be merged, it stays empty for now")
            merged = {}
        with self._lock:
            self._entries = merged
            self._order = {eid: n for n, eid in enumerate(merged)}

    def _merge(self) -> dict[str, Entry]:
        merged: dict[str, Entry] = {}
        order = list(self._sources()) + [n for n in self._scanned if n not in self._sources()]
        for name in order:
            for entry in self._scanned.get(name, []):
                if not sane_entry(entry):
                    self._warn_once("Entry %r from source %s has no usable title and is skipped" % (getattr(entry, "id", "?"), name))
                    continue
                if entry.id in merged:
                    _log.debug("duplicate ID %s from source %s skipped", entry.id, name)
                    continue
                if self._forgotten(entry):
                    continue
                try:
                    merged[entry.id] = self._apply_meta(copy.deepcopy(entry))
                except Exception as e:      # a broken record must not drag the others down
                    self._warn_once("Entry %s skipped: %s: %s" % (entry.id, type(e).__name__, e))
        for eid, data in self._local.items():
            if eid not in merged:
                try:
                    merged[eid] = self._apply_meta(entry_from_dict(data))
                except Exception as e:
                    self._warn_once("own entry %s unreadable: %s" % (eid, e))
        return merged

    def _forgotten(self, entry: Entry) -> bool:
        """Removed from the list (E91) as long as the game is not available again."""
        return self.is_forgotten(getattr(entry, "id", None), getattr(entry, "available", True))

    def is_forgotten(self, entry_id: Any, available: Any) -> bool:
        """Like _forgotten, for one ID and its available (E134: number in the import notification)."""
        with self._lock:
            meta = self._meta.get(entry_id)
            return isinstance(meta, dict) and meta.get("forgotten") is True and available is False

    def _mark_seen(self, results: dict[str, list[Entry]] | None = None) -> bool:
        """After a complete run: when did a game appear as newly installed? Remembers the
        time in meta.seen. The very first time (no seen_since yet) everything present counts as
        having always been there, otherwise the whole library would show up as "new" at the front. Uninstalled (installed
        False) it forgets the time: installed again it is new again. Returns whether anything changed.

        E108 (E85): results (source -> entries delivered in this run) feeds seen_sources. A source that
        has run completely is in it afterwards, even if it was empty: its first game is then
        really newly installed (new system: first store, Steam or Lutris game). If a source delivers
        games that were never in it (switched off, failed or new, e.g. the ROM folder after
        switching on), its whole inventory counts as always there (seen = 0) and does not flood the Home
        row. Switched-off sources (inactive_sources) stay out with their empty result. If
        seen_sources is still missing (version before, very first run), the sources that ran are
        entered silently: there the previous rule applies."""
        now = time.time()
        first = self._seen_since is None
        changed = first
        ran = set(results or {})
        try:
            off = set(self.inactive_sources() or ()) if callable(self.inactive_sources) else set()
        except Exception:
            _log.exception("switched-off sources")
            off = set(ran)                  # when in doubt do not enter an empty source
        delivering = {name for name, items in (results or {}).items()
                      if any(isinstance(e, Entry) and e.kind == "game" for e in items)}
        if self._seen_sources is None:
            self._seen_sources = set(delivering) | (ran - off)
            changed = True
        fresh_sources = delivering - self._seen_sources
        # Where an entry came from in this run (with a duplicate ID the earlier source wins, as in _merge)
        came_from: dict[str, str] = {}
        for name, items in (results or {}).items():
            for e in items:
                if isinstance(e, Entry):
                    came_from.setdefault(e.id, name)
        with self._lock:
            entries = list(self._entries.values())
        for e in entries:
            if e.kind != "game":
                continue
            meta = self._meta.get(e.id)
            if isinstance(meta, dict) and meta.get("forgotten") is True and e.available:
                meta.pop("forgotten")                   # back (newly installed): back in the list
                changed = True
            if e.installed:
                if not isinstance(meta, dict) or "seen" not in meta:
                    created = _number(e.detail.get("created")) if isinstance(e.detail, dict) else None
                    old = first or came_from.get(e.id) in fresh_sources
                    self._meta.setdefault(e.id, {})["seen"] = 0 if old else (created if created and created > 0 else now)
                    changed = True
            elif isinstance(meta, dict) and "seen" in meta:
                meta.pop("seen")
                changed = True
        if fresh_sources:
            _log.info("Sources deliver games for the first time, their inventory does not count as new: %s",
                      ", ".join(sorted(fresh_sources)))
        newly = (fresh_sources | (ran - off)) - self._seen_sources
        if newly:
            self._seen_sources |= newly
            changed = True
        if first:
            self._seen_since = now
        if changed:
            self._save()
        return changed

    def _warn_once(self, text: str) -> None:
        # _rebuild runs after every change: do not repeat the same line every time
        if text not in self._warned:
            self._warned.add(text)
            _log.warning("%s", text)

    def _notify(self) -> None:
        for fn in list(self._observers):
            try:
                fn()
            except Exception:
                _log.exception("library observer")

    # ------------------------------------------------------------ Interface (interfaces.LibraryIndex)
    def entries(self) -> list[Entry]:
        with self._lock:
            items = list(self._entries.values())
        return sorted(items, key=lambda e: str(e.sort_title or e.title or "").casefold())

    def get(self, entry_id: str) -> Entry | None:
        with self._lock:
            return self._entries.get(entry_id)

    def on_change(self, fn: Callable[[], None]) -> None:
        self._observers.append(fn)

    def on_rename(self, fn: Callable[[Entry], None]) -> None:
        """fn(entry) after lib.rename, if the effective name has really changed (E99:
        re-resolve images, search the net with the new name)."""
        self._rename_hooks.append(fn)

    def own_title(self, entry_id: str) -> str | None:
        """Own name (E90) or None. Only reads meta: also in the reading thread."""
        meta = self._meta.get(entry_id)
        title = meta.get("title") if isinstance(meta, dict) else None
        return title if isinstance(title, str) and title else None

    def with_own_title(self, entry: Entry) -> Entry:
        """Entry of a source with the own name, as _apply_meta sets it (E90). For the
        images while reading: placeholder and memo sheet hang on the title; with the source's name
        a different version would arise there than in the images thread, and each would delete the other (E99).
        Returns: a copy (detail shallow-copied) or, without an own name, the entry itself."""
        title = self.own_title(entry.id)
        if title is None or title == entry.title:
            return entry
        from .sources import sort_title
        detail = entry.detail if isinstance(entry.detail, dict) else {}
        return dataclasses.replace(entry, title=title, sort_title=sort_title(title),
                                   detail={**detail, "original_title": entry.title})

    def first_scan_pending(self) -> Future | None:
        """The very first run of the sources is still running and nothing came from the cache
        (cold start): its future, otherwise None."""
        with self._lock:
            if self.last_scan or any(self._scanned.values()) or self._scan is None \
                    or self._scan.done():
                return None
            return self._scan

    def position(self, entry_id: str) -> int:
        """Position in the order of the sources (apps are fixed like this: Steam, YouTube, Kodi …)."""
        with self._lock:
            return self._order.get(entry_id, len(self._order))

    # ------------------------------------------------------------ Volumes
    def add_volume(self, path: str, mount: bool | None = None) -> None:
        """Registers a volume on which games lie (the games disk). If it is missing,
        nothing disappears on reading. mount: the root must be a mount point
        (default: yes if it looks like one, /run/media/<user>/<name>)."""
        if not path or not os.path.isabs(path):
            return
        if mount is None:
            mount = volume_of(path) == path.rstrip(os.sep)
        item = (path.rstrip(os.sep) or os.sep, bool(mount))
        if item not in self._volumes:
            self._volumes.append(item)

    def missing_volumes(self) -> list[str]:
        """Registered volumes that are currently not there."""
        gone = []
        for root, mount in self._volumes:
            try:
                there = os.path.isdir(root) and (os.path.ismount(root) if mount else True)
            except OSError:
                there = False
            if not there:
                gone.append(root)
        return gone

    def set_option(self, entry_id: str, key: str, value: Any) -> None:
        if key not in OPTION_DEFAULTS:
            raise KeyError("unknown option: %s" % key)
        if self.get(entry_id) is None:
            raise KeyError("unknown entry: %s" % entry_id)
        json.dumps(value)
        meta = self._meta.setdefault(entry_id, {})
        options = meta.setdefault("options", {})
        if value == OPTION_DEFAULTS[key]:
            options.pop(key, None)              # only store deviations
        else:
            options[key] = copy.deepcopy(value)
        self._changed()

    def set_hidden(self, entry_id: str, hidden: bool) -> None:
        if self.get(entry_id) is None:
            raise KeyError("unknown entry: %s" % entry_id)
        self._meta.setdefault(entry_id, {})["hidden"] = bool(hidden)
        self._changed()

    def hidden_by_user(self, kind: str | None = None) -> list[Entry]:
        """E141: Entries that someone has hidden (meta.hidden), in name order. What a source hides itself
        (the emulator entries app:emu-*, E105) does not count: nobody hid that, so there is no way
        back."""
        out = []
        for entry in self.entries():
            meta = self._meta.get(entry.id)
            if isinstance(meta, dict) and meta.get("hidden") is True and entry.hidden and (kind is None or entry.kind == kind):
                out.append(entry)
        return sorted(out, key=lambda e: (e.sort_title or e.title or "").casefold())

    def files_gone(self, entry: Entry) -> bool:
        """Game folder deleted by hand (E91): not available although its volume is there.
        Steam games do not count (Steam uninstalls there), apps neither."""
        if entry.kind != "game" or entry.available or not entry.installed or entry.source == "steam":
            return False
        if self._missing(entry):
            return False
        where = describe.location(entry)
        if not where or not os.path.isabs(where):
            return True
        vol = volume_of(where)
        if vol and not os.path.ismount(vol):
            return False
        return not os.path.lexists(where) and os.path.isdir(os.path.dirname(os.path.normpath(where)))

    def forget(self, entry_id: str) -> bool:
        """"Remove from list" (E91), only if files_gone. Own entries disappear completely,
        those of other sources (Lutris …) are remembered by meta.forgotten; their files stay untouched.
        If the game reappears (newly installed), it is in the list again."""
        entry = self.get(entry_id)
        if entry is None or not self.files_gone(entry):
            return False
        if entry.source == "local" and entry_id in self._local:
            return self.remove_local(entry_id)
        self._meta.setdefault(entry_id, {})["forgotten"] = True
        self._changed()
        return True

    def set_title(self, entry_id: str, title: Any) -> str:
        """Own name (E90). Empty or equal to the source's: back to the source's name.
        Returns: the name that applies now."""
        entry = self.get(entry_id)
        if entry is None:
            raise KeyError("unknown entry: %s" % entry_id)
        title = clean_title(title)
        original = source_title(entry)
        before = entry.title
        meta = self._meta.setdefault(entry_id, {})
        if not title or title == original:
            meta.pop("title", None)
            title = original
        else:
            meta["title"] = title
        self._changed()
        after = self.get(entry_id)
        if after is not None and after.title != before:
            for fn in list(self._rename_hooks):
                try:
                    fn(after)
                except Exception:
                    _log.exception("Hook after renaming")
        return title

    def set_favorite(self, entry_id: str, favorite: bool) -> None:
        """Favorite (E99). The choice also applies against Steam's "Favoriten" collection (which is only read)."""
        if self.get(entry_id) is None:
            raise KeyError("unknown entry: %s" % entry_id)
        self._meta.setdefault(entry_id, {})["favorite"] = bool(favorite)
        self._changed()

    def record_play(self, entry_id: str, seconds: int) -> None:
        seconds = max(0, int(seconds))
        meta = self._meta.setdefault(entry_id, {})
        # Steam counts the playtime of games from Steam's library itself (localconfig.vdf); since they run under our
        # reaper (E57), every session was counted a second time here (E99). What is already in
        # meta.playtime stays unchanged. Shortcuts (steam:shortcut:…) still count:
        # for them localconfig.vdf has no playtime.
        if not _STEAM_APP.fullmatch(entry_id):
            meta["playtime"] = int(meta.get("playtime") or 0) + seconds
        meta["last_played"] = time.time()
        entry = self.get(entry_id)
        if seconds and (entry is None or entry.kind == "game"):
            self._add_session(entry_id, seconds)
        self._changed()

    # ------------------------------------------------------------ Session history (E99)
    def sessions(self) -> list[dict]:
        """[{id, start, seconds}] old sessions first; at most SESSIONS_MAX."""
        if self._sessions is None:
            self._sessions = self._load_sessions()
        return self._sessions

    def _load_sessions(self) -> list[dict]:
        try:
            with open(self.sessions_path, "rb") as f:
                blob = f.read()
        except FileNotFoundError:
            return []
        except OSError as e:
            # permissions, disk errors: never overwrite what could not be read
            self._sessions_failed = True
            _log.error("sessions.json not readable (%s): sessions will not be saved until restart", e)
            return []
        try:
            data = json.loads(blob.decode("utf-8", errors="replace"))
            items = data.get("sessions") if isinstance(data, dict) else None
            if not isinstance(items, list):
                raise ValueError("no sessions section")
        except (ValueError, RecursionError) as e:
            # Broken: a backup next to it like library.json, then continue empty (E99; before, the
            # history stayed empty forever). Only without a backup the file stays untouched
            backup = "%s.broken-%s" % (self.sessions_path, time.strftime("%Y%m%d-%H%M%S"))
            try:
                system.write_atomic(backup, blob)
            except OSError as e2:
                self._sessions_failed = True
                _log.error("sessions.json broken (%s), backup failed (%s): sessions will not be "
                           "saved", e, e2)
                return []
            _log.error("sessions.json broken (%s); backup: %s; the history starts anew", e, backup)
            return []
        out = []
        for item in items:
            if not isinstance(item, dict) or not isinstance(item.get("id"), str):
                continue
            start, seconds = _number(item.get("start")), _number(item.get("seconds"))
            if start and start > 0 and seconds is not None and seconds > 0:
                out.append({"id": item["id"], "start": start, "seconds": int(seconds)})
        return out[-SESSIONS_MAX:]

    def _add_session(self, entry_id: str, seconds: int) -> None:
        items = self.sessions()
        items.append({"id": entry_id, "start": round(time.time() - seconds, 1), "seconds": int(seconds)})
        del items[:-SESSIONS_MAX]
        self._save_sessions()

    def _save_sessions(self) -> None:
        if self._sessions_failed:
            return
        items = self.sessions()
        text = jsontext.dumps({"version": 1, "sessions": items}) + "\n"
        if self._writer is not None:
            self._writer.write(self.sessions_path, text)
            return
        try:
            system.write_atomic(self.sessions_path, text)
        except OSError as e:
            _log.error("sessions.json cannot be saved: %s", e)

    def week_playtime(self, entry_id: str, now: float | None = None) -> int:
        """Seconds this game was played in the current calendar week (from Monday 0:00, local time),
        according to the session history. Fast, from memory only."""
        now = time.time() if now is None else now
        day = time.localtime(now)
        monday = time.mktime((day.tm_year, day.tm_mon, day.tm_mday - day.tm_wday, 0, 0, 0, 0, 0, -1))
        total = 0.0
        for item in self.sessions():
            if item["id"] == entry_id:
                end = item["start"] + item["seconds"]
                total += max(0.0, min(end, now) - max(item["start"], monday))
        return int(total)

    # ------------------------------------------------------------ Look back (E108)
    def stats(self, range: str = "week", offset: int = 0, now: float | None = None) -> dict:
        """Playtime look-back "Your week" (E108) purely from memory (session history E99, all sources).

        range: week (from Monday 0:00 local time) | month (calendar month) | all (everything; days = the last
        12 months as months). offset: this many periods back (0 = the current one; no effect for all).
        Day boundaries via time.mktime per day: the week of a daylight saving change has a day with 23 or 25
        hours. Sessions across a boundary are split, counting goes up to now. Hidden games
        count along, but are not named (top, longest, added). ValueError for an unknown range.
        {range, offset, from, to, label, total, previous_total (None for all), days: [{date, seconds}],
         top: [{id, title, seconds, sessions}], sessions, longest: {id, title, seconds, start} | None,
         added: [{id, title, added}], older: whether there are earlier sessions}; seconds as integers,
        title "" for a game the library no longer knows."""
        if range not in STATS_RANGES:
            raise ValueError("This time period doesn't exist.")
        now = time.time() if now is None else float(now)
        if isinstance(offset, bool) or not isinstance(offset, (int, float)) or offset != offset:
            offset = 0
        offset = 0 if range == "all" else max(0, min(STATS_OFFSET_MAX, int(offset)))
        bounds, dates, label = _period(range, offset, now)
        items = list(self.sessions())
        start = bounds[0]
        if range == "all":
            start = min([bounds[0]] + [s["start"] for s in items])
        end = bounds[-1]
        days = [{"date": d, "seconds": 0.0} for d in dates]
        per_game: dict[str, list] = {}          # id -> [seconds, sessions]
        longest: tuple[float, dict] | None = None
        total = count = 0.0
        for s in items:
            s_from, s_to = s["start"], min(s["start"] + s["seconds"], now)
            part = _overlap(s_from, s_to, start, end)
            if part <= 0:
                continue
            total += part
            count += 1
            for i, day in enumerate(days):         # range here is the period (contract 4.8)
                day["seconds"] += _overlap(s_from, s_to, bounds[i], bounds[i + 1])
            game = per_game.setdefault(s["id"], [0.0, 0])
            game[0] += part
            game[1] += 1
            if self._nameable(s["id"]) and (longest is None or part > longest[0]):
                longest = (part, {"id": s["id"], "start": max(s_from, start)})
        previous = None
        if range != "all":
            p_bounds, _dates, _label = _period(range, offset + 1, now)
            previous = int(round(sum(_overlap(s["start"], min(s["start"] + s["seconds"], now), p_bounds[0], p_bounds[-1])
                                     for s in items)))
        top = sorted(((sec, n, gid) for gid, (sec, n) in per_game.items() if self._nameable(gid)),
                     key=lambda t: (-t[0], self._stats_title(t[2]).casefold(), t[2]))[:STATS_TOP]
        added = []
        for e in self.entries():
            stamp = _number(e.added)
            if e.kind == "game" and not e.hidden and stamp and start <= stamp < end:
                added.append({"id": e.id, "title": e.title, "added": stamp})
        added.sort(key=lambda a: (-a["added"], a["title"].casefold()))
        return {
            "range": range, "offset": offset, "from": start, "to": end, "label": label,
            "total": int(round(total)), "previous_total": previous,
            "days": [{"date": d["date"], "seconds": int(round(d["seconds"]))} for d in days],
            "top": [{"id": gid, "title": self._stats_title(gid), "seconds": int(round(sec)), "sessions": n}
                    for sec, n, gid in top],
            "sessions": int(count),
            "longest": None if longest is None else {
                "id": longest[1]["id"], "title": self._stats_title(longest[1]["id"]),
                "seconds": int(round(longest[0])), "start": longest[1]["start"]},
            "added": added[:STATS_ADDED],
            # are there more sessions further back? (the page only pages that far)
            "older": range != "all" and any(s["start"] < start for s in items),
        }

    def _nameable(self, entry_id: str) -> bool:
        """May the look-back name this game? Hidden ones not (they only count along)."""
        entry = self.get(entry_id)
        if entry is not None:
            return not entry.hidden
        meta = self._meta.get(entry_id)
        return not (isinstance(meta, dict) and meta.get("hidden") is True)

    def _stats_title(self, entry_id: str) -> str:
        entry = self.get(entry_id)
        return entry.title if entry is not None else (self.own_title(entry_id) or "")

    # ------------------------------------------------------------ Backup and import (E106)
    def export_meta(self) -> dict:
        """What the index knows about transferable entries (transferable): per ID {title?, favorite?,
        hidden?, options?, playtime?, last_played?}. Without seen, forgotten, own entries (local),
        detail and options with paths of this machine (LOCAL_OPTIONS). A copy; main loop."""
        out: dict[str, dict] = {}
        for entry_id, meta in self._meta.items():
            if not transferable(entry_id) or not isinstance(meta, dict):
                continue
            rec: dict = {}
            title = meta.get("title")
            if isinstance(title, str) and title:
                rec["title"] = title
            for key in ("favorite", "hidden"):
                if isinstance(meta.get(key), bool):
                    rec[key] = meta[key]
            options = meta.get("options")
            if isinstance(options, dict):
                kept = {k: copy.deepcopy(v) for k, v in options.items()
                        if k in OPTION_DEFAULTS and k not in LOCAL_OPTIONS}
                if kept:
                    rec["options"] = kept
            playtime = _number(meta.get("playtime"))
            if playtime and playtime > 0:
                rec["playtime"] = int(playtime)
            last = _number(meta.get("last_played"))
            if last and last > 0:
                rec["last_played"] = last
            if rec:
                out[entry_id] = rec
        return out

    def import_meta(self, data: Any, now: float | None = None) -> dict:
        """Takes over export_meta() of another machine (E106). Matching is by ID: what is here
        unknown or not transferable is skipped, except steam:<appid> (stays as
        meta in case the game is installed later). title cleaned like lib.rename (equal to the source's
        = none), favorite and hidden only as on/off, options checked individually (check_option
        and the wiring's checks; invalid ones and LOCAL_OPTIONS are dropped), playtime and
        last_played = maximum of existing and backup (importing twice doubles nothing;
        last_played at most now). Writes library.json once. Main loop.
        Result {applied: number of imported IDs, skipped: [IDs]}."""
        now = time.time() if now is None else float(now)
        applied, skipped = 0, []
        if not isinstance(data, dict):
            return {"applied": 0, "skipped": []}
        for raw_id, record in data.items():
            entry_id = str(raw_id)
            entry = self.get(entry_id) if transferable(entry_id) else None
            if not isinstance(record, dict) or not transferable(entry_id) \
                    or (entry is None and not _STEAM_APP.fullmatch(entry_id)):
                skipped.append(entry_id)
                continue
            meta = copy.deepcopy(self._meta.get(entry_id)) if isinstance(self._meta.get(entry_id), dict) else {}
            if "title" in record:
                title = clean_title(record.get("title"))
                original = source_title(entry) if entry is not None else ""
                if title and title != original:
                    meta["title"] = title
                elif title:
                    meta.pop("title", None)
            for key in ("favorite", "hidden"):
                if isinstance(record.get(key), bool):
                    meta[key] = record[key]
            options = record.get("options")
            if isinstance(options, dict):
                mine = dict(meta.get("options")) if isinstance(meta.get("options"), dict) else {}
                for key, value in options.items():
                    if key not in OPTION_DEFAULTS or key in LOCAL_OPTIONS:
                        continue
                    try:
                        value = check_option(key, copy.deepcopy(value))
                        extra = self.option_validators.get(key)
                        if extra is not None:
                            value = extra(value)
                        json.dumps(value)
                    except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
                        continue
                    if value == OPTION_DEFAULTS[key]:
                        mine.pop(key, None)
                    else:
                        mine[key] = value
                if mine:
                    meta["options"] = mine
                else:
                    meta.pop("options", None)
            playtime = _number(record.get("playtime"))
            if playtime is not None and playtime > 0:
                meta["playtime"] = max(int(_number(meta.get("playtime")) or 0), int(playtime))
            last = _number(record.get("last_played"))
            if last is not None and last > 0:
                meta["last_played"] = max(_number(meta.get("last_played")) or 0.0, min(last, now))
            if meta:
                self._meta[entry_id] = meta
            applied += 1
        if applied:
            self._changed()
        return {"applied": applied, "skipped": skipped}

    def export_sessions(self) -> list[dict]:
        """Session history of the transferable entries (E106), oldest first. A copy."""
        return [dict(s) for s in self.sessions() if transferable(s.get("id"))]

    def import_sessions(self, items: Any) -> dict:
        """Add sessions from a backup (E106). Only transferable IDs that are known here
        (steam:<appid> always, like import_meta); a session with the same ID and start time exists only
        once (importing twice changes nothing), at most SESSIONS_MAX. sessions.json is still only written
        by the index. Main loop. Result {applied, skipped}."""
        have = self.sessions()
        keys = {(s["id"], round(float(s["start"]), 1)) for s in have}
        added = skipped = 0
        for item in items if isinstance(items, list) else []:
            entry_id = item.get("id") if isinstance(item, dict) else None
            start = _number(item.get("start")) if isinstance(item, dict) else None
            seconds = _number(item.get("seconds")) if isinstance(item, dict) else None
            if not transferable(entry_id) or start is None or start <= 0 or seconds is None \
                    or not 0 < seconds <= SESSION_MAX_S \
                    or (self.get(entry_id) is None and not _STEAM_APP.fullmatch(entry_id)):
                skipped += 1
                continue
            key = (entry_id, round(start, 1))
            if key in keys:
                continue
            keys.add(key)
            have.append({"id": entry_id, "start": round(start, 1), "seconds": int(seconds)})
            added += 1
        if added:
            have.sort(key=lambda s: s["start"])
            del have[:-SESSIONS_MAX]
            self._save_sessions()
        return {"applied": added, "skipped": skipped}

    def touch(self, entry_id: str) -> None:
        """Only set "last played" (at start, so the tile is at the front immediately)."""
        self._meta.setdefault(entry_id, {})["last_played"] = time.time()
        self._changed()

    def add_local(self, entry: Entry) -> None:
        """Insert an own entry or replace it (same id)."""
        self._local[entry.id] = entry_to_dict(entry)
        # What the "local" source read in the last run is thereby outdated: otherwise
        # the library would show the old start file until the next read
        self._drop_scanned(entry.id)
        self._changed()

    def remove_local(self, entry_id: str) -> bool:
        """Removes an own entry from the list. Does not touch files."""
        if self._local.pop(entry_id, None) is None:
            return False
        self._drop_scanned(entry_id)
        self._art_patch.pop(entry_id, None)
        self._changed()
        return True

    def local_ids(self) -> list[str]:
        return list(self._local)

    # ------------------------------------------------------------ Imported entries (E134)
    def imported(self, name: str) -> list[dict]:
        """The snapshot of a source (copy; empty if there is none). Also from threads."""
        with self._lock:
            return copy.deepcopy(self._imported.get(name, []))

    def keep_imported(self, name: str, records: list, then: Callable[[bool], None] | None = None) -> None:
        """Main loop: keep the snapshot of a source (library.json "imported", E134). then(written)
        is called as soon as library.json is on the disk (with writer in a short thread of its own after its
        flush, without it immediately): only then does the source note the import as done. If library.json was
        not readable at start, nothing is saved; the source checks the disk itself and imports again
        at the next start. Changes no entries and reports nothing (the run of the sources does that)."""
        good = [copy.deepcopy(r) for r in records if isinstance(r, dict) and isinstance(r.get("id"), str)
                and isinstance(r.get("title"), str)]
        with self._lock:
            self._imported[str(name)] = good
        self._save()
        if then is None:
            return

        def done(flushed: bool) -> None:
            try:
                then(flushed)
            except Exception:
                _log.exception("Callback after saving the imported entries (%s)", name)
        if self._writer is None:
            done(True)
            return
        writer = self._writer
        threading.Thread(target=lambda: done(bool(writer.flush(30.0))), name="couch-imported",
                         daemon=True).start()

    def _drop_scanned(self, entry_id: str) -> None:
        for name, items in self._scanned.items():
            if any(e.id == entry_id and e.source == "local" for e in items):
                self._scanned[name] = [e for e in items
                                       if not (e.id == entry_id and e.source == "local")]

    # ------------------------------------------------------------ Adding images later
    def update_art(self, arts: dict[str, dict], notify: bool = False) -> list[str]:
        """Replaces the images of individual entries without re-reading the sources (main loop).

        For images that only become ready after reading (derivation, fetch from the net).
        A run of the sources that began before this change does not overwrite them.
        Returns: IDs for which something changed for the UI."""
        now = time.monotonic()
        changed: list[str] = []
        with self._lock:
            for entry_id, art in arts.items():
                if not isinstance(entry_id, str) or not isinstance(art, dict):
                    continue
                self._art_patch[entry_id] = (now, dict(art))
                for items in self._scanned.values():
                    for entry in items:
                        if entry.id == entry_id and entry.art != art:
                            entry.art = dict(art)
                local = self._local.get(entry_id)
                if isinstance(local, dict) and local.get("art") != art:
                    local["art"] = dict(art)
                merged = self._entries.get(entry_id)
                if merged is not None and merged.art != art:
                    merged.art = dict(art)
                    changed.append(entry_id)
        # Does not write the cache on every call (runs in the main loop): a timer merges consecutive calls,
        # so that the next opening already shows the images the Bilder-Thread has just completed
        if changed:
            self._save_cache_soon()
        if notify and changed:
            self._notify()
        return changed

    def _save_cache_soon(self, delay: float = 4.0) -> None:
        with self._lock:
            if getattr(self, "_cache_timer", None) is not None:
                return
            timer = threading.Timer(delay, self._flush_cache)
            timer.daemon = True
            self._cache_timer = timer
        timer.start()

    def _flush_cache(self) -> None:
        with self._lock:
            self._cache_timer = None
            try:
                self._save_cache()
            except Exception:
                _log.exception("library-cache.json")

    def _changed(self) -> None:
        self._save()
        self._rebuild()
        self._notify()

    # ------------------------------------------------------------ Reading
    def drop_on_next_scan(self, entry_id: str) -> None:
        """The entry is removed at the source (Atalho): the next run leaves it out entirely, even if a volume
        is missing (otherwise it would then stay as "not available")."""
        self._dropped.add(entry_id)

    def rescan(self) -> Future:
        """Re-read all sources in the background. If a run is already going, exactly one follows afterwards."""
        with self._lock:
            if self._scan is not None and not self._scan.done():
                self._scan_again = True
                return self._scan
            fut: Future = Future()
            self._scan = fut
        sources = self._sources()
        threading.Thread(target=self._scan_thread, args=(sources, fut), name="couch-libscan",
                         daemon=True).start()
        return fut

    def rescan_now(self) -> None:
        """The same in the calling thread (tests, tools)."""
        started = time.monotonic()
        results, errors = self._run_sources(self._sources())
        self._apply_scan(results, errors, started)

    def _run_sources(self, sources: dict[str, SourceFn]) -> tuple[dict, dict]:
        results: dict[str, list[Entry]] = {}
        errors: dict[str, str] = {}
        for name, fn in sources.items():
            try:
                items = fn()
                results[name] = [e for e in items if sane_entry(e)]
            except SourceSkipped as e:  # cannot read right now: last state stays
                _log.warning("Source %s skipped, its last state stays: %s", name, e)
                errors[name] = str(e) or "skipped"
            except Exception as e:      # a broken source must not drag the others down
                _log.exception("Source %s", name)
                errors[name] = "%s: %s" % (type(e).__name__, e)
        return results, errors

    def _scan_thread(self, sources: dict[str, SourceFn], fut: Future) -> None:
        started = time.monotonic()
        results, errors = self._run_sources(sources)

        def finish() -> None:
            try:
                self._apply_scan(results, errors, started)
                fut.set_result({"entries": len(self._entries), "errors": dict(errors)})
            except BaseException as e:
                fut.set_exception(e)
            again = False
            with self._lock:
                if self._scan_again:
                    self._scan_again = False
                    again = True
            if again:
                self.rescan()
        self._on_main(finish)

    def _apply_scan(self, results: dict[str, list[Entry]], errors: dict[str, str],
                    started: float | None = None) -> None:
        before = {e.id: entry_to_dict(e) for e in self.entries()}
        gone = self.missing_volumes()
        delivered = {e.id for fresh in results.values() for e in fresh}
        for name, fresh in results.items():
            ids = {e.id for e in fresh}
            kept = []
            for old in self._scanned.get(name, []):
                if old.id in ids:
                    continue
                if old.id in delivered:
                    continue            # now comes from another source
                if old.id in self._dropped:
                    continue            # removed by the user (Atalho): do not leave it as "not available" either
                # No longer reported, but the volume is missing: leave it, do not delete.
                # If a registered volume is missing, this applies to everything that disappears:
                # some sources (emulators) then deliver nothing at all, and not every
                # entry reveals where it lies.
                if gone or self._missing(old):
                    old = copy.deepcopy(old)
                    old.available = False
                    kept.append(old)
            self._scanned[name] = fresh + kept
        # Images that were added during this run still apply; older ones the run
        # has already seen itself
        for entry_id, (stamp, art) in list(self._art_patch.items()):
            if started is None or stamp < started:
                del self._art_patch[entry_id]
                continue
            for name in results:
                for entry in self._scanned.get(name, []):
                    if entry.id == entry_id:
                        entry.art = dict(art)
        for name in list(self._scanned):
            if name not in self._sources():
                del self._scanned[name]         # source no longer exists (e.g. test source)
        self._dropped -= {i for i in self._dropped if i not in delivered}
        self.errors = errors
        self.last_scan = time.time()
        self._save_cache()
        self._rebuild()
        if self._mark_seen(results):
            self._rebuild()
        if before != {e.id: entry_to_dict(e) for e in self.entries()}:
            self._notify()


# ---------------------------------------------------------------- RPC lib.*
_RESOLUTIONS = ("native", "1440p", "1080p")          # like model.OPTION_DEFAULTS and perf.RESOLUTIONS
PAD_LOOKS = (0.5, 0.75, 1.0, 1.5, 2.0)                 # game mode of the pad (E64): look-around speed
_PERF_LEVELS = ("", "off", "fps", "bar", "detailed")


def check_option(key: str, value: Any) -> Any:
    """Check the value of a per-game setting and bring it into its stored form.
    ValueError with a German sentence if it does not fit (the page sends what its
    choice offers; a wrong value would otherwise be saved silently and never take effect)."""
    default = OPTION_DEFAULTS[key]
    if isinstance(default, bool):
        if not isinstance(value, bool):
            raise ValueError("Only on or off is allowed here.")
        return value
    if key == "fps_limit":
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value != int(value) \
                or not 0 <= value <= 1000:
            raise ValueError("The frame rate limit must be a whole number (0 = off).")
        return int(value)
    if key in ("fsr4", "hdr"):
        if value not in ("auto", "off"):
            raise ValueError("Only “Automatic” or “Off” is allowed here.")
        return value
    if key == "runner":
        if value not in ("proton", "wine-run"):
            raise ValueError("Only “Proton” or “wine-run” is possible here.")
        return value
    if key in ("optiscaler", "dxvk"):
        if value not in ("off", "on"):
            raise ValueError("Only “Off” or “On” is allowed here.")
        return value
    if key == "pad":
        if value not in ("auto", "xbox", "direct", "kbm", "mouse"):
            raise ValueError("This controller setting doesn't exist.")
        return value
    if key == "pad_look":
        if isinstance(value, bool) or not isinstance(value, (int, float)) or float(value) not in PAD_LOOKS:
            raise ValueError("This speed doesn't exist.")
        return float(value)
    if key == "pad_spots":
        return pad_spots_value(value)       # {} = reset (game settings › Controller, E99)
    if key == "logo":
        return logo_value(value)            # E127: position and size of the logo in the hub, {} = as delivered
    if key == "saves":
        if not isinstance(value, str) or (value and (not os.path.isabs(value) or len(value) > 4096)):
            raise ValueError("That's not a folder.")
        return value
    if key == "resolution":
        if value not in _RESOLUTIONS:
            raise ValueError("This resolution doesn't exist.")
        return value
    if key == "perf_overlay":
        if value not in _PERF_LEVELS:
            raise ValueError("This performance overlay level doesn't exist.")
        return value
    if key == "env":
        if not isinstance(value, dict) or not all(isinstance(k, str) and isinstance(v, str)
                                                  for k, v in value.items()):
            raise ValueError("Environment variables must be pairs of name and text.")
        return value
    if key == "pad_keys":
        return pad_keys_value(value)        # E109: key bindings per game ({} = default)
    if not isinstance(value, str):
        raise ValueError("Text is expected here.")
    return value


def _favorite_action(entry: Entry, out: dict) -> None:
    """"Add to favorites"/"Remove from favorites" (E99) before "Hide" in the options menu. Here instead of in
    describe.actions: the favorite belongs to the index (meta.favorite, lib.setFavorite)."""
    actions = out.get("actions")
    if not isinstance(actions, list):
        return
    item = {"id": "unfavorite" if entry.favorite else "favorite",
            "label": "Remove from Favorites" if entry.favorite else "Add to Favorites"}
    at = next((n for n, a in enumerate(actions) if isinstance(a, dict) and a.get("id") in ("hide", "unhide")),
              len(actions))
    actions.insert(at, item)


def register_rpc(rpc: Any, library: LibraryIndex, procs: Any = None,
                 validators: dict[str, Callable[[Any], Any]] | None = None) -> None:
    """Registers lib.*. procs (AppManager) delivers what is currently running. validators: additional
    checks per option (fn(value) -> value or ValueError); the wiring hooks in there e.g.
    the allowed frame rates. The dict may be filled later."""
    validators = validators if validators is not None else {}
    library.option_validators = validators

    def running(entry_id: str) -> bool:
        return bool(procs and procs.by_entry(entry_id))

    def need(params: dict) -> Entry:
        from ..rpc import RpcError
        entry = library.get(str(params.get("id", "")))
        if entry is None:
            raise RpcError("This entry no longer exists.", "NotFound")
        return entry

    def lib_list(params: dict) -> Any:
        """{kind?, filter?: all|installed|hidden|recent|favorites, query?,
        sort?: title|recent|playtime|added, limit?}.
        recent: running first, then by last start across all sources, never played
        at the end in name order; without limit the first RECENT_LIMIT (limit 0 = all).
        playtime: most played first; added: most recently installed first, always-present ones
        at the end (E99), both otherwise in name order.
        Apps (kind "app") always stay in the fixed order of their source.
        Cold start: if the very first run of the sources is still going, the answer comes with it
        (at the latest after FIRST_LIST_WAIT_S), so that the page does not first build an empty library
        and keep the focus on the wrong tile."""
        scan = library.first_scan_pending()
        if scan is None:
            return list_now(params)
        answer: Future = Future()
        once = threading.Lock()

        def finish(*_ignored: Any) -> None:
            with once:
                if answer.done():
                    return
                try:
                    answer.set_result(list_now(params))
                except Exception as e:
                    answer.set_exception(e)
        timer = threading.Timer(FIRST_LIST_WAIT_S, finish)
        timer.daemon = True
        timer.start()
        scan.add_done_callback(finish)
        return answer

    def list_now(params: dict) -> dict:
        kind = params.get("kind")
        flt = params.get("filter") or "all"
        query = str(params.get("query") or "").casefold().strip()
        items = library.entries()
        if kind:
            items = [e for e in items if e.kind == kind]
        if flt == "hidden":
            items = [e for e in items if e.hidden]
        else:
            items = [e for e in items if not e.hidden]
        if flt == "installed":
            items = [e for e in items if e.installed and e.available]
        elif flt == "favorites":
            items = [e for e in items if e.favorite]
        if query:
            # After renaming (E90) the search also finds the old name
            items = [e for e in items if query in e.title.casefold() or query in source_title(e).casefold()]
        sort = params.get("sort") or ("recent" if flt == "recent" else "title")
        if kind == "app":
            items.sort(key=lambda e: library.position(e.id))
        elif sort == "recent":
            # Newly installed counts like just played (request 2026-10-21): what was most recently
            # added or played is at the front; never played and always present at the end
            items.sort(key=lambda e: (not running(e.id), -max(_number(e.last_played) or 0, _number(e.added) or 0),
                                      -(_number(e.last_played) or 0)))
        elif sort == "playtime":
            items.sort(key=lambda e: -(_number(e.playtime) or 0))
        elif sort == "added":
            items.sort(key=lambda e: -(_number(e.added) or 0))
        limit = _number(params.get("limit"))
        if limit is None:
            limit = RECENT_LIMIT if flt == "recent" and kind != "app" else 0
        if limit and limit > 0:
            items = items[:int(limit)]
        return {"entries": [e.view(running(e.id)) for e in items]}

    def lib_get(params: dict) -> dict:
        """{id} -> {entry, info: [{label, value}], actions: [{id, label}], notes: [{tag, text}],
        note, globals?, week?}; details in describe.py. IDs of the actions: launch, focus,
        close, settings, exe, art, art-fetch, rename (E90), info, saves (E63, hook in wiring_saves),
        favorite | unfavorite (E99, before hide), hide, unhide, delete. week: for games the seconds
        of the current calendar week from the session history (E99)."""
        entry = need(params)
        is_running = running(entry.id)
        env: dict = {}
        if library.describe_env is not None:
            try:
                env = library.describe_env() or {}
            except Exception:
                _log.exception("describe_env")
        out = {"entry": entry.view(is_running)}
        env = {**env, "gone": library.files_gone(entry)}
        out.update(describe.detail(entry, is_running, env))
        if entry.kind == "game":
            _favorite_action(entry, out)
            out["week"] = library.week_playtime(entry.id)
        # Pointer mode (E97), also via “Automatic”: the game settings then offer
        # “Reset jump spots” (E99)
        try:
            from ..launch.spec import pad_mode
            out["pointer"] = pad_mode(entry) == "cards"
        except Exception:
            _log.exception("pad_mode %s", entry.id)
        for hook in list(library.detail_hooks):
            try:
                hook(entry, out)
            except Exception:
                _log.exception("detail_hook %r", hook)
        return out

    def lib_set_option(params: dict) -> dict:
        from ..rpc import RpcError
        entry = need(params)
        key = str(params.get("key"))
        if key not in OPTION_DEFAULTS:
            raise RpcError("This setting doesn't exist.", "BadOption")
        try:
            value = check_option(key, params.get("value"))
            extra = validators.get(key)
            if extra is not None:
                value = extra(value)
        except ValueError as e:
            raise RpcError(str(e) or "This value doesn't fit.", "BadValue") from None
        try:
            library.set_option(entry.id, key, value)
        except KeyError:
            raise RpcError("This setting doesn't exist.", "BadOption") from None
        return {"entry": library.get(entry.id).view(running(entry.id))}

    def lib_hide(params: dict) -> dict:
        entry = need(params)
        library.set_hidden(entry.id, bool(params.get("hidden", True)))
        return {}

    def lib_rename(params: dict) -> dict:
        """{id, title} -> {entry}. Empty title: back to the source's name (E90)."""
        from ..rpc import RpcError
        entry = need(params)
        title = params.get("title")
        if title is not None and not isinstance(title, str):
            raise RpcError("Text is expected here.", "BadValue")
        library.set_title(entry.id, title or "")
        return {"entry": library.get(entry.id).view(running(entry.id))}

    def lib_set_favorite(params: dict) -> dict:
        """{id, favorite: bool} -> {entry} (E99). Nothing is changed in Steam."""
        from ..rpc import RpcError
        entry = need(params)
        value = params.get("favorite", True)
        if not isinstance(value, bool):
            raise RpcError("Only on or off is allowed here.", "BadValue")
        library.set_favorite(entry.id, value)
        return {"entry": library.get(entry.id).view(running(entry.id))}

    def lib_forget(params: dict) -> dict:
        """{id} -> {ok, message}: "Remove from list" for games whose folder is missing (E91)."""
        entry = need(params)
        if not library.forget(entry.id):
            return {"ok": False, "message": "“%s” is still there. To remove it, use “Uninstall” or “Hide”." % entry.title}
        return {"ok": True, "message": "“%s” was removed from the list." % entry.title}

    def lib_rescan(params: dict) -> Future:
        return library.rescan()

    def lib_remove_shortcut(params: dict) -> Future:
        """{id} -> {ok, message}: removes only the Aurelia shortcut (aurelia shortcut remove); the folder and prefix stay."""
        import subprocess
        import threading
        from . import describe
        entry = need(params)
        result: Future = Future()
        if describe.from_explorer(entry):
            # added in the file explorer: only the entry goes, the file and its folder stay
            library.remove_local(entry.id)
            result.set_result({"ok": True, "message": "“%s” was removed from the library." % entry.title})
            return result
        if not describe.aurelia_shortcut(entry):
            result.set_result({"ok": False, "message": "“%s” is not a game that was added by hand." % entry.title})
            return result

        def work() -> None:
            try:
                from ..launch import aurelia_binary, aurelia_env
                exe = aurelia_binary(None)
                if not exe:
                    raise OSError("aurelia not found")
                done = subprocess.run([exe, "--json", "shortcut", "remove", str(entry.detail.get("appid"))], stdin=subprocess.DEVNULL,
                                      env=aurelia_env(), capture_output=True, text=True, timeout=30)
                if done.returncode != 0:
                    raise ValueError((done.stdout or done.stderr).strip()[:200])
                library.drop_on_next_scan(entry.id)
                library.rescan()
                result.set_result({"ok": True, "message": "“%s” was removed from the library." % entry.title})
            except Exception as e:  # noqa: BLE001
                result.set_result({"ok": False, "message": "That didn't work: %s" % e})

        threading.Thread(target=work, name="couch-remove-shortcut", daemon=True).start()
        return result

    def lib_exe_candidates(params: dict) -> dict:
        # The archive installer supplies the selection later; until then, what the entry brings along
        entry = need(params)
        found = entry.detail.get("exe_candidates")
        return {"candidates": list(found) if isinstance(found, list) else []}

    rpc.register("lib.list", lib_list)
    rpc.register("lib.get", lib_get)
    rpc.register("lib.setOption", lib_set_option)
    rpc.register("lib.hide", lib_hide)
    rpc.register("lib.rename", lib_rename)
    rpc.register("lib.setFavorite", lib_set_favorite)
    rpc.register("lib.forget", lib_forget)
    rpc.register("lib.rescan", lib_rescan)
    rpc.register("lib.removeShortcut", lib_remove_shortcut)
    rpc.register("lib.exeCandidates", lib_exe_candidates)
    library.on_change(lambda: rpc.emit("lib.changed", {}))
