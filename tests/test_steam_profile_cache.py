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


class RibbonMergeTest(unittest.TestCase):
    def test_a_game_that_did_not_answer_keeps_its_cached_achievements(self):
        old = [{"name": "o1", "game": "A", "time": 500, "icon": ""}, {"name": "o2", "game": "B", "time": 400, "icon": ""}]
        new = [{"name": "n1", "game": "B", "time": 600, "icon": ""}]
        merged = sp.merge_ribbon(new, {"B"}, old)         # only B answered
        self.assertEqual([r["name"] for r in merged], ["n1", "o1"], "A kept from the cache, B replaced by what it answered")

    def test_all_games_answered_means_the_new_list_alone(self):
        old = [{"name": "o1", "game": "A", "time": 500, "icon": ""}]
        self.assertEqual(sp.merge_ribbon([], {"A"}, old), [])

    def test_the_merge_is_newest_first_and_at_most_six(self):
        old = [{"name": "o%d" % i, "game": "A", "time": i, "icon": ""} for i in range(10)]
        merged = sp.merge_ribbon([], set(), old)
        self.assertEqual(len(merged), 6)
        self.assertEqual(merged[0]["name"], "o9")

    def test_a_given_ribbon_is_used_without_asking_for_trophies(self):
        local = sp.build_local(ME, [], {}, {"games": [{"id": "steam:1", "title": "G"}]}, never, ribbon=RIBBON)
        self.assertEqual(local["ribbon"], RIBBON)
        self.assertTrue(any(e["kind"] == "unlocked" for e in local["activity"]))

    def test_the_profile_cache_round_trips_and_belongs_to_one_account(self):
        path = os.path.join(tempfile.mkdtemp(), "profile.json")
        self.assertIsNone(sp.load_profile(path))
        profile = {"signedIn": True, "steamId": 7656, "name": "R", "ribbon": RIBBON, "web": {"level": 42}}
        sp.save_profile(path, profile)
        got, age = sp.load_profile(path)
        self.assertEqual(got, profile)
        self.assertLess(age, 5)

    def test_a_broken_profile_cache_is_just_a_miss(self):
        path = os.path.join(tempfile.mkdtemp(), "profile.json")
        open(path, "w").write("{not json")
        self.assertIsNone(sp.load_profile(path))


if __name__ == "__main__":
    unittest.main()
