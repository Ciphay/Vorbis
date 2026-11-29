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
    def test_opening_the_overlay_hides_a_visible_toast_first_and_tags_the_overlay_again(self):
        gs, focus = make()
        focus.toast_visible(True)
        gs.log.clear()
        focus.overlay("active")
        hide = index(gs.log, "_NET_WM_WINDOW_OPACITY", TOAST, (0,))
        show = index(gs.log, "_NET_WM_WINDOW_OPACITY", OVERLAY)
        retag = index(gs.log, "STEAM_OVERLAY", OVERLAY, (1,), after=hide if hide is not None else -1)
        self.assertIsNotNone(hide, "the toast was not hidden")
        self.assertLess(hide, show, "the overlay was shown before the toast was hidden")
        self.assertIsNotNone(retag, "the overlay tag was not written again after the toast was hidden")

    def test_no_retag_when_no_toast_was_on_screen(self):
        gs, focus = make()
        focus.overlay("active")
        self.assertIsNone(index(gs.log, "STEAM_OVERLAY", OVERLAY), "needless tag write")
        self.assertIsNone(index(gs.log, "_NET_WM_WINDOW_OPACITY", TOAST))

    def test_the_toast_still_shows_with_the_overlay_hidden(self):
        gs, focus = make()
        focus.toast_visible(True)
        self.assertIsNotNone(index(gs.log, "_NET_WM_WINDOW_OPACITY", TOAST, (255,)) or index(gs.log, "_NET_WM_WINDOW_OPACITY", TOAST))
        self.assertIsNotNone(index(gs.log, "STEAM_OVERLAY", TOAST, (1,)))


if __name__ == "__main__":
    unittest.main()
