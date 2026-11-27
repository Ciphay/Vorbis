"""The updater looks for the latest release of Ciphay/Vorbis and its package Vorbis-<version>.tar.gz."""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

from couch import selfupdate as su  # noqa: E402


def release(tag, *names, draft=False):
    return {"draft": draft, "tag_name": tag, "name": tag,
            "assets": [{"name": n, "state": "uploaded", "size": 3000000} for n in names]}


class SelfUpdateNamesTest(unittest.TestCase):
    def test_repo_and_package_names(self):
        self.assertEqual(su.REPO, "Ciphay/Vorbis")
        self.assertEqual([su.asset_name(v) for v in ("1.0.0", "1.2.0", "1.2.3")],
                         ["Vorbis-1.0.tar.gz", "Vorbis-1.2.tar.gz", "Vorbis-1.2.3.tar.gz"])

    def test_the_highest_complete_release_is_picked(self):
        data = [release("v1.0.0", "Vorbis-1.0.tar.gz", "Vorbis-1.0.tar.gz.sha256"),
                release("v1.1.0", "Vorbis-1.1.tar.gz"),                                    # no .sha256: not usable
                release("v1.2.0", "Vorbis-1.2.tar.gz", "Vorbis-1.2.tar.gz.sha256", draft=True),
                release("v1.0.1", "Vorbis-1.0.1.tar.gz", "Vorbis-1.0.1.tar.gz.sha256")]
        self.assertEqual(su.pick_release(data)["version"], "1.0.1")

    def test_nothing_published_is_no_release(self):
        self.assertIsNone(su.pick_release([]))
        self.assertIsNone(su.pick_release([release("v1.0.0")]))


if __name__ == "__main__":
    unittest.main()
