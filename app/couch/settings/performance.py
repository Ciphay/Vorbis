"""Settings › Performance: performance overlay (mangoapp) and frame-rate limit.

The work is done by couch.perf.PerfService. The core plugs its service in as deps.extra["perf"]
so that settings, Control Center (RPC perf.get/perf.set) and the per-game values see the same
state; without it the area creates its own.
"""
from __future__ import annotations

from .. import perf as perf_mod
from .rows import AREA_ORDER, Page, SettingsError, info, option, select

AREA_ID = "performance"

DEFAULTS = {k: v for k, v in perf_mod.DEFAULTS.items() if k.startswith("perf.")}

_OVERLAY_NOTES = {"bar": "Frame rate, CPU, GPU and memory in one line",
                  "detailed": "Panel with usage, temperatures and history"}


class PerformanceArea:
    id = AREA_ID
    label = "Performance"
    icon = "speed"
    order = AREA_ORDER.get(AREA_ID, 60)

    def __init__(self, deps):
        self.deps = deps
        extra = getattr(deps, "extra", None) or {}
        self.perf = extra.get("perf") or perf_mod.PerfService(
            deps.config, deps.gs, run_read=getattr(deps, "run_read", None),
            run_write=getattr(deps, "run_write", None), apply_display=extra.get("apply_display"))

    def pages(self) -> list[str]:
        return [AREA_ID]

    def page(self, page_id: str) -> Page:
        """Does not block (settings and two X properties)."""
        if page_id != AREA_ID:
            raise KeyError(page_id)
        st = self.perf.get()
        available = st["overlayAvailable"]
        auto = perf_mod.auto_font_scale(self._root_height())
        auto_name = next((perf_mod.FONT_SCALE_LABELS[k] for k, v in perf_mod.FONT_SCALES.items()
                          if abs(v - auto) < 0.01), "")
        rows = [
            select("performance.overlay", "Performance overlay", st["overlay"],
                   [option(k, perf_mod.OVERLAY_LABELS[k], _OVERLAY_NOTES.get(k, ""))
                    for k in perf_mod.OVERLAY_LEVELS],
                   enabled=available, note="" if available else "Not available",
                   hint="Shows stats on top of games and Home.", default=DEFAULTS["perf.overlay"]),
            select("performance.font_scale", "Overlay text size", st["fontScale"],
                   [option(k, label, auto_name if k == "auto" else "")
                    for k, label in perf_mod.FONT_SCALE_LABELS.items()],
                   enabled=available, note="" if available else "Not available",
                   hint="“Automatic” follows the screen resolution.",
                   default=DEFAULTS["perf.font_scale"]),
            select("performance.fps_limit", "Frame rate limit", st["fpsLimit"],
                   [option(n, "%d frames per second" % n if n else "Off") for n in st["fpsLimits"]],
                   enabled=st["limitAvailable"], note="" if st["limitAvailable"] else "Not available",
                   default=DEFAULTS["perf.fps_limit"],
                   hint="Applies to games; Home always runs at the full frame rate. Only values that evenly divide"
                        " the screen's refresh rate are possible."),
            info("performance.refresh", "Display", "%d Hz" % st["refresh"]),
        ]
        return Page(AREA_ID, self.label, rows)

    def set(self, row_id: str, value):
        try:
            if row_id == "performance.overlay":
                self.perf.set(overlay=value)
            elif row_id == "performance.font_scale":
                self.perf.set(fontScale=value)
            elif row_id == "performance.fps_limit":
                self.perf.set(fpsLimit=value)
            else:
                raise SettingsError("This setting can't be changed.")
        except ValueError as e:
            raise SettingsError(str(e)) from None
        return None

    def action(self, row_id: str, value=None):
        raise SettingsError("This action doesn't exist.")

    def _root_height(self) -> int:
        try:
            return int(self.deps.gs.root_size()[1])
        except Exception:  # noqa: BLE001
            return 0


def make_area(deps) -> PerformanceArea:
    return PerformanceArea(deps)
