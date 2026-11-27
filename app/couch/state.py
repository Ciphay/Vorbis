"""The state that both sides fetch via sys.state and keep up to date through the "state" event.
It lives in Python so that a reloaded page (crash of the web process) immediately
knows again what is running."""
from __future__ import annotations

import copy
import time
from typing import Any, Callable

from . import VERSION


def initial_state() -> dict:
    return {
        "version": VERSION,
        "foreground": None,          # entryId of the foreground app, None = Home
        "overlay": "hidden",         # "hidden" | "passive" | "active"
        "running": [],               # [{entryId, appId, title, kind, frozen, started, closing}]
        "pads": [],                  # [{id, name, battery, charging, type, slot}]
        "volume": {"level": 0, "muted": False, "sink": ""},
        "network": {"state": "unknown", "type": "", "name": ""},
        "hdr": {"supported": False, "enabled": False, "active": False},
        "notifications": 0,
        "jobs": [],                  # [{id, title, percent, state}]
        "downloads": [],             # fetcher.view: own downloads and those of the browser (local: true, E59)
        "mouseMode": False,
        "visible": True,             # False: Home not in front and overlay hidden -> pages idle
        "saver": False,              # screensaver open: the Home page idles (E99, even before the shell starts)
        # Settings that the page evaluates itself (the wiring carries them over from the config)
        # soundPack: E104 default "couch" (the "vorbis" pack only if web/sounds/vorbis exists)
        "ui": {"sounds": True, "soundVolume": 60, "soundPack": "couch", "reduceMotion": False, "scale": 1.0,
               "clock24h": True, "liveBackground": True, "areaScale": 100},
        "update_available": False,   # badge on the gear: a system update is waiting (E32)
        "sleep_timer": None,         # E107: {"until": <unix>, "minutes": n} | None (wiring_sleeptimer)
        "setup": {"due": False, "state": ""},   # E105: due = show the wizard on its own now (wiring_setup)
    }


class StateStore:
    def __init__(self, emit: Callable[[str, dict], None] | None = None, initial: dict | None = None):
        self._emit = emit
        self._state = initial_state()
        if initial:
            self._state.update(copy.deepcopy(initial))

    def get(self) -> dict:
        out = copy.deepcopy(self._state)
        out["time"] = time.time()
        return out

    def value(self, key: str, default: Any = None) -> Any:
        return copy.deepcopy(self._state.get(key, default))

    def update(self, **partial: Any) -> None:
        """Applies the values and emits only what has actually changed."""
        changed = {}
        for key, value in partial.items():
            if key not in self._state or self._state[key] != value:
                self._state[key] = copy.deepcopy(value)
                changed[key] = copy.deepcopy(value)
        if changed and self._emit:
            self._emit("state", changed)
