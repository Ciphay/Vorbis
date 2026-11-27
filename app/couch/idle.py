"""Idle: screensaver and sleep mode (request 2026-10-21: automatically go to sleep like
on the console; "When idle starts, a screensaver should start").

Operation is the same as on the console: the controller (input service idle_seconds). After
ui.saver_after minutes the screensaver covers Home or the game (overlay, passive: the
game keeps running, the first press closes it; evdev readers do not get it, hidraw readers such as
Proton in controller mode "direct" do, Shell.open_saver). After power.sleep_after
minutes (power.sleep_after_media for media apps) the console goes to sleep, a minute
before that a notification appears.

What is in front decides:
  Home, game, emulator       screensaver and sleep (power.sleep_after)
  YouTube, Kodi, browser     sleep only (power.sleep_after_media): while watching nobody
                              presses a key, the saver would sit over the film
  Desktop, tools             never: there you work with keyboard and mouse, which Home does not see

Never sleep while something is working (blockers: installation, download, file job,
system update, power on/off) or a program blocks it at logind. After start-up and after
waking up the idle time is counted anew (the monotonic clock stands still during sleep).

Sleep timer (E107): set_timer(until) by wall clock (survives sleep and a
restart of Home, wiring_sleeptimer stores it). A minute before, the notification; from until
the same postpone reasons as for idle, then postponed in TIMER_POSTPONE_S steps;
otherwise the same suspend callback. Afterwards and after waking the timer is off. A key press in
the last minute does not extend it (unlike with idle).
"""
from __future__ import annotations

import json
import time
from typing import Any, Callable

from . import log

_log = log.get("idle")

CHECK_MS = 10_000
WARN_S = 60
MAX_MINUTES = 24 * 60
SAVER_KINDS = (None, "game", "emulator")
SLEEP_KEYS = {None: "power.sleep_after", "game": "power.sleep_after", "emulator": "power.sleep_after",
              "media": "power.sleep_after_media", "browser": "power.sleep_after_media"}
# E107: sleep timer
TIMER_POSTPONE_S = 300              # postponing happens in 5-minute steps
TIMER_TITLE = "Sleep timer"
TIMER_WARN = "The console will go to sleep in one minute. Cancel in the Power menu."
TIMER_HELD = "Ruhemodus aufgeschoben: %s"


def minutes(raw: Any) -> float:
    """Value of a setting in minutes; anything unusable means 0 = never."""
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return 0.0
    return float(raw) if 0 < raw <= MAX_MINUTES else 0.0


class IdleWatch:
    """sched: later(ms, fn)/cancel/now (Shell); front_kind() -> None (Home) or LaunchSpec.kind;
    saver: open() -> bool, close(), is_open(); blockers() -> [reason]; notify(title, body);
    suspend() sends the console to sleep; wall() wall clock of the sleep timer (E107,
    default time.time). on_timer(until | None) reports when the timer changes by itself
    (postponed, fired, off after waking); set by wiring_sleeptimer."""

    def __init__(self, sched: Any, config: Any, idle_seconds: Callable[[], float],
                 front_kind: Callable[[], str | None], saver: Any, blockers: Callable[[], list],
                 notify: Callable[[str, str], None], suspend: Callable[[], None],
                 wall: Callable[[], float] | None = None):
        self.sched, self.config = sched, config
        self.idle_seconds, self.front_kind = idle_seconds, front_kind
        self.saver, self.blockers, self.notify, self.suspend = saver, blockers, notify, suspend
        self.wall = wall or time.time
        self._since = sched.now()
        self._warned_at: float | None = None
        self._held_by = ""
        self._timer = None
        # E107: sleep timer (wall clock): target, time of the notification, last reported postponement
        self.timer_until: float | None = None
        self._timer_warned_at: float | None = None
        self._timer_held = ""
        self.on_timer: Callable[[float | None], None] | None = None

    def start(self) -> None:
        self._timer = self.sched.later(CHECK_MS, self._tick)

    def stop(self) -> None:
        self.sched.cancel(self._timer)
        self._timer = None

    def resumed(self) -> None:
        """Woke up (ResumeWatch): idle time counts anew, also after a manual sleep.
        A sleep timer is off afterwards (E107), no matter who put the machine to sleep."""
        self._since = self.sched.now()
        self._warned_at = None
        if self.timer_until is not None:
            _log.info("Sleep timer off after waking up")
            self.set_timer(None)
            self._timer_changed()

    # ------------------------------------------------------------ Sleep timer (E107)
    def set_timer(self, until: float | None) -> None:
        """Sleep at wall-clock time until (Unix seconds), None = off. Does not report back via
        on_timer (the caller already knows)."""
        self.timer_until = float(until) if until is not None else None
        self._timer_warned_at = None
        self._timer_held = ""

    def _timer_changed(self) -> None:
        fn = self.on_timer
        if fn is None:
            return
        try:
            fn(self.timer_until)
        except Exception:
            _log.exception("Ruhemodus-Timer melden")

    def _check_timer(self) -> bool:
        """Timer tick; True if it has just triggered sleep."""
        until = self.timer_until
        if until is None:
            return False
        now = self.wall()
        if now < until - WARN_S:
            return False
        # Ask already in the last minute: a worker thread re-reads the locks at logind
        # until until, so they are fresh
        held = [str(b) for b in (self.blockers() or []) if b]
        if now < until:
            if not held and self._timer_warned_at is None:
                self._timer_warned_at = now
                self.notify(TIMER_TITLE, TIMER_WARN)
            return False
        if held:
            self.timer_until = now + TIMER_POSTPONE_S
            self._timer_warned_at = None
            if held[0] != self._timer_held:
                self._timer_held = held[0]
                self.notify(TIMER_TITLE, TIMER_HELD % held[0])
            _log.info("Ruhemodus-Timer aufgeschoben: %s", held[0])
            self._timer_changed()
            return False
        # Always the notification first, sleep a minute later (also after a postpone or
        # a restart of Home shortly before the time): never without warning
        if self._timer_warned_at is None:
            self._timer_warned_at = now
            self.notify(TIMER_TITLE, TIMER_WARN)
            return False
        if now - self._timer_warned_at < WARN_S:
            return False
        _log.info("Sleep via the timer")
        self.set_timer(None)
        self._timer_changed()
        self.saver.close()
        self._since = self.sched.now()
        self._warned_at = None
        self.suspend()
        return True

    def _tick(self) -> None:
        self._timer = self.sched.later(CHECK_MS, self._tick)
        try:
            self.check()
        except Exception:
            _log.exception("Leerlauf")

    def idle(self) -> float:
        return max(0.0, min(self.idle_seconds(), self.sched.now() - self._since))

    def check(self) -> None:
        if self._check_timer():
            return
        kind = self.front_kind()
        idle = self.idle()
        saver = minutes(self.config.get("ui.saver_after", 0))
        if kind in SAVER_KINDS and saver and idle >= saver * 60 and not self.saver.is_open():
            if self.saver.open():
                _log.info("Screensaver after %.0f min without input", idle / 60)
        key = SLEEP_KEYS.get(kind)
        limit = minutes(self.config.get(key, 0)) * 60 if key else 0.0
        if not limit or idle < limit - WARN_S:
            self._warned_at = None
            self._held_by = ""
            return
        held = [str(b) for b in (self.blockers() or []) if b]
        if held:
            if held[0] != self._held_by:
                self._held_by = held[0]
                _log.info("Ruhemodus aufgeschoben: %s", held[0])
            self._warned_at = None
            return
        self._held_by = ""
        # Always the notification first, sleep a minute later: even if a download only
        # ends after the time was long over
        now = self.sched.now()
        if self._warned_at is None:
            self._warned_at = now
            self.notify("Sleep in one minute", "Press any button on the controller to stay awake.")
            return
        if idle < limit or now - self._warned_at < WARN_S:
            return
        self._warned_at = None
        _log.info("Sleep after %.0f min without input", idle / 60)
        self.saver.close()
        self._since = self.sched.now()
        self.suspend()


def logind_blockers(run_read: Callable[..., Any]) -> list[str]:
    """Programs that block sleep or idle at logind (mode block), as reasons.
    run_read like system.run_read (CompletedProcess)."""
    try:
        r = run_read(["busctl", "--system", "--json=short", "call", "org.freedesktop.login1",
                      "/org/freedesktop/login1", "org.freedesktop.login1.Manager", "ListInhibitors"], timeout=5)
        if r.returncode != 0:
            return []
        rows = json.loads(r.stdout).get("data", [[]])[0]
    except Exception:  # noqa: BLE001 - without an answer nothing blocks
        return []
    out_list = []
    for row in rows:
        if len(row) >= 4 and row[3] == "block" and any(w in str(row[0]).split(":") for w in ("sleep", "idle")):
            out_list.append("%s is blocking sleep (%s)" % (row[1], row[2]))
    return out_list


class ResumeWatch:
    """Detects waking from sleep: the monotonic clock stands still during sleep, the wall clock
    keeps running. If the wall clock jumps ahead by more than JUMP_S more than the
    monotonic one between two ticks, the PC was asleep; then on_resume() in the main loop."""

    TICK_MS = 2000
    JUMP_S = 5.0

    def __init__(self, sched: Any, on_resume: Callable[[], None], wall: Callable[[], float] | None = None):
        self.sched, self.on_resume = sched, on_resume
        self.wall = wall or time.time
        self._last = (self.wall(), sched.now())
        self._timer = None

    def start(self) -> None:
        self._timer = self.sched.later(self.TICK_MS, self._tick)

    def stop(self) -> None:
        self.sched.cancel(self._timer)
        self._timer = None

    def _tick(self) -> None:
        self._timer = self.sched.later(self.TICK_MS, self._tick)
        wall, mono = self.wall(), self.sched.now()
        jump = (wall - self._last[0]) - (mono - self._last[1])
        self._last = (wall, mono)
        if jump > self.JUMP_S:
            _log.info("Woke up after %.0f s of sleep", jump)
            try:
                self.on_resume()
            except Exception:
                _log.exception("after waking up")
