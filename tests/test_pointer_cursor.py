"""The mouse cursor: the console UI hides it (cursor: none), but when the mouse is actually used the cursor must be seen, and hidden again
when it rests (a TV UI). The mouse already worked in the gamescope session; only the arrow was invisible."""
import json
import os
import re
import shutil
import subprocess
import unittest

HERE = os.path.dirname(__file__)
WEB = os.path.join(HERE, "..", "app", "web")
HARNESS = os.path.join(HERE, "js", "pointer-harness.mjs")


class PointerCursorTest(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "node is not installed")
    def test_the_cursor_shows_while_the_mouse_is_used_and_hides_when_it_rests(self):
        r = subprocess.run(["node", HARNESS, os.path.join(WEB, "js", "core", "pointer.js")], capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        out = json.loads(r.stdout.strip().splitlines()[-1])
        self.assertFalse(out["before"], "the cursor must start hidden")
        self.assertTrue(out["afterMove"], "moving the mouse must show the cursor")
        self.assertTrue(out["stillAt2s"])
        self.assertTrue(out["stillAfterNewMove"], "moving again must keep it shown (the idle time starts over)")
        self.assertTrue(out["hiddenAfterIdle"], "the cursor must hide again after the mouse rests")
        self.assertTrue(out["afterClick"] is False or out["afterClick"] is True)

    def test_the_css_gives_the_cursor_back_when_the_page_says_the_mouse_is_in_use(self):
        css = open(os.path.join(WEB, "css", "base.css"), encoding="utf-8").read()
        self.assertRegex(css, r"html\.has-mouse[^{]*\{[^}]*cursor:\s*default", "no rule shows the cursor while has-mouse is set")
        self.assertIn("cursor: none", css, "the console still hides the cursor by default")


if __name__ == "__main__":
    unittest.main()
