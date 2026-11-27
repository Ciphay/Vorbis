"""Test control: Unix socket <run>/control.sock, one command per line, one JSON response line
{"ok": true, "result": …} or {"ok": false, "error": …, "message": …}.

Always allowed (supervisor, power button on the case):
  power-key                       power button (E38): menu, prompt on the second press, confirmed on the third
Only with COUCH_TEST=1:
  ping
  pad <button> [press|down|up]    like a button on the pad (InputService.inject)
  call <method> [json]            call an RPC method as if it came from a page (role "test").
                                  The response additionally carries "deferred" (the method returned a
                                  Future) and "ms" (time until the response).
  eval <home|overlay> <js>        evaluate an expression in the page (no promises)
  await <home|overlay> <js>       body of an async function ("return await couch.call(…)")
  emit <home|overlay|all> <event> [json]
  snapshot <home|overlay> <file.png>
  state                           sys.state plus route, ready, firstFrames, reloads, wiringFailed
  frames [reset]                  frames drawn by GTK per window
  xid <home|overlay>
  crash <home|overlay>            end the web process (tests the reload)
  reload <home|overlay>
  quit [code]                     end Home (0 = session ends, 10 = handover to Steam)
  methods                         names of all registered RPC methods
  events start|stop|clear         record events to the pages (at most 2000)
  events [get] [from]             what was recorded from a running number: [{n, time, event, target, payload}]
  plan <entry>                    what would happen when this entry starts (command, environment, prefix,
                                  handover, errors), without starting or copying anything
  stalls [reset]                  stalls of the main loop (couch/loopwatch.py), duration of the
                                  assembly and of the hooking in per component
  pool                            worker threads: {threads, busy, queued, stuck}, plus rpcTimeouts
  hang <count> <seconds>          this many jobs into the worker pool that only sleep (reproduces
                                  hanging jobs, e.g. a sleeping USB disk)
"""
from __future__ import annotations

import json
import os
import time
from typing import Any, Callable

import gi

gi.require_version("Gio", "2.0")
from gi.repository import Gio, GLib  # noqa: E402

from .. import log, paths  # noqa: E402

_log = log.get("testctl")
ROLES = ("home", "overlay", "toast")
EVENTS_KEEP = 2000


class TestControl:
    __test__ = False        # not a test case, even if the name looks like one

    def __init__(self, app: Any):
        self.app = app
        directory = paths.run_dir()
        os.makedirs(directory, mode=0o700, exist_ok=True)
        self.path = paths.control_socket()
        try:
            os.unlink(self.path)        # leftover of a crashed Home
        except FileNotFoundError:
            pass
        # Socket paths are limited to 107 bytes and Gio silently shortens longer ones
        # (08, pitfall 8). Via /proc/self/fd/<n> the path stays short, no matter how deep the
        # folder is.
        self._dirfd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        short = "/proc/self/fd/%d/%s" % (self._dirfd, os.path.basename(self.path))
        self._events: list[dict] = []
        self._event_n = 0
        self._recording = False
        self._sink_added = False
        self.service = Gio.SocketService()
        self.service.add_address(Gio.UnixSocketAddress.new(short), Gio.SocketType.STREAM,
                                 Gio.SocketProtocol.DEFAULT, None)
        self.service.connect("incoming", self._incoming)
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass
        _log.info("Test control on %s (%s)", self.path,
                  "all commands" if paths.control_enabled() else "power-key only")

    # ------------------------------------------------------------ Recording events
    def _record_event(self, target: Any, event: str, payload: Any) -> None:
        if not self._recording:
            return
        self._event_n += 1
        self._events.append({"n": self._event_n, "time": round(time.time(), 3), "event": event,
                             "target": target, "payload": payload})
        del self._events[:-EVENTS_KEEP]

    def _events_command(self, arg: str) -> Any:
        word, _, rest = arg.partition(" ")
        if word == "start":
            if not self._sink_added:
                self.app.rpc.add_sink(self._record_event)
                self._sink_added = True
            self._recording = True
            return {"recording": True, "next": self._event_n + 1}
        if word == "stop":
            self._recording = False
            return {"recording": False, "count": len(self._events)}
        if word == "clear":
            self._events.clear()
            return {"recording": self._recording, "next": self._event_n + 1}
        if word == "get":
            word = rest.strip()
        since = int(word) if word.isdigit() else 0
        return [e for e in self._events if e["n"] >= since]

    # ------------------------------------------------------------ Start plan
    def _plan(self, entry_id: str, ok: Callable, bad: Callable) -> None:
        """What the starter would build for this entry. Computes in the worker thread (the
        starters ask the disk), starts and copies nothing."""
        app = self.app
        entry = app.library.get(entry_id)
        if entry is None:
            bad("This entry doesn't exist: %s" % entry_id, "NotFound")
            return

        def work() -> dict:
            from ..launch import builders
            from ..launch.spec import LaunchError
            ctx = getattr(getattr(app, "wiring", None), "launch", None)
            if entry.source != "fixture" and ctx is not None:
                return builders.plan_entry(entry, ctx)
            # Test entries (and a Home without a starter part): the job of the registered starter
            from .. import launch as launch_mod
            out = {"id": entry.id, "title": entry.title, "source": entry.source, "error": None}
            try:
                spec = launch_mod.build_spec(entry, app)
            except LaunchError as e:
                out.update(error=e.message, error_detail=getattr(e, "detail", ""),
                           error_reason=getattr(e, "reason", ""))
                return out
            out.update(argv=list(spec.argv), cwd=spec.cwd, env=dict(spec.env), unset=list(spec.unset),
                       kind=spec.kind, freeze=spec.freeze, mouse=spec.mouse, polite_stop=spec.polite_stop,
                       prelaunch=list(spec.prelaunch or []))
            return out

        def done(fut: Any) -> None:
            def finish() -> bool:
                try:
                    ok(fut.result())
                except Exception as e:
                    bad("%s: %s" % (type(e).__name__, e), "PlanFailed")
                return False
            GLib.idle_add(finish)
        app.background(work).add_done_callback(done)

    def close(self) -> None:
        try:
            self.service.stop()
            self.service.close()
            os.unlink(self.path)
        except (OSError, GLib.Error):
            pass
        try:
            os.close(self._dirfd)
        except OSError:
            pass

    # ------------------------------------------------------------ Connection
    def _incoming(self, service: Any, conn: Any, source: Any) -> bool:
        self._read(conn, Gio.DataInputStream.new(conn.get_input_stream()))
        return True

    def _read(self, conn: Any, din: Any) -> None:
        def got(stream: Any, res: Any) -> None:
            try:
                line, _ = stream.read_line_finish_utf8(res)
            except GLib.Error:
                line = None
            if line is None:
                try:
                    conn.close(None)
                except GLib.Error:
                    pass
                return

            def reply(obj: dict) -> None:
                try:
                    data = (json.dumps(obj, ensure_ascii=False, default=str) + "\n").encode()
                    conn.get_output_stream().write_all(data, None)
                except GLib.Error:
                    return
                self._read(conn, din)
            try:
                self._handle(line.strip(), reply)
            except Exception as e:
                _log.exception("Command %r", line)
                reply({"ok": False, "error": type(e).__name__, "message": str(e)})
        din.read_line_async(GLib.PRIORITY_DEFAULT, None, got)

    # ------------------------------------------------------------ Commands
    def _handle(self, line: str, reply: Callable[[dict], None]) -> None:
        cmd, _, arg = line.partition(" ")
        arg = arg.strip()
        app = self.app

        def ok(value: Any = None) -> None:
            reply({"ok": True, "result": value})

        def bad(message: str, error: str = "BadCommand") -> None:
            reply({"ok": False, "error": error, "message": message})

        def role_and_rest() -> tuple[str, str]:
            role, _, rest = arg.partition(" ")
            if role not in ROLES:
                raise ValueError("Role must be home or overlay")
            return role, rest.strip()

        if cmd == "power-key":
            app.power.key()
            ok()
            return
        if not paths.control_enabled():
            bad("only in test mode (COUCH_TEST=1)", "Forbidden")
            return

        if cmd == "ping":
            ok("pong")
        elif cmd == "pad":
            button, _, phase = arg.partition(" ")
            app.input.inject(button, phase.strip() or "press")
            ok()
        elif cmd == "call":
            method, _, raw = arg.partition(" ")
            params = json.loads(raw) if raw.strip() else {}
            meta: dict = {}
            began = time.monotonic()

            def answered(obj: dict) -> None:
                # For docs/RPC.md: did the method answer immediately or return a Future,
                # and how long did the answer take?
                obj = dict(obj)
                obj["deferred"] = bool(meta.get("deferred"))
                obj["ms"] = round((time.monotonic() - began) * 1000.0, 1)
                reply(obj)
            app.rpc.handle("test", {"method": method, "params": params}, answered, meta)
        elif cmd in ("eval", "await"):
            role, js = role_and_rest()
            app.ui.eval_full(role, js, lambda good, value: ok(value) if good
                             else bad(str(value), "JsError"), asynchronous=cmd == "await")
        elif cmd == "emit":
            target, _, rest = arg.partition(" ")
            event, _, raw = rest.strip().partition(" ")
            app.rpc.emit(event, json.loads(raw) if raw.strip() else {},
                         target=target if target in ROLES else None)
            ok()
        elif cmd == "snapshot":
            role, path = role_and_rest()
            app.ui.snapshot(role, path, lambda good: ok({"file": path}) if good
                            else bad("Snapshot failed", "SnapshotError"))
        elif cmd == "state":
            state = app.state.get()
            wiring = getattr(app, "wiring", None)
            state.update(route=app.input.route, ready=app.ready,
                         firstFrames=app.ui.first_frames(), reloads=dict(app.ui.reloads),
                         wiringFailed=list(getattr(wiring, "failed", []) or []) if wiring is not None else None)
            ok(state)
        elif cmd == "frames":
            ok(app.ui.frames(reset=arg == "reset"))
        elif cmd == "xid":
            ok(app.ui.xid(role_and_rest()[0]))
        elif cmd == "crash":
            app.ui.crash(role_and_rest()[0])
            ok()
        elif cmd == "reload":
            app.ui.reload(role_and_rest()[0])
            ok()
        elif cmd == "quit":
            code = int(arg) if arg else 0
            ok()
            GLib.idle_add(lambda: app.quit(code) and False)
        elif cmd == "methods":
            ok(app.rpc.names())
        elif cmd == "events":
            ok(self._events_command(arg))
        elif cmd == "plan":
            self._plan(arg, ok, bad)
        elif cmd == "pool":
            from .. import system
            stats = system.pool_stats()
            stats["rpcTimeouts"] = getattr(app.rpc, "timed_out", 0)
            ok(stats)
        elif cmd == "hang":
            from .. import system
            try:
                count, seconds = (float(x) for x in arg.split())
            except ValueError:
                bad("hang <count> <seconds>")
                return
            for _ in range(max(0, min(int(count), 32))):
                system.background(time.sleep, max(0.0, min(seconds, 600.0)))
            ok(system.pool_stats())
        elif cmd == "stalls":
            watch = getattr(app, "loopwatch", None)
            report = watch.report() if watch is not None else {"count": 0, "max_ms": 0.0, "items": []}
            report["build_ms"] = getattr(app, "build_ms", 0.0)
            report["start_ms"] = dict(getattr(app, "times", None) or {})
            report["wiring_ms"] = dict(getattr(getattr(app, "wiring", None), "timings", None) or {})
            if arg == "reset" and watch is not None:
                watch.reset()
            ok(report)
        else:
            bad("unknown command: %s" % cmd)
