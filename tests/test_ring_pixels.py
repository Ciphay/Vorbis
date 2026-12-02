"""The focus ring is a band of whole pixels. rem is fractional on most screens, and WebKit snaps the ring's box and the inner edge of its mask
separately: a fractional band came out 3 px at the top and 2 px at the bottom (measured with WebKitGTK 2026-12-01: the contour looked cut off
below). The ring's inset and padding are rounded to whole pixels, so both sides get the same band."""
import os
import re
import unittest

CSS = os.path.join(os.path.dirname(__file__), "..", "app", "web", "css")


def rule(text, selector_start):
    i = text.index(selector_start)
    return text[i:text.index("}", i)]


class RingPixelsTest(unittest.TestCase):
    def test_the_main_ring_rounds_its_band_to_whole_pixels(self):
        base = open(os.path.join(CSS, "base.css"), encoding="utf-8").read()
        r = rule(base, ".is-focus::after, .is-held::after {")
        self.assertRegex(r, r"padding:\s*round\(var\(--ring-w\),\s*1px\)")
        self.assertRegex(r, r"inset:\s*calc\(-1 \* round\(var\(--ring-o, var\(--ring-out\)\),\s*1px\)\)")

    def test_no_ring_rule_uses_the_fractional_band_any_more(self):
        for name in ("base.css", "overlay.css"):
            text = open(os.path.join(CSS, name), encoding="utf-8").read()
            for m in re.finditer(r"padding:\s*var\(--ring-w\)", text):
                self.fail("%s still has a ring band of fractional pixels at offset %d" % (name, m.start()))


if __name__ == "__main__":
    unittest.main()
