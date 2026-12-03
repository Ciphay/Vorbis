"""The overlay page must tell the core when it closes a view on its own, also when another view lies below it. Seen: Control Center opened over
Settings, closed with B: the page did not report (it only reported when its stack became empty), so the core kept the Control Center open,
ignored the later close of Settings (its top was not that view), and the overlay mode stayed ACTIVE: the Home blurred for good."""
import json
import os
import shutil
import subprocess
import unittest

HERE = os.path.dirname(__file__)
PAGE = os.path.join(HERE, "..", "app", "web", "js", "overlay", "overlay.js")
HARNESS = os.path.join(HERE, "js", "overlay-harness.mjs")


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class OverlayCloseReportTest(unittest.TestCase):
    def test_closing_a_view_with_another_below_is_reported_to_the_core(self):
        r = subprocess.run(["node", HARNESS, PAGE], capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        out = json.loads(r.stdout.strip().splitlines()[-1])
        self.assertIn({"view": "cc", "serial": 3}, out["afterCcClosed"], "closing the Control Center over Settings was not reported to the core")
        self.assertEqual(out["topAfterCcClosed"], "screens", "Settings must be what is left on the page")
        self.assertIn({"view": "screens", "serial": 2}, out["afterScreensClosed"])


if __name__ == "__main__":
    unittest.main()
