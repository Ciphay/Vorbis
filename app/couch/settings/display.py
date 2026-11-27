"""Settings › Display and video.

The TV's output mode is fixed in version 1 (E20): it is only displayed. Switching happens
at runtime via properties on the Gamescope root (01 section 2.7, the names are also in the
installed gamescope): HDR, brightness of SDR content, VRR, scaling filter. ITM stays
always off. There is no row for sharpness: Gamescope reports nothing back for it.

State of the evidence (tests/features/settings-display/e2e_headless.py): scaling filter and
game resolution demonstrably work in the invisible Gamescope. HDR, SDR brightness and VRR are only
accepted by Gamescope there; whether they work is shown only by the TV.

HDR and VRR run over the HDMI-over-LAN link, which nobody has seen them on yet. Both
therefore switch on with a trial period: the module applies, sets a clock itself and reverts the
change if no confirmation comes. This does not depend on the UI: if the picture is
black, nobody sees a prompt.

For the wiring code, in addition to the contract in rows.py:
    area = make_area(deps)
    area.apply_on_start()     # at Home start and after a change of the output
    area.hdr_state()          # {"supported", "enabled", "active"} for sys.state
    area.refresh()            # re-read TV data (blocks a few milliseconds)
deps.extra: "apply_display" (callback: apply the saved game resolution), "perf" (PerfService),
"connector" (the TV's connector; if missing, drm_modes.tv_connector(), E104; "" = no TV
detected), "drm_summary" (callback instead of drm_modes.summary, for tests).

E142: at the end of the page the row "Control TV" (subpage display.tvctl, only with the tv part); all pages and
rows below it are in settings/tvctl.py, this area only passes them on.
"""
from __future__ import annotations

import logging
import math
import struct
import threading
import time

from .. import perf as perf_mod
from . import drm_modes, tvctl
from .rows import (AREA_ORDER, TRIAL_KEEP, TRIAL_REVERT, Page, SettingsError, action, info, option,
                   select, slider, toggle)

log = logging.getLogger("couch.settings.display")

AREA_ID = "display"

ATOM_HDR_ENABLED = "GAMESCOPE_DISPLAY_HDR_ENABLED"
ATOM_HDR_SUPPORTED = "GAMESCOPE_DISPLAY_SUPPORTS_HDR"
ATOM_SDR_BRIGHTNESS = "GAMESCOPE_SDR_ON_HDR_CONTENT_BRIGHTNESS"   # float-Bits in einem CARDINAL
ATOM_ITM = "GAMESCOPE_HDR_ITM_ENABLE"
ATOM_VRR_ENABLED = "GAMESCOPE_VRR_ENABLED"
ATOM_VRR_CAPABLE = "GAMESCOPE_VRR_CAPABLE"
ATOM_REFRESH = "GAMESCOPE_DISPLAY_REFRESH_RATE_FEEDBACK"
ATOM_SCALING_FILTER = "GAMESCOPE_NEW_SCALING_FILTER"
# Force composition (0.3.2, feedback on Reddit: Sunshine otherwise streams only black, with sound and controls;
# in Steam Big Picture "Force composition" in the developer settings helped). Steam writes the same
# root property; Gamescope then draws every frame itself instead of outputting layers directly (no scanout).
ATOM_COMPOSITE_FORCE = "GAMESCOPE_COMPOSITE_FORCE"

# Choice -> value of the property (0 linear, 2 FSR). Seen in the invisible Gamescope: with 2
# GAMESCOPE_FSR_FEEDBACK reports 1 as soon as a game is rendered smaller than the output.
# The default is Gamescope's own (linear): unasked, the Home changes nothing about the games' picture.
SCALING_FILTERS = {"linear": 0, "fsr": 2}
SCALING_LABELS = {"linear": "Soft (linear)", "fsr": "Sharp (FSR 1)"}

TRIAL_SECONDS = 15
OFF_RETRIES = 5              # attempts to switch off after a trial period
OFF_RETRY_SECONDS = 2.0
SDR_MIN, SDR_MAX, SDR_STEP = 100, 400, 10
DRM_CACHE_SECONDS = 30.0

DEFAULTS = {
    "display.hdr": False,
    "display.hdr_confirmed": False,      # HDR was confirmed once on screen on this machine
    "display.sdr_brightness": 200,       # nits; Gamescope's own default is 203
    "display.vrr": False,
    "display.game_resolution": perf_mod.DEFAULTS["display.game_resolution"],
    "display.scaling_filter": "linear",
    "display.overlay_blur": True,
    "display.force_composition": False,
    "display.area_scale": 100,
}
AREA_MIN, AREA_MAX = 90, 100        # display area in percent of the screen area (Home and overlay)


def area_percent(raw) -> int:
    """Gespeicherten Anzeigebereich lesen: ganze Prozent in AREA_MIN..AREA_MAX, Unsinn = 100."""
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not math.isfinite(raw):
        return AREA_MAX
    return int(min(AREA_MAX, max(AREA_MIN, round(raw))))

# Rows with a trial period: property, key and texts
_TRIALS = {
    "display.hdr": {
        "atom": ATOM_HDR_ENABLED, "key": "display.hdr", "confirmed": "display.hdr_confirmed",
        "name": "HDR",
    },
    "display.vrr": {
        "atom": ATOM_VRR_ENABLED, "key": "display.vrr", "confirmed": None,
        "name": "VRR",
    },
}


def f2u(value: float) -> int:
    """Gamescope reads some values as float bits in a CARDINAL (400.0 -> 1137180672)."""
    return struct.unpack("<I", struct.pack("<f", float(value)))[0]


def _later(scheduler, seconds: float, fn):
    # The contract in rows.py names the method later(); older descriptions call_later().
    call = getattr(scheduler, "later", None) or getattr(scheduler, "call_later")
    return call(seconds, fn)


class DisplayArea:
    id = AREA_ID
    label = "Screen and video"
    icon = "screen"
    order = AREA_ORDER.get(AREA_ID, 20)

    def __init__(self, deps):
        self.deps = deps
        self.config = deps.config
        self.gs = deps.gs
        extra = getattr(deps, "extra", None) or {}
        # E104: no fixed connector any more; "" means "No TV detected" (then nothing is read)
        self._connector = str(extra["connector"] or "") if "connector" in extra else drm_modes.tv_connector()
        self._read_drm = extra.get("drm_summary") or (lambda: drm_modes.summary(self._connector))
        self._perf = extra.get("perf") or perf_mod.PerfService(
            deps.config, deps.gs, apply_display=extra.get("apply_display"))
        self._lock = threading.RLock()
        self._pending: dict[str, object] = {}     # row -> handle of the running trial period
        self._drm: dict | None = None
        self._drm_at = 0.0
        self._tv = tvctl.TvRows(deps)             # E142: Fernseher steuern

    # --- Vertrag --------------------------------------------------------------------------

    def pages(self) -> list[str]:
        return [AREA_ID] + (list(tvctl.PAGES) if self._tv.part() is not None else [])

    def page(self, page_id: str) -> Page:
        """Blocks for a few milliseconds on the first call (TV data), afterwards served from the cache."""
        if tvctl.owns(page_id):
            return self._tv.page(page_id)
        if page_id != AREA_ID:
            raise KeyError(page_id)
        s = self._summary()
        rows = self._info_rows(s)
        rows += self._hdr_rows(s)
        rows.append(self._vrr_row(s))
        rows.append(select(
            "display.game_resolution", "Game resolution", self._game_resolution(),
            [option(k, perf_mod.RESOLUTION_LABELS[k], "%d × %d" % v if v else "")
             for k, v in perf_mod.RESOLUTIONS.items()],
            hint="Lower resolutions are upscaled to the screen; this gives you more frames per second.", default=DEFAULTS["display.game_resolution"]))
        rows.append(select(
            "display.scaling_filter", "Scaling of lower resolutions", self._scaling_filter(),
            [option(k, SCALING_LABELS[k]) for k in SCALING_FILTERS],
            hint="Applies when a game renders at a lower resolution than the screen.",
            default=DEFAULTS["display.scaling_filter"]))
        rows.append(toggle(
            "display.overlay_blur", "Blur behind the Control Center",
            self._cfg("display.overlay_blur"),
            hint="Blurs the game while the Control Center is open on top.",
            default=DEFAULTS["display.overlay_blur"]))
        rows.append(toggle(
            "display.force_composition", "Force composition",
            bool(self._cfg("display.force_composition")),
            hint="For streaming with Sunshine and similar programs: if only a black picture arrives there, this "
                 "usually helps. Costs a little performance.",
            default=DEFAULTS["display.force_composition"]))
        # The display area affects only the console's UI (the page draws itself that much
        # smaller, settings.set {id: display.area, value: percent}); games see nothing of it
        percent = area_percent(self._cfg("display.area_scale"))
        rows.append(action(
            "display.area", "Display area", value=percent, min=AREA_MIN, max=AREA_MAX, step=1, unit="%",
            default=DEFAULTS["display.area_scale"], note="" if percent == AREA_MAX else "%d %%" % percent,
            hint="Shows four markers in the corners. If you can't see all of them completely, turn off overscan on"
                 " the TV (picture size “Original” or “Just Scan”) or shrink the console interface here."))
        tv_row = self._tv.link_row()             # E142: always at the end (counted photos stay valid)
        if tv_row is not None:
            rows.append(tv_row)
        return Page(AREA_ID, self.label, rows)

    def set(self, row_id: str, value):
        if tvctl.owns(row_id):
            return self._tv.set(row_id, value)
        if row_id in _TRIALS:
            return self._set_trial_row(row_id, bool(value))
        if row_id == "display.sdr_brightness":
            try:
                nits = int(round(float(value)))
            except (TypeError, ValueError):
                raise SettingsError("This value isn't a valid brightness.") from None
            nits = min(SDR_MAX, max(SDR_MIN, nits))
            self._gs_set(ATOM_SDR_BRIGHTNESS, [f2u(nits)])
            self.config.set("display.sdr_brightness", nits)
            return None
        if row_id == "display.game_resolution":
            if value not in perf_mod.RESOLUTIONS:
                raise SettingsError("This resolution doesn't exist.")
            self._perf.set(resolution=value)
            return None
        if row_id == "display.scaling_filter":
            if value not in SCALING_FILTERS:
                raise SettingsError("This filter doesn't exist.")
            self._gs_set(ATOM_SCALING_FILTER, [SCALING_FILTERS[value]])
            self.config.set("display.scaling_filter", value)
            return None
        if row_id == "display.overlay_blur":
            self.config.set("display.overlay_blur", bool(value))
            return None
        if row_id == "display.force_composition":
            self._gs_set(ATOM_COMPOSITE_FORCE, [1 if value else 0])
            self.config.set("display.force_composition", bool(value))
            return None
        if row_id == "display.area":
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                raise SettingsError("This value isn't a valid display area.")
            self.config.set("display.area_scale", area_percent(value))
            return {"refresh": True}
        raise SettingsError("This setting can't be changed.")

    def action(self, row_id: str, value=None):
        if tvctl.owns(row_id):
            return self._tv.action(row_id, value)
        if row_id == "display.area":
            return {"ui": "display-area"}
        # Reply to a trial period: action(row, TRIAL_KEEP|TRIAL_REVERT) or row.confirm/.revert
        base, _, verb = row_id.rpartition(".")
        if row_id in _TRIALS and value in (TRIAL_KEEP, TRIAL_REVERT):
            base, verb = row_id, "confirm" if value == TRIAL_KEEP else "revert"
        if base in _TRIALS and verb == "confirm":
            return self._trial_keep(base)
        if base in _TRIALS and verb == "revert":
            self._trial_revert(base, "user")
            return {"refresh": True}
        raise SettingsError("This action doesn't exist.")

    # --- additionally for the wiring code ------------------------------------------------------

    def apply_on_start(self) -> None:
        """Write the saved state to Gamescope (Home start, after a change of the output).

        Also writes the switching off explicitly: this way a trial period that survived a crash of
        the Home ends at the latest at the next start. HDR only if it was ever confirmed (E12).
        """
        with self._lock:
            self._gs_set(ATOM_ITM, [0], quiet=True)
            self._gs_set(ATOM_SDR_BRIGHTNESS, [f2u(self._sdr_nits())], quiet=True)
            self._gs_set(ATOM_SCALING_FILTER, [SCALING_FILTERS[self._scaling_filter()]], quiet=True)
            self._gs_set(ATOM_COMPOSITE_FORCE, [1 if self._cfg("display.force_composition") else 0], quiet=True)
            if "display.hdr" not in self._pending:
                on = bool(self._cfg("display.hdr")) and bool(self._cfg("display.hdr_confirmed"))
                self._gs_set(ATOM_HDR_ENABLED, [1 if on else 0], quiet=True)
            if "display.vrr" not in self._pending:
                self._gs_set(ATOM_VRR_ENABLED, [1 if self._cfg("display.vrr") else 0], quiet=True)

    def hdr_state(self) -> dict:
        """{"supported", "enabled", "active"} for sys.state."""
        return {"supported": self._hdr_supported(self._summary()),
                "enabled": bool(self._cfg("display.hdr")) or "display.hdr" in self._pending,
                "active": self._hdr_active()}

    def refresh(self) -> None:
        """Fernseher-Daten neu lesen. Blockierend (einige Millisekunden)."""
        self._summary(force=True)
        self._changed()

    def trial_pending(self, row_id: str) -> bool:
        return row_id in self._pending

    def cancel_trials(self) -> list[str]:
        """For the wiring code, at the end of the Home: revert every running trial period immediately
        (nobody can confirm any more). Returns the affected rows; never raises."""
        rows = list(self._pending)
        for row_id in rows:
            self._trial_revert(row_id, "shutdown")
        return rows

    # --- Zeilen ---------------------------------------------------------------------------

    def _info_rows(self, s: dict) -> list:
        if not self._connector:
            return [info("display.tv", "TV", "No TV detected")]
        if not s.get("present") or not s.get("connected"):
            return [info("display.tv", "TV", "Not connected", note=self._connector)]
        texts = s.get("texts", {})
        rows = [info("display.tv", "TV", texts.get("name") or "Unknown", note=self._connector),
                info("display.output", "Output", self._mode_text(s),
                     hint="Output resolution and refresh rate are fixed in this version.")]
        if texts.get("modes"):
            rows.append(info("display.modes", "TV supports", texts["modes"]))
        caps = []
        if s.get("hdr"):
            caps.append(texts.get("hdr") or "HDR")
        if s.get("vrr"):
            caps.append("VRR" + (" " + texts["vrr"] if s.get("vrr_range") else ""))
        if caps:
            rows.append(info("display.caps", "HDR and VRR", " · ".join(caps)))
        return rows

    def _hdr_rows(self, s: dict) -> list:
        supported = self._hdr_supported(s)
        pending = "display.hdr" in self._pending
        on = bool(self._cfg("display.hdr")) or pending
        rows = [toggle(
            "display.hdr", "HDR", on and supported, enabled=supported,
            note="" if supported else "Not supported",
            hint="When you turn it on, the console asks whether the picture looks right. Without an answer, it "
                 "switches back after %d seconds." % TRIAL_SECONDS,
            trial=self._trial_info("display.hdr"), default=DEFAULTS["display.hdr"])]
        rows.append(info("display.hdr_active", "HDR output active", "Yes" if self._hdr_active() else "No"))
        rows.append(slider(
            "display.sdr_brightness", "SDR content brightness", self._sdr_nits(),
            min=SDR_MIN, max=SDR_MAX, step=SDR_STEP, unit=" Nits",
            enabled=on and supported, note="" if on and supported else "HDR only",
            hint="How bright menus and non-HDR games appear on the HDR output.",
            default=DEFAULTS["display.sdr_brightness"]))
        return rows

    def _vrr_row(self, s: dict):
        capable = self._vrr_capable(s)
        on = bool(self._cfg("display.vrr")) or "display.vrr" in self._pending
        return toggle(
            "display.vrr", "Variable refresh rate (VRR)", on and capable, enabled=capable,
            note="" if capable else "Not supported",
            hint="Untested over the HDMI link. When you turn it on, the console asks whether the picture looks right.",
            trial=self._trial_info("display.vrr"), default=DEFAULTS["display.vrr"])

    def _trial_info(self, row_id: str) -> dict:
        name = _TRIALS[row_id]["name"]
        return {"row": row_id, "seconds": TRIAL_SECONDS, "text": "Keep this picture?",
                "detail": "Without confirmation, %s turns off again after %d seconds."
                          % (name, TRIAL_SECONDS)}

    # --- Probezeit ------------------------------------------------------------------------

    def _set_trial_row(self, row_id: str, on: bool):
        spec = _TRIALS[row_id]
        with self._lock:
            if not on:
                self._cancel_timer(row_id)
                self._gs_set(spec["atom"], [0])
                self.config.set(spec["key"], False)
                return {"refresh": True}
            s = self._summary()
            supported = self._hdr_supported(s) if row_id == "display.hdr" else self._vrr_capable(s)
            if not supported:
                raise SettingsError("This screen doesn't support %s." % spec["name"])
            if self._cfg(spec["key"]):
                # already confirmed and switched on: just write once more
                self._gs_set(spec["atom"], [1])
                return None
            self._cancel_timer(row_id)
            # First set the clock, then switch: the way back is in place before the picture can be gone.
            self._pending[row_id] = _later(self.deps.scheduler, TRIAL_SECONDS,
                                           lambda: self._trial_revert(row_id, "timeout"))
            try:
                if row_id == "display.hdr":
                    self._gs_set(ATOM_ITM, [0])
                    self._gs_set(ATOM_SDR_BRIGHTNESS, [f2u(self._sdr_nits())])
                self._gs_set(spec["atom"], [1])
            except SettingsError:
                self._trial_revert(row_id, "error")
                raise
            return {"trial": self._trial_info(row_id), "refresh": True}

    def _trial_keep(self, row_id: str):
        spec = _TRIALS[row_id]
        with self._lock:
            if row_id not in self._pending:
                if self._cfg(spec["key"]):
                    return {"refresh": True}          # double confirmation
                return {"message": "Time's up. %s is off again." % spec["name"],
                        "refresh": True}
            self._cancel_timer(row_id)
            self.config.set(spec["key"], True)
            if spec["confirmed"]:
                self.config.set(spec["confirmed"], True)
            return {"refresh": True}

    def _trial_revert(self, row_id: str, why: str) -> None:
        """End the trial period and switch back. Also runs from the timer; never raises."""
        spec = _TRIALS[row_id]
        with self._lock:
            if row_id not in self._pending:
                return                                # already confirmed or already reverted
            self._cancel_timer(row_id)
            # After a failed switch-on there is nothing to catch up, otherwise there is. At
            # the end of the Home there is no second attempt (the next start writes "off").
            self._switch_off(row_id, tries=1 if why in ("error", "shutdown") else OFF_RETRIES)
        if why == "timeout":
            log.warning("%s not confirmed, switched off again", spec["name"])
            try:
                self.deps.notify("%s switched off again" % spec["name"],
                                 "The change wasn't confirmed.")
            except Exception:  # noqa: BLE001 - a notification must not disturb the way back
                log.exception("Notification about switching back failed")
        if why not in ("user", "shutdown"):
            self._changed()

    def _switch_off(self, row_id: str, tries: int) -> None:
        """Switch off after a trial period. If the write fails, once more shortly afterwards:
        this very step must not get stuck on a single X error."""
        if self._gs_set(_TRIALS[row_id]["atom"], [0], quiet=True) or tries <= 1:
            return
        try:
            _later(self.deps.scheduler, OFF_RETRY_SECONDS, lambda: self._retry_off(row_id, tries - 1))
        except Exception:  # noqa: BLE001
            log.exception("Timer for the second attempt could not be set")

    def _retry_off(self, row_id: str, tries: int) -> None:
        with self._lock:
            if row_id in self._pending or self._cfg(_TRIALS[row_id]["key"]):
                return                                # inzwischen neu eingeschaltet
            self._switch_off(row_id, tries)

    def _cancel_timer(self, row_id: str) -> None:
        handle = self._pending.pop(row_id, None)
        if handle is not None:
            try:
                self.deps.scheduler.cancel(handle)
            except Exception:  # noqa: BLE001
                log.exception("Timer could not be cancelled")

    # --- State --------------------------------------------------------------------------

    def _cfg(self, key: str):
        return self.config.get(key, DEFAULTS[key])

    def _sdr_nits(self) -> int:
        try:
            return min(SDR_MAX, max(SDR_MIN, int(self._cfg("display.sdr_brightness"))))
        except (TypeError, ValueError):
            return DEFAULTS["display.sdr_brightness"]

    def _game_resolution(self) -> str:
        v = self._cfg("display.game_resolution")
        return v if v in perf_mod.RESOLUTIONS else DEFAULTS["display.game_resolution"]

    def _scaling_filter(self) -> str:
        v = self._cfg("display.scaling_filter")
        return v if v in SCALING_FILTERS else DEFAULTS["display.scaling_filter"]

    def _summary(self, force: bool = False) -> dict:
        with self._lock:
            now = time.monotonic()
            if force or self._drm is None or now - self._drm_at > DRM_CACHE_SECONDS:
                try:
                    self._drm = self._read_drm() or {}
                except Exception:  # noqa: BLE001 - without TV data the page stays usable
                    log.exception("Display data not readable")
                    self._drm = {}
                self._drm_at = now
            return self._drm

    def _gs_get(self, name: str):
        try:
            return self.gs.get(name)
        except Exception:  # noqa: BLE001
            log.exception("Property %s not readable", name)
            return None

    def _gs_set(self, name: str, values: list, quiet: bool = False) -> bool:
        try:
            self.gs.set(name, values)
            return True
        except Exception:  # noqa: BLE001
            log.exception("Property %s could not be set", name)
            if quiet:
                return False
            raise SettingsError("Gamescope didn't accept the change.") from None

    def _hdr_supported(self, s: dict) -> bool:
        # Gamescope's own judgment applies; without a session (dummy, test) that of the card and the EDID.
        v = self._gs_get(ATOM_HDR_SUPPORTED)
        if v:
            return bool(v[0])
        return bool(s.get("hdr"))

    def _vrr_capable(self, s: dict) -> bool:
        v = self._gs_get(ATOM_VRR_CAPABLE)
        if v:
            return bool(v[0])
        return bool(s.get("vrr"))

    def _hdr_active(self) -> bool:
        try:
            return bool(self.gs.hdr_output_active())
        except Exception:  # noqa: BLE001
            return False

    def _mode_text(self, s: dict) -> str:
        if s.get("current"):
            return drm_modes.mode_text(s["current"])
        try:
            w, h = self.gs.root_size()
        except Exception:  # noqa: BLE001
            w = h = 0
        hz = self._gs_get(ATOM_REFRESH)
        if w and h and hz and hz[0]:
            return "%d × %d, %d Hz" % (w, h, hz[0])
        return drm_modes.mode_text(s.get("preferred")) or (s.get("texts") or {}).get("mode", "")

    def _changed(self) -> None:
        try:
            self.deps.changed(AREA_ID)
        except Exception:  # noqa: BLE001
            log.exception("Change notification failed")


def make_area(deps) -> DisplayArea:
    return DisplayArea(deps)
