"""An app that is not in front is silent; the one in front gets its sound back; a voice chat is never muted."""
import os
import sys
import unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

from couch import wiring_settings as ws  # noqa: E402


class Audio:
    def __init__(self):
        self.muted, self.unmuted, self.pids = [], [], []
        self.restored_pids, self.restored = [], []

    def mute_streams_of(self, pids, text=""):
        self.pids.append(set(pids))
        serial = "s%d" % min(pids)
        if serial in self.muted:
            return []
        self.muted.append(serial)
        return [serial]

    def restore_streams_of(self, pids, text=""):
        self.restored_pids.append(set(pids))
        return ["r%d" % min(pids)]

    def restore_streams(self, serials):
        self.restored += list(serials)
        self.muted = [m for m in self.muted if m not in serials]

    def unmute_streams(self, serials):
        self.unmuted += list(serials)
        self.muted = [m for m in self.muted if m not in serials]


def run(front, requested=None, apps=(("steam:1", 11, 100), ("app:desktop", 12, 200)), state=None, audio=None, env=None):
    audio = audio or Audio()
    state = state or SimpleNamespace(bg_muted={}, bg_pending=False, bg_last=None,
                                     audio_lane=SimpleNamespace(submit=lambda fn, *a: fn(*a)))
    running = [SimpleNamespace(entry_id=e, app_id=a, exited=False, reaper_pid=r) for e, a, r in apps]
    wiring = SimpleNamespace(audio=audio, app=SimpleNamespace(
        focus=SimpleNamespace(foreground=front, requested=requested),
        procs=SimpleNamespace(running=lambda: running, pids_of=lambda r: {r.reaper_pid, r.reaper_pid + 1})))
    real = ws.part
    ws.part = lambda w: state
    try:
        ws.mute_background(wiring)
    finally:
        ws.part = real
    return audio, state


class BackgroundMuteTests(unittest.TestCase):
    def test_everything_but_the_front_app_is_muted(self):
        audio, state = run(front=11)
        self.assertEqual(audio.muted, ["s200"], "the desktop in the background is silent")
        self.assertEqual(state.bg_muted, {12: ["s200"]})

    def test_home_in_front_mutes_every_app(self):
        audio, _ = run(front=None)
        self.assertEqual(sorted(audio.muted), ["s100", "s200"])

    def test_the_front_app_gets_its_sound_back(self):
        audio = Audio()
        _, state = run(front=11, audio=audio)
        audio2, state = run(front=12, state=state, audio=audio)
        self.assertIn("s200", audio.restored, "its streams are opened again, at full volume (restore_streams, no longer plain unmute)")
        self.assertIn("s100", audio.muted)

    def test_the_front_app_is_always_unmuted_at_full_volume_even_if_it_was_muted_before_we_met_it(self):
        audio, state = run(front=11)
        self.assertEqual(audio.restored_pids, [{100, 101}], "only the app in front is restored, not the one behind")

    def test_nothing_is_restored_when_the_home_is_in_front(self):
        audio, _ = run(front=None)
        self.assertEqual(audio.restored_pids, [])

    def test_a_voice_chat_is_left_as_it_is(self):
        audio, _ = run(front=13, apps=(("app:discord", 13, 300),))
        self.assertEqual(audio.restored_pids, [])

    def test_an_app_that_is_about_to_come_to_the_front_is_not_muted(self):
        audio, _ = run(front=None, requested=11)
        self.assertEqual(audio.muted, ["s200"])

    def test_a_voice_chat_is_never_muted(self):
        audio, _ = run(front=11, apps=(("steam:1", 11, 100), ("app:discord", 13, 300)))
        self.assertEqual(audio.muted, [])

    def test_an_app_that_ended_is_forgotten(self):
        _, state = run(front=11)
        state.bg_muted[99] = ["old"]
        run(front=11, state=state)
        self.assertNotIn(99, state.bg_muted)

    def test_it_can_be_switched_off(self):
        os.environ["COUCH_BG_MUTE"] = "0"
        try:
            audio, _ = run(front=11)
        finally:
            del os.environ["COUCH_BG_MUTE"]
        self.assertEqual(audio.muted, [])


class ForeignAudio(Audio):
    """Adds a stream that belongs to no app the console started (the desktop's browser)."""
    def __init__(self):
        super().__init__()
        self.stranger_muted = []

    def state(self, fresh=False):
        return {"app_streams": [{"serial": "900", "pid": 7194, "pids": [7194], "mute": "900" in self.stranger_muted}]}

    def mute_streams_by_serial(self, serials):
        self.stranger_muted += list(serials)
        return list(serials)

    def unmute_streams(self, serials):
        self.stranger_muted = [m for m in self.stranger_muted if m not in serials]
        super().unmute_streams(serials)


class ForeignSoundTests(unittest.TestCase):
    def tearDown(self):
        os.environ.pop("COUCH_WINDOWED", None)

    def test_in_the_game_mode_session_a_stranger_is_silenced_while_the_home_is_in_front(self):
        audio = ForeignAudio()
        run(front=None, audio=audio)
        self.assertEqual(audio.stranger_muted, ["900"])

    def test_in_a_window_on_a_desktop_the_desktops_own_apps_are_left_alone(self):
        os.environ["COUCH_WINDOWED"] = "1"
        audio = ForeignAudio()
        run(front=None, audio=audio)
        self.assertEqual(audio.stranger_muted, [], "the browser of the desktop is not touched")
        self.assertEqual(sorted(audio.muted), ["s100", "s200"], "the apps the console started are still silenced")


class ForeignFrontTests(unittest.TestCase):
    def test_an_unrecognised_app_in_front_gets_its_streams_open_and_at_full_volume(self):
        restored = []
        audio = SimpleNamespace(
            state=lambda fresh=False: {"app_streams": [
                {"serial": "7", "pid": 9999, "pids": [9999], "flatpak": "", "mute": True, "volume": 1.0},
                {"serial": "8", "pid": 9998, "pids": [9998], "flatpak": "", "mute": False, "volume": 0.3},
                {"serial": "9", "pid": 9997, "pids": [9997], "flatpak": "", "mute": False, "volume": 1.0}]},
            restore_streams=lambda serials: restored.extend(serials))
        running = [SimpleNamespace(entry_id="app:x", app_id=11, exited=False, reaper_pid=100)]
        app = SimpleNamespace(procs=SimpleNamespace(running=lambda: running, pids_of=lambda r: {100}))
        state = SimpleNamespace(bg_muted={})
        os.environ.pop("COUCH_WINDOWED", None)
        ws._mute_foreign(SimpleNamespace(), audio, state, app, {11}, {11})
        self.assertEqual(sorted(restored), ["7", "8"])


if __name__ == "__main__":
    unittest.main()


class StreamPidTests(unittest.TestCase):
    def test_a_pulse_client_is_matched_by_the_pid_it_reports_not_by_pipewire_pulse(self):
        import json
        from couch.settings.backends import pipewire as pw
        dump = [{"id": 64, "type": "PipeWire:Interface:Client", "info": {"props": {"pipewire.sec.pid": 1145, "application.process.id": 2865}}},
                {"id": 70, "type": "PipeWire:Interface:Node",
                 "info": {"props": {"media.class": "Stream/Output/Audio", "client.id": 64, "object.serial": 123, "application.name": "Overwatch"},
                          "params": {"Props": [{"mute": False}]}}}]
        stream = pw.parse_pw_dump(json.dumps(dump))["app_streams"][0]
        self.assertEqual(stream["pid"], 2865)
        self.assertEqual(stream["pids"], [2865, 1145])
        self.assertTrue(set(stream["pids"]) & {2511, 2588, 2865}, "the game's tree matches through the pid the app reports")
        self.assertFalse(set(stream["pids"]) & {4093, 4094}, "another app's tree does not match")
