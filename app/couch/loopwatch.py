"""Watchdog for the GLib main loop: measures how long it goes without getting a turn, and
writes stalls with the culprit's Python stack to the log.

Fine-grained (TICK_MS, from LIMIT_MS) only in check mode (COUCH_TEST=1) or with COUCH_LOOP_WATCH=1. In
normal operation a coarse version runs (start_quiet: every QUIET_TICK_MS, stalls from
QUIET_LIMIT_MS), because the main loop stood still for seconds on the TV and nobody saw where
(2026-10-18, “The main loop isn't responding”); COUCH_LOOP_WATCH=0 switches that off as well.
Two parts:

- A timer in the main loop (every TICK_MS) records when it last ran. If it arrives
  later than planned, the loop stood still at least that long ("ms"); because a stall can also
  begin shortly after a run, at most TICK_MS longer. So reporting already starts
  at LIMIT_MS - TICK_MS: nothing above LIMIT_MS gets through.
- A thread checks every few milliseconds. If the timer is overdue by that much, it
  captures the main thread's stack (sys._current_frames): it shows which call is
  holding the loop up right now. When the loop gets its turn again, the duration is added.

If the culprit holds the interpreter lock (C code without releasing it), the thread does not
get its turn either; then the stall appears without a stack ("kein Stapel").
- In addition a probe at the lowest priority (GLib.idle_add): on 2026-10-19 the loop kept
  running (no stalls), but idle jobs did not get their turn for minutes, because something
  with higher priority was constantly ready. If the probe waits longer than IDLE_LIMIT_S, the
  watchdog writes that to the log, with the most frequent places where the main thread stood
  during that time (samples; "in GLib/GTK" means: no Python callback, but C code of the loop).

    watch = loopwatch.start()            # in the main loop, after assembly
    watch.report()                       # {"limit_ms", "ticks", "count", "max_ms", "items": [...]}
    watch.reset()

The check control hands that out as the command "stalls [reset]" (ui/testctl.py).
"""
from __future__ import annotations

import os
import sys
import threading
import time
import traceback
from typing import Any

from . import log, paths

_log = log.get("loopwatch")

TICK_MS = 20
QUIET_TICK_MS = 250
QUIET_LIMIT_MS = 1500.0
LIMIT_MS = 100.0                # stalls that can last this long are reported
KEEP = 60                       # so viele Aussetzer bleiben im Speicher
IDLE_LIMIT_S = 3.0              # an idle job may wait this long before it is reported
IDLE_SAMPLES = 400              # at most this many samples per report


def wanted() -> bool:
    return paths.control_enabled() or os.environ.get("COUCH_LOOP_WATCH") == "1"


def _limit() -> float:
    try:
        return max(20.0, float(os.environ.get("COUCH_LOOP_LIMIT_MS", "") or LIMIT_MS))
    except ValueError:
        return LIMIT_MS


class LoopWatch:
    def __init__(self, limit_ms: float | None = None, tick_ms: int = TICK_MS):
        self.limit_ms = float(limit_ms if limit_ms is not None else _limit())
        self.tick_ms = int(tick_ms)
        # threshold for the measured minimum duration (see module header)
        self.limit = max(10.0, self.limit_ms - self.tick_ms) / 1000.0
        self._main = threading.main_thread().ident
        self._last = time.monotonic()
        self._lock = threading.Lock()
        self._items: list[dict] = []
        self._pending: dict | None = None       # Stapel eines laufenden Aussetzers
        self._count = 0
        self._max = 0.0
        self._ticks = 0
        self._stop = threading.Event()
        self._source = 0
        self._thread: threading.Thread | None = None
        self.started = time.time()
        self._idle_sent: float | None = None    # probe with idle priority in flight since
        self._idle_told = False                 # this wait has already been reported
        self._idle_samples: dict[str, int] = {}
        self._idle_waits = 0
        self._idle_max = 0.0

    # ------------------------------------------------------------ Start and end
    def start(self) -> "LoopWatch":
        from gi.repository import GLib
        self._main = threading.get_ident()
        self._last = time.monotonic()
        self._source = GLib.timeout_add(self.tick_ms, self._tick)
        self._thread = threading.Thread(target=self._watch, name="couch-loopwatch", daemon=True)
        self._thread.start()
        _log.info("Main loop watchdog running (reports stalls from %.0f ms)", self.limit_ms)
        return self

    def stop(self) -> None:
        self._stop.set()
        if self._source:
            from gi.repository import GLib
            try:
                GLib.source_remove(self._source)
            except Exception:
                pass
            self._source = 0

    # ------------------------------------------------------------ Hauptschleife
    def _tick(self) -> bool:
        now = time.monotonic()
        gap = now - self._last
        self._last = now
        self._ticks += 1
        # TICK_MS spacing is intended; anything beyond it means someone held the loop up
        held = gap - self.tick_ms / 1000.0
        if held >= self.limit:
            self._record(held)
        else:
            with self._lock:
                self._pending = None
        if self._idle_sent is None:
            from gi.repository import GLib
            self._idle_sent = now
            GLib.idle_add(self._idle_probe)     # priority G_PRIORITY_DEFAULT_IDLE, like all callbacks so far
        return not self._stop.is_set()

    def _idle_probe(self) -> bool:
        sent, self._idle_sent = self._idle_sent, None
        waited = time.monotonic() - sent if sent is not None else 0.0
        if waited >= IDLE_LIMIT_S:
            with self._lock:
                samples, self._idle_samples = self._idle_samples, {}
                self._idle_told = False
                self._idle_waits += 1
                self._idle_max = max(self._idle_max, waited)
            _log.warning("Idle jobs waited %.1f s (loop was running, something with priority was constantly ready)%s",
                         waited, _top(samples))
        return False

    def _record(self, seconds: float) -> None:
        with self._lock:
            pending, self._pending = self._pending, None
            stack = pending["stack"] if pending else []
            item = {"ms": round(seconds * 1000.0, 1), "time": round(time.time(), 3),
                    "since_start": round(time.time() - self.started, 2), "stack": stack}
            self._items.append(item)
            del self._items[:-KEEP]
            self._count += 1
            self._max = max(self._max, seconds)
        where = stack[-1] if stack else "no stack (C code or interpreter lock held)"
        _log.warning("Main loop stood still for at least %.0f ms: %s", seconds * 1000.0, where)
        if stack:
            _log.info("Stack of the stall:\n  %s", "\n  ".join(stack))

    # ------------------------------------------------------------ Thread
    def step(self) -> float:
        """Interval of the thread's checks. Fine in check mode (20 ms); in coarse operation in step
        with the timer (250 ms), otherwise it would wake the process 50 times per second (E99)."""
        return max(0.02, min(self.limit / 4, self.tick_ms / 1000.0))

    def _watch(self) -> None:
        step = self.step()
        while not self._stop.wait(step):
            self._watch_idle()
            late = time.monotonic() - self._last - self.tick_ms / 1000.0
            if late < self.limit:
                continue
            with self._lock:
                if self._pending is not None:
                    continue                    # this stall already has its stack
            frame = sys._current_frames().get(self._main)
            if frame is None:
                continue
            stack = ["%s:%d %s" % (_short(f.filename), f.lineno or 0, f.name)
                     for f in traceback.extract_stack(frame)][-14:]
            with self._lock:
                self._pending = {"stack": stack}

    def _watch_idle(self) -> None:
        """Samples while the idle probe waits too long; report once, even if it
        never gets its turn again."""
        sent = self._idle_sent
        if sent is None or time.monotonic() - sent < IDLE_LIMIT_S:
            return
        frame = sys._current_frames().get(self._main)
        where = "in GLib/GTK"
        if frame is not None:
            stack = traceback.extract_stack(frame)
            inner = [f for f in stack if not f.filename.endswith(("threading.py", "Gtk.py", "GLib.py"))]
            if inner and inner[-1].name not in ("run", "main", "_run"):
                where = " < ".join("%s:%d %s" % (_short(f.filename), f.lineno or 0, f.name) for f in inner[-3:][::-1])
        with self._lock:
            if sum(self._idle_samples.values()) < IDLE_SAMPLES:
                self._idle_samples[where] = self._idle_samples.get(where, 0) + 1
            told, self._idle_told = self._idle_told, True
            samples = dict(self._idle_samples)
        if not told:
            _log.warning("Idle jobs have not run for %.0f s%s", IDLE_LIMIT_S, _top(samples))

    # ------------------------------------------------------------ Auskunft
    def report(self) -> dict:
        with self._lock:
            return {"limit_ms": self.limit_ms, "tick_ms": self.tick_ms, "ticks": self._ticks,
                    "count": self._count, "max_ms": round(self._max * 1000.0, 1),
                    "idle_waits": self._idle_waits, "idle_max_s": round(self._idle_max, 2),
                    "items": [dict(i) for i in self._items]}

    def reset(self) -> None:
        with self._lock:
            self._items.clear()
            self._count = 0
            self._max = 0.0
            self._pending = None


def _top(samples: dict) -> str:
    """The most frequent samples as an appendix for the log."""
    if not samples:
        return ""
    total = sum(samples.values())
    best = sorted(samples.items(), key=lambda kv: -kv[1])[:4]
    return "; main thread was at: " + "; ".join("%s (%d of %d)" % (w, n, total) for w, n in best)


def _short(path: str) -> str:
    """Keep paths in the stack short: from "couch/" on, or just the file name."""
    marker = os.sep + "couch" + os.sep
    if marker in path:
        return "couch/" + path.rsplit(marker, 1)[1]
    return os.path.basename(path)


def start(limit_ms: float | None = None) -> Any:
    """Starts the watchdog if it is wanted; otherwise None. Never raises."""
    if not wanted():
        return None
    try:
        return LoopWatch(limit_ms).start()
    except Exception:
        _log.exception("Main loop watchdog does not start")
        return None


def start_quiet() -> Any:
    """Coarse version for normal operation (see module header); None at COUCH_LOOP_WATCH=0."""
    if os.environ.get("COUCH_LOOP_WATCH") == "0":
        return None
    try:
        return LoopWatch(QUIET_LIMIT_MS, QUIET_TICK_MS).start()
    except Exception:
        _log.exception("Main loop watchdog does not start")
        return None
