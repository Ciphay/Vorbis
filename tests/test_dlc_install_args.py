import json
import os
import subprocess
import tempfile
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

from couch.store import aurelia_downloads as ad  # noqa: E402


class _Done:
    def __init__(self, out):
        self.stdout, self.returncode = out, 0


def _runner(dlc, help_text="  --dlc <DLC>\n  --no-dlc\n"):
    def run(argv, **kw):
        if argv[-1] == "--help":
            return _Done(help_text)
        return _Done(json.dumps({"app_id": 1, "dlc": dlc}))
    return run


class DlcArgs(unittest.TestCase):
    def setUp(self):
        self.exe = tempfile.NamedTemporaryFile(delete=False).name
        ad._DLC_FLAGS.clear()

    def tearDown(self):
        os.unlink(self.exe)

    def test_only_owned_and_on(self):
        dlc = [{"app_id": 10, "owned": True}, {"app_id": 11, "owned": True}, {"app_id": 12, "owned": False}]
        self.assertEqual(ad.dlc_args(self.exe, 1, {11}, run=_runner(dlc)), ["--dlc", "10"])

    def test_nothing_on_means_base_only(self):
        dlc = [{"app_id": 10, "owned": True}]
        self.assertEqual(ad.dlc_args(self.exe, 1, {10}, run=_runner(dlc)), ["--no-dlc"])
        self.assertEqual(ad.dlc_args(self.exe, 1, set(), run=_runner([])), ["--no-dlc"])

    def test_old_aurelia_gets_no_flags(self):
        self.assertEqual(ad.dlc_args(self.exe, 1, set(), run=_runner([{"app_id": 10, "owned": True}], help_text="  --library\n")), [])

    def test_failure_means_base_only(self):
        def run(argv, **kw):
            if argv[-1] == "--help":
                return _Done("--no-dlc")
            raise subprocess.SubprocessError("x")
        self.assertEqual(ad.dlc_args(self.exe, 1, set(), run=run), ["--no-dlc"])

    def test_off_set_from_config(self):
        class Cfg:
            def get(self, key, default=None):
                return {"7": [3, "4"]}
        self.assertEqual(ad.dlc_off(Cfg(), 7), {3, 4})
        self.assertEqual(ad.dlc_off(Cfg(), 8), set())


if __name__ == "__main__":
    unittest.main()
