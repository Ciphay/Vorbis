"""Warnings when Aurelia is not installed or does not answer (couch/wiring_aurelia.py)."""
import os
import subprocess
import sys
import unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

from couch import wiring_aurelia as wa  # noqa: E402


class State:
    def __init__(self):
        self.last = {}

    def update(self, **kw):
        self.last.update(kw)


class Notify:
    def __init__(self):
        self.items = []

    def push(self, title, body="", icon="info", sound=None, silent=False, important=False):
        self.items.append((title, icon, important))


def make(exe, run):
    posted = []
    wiring = SimpleNamespace(app=SimpleNamespace(state=State(), notify=Notify()), main=SimpleNamespace(post=lambda fn: posted.append(fn)))
    watch = wa.AureliaWatch(wiring, run=run, exe=lambda: exe[0])
    return watch, wiring, posted


def done(rc=0, out="aurelia 0.2.5\n"):
    return lambda *a, **k: subprocess.CompletedProcess(a, rc, stdout=out, stderr="")


class ProbeTest(unittest.TestCase):
    def test_missing_ok_and_broken(self):
        self.assertEqual(wa.probe("", done()), (wa.MISSING, ""))
        self.assertEqual(wa.probe("/nonexistent/aurelia", done()), (wa.MISSING, ""))
        self.assertEqual(wa.probe("/bin/sh", done()), (wa.OK, "aurelia 0.2.5"))
        self.assertEqual(wa.probe("/bin/sh", done(rc=1))[0], wa.BROKEN)

        def boom(*a, **k):
            raise subprocess.TimeoutExpired(a, 8)
        self.assertEqual(wa.probe("/bin/sh", boom)[0], wa.BROKEN)
        self.assertEqual(wa.probe("/bin/sh", lambda *a, **k: (_ for _ in ()).throw(PermissionError()))[0], wa.BROKEN)


class WatchTest(unittest.TestCase):
    def test_missing_warns_once_over_a_game(self):
        exe = [""]
        watch, wiring, _ = make(exe, done())
        watch.check()
        watch.check()
        self.assertEqual(wiring.app.state.last["aurelia"]["state"], wa.MISSING)
        self.assertEqual(wiring.app.notify.items, [(wa.TITLE_MISSING, "warn", True)])

    def test_broken_warns_and_is_told_apart(self):
        exe = ["/bin/sh"]
        watch, wiring, _ = make(exe, done(rc=2))
        watch.check()
        self.assertEqual(wiring.app.notify.items, [(wa.TITLE_BROKEN, "warn", True)])

    def test_ok_is_silent_at_start(self):
        watch, wiring, posted = make(["/bin/sh"], done())
        watch.check()
        self.assertEqual(wiring.app.state.last["aurelia"]["version"], "aurelia 0.2.5")
        self.assertEqual(wiring.app.notify.items, [])
        self.assertEqual(posted, [])

    def test_coming_back_says_so_and_rescans_the_library(self):
        exe = [""]
        watch, wiring, posted = make(exe, done())
        watch.check()
        exe[0] = "/bin/sh"
        watch.check()
        self.assertEqual([t for t, _i, _w in wiring.app.notify.items], [wa.TITLE_MISSING, wa.TITLE_BACK])
        self.assertEqual(len(posted), 1)                  # the rescan
        exe[0] = ""
        watch.check()                                     # gone again: warned again
        self.assertEqual(wiring.app.notify.items[-1][0], wa.TITLE_MISSING)


if __name__ == "__main__":
    unittest.main()
