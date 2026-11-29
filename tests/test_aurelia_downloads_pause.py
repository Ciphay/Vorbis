"""Pause, resume and cancel of a Steam download through Aurelia: pausing keeps the job and the files, cancelling an install by hand
deletes what was downloaded, cancelling an update never touches the game."""
import os
import sys
import tempfile
import unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

from couch.store import aurelia_downloads as ad, steam_install  # noqa: E402


def manager():
    posted = []
    wiring = SimpleNamespace(app=SimpleNamespace(), main=SimpleNamespace(post=lambda fn, *a: posted.append(fn)))
    d = ad.AureliaDownloads(wiring, SimpleNamespace(), popen=lambda *a, **k: None)
    d._save = lambda: None
    d.start = lambda: None
    d.queue = []
    return d


class PauseTests(unittest.TestCase):
    def test_a_waiting_job_pauses_at_once_and_resumes_queued(self):
        d = manager()
        d.queue.append({"appid": 7, "name": "G", "lib": "/l", "state": "queued", "percent": 0})
        self.assertTrue(d.pause(7))
        self.assertEqual(d.find(7)["state"], "paused")
        self.assertFalse(d.pause(7), "already paused")
        self.assertTrue(d.resume(7))
        self.assertEqual(d.find(7)["state"], "queued")
        self.assertTrue(d.find(7)["resume"])
        self.assertFalse(d.resume(7), "nothing paused")

    def test_a_verify_or_move_is_not_paused(self):
        d = manager()
        d.queue.append({"appid": 7, "name": "G", "lib": "/l", "state": "queued", "op": "verify"})
        self.assertFalse(d.pause(7))

    def test_the_next_job_skips_a_paused_one(self):
        d = manager()
        d.queue += [{"appid": 1, "name": "A", "state": "paused", "pause": True}, {"appid": 2, "name": "B", "state": "queued"}]
        picked = []
        d._do_install = lambda exe, job: picked.append(job["appid"])
        ad.aurelia_binary = lambda: "/x/aurelia"
        self.assertTrue(d.step())
        self.assertEqual(picked, [2])
        d.queue = [j for j in d.queue if j["appid"] != 2]
        self.assertFalse(d.step(), "only a paused job is left: nothing to do")

    def test_cancelling_an_install_marks_it_for_deletion_but_an_update_does_not(self):
        d = manager()
        d.queue += [{"appid": 1, "name": "A", "state": "queued"}, {"appid": 2, "name": "B", "state": "queued", "op": "update"}]
        d.cancel(1)
        d.cancel(2)
        self.assertTrue(d.find(1)["wipe"])
        self.assertFalse(d.find(2)["wipe"])

    def test_wipe_leftovers_stays_inside_the_library(self):
        with tempfile.TemporaryDirectory() as lib:
            steamapps = os.path.join(lib, "steamapps")
            os.makedirs(os.path.join(steamapps, "downloading", "7"))
            os.makedirs(os.path.join(steamapps, "downloading", "8"))
            manifest = os.path.join(steamapps, "appmanifest_7.acf")
            open(manifest, "w").close()
            info = {"lib": lib, "path": manifest, "installdir": "Game", "flags": 2}
            ad.AureliaDownloads._wipe_leftovers(info, 7)
            self.assertFalse(os.path.exists(os.path.join(steamapps, "downloading", "7")))
            self.assertTrue(os.path.exists(os.path.join(steamapps, "downloading", "8")), "another app's download is never touched")
            self.assertFalse(os.path.exists(manifest), "no game folder left: the unfinished manifest goes")

    def test_the_manifest_stays_while_the_game_folder_does(self):
        with tempfile.TemporaryDirectory() as lib:
            steamapps = os.path.join(lib, "steamapps")
            os.makedirs(os.path.join(steamapps, "common", "Game"))
            manifest = os.path.join(steamapps, "appmanifest_7.acf")
            open(manifest, "w").close()
            ad.AureliaDownloads._wipe_leftovers({"lib": lib, "path": manifest, "installdir": "Game", "flags": 2}, 7)
            self.assertTrue(os.path.exists(manifest))


if __name__ == "__main__":
    unittest.main()


class ShutdownTests(unittest.TestCase):
    def run_install(self, closed, returncode, stdout="", result_type=None):
        d = manager()
        d.closed = closed
        d.queue.append({"appid": 7, "name": "G", "lib": "/l", "state": "downloading", "percent": 40, "dl_done": 5})
        class Proc:
            def __init__(self): self.stderr = iter([]); self.stdout = iter([stdout]); self.returncode = returncode
            def wait(self): return returncode
            def poll(self): return returncode
        d.popen = lambda *a, **k: Proc()
        d.wake = SimpleNamespace(wait=lambda t: None, set=lambda: None, clear=lambda: None)
        d._do_install("/x/aurelia", dict(d.queue[0]))
        return d

    def test_a_download_ended_by_shutdown_stays_in_the_queue(self):
        d = self.run_install(closed=True, returncode=-15)
        self.assertIsNotNone(d.find(7), "it must still be there for the next start")
        self.assertEqual(d.find(7)["state"], "queued")

    def test_no_network_is_retried_without_using_the_retries(self):
        d = self.run_install(closed=False, returncode=1, stdout='{"error":"offline","type":"offline"}')
        self.assertIsNotNone(d.find(7))
        self.assertEqual(d.find(7)["state"], "queued")
        self.assertFalse(d.find(7).get("retries"))


class VerifyingTests(unittest.TestCase):
    def feed(self, d, events):
        out = []
        for done, reused in events:
            d._on_event(7, {"event": "progress", "state": "downloading", "percent": 5, "bytes_downloaded": done,
                            "reused_bytes": reused, "total_bytes": 1000})
            out.append(bool(d.find(7).get("verifying")))
        return out

    def test_it_says_verifying_while_the_progress_comes_only_from_the_disk(self):
        d = manager()
        d._publish_later = lambda *a, **k: None
        d.queue.append({"appid": 7, "name": "G", "state": "downloading", "_prior": 400})
        real, ad.VERIFY_HOLD_S = ad.VERIFY_HOLD_S, 0.0
        try:
            flags = self.feed(d, [(100, 100), (300, 300), (300, 300), (350, 300), (450, 300), (550, 300)])
        finally:
            ad.VERIFY_HOLD_S = real
        # the first real byte ends the check: it stays on screen once more (at 100 %), then it is "Downloading"
        self.assertEqual(flags, [True, True, True, True, False, False])

    def test_the_check_shows_100_percent_before_it_turns_into_downloading(self):
        d = manager()
        d._publish_later = lambda *a, **k: None
        d.queue.append({"appid": 7, "name": "G", "state": "downloading", "_prior": 400})
        seen = []
        for done, reused in [(100, 100), (200, 200), (250, 200)]:
            d._on_event(7, {"event": "progress", "state": "downloading", "percent": 5, "bytes_downloaded": done,
                            "reused_bytes": reused, "total_bytes": 1000})
            seen.append(d.find(7)["percent"])
        self.assertEqual(seen, [25, 50, 100], "a check of 400 bytes: 25 %, 50 %, then finished at 100 % (not the game's 5 %)")

    def test_a_pure_download_is_never_verifying(self):
        d = manager()
        d._publish_later = lambda *a, **k: None
        d.queue.append({"appid": 7, "name": "G", "state": "downloading"})
        self.assertEqual(self.feed(d, [(100, 0), (200, 0)]), [False, False])

    def test_the_published_text_follows_the_phase(self):
        d = manager()
        d.queue.append({"appid": 7, "name": "G", "state": "downloading", "verifying": True, "percent": 5})
        published = []
        import couch.wiring_store as ws
        real = ws.publish_jobs
        ws.publish_jobs = lambda app, stores, jobs: published.extend(jobs)
        try:
            d.publish()
            d.queue[0]["verifying"] = False
            d.publish()
        finally:
            ws.publish_jobs = real
        self.assertEqual([j["text"] for j in published], ["Verifying …", "Installing …"])
