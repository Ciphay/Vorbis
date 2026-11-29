"""The Steam profile page keeps everything it showed when the network was there: the whole profile (totals, recent games, activity,
trophies, level, hours) is cached, shown at once, and refreshed behind. A refresh that cannot reach the network never costs what is cached."""
import json
import os
import sys
import tempfile
import unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

from couch import paths, wiring_accounts  # noqa: E402

ME = {"steam_id": 7656, "persona_name": "Rafael", "avatar_url": "", "persona_state": 1, "created": 1482856523}
GAMES = [{"app_id": 1, "name": "A", "is_installed": True, "playtime_forever_minutes": 120},
         {"app_id": 2, "name": "B", "is_installed": True, "playtime_forever_minutes": 60}]
SUMMARY = {"ok": True, "games": [{"id": "steam:1", "title": "A"}, {"id": "steam:2", "title": "B"}]}
ITEMS = {"steam:1": [{"unlocked": True, "time": 500, "name": "a1", "icon": ""}],
         "steam:2": [{"unlocked": True, "time": 400, "name": "b1", "icon": ""}]}
HTML = '<span class="friendPlayerLevelNum">42</span>'
XML = "<profile><privacyState>public</privacyState></profile>"


class Harness:
    def __init__(self):
        self.cache = tempfile.mkdtemp()
        self.asked = []                      # every aurelia call and every network use
        self.emitted = []
        self.later = []
        self.online = True
        self.no_data = set()
        self.real_cache_dir = paths.cache_dir
        paths.cache_dir = lambda: self.cache
        lib = SimpleNamespace(entries=lambda: [], stats=lambda *_: {})
        trophies = SimpleNamespace(summary=lambda p: SUMMARY, game=self._game)
        self.wiring = SimpleNamespace(
            app=SimpleNamespace(rpc=SimpleNamespace(emit=lambda n, p=None, target=None: self.emitted.append((n, p))), library=lib),
            main=SimpleNamespace(call=lambda fn: fn()), trophies=trophies, friends_part=None,
            _bg=lambda fn, *a: self.later.append((fn, a)))
        self.part = wiring_accounts.AccountsPart(self.wiring, run=self._run, exe="/x/aurelia", web_get=self._web, avatar_dir=self.cache)

    def _game(self, p):
        self.asked.append("trophies")
        if not self.online:
            raise OSError("offline")
        if p["id"] in self.no_data:
            return {"ok": False, "reason": "none"}              # the trophy service answers without data (offline, slow, not cached)
        return {"ok": True, "steam": {"items": ITEMS[p["id"]]}}

    def _run(self, argv, **kw):
        self.asked.append(" ".join(argv[2:]))
        out = {"user me": ME, "list": GAMES}.get(" ".join(argv[2:]))
        return SimpleNamespace(returncode=0, stdout=json.dumps(out))

    def _web(self, url):
        self.asked.append("web")
        if not self.online:
            raise OSError("offline")
        return XML if url.endswith("?xml=1") else HTML

    def run_later(self):
        while self.later:
            fn, a = self.later.pop(0)
            fn(*a)

    def close(self):
        paths.cache_dir = self.real_cache_dir


class ProfilePageTest(unittest.TestCase):
    def setUp(self):
        self.h = Harness()
        self.addCleanup(self.h.close)

    def test_the_first_open_answers_from_local_data_without_trophies_or_web(self):
        profile = self.h.part.profile()
        self.assertTrue(profile["signedIn"])
        self.assertNotIn("trophies", self.h.asked)
        self.assertNotIn("web", self.h.asked)
        self.assertTrue(self.h.later, "a refresh should have been queued")

    def test_the_refresh_completes_the_profile_saves_all_of_it_and_tells_the_page(self):
        self.h.part.profile()
        self.h.run_later()
        full = [p for n, p in self.h.emitted if n == "accounts.steam.profile.full"]
        self.assertEqual(len(full), 1)
        self.assertEqual([r["name"] for r in full[0]["ribbon"]], ["a1", "b1"])
        self.assertEqual(full[0]["web"]["level"], 42)

    def test_the_next_open_is_the_whole_cached_profile_at_once(self):
        self.h.part.profile()
        self.h.run_later()
        self.h.asked.clear()
        again = self.h.part.profile()
        self.assertEqual([r["name"] for r in again["ribbon"]], ["a1", "b1"])
        self.assertEqual(again["web"]["level"], 42)
        self.assertEqual(self.h.asked, [], "the page was served from the cache with no call at all")

    def test_an_offline_refresh_keeps_everything_that_was_cached(self):
        self.h.part.profile()
        self.h.run_later()
        # the cache is now old: the next open queues a refresh, and the network is gone
        path = self.h.part._profile_path()
        with open(path) as f:
            data = json.load(f)
        data["saved"] -= 3600
        with open(path, "w") as f:
            json.dump(data, f)
        self.h.online = False
        self.h.emitted.clear()
        shown = self.h.part.profile()
        self.h.run_later()
        self.assertEqual([r["name"] for r in shown["ribbon"]], ["a1", "b1"])
        self.assertEqual(shown["web"]["level"], 42)
        with open(path) as f:
            after = json.load(f)["profile"]
        self.assertEqual([r["name"] for r in after["ribbon"]], ["a1", "b1"], "the trophies were lost to a failed refresh")
        self.assertEqual(after["web"]["level"], 42, "the level was lost to a failed refresh")

    def test_a_game_the_trophy_service_has_no_data_for_keeps_its_cached_achievements(self):
        self.h.part.profile()
        self.h.run_later()
        path = self.h.part._profile_path()
        with open(path) as f:
            data = json.load(f)
        data["saved"] -= 3600
        with open(path, "w") as f:
            json.dump(data, f)
        self.h.no_data = {"steam:2"}                           # game B answers without data; only A answers
        self.h.part.profile()
        self.h.run_later()
        with open(path) as f:
            after = json.load(f)["profile"]
        self.assertEqual([r["name"] for r in after["ribbon"]], ["a1", "b1"],
                         "an answer without data was taken for 'no achievements' and wiped the game's cached ones")

    def test_an_account_change_drops_the_cache(self):
        self.h.part.profile()
        self.h.run_later()
        self.assertTrue(os.path.exists(self.h.part._profile_path()))
        self.h.part._drop_profile_cache()
        self.assertFalse(os.path.exists(self.h.part._profile_path()))


if __name__ == "__main__":
    unittest.main()
