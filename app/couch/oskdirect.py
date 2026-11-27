"""On-screen keyboard text straight to an own app (browser, terminal), without XTEST.

Why (request 2026-10-24: "I can't type @ in the browser, the key produces a 2"): Gamescope
does not pass Shift and AltGr from XTEST on to GTK windows. Measured on the real TV: "@"
(Shift+2 on us) became "2", Ctrl+A became an "a" - even with xdotool and pauses between the
keys. Keys without a modifier (Backspace, arrows, Enter) still go through XTEST; only text arrives
this way: a datagram {"text": ...} to <run>/osk-<app>.sock, which the app inserts itself.
"""
from __future__ import annotations

import json
import logging
import os
import socket
import stat
from typing import Callable

_log = logging.getLogger("couch.oskdirect")

MAX_BYTES = 4096


def send(path: str, text: str) -> bool:
    """True if the app accepted the text (otherwise XTEST as a fallback). Never blocks."""
    data = json.dumps({"text": text}, ensure_ascii=False).encode("utf-8")
    if not text or len(data) > MAX_BYTES:
        return False
    s = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    try:
        s.setblocking(False)
        s.sendto(data, path)
        return True
    except OSError as e:                # no app at the input (exited, older version): fall back
        _log.debug("On-screen keyboard directly to %s: %s", path, e)
        return False
    finally:
        s.close()


def parse(data: bytes) -> str:
    try:
        msg = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return ""
    text = msg.get("text") if isinstance(msg, dict) else None
    return text if isinstance(text, str) else ""


class Server:
    """Input in a GTK app: reads datagrams in the GLib main loop and calls on_text."""

    def __init__(self, path: str, on_text: Callable[[str], None]):
        from gi.repository import GLib
        self.path, self.on_text, self._GLib = path, on_text, GLib
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        self._remove_stale()
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        self.sock.setblocking(False)
        old = os.umask(0o177)                   # only the own user may write to it
        try:
            self.sock.bind(path)
        finally:
            os.umask(old)
        self.source = GLib.unix_fd_add_full(GLib.PRIORITY_DEFAULT, self.sock.fileno(), GLib.IOCondition.IN, self._ready)

    def _remove_stale(self) -> None:
        try:
            st = os.lstat(self.path)
        except FileNotFoundError:
            return
        if not stat.S_ISSOCK(st.st_mode):
            raise OSError("%s isn't a socket" % self.path)
        os.unlink(self.path)                    # leftover of an earlier instance (a socket only, never a file)

    def _ready(self, *_a) -> bool:
        while True:
            try:
                data = self.sock.recv(MAX_BYTES)
            except BlockingIOError:
                return True
            except OSError as e:
                _log.warning("On-screen keyboard input: %s", e)
                return True
            text = parse(data)
            if text:
                try:
                    self.on_text(text)
                except Exception:
                    _log.exception("On-screen keyboard: inserting text")

    def close(self) -> None:
        if self.source:
            self._GLib.source_remove(self.source)
            self.source = 0
        try:
            self.sock.close()
            if stat.S_ISSOCK(os.lstat(self.path).st_mode):
                os.unlink(self.path)
        except OSError:
            pass
