"""Archive installer in the core (blueprint 4.10, E16, E17, E27, E28, E30, E31, E114).

Wiring._installer calls setup(wiring): exactly one installer, its RPC methods install.* and the
path its events take to the UI. E114: for installer programs (setup.exe, .msi) _Hub.setup_env
returns the command prefix and environment inside the prefix of the future entry (like GOG and itch.io) and
_Hub.discard_prefix removes the prefix of a game that was never registered. extend(wiring) hooks in at the end of Wiring.run() what
the wiring hooks need: cleanup after the ready signal, shutdown, sets for the
confirmation before power-off. lib.exeCandidates is replaced there as well.

For the other parts (app object as first parameter, late binding via "from . import
wiring_install" in the calling function):

    delete_local(app, entry_id) -> {ok, message, …}   blocking; moves an archive game to the trash
    busy(app) -> bool                                   an installation or permanent deletion is running
    games_root(app) -> str                              where games are installed (setting or default)

What runs where:
- The installer's callbacks (events, add_local, remove_local) arrive in the main loop via its
  GLibScheduler in der Hauptschleife an.
- RPC methods that touch the disk run in the worker thread (wiring._bg) and query the
  library and the running apps via wiring.main in the main loop.
- Cleanup at startup and permanent deletion have their own threads: both can take minutes
  and must not occupy one of the core's few workers.

The library reaches this module only through wiring_library (add_local_record,
get_local_record, remove_local, rescan). If the module or one of the functions is missing, the
simple path via library/local.py and the LibraryIndex applies: an installed game must never
fail because another part is not loaded.
"""
from __future__ import annotations

import os
import threading
from concurrent.futures import Future
from types import SimpleNamespace
from typing import Any, Callable

from . import log, paths
from .rpc import RpcError

_log = log.get("wiring.install")

DEFAULT_RESERVE_GIB = 5
DEFAULT_TRASH_DAYS = 14
ADD_WAIT_S = 30.0               # how long "done" waits at most for the library entry (FSR scan, images)
NOT_AVAILABLE = "The archive installer isn't available right now."
NOT_LOCAL = "Only games the console installed itself from an archive can be deleted."
RPC_NAMES = ("install.browse", "install.probe", "install.start", "install.cancel", "install.jobs",
             "install.setExe", "install.delete", "install.trashList", "install.restore", "install.purge")
OPEN_STATES = ("queued", "running", "finishing", "installing")   # the installer is working or waiting here
SETUP_LOG_NAME = "setup-install"   # E114: output of the installer programs (paths.app_log, like gog-install)
# Only honoured in test mode: extras for deps (tools, worker_argv, rom_dirs, setup_env, setup_limits) so that
# tests can simulate a slow extractor, a full disk or a dummy installer program.
TEST_DEPS: dict = {}


# ---------------------------------------------------------------- Einstellungen
def default_games_root() -> str:
    """Target of installations without their own setting: the games disk; in test mode a
    folder in the cage (the installer refuses anything else there anyway)."""
    root = paths.test_root()
    return os.path.join(root, "games") if root else paths.games_disk()


def defaults() -> dict:
    # "" = automatic (that is how it appears in the table in config.py): default_games_root()
    return {"install.games_root": "", "install.reserve_gib": DEFAULT_RESERVE_GIB,
            "install.trash_days": DEFAULT_TRASH_DAYS}


def _add_defaults(app: Any) -> None:
    add = getattr(app.config, "add_defaults", None)
    if add is not None:
        add(defaults())


class _Config:
    """Settings as the installer reads them. An empty games folder (that is how "automatic" appears
    in some tables) becomes the default; otherwise the installer would use its own built-in one."""

    def __init__(self, config: Any):
        self._config = config

    def get(self, key: str, default: Any = None) -> Any:
        value = self._config.get(key, default)
        if key == "install.games_root" and not (isinstance(value, str) and value.strip()):
            return default_games_root()
        return value


# ---------------------------------------------------------------- Library (late binding)
def _library_fn(name: str) -> Callable | None:
    """Function from wiring_library, or None (module missing, fails to load, or does not know it)."""
    try:
        from . import wiring_library
    except ImportError:
        return None
    except Exception:
        _log.exception("wiring_library cannot be loaded")
        return None
    fn = getattr(wiring_library, name, None)
    return fn if callable(fn) else None


def _hub(app: Any) -> Any:
    return getattr(getattr(app, "wiring", None), "install_hub", None)


# ---------------------------------------------------------------- Verbindung Installer <-> Kern
class _Hub:
    def __init__(self, wiring: Any):
        self.wiring = wiring
        self.app = wiring.app
        self.config = _Config(wiring.config)
        self.installer: Any = None
        self.started: Future | None = None      # cleanup after the start (for tests and the log)
        self.extended = False
        self._adding: dict[str, Future] = {}    # entry id -> running add_local (main loop only)
        self._add_failed: set[str] = set()      # entries the library did not accept
        self._asked: set[str] = set()           # jobs whose question about the start file has already been reported
        # Open jobs as the events report them (written only in the main loop).
        # sys.state.jobs and the sets for busy_checks are derived from it: the main loop never
        # asks the JobManager itself, because a worker thread sometimes holds its lock across
        # a disk access (the games disk is attached via USB and may sleep).
        self._jobs: dict[str, dict] = {}
        self._closing = False

    # ------------------------------------------------------------ RPC
    def register_rpc(self) -> None:
        for name, (fn, _blocking) in self.installer.rpc_table().items():
            self.app.rpc.register(name, self._method(name, fn))

    def _method(self, name: str, fn: Callable[[dict], Any]) -> Callable[[dict], Any]:
        """Every method runs in the worker thread, including those the installer calls "fast": start,
        cancel and setExe touch the disk briefly, and all of them wait for the JobManager's lock."""
        def work(params: dict) -> Any:
            if name == "install.delete" and not str(params.get("id") or "").startswith("local:"):
                # The console never deletes foreign games (Steam, Lutris, emulator); the installer
                # would only know them as "not in the library"
                return {"ok": False, "code": "not-local", "message": NOT_LOCAL}
            result = fn(params)
            if name in ("install.restore", "install.setExe") and isinstance(result, dict) \
                    and result.get("ok") and isinstance(result.get("entry"), dict):
                # only answer once the library has the entry: the page asks right afterwards
                self._wait_added(result["entry"].get("id"))
            return result
        return lambda params: self.wiring._bg(work, params)

    def replace_exe_candidates(self) -> None:
        """lib.exeCandidates {id}: for archive games the candidates that really
        lie in the game folder; for all others as before, whatever the entry brings along."""
        def exe_candidates(params: dict) -> dict:
            entry_id = str(params.get("id") or "")
            result = self.installer.exe_candidates(entry_id)
            if result.get("ok"):
                return result
            entry = self.wiring.main.call(self.app.library.get, entry_id)
            if entry is None:
                raise RpcError("This entry no longer exists.", "NotFound")
            found = entry.detail.get("exe_candidates") if isinstance(entry.detail, dict) else None
            return {"ok": True, "id": entry_id, "candidates": list(found) if isinstance(found, list) else []}
        self.app.rpc.register("lib.exeCandidates", lambda params: self.wiring._bg(exe_candidates, params))

    # ------------------------------------------------------------ Installer callbacks
    def emit(self, event: str, payload: dict | None = None) -> None:
        """Main loop. "Done" with a library entry waits until the entry has been created."""
        payload = payload or {}
        if event == "install.done" and payload.get("ok"):
            pending = self._adding.get(str(payload.get("entryId") or ""))
            # Even if the creation is already finished: its callback (finished, sets _add_failed) may still
            # be pending in the main loop, and "done" would wrongly report "is in the library"
            if pending is not None:
                self._hold_done(payload, pending)
                return
        self._deliver(event, payload)

    def _hold_done(self, payload: dict, pending: Future) -> None:
        sent: list[bool] = []

        def deliver() -> None:
            if not sent:
                sent.append(True)
                timer.cancel()
                self._deliver("install.done", payload)
        # If the library hangs, the UI still learns about the end of the installation
        timer = threading.Timer(ADD_WAIT_S, lambda: self.wiring.main.post(deliver))
        timer.daemon = True
        timer.start()
        # queues up behind the callback from add_local: _add_failed is then already correct
        pending.add_done_callback(lambda fut: self.wiring.main.post(deliver))

    def _deliver(self, event: str, payload: dict) -> None:
        self.app.rpc.emit(event, payload)
        try:
            if event in ("install.progress", "install.done"):
                self._track(event, payload)
                self.push_jobs()
            if event == "install.done":
                self._done(payload)
            elif event == "install.progress" and payload.get("state") == "needs-choice":
                self._ask_exe(payload)
            elif event == "install.purgeDone":
                self._purged(payload)
        except Exception:
            _log.exception("Installer event %s", event)

    def _track(self, event: str, payload: dict) -> None:
        job_id = str(payload.get("jobId") or "")
        if not job_id:
            return
        if event == "install.done":
            self._jobs.pop(job_id, None)
        else:
            percent = payload.get("percent")
            self._jobs[job_id] = {"id": job_id, "title": str(payload.get("title") or ""),
                                  "percent": percent if isinstance(percent, int) else 0,
                                  "state": str(payload.get("state") or "")}

    def jobs_view(self) -> list:
        """[{id, title, percent, state}] of the open jobs in order of appearance:
        queued, running, finishing and needs-choice. Readable from any thread."""
        return [dict(job) for job in list(self._jobs.values())]

    def push_jobs(self) -> None:
        self.app.state.update(jobs=self.jobs_view())

    def _notify(self, title: str, body: str, icon: str = "download", **more: Any) -> None:
        if self._closing:
            return
        try:
            self.app.notify.push(title, body, icon=icon, **more)
        except Exception:
            _log.exception("Notification “%s”", title)

    def _done(self, payload: dict) -> None:
        title = str(payload.get("title") or "The game")
        message = str(payload.get("message") or "")
        state = payload.get("state")
        self._asked.discard(str(payload.get("jobId") or ""))
        _log.info("Installation %s: %s (%s) %s", payload.get("jobId"), state, title, message)
        if payload.get("ok"):
            if payload.get("rescan"):
                # ROM: no record of its own, the game comes in via the emulator source
                self._rescan()
                self._notify("“%s” is installed" % title, "It'll appear in the Library shortly.")
            elif str(payload.get("entryId") or "") in self._add_failed:
                self._notify("Library not updated",
                             "“%s” is installed but couldn't be added to the Library. The console will try again "
                             "the next time it starts." % title, icon="warn")
            else:
                self._notify("“%s” is installed" % title, "The game is now in your Library.")
        elif state == "cancelled":
            from .installer import jobs as jobs_mod
            if message == jobs_mod.MSG_INTERRUPTED:
                self._notify("Installation interrupted",
                             "“%s” didn't finish installing because the console was shut down. Start the "
                             "installation again." % title, icon="warn")
            else:
                self._notify("Installation canceled", "“%s”: %s" % (title, message))
        else:
            self._notify("Installation failed", "“%s”: %s" % (title, message), icon="warn",
                         sound="error")

    def _ask_exe(self, payload: dict) -> None:
        job_id = str(payload.get("jobId") or "")
        if job_id in self._asked:
            return
        self._asked.add(job_id)
        self._notify("Choose executable",
                     "“%s” is extracted. Choose the executable and the game will appear in the Library."
                     % str(payload.get("title") or "The game"), icon="archive")

    def _purged(self, payload: dict) -> None:
        message = str(payload.get("message") or "")
        _log.info("Papierkorb %s: %s", payload.get("trashId"), message)
        if payload.get("ok"):
            self._notify("Permanently deleted", message, icon="trash")
        elif payload.get("code") != "cancelled":
            self._notify("Deletion not finished", message, icon="warn", sound="error")

    def add_local(self, record: dict) -> None:
        """Main loop: record to the library (new or replaced). Creating it blocks
        (FSR scan of the game folder) and therefore runs in the worker thread."""
        entry_id = str(record.get("id") or "")
        fut = self.wiring._bg(self._add_record, dict(record))
        self._adding[entry_id] = fut

        def finished(done: Future) -> None:
            if self._adding.get(entry_id) is done:
                del self._adding[entry_id]
            error = done.exception()
            if error is None:
                self._add_failed.discard(entry_id)
            else:
                # The job stays in the installer's list: the next start catches up
                self._add_failed.add(entry_id)
                _log.error("library entry %s not created: %s: %s", entry_id,
                           type(error).__name__, error)
        fut.add_done_callback(lambda done: self.wiring.main.post(finished, done))

    def _add_record(self, record: dict) -> str | None:
        """Worker thread. Returns the entry ID; None if there is no entry of its own
        (then the library only rescans)."""
        fn = _library_fn("add_local_record")
        if fn is not None:
            return fn(self.app, record)
        return self._plain_add(record)

    def _plain_add(self, record: dict) -> str | None:
        from .library import local as local_mod
        sources = self.wiring.sources
        entry = local_mod.record_to_entry(sources, record) if sources is not None else None
        if entry is not None:
            self.wiring.main.call(self.app.library.add_local, entry)
        self._rescan()                          # images and marks only appear after the rescan
        return entry.id if entry is not None else None

    def _rescan(self) -> None:
        fn = _library_fn("rescan")

        def run() -> None:
            try:
                if fn is not None:
                    fn(self.app)
                else:
                    self.app.library.rescan()
            except Exception:
                _log.exception("Re-read the library")
        self.wiring.main.post(run)

    def _wait_added(self, entry_id: Any) -> None:
        """Worker thread: waits for an add_local that is currently running for this entry. The question
        to the main loop queues up behind the installer's add_local callback."""
        try:
            pending = self.wiring.main.call(self._adding.get, str(entry_id or ""))
            if pending is not None:
                pending.result(timeout=ADD_WAIT_S)
        except Exception:
            pass                                # the error is already in the log (add_local)

    def remove_local(self, entry_id: str) -> None:
        """Hauptschleife."""
        try:
            fn = _library_fn("remove_local")
            if fn is not None:
                fn(self.app, entry_id)
            else:
                self.app.library.remove_local(entry_id)
        except Exception:
            _log.exception("Remove library entry %s", entry_id)

    def get_local(self, entry_id: str) -> dict | None:
        """From any thread: the record of an archive game, None for everything else."""
        fn = _library_fn("get_local_record")

        def read() -> dict | None:
            if fn is not None:
                return fn(self.app, entry_id)
            from .library import local as local_mod
            entry = self.app.library.get(entry_id)
            if entry is None or entry.source != "local":
                return None
            return local_mod.entry_to_record(entry)
        try:
            return self.wiring.main.call(read)
        except RuntimeError:
            return None                         # the home is ending

    def shared_folder(self, entry_id: str, folder: str, own_dir: Any = None) -> str | None:
        """From any thread (E91): "title" of another game in the library whose folder lies
        in folder but not in this game's folder (own_dir; a Lutris entry for the same folder
        is the same game). A Steam library in folder counts too. None = only this game."""
        from .library import describe
        try:
            places = self.wiring.main.call(lambda: [(e.id, e.title, describe.location(e))
                                                    for e in self.app.library.entries()])
        except RuntimeError:
            return "another game"          # Home is just ending: better not to touch anything
        real = os.path.realpath(folder)
        own = os.path.realpath(own_dir) if isinstance(own_dir, str) and own_dir else real
        if os.path.isdir(os.path.join(real, "steamapps")):
            return "a Steam library"
        for other_id, title, where in places:
            if other_id == entry_id or not isinstance(where, str) or not os.path.isabs(where):
                continue
            path = os.path.realpath(where)
            if (path == real or path.startswith(real + "/")) and not (path == own or path.startswith(own + "/")):
                return "“%s”" % title
        return None

    # ------------------------------------------------------------ Installationsprogramme (E114)
    def setup_env(self, entry_id: str, title: str, installer: str) -> dict:
        """Worker thread of the JobManager: command prefix (umu-run) and environment for an
        installer program in the prefix of the future entry entry_id, just like GOG and itch.io
        (wiring_store.installer_launch); so the game later starts in the same prefix (registry,
        dependencies). Raises InstallError with a German sentence (Proton not ready, damaged, prefix in use)."""
        from . import wiring_store
        from .installer import InstallError
        from .installer import winsetup
        try:
            umu, env = wiring_store.installer_launch(self.wiring, entry_id, title, installer)
        except winsetup.InstallError as error:
            raise InstallError("no-proton", str(error)) from error
        return {"argv": [umu], "env": env, "log": paths.app_log(SETUP_LOG_NAME)}

    def discard_prefix(self, entry_id: str) -> None:
        """Worker thread: prefix of a game that was never registered, to the trash after cancellation or failure,
        like the store queue (wiring_store._FolderQueue._cleanup): only <prefixes>/local-<id>, a real
        folder, the library does not know the entry, and no Wine runs in it. Otherwise it stays."""
        from .installer import trash
        match = trash.ENTRY_ID_RE.match(entry_id) if isinstance(entry_id, str) else None
        ctx = getattr(self.wiring, "launch", None)
        if match is None or ctx is None:
            return
        try:
            if self.wiring.main.call(self.app.library.get, entry_id) is not None:
                return                          # registered: save games live there
        except Exception:
            return                              # cannot be determined (the home is ending): leave it
        from .launch import prefix as prefix_mod
        from .library.model import Entry
        folder = os.path.join(ctx.prefix_root_dir(), prefix_mod.prefix_name(Entry(id=entry_id, title="", source="local")))
        if os.path.islink(folder) or not os.path.isdir(folder):
            return
        from .launch import proton
        from .launch.spec import LaunchError
        try:
            proton.prefix_free(folder, settle=False)
        except LaunchError:
            _log.info("Prefix %s stays: Wine is still running in it", folder)
            return
        from . import textedit
        try:
            textedit.default_trash(folder)      # the system trash, in test mode the one in the cage
        except (OSError, ValueError) as error:
            _log.warning("Prefix %s not moved to the trash: %s", folder, error)

    def is_running(self, entry_id: str) -> bool:
        """From any thread. A game that is running or just starting never goes to the
        trash; if it cannot be determined, it counts as running."""
        def check() -> bool:
            if self.app.procs.by_entry(entry_id) is not None:
                return True
            # Start being prepared (job, confirmation, prefix copy): public access of the shell (E99)
            is_preparing = getattr(getattr(self.app, "shell", None), "is_preparing", None)
            return is_preparing is not None and bool(is_preparing(entry_id))
        try:
            return bool(self.wiring.main.call(check))
        except Exception:
            _log.exception("Is %s running? Cannot be determined, so do not delete", entry_id)
            return True

    # ------------------------------------------------------------ Start, shutdown, confirmation
    def start(self) -> Future:
        """After the ready signal (main loop): remove orphaned intermediate folders,
        report interrupted jobs, empty the old trash, ask open questions again."""
        if self.started is not None:
            return self.started
        fut: Future = Future()
        self.started = fut

        def work() -> None:
            try:
                report = self.installer.startup()
            except BaseException as error:
                _log.exception("Archive installer cleanup after the start")
                fut.set_exception(error)
                return
            fut.set_result(report)
            if not self._closing:
                self.wiring.main.post(self._started, report)
        threading.Thread(target=work, name="couch-install-start", daemon=True).start()
        return fut

    def _started(self, report: dict) -> None:
        jobs = report.get("jobs") or {}
        _log.info("Archive installer: %d interrupted, %d recovered, %d intermediate folders removed, "
                  "%d added afterwards, %d waiting for the start file",
                  len(jobs.get("interrupted") or []), len(jobs.get("recovered") or []),
                  len(jobs.get("removed") or []), len(report.get("readded") or []),
                  len(report.get("pending") or []))
        for item in jobs.get("refused") or []:
            _log.warning("Intermediate folder stays: %s (%s)", item.get("path"), item.get("reason"))
        purged = [r for r in report.get("purged") or [] if r.get("ok")]
        failed = [r for r in report.get("purged") or [] if not r.get("ok") and r.get("code") != "cancelled"]
        for item in failed:
            _log.warning("Trash entry %s stays: %s", item.get("trash_id"), item.get("message"))
        if purged:
            from .installer import trash_days
            names = ", ".join("“%s”" % (r.get("title") or r.get("trash_id")) for r in purged)
            # silent: cleanup in the background, but listed so it can be looked up
            self._notify("Trash cleaned up", "Permanently deleted after %d days: %s."
                         % (trash_days(self.config), names), icon="trash", silent=True)
        try:
            self.push_jobs()
        except Exception:
            _log.exception("Job list to the UI")

    def closing(self) -> None:
        """Hook for wiring.stop(): report nothing more, stop permanent deletion. Running
        installations are then cancelled by wiring.stop() itself (installer.shutdown)."""
        self._closing = True
        if self.installer is not None:
            self.installer.stop_purge(1.0)

    def busy_install(self) -> str | None:
        jobs = [j for j in self.jobs_view() if j["state"] in OPEN_STATES]
        if not jobs:
            return None
        active = next((j for j in jobs if j["state"] != "queued"), None)
        waiting = len(jobs) - (1 if active else 0)
        if active is None:
            if waiting == 1:
                return "An installation is still waiting (%s)." % jobs[0]["title"]
            return "%d installations are still waiting." % waiting
        if active["state"] == "finishing":
            text = "An installation is finishing (%s)" % active["title"]
        elif active["state"] == "installing":
            text = "An installer is still running (%s)" % active["title"]
        else:
            text = "An installation is still running (%s, %d %%)" % (active["title"], int(active["percent"] or 0))
        if waiting == 1:
            text += ", one more waiting"
        elif waiting > 1:
            text += ", %d more waiting" % waiting
        return text + "."

    def busy_purge(self) -> str | None:
        items = self.installer.purging()
        if not items:
            return None
        first = items[0]
        text = "The Trash is still being emptied (%s" % first["title"]
        if first.get("percent") is not None:
            text += ", %d %%" % int(first["percent"])
        return text + ")."


def install_roots() -> list:
    """paths.install_roots for the installer; ~ means the same there as in the Explorer (otherwise the file
    chooser showed only the user name)."""
    home = os.path.realpath(paths.home())
    return [{"name": "Home folder", "path": p, "kind": "folder"} if p == home else p
            for p in paths.install_roots()]


def _rom_dirs(wiring: Any) -> dict:
    """ROM folders for emulator games from the home's SRM configuration, which the
    library also reads: in test mode the dummy tree, never the user's real configuration."""
    from .installer import probe as probe_mod
    sources = getattr(wiring, "sources", None)
    home = getattr(sources, "home", None)
    if not home and paths.test_mode():
        return {}
    return probe_mod.default_rom_dirs(home or None)


# ---------------------------------------------------------------- Einstieg
def setup(wiring: Any) -> Any:
    """Called by Wiring._installer: create the single installer and register install.*.
    Fast, does not touch the disk (in test mode the games folder is created in the cage)."""
    from . import installer as installer_mod
    from .installer.service import Installer
    app = wiring.app
    _add_defaults(app)
    test_root = paths.test_root()
    if test_root:
        try:
            os.makedirs(os.path.join(test_root, "games"), mode=0o700, exist_ok=True)
        except OSError as error:
            _log.warning("Test games folder cannot be created: %s", error)
    hub = _Hub(wiring)
    deps = SimpleNamespace(
        config=hub.config,
        paths=SimpleNamespace(state_dir=paths.state_dir, data_dir=paths.data_dir, cache_dir=paths.cache_dir),
        emit=hub.emit, add_local=hub.add_local, remove_local=hub.remove_local, get_local=hub.get_local,
        scheduler=installer_mod.GLibScheduler(), is_running=hub.is_running, shared_folder=hub.shared_folder,
        # Explorer locations (E99) so that its archives pass the check; in test mode never the user's folders
        browse_roots=install_roots,
        rom_dirs=lambda: _rom_dirs(wiring),
        # E114: installer programs silently via Proton in the prefix of the future entry
        setup_env=hub.setup_env, discard_prefix=hub.discard_prefix)
    if paths.test_mode():
        slow = os.environ.get("COUCH_TEST_INSTALL_7Z") or ""
        if slow and os.path.basename(slow).startswith("fake") and os.path.isfile(slow):
            # Test runs of the whole session: a slow extractor (tests/features/installer/
            # fake7z.py) so that "installation running" stays visible long enough to be checked
            import sys
            deps.tools = {"7z": [sys.executable, "-I", "-B", slow]}
        for key, value in TEST_DEPS.items():
            setattr(deps, key, value)
    hub.installer = Installer(deps)
    wiring.installer = hub.installer
    wiring.install_hub = hub
    app.jobs = hub.installer.manager
    hub.register_rpc()
    return hub


def _register_stubs(app: Any) -> None:
    """Without an installer, install.* answers with a German sentence instead of "unknown method"."""
    def unavailable(params: dict) -> dict:
        raise RpcError(NOT_AVAILABLE, "NoInstaller")
    for name in RPC_NAMES:
        app.rpc.register(name, unavailable)


def extend(wiring: Any) -> None:
    """At the end of Wiring.run(): register hooks and replace lib.exeCandidates."""
    hub = getattr(wiring, "install_hub", None)
    if hub is None or hub.installer is None:
        # Wiring._installer failed: a second attempt; if that fails too,
        # the console stays without an archive installer (it is then listed in wiring.failed)
        try:
            hub = setup(wiring)
        except Exception:
            _register_stubs(wiring.app)
            raise
    if hub.extended:
        return
    hub.extended = True
    _add_defaults(wiring.app)
    hub.replace_exe_candidates()
    wiring.after_ready.append(hub.start)
    wiring.shutdown_hooks.append(hub.closing)
    wiring.busy_checks.append(hub.busy_install)
    wiring.busy_checks.append(hub.busy_purge)
    _downloads(wiring)


DOWNLOAD_RPC = ("downloads.pause", "downloads.resume", "downloads.cancel", "downloads.remove")


def _downloads(wiring: Any) -> None:
    """Console downloads (E60): the home downloads what the browser hands over and maintains
    sys.state.downloads. Needs the scheduler of the settings part (callbacks in the worker thread);
    without it the methods answer with a sentence and nothing is downloaded."""
    if getattr(wiring, "fetcher", None) is not None:
        return
    sched = getattr(wiring, "_scheduler", None)
    rpc = wiring.app.rpc
    if sched is None:
        for name in DOWNLOAD_RPC:
            rpc.register(name, lambda params: {"ok": False, "message": "Downloads aren't available right now."})
        return
    from .fetcher import Fetcher
    fetcher = Fetcher(paths.downloads_file(), paths.download_requests_dir(), paths.download_dir(),
                      later=sched.later, post=wiring.main.post, state=wiring.app.state,
                      notify=getattr(wiring.app, "notify", None),
                      local_path=paths.browser_downloads_file())     # what WebKit itself downloads (E99)
    wiring.fetcher = fetcher
    for name in DOWNLOAD_RPC:
        fn = getattr(fetcher, name.split(".", 1)[1])
        rpc.register(name, lambda params, fn=fn: fn(str((params or {}).get("id") or "")))
    wiring.after_ready.append(fetcher.start)
    wiring.shutdown_hooks.append(fetcher.stop)


def push_jobs(wiring: Any) -> None:
    """Open jobs into sys.state.jobs ([{id, title, percent, state}]). Main loop; reads
    only what the installer's events have reported. Jobs from an earlier session that
    still wait for the start file therefore only appear with the cleanup after the ready signal."""
    hub = getattr(wiring, "install_hub", None)
    if hub is not None and hub.installer is not None:
        hub.push_jobs()


# ---------------------------------------------------------------- for other parts
def games_root(app: Any) -> str:
    """The folder installed into (setting install.games_root, empty = games disk)."""
    return str(_Config(app.config).get("install.games_root"))


def delete_local(app: Any, entry_id: str) -> dict:
    """Move one of our own archive games to the trash. Blocking (worker thread).

    → {"ok": True, "message", "trash_id"?, "forgotten"?} or {"ok": False, "code", "message"}.
    A running game is never moved. If the game folder is already gone (deleted by hand,
    disk unmounted), only the library entry disappears; nothing happens on the disk.
    ROM installations and foreign games have no marker and are rejected."""
    hub = _hub(app)
    if hub is None or hub.installer is None:
        return {"ok": False, "code": "no-installer", "message": NOT_AVAILABLE}
    if not isinstance(entry_id, str) or not entry_id.startswith("local:"):
        return {"ok": False, "code": "not-local", "message": NOT_LOCAL}
    result = hub.installer.delete(entry_id)
    if not result.get("ok") and result.get("can_forget"):
        result = hub.installer.delete(entry_id, forget=True)
    return result


def busy(app: Any) -> bool:
    """Is an installation waiting or running, or is something being permanently deleted? Fast, from
    any thread (an open question about the start file does not count)."""
    hub = _hub(app)
    if hub is None or hub.installer is None:
        return False
    try:
        return any(j["state"] in OPEN_STATES for j in hub.jobs_view()) or bool(hub.installer.purging())
    except Exception:
        _log.exception("State of the archive installer")
        return False
