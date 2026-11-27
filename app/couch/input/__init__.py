"""Input: reading gamepads (evdev, handle only while an app is running, E56), PS button, mouse mode
and typing via XTEST.

    ds_codes      codes, ranges, device role detection
    padlogic      dead zone, repeat, PS button, state, keys for the UI (pure logic)
    padreader     PadManager and the real backend (python-evdev, pyudev)
    fakepad       dummy backend for tests and check mode
    padmouse      the pad as mouse/keyboard, XTEST sink
    xtest         type text and keys via XTEST
    dualsense_fx  rumble, light bar, battery
    service       InputService (contract from interfaces.py), GLib integration

Deliberately no imports here: `import couch.input` must not load GLib, X or evdev.
"""
