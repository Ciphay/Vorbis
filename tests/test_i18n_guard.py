"""The bridge filter must not choke on big payloads such as the QR code svg (it froze Home for 18 s, 2026-11-21)."""
import os
import shutil
import subprocess
import sys
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

from couch import i18n  # noqa: E402


def svg():
    if shutil.which("qrencode"):
        return subprocess.run(["qrencode", "-t", "SVG", "-m", "1", "-o", "-", "https://s.team/q/1234567890123456789"],
                              capture_output=True, text=True).stdout
    return "<svg>" + "M10 20 h3 v4 h-3 z " * 1500 + "</svg>"


class GuardTests(unittest.TestCase):
    def test_big_text_is_not_template_matched(self):
        for lang in ("en", "de"):
            t0 = time.monotonic()
            out = i18n.translate_tree({"ok": True, "svg": svg()}, i18n.catalog(lang))
            self.assertLess(time.monotonic() - t0, 1.0, lang)
            self.assertEqual(out["svg"], svg())

    def test_long_text_without_svg_key_also_skips_regex(self):
        text = svg()
        t0 = time.monotonic()
        i18n.catalog("en").translate(text)
        self.assertLess(time.monotonic() - t0, 1.0)


if __name__ == "__main__":
    unittest.main()
