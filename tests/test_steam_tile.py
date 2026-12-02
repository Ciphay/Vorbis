"""Until Steam is signed in, the games row starts with a block that has the Steam logo (white SVG) and opens the sign-in."""
import json
import os
import re
import shutil
import subprocess
import unittest

HERE = os.path.dirname(__file__)
WEB = os.path.join(HERE, "..", "app", "web")
HARNESS = os.path.join(HERE, "js", "steam-tile-harness.mjs")


def read(*parts):
    with open(os.path.join(WEB, *parts), encoding="utf-8") as f:
        return f.read()


class SteamTileTest(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "node is not installed")
    def test_the_tile_comes_first_only_while_steam_is_signed_out(self):
        r = subprocess.run(["node", HARNESS, os.path.join(WEB, "js", "components", "steam-tile.js")], capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        out = json.loads(r.stdout.strip().splitlines()[-1])
        self.assertEqual(out["id"], "sys:steam-login")
        self.assertEqual(out["signedOut"], ["sys:steam-login", "sys:store", "steam:1"])
        self.assertEqual(out["signedIn"], ["sys:store", "steam:1"])
        self.assertEqual(out["untouched"], 2, "the caller's list was changed")
        self.assertEqual(out["tile"]["icon"], "steam")
        self.assertTrue(out["tile"]["system"] and out["tile"]["kind"] == "app")

    def test_the_icon_exists_in_the_sprite_and_uses_the_text_colour(self):
        sprite = read("icons.svg")
        m = re.search(r'<symbol id="steam"[^>]*>(.*?)</symbol>', sprite, re.S)
        self.assertIsNotNone(m, "no steam symbol in icons.svg")
        self.assertNotRegex(m.group(1), r'(fill|stroke)="#', "the logo must take the text colour (white on the tile), not a fixed one")

    def test_the_texts_exist_in_english_and_german(self):
        for name in ("strings.js", "strings-de.js"):
            text = read("js", "core", name)
            for key in ("stSignInTitle", "stSignInHint"):
                self.assertRegex(text, r"(?m)^\s*%s:\s*\"[^\"]+\"" % key, "%s lacks %s" % (name, key))

    def test_home_wires_the_tile_to_the_sign_in(self):
        home = read("js", "screens", "home.js")
        self.assertIn("withSteamLoginTile", home)
        self.assertIn("openSteamLogin", home)
        self.assertIn("accounts.steam.state", home)


if __name__ == "__main__":
    unittest.main()
