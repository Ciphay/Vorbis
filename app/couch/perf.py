"""Performance overlay (mangoapp), frame-rate limit and game resolution.

Standalone service without GLib. The wiring creates it once:

    perf = PerfService(config, gs, run_write=wiring.write3)    # (rc, out, err); mangoapp file from $MANGOHUD_CONFIGFILE
    perf.apply_on_start()                     # at Home start
    perf.apply_for_app(entry)                 # an app comes to the front
    perf.restore_global()                     # Home is in front again / the app has ended
    perf.get() / perf.set(overlay=..., fpsLimit=..., resolution=...)     # RPC perf.get / perf.set

Blocks only briefly: a small file on tmpfs, X properties via gs and, only when
the limit changes, a call to gamescopectl (3 ms measured, but a subprocess). In Home
all calls therefore run in ONE dedicated worker thread of the wiring (wiring_settings,
order is preserved); gs and config are proxies there that reach into the main loop.
The main loop itself only calls fps_choices()/refresh_rate() (without a lock).

How it fits together:
- mangoapp runs in the session in a loop and re-reads $MANGOHUD_CONFIGFILE as soon as the
  file is overwritten. The session resets it to "no_display" at every start (05, 9).
- Frame-rate limit: the root property GAMESCOPE_FPS_LIMIT (01, 2.7) does NOT limit in this
  Gamescope (3.16.31-ogc2+) as soon as an app is in front: in the invisible Gamescope a
  Vulkan client kept running at 60 frames unchanged. `gamescopectl debug_set_fps_limit N` works:
  30 -> 30 frames, 20 -> 20, 40 at 60 Hz -> no effect (integer divisors only). Therefore
  the limit goes through run_write to gamescopectl; without run_write there is no limit. Measured in
  tests/features/settings-display/e2e_headless.py; not yet on the TV.
- The limit slows all windows except overlays, including our Home. Therefore it applies only
  while an app is in front.
"""
from __future__ import annotations

import logging
import os
import stat
import threading
from typing import Any, Callable

log = logging.getLogger("couch.perf")

# level -> content of the mangoapp file (all four seen in the finished image in the invisible Gamescope)
MANGO_LEVELS = {
    "off": "no_display\n",
    "fps": "preset=1\n",          # frame rate only
    "bar": "preset=2\n",          # one line: frame rate, frametime, CPU, GPU, RAM, VRAM
    "detailed": "preset=3\n",     # box with GPU/CPU/VRAM/RAM/frame rate/frametime
}
OVERLAY_LEVELS = tuple(MANGO_LEVELS)
OVERLAY_LABELS = {"off": "Off", "fps": "Frame rate only", "bar": "Bar", "detailed": "Detailed"}

# Font size of the display: mangoapp's default is made for a monitor, too small in 4K
FONT_SCALES = {"small": 1.0, "medium": 1.5, "large": 2.0, "xlarge": 2.5}
FONT_SCALE_LABELS = {"auto": "Automatic", "small": "Small", "medium": "Medium", "large": "Large",
                     "xlarge": "Very large"}

FPS_MIN = 20                      # smallest offered limit; every integer divisor of the refresh rate from here on is offered
RESOLUTIONS = {"native": None, "1440p": (2560, 1440), "1080p": (1920, 1080)}
RESOLUTION_LABELS = {"native": "Same as screen", "1440p": "1440p", "1080p": "1080p"}

GAMESCOPECTL = "gamescopectl"
FPS_LIMIT_COMMAND = "debug_set_fps_limit"
ATOM_LIMITER_FEEDBACK = "GAMESCOPE_LIMITER_FEEDBACK"     # 1 while Gamescope is limiting (read only)
ATOM_REFRESH = "GAMESCOPE_DISPLAY_REFRESH_RATE_FEEDBACK"
ATOM_MODE_CONTROL = "GAMESCOPE_XWAYLAND_MODE_CONTROL"
GAME_SERVER = 1                   # Xwayland 1 carries the games (E4)

DEFAULTS = {
    "perf.overlay": "off",
    "perf.font_scale": "auto",
    "perf.fps_limit": 0,
    "display.game_resolution": "native",
}


def mango_text(level: str, font_scale: float | None = None) -> str:
    """Content of the mangoapp file for a level. Unknown level: ValueError."""
    if level not in MANGO_LEVELS:
        raise ValueError("Unknown performance overlay level: %r" % (level,))
    text = MANGO_LEVELS[level]
    if level != "off" and font_scale and abs(font_scale - 1.0) > 0.01:
        text += "font_scale=%s\n" % (("%.2f" % font_scale).rstrip("0").rstrip("."))
    return text


def auto_font_scale(root_height: int) -> float:
    """Font matching the picture height: 1080p = 1, 4K = 2 (in half steps, 1 … 3)."""
    if not root_height:
        return 1.0
    return min(3.0, max(1.0, round(root_height / 1080.0 * 2) / 2))


def fps_choices(refresh_hz: int) -> list[int]:
    """Allowed limits: 0 (off) and every integer divisor of the refresh rate from FPS_MIN.

    Without VRR Gamescope lets only every n-th frame through; 40 at 60 Hz would stay ineffective. Until 0.3.0 there were only
    30, 40 and 60, so at 144 Hz nothing at all; since 0.3.1 e.g. 120 Hz -> 20, 24, 30, 40, 60, 120 and
    144 Hz -> 24, 36, 48, 72, 144.
    """
    hz = int(refresh_hz or 60)
    return [0] + [n for n in range(FPS_MIN, hz + 1) if hz % n == 0]


def resolution_size(choice: str, root: tuple[int, int]) -> tuple[int, int]:
    """Choice -> (width, height) for the game Xwayland; "native" = size of the output."""
    size = RESOLUTIONS.get(choice)
    return tuple(size) if size else (int(root[0]), int(root[1]))


class PerfService:
    def __init__(self, config, gs, mango_config_path: str | None = None, run_read: Callable | None = None,
                 run_write: Callable | None = None, apply_display: Callable[[], Any] | None = None,
                 environ: dict | None = None):
        """config: get/set per interfaces.Config. gs: get/set per interfaces.Gamescope.

        mango_config_path: file that mangoapp reads. None = the session's $MANGOHUD_CONFIGFILE;
        if that is missing too, the display is quietly left untouched.
        run_write(argv, timeout) -> (rc, stdout, stderr): runs gamescopectl for the limit
        (only logged in the core's test mode). Without run_write there is no limit.
        apply_display: callback of the core that applies the stored game resolution; without it
        the service writes GAMESCOPE_XWAYLAND_MODE_CONTROL itself.
        run_read: currently not needed (only so that the wiring's call fits).
        """
        env = os.environ if environ is None else environ
        self.config = config
        self.gs = gs
        self.mango_path = mango_config_path or env.get("MANGOHUD_CONFIGFILE") or None
        self.run_read = run_read
        self._run_write = run_write
        self._apply_display = apply_display
        self._lock = threading.RLock()
        self._app: dict | None = None     # {"fps", "overlay"} while an app is in front
        self._limit_applied: int | None = None    # limit last reported to Gamescope

    # --- lesen ----------------------------------------------------------------------------

    def _cfg(self, key: str):
        return self.config.get(key, DEFAULTS[key])

    def refresh_rate(self) -> int:
        """Refresh rate of the output according to Gamescope; 60 if nothing is reported."""
        try:
            v = self.gs.get(ATOM_REFRESH)
            return int(v[0]) if v and v[0] else 60
        except Exception:  # noqa: BLE001 - a missing response must not break anything
            return 60

    def fps_choices(self) -> list[int]:
        return fps_choices(self.refresh_rate())

    def overlay_available(self) -> bool:
        """True if there is a mangoapp file that can be written to."""
        return self._mango_file_ok()

    def limit_available(self) -> bool:
        """True if the limit can be reported to Gamescope (run_write plugged in)."""
        return self._run_write is not None

    def limiter_active(self) -> bool:
        """Gamescope's own feedback on whether it is currently limiting."""
        try:
            v = self.gs.get(ATOM_LIMITER_FEEDBACK)
            return bool(v and v[0])
        except Exception:  # noqa: BLE001
            return False

    def _global_overlay(self) -> str:
        level = self._cfg("perf.overlay")
        return level if level in MANGO_LEVELS else DEFAULTS["perf.overlay"]

    def _valid_limit(self, value) -> int:
        try:
            n = int(value or 0)
        except (TypeError, ValueError):
            return 0
        return n if n in self.fps_choices() else 0

    def _global_limit(self) -> int:
        return self._valid_limit(self._cfg("perf.fps_limit"))

    def _resolution(self) -> str:
        r = self._cfg("display.game_resolution")
        return r if r in RESOLUTIONS else DEFAULTS["display.game_resolution"]

    def font_scale(self) -> float:
        choice = self._cfg("perf.font_scale")
        if choice in FONT_SCALES:
            return FONT_SCALES[choice]
        try:
            return auto_font_scale(self.gs.root_size()[1])
        except Exception:  # noqa: BLE001
            return 1.0

    def get(self) -> dict:
        """{"overlay", "fpsLimit", "resolution"} plus choice lists for the UI.

        If an app is in front, overlay/fpsLimit are the currently effective values (with the per-game
        values), otherwise the stored global ones.
        """
        with self._lock:
            app = self._app
            choice = self._cfg("perf.font_scale")
            return {
                "overlay": app["overlay"] if app else self._global_overlay(),
                "fpsLimit": app["fps"] if app else self._global_limit(),
                "resolution": self._resolution(),
                "fontScale": choice if choice in FONT_SCALE_LABELS else DEFAULTS["perf.font_scale"],
                "refresh": self.refresh_rate(),
                "overlays": list(OVERLAY_LEVELS),
                "fpsLimits": self.fps_choices(),
                "resolutions": list(RESOLUTIONS),
                "overlayAvailable": self.overlay_available(),
                "limitAvailable": self.limit_available(),
                "limiterActive": self.limiter_active(),
                "appActive": app is not None,
            }

    # --- schreiben ------------------------------------------------------------------------

    def set(self, overlay: str | None = None, fpsLimit: int | None = None,
            resolution: str | None = None, fontScale: str | None = None) -> dict:
        """Stores the global values and applies them. Returns get(). ValueError on nonsense.

        If an app is in front, the new value also applies to it immediately (it overrides its
        own value until it next comes to the front).
        """
        with self._lock:
            if overlay is not None and overlay not in MANGO_LEVELS:
                raise ValueError("This performance overlay level doesn't exist.")
            if fontScale is not None and fontScale not in FONT_SCALE_LABELS:
                raise ValueError("This font size doesn't exist.")
            if resolution is not None and resolution not in RESOLUTIONS:
                raise ValueError("This resolution doesn't exist.")
            if fpsLimit is not None:
                try:
                    fpsLimit = int(fpsLimit)
                except (TypeError, ValueError):
                    raise ValueError("This frame rate limit doesn't exist.") from None
                if fpsLimit not in self.fps_choices():
                    raise ValueError("This frame rate limit doesn't work with %d Hz." % self.refresh_rate())

            if fontScale is not None:
                self.config.set("perf.font_scale", fontScale)
            if overlay is not None:
                self.config.set("perf.overlay", overlay)
                if self._app is not None:
                    self._app["overlay"] = overlay
            if overlay is not None or fontScale is not None:
                self._write_overlay(self._app["overlay"] if self._app else self._global_overlay())
            if fpsLimit is not None:
                self.config.set("perf.fps_limit", fpsLimit)
                if self._app is not None:
                    self._app["fps"] = fpsLimit
                    self._write_limit(fpsLimit)
            if resolution is not None:
                self.config.set("display.game_resolution", resolution)
                self.apply_resolution()
            return self.get()

    def apply_on_start(self) -> None:
        """At Home start: stored level into the mangoapp file (the session reset it to
        "no_display"), limit off because Home is in front."""
        with self._lock:
            self._limit_applied = None        # Gamescope's state unknown (e.g. after Steam)
            self.restore_global()

    def apply_for_app(self, entry) -> None:
        """An app is in front: its values from entry.options (fps_limit, perf_overlay), otherwise the global ones."""
        with self._lock:
            fps = self._valid_limit(_option(entry, "fps_limit")) or self._global_limit()
            overlay = _option(entry, "perf_overlay")
            if overlay not in MANGO_LEVELS:
                overlay = self._global_overlay()
            self._app = {"fps": fps, "overlay": overlay}
            self._write_overlay(overlay)
            self._write_limit(fps)

    def restore_global(self) -> None:
        """No app in front any more: global display level, limit off (it would slow Home otherwise)."""
        with self._lock:
            self._app = None
            self._write_overlay(self._global_overlay())
            self._write_limit(0)

    def refresh(self) -> None:
        """After an output size change: rewrite the display with the matching font
        ("Automatic" depends on the picture height) and match the limit to the new
        refresh rate (a value that no longer divides it falls back to 0)."""
        with self._lock:
            app = self._app
            self._write_overlay(app["overlay"] if app else self._global_overlay())
            if app is not None:
                app["fps"] = self._valid_limit(app["fps"])
                self._write_limit(app["fps"])

    def app_active(self) -> bool:
        """True while an app's values apply (between apply_for_app and restore_global)."""
        return self._app is not None

    def apply_resolution(self) -> None:
        """Apply the stored game resolution: via the core, otherwise directly to Xwayland 1."""
        if self._apply_display is not None:
            self._apply_display()
            return
        try:
            w, h = resolution_size(self._resolution(), self.gs.root_size())
            if w > 0 and h > 0:
                self.gs.set(ATOM_MODE_CONTROL, [GAME_SERVER, w, h, 0])
        except Exception:  # noqa: BLE001
            log.exception("Could not set the game resolution")

    # --- intern ---------------------------------------------------------------------------

    def _write_limit(self, fps: int) -> bool:
        fps = int(fps)
        if self._run_write is None:
            return False
        if self._limit_applied == fps:
            return True                       # nothing to do: no subprocess
        try:
            rc, _out, err = self._run_write([GAMESCOPECTL, FPS_LIMIT_COMMAND, str(fps)], timeout=5)
        except Exception:  # noqa: BLE001
            log.exception("Could not set the frame-rate limit")
            return False
        if rc != 0:
            # do not remember: try again at the next switch
            log.warning("gamescopectl %s %d: returned %s %s", FPS_LIMIT_COMMAND, fps, rc, (err or "").strip())
            return False
        self._limit_applied = fps
        return True

    def _mango_file_ok(self) -> bool:
        if not self.mango_path:
            return False
        try:
            st = os.lstat(self.mango_path)
        except OSError:
            return False
        # Only overwrite the session's file: never create it anew, never follow a symlink.
        return stat.S_ISREG(st.st_mode)

    def _write_overlay(self, level: str) -> bool:
        if not self._mango_file_ok():
            return False
        text = mango_text(level, self.font_scale())
        try:
            with open(self.mango_path, "r", encoding="utf-8", errors="replace") as f:
                if f.read() == text:
                    return True               # unchanged: do not make mangoapp reload needlessly
            # Overwrite in place, do not rename: mangoapp watches this file.
            with open(self.mango_path, "w", encoding="utf-8") as f:
                f.write(text)
            return True
        except OSError:
            log.exception("mangoapp file %s could not be written", self.mango_path)
            return False


def _option(entry, key: str):
    """Option of a library entry; copes with Entry, dict and None."""
    if entry is None:
        return None
    if hasattr(entry, "option"):
        return entry.option(key)
    opts = entry.get("options", {}) if isinstance(entry, dict) else getattr(entry, "options", {})
    return (opts or {}).get(key)
