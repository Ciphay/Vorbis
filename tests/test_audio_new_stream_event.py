"""A new sound stream (sink-input) must reach the pass that opens the stream of the app in front. PipeWire remembers "muted" by application name
(module-stream-restore), so the first stream of an app that was silenced before is born muted: if nothing looks at it when it appears, the
app is silent until some other audio event comes (seen with Vacuumflix and VacuumTube, always the first time an app opens)."""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

from couch.settings.audio import AudioService  # noqa: E402


class Sched:
    def __init__(self):
        self.timers = []

    def later(self, seconds, fn):
        self.timers.append((seconds, fn))
        return len(self.timers)

    def cancel(self, handle):
        pass


def service():
    audio = AudioService.__new__(AudioService)
    audio.scheduler = Sched()
    audio._notify_timer = None
    audio.on_change = lambda: None
    audio.invalidated = 0
    audio.invalidate = lambda: setattr(audio, "invalidated", audio.invalidated + 1)
    audio.request_tv = lambda *a, **k: None
    return audio


class NewStreamEventTest(unittest.TestCase):
    def test_a_new_sink_input_schedules_the_change_notification(self):
        a = service()
        a.handle_event("Event 'new' on sink-input #688")
        self.assertEqual(len(a.scheduler.timers), 1, "a new stream must trigger the pass")
        self.assertEqual(a.invalidated, 1, "the cached state must be dropped so the pass sees the new stream")

    def test_a_removed_or_changed_sink_input_does_not(self):
        a = service()
        a.handle_event("Event 'remove' on sink-input #688")
        a.handle_event("Event 'change' on sink-input #688")      # our own mute/volume writes: no loop
        self.assertEqual(a.scheduler.timers, [])

    def test_the_old_events_still_work(self):
        a = service()
        a.handle_event("Event 'change' on sink #114")
        self.assertEqual(len(a.scheduler.timers), 1)


if __name__ == "__main__":
    unittest.main()
