"""Library sources: context, shared helpers, registry and collective run.

Each source is a function ``load(ctx) -> list[Entry]``. It only reads, blocks (disk,
for the apps, if need be a ``flatpak info``) and therefore belongs in a thread. Problems end up
as German sentences in ``ctx.warnings``; a source never raises.

    from couch.library import sources
    ctx = sources.SourceContext(data_dir=paths.data_dir, cache_dir=paths.cache_dir,
                                run_read=system.run_read)
    entries, warnings, timings = sources.load_all(ctx)          # blocking, everything at once
    for name, fn in sources.bound_sources(ctx).items():         # or per source: fn() -> list[Entry]
        register_source(name, fn)
    for name, fn in sources.bound_derived(ctx).items():         # afterwards: sources that build on
        register_source(name, fn)                               # the others (shortcuts)

Since E134 the source "lutris" only reads the games imported once (library/imported.py); Lutris itself
is read solely by library/lutris_import.py, once per machine.

Derived sources (``derived_sources``): "shortcuts" turns Steam shortcuts that belong to
no other entry into own entries ``steam:shortcut:<appid>`` (blueprint E25). It
runs after the others and sees their result of the current run (``ctx.last``).

Command for looking things up (only reads, does not even write a cache):

    PYTHONPATH=app python3 -m couch.library.sources --table

Protection for tests: Without an explicit ``home`` the context reads the real library only if
neither COUCH_FIXTURES nor COUCH_TEST_ROOT is set. Otherwise everything points into a dummy tree
(layout see ``SourceContext``); this way no test run accidentally sees the user's real games.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
import unicodedata
from typing import Callable

from .model import Entry

# E105: "roms" (ROM folders without SRM) right after "emulators": with a duplicate ID the earlier source wins
# E140: "flatpaks" (detected Flatpak apps) after the fixed "apps": in the order they come after them
SOURCE_NAMES = ("steam", "lutris", "emulators", "roms", "apps", "flatpaks", "local")
DERIVED_NAMES = ("shortcuts",)
# E104: Lutris folder as Flatpak under the personal folder (read only, only for the import E134)
FLATPAK_LUTRIS = ".var/app/net.lutris.Lutris"


# ---------------------------------------------------------------- Helpers for all sources

_MARKS = re.compile(r"[™®©℠]")


def clean_text(value, fallback: str = "") -> str:
    """Title for the UI: one line, no control characters, no broken Unicode pairs.

    File names with broken encoding come from os.listdir as replacement characters (surrogateescape);
    those would later make json.dumps fail for the page.
    """
    if not isinstance(value, str):
        value = "" if value is None else str(value)
    value = value.encode("utf-8", "replace").decode("utf-8", "replace")
    value = "".join(" " if unicodedata.category(ch)[0] == "C" else ch for ch in value)
    value = re.sub(r"\s+", " ", value).strip()
    return value or fallback


def sort_title(title: str) -> str:
    """Sort key: without trademark characters, without leading "The", without accents, lowercase."""
    t = unicodedata.normalize("NFKD", _MARKS.sub("", title))     # beforehand: NFKD would otherwise turn ™ into "TM"
    t = "".join(ch for ch in t if not unicodedata.combining(ch)).casefold()
    t = re.sub(r"^(the|a|an)\s+", "", t.strip())
    return re.sub(r"\s+", " ", t).strip()


def title_key(title: str) -> str:
    """Comparison key for titles: only letters and digits ("Rocksmith® 2014" = "rocksmith2014")."""
    t = unicodedata.normalize("NFKD", _MARKS.sub("", title))
    t = "".join(ch for ch in t if not unicodedata.combining(ch))
    return re.sub(r"[^a-z0-9]+", "", t.casefold())


def err_text(exc: BaseException) -> str:
    """Short description of an error for warnings, deliberately WITHOUT file content.

    The parsers (vdf, yaml, json) quote the broken line in their messages; in config.vdf and
    localconfig.vdf that can be credentials. Therefore only the kind and line number.
    """
    name = type(exc).__name__
    if isinstance(exc, OSError):
        return "%s: %s" % (name, exc.strerror or "Read error")
    line = getattr(exc, "lineno", None)
    mark = getattr(exc, "problem_mark", None)          # yaml
    if line is None and mark is not None:
        line = getattr(mark, "line", -1) + 1
    return "%s, line %s" % (name, line) if isinstance(line, int) and line > 0 else name


def same_path(a: str, b: str) -> bool:
    """Path comparison via realpath (/home is a link to /var/home here)."""
    return bool(a) and bool(b) and os.path.realpath(a) == os.path.realpath(b)


def expand_home(path: str, home: str) -> str:
    if path == "~":
        return home
    return os.path.join(home, path[2:]) if path.startswith("~/") else path


def to_float(value, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def to_int(value, default: int = 0) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError, OverflowError):
        return default


def read_json(path: str):
    """Read a JSON file; raises OSError/ValueError (the caller turns it into a warning)."""
    with open(path, encoding="utf-8", errors="replace") as fh:
        return json.load(fh)


def write_json_atomic(path: str, data) -> bool:
    """Only for the own caches under cache_dir. Fails silently (False)."""
    tmp = "%s.%d.tmp" % (path, os.getpid())
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, separators=(",", ":"))
        os.replace(tmp, path)
        return True
    except (OSError, TypeError, ValueError):
        try:
            os.unlink(tmp)
        except OSError:
            pass
        return False


def default_run_read(argv, timeout: float = 10):
    """Default for run_read in a standalone run: (returncode, stdout, stderr). Blocking."""
    try:
        p = subprocess.run(list(argv), capture_output=True, text=True, errors="replace",
                           timeout=timeout, stdin=subprocess.DEVNULL)
        return p.returncode, p.stdout, p.stderr
    except FileNotFoundError as e:
        return 127, "", str(e)
    except subprocess.TimeoutExpired:
        return 124, "", "Timed out"
    except OSError as e:
        return 126, "", str(e)


def no_run_read(argv, timeout: float = 10):
    """run_read for dummy contexts: runs nothing and reports "not found"."""
    return 127, "", "no run_read in the mock context"


# ---------------------------------------------------------------- Context

def fixtures_root() -> str | None:
    """Dummy tree for tests: COUCH_FIXTURES, otherwise <COUCH_TEST_ROOT>/fixtures, otherwise none."""
    fx = os.environ.get("COUCH_FIXTURES")
    if fx:
        return fx
    root = os.environ.get("COUCH_TEST_ROOT")
    return os.path.join(root, "fixtures") if root else None


class SourceContext:
    """Where the sources read from. All values are plain paths; None means default.

    Defaults for the real machine (neither COUCH_FIXTURES nor COUCH_TEST_ROOT set):
        home           ~
        steam_root     ~/.steam/root (resolved), otherwise ~/.local/share/Steam
        lutris_db      ~/.local/share/lutris/pga.db; if missing, the one from Lutris as Flatpak
                       (~/.var/app/net.lutris.Lutris/data/lutris/pga.db, read only, E104). Only the
                       one-time import reads it (E134, library/lutris_import.py)
        lutris_config  ~/.config/lutris (for the Flatpak ~/.var/app/net.lutris.Lutris/config/lutris)
        srm_dir        ~/.config/steam-rom-manager/userData
        games_disk     paths.games_disk() (E104: library.games_disk, by default /run/media/<user>/Spiele,
                       otherwise ~/Games)
        data_dir       ~/.local/share/couch        (read only: library.json; the import E134 creates
                       lutris-import/ there once with Lutris' images, only with keep_imported)
        state_dir      ~/.local/state/couch        (lutris-import.json: import done, E134)
        cache_dir      None = no cache, nothing is written at all
        run_read       subprocess (default_run_read); in dummy contexts no_run_read
        flatpak_dirs   /var/lib/flatpak, ~/.local/share/flatpak

    With an explicit ``home`` (tests) everything is derived from this folder and nothing
    outside it is read: games_disk = None, flatpak_dirs = [<home>/.local/share/flatpak].

    keep_imported (E134): fn(source, entries, done, shown=None) for the index, which writes the snapshot of the
    import into library.json; done(written) follows afterwards, shown are the IDs that the
    library displays of it (for the notification; the wiring sets the function). Without it Lutris is only read, nothing is copied and nothing is
    recorded as done (command line, launch plan, checks).

    Without ``home``, but with COUCH_FIXTURES=<folder> (or <COUCH_TEST_ROOT>/fixtures):
        <folder>/home/…          as above under ~
        <folder>/games           games_disk
        <folder>/flatpak         flatpak_dirs
    data_dir is then <COUCH_TEST_ROOT>/data, state_dir <COUCH_TEST_ROOT>/state. (The test source "fixture" of the core with
    <folder>/library.json is independent of this.)

    The context may live across several runs (the FSR cache then stays in memory).
    """

    def __init__(self, home=None, steam_root=None, lutris_db=None, lutris_config=None,
                 srm_dir=None, games_disk=None, data_dir=None, cache_dir=None, run_read=None, *,
                 flatpak_dirs=None, app_dir=None, fsr_depth=None, mountinfo=None, state_dir=None,
                 keep_imported=None):
        real_home = os.path.expanduser("~")
        fx = fixtures_root() if home is None else None
        test_root = os.environ.get("COUCH_TEST_ROOT")
        if home is None:
            home = os.path.join(fx, "home") if fx else real_home
        is_real = fx is None and os.path.realpath(home) == os.path.realpath(real_home)
        self.home = home
        self.is_real = is_real

        if steam_root is None:
            link = os.path.join(home, ".steam", "root")
            steam_root = os.path.realpath(link) if os.path.isdir(os.path.join(link, "steamapps")) \
                else os.path.join(home, ".local/share/Steam")
        self.steam_root = steam_root
        # E104: read Lutris as Flatpak only if there is no native one. Launching goes directly through umu (E10);
        # Lutris is read only once more for the import (E134)
        self.lutris_flatpak = False
        if not lutris_db:
            lutris_db = os.path.join(home, ".local/share/lutris/pga.db")
            flat = os.path.join(home, FLATPAK_LUTRIS)
            if not os.path.isfile(lutris_db) and os.path.isfile(os.path.join(flat, "data/lutris/pga.db")):
                lutris_db = os.path.join(flat, "data/lutris/pga.db")
                self.lutris_flatpak = True
                if not lutris_config:
                    conf = os.path.join(flat, "config/lutris")
                    lutris_config = conf if os.path.isdir(conf) else os.path.join(flat, "data/lutris")
        self.lutris_db = lutris_db
        self.lutris_config = lutris_config or os.path.join(home, ".config/lutris")
        self.srm_dir = srm_dir or os.path.join(home, ".config/steam-rom-manager/userData")
        if games_disk is None:
            if fx:
                games_disk = os.path.join(fx, "games")
            elif is_real:
                from .. import paths            # E104: no fixed place anymore (library.games_disk, existing)
                games_disk = paths.games_disk()
        self.games_disk = games_disk
        if data_dir is None:
            if test_root:
                data_dir = os.path.join(test_root, "data")
            elif is_real:
                data_dir = os.path.join(os.environ.get("XDG_DATA_HOME")
                                        or os.path.join(real_home, ".local/share"), "couch")
            else:
                data_dir = os.path.join(home, ".local/share/couch")
        self.data_dir = data_dir
        if state_dir is None:
            if test_root:
                state_dir = os.path.join(test_root, "state")
            elif is_real:
                state_dir = os.path.join(os.environ.get("XDG_STATE_HOME")
                                         or os.path.join(real_home, ".local/state"), "couch")
            else:
                state_dir = os.path.join(home, ".local/state/couch")
        self.state_dir = state_dir
        self.keep_imported: Callable | None = keep_imported      # E134, see above
        self._pending_import = None                  # import read, the index is still writing (imported.py)
        self.cache_dir = cache_dir
        # Dummy context without its own run_read: ask nothing of the real machine (flatpak info)
        self.run_read: Callable = run_read or (default_run_read if is_real else no_run_read)
        if flatpak_dirs is None:
            if fx:
                flatpak_dirs = [os.path.join(fx, "flatpak")]
            else:
                flatpak_dirs = [os.path.join(home, ".local/share/flatpak")]
                if is_real:
                    flatpak_dirs.insert(0, "/var/lib/flatpak")
        self.flatpak_dirs = list(flatpak_dirs)
        # app/ of the running release (for app/bin/couch-desktop): …/app/couch/library/sources.py
        self.app_dir = app_dir or os.path.dirname(os.path.dirname(
            os.path.dirname(os.path.realpath(__file__))))
        self.fsr_depth = fsr_depth
        self.mountinfo = mountinfo
        self.warnings: list[str] = []
        self.last: dict[str, list[Entry]] = {}       # source -> entries of its last run
        self.failed: set[str] = set()                # sources that most recently could not read
        self._fsr = None

    def fail(self, source: str) -> None:
        """The source just could not read (locked database, crash): its result
        is not "there is nothing anymore". The index then leaves its last state in place."""
        self.failed.add(source)

    def warn(self, text: str) -> None:
        """Remember a warning. Each begins with the name of its source ("steam: …")."""
        if text not in self.warnings:
            self.warnings.append(text)

    def drop_warnings(self, source: str) -> None:
        """Discard the warnings of a source (before its next run)."""
        self.warnings = [w for w in self.warnings if not w.startswith(source + ": ")]

    @property
    def fsr(self):
        """Shared FSR scanner of all sources (one cache, loaded once)."""
        if self._fsr is None:
            from . import fsr as fsr_mod
            kwargs = {}
            if self.fsr_depth is not None:
                kwargs["max_depth"] = self.fsr_depth
            if self.mountinfo is not None:
                kwargs["mountinfo"] = self.mountinfo
            cache = os.path.join(self.cache_dir, "fsr.json") if self.cache_dir else None
            self._fsr = fsr_mod.FsrScanner(cache_path=cache, home=self.home, **kwargs)
        return self._fsr

    def cache_file(self, name: str) -> str | None:
        return os.path.join(self.cache_dir, name) if self.cache_dir else None

    def games_disk_present(self) -> bool:
        return bool(self.games_disk) and os.path.isdir(self.games_disk)


# ---------------------------------------------------------------- Registry and collective run

def all_sources() -> dict[str, Callable[[SourceContext], list[Entry]]]:
    """Name -> load function load(ctx), in the order of reading. Each blocks and
    writes nothing (exception: the caches fsr.json and emu_titles.json under cache_dir)."""
    from . import apps, aurelia, emulators, flatpaks, imported, local, roms, steam    # here, so that no import cycle arises
    return {
        "steam": aurelia.load,              # the games that Aurelia shows; without it, steam.load (disk reader)
        "lutris": imported.load,            # E134: the games imported once, no longer reads Lutris
        "emulators": emulators.load,
        "roms": roms.load,                  # E105
        "apps": apps.load,
        "flatpaks": flatpaks.load,          # E140
        "local": local.load,
    }


def _load_shortcuts(ctx: SourceContext) -> list[Entry]:
    """Derived source "shortcuts": needs the entries of all other sources. What has not yet run in this
    context runs here afterwards (standalone call)."""
    from . import aurelia, steam
    if aurelia.backend_wanted(ctx):
        return []       # with Aurelia, "Steam" is only the games it lists; the shortcuts.vdf shortcuts (Unifideck etc.) are left out
    others: list[Entry] = []
    for name in all_sources():
        if name not in ctx.last:
            run_source(ctx, name)
        others += ctx.last.get(name, [])
    return steam.load_shortcuts(ctx, others)


def derived_sources() -> dict[str, Callable[[SourceContext], list[Entry]]]:
    """Sources that build on the results of the others. They run after all_sources()."""
    return {"shortcuts": _load_shortcuts}


# Sources whose games were previously launched via Steam shortcuts
_SHORTCUT_TIMES = ("lutris", "emulators", "local")


def _drop_needs_steam(ctx: SourceContext, entries: list[Entry]) -> list[Entry]:
    """E25: An imported Lutris entry that needs the running Steam client (mark needs-steam)
    is dropped if the same game exists as a Steam game or as a shortcut that couch shows
    (it then starts by hand-over, and Steam is running). The Steam game is recognized by the
    app number from the launch script (detail.steam_appid) or by the same title, the shortcut
    by the same program or the same title. Never by similar names."""
    if not any("needs-steam" in e.tags for e in entries):
        return entries
    from . import steam
    games = [e for e in ctx.last.get("steam", []) if e.source == "steam"]
    appids = {to_int(e.detail.get("appid")) for e in games if e.detail.get("appid")}
    titles = {title_key(e.title) for e in games}
    shown: list = []                                # (the Steam client's shortcuts are no longer read)
    out = []
    for entry in entries:
        if "needs-steam" in entry.tags:
            key = title_key(entry.title)
            exe = entry.detail.get("exe") or ""
            appid = to_int(entry.detail.get("steam_appid"))
            if (appid and appid in appids) or key in titles or any(
                    title_key(s["name"]) == key or (os.path.isabs(exe) and os.path.isabs(s["exe"])
                                                     and same_path(exe, s["exe"])) for s in shown):
                continue
        out.append(entry)
    return out


def run_source(ctx: SourceContext, name: str, fn=None) -> list[Entry]:
    """Run a source completely. Blocking; never raises.

    Discards the old warnings of this source, catches a crash (empty list, warning and
    ctx.failed), adds "last played" from Steam's shortcuts for Lutris, emulator and archive games
    (steam.apply_shortcut_last_played) and the steam_favorite mark if the
    shortcut is in Steam's "Favorites" (E99), drops Lutris entries with needs-steam
    that exist as a Steam game (E25), remembers the result in ctx.last and saves the
    FSR cache.
    """
    fn = fn or {**all_sources(), **derived_sources()}[name]
    ctx.drop_warnings(name)
    ctx.failed.discard(name)
    try:
        entries = [e for e in (fn(ctx) or []) if isinstance(e, Entry)]
    except Exception as e:                          # never crash: skip the source, carry on
        ctx.warn("%s: source cancelled (%s)" % (name, err_text(e)))
        ctx.fail(name)
        entries = []
    # (no "last played" or favorites from the Steam client's shortcuts.vdf and localconfig.vdf: only Aurelia and Vorbis's own history count)
    if name == "lutris" and entries:
        try:
            entries = _drop_needs_steam(ctx, entries)
        except Exception as e:
            ctx.warn("lutris: matching with Steam not possible (%s)" % err_text(e))
    ctx.last[name] = entries
    try:
        ctx.fsr.save()
    except Exception as e:
        ctx.warn("%s: FSR cache not written (%s)" % (name, err_text(e)))
    return entries


def bound_sources(ctx: SourceContext) -> dict[str, Callable[[], list[Entry]]]:
    """Name -> fn() without parameters, ready for a registry like register_source(name, fn).

    Each fn is run_source(ctx, name): blocking, never raises; the warnings of the last run
    are afterwards in ctx.warnings (replaced per source, not accumulated).
    """
    return _bound(ctx, all_sources())


def bound_derived(ctx: SourceContext) -> dict[str, Callable[[], list[Entry]]]:
    """Like bound_sources for the derived sources ("shortcuts"); register AFTER the others,
    so that in the same run they see their fresh result."""
    return _bound(ctx, derived_sources())


def _bound(ctx: SourceContext, names) -> dict[str, Callable[[], list[Entry]]]:
    def bind(name: str):
        return lambda: run_source(ctx, name)
    return {name: bind(name) for name in names}


def load_all(ctx: SourceContext | None = None, only=None, derived: bool = False):
    """Read all sources. Blocking (on the development machine without a cache roughly 0.7 to
    1.5 s, with a cache roughly 0.1 s). Returns: (entries, warnings, timings).

    timings: {"steam": s, "lutris": s, "emulators": s, "roms": s, "apps": s, "flatpaks": s, "local": s, "total": s}.
    A crashed source yields nothing and a warning; the others carry on. Duplicate
    IDs across sources: the first entry stays.
    derived=True adds the derived sources (shortcuts per E25; timings then also gets
    "shortcuts").
    """
    ctx = ctx or SourceContext()
    ctx.warnings = []
    entries: list[Entry] = []
    timings: dict[str, float] = {}
    seen: dict[str, str] = {}
    t_all = time.monotonic()
    names = dict(all_sources())
    if derived:
        names.update(derived_sources())
    for name, fn in names.items():
        if only and name not in only:
            continue
        t0 = time.monotonic()
        got = run_source(ctx, name, fn)
        timings[name] = round(time.monotonic() - t0, 4)
        for entry in got:
            if entry.id in seen:
                ctx.warn("%s: duplicate ID %s (already from %s), skipped" % (name, entry.id, seen[entry.id]))
                continue
            seen[entry.id] = name
            entries.append(entry)
    timings["total"] = round(time.monotonic() - t_all, 4)
    return entries, list(ctx.warnings), timings


def find_duplicates(entries) -> list[list[Entry]]:
    """Groups of entries with the same title key (for display only; nothing is removed)."""
    groups: dict[tuple, list[Entry]] = {}
    for e in entries:
        groups.setdefault((e.kind, title_key(e.title)), []).append(e)
    return [g for g in groups.values() if len(g) > 1]


# ---------------------------------------------------------------- Command

def _detail_column(e: Entry) -> str:
    d = e.detail
    if e.source == "steam":
        if d.get("shortcut"):
            return "Shortcut | %s | %s" % (d.get("compat_tool") or "-", d.get("exe", ""))
        return "%s | %s" % (d.get("compat_tool") or "Steam default", d.get("library", ""))
    if e.source == "proton":
        return "%s | Prefix %s%s | %s" % (d.get("wine_version", ""), d.get("prefix_state", ""),
                                         " (geteilt)" if d.get("shared_prefix") else "", d.get("exe", ""))
    if e.source in ("switch", "wiiu"):
        return "%s | %s" % (d.get("emulator", ""), d.get("rom", ""))
    if e.source in ("app", "flatpak"):
        return d.get("flatpak") or d.get("path") or d.get("hint") or ""
    return d.get("exe_path") or d.get("exe") or ""


def print_table(entries, warnings, timings, out=None) -> None:
    out = out or sys.stdout
    rows = [("ID", "Source", "Badge", "Title", "da", "inst", "Tags", "zuletzt", "Hrs", "Detail")]
    for e in entries:
        last = time.strftime("%Y-%m-%d", time.localtime(e.last_played)) if e.last_played else "-"
        rows.append((e.id, e.source, e.badge or "-", e.title, "yes" if e.available else "NO",
                     "ja" if e.installed else "NO", ",".join(e.tags) or "-", last,
                     "%.1f" % (e.playtime / 3600) if e.playtime else "-", _detail_column(e)))
    widths = [min(max(len(r[i]) for r in rows), 46) for i in range(len(rows[0]) - 1)]
    for r in rows:
        cells = [r[i][:widths[i]].ljust(widths[i]) for i in range(len(widths))]
        print("  ".join(cells + [r[-1]]).rstrip(), file=out)
    counts: dict[str, int] = {}
    for e in entries:
        counts[e.source] = counts.get(e.source, 0) + 1
    print("\n%d entries: %s" % (len(entries), ", ".join("%s %d" % kv for kv in sorted(counts.items()))), file=out)
    print("Runtimes (s): " + ", ".join("%s %.3f" % kv for kv in timings.items()), file=out)
    for group in find_duplicates(entries):
        print("Same title: " + " / ".join("%s (%s)" % (e.id, e.title) for e in group), file=out)
    for w in warnings:
        print("Warning: " + w, file=out)


def main(argv=None) -> int:
    import argparse
    from dataclasses import asdict
    ap = argparse.ArgumentParser(prog="python3 -m couch.library.sources",
                                 description="Scan and print the library (read-only).")
    ap.add_argument("--table", action="store_true", help="Table (default)")
    ap.add_argument("--json", action="store_true", help="full entries as JSON")
    ap.add_argument("--source", action="append", choices=SOURCE_NAMES + DERIVED_NAMES,
                    help="only this source(s)")
    ap.add_argument("--cache-dir", help="Folder for fsr.json/emu_titles.json (default: none, nothing is written)")
    ap.add_argument("--repeat", type=int, default=1, help="read several times (run time with warm cache)")
    args = ap.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):        # do not let file names with broken encoding cause a crash
        try:
            stream.reconfigure(errors="backslashreplace")
        except (AttributeError, ValueError):
            pass
    ctx = SourceContext(cache_dir=args.cache_dir)
    entries, warnings, timings = [], [], {}
    for _ in range(max(1, args.repeat)):
        entries, warnings, timings = load_all(ctx, only=args.source, derived=True)
    if args.json:
        json.dump({"entries": [asdict(e) for e in entries], "warnings": warnings, "timings": timings},
                  sys.stdout, ensure_ascii=True, indent=1)
        print()
    else:
        print_table(entries, warnings, timings)
    return 0


if __name__ == "__main__":
    # Run via the package name; otherwise this module would exist twice (__main__ and couch.library.sources).
    from couch.library.sources import main as _main
    sys.exit(_main())
