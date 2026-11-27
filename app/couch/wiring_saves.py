"""Save games in the core (blueprint E63): RPC saves.*, a hook for lib.get and the automatic backup after
playing (E99).

Searching, backing up and restoring is done by saves.py, always in the worker thread (wiring._bg). The
hook for lib.get runs in the main loop and does not touch the disk: it enters the menu item
“Saves” (saves) and the full path from the last search (cache per entry) and
otherwise triggers a search. The page fetches everything else with saves.info.

Where to search depends on how the entry starts: the prefix the game actually runs with (the one from
prefix.decide; the "as in Lutris" start path E55 no longer exists since E134), for Steam compatdata/<AppID>/pfx and
userdata/<account>/<AppID>, for Linux games the home folder. Switch and Wii U (E99): Eden's resp.
Cemu's save folder for the entry's TitleID (detail.title_id) or for the learned one (after a
session from Eden's resp. Cemu's folders, remembered in <state>/saves-learned.json). Restoring into
emulator folders is blocked until the user enables it (EMU_RESTORE, SAFETY 13).

Automatic backup (E99): when a game ends (event "exited" of the AppManager, after at least AUTO_MIN_S
played, setting saves.auto), a dedicated thread with nice 19 and disk priority
"idle" backs up the folder as "auto-<date>" if something changed since the last backup.
While a game is in the foreground it pauses between two files; if the same game starts again, it
aborts and backs up after that session (no mixture of old and new state). The
last saves.keep automatic backups per entry are kept, older ones go to the trash. A
notification appears only if it fails. The worker thread learns the TitleID right at the
end of the session, not only behind waiting backups.
"""
from __future__ import annotations

import collections
import json
import os
import shutil
import subprocess
import threading
import time
from typing import Any

from . import files, jsontext, log, paths, saves, system
from .library.model import source_title
from .settings.games import KEEP_CHOICES, SAVES_DEFAULTS   # one table for choice and default (E22)

_log = log.get("wiring.saves")

FRESH_S = 120.0          # how long a search counts for lib.get
LABEL = "Saves"
STEAM_USERDATA_BONUS = 5
EMU_BONUS = 8            # folder for the TitleID: counts even without a title word in the path (MIN_SCORE 6)
EMU_SOURCES = ("switch", "wiiu")
GAME_KINDS = ("game", "emulator")          # LaunchSpec.kind values that count as a game (as in shell.py)
AUTO_MIN_S = 120.0       # played shorter: no automatic backup
AUTO_MAX_BYTES = 1 << 30                   # larger states only by hand (space, disk time)
AUTO_RESERVE_BYTES = 1 << 30               # this much stays free on the backup drive
SHUTDOWN_WAIT_S = 2.0    # how long the home's shutdown waits for a running backup
# Restoring into Eden's/Cemu's save folder writes into emulator files (SAFETY 13: read only).
# Set to True here only after explicit approval.
EMU_RESTORE = False
LEARNED_FILE = "saves-learned.json"
TEXT_GONE = "This entry doesn't exist."
TEXT_BUSY = "A backup or restore is already in progress."
TEXT_RUNNING = "Close the game first to restore the save."
TEXT_NONE = "No save folder known. Choose it in the File Explorer."
TEXT_FAILED = saves.TEXT_FAILED
TEXT_EMU_RESTORE = ("The Vorbis OS can't restore emulator saves on its own yet. The backup is in the backup "
                    "folder; you can open it in the File Explorer.")
TEXT_EMU_OTHER = ("The Vorbis OS won't restore anything into this folder: it contains an emulator's files. Choose "
                  "the game's own save folder.")
TEXT_NO_ROOM = ("There's not enough free space on the backup drive. Older backups in the Trash take up space too.")
TEXT_EMU_LEARN = "Play it once, then the Vorbis OS detects the folder on its own."
TEXT_AUTO_FAILED = "Save not backed up"


class _Stopped(Exception):
    """The home is ending: the running automatic backup aborts (saves removes the half-written ZIP)."""


class _Restarted(Exception):
    """The same game runs again: the backup aborts instead of mixing old and new files;
    it catches up after that session (E99)."""


class _Part:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.found: dict[str, dict] = {}     # Eintrag -> {"at", "folder", "chosen", "prefix", "candidates"}
        self.pending: set[str] = set()       # search running
        self.busy: set[str] = set()          # backup or restore running
        self.learned: dict | None = None     # Eintrag -> {"title_id", "at"} (saves-learned.json)
        self.too_big: set[str] = set()       # already reported: too big for the automatic backup
        self.auto: _Auto | None = None


def supported(entry: Any) -> bool:
    return getattr(entry, "kind", "") == "game"


def _first_dir(paths_: list) -> str:
    named = [p for p in paths_ if isinstance(p, str) and p]
    return next((p for p in named if os.path.isdir(p)), named[0] if named else "")


def _home(wiring: Any) -> str:
    return getattr(getattr(wiring, "sources", None), "home", None) or paths.home()


def _cfg(wiring: Any, key: str, default: Any) -> Any:
    config = getattr(wiring.app, "config", None)
    return config.get(key, default) if config is not None else default


def _keep(wiring: Any) -> int:
    keep = _cfg(wiring, "saves.keep", SAVES_DEFAULTS["saves.keep"])
    return keep if keep in KEEP_CHOICES else SAVES_DEFAULTS["saves.keep"]


# ---------------------------------------------------------------- gelernte TitleIDs (E99)
def learned_path() -> str:
    return os.path.join(paths.state_dir(), LEARNED_FILE)


def _learned(wiring: Any) -> dict:
    """Learned TitleIDs (call under p.lock)."""
    p = part(wiring)
    if p.learned is None:
        p.learned = {}
        try:
            with open(learned_path(), encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict) and isinstance(data.get("entries"), dict):
                p.learned = {str(k): v for k, v in data["entries"].items() if isinstance(v, dict)}
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as e:
            _log.warning("Learned save folders not readable: %s", e)
    return p.learned


def title_id(wiring: Any, entry: Any) -> str:
    """TitleID of an emulator game: from the entry, otherwise the learned one, otherwise ""."""
    tid = str((entry.detail or {}).get("title_id") or "")
    if tid:
        return tid.upper()
    with part(wiring).lock:
        item = _learned(wiring).get(entry.id) or {}
    return str(item.get("title_id") or "").upper()


def learn(wiring: Any, entry: Any, started: float, ended: float) -> str:
    """After a session without a known TitleID: remember the one that changed
    during that time. Reads only the emulators' folders; only our own file is written."""
    if entry.source not in EMU_SOURCES or (entry.detail or {}).get("title_id"):
        return ""
    tid = saves.learn_title(entry.source, _home(wiring), started, ended)
    if not tid:
        _log.info("Saves %s: no unambiguous TitleID after this session", entry.id)
        return ""
    p = part(wiring)
    with p.lock:
        known = _learned(wiring)
        if (known.get(entry.id) or {}).get("title_id") == tid:
            return tid
        known[entry.id] = {"title_id": tid, "at": int(time.time())}
        text = jsontext.dumps({"version": 1, "entries": known}, indent=1, sort_keys=True) + "\n"
        p.found.pop(entry.id, None)
    try:
        system.write_atomic(learned_path(), text)
    except OSError as e:
        _log.warning("Learned TitleID not saved: %s", e)
    _log.info("Saves %s: TitleID %s learned", entry.id, tid)
    return tid


def emu_refuse(wiring: Any):
    """refuse() for saves.restore (SAFETY 13). Blocked is every target inside a data location of Eden
    or Cemu (NAND, mlc01, app folder; including those that do not exist right now) and every one that contains
    such a location: a folder chosen by hand above them (nand/user, mlc01, ~/.local/share) would
    otherwise move the saves of all games together with the emulator to the trash on restore. With EMU_RESTORE
    it is allowed only into exactly the save folder of one game."""
    def refuse(folder: str) -> str:
        home = _home(wiring)
        roots = saves.emulator_data_roots(home)
        holds = any(paths.is_under(r, [folder]) for r in roots)
        inside = paths.is_under(folder, roots)
        if not holds and not inside:
            return ""
        if not EMU_RESTORE:
            return TEXT_EMU_RESTORE
        return "" if not holds and saves.emulator_title_dir(folder, home) else TEXT_EMU_OTHER
    return refuse


def places(entry: Any, wiring: Any) -> dict:
    """Where to search (worker thread, a few stat calls): {"prefix", "home", "game_dir", "extra"}."""
    from .launch import builders
    from .library import describe
    d = entry.detail
    src = getattr(wiring, "sources", None)
    home = _home(wiring)
    out: dict = {"prefix": "", "home": "", "game_dir": describe.location(entry), "extra": []}
    if describe.windows_game(entry):
        if entry.source == "steam":
            if describe.aurelia_shortcut(entry):
                out["prefix"] = _first_dir([d.get("prefix")])      # prefixo do atalho (aurelia shortcut list: compat_data/pfx)
            elif not describe.is_shortcut(entry) and d.get("library") and d.get("appid"):
                out["prefix"] = os.path.join(str(d["library"]), "steamapps", "compatdata", str(d["appid"]), "pfx")
        else:
            info = None
            if getattr(wiring, "launch", None) is not None:
                try:
                    info = builders.prefix_info(entry, wiring.launch)
                except Exception:
                    _log.exception("Prefix of %s", entry.id)
            saved = d.get("saves") if isinstance(d.get("saves"), dict) else {}
            # If the prefix copy is still pending (E10), the saves are still in the game's previous prefix
            out["prefix"] = _first_dir([(info or {}).get("path"), saved.get("path"), d.get("prefix")])
    elif entry.source in ("steam", "native", "local"):
        out["home"] = home
    elif entry.source in EMU_SOURCES:
        # E99: Eden's resp. Cemu's folder for the TitleID; Eden with several profiles delivers several
        tid = title_id(wiring, entry)
        for folder in saves.emulator_folders(entry.source, home, tid) if tid else []:
            out["extra"].append((folder, EMU_BONUS))
    if entry.source == "steam" and d.get("appid") and not describe.is_shortcut(entry):
        root = getattr(src, "steam_root", None) or os.path.join(home, ".local/share/Steam")
        base = os.path.join(root, "userdata")
        try:
            accounts = [n for n in sorted(os.listdir(base)) if n.isdigit() and n != "0"]
        except OSError:
            accounts = []
        for acct in accounts:
            folder = os.path.join(base, acct, str(d["appid"]))
            remote = os.path.join(folder, "remote")
            out["extra"].append((remote if os.path.isdir(remote) else folder, STEAM_USERDATA_BONUS))
    return out


def scan(wiring: Any, entry: Any) -> dict:
    """Searches again and remembers the result (worker thread)."""
    where = places(entry, wiring)
    found = saves.find(source_title(entry), where["prefix"], where["game_dir"], where["home"], where["extra"])
    chosen = str(entry.option("saves") or "")
    top = saves.best(found, chosen)
    result = {"at": time.monotonic(), "folder": top["path"] if top else "", "current": top,
              "chosen": bool(chosen) and bool(top) and top["path"] == chosen, "prefix": where["prefix"],
              "candidates": found}
    p = part(wiring)
    with p.lock:
        p.found[entry.id] = result
        p.pending.discard(entry.id)
    return result


def part(wiring: Any) -> _Part:
    p = getattr(wiring, "_saves_part", None)
    if p is None:
        p = wiring._saves_part = _Part()
    return p


# ---------------------------------------------------------------- lib.get (Hauptschleife)
def _hook(wiring: Any):
    def hook(entry: Any, out: dict) -> None:
        if not supported(entry):
            return
        acts = out.get("actions")
        if isinstance(acts, list):
            at = next((n for n, a in enumerate(acts) if isinstance(a, dict) and a.get("id") == "info"), len(acts) - 1)
            acts.insert(at + 1, {"id": "saves", "label": LABEL})
        p = part(wiring)
        with p.lock:
            found = p.found.get(entry.id)
            start = (found is None or time.monotonic() - found["at"] > FRESH_S) and entry.id not in p.pending
            if start:
                p.pending.add(entry.id)
        if start:
            wiring._bg(_scan_quiet, wiring, entry)
        rows = out.get("info")
        if not isinstance(rows, list):
            return
        value = ""
        if found and found["folder"]:
            value = found["folder"]
        elif found and found["prefix"]:
            value = "no folder detected (prefix: %s)" % found["prefix"]
        if not value:
            return                       # bleibt, was describe.saves_text sagt
        row = next((r for r in rows if isinstance(r, dict) and r.get("label") == LABEL), None)
        if row is not None:
            row["value"] = value
            return
        # At the end (after "Storage location"): the first three rows appear as cards in the hub
        at = next((n + 1 for n, r in enumerate(rows) if isinstance(r, dict) and r.get("label") == "Location"), len(rows))
        rows.insert(at, {"label": LABEL, "value": value})
    return hook


def _scan_quiet(wiring: Any, entry: Any) -> None:
    try:
        scan(wiring, entry)
    except Exception:
        _log.exception("Searching saves: %s", entry.id)
        with part(wiring).lock:
            part(wiring).pending.discard(entry.id)


# ---------------------------------------------------------------- Automatic backup after playing (E99)
def lower_priority() -> None:
    """Only the own thread: nice 19 and disk priority "idle" (ionice with a
    thread ID affects only that thread). If ionice is missing, the disk priority follows the nice value."""
    tid = threading.get_native_id()
    try:
        os.setpriority(os.PRIO_PROCESS, tid, 19)
    except (OSError, AttributeError):
        pass
    tool = shutil.which("ionice")
    if tool:
        try:
            subprocess.run([tool, "-c", "3", "-p", str(tid)], stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5, check=False)
        except (OSError, subprocess.SubprocessError):
            pass


class _Auto:
    """Own thread for the automatic backup: jobs one after another; it ends when nothing is left.
    free is set while no game is in the foreground; pause() waits for it."""

    def __init__(self, run_job) -> None:
        self._run_job = run_job
        self._cond = threading.Condition()
        self._jobs: collections.deque = collections.deque()
        self._thread: threading.Thread | None = None
        self.free = threading.Event()
        self.free.set()
        self.stopped = False
        self.current = ""                    # title of the backup currently running
        self._starts: dict[str, int] = {}    # entry -> number of starts (event "started")
        self.owed: set[str] = set()          # aborted because the game ran again: catch up

    def started(self, entry_id: str) -> None:
        with self._cond:
            self._starts[entry_id] = self._starts.get(entry_id, 0) + 1

    def generation(self, entry_id: str) -> int:
        with self._cond:
            return self._starts.get(entry_id, 0)

    def submit(self, job: dict) -> None:
        with self._cond:
            if self.stopped:
                return
            self._jobs.append(job)
            if self._thread is None:
                self._thread = threading.Thread(target=self._loop, name="couch-saves-auto", daemon=True)
                self._thread.start()

    def _loop(self) -> None:
        lower_priority()
        while True:
            with self._cond:
                if not self._jobs or self.stopped:
                    self._jobs.clear()
                    self._thread = None
                    self._cond.notify_all()
                    return
                job = self._jobs.popleft()
            try:
                self._run_job(job)
            except _Stopped:
                pass
            except Exception:
                _log.exception("Automatic backup: %s", job.get("id"))

    def pause(self) -> None:
        while not self.free.wait(1.0):
            if self.stopped:
                raise _Stopped()
        if self.stopped:
            raise _Stopped()

    def stop(self, wait: float = 0.0) -> None:
        """End of the home. Waits briefly until the running backup aborts at the next file
        and removes its half-written ZIP; if a single file takes longer, the next
        automatic backup removes the rest (saves.stale_parts)."""
        self.stopped = True
        self.free.set()
        if wait > 0 and self._thread is not threading.current_thread():
            self.wait_idle(wait)

    def wait_idle(self, timeout: float) -> bool:
        """Waits until all jobs are done (end of the home, test runs)."""
        end = time.monotonic() + timeout
        with self._cond:
            while self._thread is not None:
                left = end - time.monotonic()
                if left <= 0:
                    return False
                self._cond.wait(left)
        return True


def _game_in_front(app: Any) -> bool:
    """Main loop. An unknown app ID in the foreground (window that Steam itself started) counts
    as a game while one is running; otherwise the backup would wait forever on a stale ID."""
    front = getattr(getattr(app, "focus", None), "foreground", None)
    if front is None:
        return False
    procs = getattr(app, "procs", None)
    find = getattr(procs, "by_app_id", None)
    running = find(front) if callable(find) else None
    if running is not None:
        return getattr(getattr(running, "spec", None), "kind", "game") in GAME_KINDS
    every = getattr(procs, "running", None)
    apps = every() if callable(every) else []
    return any(getattr(getattr(a, "spec", None), "kind", "game") in GAME_KINDS for a in apps)


def _gb(n: int) -> str:
    return "%.1f GB" % (n / (1024 ** 3))


def _free_bytes(path: str) -> int | None:
    while path and not os.path.isdir(path):
        parent = os.path.dirname(path)
        if parent == path:
            break
        path = parent
    try:
        return shutil.disk_usage(path).free
    except OSError:
        return None


def auto_backup(wiring: Any, entry: Any, pause=None) -> dict | None:
    """One automatic backup (thread of the automation). None = nothing to do (no folder,
    nothing changed, too big). Failures raise ValueError/OSError."""
    title = source_title(entry)
    folder = scan(wiring, entry)["folder"]
    if not folder:
        _log.info("Automatic backup %s: no save folder known", entry.id)
        return None
    have = saves.contents(folder)
    if not have["files"]:
        return None
    # Count only backups of this entry with a readable manifest, and only from their start (E99)
    last = saves.last_backup(title, entry.id)
    if last and have["mtime"] <= last:
        _log.info("Automatic backup %s: nothing changed since %s", entry.id,
                  time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(last)))
        return None
    p = part(wiring)
    if have["size"] > AUTO_MAX_BYTES:
        _log.info("Automatic backup %s: %s is too big", entry.id, _gb(have["size"]))
        with p.lock:
            told = entry.id in p.too_big
            p.too_big.add(entry.id)
        if not told:
            _tell(wiring, "“%s”: at %s, the save is too large for automatic backup. “Back up now” under Saves "
                          "still works." % (entry.title, _gb(have["size"])))
        return None
    # Half-written ZIP files from the last end of the home (or crash): our own files, to the trash
    for stale in saves.stale_parts(title):
        try:
            files.gio_trash(stale)
            _log.info("Half-written backup to the trash: %s", stale)
        except (OSError, ValueError) as e:
            _log.warning("Half-written backup stays: %s (%s)", stale, e)
    free = _free_bytes(saves.backup_root())
    if free is not None and free < have["size"] + AUTO_RESERVE_BYTES:
        raise ValueError(TEXT_NO_ROOM)
    made = saves.make_backup(title, entry.id, folder, auto=True, pause=pause)
    gone = saves.prune_auto(title, _keep(wiring), files.gio_trash, entry.id)
    _log.info("Backed up automatically: %s -> %s (%d files; %d old ones to the trash)",
              folder, made["path"], made["files"], len(gone))
    return made


def _tell(wiring: Any, body: str) -> None:
    app = wiring.app
    notify = getattr(app, "notify", None)
    if notify is None:
        return
    wiring.main.post(lambda: notify.push(TEXT_AUTO_FAILED, body, icon="warn"))


def _run_auto(wiring: Any, job: dict) -> None:
    """A job of the automation: one backup (learning the TitleID already happened at the end)."""
    entry, auto = job["entry"], part(wiring).auto
    p = part(wiring)

    def pause() -> None:
        auto.pause()                         # pauses while a game is in the foreground
        if auto.generation(entry.id) != job["gen"]:
            raise _Restarted()               # the same game has been running again in the meantime

    took = False
    try:
        pause()                              # do not start while a game is in the foreground
        # Only now does it count as running: while waiting nothing is half-written, and "Back up
        # now" and "Restore" stay free until then (E99)
        with p.lock:
            if entry.id in p.busy:
                _log.info("Automatic backup %s: one is already running by hand", entry.id)
                return
            p.busy.add(entry.id)
            took = True
        auto.owed.discard(entry.id)
        auto.current = entry.title
        auto_backup(wiring, entry, pause=pause)
    except _Stopped:
        raise
    except _Restarted:
        auto.owed.add(entry.id)
        _log.info("Automatic backup %s: the game is running again; follows after this session", entry.id)
    except (OSError, ValueError) as e:
        _log.warning("Automatic backup %s: %s", entry.id, e)
        _tell(wiring, "“%s”: %s" % (entry.title, saves.reason(e)))
    except Exception:
        _log.exception("Automatic backup %s", entry.id)
        _tell(wiring, "“%s”: %s" % (entry.title, TEXT_FAILED))
    finally:
        if took:
            auto.current = ""
            with p.lock:
                p.busy.discard(entry.id)
                p.found.pop(entry.id, None)


def _learn_then(wiring: Any, entry: Any, started: float, ended: float, job: dict | None) -> None:
    """Worker thread, right at the end of the session: learn the TitleID, only then queue the backup
    (it needs the learned folder). Not behind waiting backups: later,
    another game might already have changed (E99)."""
    try:
        learn(wiring, entry, started, ended)
    except Exception:
        _log.exception("Learning TitleID: %s", entry.id)
    auto = part(wiring).auto
    if job is not None and auto is not None:
        auto.submit(job)


def _watch(wiring: Any) -> None:
    """Hooks the automation into the events of the AppManagers and the foreground (no intervention in
    the shell). Runs in extend(), i.e. in the main loop."""
    app = wiring.app
    p = part(wiring)
    auto = p.auto = _Auto(lambda job: _run_auto(wiring, job))

    def front_changed() -> None:
        try:
            game = _game_in_front(app)
        except Exception:
            _log.exception("Checking foreground")
            game = False
        if game:
            auto.free.clear()
        else:
            auto.free.set()

    def proc_changed(running: Any, what: str) -> None:
        if what not in ("started", "exited"):
            return
        entry = app.library.get(running.entry_id) if getattr(app, "library", None) is not None else None
        if entry is None or not supported(entry):
            return
        if getattr(getattr(running, "spec", None), "kind", "game") not in GAME_KINDS:
            return
        if what == "started":
            auto.started(entry.id)           # aborts a running backup of this game
            return
        ended = time.time()
        started = float(getattr(running, "started", 0) or 0)
        learn_now = entry.source in EMU_SOURCES and not (entry.detail or {}).get("title_id")
        # A backup aborted because of a restart also catches up after a short session
        long_enough = float(getattr(running, "runtime", 0) or 0) >= AUTO_MIN_S or entry.id in auto.owed
        backup = bool(_cfg(wiring, "saves.auto", SAVES_DEFAULTS["saves.auto"])) and long_enough
        job = {"id": entry.id, "entry": entry, "gen": auto.generation(entry.id)} if backup else None
        if job is not None:
            front_changed()
        if learn_now:
            wiring._bg(_learn_then, wiring, entry, started, ended, job)
        elif job is not None:
            auto.submit(job)

    procs_on = getattr(getattr(app, "procs", None), "on_change", None)
    if callable(procs_on):
        procs_on(proc_changed)
    focus_on = getattr(getattr(app, "focus", None), "on_change", None)
    if callable(focus_on):
        focus_on(front_changed)
    if isinstance(getattr(wiring, "shutdown_hooks", None), list):
        wiring.shutdown_hooks.append(lambda: auto.stop(wait=SHUTDOWN_WAIT_S))
    if isinstance(getattr(wiring, "busy_checks", None), list):
        wiring.busy_checks.append(
            lambda: "The save for “%s” is being backed up." % auto.current if auto.current else None)


# ---------------------------------------------------------------- RPC
def extend(wiring: Any) -> None:
    app = wiring.app
    rpc = app.rpc
    p = part(wiring)

    hooks = getattr(getattr(app, "library", None), "detail_hooks", None)
    if isinstance(hooks, list):
        hooks.append(_hook(wiring))
    _watch(wiring)

    def entry_of(params: dict) -> Any:
        entry_id = str((params or {}).get("id") or "")
        entry = wiring.main.call(app.library.get, entry_id) if entry_id else None
        return entry if entry is not None and supported(entry) else None

    def running(entry_id: str) -> bool:
        return wiring.main.call(lambda: app.procs.by_entry(entry_id) is not None)

    def info(params: dict) -> dict:
        entry = entry_of(params)
        if entry is None:
            return {"ok": False, "message": TEXT_GONE}
        res = scan(wiring, entry)
        note = ""
        if not res["folder"] and entry.source in EMU_SOURCES and not title_id(wiring, entry):
            note = TEXT_EMU_LEARN
        blocked = emu_refuse(wiring)(res["folder"]) if res["folder"] else ""
        return {"ok": True, "title": entry.title, "folder": res["folder"], "current": res["current"],
                "chosen": res["chosen"], "prefix": res["prefix"], "candidates": res["candidates"],
                "backups": saves.list_backups(source_title(entry)), "backupDir": saves.backup_dir(source_title(entry)),
                "running": running(entry.id), "note": note, "restoreBlocked": blocked,
                "auto": bool(_cfg(wiring, "saves.auto", SAVES_DEFAULTS["saves.auto"])), "keep": _keep(wiring)}

    def guarded(entry: Any, fn) -> dict:
        with p.lock:
            if entry.id in p.busy:
                return {"ok": False, "message": TEXT_BUSY}
            p.busy.add(entry.id)
        try:
            return fn()
        except ValueError as e:
            _log.warning("Saves %s: %s", entry.id, e)
            return {"ok": False, "message": str(e)}
        except OSError as e:
            # German to the page (full disk: no English sentence with a technical path, E99)
            _log.warning("Saves %s: %s", entry.id, e)
            return {"ok": False, "message": saves.reason(e)}
        except Exception:
            # never an English sentence to the page (E99): details go to the log
            _log.exception("Saves %s", entry.id)
            return {"ok": False, "message": TEXT_FAILED}
        finally:
            with p.lock:
                p.busy.discard(entry.id)
                p.found.pop(entry.id, None)

    def backup(params: dict) -> dict:
        entry = entry_of(params)
        if entry is None:
            return {"ok": False, "message": TEXT_GONE}

        def run() -> dict:
            folder = scan(wiring, entry)["folder"]
            if not folder:
                return {"ok": False, "message": TEXT_NONE}
            made = saves.make_backup(source_title(entry), entry.id, folder)
            _log.info("Save backed up: %s -> %s (%d files)", folder, made["path"], made["files"])
            return {"ok": True, "backup": made, "message": "Backed up: %d files in “%s”."
                    % (made["files"], os.path.basename(made["path"]))}
        return guarded(entry, run)

    def known_backup(entry: Any, path: str) -> bool:
        return any(b["path"] == path for b in saves.list_backups(source_title(entry)))

    def restore(params: dict) -> dict:
        entry = entry_of(params)
        if entry is None:
            return {"ok": False, "message": TEXT_GONE}
        path = str(params.get("path") or "")
        if running(entry.id):
            return {"ok": False, "message": TEXT_RUNNING}
        if not known_backup(entry, path):
            return {"ok": False, "message": "This backup doesn't exist."}

        def run() -> dict:
            current = scan(wiring, entry)["folder"]
            if current and entry.source in EMU_SOURCES:
                # Eden: in every profile the folder has the same name (TitleID), and the search takes the
                # most recently changed one. A backup from profile A would otherwise silently go to profile B;
                # if the location from back then still exists, it applies (E99, relevant only with EMU_RESTORE)
                then = str(saves.read_manifest(path).get("folder") or "")
                if then and os.path.isdir(then) and \
                        os.path.dirname(os.path.realpath(then)) != os.path.dirname(os.path.realpath(current)):
                    current = ""
            done = saves.restore(path, source_title(entry), entry.id, trash=files.gio_trash,
                                 current=current, refuse=emu_refuse(wiring))
            _log.info("Save restored: %s -> %s (backed up before: %s)", path, done["folder"], done["safety"])
            text = "The save is restored."
            if done["safety"]:
                text += " The previous state is kept as backup “%s”." % os.path.basename(done["safety"])[:-4]
            return {"ok": True, "folder": done["folder"], "message": text}
        return guarded(entry, run)

    def remove(params: dict) -> dict:
        entry = entry_of(params)
        if entry is None:
            return {"ok": False, "message": TEXT_GONE}
        path = str(params.get("path") or "")
        if not known_backup(entry, path):
            return {"ok": False, "message": "This backup doesn't exist."}

        def run() -> dict:
            files.gio_trash(path)
            return {"ok": True, "message": "The backup is in the Trash."}
        return guarded(entry, run)

    def choose(params: dict) -> dict:
        entry = entry_of(params)
        if entry is None:
            return {"ok": False, "message": TEXT_GONE}
        path = str(params.get("path") or "")
        if path:
            path = os.path.normpath(path)
            if not files.allowed(path) or not os.path.isdir(path):
                return {"ok": False, "message": "The Vorbis OS can't use this folder."}
        wiring.main.call(app.library.set_option, entry.id, "saves", path)
        with p.lock:
            p.found.pop(entry.id, None)
        res = scan(wiring, entry_of(params) or entry)
        return {"ok": True, "folder": res["folder"],
                "message": "Saves are now in “%s”." % path if path else "The folder will be found automatically again."}

    # ------------------------------------------------------------ Steam Cloud (Aurelia)
    def cloud_ok(entry: Any) -> bool:
        from .library import describe
        d = entry.detail if isinstance(entry.detail, dict) else {}
        return entry.source == "steam" and bool(d.get("aurelia")) and not describe.is_shortcut(entry) and bool(d.get("appid"))

    def cloud_run(args: list, timeout: float) -> Any:
        import subprocess
        from .launch import aurelia_binary, aurelia_env
        exe = aurelia_binary(None)
        if not exe:
            raise ValueError("Aurelia is not installed.")
        done = subprocess.run([exe, "--json", "cloud"] + [str(a) for a in args], stdin=subprocess.DEVNULL, env=aurelia_env(),
                              capture_output=True, text=True, timeout=timeout)
        try:
            data = json.loads(done.stdout or "null")
        except ValueError:
            data = None
        if done.returncode != 0:
            detail = (data or {}).get("error") if isinstance(data, dict) else ""
            raise ValueError("The Steam Cloud isn't responding: %s" % (str(detail or done.stderr or "").strip()[:160] or "Error"))
        return data

    def cloud(params: dict) -> dict:
        """{id} -> {ok, supported, count, size, newest}: what Steam Cloud has for this game (aurelia cloud list)."""
        entry = entry_of(params)
        if entry is None:
            return {"ok": False, "message": TEXT_GONE}
        if not cloud_ok(entry):
            return {"ok": True, "supported": False}
        try:
            data = cloud_run(["list", entry.detail["appid"]], 60)
        except (ValueError, OSError) as e:
            return {"ok": False, "message": str(e)}
        except Exception:                           # noqa: BLE001 (timeout or similar)
            _log.exception("Steam Cloud: list of %s", entry.id)
            return {"ok": False, "message": "The Steam Cloud isn't responding."}
        files = [f for f in ((data or {}).get("files") or []) if isinstance(f, dict)]
        return {"ok": True, "supported": True, "count": len(files), "size": sum(int(f.get("size") or 0) for f in files),
                "newest": max([int(f.get("timestamp") or 0) for f in files] or [0])}

    def cloud_sync(params: dict) -> dict:
        """{id, direction?: "down" | "up"} -> {ok, message}: syncs the saves with Steam Cloud (aurelia cloud sync).
        If the game is running, the bridge does this itself on exit; a second run would get in its way."""
        entry = entry_of(params)
        if entry is None:
            return {"ok": False, "message": TEXT_GONE}
        if not cloud_ok(entry):
            return {"ok": False, "message": "This game has no Steam Cloud."}
        if running(entry.id):
            return {"ok": False, "message": "The game is running. Aurelia syncs the saves by itself when it closes."}
        direction = str(params.get("direction") or "")
        args = ["sync", entry.detail["appid"]] + (["--down"] if direction == "down" else ["--up"] if direction == "up" else [])

        def run() -> dict:
            try:
                data = cloud_run(args, 180) or {}
            except (ValueError, OSError) as e:
                return {"ok": False, "message": str(e)}
            down, up = len(data.get("downloaded") or []), len(data.get("uploaded") or [])
            clash, failed = len(data.get("conflicts") or []), len(data.get("failed") or [])
            text = "Synced: %d fetched from the cloud, %d uploaded." % (down, up)
            if clash:
                text += " %d conflicts (the local state stays)." % clash
            if failed:
                text += " %d files failed." % failed
            with p.lock:
                p.found.pop(entry.id, None)         # search the folders again: the cloud may have brought new files
            return {"ok": failed == 0, "message": text, "downloaded": down, "uploaded": up, "conflicts": clash, "failed": failed}
        return guarded(entry, run)

    for name, fn in (("saves.info", info), ("saves.backup", backup), ("saves.restore", restore),
                     ("saves.cloud", cloud), ("saves.cloudSync", cloud_sync),
                     ("saves.remove", remove), ("saves.choose", choose)):
        rpc.register(name, lambda params, fn=fn: wiring._bg(fn, params or {}))
