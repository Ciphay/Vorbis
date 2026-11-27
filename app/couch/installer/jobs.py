"""JobManager: runs installation jobs one after another.

  * One job at a time, others wait.
  * Each job runs as its own subprocess (extract.py) in its own process group. Cancelling
    sends SIGTERM only to that group; the worker then cleans up after itself. If it does not answer within 10 s,
    SIGKILL follows to the same group and the JobManager cleans up the staging folder.
  * The worker spares a running game (E30): disk priority "idle" (ionice, if available),
    nice 10, 7z with at most eight threads.
  * Events go through the plugged-in callback emit(event, payload):
        "install.progress" {jobId, percent, file, state, title, elapsed}  at most 4 per second
        "install.done"     {jobId, ok, entry?, entryId?, message, state}
  * Job state is kept in <state_dir>/install-jobs.json (without passwords).
  * startup(): remove orphaned staging folders (only via trash.remove_staging), report interrupted
    jobs as "cancelled".

States of a job: "queued" → "running" → "finishing" → "done" | "needs-choice" | "failed" |
"cancelled". "needs-choice": The game is at the destination, but the launch file is not unambiguous;
only set_exe() creates the library entry.

E114, installers (Inno Setup, NSIS, MSI): state "installing" between unpacking (or
right after "running" for a setup.exe as a file) and completion. The installer runs invisibly
via Proton in the prefix of the future entry ("local:<entry_uuid>"; command start and environment come from
setup_env of the wiring, as with GOG and itch.io) into a freshly created game folder with a marker,
in its own process group. Cancel: SIGTERM to this group, SIGKILL after KILL_AFTER. Time limits:
SETUP_TIMEOUT in total, SETUP_IDLE without any work in the process tree (waiting for input), plus the
space watchdog as with extraction. Afterwards the launch file as with the archive game (extract.start_candidates).
If it fails or ends early, the started game folder goes to the trash (reversible), the
staging folder is removed (trash.remove_staging) and the prefix of the never-registered game is removed via
discard_prefix. In test mode only a dummy starts (proc.manager.test_mode_allows).

The JobManager itself does not hang on the GLib loop. Background work and callbacks run via
the plugged-in scheduler (scheduler.run_in_thread, scheduler.call_soon).
"""
from __future__ import annotations

import json
import os
import selectors
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time
import uuid
from typing import Any, Callable

from .. import jsontext
from . import InstallError, ThreadScheduler, games_root as cfg_games_root, human_size, reserve_bytes as cfg_reserve_bytes
from . import extract, probe, setupexe, trash

JOBS_FILE = "install-jobs.json"
LOG_FILE = "installer.log"
SETUP_LOG = "setup-run.log"      # output of the installers when setup_env gives no location
PROGRESS_MIN_INTERVAL = 0.25     # at most 4 progress events per second
KILL_AFTER = 10.0                # seconds between SIGTERM and SIGKILL to the worker's group
KEEP_FINISHED = 20               # this many finished jobs stay in the list
ACTIVE = ("queued", "running", "finishing", "installing")
MSG_INTERRUPTED = "The installation was interrupted because the console quit."

# E114: time limits of the silent run. Three hours in total, as with GOG (wiring_store): large games
# (100 GB and more, LZMA) need over an hour on a slow USB disk. An installer that shows a window anyway
# and waits does no computing and writes nothing: after SETUP_IDLE without noticeable work
# in the whole process tree it is terminated. Noticeable means, per measurement window (SETUP_SAMPLE seconds), more than
# SETUP_BUSY_CPU of one core in CPU time (1 s per 30 s) or SETUP_BUSY_IO bytes per second read or
# written, or a new or ended process; an unpacking installer is far above that;
# a waiting window (Wine idle) is far below.
SETUP_TIMEOUT = 3 * 3600.0
SETUP_IDLE = 15 * 60.0
SETUP_SAMPLE = 30.0
SETUP_BUSY_CPU = 1 / 30
SETUP_BUSY_IO = 32 * 1024
SPACE_SAMPLE = 3.0               # space watchdog as with extraction (extract.WATCH_INTERVAL)
MSG_SETUP_TRASHED = "The partly installed game folder is in the trash."
MSG_NO_PROTON = "Proton isn't ready right now. Try again in a moment."
MSG_SETUP_RC = "The installer didn't finish (exit code %s)."
# The numbers in the sentences belong to SETUP_TIMEOUT and SETUP_IDLE (only tests set shorter limits)
MSG_SETUP_TIMEOUT = "The installer hadn't finished after three hours and was stopped."
MSG_SETUP_IDLE = ("The installer seems to be waiting for input (no activity for 15 minutes) and was stopped. It "
                  "can't be installed silently like this.")
MSG_SETUP_EMPTY = "The installer finished, but there's no program in the game folder."
MSG_SETUP_SPACE = ("The games location is running out of space (less than %s free). The installation was cancelled.")
MSG_SETUP_START = "The installer couldn't be started (is umu-run missing?)."
MSG_PLAN_CHANGED = "The file has changed since it was checked. Please check it again."


def io_idle_prefix() -> list:
    """Command start that gives a process the disk priority "idle" (E30: the disk belongs
    first to the running game). Empty if ionice does not exist on this system.

    -t: If setting fails (filesystem or kernel without support), the command runs anyway."""
    path = shutil.which("ionice")
    return [path, "-t", "-c", "3"] if path else []


def default_worker_argv() -> list:
    """Command of the worker: isolated Python (-I), without writing bytecode next to the sources (-B),
    with disk priority "idle". The worker sets nice 10 itself (extract.main); both are inherited
    by bubblewrap and 7z/unrar. ionice replaces itself with the command: the PID remains the worker's."""
    return io_idle_prefix() + [sys.executable, "-I", "-B",
                               os.path.join(os.path.dirname(os.path.realpath(__file__)), "extract.py")]


def tree_activity(pid: int, proc_root: str = "/proc") -> tuple:
    """(CPU time in ticks, bytes read plus written, PIDs) of the process pid and all its
    descendants (E114: watches over the silent installer). Read-only (/proc)."""
    parents, ticks = {}, {}
    try:
        names = os.listdir(proc_root)
    except OSError:
        return 0, 0, frozenset()
    for name in names:
        if not name.isdigit():
            continue
        try:
            with open(os.path.join(proc_root, name, "stat"), encoding="ascii", errors="replace") as fh:
                fields = fh.read().rsplit(")", 1)[1].split()
            parents[int(name)] = int(fields[1])
            ticks[int(name)] = int(fields[11]) + int(fields[12])      # utime + stime
        except (OSError, IndexError, ValueError):
            continue
    children: dict = {}
    for child, parent in parents.items():
        children.setdefault(parent, []).append(child)
    tree, todo = set(), [pid]
    while todo:
        current = todo.pop()
        if current in tree or current not in parents:
            continue
        tree.add(current)
        todo.extend(children.get(current, ()))
    io = 0
    for member in tree:
        try:
            with open(os.path.join(proc_root, str(member), "io"), encoding="ascii") as fh:
                io += sum(int(line.split()[1]) for line in fh if line.startswith(("rchar:", "wchar:")))
        except (OSError, IndexError, ValueError):
            continue                     # foreign or just-ended processes: not readable
    return sum(ticks[m] for m in tree), io, frozenset(tree)


def setup_refusal(argv0: str, env: dict) -> str | None:
    """In test mode no real installer starts: only dummies (like the AppManager,
    proc.manager.test_mode_allows). Returns: German reason or None."""
    from .. import paths
    if not paths.test_mode():
        return None
    found = argv0 if os.sep in argv0 else shutil.which(argv0, path=(env or {}).get("PATH") or os.defpath)
    if not found:
        return None                      # does not exist: Popen fails, nothing runs
    from ..proc.manager import test_mode_allows
    if test_mode_allows(found):
        return None
    return "Test mode: a real installer (%s) doesn't start here." % os.path.basename(found)


def make_executable(install_dir: str, rel: str) -> None:
    """Sets the execute permission on the launch file of a Linux game (zip often loses it)."""
    clean = extract.verify_start_file(install_dir, rel)
    if not clean:
        return
    fd = os.open(os.path.join(os.path.realpath(install_dir), clean), os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        st = os.fstat(fd)
        if stat.S_ISREG(st.st_mode):
            os.fchmod(fd, stat.S_IMODE(st.st_mode) | 0o100 | ((st.st_mode & 0o044) >> 2))
    finally:
        os.close(fd)


class JobManager:
    def __init__(self, *, config, state_dir: str, emit: Callable[[str, dict], None],
                 add_local: Callable[[dict], None], scheduler=None, rom_dirs: Callable[[], dict] | None = None,
                 tools: dict | None = None, worker_argv: list | None = None, version: str = "",
                 clock: Callable[[], float] = time.time, setup_env: Callable[..., dict] | None = None,
                 discard_prefix: Callable[[str], None] | None = None, setup_limits: dict | None = None):
        """Only creates fields and does not touch the disk (fast).

        config: settings (get). state_dir: folder for install-jobs.json and installer.log.
        emit(event, payload), add_local(entry_dict): callbacks, run via scheduler.call_soon.
        scheduler: object with call_soon(fn, *args) and run_in_thread(fn, *args); default ThreadScheduler.
        rom_dirs: liefert {"switch": ordner, "wiiu": ordner}; Vorgabe probe.default_rom_dirs.
        tools, worker_argv: for tests only (tool dummies, own worker command).
        E114: setup_env(entry_id, title, installer) -> {"argv": [umu-run …], "env": {…}, "log"?: path} for the
        silent run of an installer in the prefix of this entry; raises InstallError with a German
        sentence. Without setup_env, installers fail with MSG_NO_PROTON. discard_prefix(entry_id):
        remove the prefix of a never-registered game (after cancel or failure). setup_limits: {"timeout",
        "idle", "sample", "space"} in seconds, for tests only."""
        self._config = config
        self._state_dir = state_dir
        self._emit_cb = emit
        self._add_local = add_local
        self._scheduler = scheduler or ThreadScheduler()
        self._rom_dirs = rom_dirs or probe.default_rom_dirs
        self._tools = tools
        self._worker_argv = list(worker_argv) if worker_argv else default_worker_argv()
        self._version = version
        self._clock = clock
        self._setup_env = setup_env
        self._discard_prefix = discard_prefix
        limits = dict(setup_limits or {})
        self._setup_timeout = float(limits.get("timeout", SETUP_TIMEOUT))
        self._setup_idle = float(limits.get("idle", SETUP_IDLE))
        self._setup_sample = float(limits.get("sample", SETUP_SAMPLE))
        self._space_sample = float(limits.get("space", SPACE_SAMPLE))
        self.proc_root = "/proc"                  # for the installer's activity (tests: made-up /proc)
        self._lock = threading.RLock()            # protects all following fields
        self._jobs: dict[str, dict] = {}
        self._queue: list[str] = []
        self._active: str | None = None
        self._procs: dict[str, subprocess.Popen] = {}
        self._passwords: dict[str, str] = {}      # in memory only, never on disk
        self._emitted: dict[str, tuple] = {}      # je Auftrag: (zeitpunkt, zuletzt gemeldeter Stand)
        self._loaded = False                      # install-jobs.json already read in?
        self._startup_lock = threading.Lock()
        self._startup_result: dict | None = None

    # ------------------------------------------------------------ public

    def start(self, plan: dict, choices: dict | None = None) -> str:
        """Queues a job. Fast (a few lstat calls, writes one small file). Returns: job ID.

        plan: the plan from probe() (needed: archive, kind, system, rom_layout, rom_items, title, candidates).
        choices: {"title"?, "folder"?, "exe"?, "password"?}. The worker re-checks the archive itself.
        Raises InstallError (code e.g. "target-exists" with extra["suggestion"], "no-target", "unsupported")."""
        choices = choices or {}
        if not isinstance(plan, dict) or not isinstance(plan.get("archive"), str) or not isinstance(choices, dict):
            raise InstallError("bad-plan", "The install plan is invalid.")
        archive = plan["archive"]
        if not os.path.isabs(archive) or not os.path.isfile(archive):
            raise InstallError("not-found", "The archive wasn't found.")
        games_root = cfg_games_root(self._config)
        problem = probe.check_games_root(games_root)
        if problem:
            raise InstallError("no-target", problem)
        title = str(choices.get("title") or plan.get("title") or probe.clean_name(os.path.basename(archive))).strip() or "game"
        content = {"kind": plan.get("kind"), "system": plan.get("system"), "rom_layout": plan.get("rom_layout"),
                   "rom_items": [i for i in (plan.get("rom_items") or []) if isinstance(i, str)], "title": title}
        rom_dirs = dict(self._rom_dirs() or {})
        folder = choices.get("folder") if isinstance(choices.get("folder"), str) and choices.get("folder") else title
        target = probe.resolve_target(content, folder, games_root, rom_dirs)
        if target["problem"]:
            raise InstallError(*target["problem"])
        if target["mode"] is None:
            raise InstallError("unsupported", str(plan.get("message") or "This archive can't be installed."))
        if target["exists"]:
            if target["mode"] == "rom-files":
                raise InstallError("target-exists", "There's already a file with this name in the ROM folder: %s." % ", ".join(target["existing"]))
            raise InstallError("target-exists", "There's already a folder “%s” in the games location." % target["name"],
                               suggestion=target["suggestion"])
        candidates = [{"archive_path": c.get("archive_path"), "path": c.get("path"), "score": c.get("score", 0)}
                      for c in (plan.get("candidates") or []) if isinstance(c, dict)][:12]
        password = choices.get("password") if isinstance(choices.get("password"), str) and choices.get("password") else None
        # E114: an installer as a file runs without an unpacker; decided from the file header, not from the plan
        setup = None
        if content["kind"] == "windows-installer":
            setup = "file" if probe.sniff(archive, deep=False) in ("exe", "ole") else "archive"
        with self._lock:
            self._ensure_loaded()
            for other in self._live_jobs():
                if other["archive"] == archive:
                    raise InstallError("already-queued", "This archive is already being installed.")
                if target["mode"] != "rom-files" and other.get("final_dir") == target["dir"]:
                    raise InstallError("already-queued", "An installation is already running for this folder.")
            job_id = "job-" + uuid.uuid4().hex[:12]
            job = {"id": job_id, "state": "queued", "percent": 0, "file": None, "message": "", "title": title,
                   "archive": archive, "kind": content["kind"], "platform": probe.PLATFORMS.get(content["kind"]),
                   "system": content["system"], "mode": target["mode"], "games_root": games_root,
                   "final_dir": target["dir"], "folder": target["name"], "token": uuid.uuid4().hex,
                   "entry_uuid": str(uuid.uuid4()), "wanted_exe": choices.get("exe") if isinstance(choices.get("exe"), str) else None,
                   "plan_candidates": candidates, "created": self._clock(), "started": None, "finished": None,
                   "staging": None, "staging_token": None, "setup": setup}
            self._jobs[job_id] = job
            self._queue.append(job_id)
            if password:
                self._passwords[job_id] = password
            self._save()
        self._progress(job, force=True)
        self._pump()
        return job_id

    def cancel(self, job_id: str) -> bool:
        """Cancels a job. Returns immediately; the result comes as "install.done".

        Waiting: is struck. Running: SIGTERM to the process group of the worker or of the
        Installationsprogramms (E114, Zustand "installing").
        "needs-choice": The fully unpacked folder goes to the trash (one rename, reversible).
        Returns: False if there was nothing to cancel."""
        with self._lock:
            self._ensure_loaded()
            job = self._jobs.get(job_id)
            if job is None:
                return False
            if job["state"] in ACTIVE and job not in self._live_jobs():
                self._close(job, "cancelled", MSG_INTERRUPTED)      # leftover from an earlier session
                return True
            if job["state"] == "queued":
                if job_id in self._queue:
                    self._queue.remove(job_id)
                self._passwords.pop(job_id, None)
                self._close(job, "cancelled", extract.MSG_CANCELLED)
                return True
            if job["state"] in ("running", "finishing", "installing"):
                job["cancel_requested"] = time.monotonic()
                self._signal_worker(job_id, signal.SIGTERM)
                return True
            if job["state"] != "needs-choice":
                return False
            result = trash.delete_install(self._entry_stub(job), cfg_games_root(self._config))
            if not result["ok"]:
                raise InstallError(result["code"], result["message"])
            job["trash_id"] = result["trash_id"]
            self._close(job, "cancelled", "The installation was discarded. The folder is in the Trash.")
            setup = bool(job.get("setup"))
        if setup:
            self._drop_prefix(job)           # outside the lock: asks the library
        return True

    def list(self) -> list:
        """All known jobs, oldest first. Fast (memory only).

        Je Auftrag: {id, jobId, title, percent, state, file, message, archive, kind, platform, system,
        created, finished, installDir, entryId, candidates (only for "needs-choice")}."""
        with self._lock:
            self._ensure_loaded()
            return [self._view(job) for job in sorted(self._jobs.values(), key=lambda j: j["created"])]

    def open_jobs(self) -> list:
        """Jobs that wait or run in this process, and all that are still waiting for the choice of the
        launch file (also from an earlier session). Fast. View like list().

        A job that was still running at the last end of the console does not belong here: that one is closed
        startup() as interrupted; until then nobody should show it as running."""
        with self._lock:
            self._ensure_loaded()
            live = {job["id"] for job in self._live_jobs()}
            return [self._view(job) for job in sorted(self._jobs.values(), key=lambda j: j["created"])
                    if job["id"] in live or job["state"] == "needs-choice"]

    def busy(self) -> bool:
        """Is a job waiting or running right now? (For the confirmation before shutting down.)"""
        with self._lock:
            return bool(self._live_jobs())

    def set_exe(self, job_id: str, path: str) -> dict:
        """Chooses the launch file of a job in the "needs-choice" state and completes it.

        path: relative to the game folder. Briefly blocking (reads the marker). Returns: the library entry.
        Afterwards "install.done" follows with ok=True."""
        with self._lock:
            self._ensure_loaded()
            job = self._jobs.get(job_id)
            if job is None or job["state"] != "needs-choice":
                raise InstallError("no-choice", "No executable is expected for this job.")
            exe = extract.verify_start_file(job["install_dir"], path)
            if exe is None:
                raise InstallError("bad-exe", "This file isn't in the game folder.")
            try:
                marker = trash.read_marker(job["install_dir"])
            except trash.Refuse as refuse:
                raise InstallError(refuse.code, refuse.message)
            if marker["token"] != job["token"]:
                raise InstallError("marker-mismatch", "The game folder no longer belongs to this job.")
            return self._complete(job, exe)

    def startup(self) -> dict:
        """Once at start: load the job list, report interrupted jobs, remove orphaned staging folders.

        Blocking (disk; removing can take long for large leftovers): call in a thread.
        Runs at most once; start() catches up on it before the first job.
        Returns: {"interrupted": [ids], "recovered": [ids], "removed": [paths], "refused": [{path, reason}], "skipped": [paths]}."""
        with self._startup_lock:
            if self._startup_result is not None:
                return self._startup_result
            result: dict[str, list] = {"interrupted": [], "recovered": [], "removed": [], "refused": [], "skipped": []}
            self._rotate_log()
            with self._lock:
                self._ensure_loaded()
                live = self._live_jobs()
                unfinished = [job for job in self._jobs.values() if job["state"] in ACTIVE and job not in live]
            for job in unfinished:
                if self._recover(job):
                    result["recovered"].append(job["id"])
                else:
                    if job.get("setup") and job.get("install_dir"):
                        # E114: a half-run installer leaves nothing usable behind
                        self._setup_discard(job)
                    with self._lock:
                        self._close(job, "cancelled", MSG_INTERRUPTED)
                    result["interrupted"].append(job["id"])
            games_root = cfg_games_root(self._config)
            if probe.check_games_root(games_root) is None:      # in test mode never on the real disk
                for item in trash.list_staging(games_root):
                    if self._staging_of_active(item["path"]) or extract.staging_in_use(item["path"]):
                        result["skipped"].append(item["path"])  # an unpacker is still working there
                        continue
                    try:
                        trash.remove_staging(item["path"], games_root, item["token"])
                        result["removed"].append(item["path"])
                    except (trash.Refuse, OSError, RecursionError) as exc:
                        result["refused"].append({"path": item["path"], "reason": str(exc)})
            with self._lock:
                self._save()
            self._log("start: %s" % jsontext.dumps(result))
            self._startup_result = result
            return result

    def reannounce(self) -> list:
        """Jobs still waiting for the choice of the launch file ("needs-choice", also from an earlier
        session), report again as "install.progress" so the UI offers them again.

        Fast (memory only). Returns: [{id, title}] of the reported jobs."""
        with self._lock:
            self._ensure_loaded()
            waiting = [job for job in sorted(self._jobs.values(), key=lambda j: j["created"])
                       if job["state"] == "needs-choice"]
            for job in waiting:
                self._emitted.pop(job["id"], None)      # otherwise the throttling swallows the same state
        for job in waiting:
            self._progress(job, force=True)
        return [{"id": job["id"], "title": job["title"]} for job in waiting]

    def finished_records(self) -> list:
        """Library records of all fully installed PC games that the job list still knows
        (at most KEEP_FINISHED), as [(job ID, record)]. Fast (memory only).

        This lets Installer.startup() find games again whose record never reached the library
        (add_local failed or the console ended in between)."""
        with self._lock:
            self._ensure_loaded()
            return [(job["id"], self._record(job, job["exe"], job.get("finished"))) for job in self._jobs.values()
                    if job["state"] == "done" and job.get("mode") == "game" and isinstance(job.get("exe"), str)
                    and job["exe"] and isinstance(job.get("install_dir"), str) and job.get("token")]

    def shutdown(self, timeout: float = 20.0) -> None:
        """Before the end of the home process: cancel everything and wait until the worker has cleaned up. Blocking."""
        with self._lock:
            ids = [job["id"] for job in self._live_jobs()]
        for job_id in ids:
            try:
                self.cancel(job_id)
            except InstallError:
                pass
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self._lock:
                if self._active is None:
                    return
            time.sleep(0.05)

    # ------------------------------------------------------------ queue and worker

    def _ensure_loaded(self) -> None:
        """Reads install-jobs.json once, before anything is saved. Call under self._lock."""
        if not self._loaded:
            self._loaded = True
            self._load()

    def _live_jobs(self) -> list:
        """Jobs that wait or run in this process (not: leftovers from an earlier session)."""
        ids = list(self._queue) + ([self._active] if self._active else [])
        return [self._jobs[i] for i in ids if i in self._jobs and self._jobs[i]["state"] in ACTIVE]

    def _pump(self) -> None:
        with self._lock:
            if self._active is not None or not self._queue:
                return
            job_id = self._queue.pop(0)
            self._active = job_id
        self._scheduler.run_in_thread(self._run_job, job_id)

    def _run_job(self, job_id: str) -> None:
        """Runs in the background thread: one job from start to end."""
        job = self._jobs[job_id]
        try:
            self.startup()
            self._work(job)
        except Exception as exc:                 # an error here must not stop the queue
            self._log("job %s: internal error %r" % (job_id, exc))
            with self._lock:
                if job["state"] in ACTIVE:
                    self._close(job, "failed", "The installation failed due to an internal error.")
        finally:
            with self._lock:
                self._active = None
                self._passwords.pop(job_id, None)
            self._pump()

    def _work(self, job: dict) -> None:
        if job.get("setup") == "file":
            self._work_setup_file(job)
            return
        job_id = job["id"]
        with self._lock:
            if job["state"] != "queued":
                return                           # inzwischen abgebrochen
            job.update(state="running", started=self._clock())
            self._save()
            spec = {"job_id": job_id, "archive": job["archive"], "password": self._passwords.get(job_id),
                    "games_root": job["games_root"], "reserve_bytes": cfg_reserve_bytes(self._config),
                    "folder": job["folder"], "title": job["title"], "final_dir": job["final_dir"],
                    "token": job["token"], "entry_id": "local:" + job["entry_uuid"],
                    "rom_dirs": dict(self._rom_dirs() or {}), "tools": self._tools, "version": self._version,
                    "parent_pid": os.getpid()}
        self._progress(job, force=True)
        os.makedirs(self._state_dir, exist_ok=True)
        with open(os.path.join(self._state_dir, LOG_FILE), "ab") as log:
            # Own session = own process group: cancelling hits only the worker and its children
            proc = subprocess.Popen(self._worker_argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=log,
                                    start_new_session=True, cwd="/")
        with self._lock:
            self._procs[job_id] = proc
            job["worker_pid"] = proc.pid
            if job.get("cancel_requested"):      # cancel came before the worker ran
                self._signal_worker(job_id, signal.SIGTERM)
        try:
            proc.stdin.write(json.dumps(spec).encode("utf-8"))    # via stdin: the password appears on no command line
        except OSError:
            pass                                 # worker already gone: _read_events reports that (no completion)
        finally:
            try:
                proc.stdin.close()               # also after a failed write, otherwise the pipe stays open
            except OSError:
                pass
        del spec
        final = self._read_events(job, proc)
        with self._lock:
            proc.wait()
            self._procs.pop(job_id, None)
        proc.stdout.close()

        if final is None:
            # worker ended without a completion message (crashed or killed hard): clean up ourselves
            self._cleanup_staging(job)
            with self._lock:
                if job.get("cancel_requested"):
                    self._close(job, "cancelled", extract.MSG_CANCELLED)
                else:
                    self._close(job, "failed", "The installation ended unexpectedly.")
        elif final["event"] == "done":
            self._on_done(job, final)
        elif final["event"] == "cancelled":
            with self._lock:
                self._close(job, "cancelled", str(final.get("message") or extract.MSG_CANCELLED))
        else:
            self._log("job %s: failed %s %s" % (job_id, final.get("code"), final.get("detail")))
            with self._lock:
                job["code"] = final.get("code")
                self._close(job, "failed", str(final.get("message") or "The installation failed."))

    def _read_events(self, job: dict, proc: subprocess.Popen) -> dict | None:
        """Reads the worker's JSON lines until its end. Returns: completion message or None."""
        final = None
        buf = b""
        fd = proc.stdout.fileno()
        selector = selectors.DefaultSelector()
        selector.register(fd, selectors.EVENT_READ)
        try:
            while True:
                if selector.select(PROGRESS_MIN_INTERVAL):
                    chunk = os.read(fd, 65536)
                    if not chunk:
                        break
                    buf += chunk
                    *lines, buf = buf.split(b"\n")
                    for line in lines:
                        try:
                            event = json.loads(line)
                        except ValueError:
                            continue
                        if isinstance(event, dict) and self._on_event(job, event):
                            final = event
                self._progress(job)
                with self._lock:
                    asked = job.get("cancel_requested")
                    if asked and not job.get("killed") and time.monotonic() - asked > KILL_AFTER:
                        job["killed"] = True     # the worker does not respond: kill the whole group hard
                        self._signal_worker(job["id"], signal.SIGKILL)
        finally:
            selector.close()
        return final

    def _on_event(self, job: dict, event: dict) -> bool:
        """Processes an event from the worker. True for a completion message."""
        kind = event.get("event")
        if kind in ("done", "cancelled", "failed"):
            return True
        with self._lock:
            if kind == "progress":
                percent = event.get("percent")
                if isinstance(percent, int) and not isinstance(percent, bool):
                    job["percent"] = max(0, min(99, percent))
                job["file"] = event.get("file") if isinstance(event.get("file"), str) else None
            elif kind == "staging":
                job.update(staging=event.get("path"), staging_token=event.get("token"))
                self._save()
            elif kind == "state" and event.get("state") == "finishing":
                job.update(state="finishing", percent=99, file=None)
            elif kind == "cleanup-refused":
                self._log("job %s: staging folder is left behind: %s" % (job["id"], event.get("reason")))
            else:
                return False
        if kind == "state":
            self._progress(job, force=True)
        return False

    def _signal_worker(self, job_id: str, sig: int) -> None:
        """Signal to the worker's process group. Call only under self._lock.

        The group is ours: the worker was started with its own session (group = its PID)
        and is collected only under the same lock, so the PID cannot have been reused."""
        proc = self._procs.get(job_id)
        if proc is None or proc.poll() is not None:
            return
        try:
            os.killpg(proc.pid, sig)
        except ProcessLookupError:
            pass

    def _cleanup_staging(self, job: dict) -> None:
        """Remove the staging folder of a hard-killed worker (only via the checked function)."""
        staging, token = job.get("staging"), job.get("staging_token")
        if not staging or not token:
            return
        try:
            trash.remove_staging(staging, job["games_root"], token)
        except (trash.Refuse, OSError, RecursionError) as exc:
            self._log("job %s: staging folder is left behind: %s" % (job["id"], exc))

    def _staging_of_active(self, path: str) -> bool:
        with self._lock:
            return any(job.get("staging") == path and job["state"] in ACTIVE for job in self._jobs.values())

    # ------------------------------------------------------------ Installationsprogramme (E114)

    def _fail(self, job: dict, code: str, message: str, state: str = "failed") -> None:
        with self._lock:
            if code and state == "failed":
                job["code"] = code
            self._close(job, state, message)

    def _work_setup_file(self, job: dict) -> None:
        """setup.exe or .msi as a file: re-check, create the game folder with marker, install silently.
        Runs in the job's background thread; the file itself is only read and stays in place."""
        with self._lock:
            if job["state"] != "queued":
                return                           # inzwischen abgebrochen
            job.update(state="running", started=self._clock(), percent=0, file=None)
            self._save()
        self._progress(job, force=True)
        # The UI's plan is not trusted (as with extraction)
        plan = probe.probe(job["archive"], None, games_root=job["games_root"],
                           reserve_bytes=cfg_reserve_bytes(self._config), folder=job.get("folder") or None)
        if not plan["ready"]:
            self._fail(job, plan["status"], plan["message"])
            return
        target = plan.get("target") or {}
        if plan.get("format") not in probe.SETUP_FORMATS or plan.get("kind") != "windows-installer" \
                or not target.get("dir") or os.path.realpath(target["dir"]) != os.path.realpath(job["final_dir"]):
            self._fail(job, "plan-changed", MSG_PLAN_CHANGED)
            return
        if job.get("cancel_requested"):
            self._fail(job, "", extract.MSG_CANCELLED, "cancelled")
            return
        spec = {"token": job["token"], "entry_id": "local:" + job["entry_uuid"], "title": job["title"],
                "version": self._version}
        try:
            extract.make_game_folder(job["final_dir"], extract.marker_fields(spec, plan, os.path.realpath(job["games_root"])))
        except FileExistsError:
            self._fail(job, "target-exists", "There's now already a folder “%s” in the games location." % job["folder"])
            return
        except OSError as exc:
            self._log("job %s: game folder not created: %s" % (job["id"], exc))
            self._fail(job, "no-target", "The game folder couldn't be created.")
            return
        with self._lock:
            job["install_dir"] = job["final_dir"]
            self._save()
        self._setup(job, job["archive"], plan.get("installer_type") or "")

    def _setup_from_archive(self, job: dict, final: dict) -> None:
        """The worker has unpacked an archive with an installer (it is in the staging folder)
        and created the empty game folder. Only what fits is executed."""
        installer, staging = final.get("installer"), job.get("staging")
        inside = isinstance(installer, str) and isinstance(staging, str) and staging and \
            os.path.realpath(installer).startswith(os.path.realpath(staging) + os.sep)
        same = isinstance(final.get("path"), str) and job.get("final_dir") and \
            os.path.realpath(final["path"]) == os.path.realpath(job["final_dir"])
        if not inside or not same:
            self._log("job %s: completion message with installer does not match the job" % job["id"])
            self._cleanup_staging(job)
            self._fail(job, "bad-result", "The installation failed due to an internal error.")
            return
        with self._lock:
            job.update(install_dir=job["final_dir"], setup="archive")
            self._save()
        self._setup(job, os.path.realpath(installer), str(final.get("installer_type") or ""))

    def _setup(self, job: dict, installer: str, kind: str) -> None:
        """Installer silently into the game folder, then launch file as with the archive game. Blocks."""
        with self._lock:
            job.update(state="installing", file=None)
            self._save()
        self._progress(job, force=True)
        try:
            stopped = self._setup_run(job, installer, kind)
        except Exception as exc:                 # never end with a half folder and without a message
            self._log("job %s: installer: internal error %r" % (job["id"], exc))
            stopped = ("failed", "setup-error", "The installer couldn't be run.")
        if stopped is None:
            self._cleanup_staging(job)
            found = self._setup_candidates(job)
            if found["candidates"]:
                self._on_done(job, {"mode": "game", "path": job["install_dir"], "candidates": found["candidates"],
                                    "needs_choice": found["needs_choice"]})
                return
            stopped = ("failed", "setup-empty", MSG_SETUP_EMPTY)
        state, code, message = stopped
        trashed = self._setup_discard(job)
        if trashed:
            message = message + " " + MSG_SETUP_TRASHED
        self._fail(job, code, message, state)

    def _setup_run(self, job: dict, installer: str, kind: str) -> tuple | None:
        """The run itself. None = ran through, otherwise (state, abbreviation, sentence)."""
        if job.get("cancel_requested"):
            return "cancelled", "", extract.MSG_CANCELLED
        if not kind:
            return "failed", "unknown-installer", setupexe.MSG_UNKNOWN
        try:
            marker = trash.read_marker(job["install_dir"])
        except (trash.Refuse, OSError):
            marker = {}
        if marker.get("token") != job["token"]:
            return "failed", "marker-mismatch", "The game folder no longer belongs to this job."
        if self._setup_env is None:
            return "failed", "no-proton", MSG_NO_PROTON
        try:
            command = setupexe.silent_command(kind, installer, job["install_dir"])
            launch = self._setup_env("local:" + job["entry_uuid"], job["title"], installer)
        except InstallError as error:
            return "failed", error.code, error.message
        argv = [str(a) for a in list(launch.get("argv") or []) + command]
        env = dict(launch.get("env") or {})
        refusal = setup_refusal(argv[0], env)
        if refusal:
            return "failed", "test-mode", refusal
        log_path = launch.get("log") or os.path.join(self._state_dir, SETUP_LOG)
        self._log("job %s: installer (%s) running" % (job["id"], kind))
        reason, rc = self._setup_process(job, argv, env, os.path.dirname(installer), log_path)
        self._log("job %s: installer finished: %s %s" % (job["id"], reason, rc))
        if reason == "ok":
            if setupexe.succeeded(kind, rc):
                return None
            if kind == "inno" and self._setup_unpack(job, installer, log_path, rc):
                return None
            if job.get("cancel_requested"):
                return "cancelled", "", extract.MSG_CANCELLED
            return "failed", "setup-failed", MSG_SETUP_RC % rc
        return {"cancelled": ("cancelled", "", extract.MSG_CANCELLED),
                "timeout": ("failed", "setup-timeout", MSG_SETUP_TIMEOUT),
                "idle": ("failed", "setup-waits", MSG_SETUP_IDLE),
                "no-space": ("failed", "no-space", MSG_SETUP_SPACE % human_size(cfg_reserve_bytes(self._config))),
                "disk-gone": ("failed", "no-target", "The games location became unreachable during the installation."),
                }.get(reason, ("failed", "no-proton", MSG_SETUP_START))

    def _setup_unpack(self, job: dict, installer: str, log_path: str, rc: Any) -> bool:
        """Inno installer that fails under Proton (E131, e.g. GOG installers that do not get past the welcome page
        any further): unpack with the system's innoextract. True = the game folder is now filled."""
        from . import innoextract
        tool = innoextract.find_tool()
        if tool is None:
            return False
        self._log("job %s: installer ended with %s, unpacking with innoextract" % (job["id"], rc))

        class _Cancel:
            @staticmethod
            def is_set() -> bool:
                return bool(job.get("cancel_requested"))
        from ..files import gio_trash
        try:
            with open(log_path, "a") as log_fh:
                innoextract.extract(tool, installer, job["install_dir"], log_fh, _Cancel(), trash=gio_trash)
        except (RuntimeError, OSError, subprocess.SubprocessError) as e:
            self._log("job %s: unpacking failed: %s" % (job["id"], e))
            return False
        return any(n.lower().endswith(".exe") or os.path.isdir(os.path.join(job["install_dir"], n))
                   for n in os.listdir(job["install_dir"]) if not n.startswith("."))

    def _setup_process(self, job: dict, argv: list, env: dict, cwd: str, log_path: str) -> tuple:
        """Starts the installer in its own session (group = its PID) and watches for cancellation,
        time, inactivity and space. Returns: (reason, return value) with reason in "ok" | "cancelled" |
        "timeout" | "idle" | "no-space" | "disk-gone" | "no-tool"."""
        job_id = job["id"]
        try:
            from .. import log as log_mod
            log_path = log_mod.capped(log_path)          # Wine is chatty: appended, so cut it beforehand
            os.makedirs(os.path.dirname(log_path) or ".", exist_ok=True)
            with open(log_path, "ab") as log_fh:
                proc = subprocess.Popen(argv, env=env, cwd=cwd if os.path.isdir(cwd) else "/", stdin=subprocess.DEVNULL,
                                        stdout=log_fh, stderr=log_fh, start_new_session=True)
        except OSError as exc:
            self._log("job %s: installer does not start: %s" % (job_id, exc.strerror or exc))
            return "no-tool", None
        with self._lock:
            self._procs[job_id] = proc
            job["worker_pid"] = proc.pid
            if job.get("cancel_requested"):
                self._signal_worker(job_id, signal.SIGTERM)
        real_root = os.path.realpath(job["games_root"])
        reserve = cfg_reserve_bytes(self._config)
        ticks = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100
        started = time.monotonic()
        reason, stop_at, killed = None, None, False
        last = tree_activity(proc.pid, self.proc_root)
        last_work = last_at = started
        next_sample, next_space = started + self._setup_sample, started + self._space_sample
        rc = None
        try:
            while True:
                with self._lock:                 # collected only under the lock (see _signal_worker)
                    rc = proc.poll()
                    asked = job.get("cancel_requested")
                if rc is not None:
                    break
                now = time.monotonic()
                if reason is None:
                    if asked:
                        reason, stop_at = "cancelled", asked     # SIGTERM already came with cancel()
                    elif now - started > self._setup_timeout:
                        reason = "timeout"
                    else:
                        if now >= next_sample:
                            next_sample = now + self._setup_sample
                            cpu, io, pids = tree_activity(proc.pid, self.proc_root)
                            window = max(0.001, now - last_at)
                            if cpu - last[0] >= SETUP_BUSY_CPU * ticks * window or io - last[1] >= SETUP_BUSY_IO * window \
                                    or pids != last[2]:
                                last_work = now
                            last, last_at = (cpu, io, pids), now
                            if now - last_work >= self._setup_idle:
                                reason = "idle"
                        if reason is None and now >= next_space:
                            next_space = now + self._space_sample
                            try:
                                if probe.free_bytes(real_root) < reserve:
                                    reason = "no-space"
                            except OSError:
                                reason = "disk-gone"
                    if reason is not None and reason != "cancelled":
                        stop_at = now
                        with self._lock:
                            self._signal_worker(job_id, signal.SIGTERM)
                elif not killed and stop_at is not None and now - stop_at > KILL_AFTER:
                    killed = True                # does not respond: kill the whole group hard
                    with self._lock:
                        self._signal_worker(job_id, signal.SIGKILL)
                time.sleep(0.2)
        finally:
            with self._lock:
                if proc.poll() is None:          # only on an exception above: leave nothing behind
                    self._signal_worker(job_id, signal.SIGKILL)
                    proc.wait()
                self._procs.pop(job_id, None)
        if reason is None and job.get("cancel_requested"):
            reason = "cancelled"                 # cancellation came while it was just ending
        return reason or "ok", rc

    def _setup_candidates(self, job: dict) -> dict:
        """Launch files in the installed game folder as with the archive game; uninstallers are dropped. If
        a GOG installer names the launch file in goggame-*.info, it applies (with launch options)."""
        folder, title = job["install_dir"], job["title"]
        found = extract.start_candidates(folder, title, platform="windows")
        candidates = [c for c in found["candidates"] if not probe.EXE_HARD_EXCLUDE.match(os.path.basename(c["path"]))]
        # If exactly one program remains after the uninstaller, it is the game (also from the unrated fallback list)
        needs = len(candidates) != 1 and probe.needs_choice(candidates)
        try:
            from . import winsetup
            task = winsetup.play_task(folder, 0)
        except Exception:                        # broken .info: then without it
            task = None
        exe = extract.verify_start_file(folder, task["exe"]) if task else None
        if exe:
            candidates = [{"path": exe, "score": 100, "why": ["Start file as given by GOG"]}] + \
                [c for c in candidates if c["path"] != exe]
            needs = False
            with self._lock:
                job.update(args=str(task.get("args") or ""), args_for=exe)
        return {"candidates": candidates[:12], "needs_choice": needs}

    def _setup_discard(self, job: dict) -> bool:
        """After cancel or failure: staging folder gone, the started game folder to the trash (only
        with our marker), the prefix of the never-registered game gone. True if the folder is now
        Papierkorb liegt."""
        self._cleanup_staging(job)
        trashed = False
        folder = job.get("install_dir")
        if isinstance(folder, str) and os.path.isdir(folder):
            try:
                ours = trash.read_marker(folder)["token"] == job["token"]
            except (trash.Refuse, OSError):
                ours = False
            if ours:
                result = trash.delete_install(self._entry_stub(job), job["games_root"])
                if result["ok"]:
                    trashed = True
                    with self._lock:
                        job["trash_id"] = result["trash_id"]
                else:
                    self._log("job %s: partially created game folder is left behind: %s" % (job["id"], result["message"]))
        self._drop_prefix(job)
        return trashed

    def _drop_prefix(self, job: dict) -> None:
        if self._discard_prefix is None:
            return
        try:
            self._discard_prefix("local:" + job["entry_uuid"])
        except Exception as exc:                 # better to leave it in place than to lose the completion
            self._log("job %s: prefix is left behind: %r" % (job["id"], exc))

    # ------------------------------------------------------------ Abschluss

    def _on_done(self, job: dict, final: dict) -> None:
        if final.get("installer"):
            self._setup_from_archive(job, final)
            return
        if final.get("mode") != "game":
            # ROM: no library entry of its own; the emulator source finds the game on the next scan
            with self._lock:
                job.update(install_dir=final.get("path"), files=final.get("files") or [])
                self._close(job, "done", "“%s” was installed." % job["title"], ok=True,
                            extra={"kind": "rom", "system": job["system"], "path": final.get("path"),
                                   "files": final.get("files") or [], "rescan": True})
            return
        candidates = [c for c in (final.get("candidates") or []) if isinstance(c, dict) and isinstance(c.get("path"), str)]
        with self._lock:
            job.update(install_dir=final.get("path"), candidates=candidates)
            wanted = job.get("wanted_exe")
            exe = extract.verify_start_file(job["install_dir"], wanted) if wanted else None
            if exe is None and candidates and not final.get("needs_choice"):
                exe = candidates[0]["path"]
            if exe is None:
                job.update(state="needs-choice", percent=100, file=None, finished=self._clock(),
                           message="Please choose the executable for “%s”." % job["title"])
                self._save()
            else:
                self._complete(job, exe)
                return
        self._progress(job, force=True)

    def _record(self, job: dict, exe: str, created: float | None = None) -> dict:
        """The record of an installed game as add_local receives it (library/local.py)."""
        candidates = job.get("candidates") or []
        return {"id": "local:" + job["entry_uuid"], "title": job["title"], "platform": job["platform"],
                "install_dir": job["install_dir"], "exe": exe,
                "exe_candidates": [{"path": c["path"], "score": c.get("score", 0)} for c in candidates
                                   if isinstance(c, dict) and isinstance(c.get("path"), str)],
                # E114: launch options from goggame-*.info when a GOG installer names them (only for this launch file)
                "args": str(job.get("args") or "") if exe and exe == job.get("args_for") else "",
                "created": created or self._clock(), "archive": job["archive"], "marker": job["token"]}

    def _complete(self, job: dict, exe: str) -> dict:
        """Build the library entry, hand it over and report the job as done. Call under self._lock."""
        candidates = job.get("candidates") or []
        entry = self._record(job, exe)
        if job["platform"] == "linux":
            # zip often loses the execute permission: make the launch file and the other detected programs executable
            for rel in [exe] + [c["path"] for c in candidates]:
                try:
                    make_executable(job["install_dir"], rel)
                except OSError as exc:
                    self._log("job %s: execute permission not set: %s" % (job["id"], exc))
        job.update(exe=exe, entry_id=entry["id"])
        self._scheduler.call_soon(self._call, self._add_local, entry)
        self._close(job, "done", "“%s” was installed and is ready to play." % job["title"], ok=True,
                    extra={"entry": entry, "entryId": entry["id"]})
        return entry

    def _recover(self, job: dict) -> bool:
        """After a restart: was the game already complete at the destination (marker with our random value)?
        Never for an installer (E114): its game folder exists before the run."""
        if job.get("mode") != "game" or job["state"] == "queued" or not job.get("final_dir") or job.get("setup"):
            return False
        try:
            if trash.read_marker(job["final_dir"])["token"] != job["token"]:
                return False
        except (trash.Refuse, OSError):
            return False
        candidates = []
        for cand in job.get("plan_candidates") or []:
            clean = extract.verify_start_file(job["final_dir"], cand.get("path"))
            if clean:
                candidates.append({"path": clean, "score": cand.get("score", 0), "why": []})
        candidates = candidates or extract.scan_start_files(job["final_dir"], job.get("platform") or "windows")
        self._on_done(job, {"mode": "game", "path": job["final_dir"], "candidates": candidates,
                            "needs_choice": probe.needs_choice(candidates)})
        return True

    def _entry_stub(self, job: dict) -> dict:
        """Entry for a game that has no launch file yet (for the trash and restore())."""
        candidates = job.get("candidates") or []
        return {"id": "local:" + job["entry_uuid"], "title": job["title"], "platform": job["platform"],
                "install_dir": job["install_dir"], "exe": "",
                "exe_candidates": [{"path": c["path"], "score": c.get("score", 0)} for c in candidates],
                "args": "", "created": job.get("finished") or self._clock(), "archive": job["archive"],
                "marker": job["token"]}

    def _close(self, job: dict, state: str, message: str, ok: bool = False, extra: dict | None = None) -> None:
        """Complete the job, save, report "install.done". Call under self._lock."""
        job.update(state=state, message=message, file=None, finished=self._clock())
        if ok:
            job["percent"] = 100
        self._emitted.pop(job["id"], None)
        self._save()
        payload = {"jobId": job["id"], "ok": ok, "message": message, "state": state, "title": job["title"]}
        if job.get("code") and not ok:
            payload["code"] = job["code"]
        payload.update(extra or {})
        self._emit("install.done", payload)

    # ------------------------------------------------------------ Ereignisse, Ansicht, Ablage

    def _progress(self, job: dict, force: bool = False) -> None:
        """Reports a job's state, throttled to PROGRESS_MIN_INTERVAL (except force)."""
        with self._lock:
            if job["state"] not in ("queued", "running", "finishing", "installing", "needs-choice"):
                return
            stand = (job["state"], job["percent"], job["file"])
            last_time, last_stand = self._emitted.get(job["id"], (0.0, None))
            now = time.monotonic()
            if stand == last_stand or (not force and now - last_time < PROGRESS_MIN_INTERVAL):
                return
            self._emitted[job["id"]] = (now, stand)
            elapsed = max(0.0, self._clock() - job["started"]) if job.get("started") else 0.0
            payload = {"jobId": job["id"], "percent": job["percent"], "file": job["file"], "state": job["state"],
                       "title": job["title"], "elapsed": round(elapsed, 1)}    # elapsed: seconds since the start, for the remaining time
            if job["state"] == "needs-choice":
                payload["candidates"] = job.get("candidates") or []
                payload["message"] = job["message"]
        self._emit("install.progress", payload)

    def _emit(self, event: str, payload: dict) -> None:
        self._scheduler.call_soon(self._call, self._emit_cb, event, payload)

    def _call(self, fn: Callable, *args: Any) -> None:
        try:
            fn(*args)
        except Exception as exc:                 # an error in the receiver must not abort a job
            self._log("callback %s failed: %r" % (getattr(fn, "__name__", fn), exc))

    def _view(self, job: dict) -> dict:
        view = {"id": job["id"], "jobId": job["id"], "title": job["title"], "percent": job["percent"],
                "state": job["state"], "file": job["file"], "message": job["message"], "archive": job["archive"],
                "kind": job["kind"], "platform": job["platform"], "system": job["system"], "created": job["created"],
                "finished": job["finished"], "installDir": job.get("install_dir"), "entryId": job.get("entry_id")}
        if job["state"] == "needs-choice":
            view["candidates"] = job.get("candidates") or []
        return view

    def _load(self) -> None:
        try:
            with open(os.path.join(self._state_dir, JOBS_FILE), encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            return
        stored = data.get("jobs") if isinstance(data, dict) else None
        for job in stored if isinstance(stored, list) else []:
            needed = ("id", "state", "title", "archive", "token", "entry_uuid", "created", "games_root")
            if isinstance(job, dict) and all(key in job for key in needed) and job["id"] not in self._jobs:
                for key, default in (("percent", 0), ("file", None), ("message", ""), ("kind", None), ("platform", None),
                                     ("system", None), ("finished", None)):
                    job.setdefault(key, default)
                self._jobs[job["id"]] = job

    def _save(self) -> None:
        """Writes the job list atomically (without passwords, without volatile fields). Call under self._lock."""
        finished = sorted((j for j in self._jobs.values() if j["state"] in ("done", "failed", "cancelled")),
                          key=lambda j: j["finished"] or 0)
        for old in finished[:-KEEP_FINISHED] if len(finished) > KEEP_FINISHED else []:
            del self._jobs[old["id"]]
        volatile = ("cancel_requested", "killed", "worker_pid")
        jobs = [{k: v for k, v in job.items() if k not in volatile} for job in self._jobs.values()]
        path = os.path.join(self._state_dir, JOBS_FILE)
        tmp = "%s.%d.tmp" % (path, os.getpid())
        try:
            os.makedirs(self._state_dir, exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as fh:
                fh.write(jsontext.dumps({"version": 1, "jobs": jobs}, indent=1))
            os.replace(tmp, path)
        except OSError as exc:
            try:
                os.unlink(tmp)                   # own temp file, e.g. after "disk full"
            except OSError:
                pass
            self._log("job list not saved: %s" % exc)

    def _rotate_log(self) -> None:
        path = os.path.join(self._state_dir, LOG_FILE)
        try:
            if os.path.getsize(path) > 1024 * 1024:
                os.replace(path, path + ".1")
        except OSError:
            pass

    def _log(self, text: str) -> None:
        """One line into its own log. A password never lands here, nor a command line."""
        try:
            os.makedirs(self._state_dir, exist_ok=True)
            with open(os.path.join(self._state_dir, LOG_FILE), "a", encoding="utf-8") as fh:
                fh.write("%s %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), text))
        except OSError:
            pass
