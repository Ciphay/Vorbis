"""The run of an installation: steps with progress, in a thread of its own. Two kinds: the real one (the privileged helper that runs
archinstall) and the simulated one that the interface is built and tested with. Progress goes out as {items, done, total, percent, started}
to `emit`, the end as `finish(ok, error)`.

Real run: the part writes the archinstall configuration and the credentials to /run/vorbis-installer (a folder of the live user, mode 0700,
on a tmpfs), then `sudo -n .../vorbis-install-run install <request.json>` prints `STEP <id> <percent>` lines and `RESULT ok|error <text>`.
COUCH_OSINSTALL_HELPER and COUCH_OSINSTALL_SUDO (empty = no sudo) replace the helper and sudo, for tests.
"""
from __future__ import annotations

import json
import os
import subprocess
import threading
import time
from typing import Callable

STEPS = ("partition", "format", "packages", "configure", "network", "bootloader", "finish")
FOLDER = "/run/vorbis-installer"
HELPER = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.realpath(__file__)))), "bin", "vorbis-install-run")


def write_request(config: dict, creds: dict, extra: dict, folder: str = FOLDER) -> str:
    """Writes configuration, credentials and the request (all 0600, in a folder 0700) and returns the path of the request."""
    os.makedirs(folder, mode=0o700, exist_ok=True)
    os.chmod(folder, 0o700)
    paths = {}
    for name, data in (("config", config), ("creds", creds)):
        path = os.path.join(folder, "%s.json" % name)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        paths[name] = path
    req = os.path.join(folder, "request.json")
    fd = os.open(req, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump({**paths, **extra}, fh)
    return req


class Run:
    def __init__(self, choices: dict, emit: Callable[[dict], None], finish: Callable[[bool, str], None], fake: bool, request: str = ""):
        self.choices, self.emit, self.finish, self.fake, self.request = choices, emit, finish, fake, request
        self.items = [{"id": s, "state": "waiting", "percent": 0} for s in STEPS]
        self._cancel = threading.Event()
        self._proc: subprocess.Popen | None = None
        self._thread: threading.Thread | None = None
        self.started = 0.0

    def start(self) -> None:
        self.started = time.time()
        self._thread = threading.Thread(target=self._run, name="osinstall-run", daemon=True)
        self._thread.start()

    def cancel(self) -> None:
        self._cancel.set()
        proc = self._proc
        if proc is not None and proc.poll() is None:
            proc.terminate()

    def _progress(self) -> None:
        done = sum(1 for i in self.items if i["state"] == "done")
        part = sum(i["percent"] for i in self.items if i["state"] == "running") / 100.0
        self.emit({"items": [dict(i) for i in self.items], "done": done, "total": len(self.items),
                   "percent": round((done + part) * 100 / len(self.items), 1), "started": self.started})

    def _run(self) -> None:
        if self.fake:
            self._run_fake()
        else:
            self._run_real()

    def _item(self, step_id: str) -> dict | None:
        return next((i for i in self.items if i["id"] == step_id), None)

    def _set(self, step_id: str, percent: int) -> None:
        """A step reports its percent: the ones before it are done, it runs (or is done at 100)."""
        index = STEPS.index(step_id)
        for i, item in enumerate(self.items):
            if i < index:
                item["state"], item["percent"] = "done", 100
            elif i > index:
                item["state"], item["percent"] = "waiting", 0      # a step that comes back (the long package list) means the later ones are not done yet
        item = self.items[index]
        item["percent"] = max(0, min(100, percent))
        item["state"] = "done" if percent >= 100 else "running"
        self._progress()

    def _run_real(self) -> None:
        helper = os.environ.get("COUCH_OSINSTALL_HELPER") or HELPER
        sudo = os.environ.get("COUCH_OSINSTALL_SUDO")
        cmd = ([sudo] if sudo else [] if sudo == "" else ["sudo", "-n"]) + [helper, "install", self.request]
        try:
            self._proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace")
        except OSError as e:
            self.finish(False, "The installer could not be started: %s" % e)
            return
        result = None
        for line in self._proc.stdout:
            line = line.strip()
            if line.startswith("STEP "):
                parts = line.split()
                if len(parts) == 3 and parts[1] in STEPS and parts[2].isdigit():
                    self._set(parts[1], int(parts[2]))
            elif line.startswith("RESULT "):
                result = line[7:]
        self._proc.stdout.close()
        code = self._proc.wait()
        if self._cancel.is_set():
            self.finish(False, "cancelled")
        elif result == "ok" and code == 0:
            for item in self.items:
                item["state"], item["percent"] = "done", 100
            self._progress()
            self.finish(True, "")
        else:
            error = result[6:].strip() if result and result.startswith("error") else "The installer ended with code %d." % code
            self.finish(False, error or "The installation did not work.")

    def _run_fake(self) -> None:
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
