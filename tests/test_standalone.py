"""The installer's services without Gamescope (couch/standalone.py): where a window may open, and what the stand-ins answer."""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

from couch import HOME_APPID, standalone  # noqa: E402
from couch import splash  # noqa: E402
from couch.launch.spec import LaunchError  # noqa: E402


class DisplayAllowedTests(unittest.TestCase):
    def test_not_on_a_desktop(self):
        with mock.patch.dict(os.environ, {}, clear=True), mock.patch("os.path.isdir", return_value=False):
            self.assertFalse(standalone.display_allowed())

    def test_in_the_live_system(self):
        with mock.patch.dict(os.environ, {}, clear=True), mock.patch("os.path.isdir", return_value=True):
            self.assertTrue(standalone.display_allowed())

    def test_on_a_simulated_machine(self):
        with mock.patch.dict(os.environ, {"COUCH_OSINSTALL_FAKE": "1"}, clear=True), mock.patch("os.path.isdir", return_value=False):
            self.assertTrue(standalone.display_allowed())

    def test_installer_mode_is_only_osinstall(self):
        with mock.patch.dict(os.environ, {"COUCH_MODE": "osinstall"}, clear=True):
            self.assertTrue(standalone.installer_mode())
        with mock.patch.dict(os.environ, {"COUCH_MODE": "steamos"}, clear=True):
            self.assertFalse(standalone.installer_mode())


class RequireDisplayTests(unittest.TestCase):
    def test_game_mode_keeps_the_gamescope_check(self):
        from couch import ui
        with mock.patch.dict(os.environ, {"COUCH_MODE": "steamos"}, clear=True), \
                mock.patch.object(ui, "require_gamescope_display", return_value=":0") as check:
            self.assertEqual(ui.require_display(), ":0")
        check.assert_called_once()

    def test_installer_refuses_a_desktop(self):
        from couch import ui
        with mock.patch.dict(os.environ, {"COUCH_MODE": "osinstall", "DISPLAY": ":0"}, clear=True), \
                mock.patch("os.path.isdir", return_value=False), self.assertRaises(ui.DisplayError):
            ui.require_display()


class StandInTests(unittest.TestCase):
    def test_display_without_x_answers_like_a_display_without_gamescope(self):
        with mock.patch.dict(os.environ, {"DISPLAY": ":99"}, clear=True):
            gs = standalone.StandaloneDisplay()
        self.assertIsNone(gs.get("GAMESCOPE_FOCUSABLE_APPS"))
        self.assertEqual(gs.focused_app(), HOME_APPID)
        self.assertEqual(gs.focusable_apps(), [HOME_APPID])
        self.assertEqual(gs.root_size(), gs.game_root_size())
        self.assertEqual(gs.game_display(), ":99")
        self.assertFalse(gs.hdr_output_active())

    def test_focus_reports_what_was_asked(self):
        focus, seen = standalone.StandaloneFocus(), []
        focus.on_change(lambda: seen.append((focus.foreground, focus.overlay_mode)))
        focus.overlay("active")
        focus.set_foreground(None)
        self.assertEqual(seen, [(None, "active"), (None, "active")])

    def test_overlay_is_mapped_only_while_it_is_used(self):
        calls = []
        focus = standalone.StandaloneFocus()
        focus.attach_windows(lambda role, visible, take_input: calls.append((role, visible, take_input)))
        focus.overlay("active")
        focus.overlay("passive")
        focus.overlay("hidden")
        self.assertEqual(calls, [("overlay", True, True), ("overlay", True, True), ("overlay", False, True)])

    def test_the_notification_window_never_takes_input_and_leaves_home_the_keyboard(self):
        calls = []
        focus = standalone.StandaloneFocus()
        focus.attach_windows(lambda role, visible, take_input: calls.append((role, visible, take_input)))
        focus.toast_visible(True)
        self.assertEqual(calls, [("toast", True, False), ("home", True, True)])
        calls.clear()
        focus.toast_visible(False)
        self.assertEqual(calls, [("toast", False, False)])

    def test_no_app_starts(self):
        apps = standalone.NoApps()
        self.assertEqual(apps.running(), [])
        with self.assertRaises(LaunchError):
            apps.launch(object())


def public(cls):
    return {n for n in dir(cls) if not n.startswith("_") and callable(getattr(cls, n))}


class NoControlCenterTests(unittest.TestCase):
    """The installer has no Control Center, no power menu and no screenshots: every PS event is ignored in installer mode."""

    def _on_ps(self, mode, kind):
        import types
        from couch import shell
        calls = []
        fake = types.SimpleNamespace(ending=False, rpc=types.SimpleNamespace(emit=lambda *a, **k: calls.append(("emit",) + a)),
                                     _ps_short=lambda: calls.append("short"), _ps_long=lambda: calls.append("long"),
                                     _ps_options=lambda p: calls.append("options"), capture=lambda k: calls.append("capture"))
        with mock.patch.dict(os.environ, {"COUCH_MODE": mode}, clear=True):
            shell.Shell.on_ps(fake, kind)
        return calls

    def test_nothing_happens_in_the_installer(self):
        for kind in ("short", "long", "options", "create"):
            self.assertEqual(self._on_ps("osinstall", kind), [], kind)

    def test_the_console_still_opens_it(self):
        self.assertIn("short", self._on_ps("steamos", "short"))


class ParityTests(unittest.TestCase):
    """The installer's stand-ins must answer everything Home asks of the real services: a missing method (fade_blur once was) is an
    AttributeError in the middle of closing the on-screen keyboard, and the screen is stuck behind it."""

    def test_focus_has_every_public_method_of_the_real_focus_manager(self):
        try:
            from couch.gs.focus import FocusManager
        except ImportError:
            self.skipTest("no GLib here")
        self.assertEqual(sorted(public(FocusManager) - public(standalone.StandaloneFocus)), [])

    def test_display_has_every_method_of_the_gamescope_interface(self):
        from couch import interfaces
        self.assertEqual(sorted(public(interfaces.Gamescope) - public(standalone.StandaloneDisplay)), [])

    def test_apps_have_every_method_of_the_app_manager_interface(self):
        from couch import interfaces
        self.assertEqual(sorted(public(interfaces.AppManager) - public(standalone.NoApps)), [])


class SplashTests(unittest.TestCase):
    def test_layout_matches_the_plymouth_theme(self):
        spot = splash.layout(1920, 1080, (1000, 300))
        self.assertEqual(spot["scale"], 1.0)
        self.assertEqual(spot["logo"], (460.0, 390.0))
        self.assertEqual(spot["bar"], (720.0, 390.0 + 300 + splash.BAR_GAP))

    def test_layout_scales_to_the_smaller_side(self):
        spot = splash.layout(3840, 1080, (1000, 300))
        self.assertEqual(spot["scale"], 1.0)
        spot = splash.layout(960, 540, (1000, 300))
        self.assertEqual(spot["scale"], 0.5)

    def test_the_bar_repeats_every_1400_ms(self):
        self.assertEqual(splash.frame_index(0.0), 0)
        self.assertEqual(splash.frame_index(0.02), 1)
        self.assertEqual(splash.frame_index(1.4), 0)
        self.assertEqual(splash.frame_index(1.399), splash.FRAMES - 1)


if __name__ == "__main__":
    unittest.main()
