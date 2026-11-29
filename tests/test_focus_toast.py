"""Control Center opened while a notification is on screen: Gamescope picks, among STEAM_OVERLAY windows that cover the root, the one with
the highest opacity and, on a tie, the one that comes later in its list (the toast window). It only looks again when a tag or input
property changes, not when an opacity does. So the toast must be hidden BEFORE the overlay is shown, and the overlay tag written again
after, or the overlay stays undrawn (only its blur shows) until something else makes Gamescope look again."""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

from couch.gs.focus import FocusManager  # noqa: E402
from couch.ui.fakes import FakeGamescope  # noqa: E402

OVERLAY, TOAST = 11, 12
OPAQUE = 0xFFFFFFFF


class Recording(FakeGamescope):
    def __init__(self):
        super().__init__()
        self.log = []

    def set(self, name, values, window=None):
        self.log.append((name, tuple(values), window))
        super().set(name, values, window)


class Config:
    def get(self, key, default=None):
        return default

    def on_change(self, prefix, fn):
        pass


def make():
    gs = Recording()
    focus = FocusManager(gs, Config())
    focus.tag_window("overlay", OVERLAY)
    focus.tag_window("toast", TOAST)
    gs.log.clear()
    return gs, focus


def index(log, name, window, values=None, after=-1):
    for i, (n, v, w) in enumerate(log):
        if i > after and n == name and w == window and (values is None or v == values):
            return i
    return None


class FocusToastTest(unittest.TestCase):
    def test_opening_the_overlay_keeps_the_toast_on_screen_a_hair_less_opaque_and_tags_the_overlay_again(self):
        gs, focus = make()
        focus.toast_visible(True)
        self.assertEqual(gs.props[("_NET_WM_WINDOW_OPACITY", TOAST)], [OPAQUE])
        gs.log.clear()
        focus.overlay("active")
        lower = index(gs.log, "_NET_WM_WINDOW_OPACITY", TOAST, (OPAQUE - 1,))
        show = index(gs.log, "_NET_WM_WINDOW_OPACITY", OVERLAY, (OPAQUE,))
        self.assertIsNotNone(lower, "the toast was not made less opaque than the overlay")
        self.assertLess(lower, show, "the overlay became opaque while the toast still tied with it")
        self.assertIsNone(index(gs.log, "_NET_WM_WINDOW_OPACITY", TOAST, (0,)), "the notification was hidden")
        self.assertIsNotNone(index(gs.log, "STEAM_OVERLAY", OVERLAY, (1,), after=show), "the overlay tag was not written again")

    def test_closing_the_overlay_gives_the_toast_its_full_opacity_back(self):
        gs, focus = make()
        focus.toast_visible(True)
        focus.overlay("active")
        gs.log.clear()
        focus.overlay("hidden")
        self.assertEqual(gs.props[("_NET_WM_WINDOW_OPACITY", TOAST)], [OPAQUE])
        self.assertEqual(gs.props[("_NET_WM_WINDOW_OPACITY", OVERLAY)], [0])

    def test_a_toast_that_starts_while_the_overlay_is_up_is_also_below_it(self):
        gs, focus = make()
        focus.overlay("active")
        gs.log.clear()
        focus.toast_visible(True)
        self.assertEqual(gs.props[("_NET_WM_WINDOW_OPACITY", TOAST)], [OPAQUE - 1])
        self.assertIsNotNone(index(gs.log, "STEAM_OVERLAY", TOAST, (1,)))

    def test_no_retag_when_no_toast_was_on_screen(self):
        gs, focus = make()
        focus.overlay("active")
        self.assertIsNone(index(gs.log, "STEAM_OVERLAY", OVERLAY), "needless tag write")
        self.assertIsNone(index(gs.log, "_NET_WM_WINDOW_OPACITY", TOAST))

    def test_the_toast_alone_is_fully_opaque(self):
        gs, focus = make()
        focus.toast_visible(True)
        self.assertEqual(gs.props[("_NET_WM_WINDOW_OPACITY", TOAST)], [OPAQUE])
        self.assertIsNotNone(index(gs.log, "STEAM_OVERLAY", TOAST, (1,)))


if __name__ == "__main__":
    unittest.main()
