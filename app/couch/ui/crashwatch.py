"""Detect a crash loop of a web process (no GTK, usable on its own for tests).

UiHost reloads a page after each crash of its web process. If it keeps dying without the page
having beaten once in between (sys.beat arrives every 5 s), the user only sees a black screen,
while every new first frame could fool the supervisor into thinking it is alive. From LIMIT such
crashes within WINDOW_S, crashed() returns True: Home then ends as a crash, and the
fallback (previous, Steam) takes over.
"""
from __future__ import annotations

import time
from typing import Callable

LIMIT = 5
WINDOW_S = 60.0


class CrashWatch:
    def __init__(self, limit: int = LIMIT, window_s: float = WINDOW_S,
                 clock: Callable[[], float] = time.monotonic):
        self.limit = max(1, int(limit))
        self.window_s = float(window_s)
        self._clock = clock
        self._crashes: dict[str, list[float]] = {}

    def beat(self, role: str) -> None:
        """The page is really alive (sys.beat): earlier crashes no longer count."""
        self._crashes.pop(role, None)

    def crashed(self, role: str) -> bool:
        """One crash. True = crash loop (LIMIT within WINDOW_S without a heartbeat in between)."""
        now = self._clock()
        recent = [t for t in self._crashes.get(role, []) if now - t < self.window_s] + [now]
        self._crashes[role] = recent
        return len(recent) >= self.limit
