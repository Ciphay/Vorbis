"""A notification made by a page (the Control Center, the Home) goes to the toast window like every other one: pages keep their own stack, so
two windows drawing notifications put the second one on top of the first (seen with 'Controller disconnected' and 'Accessories')."""
import os
import sys
import unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

from couch import shell  # noqa: E402


def stand_in():
    emitted, shown = [], []
    me = SimpleNamespace(rpc=SimpleNamespace(emit=lambda event, payload, target=None: emitted.append((event, payload))),
                         on_toast=lambda item=None: shown.append(item), _toast_seconds=lambda: 5.0)
    return me, emitted, shown


class UiToastTest(unittest.TestCase):
    def test_a_page_toast_is_emitted_and_keeps_the_layer_up(self):
        me, emitted, shown = stand_in()
        shell.Shell.ui_toast(me, {"title": "Accessories", "body": "ready", "icon": "info", "sound": False, "id": "x1", "junk": 1})
        self.assertEqual(len(emitted), 1)
        event, payload = emitted[0]
        self.assertEqual(event, "toast")
        self.assertEqual({k: payload[k] for k in ("title", "body", "icon", "sound", "id")},
                         {"title": "Accessories", "body": "ready", "icon": "info", "sound": False, "id": "x1"})
        self.assertEqual(payload["seconds"], 5.0)
        self.assertNotIn("junk", payload)
        self.assertEqual(len(shown), 1)

    def test_an_empty_toast_does_nothing(self):
        me, emitted, shown = stand_in()
        shell.Shell.ui_toast(me, {"title": "", "body": ""})
        shell.Shell.ui_toast(me, {})
        self.assertEqual((emitted, shown), ([], []))


if __name__ == "__main__":
    unittest.main()
