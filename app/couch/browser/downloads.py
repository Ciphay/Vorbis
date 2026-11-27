"""Downloads of the browser (E59, E60): file names, jobs for the home screen, reading the list.

Since E60 the home screen does the downloading itself (couch/fetcher.py): the browser writes one job per download
(write_request) and reads the list <state>/downloads.json only for its display (read).
state: queued | running | paused | done | failed | cancelled. Standard library only.

What WebKit downloads itself (blob:, data:, POST) is kept by LocalLog in <state>/browser-downloads.json
(E99); the home screen reads it with read_local and shows the entries in the Control Center.
"""
from __future__ import annotations

import json
import os
import re
import time
import uuid

KEEP = 30
STATES = ("queued", "running", "paused", "done", "failed", "cancelled")
LOCAL_FILE = "browser-downloads.json"
LOCAL_STATES = ("running", "done", "failed", "cancelled")
LOCAL_SAVE_GAP = 1.0            # write the state of a running download at most this often (seconds)
TEXT_CLOSED = "Cancelled: the browser was closed."
TEXT_ENDED = "Cancelled: the browser quit unexpectedly."
ARCHIVE_SUFFIXES = (".zip", ".7z", ".rar", ".tar", ".tar.gz", ".tgz", ".tar.xz", ".txz", ".tar.bz2",
                    ".tar.zst", ".iso")
_BAD = re.compile(r"[\x00-\x1f/\\:*?\"<>|]+")


def safe_name(name: str) -> str:
    """File name from the page's suggestion: no path, no control characters, not empty."""
    name = os.path.basename((name or "").replace("\\", "/")).strip()
    name = _BAD.sub("_", name).strip(" .")
    if not name or name in (".", ".."):
        name = "Download"
    if len(name.encode("utf-8")) > 200:
        stem, ext = split_ext(name)
        while len((stem + ext).encode("utf-8")) > 200 and stem:
            stem = stem[:-1]
        name = (stem or "Download") + ext
    return name


def split_ext(name: str) -> tuple[str, str]:
    low = name.lower()
    for ext in sorted(ARCHIVE_SUFFIXES, key=len, reverse=True):
        if low.endswith(ext) and len(name) > len(ext):
            return name[:-len(ext)], name[-len(ext):]
    stem, ext = os.path.splitext(name)
    return (stem, ext) if stem else (name, "")


def unique_path(folder: str, name: str) -> str:
    """Free path in the folder: "game.zip", otherwise "game (2).zip", "game (3).zip" ..."""
    name = safe_name(name)
    path = os.path.join(folder, name)
    if not os.path.lexists(path):
        return path
    stem, ext = split_ext(name)
    n = 2
    while True:
        path = os.path.join(folder, "%s (%d)%s" % (stem, n, ext))
        if not os.path.lexists(path):
            return path
        n += 1


def is_archive(name: str) -> bool:
    return str(name or "").lower().endswith(ARCHIVE_SUFFIXES)


def read(path: str) -> list[dict]:
    """The entries of the file; if it is missing or broken: []."""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return []
    items = data.get("items") if isinstance(data, dict) else None
    out = []
    for item in items if isinstance(items, list) else []:
        if isinstance(item, dict) and item.get("id") and item.get("state") in STATES:
            out.append(item)
    return out[:KEEP]


def write_request(spool_dir: str, url: str, name: str, headers: dict | None = None) -> str:
    """Download job for the home screen (E60): one file per download in <state>/download-requests/.
    Written under a different name first, then renamed: the home screen never reads a half-written file.
    Permissions 0600, the headers may contain cookies."""
    os.makedirs(spool_dir, exist_ok=True)
    path = os.path.join(spool_dir, "%d-%s.json" % (time.time_ns(), uuid.uuid4().hex[:8]))
    tmp = path + ".neu"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump({"url": url, "name": name, "headers": dict(headers or {})}, f, ensure_ascii=False)
    os.replace(tmp, path)
    return path


def _int(value) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def proc_start(pid: int) -> str | None:
    """Start time of the process (field 22 of /proc/<pid>/stat, ticks since boot) or
    None if it does not exist. Together with the PID it detects a reused PID."""
    try:
        with open("/proc/%d/stat" % int(pid), "rb") as f:
            blob = f.read(4096)
    except (OSError, ValueError):
        return None
    fields = blob.rpartition(b")")[2].split()       # the name in parentheses may contain spaces
    return fields[19].decode("ascii", "replace") if len(fields) > 19 else ""


def owner_gone(item: dict) -> bool:
    """Is the browser that writes this entry no longer alive? (E99) Without a PID: cannot tell."""
    pid = _int(item.get("pid"))
    if not pid:
        return False
    start = proc_start(pid)
    if start is None:
        return True
    return bool(item.get("pid_start")) and bool(start) and start != item["pid_start"]


def read_local(path: str) -> list[dict]:
    """The downloads that WebKit loads itself (file from LocalLog), checked and with fixed fields:
    [{id, name, path, received, total, state, error, started, finished, pid, pid_start}]. If missing: []."""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return []
    items = data.get("items") if isinstance(data, dict) else None
    out = []
    for item in items if isinstance(items, list) else []:
        if not (isinstance(item, dict) and isinstance(item.get("id"), str) and item.get("state") in LOCAL_STATES
                and isinstance(item.get("path"), str) and os.path.isabs(item["path"])):
            continue
        out.append({"id": item["id"], "name": str(item.get("name") or os.path.basename(item["path"])),
                    "path": item["path"], "received": _int(item.get("received")), "total": _int(item.get("total")),
                    "state": item["state"], "error": str(item.get("error") or ""),
                    "started": float(_int(item.get("started"))), "finished": float(_int(item.get("finished"))),
                    "pid": _int(item.get("pid")), "pid_start": str(item.get("pid_start") or "")})
    return out[:KEEP]


class LocalLog:
    """List of the downloads that WebKit loads itself (E99). Written only by the browser, atomically and
    with permissions 0600; newest first, at most KEEP. What is still "running" at startup died
    with the previous browser and counts as cancelled. Every entry carries the browser's PID and start time:
    if it dies without quit() (crash, SIGKILL, power loss), the home screen sees from that that
    "running" is no longer true (otherwise the entry would block sleep mode and the screensaver)."""

    def __init__(self, path: str, clock=time.time, monotonic=time.monotonic):
        self.path = path
        self.clock = clock
        self.monotonic = monotonic
        self._written = 0.0
        self.pid = os.getpid()
        self.pid_start = proc_start(self.pid) or ""
        self.items = read_local(path)
        stale = False
        for item in self.items:
            if item["state"] == "running":
                item.update(state="cancelled", error=TEXT_CLOSED, finished=self.clock())
                stale = True
        if stale:
            self.save()

    def add(self, name: str, path: str, total: int = 0) -> str:
        item_id = "b-" + uuid.uuid4().hex[:12]
        self.items.insert(0, {"id": item_id, "name": name, "path": path, "received": 0, "total": _int(total),
                              "state": "running", "error": "", "started": self.clock(), "finished": 0,
                              "pid": self.pid, "pid_start": self.pid_start})
        del self.items[KEEP:]
        self.save()
        return item_id

    def get(self, item_id: str) -> dict | None:
        return next((i for i in self.items if i["id"] == item_id), None)

    def progress(self, item_id: str, received: int, total: int = 0) -> None:
        """Throttled: onto the disk at most every LOCAL_SAVE_GAP seconds."""
        item = self.get(item_id)
        if item is None or item["state"] != "running":
            return
        item["received"] = _int(received)
        if total:
            item["total"] = _int(total)
        if self.monotonic() - self._written >= LOCAL_SAVE_GAP:
            self.save()

    def end(self, item_id: str, state: str, error: str = "", path: str = "") -> None:
        item = self.get(item_id)
        if item is None or item["state"] != "running" or state not in LOCAL_STATES:
            return
        item.update(state=state, error=error, finished=self.clock())
        if path:
            item.update(path=path, name=os.path.basename(path))
        if state == "done" and item["total"] < item["received"]:
            item["total"] = item["received"]
        self.save()

    def close_running(self) -> None:
        """End of the browser: whatever is still running is cancelled (WebKit does not resume)."""
        changed = False
        for item in self.items:
            if item["state"] == "running":
                item.update(state="cancelled", error=TEXT_CLOSED, finished=self.clock())
                changed = True
        if changed:
            self.save()

    def save(self) -> bool:
        self._written = self.monotonic()
        try:
            os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
            tmp = "%s.%d.neu" % (self.path, os.getpid())
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump({"version": 1, "items": self.items}, f, ensure_ascii=False, indent=1)
            os.replace(tmp, self.path)
            return True
        except OSError:
            return False
