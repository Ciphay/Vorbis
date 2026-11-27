"""Log of the Home. app/couch-home redirects stdout and stderr to <state>/home.log;
here we only format and rotate during the run (GTK, WebKit and the page write to
the same stream, hence no dedicated file handler)."""
from __future__ import annotations

import logging
import os
import re
import sys
import threading

MAX_BYTES = 2 * 1024 * 1024
KEEP = 3
APPEND_LIMIT = 5 * 1024 * 1024      # logs under <state>/apps that are appended to (capped)
_lock = threading.Lock()
_count = 0


def rotate_files(path: str, keep: int = KEEP) -> None:
    """home.log -> home.log.1 -> … ; the oldest version is dropped."""
    for i in range(keep, 0, -1):
        src = path if i == 1 else "%s.%d" % (path, i - 1)
        try:
            os.replace(src, "%s.%d" % (path, i))
        except OSError:
            pass


def capped(path: str, limit: int = APPEND_LIMIT) -> str:
    """Path of a log that is opened for appending ("a"): if it is larger than limit, it becomes
    <path>.1 (the older version is dropped), and the writer starts over. Otherwise the
    legendary, download-Steam and launcher logs would grow without bound with every run (E99).

    Call only where the file is opened for appending, never for reading: otherwise the log
    of a running writer would be moved away (end of error, "MELDUNG:" line)."""
    try:
        if os.path.getsize(path) > limit:
            os.replace(path, path + ".1")
    except OSError:
        pass                            # missing or not renamable: then simply no limit
    return path


def _maybe_rotate() -> None:
    """If the file grows too large during the run, start a new one and redirect fd 1/2 to it.
    Child processes holding the old descriptor keep writing to the rotated file."""
    path = os.environ.get("COUCH_LOG_FILE")
    if not path:
        return
    try:
        st = os.fstat(2)
        if st.st_size < MAX_BYTES or os.stat(path).st_ino != st.st_ino:
            return
        rotate_files(path)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        os.dup2(fd, 1)
        os.dup2(fd, 2)
        os.close(fd)
    except OSError:
        pass


class _Handler(logging.StreamHandler):
    def emit(self, record: logging.LogRecord) -> None:
        global _count
        super().emit(record)
        with _lock:
            _count += 1
            if _count % 200 == 0:
                _maybe_rotate()


def setup(level: str | None = None) -> None:
    root = logging.getLogger()
    if any(isinstance(h, _Handler) for h in root.handlers):
        return
    handler = _Handler(sys.stderr)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname).1s %(name)s: %(message)s",
                                           "%Y-%m-%d %H:%M:%S"))
    root.addHandler(handler)
    name = (level or os.environ.get("COUCH_LOG_LEVEL") or "INFO").upper()
    root.setLevel(getattr(logging, name, logging.INFO))


def get(name: str) -> logging.Logger:
    return logging.getLogger("couch." + name)


# Lines with no information for the error window: with UMU_LOG=1 umu lists every environment variable (for
# exported shell functions including the body over many lines); the cause was then no longer visible
_ENV_DUMP = re.compile(r"^\[umu\.__main__:\d+\] DEBUG: [A-Za-z_][A-Za-z0-9_%]*=")


def _readable(text: str) -> list:
    out, in_func = [], False
    for line in text.splitlines():
        if _ENV_DUMP.match(line):
            in_func = "BASH_FUNC_" in line.split("=", 1)[0] and not line.rstrip().endswith("}")
            continue
        if in_func:                             # body of a shell function up to the closing brace
            if line.strip() == "}":
                in_func = False
            continue
        out.append(line)
    return out


def tail(path: str, lines: int = 20, max_bytes: int = 16384) -> str:
    """The last lines of a log file (for error messages in the UI), without umu's
    listing of the environment."""
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - max_bytes))
            data = f.read()
    except OSError:
        return ""
    text = data.decode("utf-8", "replace")
    return "\n".join(_readable(text)[-lines:])
