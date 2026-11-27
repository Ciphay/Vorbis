""""Now playing ..." via the local RPC interface of the Discord client (E139).

This is the way Discord itself offers for Rich Presence: a Unix socket of the running client, carrying frames made of
command (uint32, little endian), length (uint32, little endian) and JSON. First the handshake (command 0,
{"v": 1, "client_id": <Application ID>}), Discord answers with DISPATCH/READY; then SET_ACTIVITY (command 1) with the
game or with activity null to clear. No account, token or login is needed for this: the client shows
the activity for the logged-in user, under the name of the Application ("Vorbis OS").

Sockets: $XDG_RUNTIME_DIR/discord-ipc-0..9, then $XDG_RUNTIME_DIR/app/com.discordapp.Discord/discord-ipc-0..9 (that is where
the Flatpak's start script sets up its forwarding; Bazzite already points discord-ipc-0 there).

Presence has its own worker thread: set_game(), clear() and close() only remember what should apply, and return
immediately. The thread only connects when there is something to show, and disconnects again after clearing (Discord
clears the activity of a disconnected client anyway). Errors appear only in the log; the next change tries
again, otherwise at the earliest after RETRY_S. The main loop never waits for Discord.
"""
from __future__ import annotations

import json
import logging
import os
import socket
import struct
import threading
import time
import uuid
from typing import Any, Callable

from . import FLATPAK

log = logging.getLogger("couch.discord")

OP_HANDSHAKE, OP_FRAME, OP_CLOSE, OP_PING, OP_PONG = 0, 1, 2, 3, 4
HEADER = struct.Struct("<II")
MAX_FRAME = 64 * 1024               # replies are small; anything larger is not Discord
TIMEOUT_S = 2.0                     # per connection setup, handshake and reply
RETRY_S = 15.0                      # after an error without a new change, at the earliest this late once more
MAX_DETAILS = 128                   # Discord accepts at most 128 characters


class IpcError(Exception):
    """Discord is unreachable or refuses (sentence for the log only)."""


def pack(op: int, payload: Any) -> bytes:
    data = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return HEADER.pack(int(op), len(data)) + data


def _read_exact(sock: Any, size: int) -> bytes:
    out = b""
    while len(out) < size:
        chunk = sock.recv(size - len(out))
        if not chunk:
            raise IpcError("Connection closed by Discord")
        out += chunk
    return out


def read_frame(sock: Any) -> tuple[int, dict]:
    """Read one frame: (command, JSON as dict). IpcError on nonsense."""
    op, size = HEADER.unpack(_read_exact(sock, HEADER.size))
    if size > MAX_FRAME:
        raise IpcError("Frame too large (%d bytes)" % size)
    try:
        data = json.loads(_read_exact(sock, size).decode("utf-8")) if size else {}
    except (UnicodeDecodeError, ValueError) as e:
        raise IpcError("not JSON: %s" % e) from None
    return op, data if isinstance(data, dict) else {}


def socket_paths(runtime_dir: str) -> list[str]:
    """Where the client may listen, in this order (duplicates via links only once)."""
    out: list[str] = []
    seen: set[str] = set()
    for base in (runtime_dir, os.path.join(runtime_dir, "app", FLATPAK)):
        for n in range(10):
            path = os.path.join(base, "discord-ipc-%d" % n)
            real = os.path.realpath(path)
            if real in seen:
                continue
            seen.add(real)
            out.append(path)
    return out


def activity(title: str, start: float | None) -> dict:
    """A game's activity: title as details, start time in seconds (like the Rich Presence libraries)."""
    act: dict = {"details": str(title or "")[:MAX_DETAILS] or "game"}
    if start:
        act["timestamps"] = {"start": int(start)}
    return act


def _connect_unix(path: str) -> Any:
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(TIMEOUT_S)
    try:
        sock.connect(path)
    except OSError:
        sock.close()
        raise
    return sock


class Presence:
    """"Now playing" activity in the background. client_id() and paths() are queried in the thread (anew every time:
    a changed Application ID applies at the next change)."""

    def __init__(self, client_id: Callable[[], str], paths: Callable[[], list], *,
                 connect: Callable[[str], Any] | None = None, pid: int | None = None,
                 clock: Callable[[], float] = time.monotonic):
        self._client_id = client_id
        self._paths = paths
        self._connect = connect or _connect_unix
        self._pid = pid if pid is not None else os.getpid()
        self._clock = clock
        self._cond = threading.Condition()
        self._wanted: dict | None = None        # the activity that should apply (None = none)
        self._serial = 0                        # counts every change
        self._done = 0                          # the last change completed (0: none yet, nothing to do)
        self._failed = -1                       # the last change that failed
        self._closed = False
        self._sock: Any = None
        self._sock_id = ""                      # Application ID of the open connection
        self._retry_at = 0.0
        self.sent: list[dict | None] = []       # for tests and the log: what was accepted last
        self._thread = threading.Thread(target=self._run, name="discord-ipc", daemon=True)
        self._thread.start()

    # ------------------------------------------------------------ interface (returns immediately)
    def set_game(self, title: str, start: float | None = None) -> None:
        self._want(activity(title, start))

    def clear(self) -> None:
        self._want(None)

    def close(self) -> None:
        with self._cond:
            self._closed = True
            self._cond.notify_all()

    def wait_idle(self, timeout: float = 5.0) -> bool:
        """Tests only: until the last change is done or has failed once."""
        end = time.monotonic() + timeout
        with self._cond:
            while self._serial not in (self._done, self._failed) and not self._closed:
                left = end - time.monotonic()
                if left <= 0:
                    return False
                self._cond.wait(min(left, 0.05))
        return True

    def _want(self, act: dict | None) -> None:
        with self._cond:
            if self._closed:
                return
            self._wanted = act
            self._serial += 1
            self._retry_at = 0.0                # a new change tries immediately
            self._cond.notify_all()

    # ------------------------------------------------------------ Thread
    def _run(self) -> None:
        while True:
            with self._cond:
                while not self._closed and (self._done == self._serial or self._clock() < self._retry_at):
                    wait = None if self._done == self._serial else max(0.05, self._retry_at - self._clock())
                    self._cond.wait(wait)
                if self._closed:
                    break
                serial, wanted = self._serial, self._wanted
            try:
                ok = self._apply(wanted)
            except Exception:  # noqa: BLE001 (the unexpected costs only this change, never the thread)
                log.exception("Discord: \"Now playing\"")
                self._drop()
                ok = False
            with self._cond:
                if ok:
                    self._done = serial
                else:
                    self._failed = serial
                    self._retry_at = self._clock() + RETRY_S
                self._cond.notify_all()
        self._drop()

    def _apply(self, wanted: dict | None) -> bool:
        """Show or clear. True = done (also: nothing to do)."""
        cid = ""
        try:
            cid = str(self._client_id() or "")
        except Exception:  # noqa: BLE001
            log.exception("Discord: Application ID")
        if wanted is None:
            if self._sock is not None:
                try:
                    self._command(None)
                except (OSError, IpcError) as e:
                    log.info("Discord: clearing activity: %s", e)
                self._drop()
            self.sent.append(None)
            return True
        if not cid:
            self._drop()                        # no Application ID: show nothing
            return True
        try:
            if self._sock is None or self._sock_id != cid:
                self._drop()
                self._open(cid)
            self._command(wanted)
        except (OSError, IpcError) as e:
            log.info("Discord: \"Now playing\" not set: %s", e)
            self._drop()
            return False
        self.sent.append(wanted)
        return True

    def _open(self, cid: str) -> None:
        last: Exception | None = None
        for path in self._paths() or []:
            try:
                sock = self._connect(path)
            except OSError as e:
                last = e
                continue
            try:
                sock.sendall(pack(OP_HANDSHAKE, {"v": 1, "client_id": cid}))
                op, data = read_frame(sock)
                if op == OP_CLOSE or data.get("evt") != "READY":
                    raise IpcError("handshake rejected: %s" % (data.get("message") or data.get("evt") or op))
            except (OSError, IpcError, struct.error):
                sock.close()
                raise
            self._sock, self._sock_id = sock, cid
            log.info("Discord: connected via %s", path)
            return
        raise IpcError("no Discord socket reachable (%s)" % (last or "none there"))

    def _command(self, act: dict | None) -> None:
        nonce = str(uuid.uuid4())
        self._sock.sendall(pack(OP_FRAME, {"cmd": "SET_ACTIVITY", "args": {"pid": self._pid, "activity": act},
                                           "nonce": nonce}))
        for _ in range(8):                      # other things may come in between (PING, foreign events)
            op, data = read_frame(self._sock)
            if op == OP_PING:
                self._sock.sendall(pack(OP_PONG, data))
                continue
            if op == OP_CLOSE:
                raise IpcError("Discord trennt: %s" % (data.get("message") or data.get("code")))
            if data.get("nonce") == nonce:
                if data.get("evt") == "ERROR":
                    err = data.get("data")
                    raise IpcError("rejected: %s" % ((err.get("message") if isinstance(err, dict) else err) or "?"))
                return
        raise IpcError("no reply to SET_ACTIVITY")

    def _drop(self) -> None:
        sock, self._sock, self._sock_id = self._sock, None, ""
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
