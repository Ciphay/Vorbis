"""Method registry and event bus between Python and the two sides.

Side -> Python: handle(role, {"method", "params"}, reply) delivers exactly one answer
    {"ok": true, "result": …}  or  {"ok": false, "error": "<class>", "message": "<text>"}.
Python -> side: emit(event, payload, target) goes to all registered sinks (UiHost.emit).

A method gets params (dict; "_role" names the calling side) and returns a dict, None
or a concurrent.futures.Future. Usable without GTK; main passes defer so that
results from threads arrive in the main loop.
"""
from __future__ import annotations

import threading
from concurrent.futures import CancelledError, Future
from typing import Any, Callable

from . import jsontext, log
from .launch.spec import LaunchError

_log = log.get("rpc")

GENERIC_MESSAGE = "That didn't work."
TIMEOUT_MESSAGE = "This is taking unusually long. Please try again in a moment."

# Time limit for answers that come as a Future: if a job hangs (sleeping disk), the side
# gets {error: "Timeout"} after this many seconds instead of never getting an answer. The job keeps
# running; its late answer is discarded. None = no limit: these methods wait for the
# user (confirmation prompt, on-screen keyboard) or report their end themselves (app.launch: app.error).
DEFAULT_TIMEOUT_S = 45.0
TIMEOUTS: dict[str, float | None] = {
    "osk.open": None, "power.do": None, "app.launch": None, "app.adopt": None,
    "settings.action": None,                    # may wait for the confirmation prompt in the overlay
    "settings.set": 90.0,                       # connecting WLAN with DHCP can occasionally take longer
    "settings.reset": 90.0,                     # same path as settings.set
    "lib.fetchArt": 90.0, "lib.artCandidates": 90.0,
    # Text editor (E99): backup, fsync and os.replace on a slow USB drive. After 45 s
    # the page showed "timeout" although the file had been saved
    "files.textSave": 120.0,
}
TIMEOUT_PREFIXES: dict[str, float | None] = {"install.": 120.0}   # archives on USB disks


def page_json(obj: Any) -> str:
    """JSON text for the page. File-system names in a broken encoding (os.fsdecode:
    lone surrogates \\udc80…\\udcff) do not go to WebKit as UTF-8; then everything as \\u escapes.
    JSON.parse shows a replacement character for it, JSON.stringify sends the same name back
    (2026-10-18: a folder list with such a name never got an answer, the page kept waiting)."""
    return jsontext.dumps(obj, default=str)


class RpcError(Exception):
    """Error with a German sentence for the UI."""

    def __init__(self, message: str, code: str = ""):
        super().__init__(message)
        self.message = message
        self.code = code


class UnknownMethod(RpcError):
    pass


def error_object(exc: BaseException) -> dict:
    """Exception -> error object for the page. Only intended texts pass through verbatim."""
    if isinstance(exc, (RpcError, LaunchError)):
        out = {"ok": False, "error": getattr(exc, "code", "") or type(exc).__name__,
               "message": exc.message}
        detail = getattr(exc, "detail", "")
        if detail:
            out["detail"] = detail
        return out
    return {"ok": False, "error": type(exc).__name__, "message": GENERIC_MESSAGE,
            "detail": str(exc)}


class Rpc:
    def __init__(self, defer: Callable[[Callable[[], None]], None] | None = None,
                 later: Callable[[float, Callable[[], None]], Callable[[], None]] | None = None):
        """defer(fn): run fn in the main loop. later(seconds, fn) -> cancel():
        timer in the main loop (for the answer time limit; without later there is none)."""
        self._methods: dict[str, Callable[[dict], Any]] = {}
        self._sinks: list[Callable[[str | None, str, dict | None], None]] = []
        # Everything that goes to the page (answers, errors, events) passes through here: English translates it
        # (i18n.translate_tree, 2026-10-25); None = unchanged (German)
        self.out_filter: Callable[[Any], Any] | None = None
        self._defer = defer or (lambda fn: fn())
        self._later = later
        self._main = threading.get_ident()
        self.timeouts: dict[str, float | None] = dict(TIMEOUTS)
        self.default_timeout: float | None = DEFAULT_TIMEOUT_S
        self.timed_out = 0                      # counter for test runs

    def timeout_for(self, name: str) -> float | None:
        if name in self.timeouts:
            return self.timeouts[name]
        for prefix, seconds in TIMEOUT_PREFIXES.items():
            if name.startswith(prefix):
                return seconds
        return self.default_timeout

    # ------------------------------------------------------------ Registry
    def register(self, name: str, fn: Callable[[dict], Any]) -> None:
        if name in self._methods:
            _log.info("Method %s is being replaced", name)
        self._methods[name] = fn

    def method(self, name: str) -> Callable:
        def deco(fn: Callable[[dict], Any]) -> Callable[[dict], Any]:
            self.register(name, fn)
            return fn
        return deco

    def names(self) -> list[str]:
        return sorted(self._methods)

    # ------------------------------------------------------------ Call
    def dispatch(self, role: str, name: str, params: dict | None) -> Any:
        """Calls the method. Exceptions go to the caller (handle turns them into the answer)."""
        fn = self._methods.get(name)
        if fn is None:
            raise UnknownMethod("Unknown method: %s" % name)
        p = dict(params) if isinstance(params, dict) else {}
        p["_role"] = role
        return fn(p)

    def handle(self, role: str, message: Any, reply: Callable[[dict], None],
               meta: dict | None = None) -> None:
        """Entry point of the bridge: calls the method and answers exactly once, later for Futures.
        meta (test control only): gets "deferred" = the method returned a Future."""
        try:
            if not isinstance(message, dict) or not isinstance(message.get("method"), str):
                raise RpcError("Invalid call.", "BadRequest")
            result = self.dispatch(role, message["method"], message.get("params"))
        except Exception as e:
            self._log_failure(message, e)
            reply(self._out(error_object(e)))
            return
        if meta is not None:
            meta["deferred"] = isinstance(result, Future)
        if isinstance(result, Future):
            name = message["method"]
            # reply is only in box (no closure may hold it directly): after the answer, answer
            # lets go of it. CPython never clears a Future's callbacks, and the Future often dies
            # only in a worker thread; the sink should then hold nothing any more (E99).
            # Not the frame here either (del): a traceback can hold it via f_back.
            box: dict = {"answered": False, "cancel": None, "reply": reply}
            del reply

            def answer(obj: dict) -> bool:
                """Exactly one answer (main loop): the first counts, a late one is discarded."""
                if box["answered"]:
                    return False
                box["answered"] = True
                cancel, box["cancel"] = box["cancel"], None
                if cancel is not None:
                    try:
                        cancel()
                    except Exception:
                        pass
                send, box["reply"] = box["reply"], None
                send(self._out(obj))
                return True

            def done(fut: Future) -> None:
                def finish() -> None:
                    # Not fut.result(): that re-raises the stored exception and thereby attaches the
                    # frames of this thread (finish … handle, _on_message) to its traceback; the Future
                    # would then hold them in a cycle that the GC resolves in some thread (E99)
                    failure = CancelledError() if fut.cancelled() else fut.exception()
                    if failure is None:
                        obj = {"ok": True, "result": fut.result()}
                    else:
                        if not box["answered"]:
                            self._log_failure(message, failure)
                        obj = error_object(failure)
                    if not answer(obj):
                        _log.info("%s: answer came after the time limit and is discarded", name)
                # Futures usually finish in a thread; the answer belongs in the main loop
                if threading.get_ident() == self._main:
                    finish()
                else:
                    self._defer(finish)

            limit = self.timeout_for(name)
            if limit and self._later is not None and not result.done():
                def expired() -> None:
                    box["cancel"] = None                # the timer has already expired
                    if answer({"ok": False, "error": "Timeout", "message": TIMEOUT_MESSAGE}):
                        self.timed_out += 1
                        _log.warning("%s: no answer after %.0f s, the page gets a timeout", name, limit)
                box["cancel"] = self._later(limit, expired)
            result.add_done_callback(done)
            return
        reply(self._out({"ok": True, "result": result}))

    def _out(self, obj: Any) -> Any:
        fn = self.out_filter
        if fn is None or obj is None:
            return obj
        try:
            return fn(obj)
        except Exception:
            _log.exception("Translating the output")
            return obj

    @staticmethod
    def _log_failure(message: Any, exc: BaseException) -> None:
        name = message.get("method") if isinstance(message, dict) else "?"
        if isinstance(exc, (RpcError, LaunchError)):
            _log.info("%s: %s", name, getattr(exc, "message", exc))
        else:
            _log.error("%s: %s: %s", name, type(exc).__name__, exc, exc_info=exc)

    # ------------------------------------------------------------ Events
    def add_sink(self, fn: Callable[[str | None, str, dict | None], None]) -> None:
        """fn(target, event, payload); target None = both sides."""
        self._sinks.append(fn)

    def emit(self, event: str, payload: dict | None = None, target: str | None = None) -> None:
        def send() -> None:
            out = self._out(payload)
            for sink in list(self._sinks):
                try:
                    sink(target, event, out)
                except Exception:
                    _log.exception("Event %s", event)
        if threading.get_ident() == self._main:
            send()
        else:
            self._defer(send)


def resolved(value: Any) -> Future:
    """An already finished Future (for methods that sometimes answer immediately, sometimes later)."""
    fut: Future = Future()
    fut.set_result(value)
    return fut


def chain(src: Future, dst: Future) -> None:
    """Pass the result, error or cancellation of the finished src on to dst (as a callback of src.add_done_callback).
    A cancelled src also cancels dst (src.exception() would raise CancelledError there, and dst would stay open)."""
    if src.cancelled():
        dst.cancel()
        return
    error = src.exception()
    if error is not None:
        dst.set_exception(error)
    else:
        dst.set_result(src.result())
