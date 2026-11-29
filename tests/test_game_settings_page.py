"""Runs the real game-settings.js (its imports stubbed) in node: the page's fetch must show its local rows at once and the network ones later,
with no ReferenceError. (A helper that had slipped inside buildRows made the page fail with "Can't find variable".)"""
import json
import os
import shutil
import subprocess
import unittest

HERE = os.path.dirname(__file__)
PAGE = os.path.join(HERE, "..", "app", "web", "js", "screens", "game-settings.js")
HARNESS = os.path.join(HERE, "js", "game-settings-harness.mjs")


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class GameSettingsPageTest(unittest.TestCase):
    def test_local_rows_first_network_rows_after_and_the_last_ones_cached(self):
        r = subprocess.run(["node", HARNESS, PAGE], capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        out = json.loads(r.stdout.strip().splitlines()[-1])
        self.assertLess(out["earlyAt"], 150, "the local rows were not shown before the network answered")
        self.assertGreater(out["finalAt"], 250, "the harness network call did not take its 300 ms")
        self.assertGreater(out["finalRows"], out["earlyRows"], "the network rows (branches) did not arrive after")
        self.assertEqual(out["cached"], 1, "the last known branches/DLC were not kept")
        self.assertEqual(out["calls"], ["lib.get", "perf.get", "store.manage"])

    def run_page(self, *extra):
        r = subprocess.run(["node", HARNESS, PAGE, *extra], capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout.strip().splitlines()[-1])

    def test_an_empty_answer_from_an_offline_daemon_does_not_wipe_the_cached_branches_and_dlc(self):
        cached = json.dumps({"branches": ["public", "beta"], "branch": "public", "dlc": [{"id": 5, "name": "D"}], "libraries": []})
        out = self.run_page("offline", cached)
        self.assertEqual(json.loads(out["saved"]), json.loads(cached), "the cache was overwritten with an empty answer")

    def test_a_real_answer_replaces_the_cache(self):
        cached = json.dumps({"branches": ["old"], "branch": "old", "dlc": [], "libraries": []})
        out = self.run_page("online", cached)
        self.assertEqual(json.loads(out["saved"])["branches"], ["public"])


if __name__ == "__main__":
    unittest.main()
