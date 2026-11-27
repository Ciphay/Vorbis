"""Aurelia bridge as a service: prewarm, connection state, systemd service, diagnostics. Hooked in via wiring.PARTS.

Uses `aurelia --json bridge prewarm|status` and `aurelia --json service status|install`.
RPC:
    bridge.prewarm {id}     -> {ok}   "steam:<appid>" entries only; at most once per PREWARM_EVERY_S per game
    bridge.status {}        -> {ok, online, queued, sessions: [...], accounts: [...], service}
    bridge.service {}       -> {ok, installed, enabled, active}
    bridge.service.install {} -> {ok, message?}
Event: bridge.connection {online, queued}: only when it changes, while a game with a bridge session is open.
"""
from __future__ import annotations

import json
import subprocess
import threading
import time
from typing import Any, Callable

from . import log

_log = log.get("wiring.bridge")

PREWARM_EVERY_S = 600.0
POLL_S = 20.0
CMD_TIMEOUT_S = 30.0
MSG_NO_AURELIA = "Aurelia isn't available."
MSG_INSTALL_FAILED = "The Aurelia service couldn't be installed."


class BridgePart:
    def __init__(self, wiring: Any, run: Callable = subprocess.run, exe: str = "", clock: Callable[[], float] = time.monotonic):
        self.wiring = wiring
        self.app = wiring.app
        self._run = run
        self._exe = exe
        self._clock = clock
        self._seen: dict[int, float] = {}
        self._lock = threading.Lock()
        self._last: tuple[bool, int] | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def exe(self) -> str:
        if self._exe:
            return self._exe
        from .launch import aurelia_binary
        return aurelia_binary(self.app)

    def _json(self, *args: str) -> Any:
        exe = self.exe()
        if not exe:
            return None
        try:
            done = self._run([exe, "--json", *args], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                             timeout=CMD_TIMEOUT_S)
            return json.loads(done.stdout or "null") if done.returncode == 0 else None
        except Exception:  # noqa: BLE001
            _log.warning("aurelia %s failed", " ".join(args), exc_info=True)
            return None

    # ------------------------------------------------------------ prewarm
    def prewarm(self, entry_id: str) -> dict:
        if not str(entry_id).startswith("steam:"):
            return {"ok": False}
        try:
            appid = int(str(entry_id).split(":", 1)[1])
        except ValueError:
            return {"ok": False}
        now = self._clock()
        with self._lock:
            if now - self._seen.get(appid, -1e9) < PREWARM_EVERY_S:
                return {"ok": True, "skipped": True}
            self._seen[appid] = now
        res = self._json("bridge", "prewarm", "--app", str(appid))
        return {"ok": res is not None}

    # ------------------------------------------------------------ status
    def status(self) -> dict:
        if not self.exe():
            return {"ok": False, "message": MSG_NO_AURELIA}
        data = self._json("bridge", "status")
        if not isinstance(data, dict):
            return {"ok": False, "message": MSG_NO_AURELIA}
        sessions = data.get("sessions") or []
        queued = sum(int(a.get("queued") or 0) for a in data.get("accounts") or [])
        online = all(bool(s.get("online", True)) for s in sessions) if sessions else True
        return {"ok": True, "online": online, "queued": queued, "sessions": sessions,
                "accounts": data.get("accounts") or [], "declared": data.get("declared_apps") or [],
                "systemd": bool(data.get("managed_by_systemd"))}

    # ------------------------------------------------------------ service
    def service(self) -> dict:
        data = self._json("service", "status")
        if not isinstance(data, dict):
            return {"ok": False, "installed": False, "enabled": False, "active": False}
        return {"ok": True, "installed": bool(data.get("installed")), "enabled": data.get("enabled") == "enabled",
                "active": data.get("socket") == "active"}

    def service_install(self) -> dict:
        if not self.exe():
            return {"ok": False, "message": MSG_NO_AURELIA}
        if self._json("service", "install") is None:
            return {"ok": False, "message": MSG_INSTALL_FAILED}
        return {"ok": True}

    # ------------------------------------------------------------ connection event
    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._poll, name="bridge-poll", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _poll(self) -> None:
        while not self._stop.wait(POLL_S):
            procs = getattr(self.app, "procs", None)
            try:
                running = any(str(getattr(r, "entry_id", "")).startswith("steam:") for r in (procs.running() if procs else []))
            except Exception:  # noqa: BLE001
                running = False
            if running:
                self.check()
            else:
                self._last = None

    def check(self) -> None:
        st = self.status()
        if not st.get("ok") or not st.get("sessions"):
            return
        cur = (bool(st["online"]), int(st["queued"]))
        if cur != self._last:
            self._last = cur
            self.app.rpc.emit("bridge.connection", {"online": cur[0], "queued": cur[1]})


_PART: BridgePart | None = None


def service_note(app: Any) -> str:
    """One line for Settings › Connected accounts."""
    if _PART is None:
        return ""
    st = _PART.service()
    if not st["ok"]:
        return "Unknown"
    return "On" if st["installed"] and st["enabled"] else "Off"


def service_install_now(app: Any) -> str | None:
    """Install the service; None when it worked, else the message."""
    if _PART is None:
        return MSG_NO_AURELIA
    res = _PART.service_install()
    return None if res.get("ok") else str(res.get("message") or MSG_INSTALL_FAILED)


def connection_note(app: Any) -> str:
    """Connection of the open game to Steam, for the diagnostics row; "" with no game open."""
    if _PART is None:
        return ""
    st = _PART.status()
    if not st.get("ok") or not st.get("sessions"):
        return ""
    text = "Online" if st["online"] else "Offline"
    return text + (" · %d waiting to send" % st["queued"] if st["queued"] else "")


def extend(wiring: Any) -> None:
    global _PART
    part = BridgePart(wiring)
    _PART = part
    wiring.bridge_part = part

    def bg(fn):
        return lambda params: wiring._bg(fn, params or {})

    rpc = wiring.app.rpc
    rpc.register("bridge.prewarm", bg(lambda p: part.prewarm(str(p.get("id") or ""))))
    rpc.register("bridge.status", bg(lambda p: part.status()))
    rpc.register("bridge.service", bg(lambda p: part.service()))
    rpc.register("bridge.service.install", bg(lambda p: part.service_install()))
    wiring.shutdown_hooks.append(part.stop)
    part.start()
