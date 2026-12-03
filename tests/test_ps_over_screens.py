"""PS pressed over a screen that the Control Center opened (Settings and the others in the overlay's screen host): the screen closes AND the
Control Center opens. Before, PS only closed the screen: opening a screen drops the Control Center, so nothing was left under it and the
overlay simply vanished."""
import os
import re
import sys
import unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

from couch import shell  # noqa: E402


def stand_in(top):
    calls = []
    me = SimpleNamespace(_top=lambda: top, close_view=lambda v=None, *a, **k: calls.append(("close", v.name if v else None)),
                         open_control_center=lambda *a, **k: calls.append(("open_cc",)))
    return me, calls


def view(name, takes_input=True):
    return SimpleNamespace(name=name, takes_input=takes_input)


class PsOverScreensTest(unittest.TestCase):
    def test_ps_over_a_screen_opens_the_control_center(self):
        me, calls = stand_in(view("screens"))
        shell.Shell._ps_short(me)
        self.assertEqual(calls, [("open_cc",)], "the screen must give way to the Control Center, not just close")

    def test_ps_over_the_control_center_still_closes_it(self):
        me, calls = stand_in(view("cc"))
        shell.Shell._ps_short(me)
        self.assertEqual(calls, [("close", "cc")])

    def test_ps_over_a_prompt_still_closes_it(self):
        me, calls = stand_in(view("confirm"))
        shell.Shell._ps_short(me)
        self.assertEqual(calls, [("close", "confirm")])

    def test_ps_with_nothing_open_opens_the_control_center(self):
        me, calls = stand_in(None)
        shell.Shell._ps_short(me)
        self.assertEqual(calls, [("open_cc",)])

    def test_the_overlay_page_leaves_ps_over_a_screen_to_the_core(self):
        js = open(os.path.join(os.path.dirname(__file__), "..", "app", "web", "js", "overlay", "overlay.js"), encoding="utf-8").read()
        handler = js[js.index('on("ps"'):js.index("window.__overlay")]
        self.assertRegex(handler, r'name === "screens"', "the page would close the screen on its own and race the core's Control Center")


if __name__ == "__main__":
    unittest.main()
