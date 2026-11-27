"""Runs `aurelia --json login` as a managed child and turns its driver-mode JSON lines into steps for the sign-in modal.

Aurelia prints events on stderr and the final result on stdout (both read here); it reads stdin: a Steam Guard code
line, or "cancel". stdin stays open until the child ends, otherwise the login stops with `input_closed`.
The password only goes to the child in the environment (AURELIA_PASSWORD), never in argv, and is never logged.
"""
from __future__ import annotations

import json
import subprocess
import threading
from typing import Any, Callable

QR_TIMEOUT_S = 600
CANCEL_GRACE_S = 3.0
MAX_PARTIAL = 65536                 # longest partial JSON object kept while reading


class SteamLogin:
    def __init__(self, command: list[str], env: dict, on_event: Callable[[dict], None]):
        self._command = list(command)
        self._env = dict(env)
        self._emit = on_event
        self._lock = threading.Lock()
        self._proc: subprocess.Popen | None = None
        self._finished = False              # a final step (done / failed) was already sent for this run
        self._run = 0                       # number of the current run: events of an older child are ignored

    @property
    def running(self) -> bool:
        with self._lock:
            return self._proc is not None and not self._finished

    def start(self, mode: str, username: str = "", password: str = "", replace: bool = False) -> bool:
        """Start a login; False if one is running. replace=True ends the running one first (its events are dropped)."""
        with self._lock:
            if self._proc is not None and not self._finished:
                if not replace:
                    return False
                old = self._proc
                self._finished = True
                self._run += 1                  # everything the old child still says is ignored
                threading.Thread(target=self._end_hard, args=(old,), daemon=True, name="couch-login-end").start()
            args = self._command + ["--json", "login"]
            env = dict(self._env)
            env["AURELIA_NO_DAEMON"] = "1"      # `login --json` would be forwarded to the daemon, which lacks AURELIA_PASSWORD
            if mode == "qr":
                args += ["--qr", "-t", str(QR_TIMEOUT_S)]
            else:
                args += ["-u", username]
                env["AURELIA_PASSWORD"] = password
            self._finished = False
            self._run += 1
            run = self._run
            self._proc = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                          env=env, text=True, bufsize=1)
            proc = self._proc
        readers = [threading.Thread(target=self._read, args=(proc, stream, run), daemon=True, name="couch-login-read")
                   for stream in (proc.stdout, proc.stderr)]
        for t in readers:
            t.start()
        threading.Thread(target=self._wait, args=(proc, readers, run), daemon=True, name="couch-login-wait").start()
        return True

    def send(self, text: str) -> None:
        self._write(str(text).strip() + "\n")

    def cancel(self) -> None:
        with self._lock:
            proc, run, active = self._proc, self._run, self._proc is not None and not self._finished
        if not active:
            return
        self._write("cancel\n")
        timer = threading.Timer(CANCEL_GRACE_S, self._force_end, args=(proc, run))
        timer.daemon = True                  # must never hold up the exit of Home
        timer.start()

    # ------------------------------------------------------------------------------------------
    def _write(self, line: str) -> None:
        proc = self._proc
        if proc is None or proc.poll() is not None or proc.stdin is None:
            return
        try:
            proc.stdin.write(line)
            proc.stdin.flush()
        except (OSError, ValueError):
            pass

    @staticmethod
    def _end_hard(proc: subprocess.Popen) -> None:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(2.0)
            except subprocess.TimeoutExpired:
                proc.kill()

    def _force_end(self, proc: subprocess.Popen, run: int) -> None:
        """The child did not end after `cancel`: stop it for good (even if it ignores SIGTERM) and free the slot."""
        with self._lock:
            if self._finished or run != self._run:
                return
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(2.0)
            except subprocess.TimeoutExpired:
                proc.kill()
        self._finish({"step": "failed", "error": "cancelled"}, run)

    def _read(self, proc: subprocess.Popen, stream: Any, run: int) -> None:
        """Lines of JSON; Aurelia's final answer may be pretty-printed over several lines, so a partial object is kept."""
        buf = ""
        for line in stream:
            buf = (buf + line) if buf else line
            text = buf.strip()
            if not text.startswith("{"):
                buf = ""
                continue
            try:
                data = json.loads(text)
            except ValueError:
                if len(buf) > MAX_PARTIAL:
                    buf = ""
                continue
            buf = ""
            if isinstance(data, dict):
                self._event(data, run)

    @staticmethod
    def _error_kind(data: dict) -> str:
        """The failure type: Aurelia often says only type "unknown" and puts Steam's reason in the text."""
        kind = str(data.get("type") or "")
        if kind and kind != "unknown":
            return kind
        text = str(data.get("error") or "")
        for needle, name in (("approve this login", "approval"), ("InvalidPassword", "invalid_credentials"), ("TwoFactorCodeMismatch", "invalid_guard"),
                             ("InvalidLoginAuthCode", "invalid_guard"), ("Network error", "network"),
                             ("timed out", "timeout")):
            if needle in text:
                return name
        return "unknown"

    def _event(self, data: dict, run: int) -> None:
        if run != self._run:
            return
        kind = data.get("event")
        if kind == "qr_challenge":
            self._emit({"step": "qr", "qr": str(data.get("url") or "")})
        elif kind == "qr_scanned":
            self._emit({"step": "scanned"})
        elif kind == "awaiting_confirmation":
            self._emit({"step": "waiting"})
        elif kind == "guard_required":
            self._emit({"step": "guard", "guardType": str(data.get("type") or "")})
        elif kind == "result":
            self._finish({"step": "done"} if data.get("ok") else
                         {"step": "failed", "error": self._error_kind(data)}, run)
        elif kind is None and data.get("logged_in") is True:      # password login: the final answer has no event name
            self._finish({"step": "done"}, run)
        elif kind is None and data.get("error"):
            self._finish({"step": "failed", "error": self._error_kind(data)}, run)

    def _finish(self, step: dict, run: int) -> None:
        with self._lock:
            if self._finished or run != self._run:
                return
            self._finished = True
        self._emit(step)

    def _wait(self, proc: subprocess.Popen, readers: list, run: int) -> None:
        proc.wait()
        for t in readers:
            t.join(2.0)
        for pipe in (proc.stdin, proc.stdout, proc.stderr):
            try:
                pipe.close()
            except (OSError, AttributeError):
                pass
        self._finish({"step": "failed", "error": "no-result"}, run)
