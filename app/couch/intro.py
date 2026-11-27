"""Start animation of the Home page (blueprint E92, wish 2026-10-22: "Create a start animation when
Vorbis OS starts", "animated with sound").

Only the decision is made here whether the page shows it (the UI host then appends intro=1 to the
address); the animation itself is app/web/js/components/intro.js.

It is shown once per Game Mode session: on power-on, on return from
Desktop mode and after “Restart Vorbis OS”. Not after returning from Steam Big Picture
and not when the supervisor restarts the Home page after a crash: Then the runtime folder
holds the mark intro-shown, younger than the session.env that the supervisor writes at the start of
each session. Reloading the page in the same process does not even ask (host.py).
Setting ui.intro (Home-Bildschirm › Startanimation). In test mode only with COUCH_TEST_INTRO=1.
"""
from __future__ import annotations

import os
from typing import Any

from . import log, paths

_log = log.get("intro")

MARK = "intro-shown"
SESSION_ENV = "session.env"         # written by the supervisor once at the start of the session


def _mtime(path: str) -> float | None:
    try:
        return os.stat(path).st_mtime
    except OSError:
        return None


def due(config: Any) -> bool:
    """Should the page show the start animation now? Also sets the mark at the same time."""
    if paths.test_mode() and os.environ.get("COUCH_TEST_INTRO") != "1":
        return False
    try:
        if config is not None and config.get("ui.intro", True) is False:
            return False
    except Exception:
        _log.exception("ui.intro")
    run = paths.run_dir()
    mark, session = _mtime(os.path.join(run, MARK)), _mtime(os.path.join(run, SESSION_ENV))
    if mark is not None and (session is None or mark >= session):
        return False
    try:
        os.makedirs(run, mode=0o700, exist_ok=True)
        with open(os.path.join(run, MARK), "w", encoding="utf-8") as f:
            f.write("1\n")
    except OSError as e:
        _log.warning("Mark of the start animation not writable: %s", e)
    return True


def forget() -> None:
    """Vorbis OS neu starten (restart): show again on the next start."""
    try:
        os.unlink(os.path.join(paths.run_dir(), MARK))
    except FileNotFoundError:
        pass
    except OSError as e:
        _log.warning("Mark of the start animation not removed: %s", e)
