import json
import types
import unittest

from couch.store import steam_updates as su


def fake_run(payload, code=0):
    def run(cmd, **kw):
        run.cmd = cmd
        return types.SimpleNamespace(returncode=code, stdout=json.dumps(payload))
    return run


class CheckGame(unittest.TestCase):
    def test_update(self):
        run = fake_run({"app_id": 7, "name": "G", "update_available": True, "checked": True})
        self.assertEqual(su.check_game(7, run=run, exe="x"), {"checked": True, "update": True, "title": "G"})
        self.assertEqual(run.cmd[-3:], ["update", "7", "--check"])

    def test_failure_is_no_update(self):
        self.assertFalse(su.check_game(7, run=fake_run({}, 1), exe="x")["update"])


class GateTest(unittest.TestCase):
    def test_flow(self):
        t = [0.0]
        calls = []
        def check(a):
            calls.append(a)
            return {"checked": True, "update": True, "title": "G"}
        g = su.Gate(clock=lambda: t[0], check=check)
        self.assertTrue(g.ask(1)["update"]); g.ask(1)
        self.assertEqual(len(calls), 1)
        g.decline(1)
        self.assertFalse(g.ask(1)["update"])
        t[0] += su.ASK_AGAIN_S + 1
        self.assertTrue(g.ask(1)["update"])
        g.feed([{"app": 2, "title": "H"}])
        self.assertEqual(g.ask(2), {"update": True, "title": "H"})
        self.assertEqual(calls, [1, 1])


class GatePrefetch(unittest.TestCase):
    def test_open_does_not_wait_for_a_slow_check(self):
        import threading, time
        release = threading.Event()
        def slow(a):
            release.wait(5)
            return {"checked": True, "update": True, "title": "G"}
        g = su.Gate(check=slow)
        t = time.monotonic()
        self.assertFalse(g.ask(1, wait=0.1)["update"])
        self.assertLess(time.monotonic() - t, 1.0)
        release.set()
        g.prefetch(1).wait(2) if g.prefetch(1) else None
        self.assertTrue(g.ask(1, wait=0.1)["update"])

    def test_check_started_when_selected_is_ready_at_open(self):
        g = su.Gate(check=lambda a: {"checked": True, "update": True, "title": "G"})
        g.prefetch(2).wait(2)
        self.assertEqual(g.ask(2, wait=0.0), {"update": True, "title": "G"})


if __name__ == "__main__":
    unittest.main()
