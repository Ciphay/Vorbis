"""The nested desktop runs with its own XDG_RUNTIME_DIR (couch_desktop). A program of the desktop that looks for Aurelia's daemon there finds
none and starts a second one, outside systemd, with its own Steam session. So the desktop is told where the real daemon's socket is."""
import os
import subprocess
import tempfile
import unittest

SCRIPT = os.path.join(os.path.dirname(__file__), "..", "app", "bin", "couch-desktop")


def socket_for(parent):
    cmd = 'source "%s" >/dev/null 2>&1; real_daemon_socket "%s"' % (SCRIPT, parent)
    return subprocess.run(["bash", "-c", cmd], capture_output=True, text=True).stdout.strip()


class DesktopDaemonSocketTest(unittest.TestCase):
    def test_the_real_socket_is_named_when_it_exists(self):
        import socket
        parent = tempfile.mkdtemp()
        path = os.path.join(parent, "aurelia-%d.sock" % os.getuid())
        s = socket.socket(socket.AF_UNIX)
        s.bind(path)
        try:
            self.assertEqual(socket_for(parent), path)
        finally:
            s.close()

    def test_nothing_is_named_when_there_is_no_daemon_socket(self):
        self.assertEqual(socket_for(tempfile.mkdtemp()), "")


if __name__ == "__main__":
    unittest.main()
