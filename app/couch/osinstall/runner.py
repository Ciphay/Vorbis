"""The run of an installation: steps with progress, in a thread of its own. Two kinds: the real one (archinstall, NOT CONNECTED YET) and the
simulated one that the interface is built and tested with. Progress goes out as {items, done, total, percent} to `emit`, the end as `finish`."""
from __future__ import annotations

import os
import threading
import time
from typing import Callable

STEPS = ("partition", "format", "packages", "configure", "network", "bootloader", "finish")
NOT_CONNECTED = "The installation engine (archinstall) is not connected yet."


class Run:
    def __init__(self, choices: dict, emit: Callable[[dict], None], finish: Callable[[bool, str], None], fake: bool):
        self.choices, self.emit, self.finish, self.fake = choices, emit, finish, fake
        self.items = [{"id": s, "state": "waiting", "percent": 0} for s in STEPS]
        self._cancel = threading.Event()
        self._thread: threading.Thread | None = None
        self.started = 0.0

    def start(self) -> None:
        self.started = time.time()
        self._thread = threading.Thread(target=self._run, name="osinstall-run", daemon=True)
        self._thread.start()

    def cancel(self) -> None:
        self._cancel.set()

    def _progress(self) -> None:
        done = sum(1 for i in self.items if i["state"] == "done")
        part = sum(i["percent"] for i in self.items if i["state"] == "running") / 100.0
        self.emit({"items": [dict(i) for i in self.items], "done": done, "total": len(self.items),
                   "percent": round((done + part) * 100 / len(self.items), 1), "started": self.started})

    def _run(self) -> None:
        if not self.fake:
            self.finish(False, NOT_CONNECTED)
            return
        speed = float(os.environ.get("COUCH_OSINSTALL_FAKE_SPEED", "1") or 1)
        for item in self.items:
            item["state"] = "running"
            for pct in range(0, 101, 10):
                if self._cancel.is_set():
                    item["state"] = "waiting"
                    self._progress()
                    self.finish(False, "cancelled")
                    return
                item["percent"] = pct
                self._progress()
                time.sleep(0.25 / speed if item["id"] != "packages" else 0.6 / speed)
            item["state"], item["percent"] = "done", 100
            self._progress()
        self.finish(True, "")
