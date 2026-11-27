"""Gemeinsame Leser der Einstellungsbereiche (PipeWire, NetworkManager, BlueZ, ostree, …).

Every reader gets run_read passed in or accepts plain text, so it can be checked with
made-up output. Anything that writes is never here, except when clearly encapsulated
(nm.wifi_connect, bluez.GioBluez) and switched off in test mode.
"""
from __future__ import annotations

import os
import time

from ... import paths as _paths


def test_mode() -> bool:
    """Test mode per the blueprint, section 7: nothing may change the machine then. Same
    definition as everywhere in the home screen (paths.test_mode): COUCH_TEST_ROOT set OR COUCH_TEST=1.
    A second, narrower rule here left Bluetooth, Wi-Fi and system update live as soon as a
    run only set COUCH_TEST=1."""
    return _paths.test_mode()


def log_write(paths, text: str) -> None:
    """Line to <state>/writes.log, for write paths that cannot go through run_write."""
    try:
        os.makedirs(paths.state_dir, exist_ok=True)
        with open(os.path.join(paths.state_dir, "writes.log"), "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {text}\n")
    except OSError:
        pass


def silent_helper(path: str) -> bool:
    """Is this a helper that can never ask for a password? Bazzite's polkit helpers call
    themselves via pkexec; that is only acceptable with --disable-internal-agent (otherwise
    pkexec could prompt on a terminal). If the file or the option is missing: do not use it."""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            text = f.read(8192)
    except OSError:
        return False
    return "pkexec" not in text or "--disable-internal-agent" in text


class TtlCache:
    """Small cache with expiry; the clock is pluggable (tests)."""

    def __init__(self, ttl: float, clock=time.monotonic):
        self.ttl = ttl
        self.clock = clock
        self._data: dict = {}

    def get(self, key, loader):
        hit = self._data.get(key)
        now = self.clock()
        if hit is not None and now - hit[0] < self.ttl:
            return hit[1]
        value = loader()
        self._data[key] = (now, value)
        return value

    def put(self, key, value) -> None:
        self._data[key] = (self.clock(), value)

    def drop(self, key=None) -> None:
        if key is None:
            self._data.clear()
        else:
            self._data.pop(key, None)


def fmt_bytes(n: int | float | None) -> str:
    """Size as Steam and game consoles show it: steps of 1024, labelled GB/TB,
    German comma. (So the numbers match what you know from Steam.)"""
    if n is None:
        return "Unknown"
    n = float(n)
    for unit, size in (("TB", 1024.0 ** 4), ("GB", 1024.0 ** 3), ("MB", 1024.0 ** 2), ("KB", 1024.0)):
        if n >= size:
            v = n / size
            s = f"{v:.0f}" if v >= 100 else f"{v:.1f}"
            if s.endswith(".0"):
                s = s[:-2]
            return f"{s} {unit}"
    return f"{int(n)} B"
