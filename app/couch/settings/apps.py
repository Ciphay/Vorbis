"""Settings > Apps (E141, E143): bring hidden apps back, start Claude Code with Vorbis OS, Discord.

Request 2026-10-30: "Yes" to "Should apps be hideable? ... a way back, e.g. 'Hidden apps' in the
settings" and "Build a switch so claude code starts after a restart and loads the last conversation".
A section of its own, like the "Apps" tab in Home (E140): both concern apps, not games and not the
look of Home. It sits below "Updates" so that "Updates" stays directly under "Games" as in E133.
E143 (request 2026-10-30, "Yes" to "Should Discord and Claude Code move entirely into the 'Apps' section?" and "Should
turning on the Claude switch start Claude Code right away?"): Discord moves here from Games > Discord (page
and row ids are now apps.discord.*), and turning the switch on starts Claude Code immediately if it is not already running.

  apps                Main page: "Hidden apps" (count as state), "Start Claude Code with Vorbis OS"
                      (claude.autostart, default off; only if the Claude Code tile exists), "Discord" (on/off)
  apps.hidden         one row per hidden app with "Show again" (subline: its tab in Home); without
                      hidden apps a hint row
  apps.discord        (E139) only with the "discord" part (deps.extra["late"]("discord_part"), wiring_discord.DiscordPart:
                      status(), open()). Switch "Use Discord" (discord.enabled, default off), below it only when
                      on: state, "Install Discord" (opens the Apps step of the setup with only
                      Discord, same Flatpak path), "Open Discord", background start, notifications, "Now playing"
                      with Application ID and the keys the user binds in Discord. What the switches do is done by the
                      part itself (it watches the discord.* keys).

What the core plugs in (deps.extra, optional):
    "late"("apps_part")  wiring_apps.AppsPart: hidden_apps() -> [{id, title, row}], show_app(id) -> title
                         (raises SettingsError or KeyError if the app no longer exists), start_claude() ->
                         "started" | "running" | "missing" (E143)
    "late"("discord_part") wiring_discord.DiscordPart (E139)
    "has_entry"(id)      Does the tile exist? Without "app:claude" the switch is omitted

Hiding itself happens in each tile's options menu under "Apps" and "Media" (lib.hide or home.setHidden for
"Files" and the media gallery). Hidden only means: no tile in Home and no "recently opened" card in the
Control Center; installation, data and all other paths (settings, Control Center, a running app) remain.
"""
from __future__ import annotations

import logging

from .rows import AREA_ORDER, Page, SettingsError, action, info, late_part, link, message_of, text, toggle

log = logging.getLogger("couch.settings.apps")

AREA_ID = "apps"
PAGE_HIDDEN = "apps.hidden"
ROW_SHOW = "apps.hidden.show:"
ROW_CLAUDE = "apps.claude.autostart"
CLAUDE_ID = "app:claude"
PAGE_DISCORD = "apps.discord"

# Discord (E139): row -> key (defaults in couch.discord.DEFAULTS)
DISCORD_TOGGLES = {
    "apps.discord.enabled": "discord.enabled",
    "apps.discord.autostart": "discord.autostart",
    "apps.discord.notify": "discord.notify",
    "apps.discord.presence": "discord.presence",
}
ROW_DISCORD_APP_ID = "apps.discord.app_id"
ROW_DISCORD_INSTALL = "apps.discord.install"
ROW_DISCORD_OPEN = "apps.discord.open"
DISCORD_BAD_ID = "The Application ID has 17 to 20 digits."
DISCORD_PORTAL = "discord.com/developers/applications"

DEFAULTS = {
    "claude.autostart": False,     # E141: Claude Code in the background after start, launch mode "continue"
}
ROW_LABELS = {"apps": "Apps", "media": "Media", "games": "Games"}
CLAUDE_HINT = ("Every time the Vorbis OS starts, including after the computer restarts, Claude Code starts in the "
               "background and loads the last conversation, like “Continue”. Turning this on starts it right away."
               " The Claude Code tile or its card in the Control Center brings it to the front.")
CLAUDE_STARTED = "Claude Code is starting in the background and loading the last conversation."
CLAUDE_RUNNING = "Claude Code is already running. From the next start on, it starts with the Vorbis OS."
HIDDEN_HINT = "Apps you hid in the options menu of a tile under Apps or Media. This is where you bring them back."
NONE_HINT = "To hide an app, use the options menu (Options button) of any tile under Apps and Media."


class AppsArea:
    id = AREA_ID
    label = "Apps"
    icon = "apps"
    order = AREA_ORDER.get(AREA_ID, 57)

    def __init__(self, deps):
        self.deps = deps
        self.config = deps.config
        self.extra = getattr(deps, "extra", None) or {}

    # --- Contract -------------------------------------------------------------------------

    def pages(self) -> list[str]:
        return [AREA_ID, PAGE_HIDDEN] + ([PAGE_DISCORD] if self._discord_part() is not None else [])

    def page(self, page_id: str) -> Page:
        if page_id == AREA_ID:
            return Page(AREA_ID, self.label, self._main_rows())
        if page_id == PAGE_HIDDEN:
            return Page(PAGE_HIDDEN, "Hidden apps", self._hidden_rows())
        if page_id == PAGE_DISCORD and self._discord_part() is not None:
            return Page(PAGE_DISCORD, "Discord", self._discord_rows())
        raise KeyError(page_id)

    def set(self, row_id: str, value):
        if row_id == ROW_CLAUDE:
            if not self._has(CLAUDE_ID):
                raise SettingsError("Claude Code is not installed.")
            self.config.set("claude.autostart", bool(value))
            return self._start_claude() if value else None
        if row_id in DISCORD_TOGGLES or row_id == ROW_DISCORD_APP_ID:
            return self._set_discord(row_id, value)
        raise SettingsError("This setting can't be changed.")

    def action(self, row_id: str, value=None):
        if row_id.startswith(ROW_SHOW):
            return self._show(row_id[len(ROW_SHOW):])
        if row_id in (ROW_DISCORD_INSTALL, ROW_DISCORD_OPEN):
            return self._discord_action(row_id)
        raise SettingsError("This action doesn't exist.")

    # --- Rows --------------------------------------------------------------------------

    def _part(self):
        """E141: the "apps" part (wiring_apps.AppsPart), late-bound; None without it."""
        return late_part(self.extra, "apps_part", log)

    def _discord_part(self):
        """E139/E143: the "discord" part (wiring_discord.DiscordPart), late-bound; None without it."""
        return late_part(self.extra, "discord_part", log)

    def _has(self, entry_id: str) -> bool:
        fn = self.extra.get("has_entry")
        if not callable(fn):
            return False
        try:
            return bool(fn(entry_id))
        except Exception:  # noqa: BLE001
            log.exception("has_entry")
            return False

    def _start_claude(self) -> dict | None:
        """E143: turning on starts Claude Code right away (as after a Vorbis OS start) if it is not running."""
        part = self._part()
        fn = getattr(part, "start_claude", None)
        if not callable(fn):
            return None
        try:
            how = fn()
        except Exception:  # noqa: BLE001 (the switch applies from the next start anyway)
            log.exception("start_claude()")
            return None
        if how == "started":
            return {"message": CLAUDE_STARTED}
        if how == "running":
            return {"message": CLAUDE_RUNNING}
        return None

    def _hidden(self) -> list[dict]:
        part = self._part()
        fn = getattr(part, "hidden_apps", None)
        if not callable(fn):
            return []
        try:
            items = fn() or []
        except Exception:  # noqa: BLE001 (display only)
            log.exception("hidden_apps()")
            return []
        return [i for i in items if isinstance(i, dict) and i.get("id")]

    def _main_rows(self) -> list:
        hidden = self._hidden()
        rows = [link(PAGE_HIDDEN, "Hidden apps", PAGE_HIDDEN, note=str(len(hidden)) if hidden else "None",
                     hint=HIDDEN_HINT)]
        if self._has(CLAUDE_ID):
            rows.append(toggle(ROW_CLAUDE, "Start Claude Code with the Vorbis OS",
                               self.config.get("claude.autostart", DEFAULTS["claude.autostart"]) is True,
                               default=DEFAULTS["claude.autostart"], hint=CLAUDE_HINT))
        if self._discord_part() is not None:
            from .. import discord
            rows.append(link(PAGE_DISCORD, "Discord", PAGE_DISCORD, note="On" if discord.enabled(self.config) else "Off"))
        return rows

    def _hidden_rows(self) -> list:
        items = self._hidden()
        if not items:
            return [info("apps.hidden.none", "No hidden apps.", enabled=False, hint=NONE_HINT)]
        return [action(ROW_SHOW + str(i["id"]), str(i.get("title") or i["id"]), value="Show again",
                       note=ROW_LABELS.get(str(i.get("row") or ""), ""))
                for i in items]

    def _show(self, entry_id: str) -> dict:
        part = self._part()
        fn = getattr(part, "show_app", None)
        if not callable(fn):
            raise SettingsError("That's not available right now.")
        try:
            title = fn(entry_id)
        except SettingsError:
            raise
        except KeyError:
            raise SettingsError("This app no longer exists.") from None
        except Exception as e:  # noqa: BLE001
            raise SettingsError(message_of(e) or "The app couldn't be shown again.") from e
        return {"message": "“%s” is shown again." % (title or entry_id), "refresh": True}

    # --- Discord (E139) -------------------------------------------------------------------

    def _discord_status(self) -> dict:
        part = self._discord_part()
        try:
            st = part.status() if part is not None else None
        except Exception:  # noqa: BLE001 - display only
            log.exception("discord_part.status()")
            st = None
        return st if isinstance(st, dict) else {}

    def _discord_rows(self) -> list:
        from .. import discord
        cfg = self.config
        on = discord.enabled(cfg)
        rows = [toggle("apps.discord.enabled", "Use Discord", on, default=False,
                       hint="The official Discord client runs in the Vorbis OS: as a tile under Apps, with an icon"
                            " in the Control Center and its messages as notifications. Off: none of this runs or "
                            "appears; a Discord the Vorbis OS started is closed cleanly.")]
        if not on:
            return rows
        st = self._discord_status()
        installed = bool(st.get("installed"))
        if not installed:
            value = "Not installed"
        elif st.get("running"):
            value = "Running in the background" if st.get("background") and not st.get("front") else "Running"
        else:
            value = "Ready"
        rows.append(info("apps.discord.status", "Discord", value))
        if not installed:
            size = st.get("size_mb")
            rows.append(action(ROW_DISCORD_INSTALL, "Install Discord",
                               hint="From Flathub into your user installation, like the apps of the setup%s. "
                                    "Afterwards you sign in to Discord itself." % (
                                        " (about %d MB)" % size if isinstance(size, int) and size > 0 else "")))
        else:
            rows.append(action(ROW_DISCORD_OPEN, "Open Discord",
                               hint="Brings Discord to the front. The controller is the mouse there; press the PS "
                                    "button to come back, Discord keeps running."))
        rows.append(toggle("apps.discord.autostart", "Start in the background with the session",
                           discord.flag(cfg, "discord.autostart"), default=True,
                           hint="Discord starts invisibly after the Vorbis OS and stays on for messages and voice "
                                "chat, even while a game is running. It is never paused."))
        notes = str(st.get("notes") or "")
        rows.append(toggle("apps.discord.notify", "Messages as notifications",
                           discord.flag(cfg, "discord.notify"), default=True,
                           note="Not available" if notes == "failed" else "",
                           hint="What Discord reports as a notification appears at the top right like any Vorbis "
                                "OS notification (Settings › Notifications applies). Vorbis OS only listens in for"
                                " this."))
        app_id = discord.app_id_of(cfg)
        rows.append(toggle("apps.discord.presence", "Show what you're playing",
                           discord.flag(cfg, "discord.presence"), default=True,
                           note="" if app_id else "No Application ID",
                           hint="Your friends see in Discord which game you're playing and since when. Needs the "
                                "Application ID below."))
        rows.append(text(ROW_DISCORD_APP_ID, "Application ID", app_id, note="" if app_id else "Missing", learn=False,
                         hint="Create a free application “Vorbis OS” in the Discord Developer Portal (%s) and "
                              "enter its Application ID: 17 to 20 digits, not a secret. Empty: nothing is shown." % DISCORD_PORTAL))
        # The keys per row (= discord.KEY_LABELS, test); three short rows instead of a paragraph, which the page cuts off after
        # three lines
        rows.append(info("apps.discord.keys.mute", "“Toggle Mute”", discord.KEY_LABELS["mute"],
                         hint="Add it in Discord under Settings › System › Custom Hotkeys › “Add Hotkey”. The "
                              "Control Center sends it with “Mute/unmute microphone in Discord”."))
        rows.append(info("apps.discord.keys.deafen", "“Toggle Deafen”", discord.KEY_LABELS["deafen"],
                         hint="Add this one in Discord too. The Control Center sends it with “Deafen/undeafen in "
                              "Discord” while a game or app is in front."))
        rows.append(info("apps.discord.keys.howto", "Set the keys without a keyboard", "",
                         hint="Start recording the keybind in Discord, press PS and pick the matching line under "
                              "“Discord” in the Control Center."))
        return rows

    def _set_discord(self, row_id: str, value) -> dict:
        from .. import discord
        if row_id == ROW_DISCORD_APP_ID:
            if value is not None and not isinstance(value, str):
                raise SettingsError(DISCORD_BAD_ID)
            try:
                cid = discord.clean_app_id(value or "")
            except ValueError:
                raise SettingsError(DISCORD_BAD_ID) from None
            self.config.set("discord.app_id", cid)
            return {"message": "Application ID saved." if cid else "Application ID removed.", "refresh": True}
        on = bool(value)
        if row_id != "apps.discord.enabled" and not discord.enabled(self.config):
            raise SettingsError("Turn on “Use Discord” first.")
        before = self._discord_status() if row_id == "apps.discord.enabled" and not on else {}
        self.config.set(DISCORD_TOGGLES[row_id], on)
        if row_id == "apps.discord.enabled":
            if not on and before.get("running") and before.get("own", True):
                return {"message": "Discord is being closed.", "refresh": True}
            if on and not self._discord_status().get("installed"):
                return {"message": "Discord isn't installed yet. “Install Discord” downloads it from Flathub.",
                        "refresh": True}
        return {"refresh": True}

    def _discord_action(self, row_id: str) -> dict:
        from .. import discord
        if not discord.enabled(self.config):
            raise SettingsError("Turn on “Use Discord” first.")
        st = self._discord_status()
        if row_id == ROW_DISCORD_INSTALL:
            if st.get("installed"):
                return {"message": "Discord is already installed.", "refresh": True}
            # same path as "Install" on a missing app tile (E105): Apps step with only Discord
            return {"ui": "setup-apps", "params": {"from": "settings", "only": "discord"}}
        part = self._discord_part()
        if part is None or not st.get("installed"):
            raise SettingsError("Discord isn't installed.")
        try:
            part.open()
        except SettingsError:
            raise
        except Exception as e:  # noqa: BLE001
            raise SettingsError(message_of(e) or "Discord can't be opened right now.") from e
        return {}


def make_area(deps) -> AppsArea:
    return AppsArea(deps)
