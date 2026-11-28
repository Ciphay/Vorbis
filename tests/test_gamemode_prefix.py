"""Games start under gamemoderun when it is installed (Vorbis OS: the performance profile follows the game)."""
import os
import stat
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

from couch.proc import manager  # noqa: E402


class GamemodePrefixTest(unittest.TestCase):
    def setUp(self):
        self.bin = tempfile.mkdtemp()
        self.env = {"PATH": self.bin}

    def install(self):
        p = os.path.join(self.bin, "gamemoderun")
        with open(p, "w") as f:
            f.write("#!/bin/sh\nexec \"$@\"\n")
        os.chmod(p, os.stat(p).st_mode | stat.S_IXUSR)

    def test_prefixed_when_gamemoderun_is_installed(self):
        self.install()
        self.assertEqual(manager.with_gamemode(["/x/game", "-a"], self.env), [os.path.join(self.bin, "gamemoderun"), "/x/game", "-a"])

    def test_untouched_when_it_is_not_installed(self):
        self.assertEqual(manager.with_gamemode(["/x/game"], self.env), ["/x/game"])

    def test_untouched_when_the_command_already_is_gamemoderun(self):
        self.install()
        argv = ["gamemoderun", "/x/game"]
        self.assertEqual(manager.with_gamemode(argv, self.env), argv)

    def test_the_user_can_turn_it_off(self):
        self.install()
        self.env["VORBIS_NO_GAMEMODE"] = "1"
        self.assertEqual(manager.with_gamemode(["/x/game"], self.env), ["/x/game"])

    def test_off_when_the_tuning_part_game_is_off(self):
        self.install()
        self.assertEqual(manager.with_gamemode(["/x/game"], self.env, part_on=lambda: False), ["/x/game"])


if __name__ == "__main__":
    unittest.main()
