"""What counts as "the game is still running" when its window is gone: launchers and helpers do not."""
import os
import sys
import unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

from couch import shell  # noqa: E402

NOT = shell.Shell._NOT_THE_GAME


def not_the_game(argv, hide=()):
    me = SimpleNamespace(_NOT_THE_GAME=NOT)
    app = SimpleNamespace(spec=SimpleNamespace(hide_windows=hide))
    return shell.Shell._not_the_game(me, app, argv)


class GameProcessesTest(unittest.TestCase):
    def test_launchers_of_the_publishers_are_not_the_game(self):
        for exe in ("Z:\\games\\Ubisoft\\upc.exe", "C:\\Program Files\\Battle.net\\Battle.net.exe", "/x/EpicGamesLauncher.exe",
                    "C:\\EA Desktop\\EADesktop.exe", "steam.exe"):
            self.assertTrue(not_the_game([exe]), exe)

    def test_the_game_itself_is_the_game(self):
        for exe in ("Z:\\games\\ACU\\ACU.exe", "/usr/bin/DarkSoulsIII.exe", "game.x86_64"):
            self.assertFalse(not_the_game([exe]), exe)

    def test_helpers_and_the_consoles_scripts_are_not_the_game(self):
        for argv in (["wineserver"], ["aurelia", "--json", "play"], ["/usr/bin/python3", "/x/bin/couch-aurelia-game", "1"],
                     ["explorer.exe"], ["winedevice.exe"], ["/x/reaper", "SteamLaunch"]):
            self.assertTrue(not_the_game(argv), argv)

    def test_a_program_the_spec_declares_is_a_launcher_too(self):
        self.assertTrue(not_the_game(["mylauncher.exe"], hide=("mylauncher.exe",)))
        self.assertFalse(not_the_game(["mylauncher.exe"]))


if __name__ == "__main__":
    unittest.main()
