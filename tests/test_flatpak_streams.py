"""Sound of a Flatpak app is told apart by the app id of the portal (the sandbox hides its process numbers)."""
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

from couch.settings.backends import pipewire as pw  # noqa: E402


def dump(app_id, pid=141, serial=458, mute=False, volume=1.0):
    return json.dumps([
        {"id": 92, "type": "PipeWire:Interface:Client", "info": {"props": {
            "application.name": "VacuumTube", "application.process.id": pid, "pipewire.sec.pid": 1148,
            "pipewire.access.portal.app_id": app_id}}},
        {"id": 458, "type": "PipeWire:Interface:Node", "info": {"props": {
            "media.class": "Stream/Output/Audio", "client.id": 92, "object.serial": serial,
            "application.name": "VacuumTube"}, "params": {"Props": [{"mute": mute, "channelVolumes": [volume ** 3, volume ** 3]}]}}},
    ])


class FlatpakStreamsTest(unittest.TestCase):
    def test_stream_carries_the_portal_app_id(self):
        streams = pw.parse_pw_dump(dump("rocks.shy.VacuumTube"))["app_streams"]
        self.assertEqual(len(streams), 1)
        self.assertEqual(streams[0]["flatpak"], "rocks.shy.VacuumTube")
        self.assertEqual(streams[0]["serial"], "458")

    def test_a_native_stream_has_no_app_id(self):
        streams = pw.parse_pw_dump(dump(""))["app_streams"]
        self.assertEqual(streams[0]["flatpak"], "")

    def test_mute_by_command_line_text(self):
        from couch.settings.audio import AudioService
        calls = []
        audio = AudioService.__new__(AudioService)
        audio.state = lambda fresh=False: pw.parse_pw_dump(dump("rocks.shy.VacuumTube"))
        audio._write = lambda cmd, msg: calls.append(cmd)
        got = audio.mute_streams_of({999}, "flatpak run --socket=x11 rocks.shy.VacuumTube --fullscreen")
        self.assertEqual(got, ["458"])
        self.assertEqual(calls[0][-2:], ["458", "1"])
        calls.clear()
        self.assertEqual(audio.mute_streams_of({999}, "flatpak run io.vacuumflix.Vacuumflix"), [])
        self.assertEqual(calls, [])


    def test_the_stream_carries_its_volume(self):
        streams = pw.parse_pw_dump(dump("", volume=0.5))["app_streams"]
        self.assertAlmostEqual(streams[0]["volume"], 0.5, places=2)

    def _audio(self, **kw):
        from couch.settings.audio import AudioService
        calls = []
        audio = AudioService.__new__(AudioService)
        audio.state = lambda fresh=False: pw.parse_pw_dump(dump("rocks.shy.VacuumTube", **kw))
        audio._write = lambda cmd, msg: calls.append(cmd)
        return audio, calls

    def test_restoring_the_front_app_unmutes_and_sets_full_volume_even_if_we_did_not_mute_it(self):
        audio, calls = self._audio(mute=True, volume=0.4)
        got = audio.restore_streams_of({999}, "flatpak run rocks.shy.VacuumTube")
        self.assertEqual(got, ["458"])
        self.assertIn(["pactl", "set-sink-input-mute", "458", "0"], calls)
        self.assertIn(["pactl", "set-sink-input-volume", "458", "100%"], calls)

    def test_a_quiet_but_not_muted_stream_is_raised_to_full_volume(self):
        audio, calls = self._audio(mute=False, volume=0.4)
        self.assertEqual(audio.restore_streams_of({999}, "rocks.shy.VacuumTube"), ["458"])
        self.assertIn(["pactl", "set-sink-input-volume", "458", "100%"], calls)

    def test_a_stream_that_is_already_open_and_full_is_left_alone(self):
        audio, calls = self._audio(mute=False, volume=1.0)
        self.assertEqual(audio.restore_streams_of({999}, "rocks.shy.VacuumTube"), [])
        self.assertEqual(calls, [])

    def test_a_stream_of_another_app_is_not_touched(self):
        audio, calls = self._audio(mute=True, volume=0.2)
        self.assertEqual(audio.restore_streams_of({999}, "flatpak run io.other.App"), [])
        self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
