"""Targeted checks for couch.accounts.steam_profile."""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

from couch.accounts import steam_profile as sp  # noqa: E402

ME = {"steam_id": 76561198354875885, "persona_name": "Rafaelo", "avatar_url": "https://a/x_full.jpg",
      "persona_state": 1, "created": 1482856523, "location": "Brazil", "summary": "sim", "is_public": True}
GAMES = [{"app_id": 1, "name": "A", "is_installed": True, "playtime_forever_minutes": 120},
         {"app_id": 2, "name": "B", "is_installed": False, "playtime_forever_minutes": 60},
         {"app_id": 3, "name": "C", "is_installed": True, "playtime_forever_minutes": 0}]
SUMMARY = {"ok": True, "games": [{"id": "steam:1", "title": "A", "last": 300}, {"id": "steam:2", "title": "B", "last": 200}]}
ITEMS = {"steam:1": [{"unlocked": True, "time": 290, "name": "a1", "icon": "i1"}, {"unlocked": True, "time": 100, "name": "a0", "icon": "i0"},
                     {"unlocked": False, "name": "locked"}],
         "steam:2": [{"unlocked": True, "time": 250, "name": "b1", "icon": "i2"}]}
XML = """<profile><privacyState>public</privacyState><mostPlayedGames>
<mostPlayedGame><gameName><![CDATA[Left 4 Dead 2]]></gameName><hoursPlayed>3.5</hoursPlayed></mostPlayedGame>
<mostPlayedGame><gameName>Dark Souls III</gameName><hoursPlayed>1.0</hoursPlayed></mostPlayedGame>
</mostPlayedGames></profile>"""
HTML = '<div class="persona_level"><span class="friendPlayerLevelNum">42</span></div>'


def local(history=None, summary=SUMMARY):
    return sp.build_local(ME, GAMES, history or {"recent": [], "events": []}, summary, lambda gid: ITEMS.get(gid, []))


class ProfileTests(unittest.TestCase):
    def test_build_local_totals_from_games(self):
        p = local()
        self.assertEqual(p["totals"], {"games": 3, "installed": 2, "hours": 3})
        self.assertEqual((p["name"], p["steamId"], p["signedIn"]), ("Rafaelo", 76561198354875885, True))

    def test_ribbon_takes_newest_unlocked_across_games_max_six(self):
        p = local()
        self.assertEqual([r["name"] for r in p["ribbon"]], ["a1", "b1", "a0"])
        many = {"ok": True, "games": [{"id": "steam:1", "title": "A", "last": 9}]}
        items = {"steam:1": [{"unlocked": True, "time": i, "name": "n%d" % i, "icon": ""} for i in range(20)]}
        big = sp.build_local(ME, GAMES, {}, many, lambda gid: items[gid])
        self.assertEqual(len(big["ribbon"]), 6)
        self.assertEqual(big["ribbon"][0]["name"], "n19")

    def test_empty_history_gives_empty_rows_not_error(self):
        p = sp.build_local(ME, [], {}, {"ok": False}, lambda gid: [])
        self.assertEqual((p["recent"], p["activity"], p["ribbon"]), ([], [], []))

    def test_status_mapping_persona_state(self):
        for state, want in ((0, "offline"), (1, "online"), (2, "busy"), (3, "away"), (7, "offline")):
            self.assertEqual(sp.build_local(dict(ME, persona_state=state), [], {}, {}, lambda g: [])["status"], want)

    def test_slow_trophy_reads_do_not_block_the_page(self):
        import time

        def slow(gid):
            time.sleep(2)
            return ITEMS[gid]
        t0 = time.monotonic()
        p = sp.build_local(ME, GAMES, {}, SUMMARY, slow, ribbon_timeout=0.3)
        self.assertLess(time.monotonic() - t0, 1.5)
        self.assertEqual(p["ribbon"], [])

    def test_signed_out(self):
        self.assertEqual(sp.signed_out(), {"signedIn": False})

    def test_parse_web_extracts_two_week_hours_and_level(self):
        w = sp.parse_web(XML, HTML)
        self.assertEqual(w["level"], 42)
        self.assertEqual(w["hours2w"], {"Left 4 Dead 2": 3.5, "Dark Souls III": 1.0})

    def test_parse_web_bad_input_returns_empty(self):
        self.assertEqual(sp.parse_web("<not xml", "garbage"), {})
        self.assertEqual(sp.parse_web("", ""), {})

    def test_fetch_web_swallows_errors(self):
        def boom(url):
            raise OSError("offline")
        self.assertEqual(sp.fetch_web(1, boom), {})

    def test_fetch_web_skips_private_profiles(self):
        calls = []
        def get(url):
            calls.append(url)
            return "<profile><privacyState>friendsonly</privacyState></profile>"
        self.assertEqual(sp.fetch_web(1, get), {})
        self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()


class OfflineAccountTests(unittest.TestCase):
    def test_the_saved_account_shows_while_steam_is_unreachable(self):
        from couch.accounts import steam_profile
        me = {"steam_id": 76561198354875885, "persona_name": "Rafaelo", "account_name": "x", "offline": True}
        p = steam_profile.build_local(me, [], {}, {}, lambda gid: [])
        self.assertTrue(p["signedIn"])
        self.assertEqual(p["name"], "Rafaelo")
        self.assertEqual(p["status"], "offline")
        self.assertEqual(p["avatar"], "")
