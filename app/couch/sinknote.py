"""Note of the audio output from before the session: <state>/sink-before.

At startup the Home makes the TV the default output (pactl set-default-sink), and
WirePlumber remembers that permanently. The supervisor is meant to restore it at session end, but
on shutdown and reboot it is killed hard before it gets the chance. Therefore:

- Before every switch the Home records here what applied before (line 1, stays for the
  whole session) and what is switched to (line 2).
- Before shutdown, reboot and desktop switch the Home restores it itself (restore).
- If the note is left behind anyway (session ended from outside), the supervisor evaluates it at the
  next start (session/supervisor.py, sink_at_start) and deletes it.

Only files in our own state folder; the command itself goes through run_write.
"""
from __future__ import annotations

import os
from typing import Any, Callable

from . import log, paths, system

_log = log.get("sinknote")


def _usable(name: Any) -> bool:
    # The name ends up as an argument to pactl: never anything that looks like a switch
    return (isinstance(name, str) and 0 < len(name) < 300 and name.isprintable()
            and not name.startswith("-") and "\n" not in name)


def read(path: str | None = None) -> tuple[str, str] | None:
    """(before, switched to) or None if there is no usable note."""
    try:
        with open(path or paths.sink_before_file(), encoding="utf-8", errors="replace") as f:
            lines = [line.strip() for line in f.read().splitlines()]
    except OSError:
        return None
    before = lines[0] if lines else ""
    during = lines[1] if len(lines) > 1 else ""
    return (before, during) if _usable(before) else None


def record(old: Any, new: Any, path: str | None = None) -> None:
    """Call before switching the default output. old = what applies right now. The first
    entry of the session stays as "before"; later ones only change the target."""
    if not _usable(new):
        return
    path = path or paths.sink_before_file()
    known = read(path)
    if known is not None:
        before = known[0]
    elif _usable(old) and old != new:
        before = old
    else:
        return                              # nothing to switch, or unknown what applied before
    try:
        system.write_atomic(path, "%s\n%s\n" % (before, new))
    except OSError as e:
        _log.warning("Audio output note not writable: %s", e)


def restore(write: Callable[..., Any] = system.run_write, path: str | None = None) -> bool:
    """Make the output from before the session the default again and delete the note.
    Blocks briefly (pactl): call from a worker thread. True if it was restored."""
    path = path or paths.sink_before_file()
    known = read(path)
    if known is None:
        return False
    before, during = known
    ok = True
    if before != during:
        result = write(["pactl", "set-default-sink", before], timeout=5.0,
                       note="Sound output from before the session")
        ok = getattr(result, "returncode", 1) == 0
    if ok:
        try:
            os.unlink(path)                 # exactly this one file
        except OSError:
            pass
    else:
        _log.warning("Audio output could not be restored to %s", before)
    return ok
