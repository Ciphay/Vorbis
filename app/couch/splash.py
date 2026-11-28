"""The boot screen of the installer, drawn again in the live session so that the screen is never empty between Plymouth and the installer.

Plymouth (the Vorbis OS theme: the lettering, and below it a bar with a piece that travels) ends when the session starts, and Home needs seconds
to open its window and more to paint its first page. This draws the same picture (the files of the Plymouth theme: logo.png and bar-0.png ...
bar-69.png, made for 1920x1080 and scaled): in a small window of its own that cage shows first (python3 -m couch.splash), and on top of Home's
window until Home's first frame (ui/host.py). Without the theme files the picture is plain black.

The window of its own ends when Home's window is on screen: the file $XDG_RUNTIME_DIR/vorbis-home-visible exists then.
"""
from __future__ import annotations

import os
import time

THEME_DIR = "/usr/share/plymouth/themes/vorbis"
FRAMES = 70                                      # bar-0.png ... bar-69.png: 1400 ms of the travelling piece at 50 pictures per second
FRAME_MS = 20
BAR_SIZE = (480, 4)
BAR_GAP = 50                                     # between the lettering and the bar, at 1920x1080


def visible_marker() -> str:
    return os.path.join(os.environ.get("XDG_RUNTIME_DIR", "/tmp"), "vorbis-home-visible")


def frame_index(seconds: float) -> int:
    return int(seconds * 1000 / FRAME_MS) % FRAMES


def layout(width: int, height: int, logo: tuple[int, int]) -> dict:
    """Where the lettering and the bar go on a screen of width x height (the same as vorbis.script of the Plymouth theme)."""
    scale = min(width / 1920, height / 1080)
    logo_w, logo_h = logo[0] * scale, logo[1] * scale
    logo_x, logo_y = (width - logo_w) / 2, (height - logo_h) / 2
    return {"scale": scale, "logo": (logo_x, logo_y),
            "bar": (width / 2 - BAR_SIZE[0] / 2 * scale, logo_y + logo_h + BAR_GAP * scale)}


def make_area(theme_dir: str = THEME_DIR):
    """A Gtk.DrawingArea that paints the boot screen and animates the bar."""
    import cairo
    from gi.repository import GLib, Gtk

    def load(name: str):
        try:
            return cairo.ImageSurface.create_from_png(os.path.join(theme_dir, name))
        except Exception:
            return None

    logo = load("logo.png")
    bars = [load("bar-%d.png" % i) for i in range(FRAMES)] if logo is not None else []
    started = time.monotonic()
    area = Gtk.DrawingArea()
    area.set_hexpand(True)
    area.set_vexpand(True)

    def draw(_area, cr, width, height):
        cr.set_source_rgb(0, 0, 0)
        cr.paint()
        if logo is None:
            return
        spot = layout(width, height, (logo.get_width(), logo.get_height()))
        scale = spot["scale"]
        cr.save()
        cr.translate(*spot["logo"])
        cr.scale(scale, scale)
        cr.set_source_surface(logo, 0, 0)
        cr.paint()
        cr.restore()
        bar = bars[frame_index(time.monotonic() - started)]
        if bar is not None:
            cr.save()
            cr.translate(*spot["bar"])
            cr.scale(scale, scale)
            cr.set_source_surface(bar, 0, 0)
            cr.paint()
            cr.restore()

    area.set_draw_func(draw)
    if logo is not None:
        GLib.timeout_add(FRAME_MS, lambda: area.queue_draw() or True)
    return area


def main() -> int:
    """The window of its own: shown first by cage, ends when Home's window is up."""
    os.environ.setdefault("GDK_BACKEND", "wayland")
    import gi
    gi.require_version("Gtk", "4.0")
    from gi.repository import GLib, Gtk

    app = Gtk.Application(application_id="org.vorbisos.splash")

    def activate(application):
        win = Gtk.ApplicationWindow(application=application, title="vorbis-splash")
        win.set_decorated(False)
        win.set_child(make_area())
        win.fullscreen()
        win.present()

        def check() -> bool:
            if os.path.exists(visible_marker()):
                application.quit()
                return False
            return True
        GLib.timeout_add(100, check)

    app.connect("activate", activate)
    return app.run(None)


if __name__ == "__main__":
    raise SystemExit(main())
