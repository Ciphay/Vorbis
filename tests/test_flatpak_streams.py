"""Sound of a Flatpak app is told apart by the app id of the portal (the sandbox hides its process numbers)."""
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

from couch.settings.backends import pipewire as pw  # noqa: E402


def dump(app_id, pid=141, serial=458, mute=False):
    return json.dumps([
        {"id": 92, "type": "PipeWire:Interface:Client", "info": {"props": {
            "application.name": "VacuumTube", "application.process.id": pid, "pipewire.sec.pid": 1148,
            "pipewire.access.portal.app_id": app_id}}},
        {"id": 458, "type": "PipeWire:Interface:Node", "info": {"props": {
            "media.class": "Stream/Output/Audio", "client.id": 92, "object.serial": serial,
            "application.name": "VacuumTube"}, "params": {"Props": [{"mute": mute}]}}},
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


if __name__ == "__main__":
    unittest.main()
