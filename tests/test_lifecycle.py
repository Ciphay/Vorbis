"""Lifecycle of the front app and the scene that follows from it (docs/vorbis-1.0/01-lifecycle-scene.md)."""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

from couch.lifecycle import (AppFacts, CLOSING, GAP, HOME, NOTHING, PREPARING, SPLASH, STARTING, WINDOWED,  # noqa: E402
                             exclusive_of, phase_of, route_of, scene_of)


class LifecycleTest(unittest.TestCase):
    def test_nothing_in_front_is_the_home(self):
        self.assertEqual(scene_of(None), NOTHING)

    def test_phases(self):
        self.assertEqual(phase_of(AppFacts("a", preparing=True)), PREPARING)
        self.assertEqual(phase_of(AppFacts("a", 1, launching=True)), STARTING)
        self.assertEqual(phase_of(AppFacts("a", 1, has_window=True)), WINDOWED)
        self.assertEqual(phase_of(AppFacts("a", 1)), GAP)
        self.assertEqual(phase_of(AppFacts("a", 1, has_window=True, closing=True)), CLOSING)

    def test_starting_shows_the_launch_screen_with_text(self):
        s = scene_of(AppFacts("steam:1", 1, launching=True))
        self.assertEqual((s.base, s.splash_entry, s.splash_text, s.front_app_id), (SPLASH, "steam:1", True, None))
        s = scene_of(AppFacts("steam:1", None, preparing=True))
        self.assertEqual((s.base, s.splash_text), (SPLASH, True))

    def test_dismissed_launch_goes_on_behind_the_home(self):
        s = scene_of(AppFacts("steam:1", 1, launching=True), dismissed="steam:1")
        self.assertEqual((s.base, s.front_app_id), (HOME, None))

    def test_a_running_game_has_the_art_under_it_without_the_cover(self):
        s = scene_of(AppFacts("steam:1", 1, has_window=True))
        self.assertEqual((s.base, s.splash_text, s.splash_under, s.front_app_id), (SPLASH, False, True, 1))

    def test_a_running_app_that_is_not_a_game_has_the_home_under_it(self):
        s = scene_of(AppFacts("app:x", 2, is_game=False, has_window=True))
        self.assertEqual((s.base, s.splash_under, s.front_app_id), (HOME, False, 2))

    def test_an_app_whose_window_is_not_shown_yet_keeps_the_launch_screen(self):
        for game in (True, False):
            s = scene_of(AppFacts("steam:1", 1, is_game=game, has_window=True, on_screen=False))
            self.assertEqual((s.base, s.splash_text, s.front_app_id), (SPLASH, False, 1))
            shown = scene_of(AppFacts("steam:1", 1, is_game=game, has_window=True))
            self.assertEqual(shown.base, SPLASH if game else HOME)
            self.assertEqual(shown.splash_under, game)            # once shown: the art alone under a game, the Home under an app

    def test_a_game_without_window_keeps_the_art_for_as_long_as_it_runs(self):
        for gone in (False, True):
            s = scene_of(AppFacts("steam:1", 1, gone_home=gone))
            self.assertEqual((s.base, s.splash_under, s.front_app_id), (SPLASH, True, 1))

    def test_an_app_that_is_not_a_game_without_window_shows_the_home(self):
        self.assertEqual(scene_of(AppFacts("app:x", 2, is_game=False)).base, HOME)
        self.assertIsNone(scene_of(AppFacts("app:x", 2, is_game=False, gone_home=True)).front_app_id)

    def test_closing_is_the_home_at_once(self):
        s = scene_of(AppFacts("steam:1", 1, closing=True))
        self.assertEqual((s.base, s.front_app_id, s.phase), (HOME, None, CLOSING))



class InputOwnerTest(unittest.TestCase):
    def route(self, facts, **kw):
        args = {"overlay_takes_input": False, "web_pointer": False, "mouse_ready": False}
        args.update(kw)
        return route_of(scene_of(facts), **args)

    def test_nothing_in_front_the_home_reads_the_pad(self):
        self.assertEqual(self.route(None), "home")

    def test_launch_screen_is_the_homes_so_its_cancel_key_works(self):
        self.assertEqual(self.route(AppFacts("steam:1", 1, launching=True)), "home")

    def test_running_app_gets_the_pad_or_the_mouse(self):
        running = AppFacts("steam:1", 1, has_window=True)
        self.assertEqual(self.route(running), "app")
        self.assertEqual(self.route(running, mouse_ready=True), "mouse")

    def test_overlay_view_beats_the_app_and_the_web_pointer_beats_the_overlay(self):
        running = AppFacts("steam:1", 1, has_window=True)
        self.assertEqual(self.route(running, overlay_takes_input=True), "overlay")
        self.assertEqual(self.route(running, overlay_takes_input=True, web_pointer=True), "mouse")

    def test_exclusive_only_over_a_running_app_or_in_special_modes(self):
        self.assertTrue(exclusive_of("overlay", any_running=True, profile="mouse", web_pointer=False))
        self.assertFalse(exclusive_of("overlay", any_running=False, profile="mouse", web_pointer=False))
        self.assertFalse(exclusive_of("app", any_running=True, profile="mouse", web_pointer=False))
        self.assertTrue(exclusive_of("mouse", any_running=True, profile="opti", web_pointer=False))
        self.assertTrue(exclusive_of("mouse", any_running=False, profile="mouse", web_pointer=True))


if __name__ == "__main__":
    unittest.main()
