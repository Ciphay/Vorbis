"""What the console does with a game is an installation (the download is one part of it): the screens say "installing", not "downloading"."""
import os
import re
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

from couch import wiring_store  # noqa: E402
from couch.store import aurelia_downloads  # noqa: E402

JS = os.path.join(os.path.dirname(__file__), "..", "app", "web", "js", "core")
KEYS = ("stDownloading", "stKeep", "stCancelText", "stCancelUpdateText")


def value(path, key):
    text = open(os.path.join(JS, path), encoding="utf-8").read()
    m = re.search(r"^\s*%s:\s*\"(.*)\",?\s*$" % key, text, re.M)
    assert m, "%s is missing in %s" % (key, path)
    return m.group(1)


class InstallWordingTest(unittest.TestCase):
    def test_the_state_of_a_running_install_says_installing(self):
        for states in (aurelia_downloads.STATES, wiring_store.STATES):
            self.assertTrue(states["downloading"].startswith("Installing"), states["downloading"])

    def test_the_store_texts_in_english_say_install_not_download(self):
        for key in KEYS:
            self.assertNotIn("download", value("strings.js", key).lower(), key)
            self.assertIn("install", value("strings.js", key).lower(), key)

    def test_the_store_texts_in_german_say_install_not_load(self):
        for key in KEYS:
            german = value("strings-de.js", key).lower()
            self.assertIn("install", german, key)
            self.assertNotRegex(german, r"\blad|geladen|laden\b", key)


if __name__ == "__main__":
    unittest.main()
