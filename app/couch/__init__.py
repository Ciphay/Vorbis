"""couch - console interface for Game Mode, branded "Vorbis OS" outwardly (since 2026-10-19; the name
lives in PRODUCT, internally everything is still called couch). Blueprint: docs/ARCHITECTURE.md."""
import os

HOME_APPID = 0x7F000001          # app ID of the Home window (E3)
APP_ID_BASE = 0x7F100000         # launched apps: APP_ID_BASE + n


def _version() -> str:
    here = os.path.dirname(os.path.realpath(__file__))
    for rel in ("../../VERSION", "../VERSION"):
        try:
            with open(os.path.join(here, rel), encoding="utf-8") as f:
                return f.read().strip()
        except OSError:
            continue
    return "0"


VERSION = _version()

PRODUCT = "Vorbis OS"           # name in the UI (request 2026-10-19: "Rename couch to Vorbis OS")

# E104: app identifier towards GTK and the sound system, one constant for everything (placeholder until the
# final decision, blueprint E103 question 10).
APP_ID = "io.github.ciphay.vorbis.Launcher"
