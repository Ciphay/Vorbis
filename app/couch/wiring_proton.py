"""Wiring, part "proton": check, repair, install and remove Proton versions
(blueprint E101, E102).

E101 (request 2026-10-23: "If a damaged Proton version is found, it should be downloaded and
installed again"), E102 ("... under Settings > System > Updates it should also be possible to
download Proton versions, including a selection of the Proton versions that exist and are useful").
The actual work is done by proton_repair.py; here it is hooked into the Home:

  wiring.proton_jobs   a queue for Proton jobs (repair, install): one at a time, in its own
                       low-priority worker thread (couch-proton), cancelled via a
                       threading.Event. Events proton.progress (at most 4/s), proton.done and
                       proton.changed, plus a notification. Under Downloads in the Control Center the
                       jobs appear in sys.state.store_jobs with store "proton" (cross: store.cancel).
  PROTON_DAMAGED       launch/proton.py reports a damaged build on every real run: the repair
                       is queued (origin "launch", never twice), plus a notification with
                       the sentence "This time the game starts with ...", even if the repair already ran.
                       The hook returns immediately: True if a repair is pending or running.
  after the ready signal  in the worker thread: leftovers of aborted runs (cleanup_staging), a manifest
                       once for intact builds without one (only with 0 newer files), check all,
                       have damaged ones repaired if no process uses them, with a notification.
  after a Steam game   (procs.on_change, E57) the same check after STEAM_RECHECK_S: Steam starts its
                       games with its own Proton mapping, even with two versions on one prefix
                       (compatdata/0); this way a repair is pending before the next start. Damage
                       that was already reported is not announced again as a notification.
  busy_checks          while a job runs: one sentence for power off, log out and suspend.
  Settings             settings/system.py draws "Proton versions" from overview() and calls the
                       methods here for its actions (deps.extra["proton"]). The source of a download
                       always comes from our own list (available() or source_for), never from the page.

In test mode nothing goes onto the network: get refuses then (tests plug in a dummy via
wiring.proton_get), and without a dummy the start does not trigger a repair. Also pluggable for tests:
wiring.proton_thread (starts the worker thread), wiring.proton_busy (instead of proton_repair.in_use)
and wiring.proton_arch (architecture for Proton-CachyOS).
"""
from __future__ import annotations

import os
import re
import threading
import time
import urllib.error
from typing import Any, Callable

from . import log, paths, proton_repair

_log = log.get("wiring.proton")

STORE = "proton"                 # identifier under sys.state.store_jobs and for store.cancel
PROGRESS_S = 0.25                # proton.progress at most four times per second
VIEW_S = 1.0                     # Downloads and open settings page at most once per second
CATALOG_LIMIT = 3                # this many newest versions per family
CATALOG_REREAD_S = 60.0          # how long the list that was read stays valid before the page re-reads it
GENERIC = "That didn't work."
PAGE = "system.proton"
BUILD_PAGE = "system.proton.build:"
PAGES = (PAGE, "system.apps", "updates")    # show jobs and status (E133: also the "Updates" overview)
PHASES = {"queued": "Waiting", "download": "Downloading", "verify": "Verifying", "extract": "Extracting", "swap": "Installing",
          "done": "Done"}
DOING = {"repair": "redownloading", "install": "installing"}
ALREADY = {"repair": "already redownloading", "install": "already installing"}
NOTE_REPEAT_S = 30.0             # do not show the same fallback notification twice in quick succession (takeover)
STEAM_RECHECK_S = 20.0           # after a Steam game ends: wait this long for Steam's leftovers to finish, then check
STATES = {"queued": "queued", "download": "downloading", "verify": "verifying", "extract": "extracting",
          "swap": "installing", "done": "installing"}
WHERE = "Settings › Updates › Proton versions"


def _no_net(url: str, start: int = 0):
    """get in test mode without a dummy: never onto the real network (SAFETY rule 11)."""
    raise urllib.error.URLError("Test mode: no network")


_IOPRIO_SET = {"x86_64": 251, "aarch64": 30}     # syscall number of ioprio_set
IOPRIO_WHO_PROCESS, IOPRIO_CLASS_IDLE, IOPRIO_CLASS_SHIFT = 1, 3, 13


def _lower_priority() -> None:
    """Own thread only: extracting and checking must not disturb a running game, neither in
    CPU time (nice 10) nor on disk (I/O class "idle": reading manifests takes about 1 GB per build, extracting
    writes 1.7 GB). Best effort: whatever does not work silently stays as it is."""
    tid = threading.get_native_id()
    try:
        os.setpriority(os.PRIO_PROCESS, tid, 10)
    except (OSError, AttributeError):
        pass
    number = _IOPRIO_SET.get(os.uname().machine)
    if number is None:
        return
    try:
        import ctypes
        libc = ctypes.CDLL(None, use_errno=True)
        libc.syscall(number, IOPRIO_WHO_PROCESS, tid, IOPRIO_CLASS_IDLE << IOPRIO_CLASS_SHIFT)
    except Exception:  # noqa: BLE001  (best effort)
        pass


def _thread(fn: Callable[[], None]) -> None:
    """Own low-priority thread (jobs, check after start), not the shared
    pool: reading manifests takes almost 1 GB per build, extracting takes 15-30 s."""
    def run() -> None:
        _lower_priority()
        try:
            fn()
        except Exception:
            _log.exception("Proton thread")
    threading.Thread(target=run, name="couch-proton", daemon=True).start()


def _quote(label: str) -> str:
    return "“%s”" % label


class ProtonJobs:
    """Queue and state of the Proton versions (see module header). All public methods
    may be called from any thread and return quickly, except overview(), remove(), check(),
    can_remove() and install_wait() (they read the disk or wait; call only from the worker thread)."""

    def __init__(self, wiring: Any):
        self.wiring = wiring
        self.app = wiring.app
        injected = getattr(wiring, "proton_get", None)
        self.net_ok = injected is not None or not paths.test_mode()
        self.get: Callable = injected or (_no_net if paths.test_mode() else proton_repair._open)
        self.in_use: Callable[[str], bool] = getattr(wiring, "proton_busy", None) or proton_repair.in_use
        self.start_thread: Callable = getattr(wiring, "proton_thread", None) or _thread
        self.arch = getattr(wiring, "proton_arch", None)
        self.clock: Callable[[], float] = time.monotonic
        self.lock = threading.RLock()
        self.queue: list[dict] = []
        self.current: dict | None = None
        self.working = False
        self.closed = False
        self.removing: set[str] = set()
        self.serial = 0
        self.show_em = False             # Proton-EM only on request (dormant since April 2026)
        self.catalog_state: dict = {"items": [], "error": "", "checked_at": 0.0, "loading": False,
                                    "fetched": False, "families": (), "at": -1e9}
        self.sizes: dict[str, tuple] = {}        # name -> ((inode, mtime_ns), bytes)
        self.sizing = False
        self.names: list[str] = []               # installed builds seen last (to redraw pages)
        self.damaged: set[str] = set()
        self.noted: dict[str, tuple] = {}         # name -> (fallback version, time) of the last notification
        # never clean up the staging folders (startup) while a job is creating one (_execute)
        self.staging_lock = threading.Lock()
        self.recheck_delay = STEAM_RECHECK_S
        self._last_progress = -1e9
        self._last_view = -1e9

    # ------------------------------------------------------------ Locations
    def compat_dir(self) -> str:
        from . import wiring_settings
        dirs = wiring_settings._compat_dirs(self.app, self.wiring)
        return os.path.realpath(dirs[0]) if dirs else ""

    # ------------------------------------------------------------ Queue
    def _job_for(self, name: str) -> dict | None:
        for job in ([self.current] if self.current else []) + self.queue:
            if job["name"] == name:
                return job
        return None

    def _enqueue(self, name: str, action: str, origin: str, source: dict | None = None, quiet: bool = False,
                 progress: Callable[[int], None] | None = None) -> tuple[dict, dict | None, bool]:
        """(result {ok, message, queued}, job, newly created). A job for the same name
        never enters the queue twice (E101: one running or pending repair is enough)."""
        label = proton_repair.label(name)
        with self.lock:
            if self.closed:
                return {"ok": False, "message": "Home is closing.", "queued": False}, None, False
            if name in self.removing:
                return {"ok": False, "message": "%s is being removed." % _quote(label), "queued": False}, None, False
            same = self._job_for(name)
            if same is not None:
                if same["action"] != action:
                    return ({"ok": False, "message": "A job is already running for %s." % _quote(label), "queued": False},
                            None, False)
                if progress is not None:
                    same["listeners"].append(progress)
                return ({"ok": True, "message": "%s %s." % (_quote(label), ALREADY[action]),
                         "queued": same is not self.current}, same, False)
            self.serial += 1
            job = {"id": self.serial, "name": name, "label": label, "action": action, "origin": origin,
                   "phase": "queued", "percent": 0, "done": 0, "total": 0, "stop": threading.Event(),
                   "event": threading.Event(), "source": source, "quiet": quiet, "result": None,
                   "listeners": [progress] if progress is not None else []}
            queued = self.current is not None or bool(self.queue)
            self.queue.append(job)
            start = not self.working
            self.working = True
        _log.info("Proton %s: %s (%s)%s", action, name, origin, ", waiting" if queued else "")
        self._view(force=True)
        if start:
            try:
                self.start_thread(self._work)
            except Exception:
                _log.exception("Proton thread does not start")
                with self.lock:
                    self.working = False
                    if job in self.queue:
                        self.queue.remove(job)
                job["result"] = {"ok": False, "code": "os", "message": GENERIC}
                job["event"].set()          # nobody waits forever (install_wait)
                self._view(force=True)
                return {"ok": False, "message": GENERIC, "queued": False}, None, False
        if queued:
            text = "%s %s as soon as the current Proton job is done." % (_quote(label), DOING[action])
        else:
            text = "%s %s. You can see the progress in Downloads." % (_quote(label), DOING[action])
        return {"ok": True, "message": text, "queued": queued}, job, True

    def _work(self) -> None:
        """Worker thread: one job after the other. Whatever happens (e.g. main.post on shutdown),
        the job ends with a result and an event, and at the end working is False again: otherwise
        all later jobs would wait forever, and busy() would hold up suspend and power off."""
        clean = False
        try:
            while True:
                with self.lock:
                    if self.closed or not self.queue:
                        self.working = False
                        self.current = None
                        clean = True
                        return
                    job = self.queue.pop(0)
                    self.current = job
                result = None
                try:
                    self._view(force=True)
                    result = self._execute(job)
                except Exception:
                    _log.exception("Proton job %s %s", job["action"], job["name"])
                finally:
                    with self.lock:
                        self.current = None
                    try:
                        self._finish(job, result)
                    except Exception:
                        _log.exception("Proton job %s finish", job["name"])
                    finally:
                        job["event"].set()          # nobody waits forever (install_wait)
        finally:
            if not clean:
                with self.lock:
                    self.working = False
                    self.current = None

    def _execute(self, job: dict) -> dict:
        compat = self.compat_dir()
        if not compat:
            return {"ok": False, "code": "no-compat", "message": "The folder for Proton versions is missing."}

        def progress(p: dict) -> None:
            self._progress(job, p)
        try:
            with self.staging_lock:
                if job["action"] == "repair":
                    return proton_repair.repair(job["name"], compat, proton_repair.cache_root(),
                                                proton_repair.backup_dir(), progress=progress, stop=job["stop"],
                                                get=self.get, busy=self.in_use, manifest_dir=proton_repair.manifest_dir())
                return proton_repair.install(job["name"], compat, proton_repair.cache_root(), progress=progress,
                                             stop=job["stop"], get=self.get, manifest_dir=proton_repair.manifest_dir(),
                                             source=job["source"])
        except Exception:                       # repair/install never raise; just to be safe
            _log.exception("Proton %s %s", job["action"], job["name"])
            return {"ok": False, "code": "os", "message": GENERIC}

    def _progress(self, job: dict, p: dict) -> None:
        """Worker thread: remember the state, pass it on throttled."""
        phase = str(p.get("phase") or job["phase"])
        new_phase = phase != job["phase"]
        job.update(phase=phase, percent=int(p.get("percent") or 0),
                   done=int(p.get("done") or 0) if phase == "download" else 0,
                   total=int(p.get("total") or 0) if phase == "download" else 0)
        for fn in list(job["listeners"]):
            try:
                fn(job["percent"])
            except Exception:  # noqa: BLE001  (a listener must not bring the job down)
                _log.exception("Proton pass on progress")
        now = self.clock()
        if new_phase or phase == "done" or now - self._last_progress >= PROGRESS_S:
            self._last_progress = now
            self._emit("proton.progress", {"name": job["name"], "action": job["action"], "phase": phase,
                                           "percent": job["percent"], "done": job["done"], "total": job["total"]})
        if new_phase or now - self._last_view >= VIEW_S:
            self._view()

    def _finish(self, job: dict, result: dict) -> None:
        result = result if isinstance(result, dict) else {"ok": False, "code": "os", "message": GENERIC}
        job["result"] = result
        ok, code = bool(result.get("ok")), str(result.get("code") or ("ok" if result.get("ok") else "failed"))
        message = str(result.get("message") or ("" if ok else GENERIC))
        _log.info("Proton %s %s: %s (%s)", job["action"], job["name"], "done" if ok else "not done", code)
        self.sizes.pop(job["name"], None)
        if ok:
            self.damaged.discard(job["name"])
            self.noted.pop(job["name"], None)
            self._caches_stale()
            try:
                from .launch import proton
                proton.health_clear()               # not needed (key includes inode), but immediately safe
            except Exception:
                _log.exception("Proton forget checks")
            watch = getattr(self.wiring, "update_watch", None)
            if watch is not None and hasattr(watch, "proton_installed"):
                try:
                    watch.proton_installed(job["name"])
                except Exception:
                    _log.exception("Update state after Proton")
        self._view(force=True)
        self._emit("proton.done", {"name": job["name"], "action": job["action"], "origin": job["origin"], "ok": ok,
                                   "message": message, "code": code})
        self._changed([job["name"]])
        if not job["quiet"]:
            self._tell_done(job, ok, code, message)
        job["event"].set()

    def _tell_done(self, job: dict, ok: bool, code: str, message: str) -> None:
        label = job["label"]
        if ok and job["action"] == "repair":
            self._notify("%s is repaired" % label, message, "update")
        elif ok:
            self._notify("%s is installed" % label,
                         "You can choose it under Games › Default Proton or per game.", "update")
        elif code == "stopped":
            self._notify("%s: cancelled" % label, message, "info")
        else:
            self._notify("%s: that didn't work" % label, message, "warn")

    # ------------------------------------------------------------ Events and display
    def _emit(self, event: str, payload: dict) -> None:
        rpc = getattr(self.app, "rpc", None)
        if rpc is not None:
            self.wiring.main.post(lambda: rpc.emit(event, payload))

    def _notify(self, title: str, body: str, icon: str) -> None:
        try:
            self.app.notify.push(title, body, icon=icon)
        except Exception:
            _log.exception("Notification \"%s\"", title)

    def _pages(self, names: list[str] | None = None, every: bool = True) -> list[str]:
        """Pages that should redraw: the list, Updates and the subpages of the named
        (every: of all installed) versions. The page only reloads on its own identifier."""
        out = list(PAGES)
        for n in list(names or []) + (list(self.names) if every else []):
            if BUILD_PAGE + n not in out:
                out.append(BUILD_PAGE + n)
        return out

    def _changed(self, names: list[str] | None = None) -> None:
        """After every change: have proton.changed and the open settings pages redrawn.
        Directly as settings.changed (not via the tree: it would pull the update marker
        for every "system.*" page, and that reads ostree)."""
        self._emit("proton.changed", {})
        for page in self._pages(names):
            self._emit("settings.changed", {"page": page})

    def job_views(self) -> list[dict]:
        """Jobs for sys.state.store_jobs (Downloads in the Control Center)."""
        with self.lock:
            jobs = ([self.current] if self.current else []) + list(self.queue)
        out = []
        for job in jobs:
            view = {"store": STORE, "id": job["name"], "title": job["label"], "kind": job["action"],
                    "state": STATES.get(job["phase"], "queued"), "text": PHASES.get(job["phase"], "Waiting"),
                    "percent": job["percent"]}
            if job["total"]:
                view.update(done=job["done"], total=job["total"])
            out.append(view)
        return out

    def _view(self, force: bool = False) -> None:
        now = self.clock()
        if not force and now - self._last_view < VIEW_S:
            return
        self._last_view = now
        self.wiring.main.post(self._publish_jobs)
        with self.lock:
            names = [j["name"] for j in ([self.current] if self.current else []) + self.queue]
        for page in self._pages(names, every=False):
            self._emit("settings.changed", {"page": page})

    def _publish_jobs(self) -> None:
        """Main loop: via the store's collection point (wiring_store.publish_jobs), otherwise directly."""
        views = self.job_views()
        collect = getattr(self.wiring, "store_publish_jobs", None)
        if callable(collect):
            collect({STORE}, views)
            return
        state = self.app.state
        others = [j for j in (state.value("store_jobs") or []) if j.get("store") != STORE] \
            if hasattr(state, "value") else []
        state.update(store_jobs=others + views)

    def _caches_stale(self) -> None:
        """Have the per-game selection and "Automatic" re-read (wiring_settings)."""
        p = getattr(self.wiring, "settings_part", None)
        if p is not None:
            p.proton_cache = None
            p.proton_builds_at = -1e9

    # ------------------------------------------------------------ Interface (contract with L, W)
    def repair(self, name: str, origin: str = "settings") -> dict:
        """Trigger a repair. {ok, message, queued}; returns immediately."""
        name = str(name or "")
        label = proton_repair.label(name)
        compat = self.compat_dir()
        if not proton_repair.valid_name(name) or not compat:
            return {"ok": False, "message": "This Proton version doesn't exist.", "queued": False}
        if not os.path.isdir(os.path.join(compat, name)):
            return {"ok": False, "message": "%s isn't installed." % _quote(label), "queued": False}
        if proton_repair.source_for(name) is None:
            return {"ok": False, "message": "No source is known for %s; it can't be downloaded again." % _quote(label),
                    "queued": False}
        return self._enqueue(name, "repair", origin)[0]

    def install(self, name: str, origin: str = "settings") -> dict:
        """Install a version from our own list (available). {ok, message, queued}."""
        name = str(name or "")
        label = proton_repair.label(name)
        compat = self.compat_dir()
        if not proton_repair.valid_name(name) or not compat:
            return {"ok": False, "message": "This Proton version doesn't exist.", "queued": False}
        if os.path.lexists(os.path.join(compat, name)):
            return {"ok": False, "message": "%s is already installed." % _quote(label), "queued": False}
        with self.lock:
            item = next((dict(i) for i in self.catalog_state["items"] if i.get("name") == name), None)
        if item is None:
            return {"ok": False, "message": "%s isn't in the list of available versions. Search again." % _quote(label),
                    "queued": False}
        # Origin only as it matches the catalog: URLs rebuilt from repo, tag and file (E102),
        # never the ones from the API response or the cache
        source = proton_repair.trusted_source(item)
        if source is None:
            _log.warning("Proton list: %s does not match the catalog and is not downloaded", name)
            return {"ok": False, "message": "%s doesn't match the catalog and won't be downloaded. Search again." % _quote(label),
                    "queued": False}
        return self._enqueue(name, "install", origin, source=source)[0]

    def install_wait(self, name: str, progress: Callable[[int], None], size: int = 0) -> str:
        """For the Updates row "Update Proton-CachyOS" (UpdateWatch, worker thread): the same
        queue, waits until the end. Does not report by itself (the UpdateWatch does).
        Returns the folder; raises ValueError with a German sentence."""
        source = proton_repair.source_for(str(name or ""))
        if source is None:
            raise ValueError("No source is known for %s." % name)
        source["size"] = int(size or 0)
        result, job, _new = self._enqueue(name, "install", "updates", source=source, quiet=True, progress=progress)
        if job is None:
            raise ValueError(result["message"])
        job["event"].wait()
        done = job["result"] or {}
        if done.get("ok") or done.get("code") == "exists":
            return os.path.join(self.compat_dir(), name)
        raise ValueError(str(done.get("message") or GENERIC))

    def cancel(self, name: str | None = None) -> dict:
        """Cancel the running job (or the one for name). {ok, message}."""
        with self.lock:
            job = self._job_for(name) if name else (self.current or (self.queue[0] if self.queue else None))
            if job is None:
                return {"ok": False, "message": "No Proton job is running."}
            if job is self.current:
                job["stop"].set()
                return {"ok": True, "message": "Canceling %s …" % _quote(job["label"])}
            self.queue.remove(job)
        self._finish(job, {"ok": False, "code": "stopped", "message": "Canceled before it started."})
        return {"ok": True, "message": "%s won't be downloaded." % _quote(job["label"])}

    def running(self) -> dict | None:
        with self.lock:
            job = self.current
            return None if job is None else {"name": job["name"], "action": job["action"], "phase": job["phase"],
                                             "percent": job["percent"]}

    def pending(self) -> list[dict]:
        with self.lock:
            return [{"name": j["name"], "label": j["label"], "action": j["action"]} for j in self.queue]

    def busy(self) -> str | None:
        """For busy_checks and suspend (pattern UpdateWatch.busy_text). Jobs whose
        requester reports them itself (quiet, the Updates row) are not counted twice here."""
        with self.lock:
            jobs = [j for j in ([self.current] if self.current else []) + self.queue if not j["quiet"]]
        if not jobs:
            return None
        job = jobs[0]
        if job is self.current:
            return "%s %s (%d %%)." % (job["label"], DOING[job["action"]], job["percent"])
        return "%s is waiting to load." % job["label"]

    def on_damaged(self, name: str, tool_dir: str, result: dict) -> bool:
        """launch.proton.PROTON_DAMAGED (E101): found damaged during a real run. Trigger the repair
        (never twice) and return immediately; never raises. result["note"] ("This time the game starts
        with ...") goes into the notification, even if the repair already ran (otherwise the game would start
        silently with a different version). Returns True if a repair is pending or running: only then
        does the start say "is being downloaded again" (contract with launch/proton.py)."""
        try:
            name = str(name or "")
            compat = self.compat_dir()
            real = os.path.realpath(str(tool_dir or ""))
            if not proton_repair.valid_name(name) or not compat or os.path.basename(real) != name \
                    or os.path.dirname(real) != compat:
                _log.info("Proton damaged, but not in compatibilitytools.d: %s", name)
                return False
            self.damaged.add(name)
            label = proton_repair.label(name)
            result = result if isinstance(result, dict) else {}
            reason = str(result.get("reason") or "")
            alt = str(result.get("alternative") or "")
            note = str(result.get("note") or "")
            if not self.net_ok:
                _log.info("Test mode without network dummy: %s is not downloaded again", name)
                return False
            if proton_repair.source_for(name) is None:
                self._notify_damaged(name, alt, "%s is damaged" % label, " ".join(x for x in (
                    reason, "No source is known for this version; you can remove it under %s." % WHERE,
                    note) if x), "warn")
                return False
            _res, job, new = self._enqueue(name, "repair", "launch")
            if job is None:                       # Home is ending, being removed, other job for the name
                return False
            if new:
                self._notify_damaged(name, alt, "%s is damaged and is being downloaded again" % label,
                                     " ".join(x for x in (note, "You can see the progress in Downloads.") if x),
                                     "update", force=True)
            elif alt:
                self._notify_damaged(name, alt, "This time with %s" % proton_repair.label(alt),
                                     " ".join(x for x in ("%s is being downloaded again." % label, note) if x), "update")
            return True
        except Exception:
            _log.exception("Report damaged Proton")
            return False

    def _notify_damaged(self, name: str, alt: str, title: str, body: str, icon: str, force: bool = False) -> None:
        """Notification about a damaged build, but not twice within NOTE_REPEAT_S with the same
        fallback version (a prefix takeover calls the hook twice for one start)."""
        now = self.clock()
        with self.lock:
            last = self.noted.get(name)
            if not force and last is not None and last[0] == alt and now - last[1] < NOTE_REPEAT_S:
                return
            self.noted[name] = (alt, now)
        self._notify(title, body, icon)

    # ------------------------------------------------------------ after the start
    def after_app(self, running: Any, what: str) -> None:
        """procs.on_change (main loop): when a Steam game ends, check all builds after STEAM_RECHECK_S."""
        if what != "exited" or self.closed or not str(getattr(running, "entry_id", "") or "").startswith("steam:"):
            return

        def later() -> None:
            time.sleep(self.recheck_delay)
            if not self.closed:
                self.startup(recheck=True)
        try:
            self.start_thread(later)
        except Exception:
            _log.exception("Check Proton after Steam game")

    def startup(self, recheck: bool = False) -> None:
        """Worker thread after the ready signal (see module header). recheck: after a Steam game; then
        damage that was already reported is not announced again as a notification."""
        compat = self.compat_dir()
        if not compat or not os.path.isdir(compat):
            return
        # Only while no job is creating a staging folder (staging_lock): otherwise this would remove a fresh one in the gap
        # between mkdir and flock. If one is running, it cleans up itself beforehand (_run)
        if self.staging_lock.acquire(blocking=False):
            try:
                gone = proton_repair.cleanup_staging(compat)
                if gone:
                    _log.info("Proton: staging folders of aborted runs removed: %s", ", ".join(gone))
            except Exception:
                _log.exception("Proton clean up staging folders")
            finally:
                self.staging_lock.release()
        mdir = proton_repair.manifest_dir()
        try:
            entries = proton_repair.installed(compat, mdir)
        except Exception:
            _log.exception("Check Proton versions")
            return
        self.names = [e["name"] for e in entries]
        known = set(self.damaged) if recheck else set()
        made = 0
        for e in entries:
            path = os.path.join(compat, e["name"])
            if not e["ok"]:
                # like the launcher (proton.is_damaged): only a real finding is damage, a foreign layout
                # without files/lib/wine is not
                if e.get("method") in ("manifest", "timestamp") and e.get("files", 0) > 0:
                    self._damaged_at_start(e, path, told=e["name"] in known)
                else:
                    _log.info("Proton %s cannot be checked: %s", e["name"], e.get("reason"))
                continue
            self._protect_own(e["name"], path, mdir)
            if e["manifest"] or e["method"] != "timestamp":
                continue
            try:
                # once only, only with no newer files at all (a manifest would cement damage) and
                # only while nobody uses the folder
                res = proton_repair.check(path, mdir)
                if res["ok"] and res["files"] == 0 and not self.in_use(path):
                    proton_repair.make_manifest(path, mdir)
                    made += 1
                    _log.info("Proton manifest created: %s", e["name"])
            except Exception:
                _log.exception("Proton manifest for %s", e["name"])
        if made or self.damaged:
            self._changed()

    def _protect_own(self, name: str, path: str, mdir: str) -> None:
        """2026-10-28: keep own, intact versions (installed or repaired by Vorbis OS) write-protected,
        so that Steam or another Proton does not overwrite them via a prefix (proton_repair.protect)."""
        try:
            if not proton_repair.is_own(path, mdir, proton_repair.backup_dir()):
                return
            count = proton_repair.protect(path)
            if count:
                _log.info("Proton %s: %d files write-protected", name, count)
        except Exception:
            _log.exception("Write protection for Proton %s", name)

    def _damaged_at_start(self, e: dict, path: str, told: bool = False) -> None:
        """told: already reported (check after a Steam game); then only report a new repair."""
        name, label = e["name"], e["label"]
        self.damaged.add(name)
        _log.warning("Proton damaged: %s (%s)", name, e.get("reason"))
        if not self.net_ok:
            return                              # test mode without network dummy: log only
        reason = str(e.get("reason") or "")
        if proton_repair.source_for(name) is None:
            if not told:
                self._notify("%s is damaged" % label,
                             (reason + " No source is known for this version; you can remove it in %s."
                              % WHERE).strip(), "warn")
            return
        try:
            used = bool(self.in_use(path))
        except Exception:  # noqa: BLE001  (doubt = in use)
            used = True
        if used:
            if not told:
                self._notify("%s is damaged" % label,
                             "The version is in use right now. You can repair it afterwards under %s." % WHERE, "warn")
            return
        _res, _job, new = self._enqueue(name, "repair", "start")
        if new:
            self._notify("%s is damaged and is being downloaded again" % label,
                         "You can see the progress in Downloads.", "update")

    # ------------------------------------------------------------ for the "Proton versions" page
    def summary(self) -> dict:
        """Fast (listdir only): {installed, damaged, job} for the row under Updates."""
        compat = self.compat_dir()
        try:
            names = [n for n in os.listdir(compat) if not n.startswith(".") and not n.startswith("vorbis-")
                     and os.path.isfile(os.path.join(compat, n, "proton"))] if compat else []
        except OSError:
            names = []
        return {"installed": len(names), "damaged": len(self.damaged & set(names)), "job": self.running()}

    def overview(self) -> dict:
        """Everything for the page (worker thread; reads the folders, ~10 ms per build). Sizes and list
        of available versions come from the cache and are reloaded in the background;
        settings.changed follows afterwards."""
        compat = self.compat_dir()
        mdir = proton_repair.manifest_dir()
        entries = proton_repair.installed(compat, mdir) if compat else []
        # per family in catalog order, newest first within it
        order = {c["family"]: i for i, c in enumerate(proton_repair.CATALOG)}
        entries.sort(key=lambda e: (order.get(e["family"], len(order)),
                                    tuple(-n for n in proton_repair.version_key(e["name"]))))
        self.names = [e["name"] for e in entries]
        self.damaged = {e["name"] for e in entries if not e["ok"]}
        sizes = self._sizes(compat, entries)
        out = []
        for e in entries:
            out.append(dict(e, size_bytes=sizes.get(e["name"]), source=proton_repair.source_for(e["name"]) is not None))
        with self.lock:
            job = self.current
            jobs = {j["name"]: {"name": j["name"], "label": j["label"], "action": j["action"], "phase": j["phase"],
                                "percent": j["percent"], "running": j is job}
                    for j in ([job] if job else []) + self.queue}
        return {"compat": compat, "installed": out, "jobs": jobs,
                "job": next((v for v in jobs.values() if v["running"]), None),
                "queue": [v for v in jobs.values() if not v["running"]],
                "catalog": self.catalog(compat), "show_em": self.show_em, "net": self.net_ok}

    def _families(self) -> tuple:
        return tuple(c["family"] for c in proton_repair.CATALOG
                     if c["listed"] or (self.show_em and c["family"] == "proton-em"))

    def catalog(self, compat: str | None = None) -> dict:
        """Available versions from the cache; re-reads in the background if necessary."""
        families = self._families()
        with self.lock:
            st = self.catalog_state
            need = not st["loading"] and (not st["fetched"] or st["families"] != families
                                          or self.clock() - st["at"] > CATALOG_REREAD_S)
            if need:
                st["loading"] = True
            snap = dict(st, items=[dict(i) for i in st["items"]])
        if need:
            self._fetch_later(families, proton_repair.TTL_S)
            with self.lock:
                snap = dict(self.catalog_state, items=[dict(i) for i in self.catalog_state["items"]])
        compat = self.compat_dir() if compat is None else compat
        for it in snap["items"]:
            it["installed"] = bool(compat) and os.path.isdir(os.path.join(compat, str(it.get("name") or "")))
        return snap

    def _fetch_later(self, families: tuple, ttl: float) -> None:
        try:
            self.wiring._bg(self._fetch, families, ttl)
        except Exception:
            _log.exception("Proton list reload")
            with self.lock:
                self.catalog_state["loading"] = False

    def _fetch(self, families: tuple, ttl: float) -> None:
        """Worker thread: available(status=True) via the GitHub API (cached for 6 h)."""
        try:
            got = proton_repair.available(family=list(families), limit=CATALOG_LIMIT, get=self.get,
                                          cache_dir=proton_repair.cache_root(), ttl=ttl,
                                          compat_dir=self.compat_dir() or None, status=True, arch=self.arch)
        except Exception as e:  # noqa: BLE001
            _log.warning("Proton list: %s", e)
            got = {"items": [], "error": getattr(e, "message", "") or "Couldn't read the list.", "checked_at": 0.0}
        with self.lock:
            self.catalog_state.update(items=list(got.get("items") or []), error=str(got.get("error") or ""),
                                      checked_at=float(got.get("checked_at") or 0.0), loading=False, fetched=True,
                                      families=families, at=self.clock())
        self._changed()

    def refresh(self) -> dict:
        """\"Search again\": go to GitHub, bypassing the cache (ttl 0)."""
        with self.lock:
            if self.catalog_state["loading"]:
                return {"ok": True, "message": "A search is already running."}
            self.catalog_state["loading"] = True
        self._fetch_later(self._families(), 0.0)
        return {"ok": True, "message": "Checking for new versions…"}

    def set_show_em(self, on: bool) -> None:
        self.show_em = bool(on)
        self._changed()

    def _sizes(self, compat: str, entries: list[dict]) -> dict:
        """Measured disk usage per build; missing values are measured by a worker thread (then settings.changed).
        Valid per (inode, mtime) of the folder; whatever could not be measured stays None and is not retried on
        every redraw (otherwise the page would redraw endlessly)."""
        out, missing = {}, []
        for e in entries:
            try:
                st = os.lstat(os.path.join(compat, e["name"]))
            except OSError:
                continue
            key = (st.st_ino, st.st_mtime_ns)
            hit = self.sizes.get(e["name"])
            if hit is not None and hit[0] == key:
                if hit[1] is not None:
                    out[e["name"]] = hit[1]
            else:
                missing.append((e["name"], key))
        with self.lock:
            start = bool(missing) and not self.sizing
            if start:
                self.sizing = True
        if start:
            try:
                self.wiring._bg(self._measure, compat, missing)
            except Exception:
                _log.exception("Proton sizes")
                with self.lock:
                    self.sizing = False
        return out

    def _measure(self, compat: str, missing: list[tuple]) -> None:
        """Worker thread: disk usage of the missing builds (installed(quick=False), ~0.1-1 s per build)."""
        got: dict[str, int] = {}
        try:
            for e in proton_repair.installed(compat, proton_repair.manifest_dir(), quick=False):
                if e.get("size_bytes") is not None:
                    got[e["name"]] = int(e["size_bytes"])
        except Exception:
            _log.exception("Proton sizes")
        finally:
            for name, key in missing:
                self.sizes[name] = (key, got.get(name))
            with self.lock:
                self.sizing = False
        if got:
            self._changed()

    def check(self, name: str) -> dict:
        compat = self.compat_dir()
        if not proton_repair.valid_name(name) or not compat:
            return {"ok": False, "reason": "This Proton version doesn't exist."}
        return proton_repair.check(os.path.join(compat, name), proton_repair.manifest_dir())

    def _games_using(self, name: str, path: str) -> list[str] | None:
        """Titles of the games for which exactly this version is set explicitly (option "proton").
        None = the library could not be read (doubt means in use)."""
        titles = []
        try:
            entries = list(self.app.library.entries() or [])
        except Exception:
            _log.exception("Read library")
            return None
        real = os.path.realpath(path)
        for entry in entries:
            try:
                value = str(entry.option("proton") or "").strip()
            except Exception:  # noqa: BLE001
                continue
            if value and (value == name or (os.path.isabs(value) and os.path.realpath(value) == real)):
                titles.append(str(getattr(entry, "title", "") or entry.id))
        return titles

    def _steam_using(self, name: str, path: str) -> str:
        """Sentence if Aurelia itself assigns this version (its config: the default for all games or a game's own), otherwise "". The Steam
        client is not read: it does not run the games."""
        from .library import aurelia
        label = _quote(proton_repair.label(name))
        names = {name} | set(_tool_names(path))
        mapping = aurelia.compat_tools()
        apps = sorted(a for a, tool in mapping.items() if tool in names)
        if 0 in apps:
            return "Aurelia uses %s as the default for all games. Change that first (Settings › Games)." % label
        if apps:
            return "Aurelia uses %s for %s. Change them first." % (label, "1 game" if len(apps) == 1 else "%d games" % len(apps))
        return ""

    def can_remove(self, name: str) -> str:
        """"" or the sentence explaining why this version may not be removed right now (worker thread)."""
        label = _quote(proton_repair.label(name))
        compat = self.compat_dir()
        if not proton_repair.valid_name(name) or not compat:
            return "This Proton version doesn't exist."
        with self.lock:
            if self._job_for(name) is not None or name in self.removing:
                return "A job is running for %s. Wait until it's done." % label
        entries = proton_repair.installed(compat, proton_repair.manifest_dir())
        me = next((e for e in entries if e["name"] == name), None)
        if me is None:
            return "%s isn't installed." % label
        path = os.path.join(compat, name)
        wanted = str(self.wiring.config.get("games.proton", "") or "").strip()
        if wanted and (wanted == name or (os.path.isabs(wanted) and os.path.realpath(wanted) == os.path.realpath(path))):
            return ("%s is your default Proton. Set a different default first (or Automatic), then you can remove it." % label)
        fixed = self._games_using(name, path)
        if fixed is None:
            return "Can't check right now which games use %s. Try again in a moment." % label
        steam = self._steam_using(name, path)
        if steam:
            return steam
        if fixed:
            shown = ", ".join(_quote(t) for t in fixed[:3]) + (" and %d more" % (len(fixed) - 3) if len(fixed) > 3 else "")
            return "%s is pinned for %s. Switch the game to a different version first." % (label, shown)
        if me["ok"] and not any(e["ok"] for e in entries if e["name"] != name):
            return "%s is the only intact Proton version. Without it, no Windows games will start." % label
        try:
            used = bool(self.in_use(path))
        except Exception:  # noqa: BLE001  (doubt = in use)
            used = True
        if used:
            return "%s is in use (a game or Wine is still running). Quit it first." % label
        return ""

    def remove(self, name: str) -> dict:
        """Remove = move to the system trash (E102), only via trash.to_xdg_trash: realpath
        directly in compatibilitytools.d, no symlink, no mount point, not in use, never the
        last intact build, never the default, never one that a console game or Steam itself
        (CompatToolMapping) uses explicitly; when in doubt, not. Worker thread. {ok, message}."""
        from . import xdgtrash
        from .installer import trash
        name = str(name or "")
        why = self.can_remove(name)
        if why:
            return {"ok": False, "message": why}
        label = _quote(proton_repair.label(name))
        with self.lock:
            if self._job_for(name) is not None or name in self.removing:
                return {"ok": False, "message": "A job is running for %s. Wait until it's done." % label}
            self.removing.add(name)
        try:
            result = trash.to_xdg_trash(os.path.join(self.compat_dir(), name), xdgtrash.home_trash())
        finally:
            with self.lock:
                self.removing.discard(name)
        if not result.get("ok"):
            _log.warning("Proton remove %s: %s", name, result.get("code"))
            return {"ok": False, "message": str(result.get("message") or GENERIC)}
        _log.info("Proton moved to trash: %s -> %s", name, result.get("path"))
        self.sizes.pop(name, None)
        self.damaged.discard(name)
        self._caches_stale()
        self._changed([name])
        return {"ok": True, "message": "%s is now in the Trash. You can restore it in File Explorer under Trash." % label}

    def set_default(self, name: str) -> dict:
        """Set the default Proton: the single key games.proton (E22); "" = Automatic."""
        from .settings import games
        name = "" if name is None else str(name)
        if name:
            label = _quote(proton_repair.label(name))
            dirs = [self.compat_dir()] if self.compat_dir() else []
            if not proton_repair.valid_name(name) or not any(b["id"] == name for b in games.list_proton_builds(dirs)):
                return {"ok": False, "message": "This Proton version no longer exists."}
            if not self.check(name).get("ok"):
                return {"ok": False, "message": "%s is damaged. Repair it first." % label}
        self.wiring.config.set("games.proton", name)
        self._caches_stale()
        self._changed([name] if name else None)
        if name:
            return {"ok": True, "message": "%s is now your default Proton." % _quote(proton_repair.label(name))}
        return {"ok": True, "message": "Default Proton: Automatic."}

    # ------------------------------------------------------------ End
    def stop(self) -> None:
        """shutdown_hooks: cancel the running job (proton_repair cleans up its staging folder
        itself; whatever a hard exit leaves behind is taken care of by cleanup_staging on the next start)."""
        with self.lock:
            self.closed = True
            current, waiting = self.current, list(self.queue)
            self.queue.clear()
        if current is not None:
            current["stop"].set()
        for job in waiting:
            job["result"] = {"ok": False, "code": "stopped", "message": "Home closed before it could run."}
            job["event"].set()
        try:
            from .launch import proton
            if getattr(getattr(proton, "PROTON_DAMAGED", None), "__self__", None) is self:
                proton.PROTON_DAMAGED = None
        except Exception:
            _log.exception("Proton release hook")


def _tool_names(path: str) -> list[str]:
    """Internal names from compatibilitytool.vdf (this is what Steam calls the tool in CompatToolMapping; usually
    the same as the folder name)."""
    try:
        with open(os.path.join(path, "compatibilitytool.vdf"), encoding="utf-8", errors="replace") as fh:
            text = fh.read(65536)
    except OSError:
        return []
    m = re.search(r'"compat_tools"\s*\{\s*"([^"]{1,128})"', text)
    return [m.group(1)] if m else []


def extend(wiring: Any) -> None:
    jobs = ProtonJobs(wiring)
    wiring.proton_jobs = jobs
    # Launcher hook (E101, contract with launch/proton.py): only called on a real start
    from .launch import proton
    proton.PROTON_DAMAGED = jobs.on_damaged
    # Cross under Downloads: store.cancel {store: "proton", id: <folder name>} (routes of the store part)
    routes = getattr(wiring, "store_routes", None)
    if isinstance(routes, dict) and isinstance(routes.get("store.cancel"), dict):
        routes["store.cancel"][STORE] = lambda params: jobs.cancel(str((params or {}).get("id") or "") or None)
    procs_on = getattr(getattr(wiring.app, "procs", None), "on_change", None)
    if callable(procs_on):
        procs_on(jobs.after_app)                # check after every Steam game (E57, compatdata/0)
    wiring.busy_checks.append(jobs.busy)
    wiring.shutdown_hooks.append(jobs.stop)
    wiring.after_ready.append(lambda: jobs.start_thread(jobs.startup))
