"""Screenshot with the controller (requested 2026-10-21, like the Create button on the console).

Trigger (padlogic): hold PS and press Create ("create") or, with input.capture_button =
"create", Create alone ("create-solo"). On a PC a game still sees the Create button (as
Select/Back, often map or menu); that is why PS + Create is the default. In pointer mode (E99)
"hold Create + D-pad/L1/R1" remembers a jump spot: there the input service reports
"create-solo" only when Create is released, and not at all if a spot was remembered meanwhile.

Gamescope itself takes the picture (`gamescopectl screenshot <path>`: the whole image as it appears on the
TV, at full resolution). Gamescope writes the file shortly afterwards; the notification only
comes once it exists. Saved in the XDG Pictures folder (E104, paths.user_dir_at) under
“Screenshots” (or "Screenshots" if the Pictures folder is the English "Pictures") as
"<title> <date time>.png"; e.g. ~/Bilder/Bildschirmfotos. The Explorer shows the folder as the
place “Screenshots”. In test mode it lives in the cage (<COUCH_TEST_ROOT>/home, E99).

E120: The media gallery (gallery.py, tile under "Media") reads title and time from this file name
(gallery.parse_name); file_name and parse_name belong together. After every saved photo
take calls on_saved(path) if set (wiring_gallery: an open gallery reloads).
"""
from __future__ import annotations

import os
import re
import time
from typing import Any, Callable

from . import log, paths

_log = log.get("capture")

DEBOUNCE_S = 1.0            # both paths at once (Create pressed before PS) yield one photo
WAIT_S = 4.0
MODES = ("ps-create", "create")


def folder() -> str:
    """Folder of the screenshots. In test mode under <COUCH_TEST_ROOT>/home: a test run outside the
    scenarios would otherwise write into the user's real ~/Bilder (E99). If the Pictures folder is missing entirely, the console
    creates it in German (missing="de", German UI)."""
    pictures = paths.user_dir_at("PICTURES", missing="de")
    sub = "Screenshots" if os.path.basename(pictures.rstrip(os.sep)) == "Pictures" else "Screenshots"
    return os.path.join(pictures, sub)


def clean_title(title: str | None) -> str:
    """Title as it appears in the file name: without characters that trouble file names, at most 80 characters. The
    media gallery finds a game's photos the same way (gallery.list {game}, E120)."""
    clean = re.sub(r'[/\\:*?"<>|\x00-\x1f\x7f]', "", str(title or ""))
    clean = re.sub(r"\s+", " ", clean).strip(" .")
    return clean[:80].rstrip(" .") or "Home"


def file_name(title: str, when: float) -> str:
    """"Alan Wake 2 2026-10-21 13-05-12.png": without characters that trouble file names."""
    return "%s %s.png" % (clean_title(title), time.strftime("%Y-%m-%d %H-%M-%S", time.localtime(when)))


class Capture:
    """config.get; front_title() -> title of the front app or None (Home); run_write like
    system.run_write; notify(title, body, ok); background(fn, *args) starts a worker thread."""

    def __init__(self, config: Any, front_title: Callable[[], str | None], run_write: Callable[..., Any],
                 notify: Callable[[str, str, bool], None], background: Callable[..., Any],
                 clock: Callable[[], float] = time.monotonic, wall: Callable[[], float] = time.time,
                 sleep: Callable[[float], None] = time.sleep):
        self.config, self.front_title, self.run_write = config, front_title, run_write
        self.notify, self.background = notify, background
        self.clock, self.wall, self.sleep = clock, wall, sleep
        self._last = -1e9
        self.on_saved: Callable[[str], None] | None = None      # E120: set by wiring_gallery

    def on_gesture(self, kind: str) -> bool:
        """Main loop. Returns True if a photo was triggered."""
        mode = self.config.get("input.capture_button", "ps-create")
        if kind == "create-solo" and mode != "create":
            return False                        # Create alone belongs to the game or the UI
        now = self.clock()
        if now - self._last < DEBOUNCE_S:
            return False
        self._last = now
        self.background(self.take, self.front_title() or "Home")
        return True

    def take(self, title: str) -> str | None:
        """Worker thread: take the picture and wait for the file. Returns the path or None."""
        target = folder()
        try:
            os.makedirs(target, exist_ok=True)
        except OSError as e:
            _log.warning("Screenshot: folder %s: %s", target, e)
            self.notify("Screenshot failed", "Couldn't create the screenshots folder.", False)
            return None
        base = os.path.join(target, file_name(title, self.wall()))[:-4]
        path, n = base + ".png", 2
        while os.path.lexists(path):
            path, n = "%s (%d).png" % (base, n), n + 1
        r = self.run_write(["gamescopectl", "screenshot", path], timeout=5, note="capture")
        waited = 0.0
        while r.returncode == 0 and waited < WAIT_S:
            try:
                if os.path.getsize(path) > 0:
                    _log.info("Screenshot: %s", path)
                    self.notify("Screenshot saved", "Media › Media Gallery · " + os.path.basename(path), True)
                    if self.on_saved is not None:
                        try:
                            self.on_saved(path)
                        except Exception:  # noqa: BLE001 - the gallery is a bonus, the photo is saved
                            _log.exception("Screenshot: on_saved")
                    return path
            except OSError:
                pass
            self.sleep(0.1)
            waited += 0.1
        _log.warning("Screenshot: no file (rc=%s) %s", r.returncode, (getattr(r, "stderr", "") or "").strip())
        self.notify("Screenshot failed", "Gamescope didn't save a screenshot.", False)
        return None
