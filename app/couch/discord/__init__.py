"""Discord in the background (E139, request 2026-10-29: "Could Discord be built into the pc5 launcher? As messages with
friends, voice chat etc. like on the PS5, just as Discord in the background?" - "Yes, but Discord should stay optional and
be possible to turn off").

Only ways that Discord itself offers (terms of use): the official client as Flatpak com.discordapp.Discord,
its local RPC interface for "Playing now" (ipc.py), reading the desktop notifications on the session bus
(notes.py) and key presses for key bindings that the user sets in Discord itself. No unofficial API, no
user token, no bot, no modified or foreign client.

Default off: without discord.enabled nothing of it starts, observes or shows anything (wiring_discord.py).

This module: fixed values and small checks, without GTK and without processes.
"""
from __future__ import annotations

import re

FLATPAK = "com.discordapp.Discord"
ENTRY_ID = "app:discord"
TITLE = "Discord"

# Defaults of the own keys (E22; the table in config.py lists them as well)
DEFAULTS = {
    "discord.enabled": False,           # use Discord (everything else only works with it)
    "discord.autostart": True,          # start in the background with the session
    "discord.notify": True,             # messages from Discord as a Vorbis OS notification
    "discord.presence": True,           # "Playing now ..." via the local RPC interface
    "discord.app_id": "",               # Application ID from the Developer Portal; empty = no display
}

# Background start: Discord does not create its window at all (otherwise its own autostart switch)
BACKGROUND_ARGS = ("--start-minimized",)

# Key bindings that the user enters in Discord under Settings > System > Custom Hotkeys (Discord 1.0.167). Ctrl+Shift+Alt with F11/F12:
# does not put any game or program on its own; with Shift the F key also never delivers the "switch
# console" key (Ctrl+Alt+F11 would give XF86Switch_VT_11 in the XKB layout). Names as in input/xtest.KEYCODES.
KEYS = {
    "mute": ("Control_L", "Shift_L", "Alt_L", "F11"),       # Discord: "Toggle microphone on/off" (TOGGLE_MUTE)
    "deafen": ("Control_L", "Shift_L", "Alt_L", "F12"),     # Discord: "Toggle input and output" (TOGGLE_DEAFEN)
}
KEY_LABELS = {"mute": "Ctrl+Shift+Alt+F11", "deafen": "Ctrl+Shift+Alt+F12"}

# Application ID (snowflake): 17 to 20 digits
_APP_ID = re.compile(r"[0-9]{17,20}")


def clean_app_id(value) -> str:
    """Application ID without spaces; "" if empty. ValueError for anything that is not one."""
    text = re.sub(r"\s+", "", value) if isinstance(value, str) else ""
    if not text:
        return ""
    if not _APP_ID.fullmatch(text):
        raise ValueError(text)
    return text


def app_id_of(config) -> str:
    """The stored Application ID, only if it is valid (otherwise "": no display)."""
    try:
        return clean_app_id(config.get("discord.app_id", ""))
    except (ValueError, AttributeError):
        return ""


def enabled(config) -> bool:
    try:
        return config.get("discord.enabled", False) is True
    except AttributeError:
        return False


def flag(config, key: str) -> bool:
    """A sub-switch (autostart, notify, presence): only with discord.enabled, otherwise always off."""
    if not enabled(config):
        return False
    value = config.get(key, DEFAULTS[key])
    return value if isinstance(value, bool) else DEFAULTS[key]
