"""Mounting a disk from Settings › Storage: the polkit refusal of a session without a seat gets its own message."""
import os
import sys
import unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

from couch import system, wiring_diskgames as wd  # noqa: E402


class MountTests(unittest.TestCase):
    def part(self):
        p = wd.DiskGames(SimpleNamespace(app=SimpleNamespace(rpc=SimpleNamespace(emit=lambda *a, **k: None))))
        p.unmounted = lambda: [{"device": "/dev/sda1"}]
        return p

    def test_not_authorized_explains_the_permission(self):
        real = system.run_write
        system.run_write = lambda *a, **k: SimpleNamespace(
            returncode=1, stdout="", stderr="Error mounting /dev/sda1: GDBus.Error:org.freedesktop.UDisks2.Error.NotAuthorizedCanObtain: Not authorized")
        try:
            r = self.part().mount("/dev/sda1")
        finally:
            system.run_write = real
        self.assertFalse(r["ok"])
        self.assertEqual(r["message"], wd.MSG_MOUNT_DENIED)

    def test_successful_mount_refreshes_libraries_and_the_page(self):
        from couch.library import aurelia
        events, order = [], []
        p = wd.DiskGames(SimpleNamespace(app=SimpleNamespace(rpc=SimpleNamespace(emit=lambda n, d=None: events.append(n) or order.append("emit")))))
        p.unmounted = lambda: [{"device": "/dev/sda1"}]
        p._refresh_library = lambda: order.append("rescan")
        aurelia._CACHE["libraries"] = (0.0, {"libraries": []})
        real = system.run_write
        system.run_write = lambda *a, **k: SimpleNamespace(returncode=0, stdout="Mounted", stderr="")
        try:
            r = p.mount("/dev/sda1")
        finally:
            system.run_write = real
        self.assertTrue(r["ok"])
        self.assertNotIn("libraries", aurelia._CACHE)       # Aurelia's cached answers (made while the disk was away) are gone
        self.assertEqual(order, ["rescan", "emit"])          # the library is re-read before the page is told
        self.assertEqual(events, ["storage.games.changed"])

    def test_other_errors_keep_the_tool_message(self):
        real = system.run_write
        system.run_write = lambda *a, **k: SimpleNamespace(returncode=1, stdout="", stderr="Error mounting: device busy")
        try:
            r = self.part().mount("/dev/sda1")
        finally:
            system.run_write = real
        self.assertIn("device busy", r["message"])


if __name__ == "__main__":
    unittest.main()
