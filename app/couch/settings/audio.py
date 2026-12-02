"""The "Ton" (sound) area and the AudioService for the Control Center.

Reading via pw-dump (backends/pipewire.py), writing exclusively via run_write:
    wpctl set-volume --limit 1.0 @DEFAULT_AUDIO_SINK@ 0.60     volume
    wpctl set-mute @DEFAULT_AUDIO_SINK@ 1|0                    mute
    pactl set-card-profile <card> <profile>                    choose the graphics card's HDMI port
    pactl set-default-sink|set-default-source <node.name>      default device
    paplay --device=<sink> --channel-map=… <wav>              test tone
    systemctl --user restart wireplumber                       after changing the controller rule

Controller (E75, request 2026-10-20: "Also build in that the controller's microphone is recognized as
mic input"): Over cable or dongle (GuliKit) the DualSense brings its own sound card. Its
microphone appears in the selection and automatically becomes the input (audio.controller_mic, default off: the GuliKit dongle delivers only silence). Its audio output
(four channels, vibration via sound) is switched off by a WirePlumber rule as long as audio.controller_output is off
(CONTROLLER_RULE): Silent Hill Townfall would otherwise crash in XAudio2.

The TV is found via its EDID name (read at runtime since E143), never via a fixed port number. pactl
set-default-sink also rewrites WirePlumber's remembered default; therefore the supervisor
restores the previous default at session end (finding 14) – nothing is restored here.
So that nothing is lost in the process, the service reports every switch beforehand to on_default_sink
(old default, new default); the wiring records it in <state>/sink-before.
"""
from __future__ import annotations

import logging
import os
import re
import subprocess
import threading
import time

from . import rows as R
from .backends import pipewire
from .rows import AREA_ORDER, Page, SettingsError

log = logging.getLogger("couch.settings.audio")

UI_SOUNDS_DEFAULT = True          # like config.DEFAULTS["audio.ui_sounds"]
UI_VOLUME_DEFAULT = 60            # percent; stored as a fraction 0.6 (config.DEFAULTS["audio.ui_volume"])
# Sound packs of the UI (E58). "vorbis": copy from a Decky package in web/sounds/vorbis; it lacks
# only the error tone, for which the own one applies. If the folder is missing (other machines, the package never, E104),
# it is not offered and "couch" applies.
UI_PACKS = (("vorbis", "Vorbis OS Sounds"), ("couch", "Custom sounds"))   # named that way (request 2026-10-18); no brand names (blueprint, language)
UI_PACK_DEFAULT = "couch"         # E104: like config.DEFAULTS["audio.ui_pack"] (until 2026-10-24 "vorbis")


def ui_packs() -> list:
    """The sound packs available here, as [(id, name)]: "couch" always, any other only if
    its folder web/sounds/<id> is present."""
    from .. import paths
    web = paths.web_dir()
    return [(k, label) for k, label in UI_PACKS
            if k == "couch" or os.path.isdir(os.path.join(web, "sounds", k))]


def ui_pack(config) -> str:
    """The effective sound pack for state.ui.soundPack: the chosen one if it is present here, otherwise "couch"."""
    value = str(config.get("audio.ui_pack", UI_PACK_DEFAULT) or UI_PACK_DEFAULT)
    return value if value in dict(ui_packs()) else "couch"

TV_NAME_RETRY_S = 10.0         # E143: look for the TV's name again at most this often while it is missing


def tv_monitor_name() -> str:
    """Name of the TV from the EDID of the session's connector (drm_modes.tv_connector, E104): the same name
    that PipeWire reports as product_name of the HDMI port (ELD). "" if unknown (no TV, output dark).

    E143: Until then the name of one specific TV was hard-coded here; with any other, Vorbis OS
    Launcher did not find the TV's audio output. Test mode: only COUCH_TEST_TV_MONITOR, never /sys."""
    from .. import paths
    if paths.test_mode():
        return os.environ.get("COUCH_TEST_TV_MONITOR", "")
    from . import drm_modes
    try:
        connector = drm_modes.tv_connector(paths.session_env())
        edid = drm_modes.read_edid(connector) if connector else b""
        return str(drm_modes.parse_edid(edid).get("product_name") or "") if edid else ""
    except Exception:  # noqa: BLE001 (only a name for recognition)
        log.exception("TV name from the EDID")
        return ""


PORT_PREFIX = "port:"          # ID of an output whose sink exists only after a profile change
STEP = 5
TEST_LEFT = "/usr/share/sounds/alsa/Front_Left.wav"
TEST_RIGHT = "/usr/share/sounds/alsa/Front_Right.wav"
_EVENT = re.compile(r"Event '(\w+)' on ([\w-]+) #(\d+)")
CONTROLLER_MIC_LABEL = "Controller microphone"
CONTROLLER_RULE_NAME = "90-vorbis-controller-audio.conf"
CONTROLLER_RULE = """# Vorbis OS: controller sound output off (speakers and vibration over sound). Over USB or a
# dongle, games otherwise send the vibration there as sound; Silent Hill Townfall crashed in
# XAudio2 because of it (2026-10-20). The controller's microphone stays. Switch: Settings › Sound.
monitor.alsa.rules = [
  {
    matches = [
      { node.name = "~alsa_output.usb-Sony_Interactive_Entertainment_DualSense*" }
      { node.name = "~alsa_output.usb-Sony_Interactive_Entertainment_Wireless_Controller*" }
    ]
    actions = {
      update-props = {
        node.disabled = true
      }
    }
  }
]
"""


def controller_rule_path() -> str:
    from .. import paths
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(paths.home(), ".config")
    return os.path.join(base, "wireplumber", "wireplumber.conf.d", CONTROLLER_RULE_NAME)


def _clamp(level) -> int:
    try:
        return max(0, min(100, int(round(float(level)))))
    except (TypeError, ValueError):
        raise SettingsError("Invalid value.") from None


class AudioService:
    """Sound for settings and Control Center. All methods block briefly (pw-dump about
    20 ms, wpctl/pactl about 10 ms) and therefore belong in a thread, not in the main loop.
    """

    def __init__(self, run_read, run_write, config=None, scheduler=None,
                 monitor_name: str | None = None, on_change=None,
                 clock=time.monotonic, sleep=time.sleep, cache_seconds: float = 1.5,
                 on_default_sink=None):
        self.run_read = run_read
        self.run_write = run_write
        self.config = config
        self.scheduler = scheduler
        self._monitor_fixed = monitor_name     # None: from the EDID (tv_monitor_name), otherwise fixed (tests)
        self._monitor_found = ""
        self._monitor_at: float | None = None
        self.on_change = on_change            # fn() after changes from outside (observer, TV chosen)
        self.on_default_sink = on_default_sink  # fn(old, new) BEFORE every switch of the default output
        self._clock = clock
        self._sleep = sleep
        self._ttl = cache_seconds
        self._state: dict | None = None
        self._state_at = 0.0
        self._lock = threading.Lock()
        self._tv_timer = None
        self._tv_tries = 0
        self._notify_timer = None
        self._watch_proc = None
        self._watch_thread = None

    @property
    def monitor_name(self) -> str:
        """Name of the TV (E143): once found, it stays; if missing, retried at most every TV_NAME_RETRY_S."""
        if self._monitor_fixed is not None:
            return self._monitor_fixed
        if not self._monitor_found:
            now = self._clock()
            if self._monitor_at is None or now - self._monitor_at >= TV_NAME_RETRY_S:
                self._monitor_at = now
                self._monitor_found = tv_monitor_name()
        return self._monitor_found

    # --- Reading ---------------------------------------------------------------------------

    def state(self, fresh: bool = False) -> dict:
        """Sound state, at most cache_seconds old. Blocking."""
        with self._lock:
            if not fresh and self._state is not None and self._clock() - self._state_at < self._ttl:
                return self._state
        st = pipewire.read_state(self.run_read)
        with self._lock:
            self._state, self._state_at = st, self._clock()
        return st

    def invalidate(self) -> None:
        with self._lock:
            self._state = None

    def outputs(self, st: dict | None = None) -> list[dict]:
        """[{id, label, active, tv}]: existing sinks and available HDMI ports without a sink."""
        st = st or self.state()
        out, names = [], set()
        monitor = self.monitor_name
        for s in st["sinks"]:
            if s["controller"]:
                continue
            names.add(s["name"])
            tv = bool(monitor) and s["is_hdmi"] and (s["product_name"] or s["nick"]) == monitor
            out.append({"id": s["name"], "label": self._tv_label() if tv else s["label"],
                        "active": bool(s["is_default"]), "tv": tv})
        for p in st["hdmi_ports"]:
            # The card carries only one stereo profile at a time: further displays are listed as
            # ports and get their sink only when selected.
            if p["available"] == "no" or not p["stereo_sink"] or p["stereo_sink"] in names \
                    or not p["product_name"]:
                continue
            tv = bool(monitor) and p["product_name"] == monitor
            out.append({"id": f"{PORT_PREFIX}{p['card']}|{p['port']}",
                        "label": self._tv_label() if tv else str(p["product_name"]),
                        "active": False, "tv": tv})
        out.sort(key=lambda o: (not o["tv"], o["label"].casefold()))
        return out

    def inputs(self, st: dict | None = None) -> list[dict]:
        """Microphones; the controller's under its own name (E75)."""
        st = st or self.state()
        return [{"id": s["name"], "label": CONTROLLER_MIC_LABEL if s["controller"] else s["label"],
                 "active": bool(s["is_default"]), "controller": bool(s["controller"])}
                for s in st["sources"]]

    def prefer_controller_mic(self) -> str | None:
        """If a controller microphone is present and audio.controller_mic is on, it becomes the input. Returns the
        name if a switch was made. If the controller disappears, WirePlumber chooses by itself."""
        if self.config is not None and not self.config.get("audio.controller_mic", False):
            return None
        st = self.state(fresh=True)
        pads = [s for s in st["sources"] if s["controller"]]
        if not pads or any(s["is_default"] for s in pads):
            return None
        name = pads[0]["name"]
        self._write(["pactl", "set-default-source", name], "Couldn't select the controller's microphone.")
        self.invalidate()
        log.info("Controller microphone is now the input: %s", name)
        return name

    def apply_controller_output(self, restart: bool = True) -> bool:
        """Create or remove the WirePlumber rule matching audio.controller_output; True if
        something changed (then restart WirePlumber, the sound drops briefly)."""
        from .. import paths, system
        wanted = bool(self.config.get("audio.controller_output", False)) if self.config is not None else False
        path = controller_rule_path()
        try:
            with open(path, encoding="utf-8") as fh:
                exact = fh.read() == CONTROLLER_RULE
            exists = True
        except OSError:
            exact = exists = False
        if (wanted and not exists) or (not wanted and exact):
            return False
        if paths.test_mode():
            pass                                    # test mode: never touch the user's WirePlumber folder
        elif wanted:
            os.unlink(path)
        else:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            system.write_atomic(path, CONTROLLER_RULE, mode=0o644)
        if restart:
            self._write(["systemctl", "--user", "restart", "wireplumber"], "Couldn't restart the sound service.",
                        timeout=20)
            self.invalidate()
        log.info("Controller audio output %s", "on" if wanted else "off (WirePlumber rule)")
        return True

    def get(self) -> dict:
        """{level: 0..100, muted, sink: id|None, sinks: [{id, label, active}], available}.
        Always shows the actual default sink, not the desired one."""
        st = self.state()
        cur = pipewire.sink_by_name(st, st["default_sink"])
        return {"level": int(round(cur["volume"] * 100)) if cur else 0,
                "muted": bool(cur["mute"]) if cur else False,
                "sink": cur["name"] if cur else None,
                "sinks": [{"id": o["id"], "label": o["label"], "active": o["active"]} for o in self.outputs(st)],
                "available": cur is not None}

    def get_mic(self) -> dict:
        st = self.state()
        cur = pipewire.source_by_name(st, st["default_source"])
        return {"level": int(round(cur["volume"] * 100)) if cur else 0,
                "muted": bool(cur["mute"]) if cur else False,
                "source": cur["name"] if cur else None,
                "sources": self.inputs(st), "available": cur is not None}

    def _tv_label(self) -> str:
        return f"TV ({self.monitor_name})"

    # --- Writing (only via run_write) ----------------------------------------------------

    def _write(self, argv: list[str], failure: str, timeout: float = 10) -> None:
        rc, _out, err = self.run_write(argv, timeout=timeout)
        if rc != 0:
            log.warning("%s: rc=%s %s", " ".join(argv), rc, (err or "").strip())
            raise SettingsError(failure)

    def _patch(self, kind: str, **changes) -> None:
        # Update the remembered state right away: the slider must not jump back until
        # pw-dump shows the new value.
        with self._lock:
            st = self._state
            if not st:
                return
            key = "default_sink" if kind == "sinks" else "default_source"
            for s in st[kind]:
                if s["name"] == st[key]:
                    s.update(changes)

    def set_volume(self, level) -> dict:
        level = _clamp(level)
        self._write(["wpctl", "set-volume", "--limit", "1.0", "@DEFAULT_AUDIO_SINK@", f"{level / 100:.2f}"],
                    "Couldn't change the volume.")
        self._patch("sinks", volume=level / 100)
        return {"level": level}

    def volume_step(self, direction: int) -> dict:
        """direction > 0 louder, < 0 quieter, in steps of 5 (rounded to multiples of five)."""
        cur = self.get()["level"]
        if direction > 0:
            target = (cur // STEP + 1) * STEP
        else:
            target = (-(-cur // STEP) - 1) * STEP
        return self.set_volume(target)

    def set_muted(self, muted: bool) -> dict:
        self._write(["wpctl", "set-mute", "@DEFAULT_AUDIO_SINK@", "1" if muted else "0"],
                    "Couldn't change mute.")
        self._patch("sinks", mute=bool(muted))
        return {"muted": bool(muted)}

    def set_sink(self, sink_id: str, remember: bool = True) -> str:
        """Choose the output device. sink_id comes from outputs(); unknown values are rejected (never
        pass arbitrary text to pactl). remember: keep the choice in the settings.
        Returns the name of the sink."""
        st = self.state(fresh=True)
        choice = next((o for o in self.outputs(st) if o["id"] == sink_id), None)
        if choice is None:
            raise SettingsError("This output device is no longer available.")
        if sink_id.startswith(PORT_PREFIX):
            card, _, port_name = sink_id[len(PORT_PREFIX):].partition("|")
            port = next(p for p in st["hdmi_ports"] if p["card"] == card and p["port"] == port_name)
            name = self._activate_port(port, st["default_sink"])
        else:
            name = sink_id
            self._set_default_sink(name, st["default_sink"])
        if remember and self.config is not None:
            # Empty means: TV as soon as it is present. Another device stays chosen.
            self.config.set("audio.sink", "" if choice["tv"] else name)
        self.invalidate()
        return name

    def _set_default_sink(self, name: str, old) -> None:
        if self.on_default_sink is not None:
            try:
                self.on_default_sink(old, name)     # note it first, then switch
            except Exception:  # noqa: BLE001
                log.exception("Audio output memo")
        self._write(["pactl", "set-default-sink", name], "Couldn't select the output device.")
        self.invalidate()
        self.follow_own_streams(name)

    def follow_own_streams(self, sink: str | None = None) -> int:
        """Move the UI's audio streams (WebKit of Home and overlay) to the output sink, sliders to
        100 % (2026-10-18: they were attached to the USB device that was briefly the default at session start, and
        inherited 0 % stored from "python3"). The volume of the tones is controlled by the page itself
        (audio.ui_volume). Returns the number of streams moved; errors go to the log only."""
        try:
            st = self.state(fresh=True)
        except Exception:  # noqa: BLE001
            log.exception("UI audio streams")
            return 0
        sink = sink or st.get("default_sink")
        done = 0
        for s in st.get("own_streams") or []:
            serial = str(s.get("serial") or "")
            if not serial.isdigit() or not sink:
                continue
            try:
                changed = False
                if s.get("target") != sink:
                    self._write(["pactl", "move-sink-input", serial, sink], "Audio stream can't be moved.")
                    changed = True
                if float(s.get("volume", 1.0)) < 0.99:
                    self._write(["pactl", "set-sink-input-volume", serial, "100%"], "Audio stream can't be adjusted.")
                    changed = True
                if s.get("mute"):
                    self._write(["pactl", "set-sink-input-mute", serial, "0"], "Audio stream can't be adjusted.")
                    changed = True
                done += int(changed)
            except SettingsError as e:
                log.warning("UI audio stream %s: %s", serial, e)
        if done:
            log.info("%d UI audio streams moved to %s", done, sink)
        return done

    def mute_streams_of(self, pids: set[int], text: str = "") -> list[str]:
        """Mutes the audio streams of these processes that are not muted yet (E137: a paused
        game with a heartbeat would otherwise emit a snippet of sound every few seconds). text: the command lines of the app; a Flatpak
        stream whose portal app id appears in it belongs to the app too. Returns their numbers for unmute_streams; errors go to the log only."""
        try:
            st = self.state(fresh=True)
        except Exception:  # noqa: BLE001
            log.exception("Audio streams of an app")
            return []
        done = []
        for s in st.get("app_streams") or []:
            serial = str(s.get("serial") or "")
            mine = bool(set(s.get("pids") or [s.get("pid")]) & pids) or bool(s.get("flatpak") and s["flatpak"] in text)
            if mine and serial.isdigit() and not s.get("mute"):
                try:
                    self._write(["pactl", "set-sink-input-mute", serial, "1"], "Audio stream can't be adjusted.")
                    done.append(serial)
                except SettingsError as e:
                    log.warning("Audio stream %s mute: %s", serial, e)
        return done

    def mute_streams_by_serial(self, serials: list[str]) -> list[str]:
        """Mutes these streams; returns the ones that took."""
        done = []
        for serial in serials:
            try:
                self._write(["pactl", "set-sink-input-mute", serial, "1"], "Audio stream can't be adjusted.")
                done.append(serial)
            except SettingsError as e:
                log.warning("Audio stream %s mute: %s", serial, e)
        return done

    def restore_streams_of(self, pids: set[int], text: str = "") -> list[str]:
        """The app in front: its audio streams are open and at full volume, whoever muted them or turned them down (the user in the desktop
        session, PipeWire remembering it by application name). Only streams that are muted or below 100 % are written, so a pass that finds
        everything right makes no call. Same matching as mute_streams_of. Returns the numbers it changed."""
        try:
            st = self.state(fresh=True)
        except Exception:  # noqa: BLE001
            log.exception("Audio streams of an app")
            return []
        todo = []
        for s in st.get("app_streams") or []:
            serial = str(s.get("serial") or "")
            mine = bool(set(s.get("pids") or [s.get("pid")]) & pids) or bool(s.get("flatpak") and s["flatpak"] in text)
            quiet = float(s.get("volume") if s.get("volume") is not None else 1.0) < 0.995
            if mine and serial.isdigit() and (s.get("mute") or quiet):
                todo.append(serial)
        self.restore_streams(todo)
        return todo

    def restore_streams(self, serials: list[str]) -> None:
        """Open and at full volume; a stream that has disappeared in the meantime is not an error."""
        for serial in serials:
            try:
                self._write(["pactl", "set-sink-input-mute", serial, "0"], "Audio stream can't be adjusted.")
                self._write(["pactl", "set-sink-input-volume", serial, "100%"], "Audio stream can't be adjusted.")
            except SettingsError:
                pass

    def unmute_streams(self, serials: list[str]) -> None:
        """Undoes mute_streams_of; a stream that has disappeared in the meantime is not an error."""
        for serial in serials:
            try:
                self._write(["pactl", "set-sink-input-mute", serial, "0"], "Audio stream can't be adjusted.")
            except SettingsError:
                pass

    def _activate_port(self, port: dict, old=None) -> str:
        if self.on_default_sink is not None:
            try:
                # already before the profile change: it can make the previous sink disappear
                self.on_default_sink(old, port["stereo_sink"])
            except Exception:  # noqa: BLE001
                log.exception("Audio output memo")
        self._write(["pactl", "set-card-profile", port["card"], port["stereo_profile"]],
                    "Couldn't select the output device.")
        # The sink appears only shortly after the profile change; pactl rejects unknown names.
        for _ in range(10):
            if pipewire.sink_by_name(self.state(fresh=True), port["stereo_sink"]):
                break
            self._sleep(0.2)
        self._set_default_sink(port["stereo_sink"], old)
        return port["stereo_sink"]

    def select_tv(self, monitor_name: str | None = None) -> str | None:
        """Make the TV the default output (blocking, a single pass, up to about 2 s).

        Call after session start and after connector events (use request_tv with
        debouncing for that). If the user chose another device in the settings and it is present,
        it stays that way. Returns the name of the sink or None (TV output dark).
        """
        monitor = monitor_name or self.monitor_name
        st = self.state(fresh=True)
        wanted = self.config.get("audio.sink", "") if self.config is not None else ""
        if wanted:
            s = pipewire.sink_by_name(st, wanted)
            if s and not s["controller"]:
                if st["default_sink"] != wanted:
                    self._set_default_sink(wanted, st["default_sink"])
                    self.invalidate()
                else:
                    self.follow_own_streams(wanted)
                return wanted
        port = pipewire.find_monitor_port(st, monitor) if monitor else None    # no guessing without a name (E143)
        if port is None:
            return None
        if pipewire.sink_by_name(st, port["stereo_sink"]) is None:
            name = self._activate_port(port, st["default_sink"])
        else:
            name = port["stereo_sink"]
            if st["default_sink"] != name:
                self._set_default_sink(name, st["default_sink"])
            else:
                self.follow_own_streams(name)       # the default is right, the UI's streams perhaps not
        self.invalidate()
        return name

    def request_tv(self, delay: float = 2.5, retries: int = 4) -> None:
        """select_tv with debouncing: the HDMI path reports itself several times when coming back.
        If the port is not there yet, it is retried up to retries times at the same interval."""
        if self.scheduler is None:
            return
        self._tv_tries = retries
        self._arm_tv(delay)

    def _arm_tv(self, delay: float) -> None:
        if self._tv_timer is not None:
            self.scheduler.cancel(self._tv_timer)
        self._tv_timer = self.scheduler.later(delay, lambda: self.scheduler.background(lambda: self._tv_job(delay)))

    def _tv_job(self, delay: float) -> None:
        self._tv_timer = None
        try:
            name = self.select_tv()
        except SettingsError:
            name = None
        if name is None and self._tv_tries > 0:
            self._tv_tries -= 1
            self._arm_tv(delay)
        elif name is not None and self.on_change:
            self.on_change()

    def set_source(self, source_id: str) -> str:
        st = self.state(fresh=True)
        if not any(s["id"] == source_id for s in self.inputs(st)):
            raise SettingsError("This microphone is no longer available.")
        self._write(["pactl", "set-default-source", source_id], "Couldn't select the microphone.")
        self.invalidate()
        return source_id

    def set_mic_volume(self, level) -> dict:
        level = _clamp(level)
        self._write(["wpctl", "set-volume", "--limit", "1.0", "@DEFAULT_AUDIO_SOURCE@", f"{level / 100:.2f}"],
                    "Couldn't change the microphone level.")
        self._patch("sources", volume=level / 100)
        return {"level": level}

    def set_mic_muted(self, muted: bool) -> dict:
        self._write(["wpctl", "set-mute", "@DEFAULT_AUDIO_SOURCE@", "1" if muted else "0"],
                    "Couldn't mute the microphone.")
        self._patch("sources", mute=bool(muted))
        return {"muted": bool(muted)}

    @staticmethod
    def test_tone_available() -> bool:
        return os.path.isfile(TEST_LEFT) and os.path.isfile(TEST_RIGHT)

    def test_tone(self) -> None:
        """Sound left, then right on the default sink (blocking, about 3 s). Play back unchanged
        loud: WirePlumber remembers the volume per program, a quieter one would stay
        stuck for every later test tone."""
        sink = self.get()["sink"]
        if not sink:
            raise SettingsError("No output device available.")
        for chan, path in (("front-left", TEST_LEFT), ("front-right", TEST_RIGHT)):
            self._write(["paplay", f"--device={sink}", f"--channel-map={chan}", path],
                        "Couldn't play the test sound.", timeout=10)

    # --- Observer (reading): changes from outside ----------------------------------------

    def start_watch(self, popen=subprocess.Popen) -> bool:
        """Starts `pactl subscribe` as its own child and reports changes via on_change;
        new or vanished sinks trigger request_tv. The wiring calls this once at
        start and stop_watch() at the end. Read only."""
        if self._watch_proc is not None:
            return True
        try:
            self._watch_proc = popen(["env", "LC_ALL=C", "pactl", "subscribe"], stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL, text=True)
        except OSError as e:
            log.warning("pactl subscribe does not start: %s", e)
            return False
        self._watch_thread = threading.Thread(target=self._watch_loop, args=(self._watch_proc,), daemon=True)
        self._watch_thread.start()
        return True

    def stop_watch(self) -> None:
        """Stop the observer and cancel pending timers (TV selection, bundled notification):
        after the Home ends, nothing should read or switch any more."""
        proc, self._watch_proc = self._watch_proc, None
        if proc is not None:
            try:
                proc.terminate()      # only our own child, via its Popen object
            except OSError:
                pass
        self._tv_tries = 0
        if self.scheduler is not None:
            for name in ("_tv_timer", "_notify_timer"):
                handle = getattr(self, name)
                setattr(self, name, None)
                if handle is not None:
                    self.scheduler.cancel(handle)

    def watching(self) -> bool:
        """Is the observer running? (Otherwise the wiring re-reads the state regularly.)"""
        proc = self._watch_proc
        try:
            return proc is not None and proc.poll() is None
        except Exception:  # noqa: BLE001
            return False

    def _watch_loop(self, proc) -> None:
        for line in proc.stdout:
            self.handle_event(line)

    def handle_event(self, line: str) -> None:
        """Evaluate one line of `pactl subscribe` (separate so it can be tested without a process)."""
        m = _EVENT.search(line)
        if not m:
            return
        kind, what = m.group(1), m.group(2)
        # A NEW sound stream also counts: the pass that opens the stream of the app in front has to see it (PipeWire gives the first stream
        # of an app that was silenced before back as muted). Not "change" or "remove" of a stream: our own mute and volume writes would loop.
        if what == "sink-input" and kind == "new":
            pass
        elif what not in ("sink", "source", "card", "server"):
            return
        self.invalidate()
        # Sink came/went or card changed (HDMI port gets its ELD): choose the TV
        # again. Ends by itself because select_tv writes nothing once everything is right.
        if what == "card" or (what == "sink" and kind in ("new", "remove")):
            self.request_tv()
        if what == "source" and kind == "new" and self.scheduler is not None:
            self.scheduler.later(1.0, self._controller_mic_job)       # controller plugged in (E75)
        if self.scheduler is not None and self.on_change is not None:
            # Volume keys generate events by the dozen: bundle them.
            if self._notify_timer is not None:
                self.scheduler.cancel(self._notify_timer)
            self._notify_timer = self.scheduler.later(0.3, self._fire_change)

    def _controller_mic_job(self) -> None:
        from .. import system
        system.background(self._safe_prefer_mic)

    def _safe_prefer_mic(self) -> None:
        try:
            if self.prefer_controller_mic():
                self._fire_change()
        except Exception as e:  # noqa: BLE001
            log.warning("Controller microphone: %s", e)

    def _fire_change(self) -> None:
        self._notify_timer = None
        if self.on_change:
            self.on_change()


class AudioArea:
    id = "audio"
    label = "Sound"
    icon = "sound"
    order = AREA_ORDER["audio"]

    def __init__(self, deps):
        self.deps = deps
        shared = deps.extra.get("audio")
        # The wiring can hand in its AudioService so that Control Center and
        # settings use the same cache.
        self.service: AudioService = shared or AudioService(
            deps.run_read, deps.run_write, config=deps.config, scheduler=deps.scheduler,
            on_change=lambda: deps.changed("audio"))

    def pages(self) -> list[str]:
        return ["audio", "audio.mic"]

    def page(self, page_id: str) -> Page:
        if page_id == "audio":
            return Page("audio", "Sound", self._main_rows())
        if page_id == "audio.mic":
            return Page("audio.mic", "Microphone", self._mic_rows())
        raise KeyError(page_id)

    def _main_rows(self) -> list:
        svc = self.service
        st = svc.state()
        if st["error"]:
            return [R.info("audio.error", "The sound service isn't responding.", enabled=False)]
        cur = svc.get()
        outs = svc.outputs(st)
        rows = []
        if outs:
            hint = "" if any(o["tv"] for o in outs) else \
                "The TV appears here once its HDMI port is active."
            rows.append(R.select("audio.output", "Output device", cur["sink"],
                                 [R.option(o["id"], o["label"]) for o in outs], hint=hint))
        else:
            rows.append(R.info("audio.output", "Output device", "No device found", enabled=False))
        ok = cur["available"]
        rows.append(R.slider("audio.volume", "Volume", cur["level"], 0, 100, STEP, "%", enabled=ok))
        rows.append(R.toggle("audio.muted", "Mute", cur["muted"], enabled=ok))
        rows.append(R.info("audio.channels", "Channels", "Stereo",
                           hint="The TV only accepts uncompressed audio in stereo."))
        rows.append(R.toggle("audio.controller_output", "Sound and vibration through the controller",
                             bool(self.deps.config.get("audio.controller_output", False)), default=False,
                             hint="Cable or dongle only. Off: games send no sound and no vibration through the "
                                  "controller's sound card (Silent Hill Townfall crashed with it). The microphone "
                                  "stays. Sound cuts out briefly when switching."))
        if svc.test_tone_available():
            rows.append(R.action("audio.test", "Test audio", enabled=ok,
                                 hint="Plays a sound on the left, then on the right."))
        mic = svc.get_mic()
        cur_mic = next((s["label"] for s in mic["sources"] if s["active"]), "")
        rows.append(R.link("audio.mic-page", "Microphone", "audio.mic",
                           note=cur_mic if mic["sources"] else "No microphone"))
        sounds = bool(self.deps.config.get("audio.ui_sounds", True))
        # default: default value for "Reset to default" (reset to default) (E22: audio.ui_sounds True, audio.ui_volume 0.6)
        rows.append(R.toggle("audio.ui_sounds", "Interface sounds", sounds, default=UI_SOUNDS_DEFAULT))
        rows.append(R.slider("audio.ui_volume", "Sound effects volume", self._ui_volume(), 0, 100, 10, "%",
                             enabled=sounds, default=UI_VOLUME_DEFAULT))
        rows.append(R.select("audio.ui_pack", "Sound pack", ui_pack(self.deps.config),
                             [R.option(k, label) for k, label in ui_packs()], enabled=sounds,
                             default=UI_PACK_DEFAULT))
        return rows

    def _ui_volume(self) -> int:
        # Stored as a fraction 0..1 (this is how the UI reads it); tolerate older percent values.
        raw = self.deps.config.get("audio.ui_volume", 0.6)
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            return 60
        return _clamp(raw * 100 if raw <= 1 else raw)

    def _mic_rows(self) -> list:
        mic = self.service.get_mic()
        if not mic["sources"]:
            return [R.info("audio.input", "Input device", "No microphone found", enabled=False)]
        ok = mic["available"]
        return [
            R.select("audio.input", "Input device", mic["source"],
                     [R.option(s["id"], s["label"]) for s in mic["sources"]]),
            R.toggle("audio.controller_mic", "Prefer controller microphone",
                     bool(self.deps.config.get("audio.controller_mic", False)), default=False,
                     hint="When the controller is connected by USB cable, its microphone automatically becomes the"
                          " input. Over Bluetooth there's no microphone, and some dongles (GuliKit) only deliver "
                          "silence."),
            R.slider("audio.mic-volume", "Microphone level", mic["level"], 0, 100, STEP, "%", enabled=ok),
            R.toggle("audio.mic-muted", "Mute microphone", mic["muted"], enabled=ok),
        ]

    def set(self, row_id: str, value):
        svc = self.service
        if row_id == "audio.output":
            svc.set_sink(str(value))
            return {"refresh": True}
        if row_id == "audio.volume":
            svc.set_volume(value)
            return None
        if row_id == "audio.muted":
            svc.set_muted(bool(value))
            return None
        if row_id == "audio.input":
            svc.set_source(str(value))
            return {"refresh": True}
        if row_id == "audio.mic-volume":
            svc.set_mic_volume(value)
            return None
        if row_id == "audio.mic-muted":
            svc.set_mic_muted(bool(value))
            return None
        if row_id == "audio.controller_mic":
            self.deps.config.set("audio.controller_mic", bool(value))
            if value:
                svc.prefer_controller_mic()
            return {"refresh": True}
        if row_id == "audio.controller_output":
            self.deps.config.set("audio.controller_output", bool(value))
            svc.apply_controller_output()
            return {"refresh": True}
        if row_id == "audio.ui_sounds":
            self.deps.config.set("audio.ui_sounds", bool(value))
            return {"refresh": True}
        if row_id == "audio.ui_volume":
            self.deps.config.set("audio.ui_volume", _clamp(value) / 100)
            return None
        if row_id == "audio.ui_pack":
            if value not in dict(ui_packs()):        # also "vorbis" without its folder (E104)
                raise SettingsError("This sound pack doesn't exist.")
            self.deps.config.set("audio.ui_pack", value)
            return None
        raise SettingsError("This setting doesn't exist.")

    def action(self, row_id: str, value=None):
        if row_id == "audio.test":
            self.service.test_tone()
            return None
        raise SettingsError("This action doesn't exist.")


def make_area(deps) -> AudioArea:
    return AudioArea(deps)
