import os
import stat
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

from couch import files  # noqa: E402


class PropsTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.real = files.allowed
        files.allowed = lambda path, places=None: True

    def tearDown(self):
        files.allowed = self.real

    def test_file_and_exec_toggle(self):
        path = os.path.join(self.dir, "a.AppImage")
        with open(path, "wb") as fh:
            fh.write(b"x" * 10)
        os.chmod(path, 0o644)
        p = files.properties(path)
        self.assertTrue(p["ok"] and p["type"] == "file" and p["size"] == 10 and not p["executable"] and p["can_exec"])
        self.assertEqual(files.set_executable(path, True), {"ok": True, "executable": True})
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o755)
        self.assertEqual(files.set_executable(path, False), {"ok": True, "executable": False})
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o644)

    def test_folder(self):
        os.makedirs(os.path.join(self.dir, "s"))
        with open(os.path.join(self.dir, "s", "f"), "wb") as fh:
            fh.write(b"abc")
        p = files.properties(self.dir)
        self.assertTrue(p["type"] == "dir" and p["size"] == 3 and p["items"] == 2 and p["complete"] and not p["can_exec"])
        self.assertFalse(files.set_executable(self.dir, True)["ok"])


if __name__ == "__main__":
    unittest.main()
