"""System commands of Home. Two doors, so that nothing changes the machine in test mode:

  run_read(argv)   only reads (pactl list, nmcli -t ...) and always runs.
  run_write(argv)  changes something (power off, steamosctl, pactl set-..., nmcli changes,
                   bluetoothctl, flatpak). In test mode only a line is written to
                   <state>/writes.log and success is reported.

ALL writing commands of Home go through run_write, never directly through subprocess.
Both block: from the main loop call them only via background() if they can take longer than
about 50 ms.
"""
from __future__ import annotations

import collections
import json
import os
import subprocess
import sys
import threading
import time
import traceback
from concurrent.futures import Future
from typing import Any, Callable

from . import jsontext, log, paths

_log = log.get("system")
_write_lock = threading.Lock()
_pool: "Pool | None" = None


def _result(argv: list[str], code: int, out: str = "", err: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(list(argv), code, out, err)


def _run(argv: list[str], timeout: float, env: dict | None, cwd: str | None,
         input: str | None, new_session: bool = False) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(list(argv), capture_output=True, text=True, timeout=timeout,
                              env=env, cwd=cwd, input=input, errors="replace",
                              stdin=None if input is not None else subprocess.DEVNULL,
                              start_new_session=new_session)
    except FileNotFoundError:
        return _result(argv, 127, "", "Command not found: %s" % argv[0])
    except subprocess.TimeoutExpired as e:
        # Keep what was read so far. Python returns it here as bytes despite text=True (avahi-browse in E142:
        # the TV is there after 1 s, but the failing IPv6 resolution keeps the command open for over 5 s)
        out = e.stdout.decode("utf-8", "replace") if isinstance(e.stdout, bytes) else (e.stdout or "")
        return _result(argv, 124, out, "Timed out after %.0f s" % timeout)
    except OSError as e:
        return _result(argv, 126, "", str(e))


def run_read(argv: list[str], timeout: float = 5.0, env: dict | None = None,
             cwd: str | None = None, input: str | None = None) -> subprocess.CompletedProcess:
    """Reading command. Never raises: missing program = 127, timeout = 124."""
    return _run(argv, timeout, env, cwd, input)


# Commands that talk to Gamescope via its own Wayland socket (frame rate limit, E23)
GAMESCOPE_TOOLS = ("gamescopectl",)
GAMESCOPE_SOCKET_VAR = "GAMESCOPE_WAYLAND_DISPLAY"
_session_socket: list[str] = []         # remembered: name from the session environment ("" = none)


def gamescope_env(argv: list[str], env: dict | None = None) -> dict | None:
    """Environment for gamescopectl: the command finds Gamescope only via GAMESCOPE_WAYLAND_DISPLAY
    (without the variable it ends with 1, the limit would stay off). Home inherits it from the supervisor;
    if it is missing in its own environment, it is in that of the session. All other commands
    get env unchanged."""
    if not argv or os.path.basename(str(argv[0])) not in GAMESCOPE_TOOLS:
        return env
    out = dict(os.environ if env is None else env)
    if not out.get(GAMESCOPE_SOCKET_VAR):
        if not _session_socket:
            try:
                _session_socket.append(paths.session_env().get(GAMESCOPE_SOCKET_VAR, "") or "")
            except Exception:           # an unreadable file must not prevent a command
                _session_socket.append("")
        if _session_socket[0]:
            out[GAMESCOPE_SOCKET_VAR] = _session_socket[0]
    return out


def run_write(argv: list[str], timeout: float = 15.0, env: dict | None = None,
              cwd: str | None = None, input: str | None = None,
              note: str = "", new_session: bool = False) -> subprocess.CompletedProcess:
    """Changing command. In test mode only logged (return value 0, empty output).
    new_session: own session without controlling terminal (E140: flatpak uninstall cannot ask anywhere this way)."""
    for_gamescope = bool(argv) and os.path.basename(str(argv[0])) in GAMESCOPE_TOOLS
    env = gamescope_env(argv, env)
    if paths.test_mode():
        socket_name = (env or {}).get(GAMESCOPE_SOCKET_VAR) if for_gamescope else None
        record_write(argv, note, {GAMESCOPE_SOCKET_VAR: socket_name} if socket_name else None)
        return _result(argv, 0)
    _log.info("run_write %s%s", " ".join(argv), " (%s)" % note if note else "")
    return _run(argv, timeout, env, cwd, input, new_session)


def record_write(argv: list[str], note: str = "", env: dict | None = None) -> None:
    """One line of JSON per suppressed command; tests read the file. env: only what the command would
    have needed in addition (GAMESCOPE_WAYLAND_DISPLAY for gamescopectl)."""
    record: dict = {"time": round(time.time(), 3), "argv": list(argv), "note": note}
    if env:
        record["env"] = dict(env)
    line = jsontext.dumps(record)
    with _write_lock:
        try:
            os.makedirs(paths.state_dir(), mode=0o700, exist_ok=True)
            with open(paths.writes_log(), "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError as e:
            _log.warning("writes.log not writable: %s", e)


def read_writes() -> list[dict]:
    """Content of writes.log (for tests)."""
    out = []
    try:
        with open(paths.writes_log(), encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    out.append(json.loads(line))
    except (OSError, ValueError):
        pass
    return out


class Pool:
    """Worker threads for background().

    Base stock of BASE threads like an ordinary pool. If jobs hang (sleeping USB disk,
    FUSE, a subprocess without end), their threads no longer count after STUCK_S: for
    waiting jobs further threads are added, up to CAP. Otherwise four hanging
    jobs would paralyse settings, starts and “Turn off” while Home keeps beating.
    Surplus threads end again after IDLE_S without work.

    All threads are daemons: a hanging job never holds up the end of the Home process
    (otherwise a handover to Steam would be lost and the supervisor would consider Home hung).
    A watchdog writes jobs that run longer than SLOW_S to the log once, with a stack.
    """

    BASE = 4
    CAP = 16
    STUCK_S = 5.0
    IDLE_S = 30.0
    SLOW_S = 30.0
    WATCH_S = 1.0

    def __init__(self, name: str = "couch-bg", base: int | None = None, cap: int | None = None,
                 stuck_s: float | None = None, slow_s: float | None = None,
                 idle_s: float | None = None, watch_s: float | None = None):
        self.name = name
        self.base = base or self.BASE
        self.cap = max(self.base, cap or self.CAP)
        self.stuck_s = self.STUCK_S if stuck_s is None else stuck_s
        self.slow_s = self.SLOW_S if slow_s is None else slow_s
        self.idle_s = self.IDLE_S if idle_s is None else idle_s
        self.watch_s = self.WATCH_S if watch_s is None else watch_s
        self._cond = threading.Condition()
        self._queue: collections.deque = collections.deque()
        self._workers: dict[threading.Thread, dict] = {}     # thread -> {"since", "what", "warned"}
        self._idle = 0
        self._closed = False
        self._counter = 0
        self._watching = False

    # ------------------------------------------------------------ Jobs
    def submit(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Future:
        fut: Future = Future()
        with self._cond:
            if self._closed:
                fut.set_exception(RuntimeError("Home is closing"))
                return fut
            self._queue.append((fut, fn, args, kwargs))
            self._grow()
            self._cond.notify()
            if not self._watching:
                self._watching = True
                threading.Thread(target=self._watch, name=self.name + "-watch", daemon=True).start()
        return fut

    def _grow(self) -> None:
        """Under the lock: enough threads for the waiting jobs? Hanging ones do not count."""
        if self._closed or self._idle >= len(self._queue):
            return
        now = time.monotonic()
        stuck = sum(1 for w in self._workers.values()
                    if w["since"] is not None and now - w["since"] >= self.stuck_s)
        alive = len(self._workers)
        if alive - stuck >= self.base or alive >= self.cap:
            return
        self._counter += 1
        t = threading.Thread(target=self._work, name="%s-%d" % (self.name, self._counter), daemon=True)
        self._workers[t] = {"since": None, "what": "", "warned": False}
        t.start()
        if stuck:
            _log.warning("Worker threads: %d have been hanging for over %.0f s, one more is added (%d)",
                         stuck, self.stuck_s, alive + 1)

    def _next(self, record: dict) -> tuple | None:
        """Under the lock: next job or None (thread should end)."""
        self._idle += 1
        try:
            idle_since = time.monotonic()
            while not self._queue:
                if self._closed:
                    return None
                if len(self._workers) > self.base and time.monotonic() - idle_since >= self.idle_s:
                    return None                 # surplus thread without work
                self._cond.wait(self.idle_s)
            item = self._queue.popleft()
        finally:
            self._idle -= 1
        record["since"] = time.monotonic()
        record["what"] = getattr(item[1], "__qualname__", None) or repr(item[1])
        record["warned"] = False
        return item

    def _work(self) -> None:
        me = threading.current_thread()
        try:
            while True:
                with self._cond:
                    record = self._workers[me]
                    item = self._next(record)
                if item is None:
                    return
                fut, fn, args, kwargs = item
                if fut.set_running_or_notify_cancel():
                    try:
                        value = fn(*args, **kwargs)
                    except BaseException as e:  # goes to whoever waits for the Future
                        fut.set_exception(e)
                    else:
                        fut.set_result(value)
                # A resting thread would otherwise hold job, Future with callbacks and result until
                # the next job (crash analysis H1, E99)
                item = fut = fn = args = kwargs = value = None
                with self._cond:
                    record["since"] = None
        finally:
            with self._cond:
                self._workers.pop(me, None)
                self._grow()                    # falls gerade jemand wartet

    # ------------------------------------------------------------ Watchdog
    def _watch(self) -> None:
        """Runs only while there is work: adds threads if all are hanging, and reports
        long jobs once with a stack."""
        while True:
            time.sleep(self.watch_s)
            with self._cond:
                busy = [(t, w) for t, w in self._workers.items() if w["since"] is not None]
                if self._closed or (not busy and not self._queue):
                    self._watching = False
                    return
                self._grow()
                now = time.monotonic()
                slow = []
                for t, w in busy:
                    if now - w["since"] >= self.slow_s and not w["warned"]:
                        w["warned"] = True
                        slow.append((t, w["what"], now - w["since"]))
            for t, what, seconds in slow:
                frame = sys._current_frames().get(t.ident or -1)
                stack = "".join(traceback.format_stack(frame)) if frame is not None else "(no stack)\n"
                _log.warning("Job %s has been running for %.0f s (thread %s):\n%s", what, seconds, t.name,
                             stack.rstrip())

    # ------------------------------------------------------------ Zustand, Ende
    def stats(self) -> dict:
        with self._cond:
            now = time.monotonic()
            busy = [w for w in self._workers.values() if w["since"] is not None]
            return {"threads": len(self._workers), "busy": len(busy), "queued": len(self._queue),
                    "stuck": sum(1 for w in busy if now - w["since"] >= self.stuck_s)}

    def shutdown(self) -> int:
        """Home ends: cancel what is waiting (CancelledError), do not wait for running threads."""
        with self._cond:
            self._closed = True
            dropped = list(self._queue)
            self._queue.clear()
            self._cond.notify_all()
        for fut, _fn, _args, _kwargs in dropped:
            fut.cancel()
        return len(dropped)


def background(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Future:
    """Runs fn in a worker thread. The Future may return an RPC method;
    whoever continues working themselves fetches the result into the main loop via GLib.idle_add."""
    global _pool
    if _pool is None:
        _pool = Pool()
    return _pool.submit(fn, *args, **kwargs)


def dedicated(fn: Callable[..., Any], *args: Any, name: str = "couch-own", **kwargs: Any) -> Future:
    """Like background(), but in a thread of its own just for this job: for what must never
    wait behind other jobs (power off, restart and the logind query for it)."""
    fut: Future = Future()

    def run() -> None:
        if not fut.set_running_or_notify_cancel():
            return
        try:
            value = fn(*args, **kwargs)
        except BaseException as e:
            fut.set_exception(e)
        else:
            fut.set_result(value)
    threading.Thread(target=run, name=name, daemon=True).start()
    return fut


def pool_stats() -> dict:
    """Numbers of the pool (for test control and the log)."""
    return _pool.stats() if _pool is not None else {"threads": 0, "busy": 0, "queued": 0, "stuck": 0}


def shutdown_pool() -> int:
    """At the end of Home: cancel waiting jobs. Returns their number."""
    return _pool.shutdown() if _pool is not None else 0


class WriteBehind:
    """Writes files atomically in a thread of its own, so that the fsync never holds up the
    main loop (settings.json, library.json, library-cache.json; under load an fsync can also take
    tenths of a second at times). The last state counts per path: what changes faster than
    it is written skips intermediate states.

        writer = WriteBehind()
        writer.write(path, text)        # returns immediately
        writer.flush(3.0)               # before the end of Home: waits until everything is on disk
    """

    def __init__(self, name: str = "couch-write"):
        self._name = name
        self._cond = threading.Condition()
        self._pending: dict[str, tuple[bytes | str, int]] = {}
        self._busy = False
        self._thread: threading.Thread | None = None

    def write(self, path: str, data: bytes | str, mode: int = 0o600) -> None:
        with self._cond:
            self._pending.pop(path, None)       # new state replaces the waiting one, appended at the back
            self._pending[path] = (data, mode)
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._run, name=self._name, daemon=True)
                self._thread.start()
            self._cond.notify_all()

    def _run(self) -> None:
        while True:
            with self._cond:
                while not self._pending:
                    self._busy = False
                    self._cond.notify_all()
                    self._cond.wait()
                path = next(iter(self._pending))
                data, mode = self._pending.pop(path)
                self._busy = True
            try:
                write_atomic(path, data, mode)
            except Exception as e:              # full disk or the like: the value stays valid in memory
                _log.error("%s could not be saved: %s", path, e)

    def flush(self, timeout: float = 5.0) -> bool:
        """Waits until nothing is pending. False if that did not succeed within timeout seconds."""
        end = time.monotonic() + max(0.0, timeout)
        with self._cond:
            while self._pending or self._busy:
                left = end - time.monotonic()
                if left <= 0:
                    return False
                self._cond.wait(left)
        return True


def write_atomic(path: str, data: bytes | str, mode: int = 0o600, replace: bool = True) -> None:
    """Temp file in the same folder + rename: readers never see a half file. replace=False: never over an
    existing file (installer/trash.rename_noreplace); if path already exists, FileExistsError, and nothing changes."""
    if isinstance(data, str):
        data = data.encode("utf-8")
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, mode=0o700, exist_ok=True)
    tmp = "%s.tmp-%d-%d" % (path, os.getpid(), threading.get_ident())
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        if replace:
            os.replace(tmp, path)
        else:
            from .installer import trash
            trash.rename_noreplace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
