"""A game started by the persistent Aurelia daemon is outside the reaper's tree: its recorded root is signalled too."""
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

from couch.proc import tree  # noqa: E402
from couch.proc.manager import AppManager  # noqa: E402


def sleeper():
    return subprocess.Popen(["sleep", "60"])


class RootsTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.procs = []
        self.old = os.environ.get("XDG_RUNTIME_DIR")
        os.environ["XDG_RUNTIME_DIR"] = self.dir

    def tearDown(self):
        for p in self.procs:
            p.kill()
            p.wait()
        if self.old is None:
            os.environ.pop("XDG_RUNTIME_DIR", None)
        else:
            os.environ["XDG_RUNTIME_DIR"] = self.old

    def spawn(self):
        p = sleeper()
        self.procs.append(p)
        return p

    def test_round_trip_and_stale_entries_are_dropped(self):
        game, reaper = self.spawn(), self.spawn()
        start = tree.read_stat(game.pid).starttime
        tree.write_roots(reaper.pid, [(game.pid, start), (game.pid, start + 1), (1, 1)])
        self.assertEqual(tree.read_roots(reaper.pid), [(game.pid, start)])
        game.kill()
        game.wait()
        self.assertEqual(tree.read_roots(reaper.pid), [])
        tree.clear_roots(reaper.pid)
        self.assertEqual(tree.read_roots(reaper.pid), [])

    def test_the_manager_reaches_the_recorded_game(self):
        game, reaper = self.spawn(), self.spawn()
        tree.write_roots(reaper.pid, [(game.pid, tree.read_stat(game.pid).starttime)])
        app = SimpleNamespace(reaper_pid=reaper.pid, reaper_starttime=0)
        sent = AppManager._tree(SimpleNamespace(), app, signal.SIGKILL)
        self.assertIn(game.pid, sent)
        game.wait(timeout=5)
        self.assertIsNotNone(game.returncode)
        self.assertIsNone(reaper.poll(), "the reaper itself is not touched without include_root")


if __name__ == "__main__":
    unittest.main()
