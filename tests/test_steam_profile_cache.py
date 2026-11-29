"""The Steam profile page (Connected accounts) must not wait for the network: the trophy ribbon comes from a cache at once and is refreshed behind."""
import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

from couch.accounts import steam_profile as sp  # noqa: E402

ME = {"steam_id": 7656, "persona_name": "R", "persona_state": 1}
RIBBON = [{"icon": "", "name": "First blood", "game": "G", "time": 1700000000}]


def never(_game_id):
    raise AssertionError("the network (trophies) must not be asked for the page")


class ProfileCacheTest(unittest.TestCase):
    def test_a_given_ribbon_is_used_without_asking_for_trophies(self):
        t0 = time.monotonic()
        local = sp.build_local(ME, [], {}, {"games": [{"id": "steam:1", "title": "G"}]}, never, ribbon=RIBBON)
        self.assertLess(time.monotonic() - t0, 0.5)
        self.assertEqual(local["ribbon"], RIBBON)
        self.assertTrue(any(e["kind"] == "unlocked" for e in local["activity"]))

    def test_an_empty_given_ribbon_is_also_used(self):
        local = sp.build_local(ME, [], {}, {"games": [{"id": "steam:1", "title": "G"}]}, never, ribbon=[])
        self.assertEqual(local["ribbon"], [])

    def test_the_ribbon_cache_round_trips_and_belongs_to_one_account(self):
        path = os.path.join(tempfile.mkdtemp(), "ribbon.json")
        self.assertIsNone(sp.load_ribbon(path, 7656))
        sp.save_ribbon(path, 7656, RIBBON)
        ribbon, age = sp.load_ribbon(path, 7656)
        self.assertEqual(ribbon, RIBBON)
        self.assertLess(age, 5)
        self.assertIsNone(sp.load_ribbon(path, 1111), "another account's cache is not shown")

    def test_a_broken_cache_file_is_just_a_miss(self):
        path = os.path.join(tempfile.mkdtemp(), "ribbon.json")
        open(path, "w").write("{not json")
        self.assertIsNone(sp.load_ribbon(path, 7656))


if __name__ == "__main__":
    unittest.main()
