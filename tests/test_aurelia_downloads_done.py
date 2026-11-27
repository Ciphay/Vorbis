"""A download only counts as finished when the manifest says so, not just because aurelia exited with 0."""
import os
import sys
import unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

from couch.store import aurelia_downloads as ad, steam_install  # noqa: E402


class FinishedTests(unittest.TestCase):
    def check(self, op, flags):
        d = ad.AureliaDownloads(SimpleNamespace(app=SimpleNamespace()), None)
        real = steam_install.manifests
        steam_install.manifests = lambda ctx: {7: {"flags": flags}} if flags is not None else {}
        try:
            return d._finished(op, 7)
        finally:
            steam_install.manifests = real

    def test_install_needs_the_installed_flag(self):
        self.assertFalse(self.check("install", 2))
        self.assertFalse(self.check("install", None))
        self.assertTrue(self.check("install", 4))

    def test_update_needs_nothing_open(self):
        self.assertFalse(self.check("update", 6))
        self.assertTrue(self.check("update", 4))

    def test_library_that_steam_does_not_list(self):
        import tempfile
        d = ad.AureliaDownloads(SimpleNamespace(app=SimpleNamespace()), None)
        real = steam_install.manifests
        steam_install.manifests = lambda ctx: {}
        try:
            with tempfile.TemporaryDirectory() as lib:
                os.makedirs(os.path.join(lib, "steamapps"))
                path = os.path.join(lib, "steamapps", "appmanifest_7.acf")
                for flags, expected in (("4", True), ("1026", False)):
                    with open(path, "w") as fh:
                        fh.write('"AppState"\n{\n\t"appid"\t"7"\n\t"StateFlags"\t"%s"\n}\n' % flags)
                    self.assertEqual(d._finished("update", 7, lib), expected)
        finally:
            steam_install.manifests = real

    def test_other_operations_are_not_checked(self):
        self.assertTrue(self.check("verify", 2))


if __name__ == "__main__":
    unittest.main()
