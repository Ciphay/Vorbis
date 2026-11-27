"""Installer(deps): facade of the archive installer for the RPC methods "install.*".

The wiring creates exactly one object and attaches the methods to the RPC bus. No method raises
on expected errors: each returns a dict with "ok" and, on failure, "code" and "message"
(a German sentence for the UI).

deps (SimpleNamespace or similar object):
    config        get(key, default) – install.games_root, install.reserve_gib, install.trash_days are read
    paths         state_dir (value or function); the other locations are not needed by the installer
    emit          emit(event, payload) – "install.progress", "install.done", "install.purgeProgress", "install.purgeDone"
    add_local     add_local(entry_dict) – take over a new or changed entry (same id replaces)
    remove_local  remove_local(entry_id)
    get_local     get_local(entry_id) -> entry_dict | None
    scheduler     call_soon(fn, *args), run_in_thread(fn, *args); default ThreadScheduler
  optional:
    is_running    is_running(entry_id) -> bool; then delete() refuses running games
    version       string for the marker file
    browse_roots  list (or function returning it) of paths or {"name", "path", "kind"}: replaces the
                  built-in roots of the file picker (for tests with invented folders)
    setup_env     E114: setup_env(entry_id, title, installer) -> {"argv", "env", "log"?} for the silent run
                  of an installer program in the prefix of the future entry (jobs.JobManager)
    discard_prefix  E114: discard_prefix(entry_id), clean up the prefix of a game that was never entered
    rom_dirs, tools, worker_argv, setup_limits   for tests only

Blocking (disk, subprocess; put in a thread): browse, probe, delete, restore, purge,
purge_start, exe_candidates, trash_list, startup, shutdown. Fast: start, cancel, jobs, jobs_state,
set_exe, busy, purging. rpc_table() returns the same classification in machine-readable form. (start, cancel and
set_exe touch the disk briefly; if it is asleep, that takes a while too. The wiring therefore also
puts them in a thread.)

Permanent deletion via the UI (purge_start) runs in its own thread, one after the
other, and reports via emit:
    "install.purgeProgress" {trashId, title, removed, total, percent}   at most 2 per second
    "install.purgeDone"     {trashId, title, ok, message, code?}
"""
from __future__ import annotations

import json
import os
import secrets
import threading
import time
from typing import Any, Callable

from . import (InstallError, ThreadScheduler, games_root as cfg_games_root, reserve_bytes as cfg_reserve_bytes,
               trash_days as cfg_trash_days)
from . import browse as browse_mod
from . import extract, probe as probe_mod, trash
from .jobs import JobManager, make_executable

PURGE_EVENT_INTERVAL = 0.5       # seconds between two progress reports during permanent deletion
# Automatic emptying of the trash not by the wall clock alone: an entry must also have been
# seen in the trash at start on that many different days (a clock set
# forward would otherwise delete freshly deleted items at once). Remembered in <state>/trash-seen.json.
TRASH_SEEN_FILE = "trash-seen.json"
TRASH_MIN_DAYS_SEEN = 2
MSG_PURGE_STOPPED = "Permanent deletion was interrupted. The rest stays in the Trash and can be removed later."


def _value(obj: Any, name: str, default: Any = None) -> Any:
    """Read an attribute; if it is a function, its result (paths may offer values or functions)."""
    value = getattr(obj, name, default)
    return value() if callable(value) else value


def _package_version() -> str:
    try:
        from .. import VERSION
        return str(VERSION)
    except Exception:           # the core is not our contract; without it there is simply no version info
        return ""


def _flat_entry(entry: Any) -> dict | None:
    """Library entry as a flat dict. If install_dir/marker are under "detail", they are lifted up."""
    if not isinstance(entry, dict):
        return None
    detail = entry.get("detail") if isinstance(entry.get("detail"), dict) else {}
    flat = dict(detail)
    flat.update({k: v for k, v in entry.items() if k != "detail"})
    return flat


_REMOVABLE = ("/run/media/", "/media/", "/mnt/")
EXPLORER_ARCHIVE = "from the file explorer"        # games created by wiring_files.add_to_library (without marker)
LEGACY_EXPLORER_ARCHIVE = "aus dem Datei-Explorer"  # written by versions before 2026-11-21


def folder_gone(install_dir: Any, mounts: Callable[[], list] | None = None) -> bool:
    """Is the game folder demonstrably gone while its volume is present? Read-only.

    If it is missing only because the disk is not mounted, that does not count: then the
    library entry stays (the library shows it as unavailable). Therefore the
    parent folder must exist and, if it lies in a place for removable media, really be on
    a mount (an empty folder sometimes stays behind there)."""
    if not isinstance(install_dir, str) or not os.path.isabs(install_dir) or "\0" in install_dir:
        return False
    path = os.path.normpath(install_dir)
    parent = os.path.dirname(path)
    if path == "/" or os.path.lexists(path) or not os.path.isdir(parent):
        return False
    real = os.path.realpath(parent)
    if real.startswith(_REMOVABLE):
        try:
            points = list((mounts or trash.read_mounts)())
        except OSError:
            return False
        if not any(p.startswith(_REMOVABLE) and (real == p or real.startswith(p.rstrip("/") + "/")) for p in points):
            return False
    return True


class Installer:
    def __init__(self, deps: Any):
        """Fast; does not touch the disk. Afterwards call startup() once in a thread."""
        self._deps = deps
        self._config = deps.config
        self._scheduler = getattr(deps, "scheduler", None) or ThreadScheduler()
        self.manager = JobManager(
            config=self._config, state_dir=_value(deps.paths, "state_dir"), emit=deps.emit,
            add_local=deps.add_local, scheduler=self._scheduler, rom_dirs=self._rom_dirs,
            tools=getattr(deps, "tools", None), worker_argv=getattr(deps, "worker_argv", None),
            version=getattr(deps, "version", None) or _package_version(),
            setup_env=getattr(deps, "setup_env", None), discard_prefix=getattr(deps, "discard_prefix", None),
            setup_limits=getattr(deps, "setup_limits", None))
        # Permanent deletion: one queue, one thread. _purge_lock also keeps the
        # cleanup at start (purge_expired) and a run via the UI apart.
        self._purge_guard = threading.Lock()     # protects the following three fields
        self._purge_queue: list[dict] = []
        self._purge_now: dict | None = None
        self._purge_running = False
        self._purge_idle = threading.Event()
        self._purge_idle.set()
        self._purge_lock = threading.Lock()
        self._stopping = threading.Event()       # the console is ending: begin nothing new
        self._clock: Callable[[], float] = getattr(deps, "clock", None) or time.time
        self._sizes: dict[str, int | None] = {}  # trash_id -> occupied space (entries do not change)

    # ------------------------------------------------------------ Hilfen

    def _games_root(self) -> str:
        return cfg_games_root(self._config)

    def _rom_dirs(self) -> dict:
        given = getattr(self._deps, "rom_dirs", None)
        if given is None:
            return probe_mod.default_rom_dirs()
        return dict(given() if callable(given) else given)

    def _roots(self) -> list:
        given = getattr(self._deps, "browse_roots", None)
        if given is None:
            return browse_mod.default_roots()   # ~/Downloads, ~/Documents, mounted disks under /run/media/<user>
        roots = []
        for item in (given() if callable(given) else given):
            if isinstance(item, dict):
                roots.append({"name": item.get("name") or os.path.basename(item["path"]),
                              "path": os.path.realpath(item["path"]), "kind": item.get("kind", "disk")})
            elif isinstance(item, str) and os.path.isdir(item):
                roots.append({"name": os.path.basename(item.rstrip("/")) or item, "path": os.path.realpath(item),
                              "kind": "disk" if item.startswith("/run/media/") else "folder"})
        return roots

    def _later(self, fn: Callable, *args: Any) -> None:
        """Callback to the core via the scheduler (arrives there in the main loop)."""
        self._scheduler.call_soon(fn, *args)

    # ------------------------------------------------------------ File picker and plan

    def browse(self, path: str | None = None) -> dict:
        """install.browse. Blocking.

        → {"ok", "path", "parent", "name", "entries": [{"name", "path", "type", "size"}], "truncated", "total", "message"}."""
        try:
            listing = browse_mod.list_dir(path, roots=self._roots())
        except InstallError as error:
            return {"ok": False, "code": error.code, "message": error.message, "path": path, "parent": None,
                    "name": "", "entries": [], "truncated": False, "total": 0}
        listing["ok"] = True
        return listing

    def probe(self, path: str, password: str | None = None) -> dict:
        """install.probe. Blocking (seconds for large archives). → plan (see probe.probe); plan["ready"] says whether start() works."""
        if not browse_mod.is_allowed_archive(path, self._roots()):
            return {"archive": path, "name": os.path.basename(str(path or "")), "format": None, "volumes": None,
                    "supported": False, "ready": False, "status": "outside-roots", "kind": None,
                    "message": "This file is outside the allowed locations.",
                    "problems": [{"code": "outside-roots", "message": "This file is outside the allowed locations."}]}
        return probe_mod.probe(path, password, games_root=self._games_root(),
                               reserve_bytes=cfg_reserve_bytes(self._config), rom_dirs=self._rom_dirs(),
                               tools=getattr(self._deps, "tools", None))

    # ------------------------------------------------------------ Jobs

    def start(self, plan: dict, choices: dict | None = None) -> dict:
        """install.start. Fast. → {"ok": True, "jobId"} or {"ok": False, "code", "message", "suggestion"?}.

        choices: {"title"?, "folder"?, "exe"?, "password"?}. For "target-exists", "suggestion" names a free folder name."""
        try:
            if not isinstance(plan, dict) or not browse_mod.is_allowed_archive(plan.get("archive"), self._roots()):
                raise InstallError("outside-roots", "This file is outside the allowed locations.")
            return {"ok": True, "jobId": self.manager.start(plan, choices)}
        except InstallError as error:
            return error.as_dict()

    def cancel(self, job_id: str) -> dict:
        """install.cancel. Fast. → {"ok": bool, "message"?}. The result of the cancellation arrives as "install.done"."""
        try:
            return {"ok": isinstance(job_id, str) and self.manager.cancel(job_id)}
        except InstallError as error:
            return error.as_dict()

    def jobs(self) -> dict:
        """Jobs for the display. Fast. → {"jobs": [{id, jobId, title, percent, state, file, message, …}]}."""
        return {"jobs": self.manager.list()}

    def jobs_state(self) -> list:
        """Short form for sys.state: [{id, title, percent, state}] of all jobs that still want something from the user
        or are running (queued, running, finishing, needs-choice). Fast. Leftovers of an earlier session that
        startup() has yet to close as interrupted are not included."""
        return [{"id": j["id"], "title": j["title"], "percent": j["percent"], "state": j["state"]}
                for j in self.manager.open_jobs()]

    def busy(self) -> bool:
        """Is an installation waiting or running? (Query before shutdown, restart, handover to Steam.)"""
        return self.manager.busy()

    def rpc_table(self) -> dict:
        """For the wiring: RPC name -> (function(params: dict) -> dict, blocking: bool).

        Blocking entries belong in a thread (future to the bridge), the others may run
        directly in the main loop. Missing parameters lead to a result with ok=False."""
        return {
            "install.browse": (lambda p: self.browse(p.get("path")), True),
            "install.probe": (lambda p: self.probe(p.get("path"), p.get("password")), True),
            "install.start": (lambda p: self.start(p.get("plan"), p.get("choices")), False),
            "install.cancel": (lambda p: self.cancel(p.get("jobId")), False),
            "install.jobs": (lambda p: self.jobs(), False),
            # E27: install.setExe {jobId, exe}; the older names id/path still apply
            "install.setExe": (lambda p: self.set_exe(p.get("jobId") or p.get("id"),
                                                      p.get("exe") or p.get("path")), False),
            # forget=true: if the game folder is missing (delete then reports can_forget), only remove the entry
            # folder: the folder the user confirmed for a manually added game (E91)
            "install.delete": (lambda p: self.delete(p.get("id"), forget=p.get("forget") is True,
                                                     folder=p.get("folder")), True),
            "install.trashList": (lambda p: self.trash_list(), True),
            "install.restore": (lambda p: self.restore(p.get("trashId")), True),
            # answers immediately; progress and result arrive as install.purgeProgress / install.purgeDone
            "install.purge": (lambda p: self.purge_start(p.get("trashId")), True),
        }

    def set_exe(self, ref: str, path: str) -> dict:
        """Choose the start file. ref is a job ID ("job-…", state "needs-choice") or an entry ID ("local:…").

        Briefly blocking. → {"ok": True, "entry"} or {"ok": False, "code", "message"}."""
        try:
            if isinstance(ref, str) and ref.startswith("local:"):
                return {"ok": True, "entry": self._set_entry_exe(ref, path)}
            if not isinstance(ref, str):
                raise InstallError("no-choice", "No executable is expected for this job.")
            return {"ok": True, "entry": self.manager.set_exe(ref, path)}
        except InstallError as error:
            return error.as_dict()

    def _set_entry_exe(self, entry_id: str, path: str) -> dict:
        entry = _flat_entry(self._deps.get_local(entry_id))
        if entry is None or not isinstance(entry.get("install_dir"), str):
            raise InstallError("unknown-entry", "This game isn't in the Library.")
        exe = extract.verify_start_file(entry["install_dir"], path)
        if exe is None:
            raise InstallError("bad-exe", "This file isn't in the game folder.")
        try:
            marker = trash.read_marker(entry["install_dir"])
        except trash.Refuse as refuse:
            raise InstallError(refuse.code, refuse.message)
        if marker["token"] != entry.get("marker"):
            raise InstallError("marker-mismatch", "The game folder doesn't belong to this Library entry.")
        updated = dict(entry, exe=exe)
        if updated.get("platform") == "linux":
            try:
                make_executable(entry["install_dir"], exe)
            except OSError:
                pass
        self._later(self._deps.add_local, updated)
        return updated

    # ------------------------------------------------------------ Deletion and trash

    def delete(self, entry_id: str, forget: bool = False, folder: Any = None) -> dict:
        """Move an archive installation to the trash (one rename). Blocking, but short.

        → {"ok": True, "trash_id", "message"} or {"ok": False, "code", "message"}. On success
        remove_local(entry_id) is called. Prefixes and savegames remain untouched.

        If the game folder is no longer there although its volume is mounted (deleted by hand),
        there is nothing to move: → {"ok": False, "code": "missing", "can_forget": True, "message"}.
        With forget=True only the library entry is then removed (nothing happens on the disk):
        → {"ok": True, "forgotten": True, "message"}.

        Games from the file explorer (without marker, E91) go through delete_foreign."""
        entry = _flat_entry(self._deps.get_local(entry_id)) if isinstance(entry_id, str) else None
        if entry is None:
            return {"ok": False, "code": "unknown-entry", "message": "This game isn't in the Library."}
        is_running = getattr(self._deps, "is_running", None)
        if callable(is_running) and is_running(entry_id):
            return {"ok": False, "code": "running", "message": "The game is running. Close it first."}
        if entry.get("archive") in (EXPLORER_ARCHIVE, LEGACY_EXPLORER_ARCHIVE) and not entry.get("marker") \
                and not folder_gone(entry.get("install_dir")):
            return self.delete_foreign(entry_id, entry, folder)
        if entry.get("archive") in trash.STORE_LEVELS and not folder_gone(entry.get("install_dir")):
            # Store game in GOG/<title> (E99): here too never a folder with a Steam library inside
            shared = getattr(self._deps, "shared_folder", None)
            other = shared(entry_id, entry.get("install_dir"), entry.get("install_dir")) if callable(shared) else None
            if other:
                return {"ok": False, "code": "shared-folder",
                        "message": "The folder %s also contains %s. It won't be touched." % (entry.get("install_dir"), other)}
        result = trash.delete_install(entry, self._games_root())
        if result["ok"]:
            self._later(self._deps.remove_local, entry_id)
        elif folder_gone(entry.get("install_dir")):
            title = str(entry.get("title") or "The game")
            if forget:
                self._later(self._deps.remove_local, entry_id)
                return {"ok": True, "forgotten": True,
                        "message": "“%s” was removed from the Library. The game folder no longer existed." % title}
            return {"ok": False, "code": "missing", "can_forget": True,
                    "message": "The game folder of “%s” no longer exists. You can remove the entry from the Library." % title}
        return result

    def delete_foreign(self, entry_id: str, entry: dict, folder: Any = None) -> dict:
        """Manually added game (file explorer, without marker; E91) into the trash.

        Without folder: only name which folder it would be → {"ok": False, "code": "confirm-folder",
        "folder", "message"}. With folder = exactly this path (confirmed on screen): marker
        in (trash.adopt_folder), then the same path as for own installations. If the
        folder still holds another game of the library (deps.shared_folder), nothing is touched."""
        root = self._games_root()
        title = str(entry.get("title") or "The game")
        try:
            target = trash.foreign_folder(entry.get("install_dir"), root)
        except trash.Refuse as refuse:
            return refuse.result()
        shared = getattr(self._deps, "shared_folder", None)
        other = shared(entry_id, target, entry.get("install_dir")) if callable(shared) else None
        if other:
            return {"ok": False, "code": "shared-folder",
                    "message": "The folder %s also contains %s. It won't be touched." % (target, other)}
        if folder != target:
            return {"ok": False, "code": "confirm-folder", "folder": target, "title": title,
                    "message": "“%s” wasn't installed through the console. The folder %s would go to the Trash."
                               % (title, target)}
        exe_path = os.path.join(os.path.realpath(str(entry.get("install_dir"))), str(entry.get("exe") or ""))
        token = secrets.token_hex(16)
        adopted = dict(entry, install_dir=target, exe=os.path.relpath(exe_path, target), marker=token,
                       marker_ok=True, exe_candidates=[])
        made = trash.adopt_folder(target, root, token, {"entry_id": entry_id, "title": title})
        if not made["ok"]:
            return made
        result = trash.delete_install(adopted, root)
        if result["ok"]:
            self._later(self._deps.remove_local, entry_id)
        else:
            trash.drop_adopted_marker(target, token)
        return result

    def exe_candidates(self, entry_id: str) -> dict:
        """Possible start files of an archive game, checked against the disk. Blocking (short).

        First the candidates rated at installation, as far as they are still in the game folder,
        then further programs from the folder (at most four levels deep, unrated).
        → {"ok": True, "id", "exe" (the current one, relative), "available", "candidates": [{path, score, why[], current}]}
        or {"ok": False, "code": "unknown-entry", "message", "candidates": []}."""
        entry = _flat_entry(self._deps.get_local(entry_id)) if isinstance(entry_id, str) else None
        if entry is None or not isinstance(entry.get("install_dir"), str):
            return {"ok": False, "code": "unknown-entry", "message": "This game isn't in the Library.",
                    "candidates": []}
        install_dir = entry["install_dir"]
        if not os.path.isdir(install_dir):
            return {"ok": True, "id": entry_id, "exe": str(entry.get("exe") or ""), "available": False, "candidates": [],
                    "message": "The game folder can't be reached right now."}
        current = extract.verify_start_file(install_dir, entry.get("exe")) or ""
        found: list[dict] = []
        seen: set[str] = set()

        def take(path: Any, score: Any = 0, why: Any = None) -> None:
            clean = extract.verify_start_file(install_dir, path)
            if clean and clean not in seen:
                seen.add(clean)
                reasons = [str(w) for w in why] if isinstance(why, (list, tuple)) else [str(why)] if why else []
                number = score if isinstance(score, (int, float)) and not isinstance(score, bool) else 0
                found.append({"path": clean, "score": number, "why": reasons})

        for cand in entry.get("exe_candidates") if isinstance(entry.get("exe_candidates"), (list, tuple)) else []:
            if isinstance(cand, dict):
                take(cand.get("path"), cand.get("score"), cand.get("why"))
            else:
                take(cand)
        if current:
            take(current)
        # GOG names the start file in goggame-<id>.info; it comes before the unordered list (E131, Pizza Connection:
        # otherwise DOS4GW.EXE was first, a DOS helper program, and DOSBOX/DOSBox.exe far behind)
        from . import winsetup
        task = winsetup.play_task(install_dir, 0)
        if task:
            take(task.get("exe"), 0, ["GOG"])
        platform = "linux" if entry.get("platform") == "linux" else "windows"
        for cand in extract.scan_start_files(install_dir, platform):
            take(cand["path"])
        for cand in found:
            cand["current"] = cand["path"] == current
        return {"ok": True, "id": entry_id, "exe": current, "available": True, "candidates": found}

    def trash_list(self) -> dict:
        """Contents of the trash. Blocking (reads small files).

        → {"items": [{trash_id, title, deleted, expires, purging, percent?, …}], "days"}. purging is also
        true for entries whose permanent deletion is still waiting in the queue."""
        days = cfg_trash_days(self._config)
        root = self._games_root()
        items = trash.list_trash(root)
        active = {p["trash_id"]: p for p in self.purging()}
        for item in items:
            deleted = item.get("deleted")
            item["expires"] = deleted + days * 86400 if days >= 1 and isinstance(deleted, (int, float)) else None
            # For the "Delete permanently" query (how much space is freed); measured once per entry
            trash_id = item["trash_id"]
            if trash_id not in self._sizes or self._sizes[trash_id] is None:
                self._sizes[trash_id] = trash.item_size(trash_id, root) if item.get("present") else None
            item["size_bytes"] = self._sizes[trash_id]
            if item["trash_id"] in active:
                item["purging"] = True
                item["percent"] = active[item["trash_id"]]["percent"]
        return {"items": items, "days": days}

    def restore(self, trash_id: str) -> dict:
        """Restore from the trash. Blocking, short. On success add_local(entry) is called."""
        if isinstance(trash_id, str) and any(p["trash_id"] == trash_id for p in self.purging()):
            return {"ok": False, "code": "purging", "message": "This entry is being permanently deleted right now."}
        result = trash.restore(trash_id, self._games_root())
        if result["ok"] and isinstance(result.get("entry"), dict):
            self._later(self._deps.add_local, result["entry"])
        return result

    def purge(self, trash_id: str) -> dict:
        """Delete a trash entry permanently and wait for the end. Call only after explicit
        confirmation. Blocking (long); the UI uses purge_start()."""
        with self._purge_lock:
            if self._stopping.is_set():      # do not even begin: a started entry could no longer be restored
                return {"ok": False, "code": "cancelled", "message": MSG_PURGE_STOPPED}
            return trash.purge(trash_id, self._games_root(), tick=self._stop_tick)

    # ------------------------------------------------------------ permanent deletion in the background

    def purge_start(self, trash_id: str) -> dict:
        """install.purge: delete a trash entry permanently without waiting for it. Call only after
        explicit confirmation. Briefly blocking (reads the entry's data).

        → {"ok": True, "started": True, "trash_id", "title", "waiting", "message"}; waiting = entries ahead.
        Afterwards "install.purgeProgress" and finally "install.purgeDone" {trashId, title, ok, message, code?}.
        → {"ok": False, "code": "not-in-trash"|"purging"|"stopping", "message"} if it is not even begun."""
        item = None
        if isinstance(trash_id, str):
            item = next((i for i in trash.list_trash(self._games_root()) if i["trash_id"] == trash_id), None)
        if item is None:
            return {"ok": False, "code": "not-in-trash", "message": "This entry isn't in the Trash."}
        title = str(item.get("title") or item.get("name") or "")
        with self._purge_guard:
            if self._stopping.is_set():
                return {"ok": False, "code": "stopping", "message": "The console is quitting."}
            if any(p["trash_id"] == trash_id for p in self._purge_queue) or \
                    (self._purge_now or {}).get("trash_id") == trash_id:
                return {"ok": False, "code": "purging", "message": "“%s” is already being permanently deleted." % title}
            waiting = len(self._purge_queue) + (1 if self._purge_now else 0)
            self._purge_queue.append({"trash_id": trash_id, "title": title})
            start = not self._purge_running
            if start:
                self._purge_running = True
                self._purge_idle.clear()
        if start:
            # own thread: deletion lasting minutes should not occupy a worker of the core
            threading.Thread(target=self._purge_worker, name="couch-install-purge", daemon=True).start()
        return {"ok": True, "started": True, "trash_id": trash_id, "title": title, "waiting": waiting,
                "message": "Permanently deleting “%s”." % title}

    def purging(self) -> list:
        """What is currently being deleted permanently or waiting for it. Fast.
        → [{trash_id, title, percent (None = waiting or extent unknown), removed, total}], the running one first."""
        with self._purge_guard:
            items = [dict(self._purge_now)] if self._purge_now else []
            items += [dict(p, percent=None, removed=0, total=None) for p in self._purge_queue]
        return items

    def stop_purge(self, timeout: float = 2.0) -> bool:
        """Stop permanent deletion (the console ends): empty the queue, the running entry
        stops at the next file entry; its remainder stays in the trash. Waits at most timeout
        seconds. Returns: True if nothing runs afterwards."""
        self._stopping.set()
        with self._purge_guard:
            self._purge_queue.clear()
        return self._purge_idle.wait(max(0.0, timeout))

    def _stop_tick(self) -> None:
        if self._stopping.is_set():
            raise trash.Refuse("cancelled", MSG_PURGE_STOPPED)

    def _purge_worker(self) -> None:
        while True:
            with self._purge_guard:
                if not self._purge_queue or self._stopping.is_set():
                    self._purge_now = None
                    self._purge_running = False
                    self._purge_idle.set()
                    return
                item = self._purge_queue.pop(0)
                state = self._purge_now = dict(item, removed=0, total=None, percent=None)
            try:
                result = self._purge_one(state)
            except Exception as exc:        # never lose the thread: the queue would otherwise never continue
                result = {"ok": False, "code": "os-error", "message":
                          "The Trash entry couldn't be removed completely. The rest is left in place. (%s)"
                          % type(exc).__name__}
            with self._purge_guard:
                self._purge_now = None
            payload = {"trashId": state["trash_id"], "title": state["title"], "ok": bool(result.get("ok")),
                       "message": str(result.get("message") or "")}
            if not payload["ok"] and result.get("code"):
                payload["code"] = result["code"]
            self._emit("install.purgeDone", payload)

    def _purge_one(self, state: dict) -> dict:
        root = self._games_root()
        last = [0.0]

        def report(force: bool = False) -> None:
            now = time.monotonic()
            if not force and now - last[0] < PURGE_EVENT_INTERVAL:
                return
            last[0] = now
            with self._purge_guard:
                total, removed = state["total"], state["removed"]
                state["percent"] = min(99, removed * 100 // total) if total else None
                payload = {"trashId": state["trash_id"], "title": state["title"], "removed": removed,
                           "total": total, "percent": state["percent"]}
            self._emit("install.purgeProgress", payload)

        def tick() -> None:
            self._stop_tick()
            state["removed"] += 1
            report()

        with self._purge_lock:
            if self._stopping.is_set():
                return {"ok": False, "code": "cancelled", "message": MSG_PURGE_STOPPED}
            state["total"] = trash.count_item(state["trash_id"], root)
            report(force=True)
            return trash.purge(state["trash_id"], root, tick=tick)

    def _emit(self, event: str, payload: dict) -> None:
        def send() -> None:
            try:
                self._deps.emit(event, payload)
            except Exception:               # an error in the receiver must not stop the deletion
                pass
        self._later(send)

    # ------------------------------------------------------------ Start and end

    def startup(self) -> dict:
        """Once after start in a thread: remove orphaned intermediate folders, report interrupted
        jobs, permanently remove trash entries older than install.trash_days, add finished
        games without a library entry, ask open questions about the start file again. Blocking.

        → {"jobs": {interrupted, recovered, removed, refused, skipped}, "purged": [{trash_id, title, ok, message}],
           "readded": [entry IDs], "pending": [{id, title}]}."""
        # Open questions first: they do not need the disk, and the UI should show them again
        # immediately, even if the cleanup takes a while afterwards (sleeping disk, large trash).
        pending = self.manager.reannounce()
        report = {"jobs": self.manager.startup(), "purged": [], "readded": [], "pending": pending}
        if probe_mod.check_games_root(self._games_root()) is None and not self._stopping.is_set():
            with self._purge_lock:
                seen = self._trash_seen()
                report["purged"] = trash.purge_expired(self._games_root(), cfg_trash_days(self._config),
                                                       tick=self._stop_tick, now=self._clock, seen=seen,
                                                       min_days_seen=TRASH_MIN_DAYS_SEEN)
        report["readded"] = self._readd_lost(skip=report["jobs"].get("recovered") or [])
        return report

    def _trash_seen(self) -> dict:
        """Notes today's date (wall clock) for every entry in the trash and returns per
        trash_id the days on which a start has seen it. Blocking, small."""
        state = _value(self._deps.paths, "state_dir")
        path = os.path.join(state, TRASH_SEEN_FILE) if state else None
        old: dict = {}
        if path:
            try:
                with open(path, encoding="utf-8") as fh:
                    data = json.load(fh)
                if isinstance(data, dict):
                    old = {str(k): [d for d in v if isinstance(d, str)] for k, v in data.items() if isinstance(v, list)}
            except (OSError, ValueError):
                old = {}
        today = time.strftime("%Y-%m-%d", time.localtime(self._clock()))
        seen = {}
        for item in trash.list_trash(self._games_root()):
            days = old.get(item["trash_id"], [])
            if today not in days:
                days = days + [today]
            seen[item["trash_id"]] = days[-10:]
        if path and seen != old:
            tmp = "%s.tmp-%d" % (path, os.getpid())
            try:
                os.makedirs(state, mode=0o700, exist_ok=True)
                with open(tmp, "w", encoding="utf-8") as fh:
                    json.dump(seen, fh)
                os.replace(tmp, path)
            except OSError:
                try:
                    os.unlink(tmp)              # eigene Zwischendatei
                except OSError:
                    pass                        # without memory simply nothing is deleted automatically
        return seen

    def _readd_lost(self, skip: list) -> list:
        """Finished installed games whose record never reached the library (add_local in the core
        failed, or the console ended between installation and entry): hand in once more.

        Only if the folder with this job's marker is in its place. If the game is in the
        trash or was removed by hand, it stays that way."""
        readded = []
        for job_id, record in self.manager.finished_records():
            if job_id in skip:
                continue                    # just rediscovered: add_local is already on its way
            try:
                if self._deps.get_local(record["id"]) is not None:
                    continue
                if trash.read_marker(record["install_dir"])["token"] != record["marker"]:
                    continue
            except Exception:               # disk missing, marker gone, library not reachable: do nothing
                continue
            self._later(self._deps.add_local, record)
            readded.append(record["id"])
        return readded

    def shutdown(self, timeout: float = 20.0) -> None:
        """Before the end of the Home process: have a running installation cancelled and cleaned up,
        stop permanent deletion. Blocking (at most timeout seconds and two for the deletion)."""
        self._stopping.set()
        self.manager.shutdown(timeout)
        self.stop_purge(min(2.0, max(0.0, timeout)))
