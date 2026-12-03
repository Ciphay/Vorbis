"""Power menu: shut down, restart, sleep (logind, without asking for a password),
switch to the desktop, restart the session.

Before every step except sleep, running apps are closed; which action does that
is defined here (ENDS_APPS) and goes to the UI with power.menu.
In sleep everything stays as it is: the game sleeps with the computer and keeps running afterwards.
Everything that changes the computer goes through system.run_write and is only logged in check mode.

Confirmation (E31): before every action the wiring's busy_checks are queried (running
installation, prefix copy …). If one reports something or games are open, a question is asked once,
default Cancel; sleep only asks if a busy_check reports something (it would
interrupt it). Who asks is stated by the caller with confirmed:
  True    the caller has already asked (power.menu gives it the text per entry): do not ask
  False   the core asks via the overlay view "confirm"
  missing caller from before this rule. Per E40 the page asks itself when an action closes apps
          and it sees something of it (running, jobs, copying); only then the core does
          not ask again. Everything else (sentences of further busy_checks, sleep) it asks.

Power button on the case (E38 in the version of 2026-10-14): if Home is alive, the supervisor passes in
every press as control "power-key" (key()) and never switches off by itself.
  first press    power menu in the Control Center (byPowerKey: the page fades in the hint)
  second press   within COUCH_POWER_CONFIRM (5 s) or as long as the menu opened by the button is open
                  : confirmation KEY_TITLE via the overlay view "confirm", with the sentences about
                  open games and running installations, default Cancel, without an answer
                  after KEY_QUESTION_S likewise Cancel
  third press    with an open confirmation: confirms it (the way without a pad, e.g. battery empty)
After that power.do "off" runs as usual (close apps, logind). Without a living Home the
supervisor counts by itself: only a second press within 5 s switches off.

Sleep timer (E107): last entry "sleep-timer", only if wiring_sleeptimer has attached its service
to sleep_timer. It executes nothing (power.do refuses, the page sets it via
power.timer), closes no app and needs no confirmation; locked if logind cannot suspend.

Sleep video (E130): if sleep itself is chosen (power.do via a page), the page the
request came from first plays the chosen video (wiring_videos, suspend_video(role) -> Future | None, a few
seconds at most). Idle and sleep timer call do() without a page: then it is urgent or nobody is watching, no video.

Before the command (E142): before_system is a list of fn(action) for "off", "reboot" and "suspend", called in the
worker thread right before logind (switch off the TV, wiring_tv). Each limits itself to a few seconds;
anything that raises is in the log and does not hold up the command.
"""
from __future__ import annotations

import math
import os
import shutil
import time
from concurrent.futures import Future
from typing import Any, Callable

from . import intro, log, paths, sinknote, system
from .rpc import RpcError, chain

_log = log.get("power")

_LOGIND = ["busctl", "--system", "call", "org.freedesktop.login1", "/org/freedesktop/login1",
           "org.freedesktop.login1.Manager"]
_LOGIND_CALL = {"off": "PowerOff", "reboot": "Reboot", "suspend": "Suspend"}
_LOGIND_CAN = {"off": "CanPowerOff", "reboot": "CanReboot", "suspend": "CanSuspend"}

ITEMS = [
    ("suspend", "Sleep", "Wake with the power button on the PC"),
    ("off", "Turn off", ""),
    ("reboot", "Restart", ""),
    ("restart-session", "Restart Vorbis OS", "Reloads the interface, the PC stays on"),
    ("desktop", "Switch to desktop", ""),
    ("sleep-timer", "Sleep timer", ""),
]
ACTIONS = tuple(i[0] for i in ITEMS)
TIMER_ID = "sleep-timer"
TIMER_CHOICES = (0, 15, 30, 60, 90, 120)
TIMER_OFF = "Off"
TIMER_LEFT = "%d min left"
TIMER_NO_SUSPEND = "This computer doesn't allow sleep."
TIMER_NOT_HERE = "You set the timer in the menu."
ENDS_APPS = frozenset(ACTIONS) - {"suspend", TIMER_ID}
RESTORES_SINK = frozenset({"off", "reboot", "desktop"})
FAILED = {"off": "Turning off didn't work.", "reboot": "The restart didn't work.",
          "suspend": "Sleep didn't work.",
          "desktop": "Switching to the desktop didn't work.",
          "restart-session": "Restarting the Vorbis OS didn't work."}
LABELS = {i[0]: i[1] for i in ITEMS}
SUSPEND_NOTE = "During sleep, this pauses and only continues after waking up."

KEY_TITLE = "Turn off console?"
KEY_HINT = "Press power button = Turn off"
KEY_NOTHING = "The console is shutting down."
KEY_WINDOW_S = 5.0
KEY_QUESTION_S = 20.0


def timer_note(info: dict | None, now: float | None = None) -> str:
    """“Off” or "Noch 42 Min." (rounded up, at least 1) for the state {until, minutes} (E107)."""
    until = (info or {}).get("until")
    if not isinstance(until, (int, float)) or isinstance(until, bool):
        return TIMER_OFF
    left = until - (time.time() if now is None else now)
    return TIMER_LEFT % max(1, math.ceil(left / 60.0))


def key_window() -> float:
    """Time window for the second press: COUCH_POWER_CONFIRM, the same variable as in the supervisor."""
    try:
        value = float(os.environ.get("COUCH_POWER_CONFIRM", ""))
    except ValueError:
        return KEY_WINDOW_S
    return value if value >= 0.1 else KEY_WINDOW_S


class Power:
    def __init__(self, app: Any, read: Callable = system.run_read, write: Callable = system.run_write,
                 background: Callable | None = None):
        self.app = app
        self._read = read
        self._write = write
        self._background = background or getattr(app, "background", None) or system.background
        self._own = system.dedicated if self._background is system.background else self._background
        self._can: dict[str, bool] | None = None
        self.busy: str | None = None
        self._key_at: float | None = None
        self._key_question: Future | None = None
        self.on_stay: Callable[[], None] | None = None
        self.sleep_timer: Any = None
        self.suspend_video: Callable[[str], Future | None] | None = None
        self.before_system: list[Callable[[str], None]] = []

    def _probe(self) -> dict[str, bool]:
        """What logind allows (read-only). Runs in the worker thread, once per session."""
        can = {}
        for action, method in _LOGIND_CAN.items():
            r = self._read(_LOGIND + [method], timeout=3.0)
            can[action] = r.returncode == 0 and '"yes"' in r.stdout
        can["desktop"] = (shutil.which("vorbis-session-select") is not None or shutil.which("steamosctl") is not None
                          or os.access("/usr/lib/steamos/steam-set-session", os.X_OK))
        return can

    def _menu(self, can: dict[str, bool]) -> dict:
        shell = self.app.shell
        running = list(self.app.procs.running())
        closing, busy = self._interruptions()
        items = [{"id": i, "label": label, "enabled": can.get(i, True), "note": note,
                  "endsApps": i in ENDS_APPS, "confirm": self._question(i, closing, busy)}
                 for i, label, note in ITEMS if i != TIMER_ID]
        timer = self._timer_item(can)
        if timer is not None:
            items.append(timer)
        out: dict = {"items": items, "running": len(running),
                     "jobs": int(getattr(shell, "jobs_running", lambda: 0)()),
                     "copying": int(getattr(shell, "adopting_count", lambda: 0)()),
                     "busy": list(busy)}
        if running:
            out["warning"] = "Running games and apps will be closed first."
        return out

    def can_do(self, action: str) -> bool | None:
        """What logind allows according to the last query; None as long as it has not been asked yet."""
        if self._can is None:
            return None
        return bool(self._can.get(action, True))

    def _timer_item(self, can: dict[str, bool]) -> dict | None:
        """Entry "Ruhemodus-Timer" with state (timer) and choices (choices); None without a service."""
        svc = self.sleep_timer
        if svc is None:
            return None
        try:
            info = svc.info()
            available = bool(svc.available())
        except Exception:
            _log.exception("Read sleep timer")
            return None
        suspend_ok = can.get("suspend", True)
        if not available:
            note = "Not available"
        elif not suspend_ok and info is None:
            note = TIMER_NO_SUSPEND
        else:
            wall = getattr(svc, "wall", None)
            note = timer_note(info, wall() if callable(wall) else None)
        enabled = available and (suspend_ok or info is not None)
        return {"id": TIMER_ID, "label": LABELS[TIMER_ID], "enabled": bool(enabled),
                "note": note, "endsApps": False, "confirm": None, "timer": info,
                "choices": list(TIMER_CHOICES)}

    def _interruptions(self) -> tuple[list[str], list[str]]:
        """(Sentences about open apps, sentences of the busy_checks); queries every busy_check."""
        fn = getattr(self.app.shell, "interruptions", None)
        if fn is None:
            return [], []
        try:
            closing, busy = fn()
            return list(closing), list(busy)
        except Exception:
            _log.exception("busy_checks")
            return [], []

    def _question(self, action: str, closing: list[str], busy: list[str]) -> dict | None:
        """The confirmation before action, or None if nothing speaks against it."""
        label = LABELS.get(action, action)
        if action in ENDS_APPS:
            lines = list(closing) + list(busy)
        else:
            lines = list(busy) + ([SUSPEND_NOTE] if busy else [])
        if not lines:
            return None
        return {"title": "%s?" % label, "text": "\n".join(lines), "ok": label}

    def question(self, action: str) -> dict | None:
        """Public for other callers (settings): queries the busy_checks anew."""
        return self._question(action, *self._interruptions())

    def _page_asks(self, action: str) -> bool:
        """Does a page already ask by itself per E40? It does when the action closes apps
        and it sees something that ends with it: running apps, installations according to sys.state,
        prefix copies (power.menu: running, jobs, copying)."""
        if action not in ENDS_APPS:
            return False
        shell = self.app.shell
        return bool(self.app.procs.running()
                    or getattr(shell, "jobs_running", lambda: 0)()
                    or getattr(shell, "adopting_count", lambda: 0)())

    def menu(self) -> Any:
        if self._can is not None:
            return self._menu(self._can)
        fut: Future = Future()
        work = self._own(self._probe)

        def done(f: Future) -> None:
            try:
                self._can = f.result()
            except Exception:
                _log.exception("logind-Abfrage")
                self._can = {}
            try:
                fut.set_result(self._menu(self._can))
            except Exception as e:
                fut.set_exception(e)
        work.add_done_callback(lambda f: self.app.shell.sched.soon(lambda: done(f)))
        return fut

    def key(self) -> None:
        """Power button on the case (via the supervisor, E38): first press power menu,
        second press confirmation, third press confirms it (see the file header)."""
        shell = self.app.shell
        now = shell.sched.now()
        asked = self._key_question
        if asked is not None and not asked.done():
            _log.info("Power button: confirmation confirmed (third press)")
            shell.confirm_result(getattr(asked, "cid", ""), "yes")
            return
        if self.busy or getattr(shell, "ending", False):
            _log.info("Power button: skipped, %s is already running", self.busy or "the end")
            return
        second = ((self._key_at is not None and now - self._key_at <= key_window())
                  or shell.key_menu_open())
        self._key_at = now
        if second:
            self._ask_key()
            return
        shell.open_control_center(section="power", by_power_key=True)

    def _ask_key(self) -> None:
        """Second press: "Konsole ausschalten?" with everything that ends with it (same sentences as
        power.menu.items[off].confirm), default Cancel."""
        question = self.question("off")
        lines = question["text"].split("\n") if question else [KEY_NOTHING]
        self.busy = "off"
        _log.info("Power button: confirmation (%s)", " | ".join(lines))
        try:
            asked = self.app.shell.confirm(KEY_TITLE, "\n".join(lines + [KEY_HINT]),
                                           [{"value": "yes", "label": LABELS["off"]},
                                            {"value": "no", "label": "Cancel"}],
                                           default="no", timeout=KEY_QUESTION_S, extra={"powerKey": True})
        except Exception:
            self.busy = None
            raise
        self._key_question = asked

        def answered(done: Future) -> None:
            self.busy = None
            self._key_question = None
            try:
                if done.result() != "yes":
                    _log.info("Power button: shutdown cancelled")
                    return
                work = self.do("off", confirmed=True)
            except Exception:
                _log.exception("Power button: shutdown")
                return
            work.add_done_callback(self.tell_failed)
        asked.add_done_callback(answered)

    def tell_failed(self, work: Future) -> None:
        """Notice when a job without a page behind it fails (power button,
        settings): otherwise the PC would silently stay on, with the games already closed."""
        if work.cancelled() or work.exception() is None:
            return
        exc = work.exception()
        _log.error("Power on/off failed: %s", exc)
        notify = getattr(self.app, "notify", None)
        if notify is not None:
            notify.push(getattr(exc, "message", "") or "That didn't work.", "Please try again.",
                        icon="warn", important=True)

    def do(self, action: str, confirmed: bool | None = None, role: str | None = None) -> Future:
        """Executes action; beforehand the confirmation per E31 (see the file header). If the
        user declines, the Future delivers {ok: False, cancelled: True} and nothing has happened.
        role: page that asked (power.do via RPC); only then the video before sleep (E130)."""
        if action == TIMER_ID:
            raise RpcError(TIMER_NOT_HERE, "BadAction")
        if action not in ACTIONS:
            raise RpcError("This action doesn't exist.", "BadAction")
        if self.busy:
            raise RpcError("An operation is already running.", "Busy")
        question = self.question(action)
        if question is None or confirmed is True or (confirmed is None and self._page_asks(action)):
            return self._run(action, role)
        return self._ask(action, question, role)

    def _ask(self, action: str, question: dict, role: str | None = None) -> Future:
        fut: Future = Future()
        self.busy = action
        _log.info("power.do %s: confirmation (%s)", action, question["text"].replace("\n", " | "))
        try:
            asked = self.app.shell.confirm(question["title"], question["text"],
                                           [{"value": "yes", "label": question["ok"]},
                                            {"value": "no", "label": "Cancel"}], default="no")
        except Exception:
            self.busy = None
            raise

        def answered(done: Future) -> None:
            self.busy = None
            try:
                if done.result() != "yes":
                    fut.set_result({"ok": False, "cancelled": True})
                    return
                inner = self._run(action, role)
            except BaseException as e:
                fut.set_exception(e if isinstance(e, RpcError) else RpcError(
                    FAILED.get(action, "That didn't work."), "PowerFailed"))
                return
            inner.add_done_callback(lambda f: chain(f, fut))
        asked.add_done_callback(answered)
        return fut

    def _run(self, action: str, role: str | None = None) -> Future:
        if self.busy:
            raise RpcError("An operation is already running.", "Busy")
        self.busy = action
        fut: Future = Future()
        shell = self.app.shell
        _log.info("power.do %s", action)

        def failed(e: BaseException) -> None:
            _log.error("power.%s cancelled: %s", action, e)
            self._release()
            if not fut.done():
                fut.set_exception(RpcError(FAILED.get(action, "That didn't work."), "PowerFailed"))

        def guarded() -> None:
            try:
                self._execute(action, fut)
            except Exception as e:
                failed(e)
        try:
            if action in ENDS_APPS:
                shell.after_shutdown(guarded)
            elif action == "suspend" and role:
                self._video_then(role, guarded)
            else:
                guarded()
        except Exception as e:
            failed(e)
        return fut

    def _video_then(self, role: str, then: Callable[[], None]) -> None:
        """Sleep video (E130) in the page role, then then() in the main loop. Without a video, or if the service
        fails, immediately: a video must never prevent sleep."""
        work = None
        hook = self.suspend_video
        if callable(hook):
            try:
                work = hook(role)
            except Exception:
                _log.exception("Ruhemodus-Video")
        if work is None:
            then()
            return
        work.add_done_callback(lambda f: self.app.shell.sched.soon(then))

    def _mark_deliberate(self) -> None:
        """Marker for the supervisor: intended end, does not count as a short session."""
        try:
            system.write_atomic(paths.deliberate_exit_file(), "%d\n" % time.time())
        except OSError as e:
            _log.warning("deliberate-exit is not writable: %s", e)

    def _release(self) -> None:
        was, self.busy = self.busy, None
        self.app.shell.ending = False
        if was in RESTORES_SINK and self.on_stay is not None:
            try:
                self.on_stay()
            except Exception:
                _log.exception("on_stay")

    def _system_call(self, action: str, argv: list) -> Any:
        """In the worker thread: first the hooks (E142), then the audio output from before the session, then the command itself."""
        if action in _LOGIND_CALL:
            for hook in list(self.before_system):
                try:
                    hook(action)
                except Exception:
                    _log.exception("Before power.%s: %r", action, hook)
        if action in RESTORES_SINK:
            try:
                sinknote.restore(self._write)
            except Exception:
                _log.exception("Restore audio output")
        return self._write(argv, timeout=30.0, note="power.%s" % action)

    def _execute(self, action: str, fut: Future) -> None:
        if action == "restart-session":
            self._mark_deliberate()
            intro.forget()
            fut.set_result({"ok": True})
            self.app.quit(0)
            return
        if action in _LOGIND_CALL:
            argv = _LOGIND + [_LOGIND_CALL[action], "b", "false"]
            if action != "suspend":
                self._mark_deliberate()
        else:
            argv = [os.path.join(os.path.dirname(os.path.realpath(__file__)), "..", "bin", "couch-switch-desktop")]
        work = self._own(self._system_call, action, argv)
        work.add_done_callback(lambda f: self.app.shell.sched.soon(lambda: self._written(action, f, fut)))

    def _written(self, action: str, work: Future, fut: Future) -> None:
        try:
            r = work.result()
            ok = r.returncode == 0
            detail = (r.stderr or "").strip()
        except Exception as e:
            ok, detail = False, str(e)
        if not ok:
            _log.error("power.%s failed: %s", action, detail)
            self._release()
            fut.set_exception(RpcError(FAILED[action], "PowerFailed"))
            return
        fut.set_result({"ok": True})
        if action == "desktop":
            self._mark_deliberate()
            self.app.quit(0)
        elif action == "suspend" or paths.test_mode():
            self._release()
        else:
            self.app.shell.sched.later(60000, self._release)

    def register_rpc(self, rpc: Any) -> None:
        def power_do(params: dict) -> Future:
            confirmed = params.get("confirmed")
            role = params.get("_role")
            return self.do(str(params.get("id", "")),
                           confirmed if isinstance(confirmed, bool) else None,
                           role if role in ("home", "overlay") else None)

        rpc.register("power.menu", lambda p: self.menu())
        rpc.register("power.do", power_do)
