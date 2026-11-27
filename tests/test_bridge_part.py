"""Aurelia bridge as a service: prewarm on selection, connection event, service status/install."""
import json
import os
import sys
import unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

from couch import wiring_bridge as wb  # noqa: E402


class Fake:
    def __init__(self, answers):
        self.calls, self.answers = [], answers

    def __call__(self, argv, **kw):
        self.calls.append(argv[1:])
        out = self.answers.get(" ".join(argv[2:4]))
        return SimpleNamespace(returncode=0 if out is not None else 1, stdout=json.dumps(out), stderr="")


def part(answers, clock=lambda: 0.0):
    events = []
    app = SimpleNamespace(rpc=SimpleNamespace(emit=lambda n, d=None: events.append((n, d))))
    run = Fake(answers)
    return wb.BridgePart(SimpleNamespace(app=app), run=run, exe="/x/aurelia", clock=clock), run, events


class BridgeTests(unittest.TestCase):
    def test_prewarm_only_steam_entries_and_not_twice_in_a_row(self):
        t = [0.0]
        p, run, _ = part({"bridge prewarm": {}}, lambda: t[0])
        self.assertFalse(p.prewarm("local:abc")["ok"])
        self.assertTrue(p.prewarm("steam:550")["ok"])
        self.assertTrue(p.prewarm("steam:550")["skipped"])
        self.assertEqual(len(run.calls), 1)
        self.assertEqual(run.calls[0], ["--json", "bridge", "prewarm", "--app", "550"])
        t[0] = wb.PREWARM_EVERY_S + 1
        p.prewarm("steam:550")
        self.assertEqual(len(run.calls), 2)

    def test_status_summarises_connection(self):
        p, _, _ = part({"bridge status": {"sessions": [{"app": 550, "online": False}], "accounts": [{"queued": 3}]}})
        st = p.status()
        self.assertTrue(st["ok"])
        self.assertFalse(st["online"])
        self.assertEqual(st["queued"], 3)

    def test_connection_event_only_on_change(self):
        p, _, events = part({"bridge status": {"sessions": [{"online": True}], "accounts": [{"queued": 0}]}})
        p.check()
        p.check()
        self.assertEqual(events, [("bridge.connection", {"online": True, "queued": 0})])

    def test_no_session_no_event(self):
        p, _, events = part({"bridge status": {"sessions": [], "accounts": []}})
        p.check()
        self.assertEqual(events, [])

    def test_service_status_and_install(self):
        p, _, _ = part({"service status": {"installed": True, "enabled": "enabled", "socket": "active"}, "service install": {}})
        self.assertEqual(p.service(), {"ok": True, "installed": True, "enabled": True, "active": True})
        self.assertTrue(p.service_install()["ok"])
        q, _, _ = part({})
        self.assertFalse(q.service_install()["ok"])


if __name__ == "__main__":
    unittest.main()
