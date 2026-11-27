"""Sleep timer (E107, part P8): wiring, hooked in via wiring.PARTS.

  RPC power.timer {minutes}     0 = off; 15, 30, 60, 90, 120 → {ok, until | None, minutes}
  sys.state.sleep_timer         {until: <Unix seconds>, minutes} | None
  power.menu                    last entry "sleep-timer" with note and timer (power.py)
  <state>/sleep-timer.json      {until, minutes}: survives a restart of Home

The tick itself lives in idle.IdleWatch (check every 10 s, same deferral reasons and same
suspend path as for idling, E82). wiring_settings.started() creates the IdleWatch only after the
parts are hooked in: the service therefore binds late to wiring.idle (after the ready signal
and on every call), until then it holds the state itself.

At startup a stored timer is only adopted if it lies in the future (never sleep right after
a crash; even then the notice comes first, the sleep a minute later).
"""
from __future__ import annotations

import json
import os
import threading
import time
from typing import Any, Callable

from . import log, paths, system
from .power import TIMER_CHOICES
from .rpc import RpcError

_log = log.get("sleeptimer")

FILE_NAME = "sleep-timer.json"
NOT_HERE = "The Sleep timer isn't available here."
NO_SUSPEND = "This computer doesn't allow sleep."
BAD_MINUTES = "This time isn't available for the sleep timer."
# Headroom for a stored timer: at most the longest choice (plus one minute) ahead
MAX_AHEAD_S = max(TIMER_CHOICES) * 60 + 60


def timer_file() -> str:
    return os.path.join(paths.state_dir(), FILE_NAME)


def _minutes(raw: Any) -> int | None:
    """Valid choice from TIMER_CHOICES or None (also bool, text, fractions)."""
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    try:
        value = int(raw)
    except (ValueError, OverflowError):     # nan, inf
        return None
    return value if value == raw and value in TIMER_CHOICES else None


def read_saved(path: str, now: float) -> dict | None:
    """Stored timer {until, minutes}, if it is valid and lies in the future."""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        _log.warning("%s unreadable, timer discarded", path)
        return None
    if not isinstance(data, dict):
        return None
    until, minutes = data.get("until"), _minutes(data.get("minutes"))
    if isinstance(until, bool) or not isinstance(until, (int, float)) or not minutes:
        return None
    if not now < until <= now + MAX_AHEAD_S:
        return None                     # expired (crash, switched off) or absurdly far ahead
    return {"until": float(until), "minutes": minutes}


class SleepTimer:
    """State of the timer (main loop). wiring: app (state, power), idle (late), _bg."""

    def __init__(self, wiring: Any, wall: Callable[[], float] | None = None, path: str | None = None):
        self.wiring = wiring
        self.app = wiring.app
        self.wall = wall or time.time
        self.path = path or timer_file()
        self.until: float | None = None
        self.minutes = 0
        self._bound: Any = None
        self._write_lock = threading.Lock()

    # ------------------------------------------------------------ State
    def info(self) -> dict | None:
        if self.until is None:
            return None
        return {"until": self.until, "minutes": self.minutes}

    def idle(self) -> Any:
        """The wiring's IdleWatch, linked to the state when first seen."""
        idle = getattr(self.wiring, "idle", None)
        if idle is None or not callable(getattr(idle, "set_timer", None)):
            return None
        if idle is not self._bound:
            self._bound = idle
            idle.on_timer = self._from_idle
            idle.set_timer(self.until)
            if self.until is not None:
                _log.info("Sleep timer bound to idling (%.0f s left)", self.until - self.wall())
        return idle

    def available(self) -> bool:
        return self.idle() is not None

    def after_ready(self) -> None:
        """After the ready signal: bind to the IdleWatch. If there is none (dummy services),
        a stored timer is dropped instead of lingering as a moon that never fires."""
        if self.idle() is None and self.until is not None:
            _log.warning("Sleep timer discarded: no idle service")
            self.until, self.minutes = None, 0
            self._publish()
            self._save()

    def restore(self) -> None:
        """At startup: adopt a stored timer or (if expired) remove the file."""
        saved = read_saved(self.path, self.wall())
        if saved is None:
            if os.path.lexists(self.path):
                self._save()
            return
        self.until, self.minutes = saved["until"], saved["minutes"]
        _log.info("Sleep timer restored: %d min, %.0f s left", self.minutes, self.until - self.wall())
        self._publish()
        self.idle()

    # ------------------------------------------------------------ Changing
    def set(self, minutes: int) -> dict:
        """power.timer: 0 = off, otherwise minutes minutes from now (a new choice replaces the old one)."""
        if minutes:
            if self.idle() is None:
                raise RpcError(NOT_HERE, "Unavailable")
            power = getattr(self.app, "power", None)
            can = getattr(power, "can_do", None)
            if callable(can) and can("suspend") is False:
                raise RpcError(NO_SUSPEND, "Unavailable")
            self.until = self.wall() + minutes * 60
            self.minutes = minutes
            _log.info("Ruhemodus-Timer: in %d min", minutes)
        else:
            if self.until is not None:
                _log.info("Sleep timer off")
            self.until, self.minutes = None, 0
        idle = self.idle()
        if idle is not None:
            idle.set_timer(self.until)
        self._publish()
        self._save()
        return {"ok": True, "until": self.until, "minutes": self.minutes}

    def _from_idle(self, until: float | None) -> None:
        """IdleWatch changed the timer itself (deferred, fired, woke up)."""
        if until is None:
            self.until, self.minutes = None, 0
        else:
            self.until = float(until)
        self._publish()
        self._save()

    def _publish(self) -> None:
        try:
            self.app.state.update(sleep_timer=self.info())
        except Exception:
            _log.exception("sys.state.sleep_timer")

    def _save(self) -> None:
        """In the worker thread (write_atomic writes with fsync). Each job writes the state as of
        the time of its execution: jobs in a different order still end at the newest."""
        bg = getattr(self.wiring, "_bg", None)
        if callable(bg):
            try:
                bg(self._write)
                return
            except Exception:
                _log.exception("Ruhemodus-Timer ablegen")
        self._write()

    def _write(self) -> None:
        with self._write_lock:
            info = self.info()
            try:
                if info is None:
                    try:
                        os.unlink(self.path)        # a file of our own, nothing recursive
                    except FileNotFoundError:
                        pass
                else:
                    system.write_atomic(self.path, json.dumps(info) + "\n")
            except OSError as e:
                _log.warning("%s not writable: %s", self.path, e)


def extend(wiring: Any, wall: Callable[[], float] | None = None) -> None:
    """RPC power.timer, sys.state.sleep_timer, entry in the power menu (blueprint 4.3, 9.2).
    wall only for tests (wall clock)."""
    app = wiring.app
    svc = SleepTimer(wiring, wall=wall)
    wiring.sleep_timer = svc
    power = getattr(app, "power", None)
    if power is not None:
        power.sleep_timer = svc
    svc.restore()

    def power_timer(params: dict) -> dict:
        minutes = _minutes((params or {}).get("minutes"))
        if minutes is None:
            raise RpcError(BAD_MINUTES, "BadValue")
        return svc.set(minutes)
    app.rpc.register("power.timer", power_timer)
    # The IdleWatch is created in wiring_settings.started(), after this hooking in
    wiring.after_ready.append(svc.after_ready)
