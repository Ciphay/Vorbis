#!/usr/bin/python3 -I
"""couch supervisor – keeps the Game Mode session alive (blueprint section 3.3).

Runs as a client of the session (started by couch-session) and knows two states:

  HOME   The Home runs as a child. Watched are the ready signal, heartbeat and crashes.
  STEAM  Steam Big Picture runs as a child (handover from the Home or emergency handle). Afterwards
         the Home starts again.

Fallback layers: release "current" -> release "previous" -> Steam. If the supervisor gives up on the Home
for good (backup, emergency switch), it replaces itself with the fallback command
(execvp): the session is then exactly the one from Bazzite.

Standard library only, one poll loop, no threads: this file must run even when
GTK, WebKit or a Python module are missing after a system update. On any error of its
own: stop the Home, then execvp the fallback command. Never end silently or quickly, otherwise
gamescope-session-plus counts a short session.

  supervisor.py             normal run (as a client of the session)
  supervisor.py --status    show state
  supervisor.py --reset     delete backups and failed-start counter
  supervisor.py --selftest  only checks whether everything needed can be loaded (for couch-session)

Return codes of the normal run: 0 = session ended deliberately, 2 = not started in a Game Mode session
(GAMESCOPE_WAYLAND_DISPLAY missing; nothing done), 3 = Gamescope or its X server is
gone (no failed start, no backup), otherwise Steam's return code.

Files: <run>/ready, beat, handover.json, exiting (written by the Home), session.env and
releases-in-use (written by us), control.sock (belongs to the Home); <state>/supervisor.log,
failed-starts, fuse-launcher, fuse-current, last-good, deliberate-exit, sink-before, bt-off-trial
(trial period "Bluetooth off" of the Home), writes.log (check mode only); <config>/disabled
(emergency switch, by hand only), <config>/start-steam (soft choice: the session starts with Steam).

<state>/last-good ("<ID>\n<folder>") names the release whose Home last
became ready in stage current (if it then breaks the crash limit, it is deleted); <run>/releases-in-use the folders from which this session starts a Home (own
release, previous). tools/install-release reads both: previous never points to a release known
to be broken, and cleanup leaves running releases alone (E99).

<run>/exiting ("<code> <pid> <time>") is written by the Home first when it ends deliberately. If
it then hangs while exiting, the supervisor waits COUCH_EXIT_WAIT, then kills it hard and evaluates
the announced code (0 = sign out, 10 = handover to Steam) instead of counting a hang.

Environment variables (default in parentheses; everything can be overridden for tests):
  COUCH_TEST_ROOT=<R>         all locations under <R>; writing system commands are only logged
  COUCH_TEST=1                check mode: no real input devices, never the real Steam
  COUCH_HOME_CMD, COUCH_PREVIOUS_HOME_CMD   command instead of <release>/app/couch-home or previous
  COUCH_FALLBACK_CMD          fallback command (steam -gamepadui -steamos3 -steampal -steamdeck)
  COUCH_STEAM_SHUTDOWN_CMD    quit Steam (steam -shutdown)
  COUCH_READY_TIMEOUT (30)    COUCH_BEAT_MAX_AGE (25)    COUCH_CRASH_WINDOW (600)   COUCH_MAX_FAILS (3)
  COUCH_KILL_GRACE (8)        COUCH_CHORD_HOLD (5)       COUCH_STEAM_GAME_WAIT (180)
  COUCH_STEAM_GAME_GONE (5)   COUCH_STEAM_SHUTDOWN_WAIT (30)   COUCH_STEAM_SCAN (1)
  COUCH_POWEROFF_WAIT (60)    COUCH_RESTART_DELAY (1)    COUCH_TICK (0.25)          COUCH_RESCAN (2)
  COUCH_WATCH_DEVICES         check mode only: files/FIFOs instead of the input devices, comma-separated
  COUCH_SHORT_SESSION_TRACKER counter file of the session (/tmp/chimeraos-short-session-tracker)
  COUCH_PACTL                 pactl command (pactl)
  COUCH_POWER_CONFIRM (5)     power button (E38): without a living Home only a second press
                              within that many seconds switches off; with a living Home every press goes to the
                              Home (where the core asks for confirmation, the Home reads the same variable)
  COUCH_POWER_WAKE_GUARD (3)  for this many seconds after waking from sleep mode the power button is ignored
  COUCH_EXIT_WAIT (20)        how long a Home with <run>/exiting may take to end
  COUCH_TEST_RAISE            check mode only: deliberate error at start|loop|home|steam|watcher
  COUCH_X_SOCKET_DIR          check mode only: folder of the X sockets instead of /tmp/.X11-unix

SteamOS 3 (E104 d, only with COUCH_PLATFORM=steamos from the supplementary file or steamos-switch.sh; without this
value everything above applies unchanged). Valve's gamescope-session.target keeps steam-launcher.service running
(Upholds=), and Valve's counter unpacks Steam anew after three runs under 60 s. Therefore the supervisor ends
there only on SIGTERM:
  Home ends with 0        -> steamosctl switch-to-desktop-mode, then wait for SIGTERM (COUCH_DESKTOP_WAIT, 60;
                             if none comes, Home again); if the switch fails: Valve's launcher as a child
  own fallback            -> Valve's launcher (COUCH_FALLBACK_CMD) as a child instead of exec; if it ends by itself,
                             the supervisor turns into it (exec) after COUCH_VALVE_RESTART_WAIT (5)
  Gamescope gone          -> no exit with 3, after COUCH_STEAMOS_LOST_WAIT (30) without SIGTERM Home again
  Steam wants to power off -> as usual via logind, then wait for SIGTERM (COUCH_POWEROFF_WAIT)
  Quick-start guard       -> <state>/steamos-quick: time of a start whose Home was not yet ready; if
                             the next start finds one within COUCH_STEAMOS_QUICK_WINDOW (180) s, it sets
                             fuse-launcher and starts Valve's launcher (before Valve's third short run)
  Steam for handovers     -> COUCH_STEAM_CMD (steam -steamos3 -steampal -steamdeck -gamepadui): Valve's launcher
                             does not accept a steam:// address
Valve's short-session counter is never touched there, not even /tmp/steamos-short-session-tracker.
"""
import ctypes
import fcntl
import json
import os
import re
import select
import shlex
import signal
import socket
import stat
import struct
import sys
import time
import traceback

# The unchanged session environment, captured immediately: exactly this is what Steam gets.
SESSION_ENV = dict(os.environ)
SESSION_ENVB = dict(os.environb)

SELF = os.path.realpath(__file__)          # realpath: "current" is a link and may change
SESSION_DIR = os.path.dirname(SELF)
RELEASE = os.path.dirname(SESSION_DIR)

DEFAULT_FALLBACK = "steam -gamepadui -steamos3 -steampal -steamdeck"
DEFAULT_SHUTDOWN = "steam -shutdown"
DEFAULT_TRACKER = "/tmp/chimeraos-short-session-tracker"
DEFAULT_STEAMOS_STEAM = "steam -steamos3 -steampal -steamdeck -gamepadui"   # E104 d: like Valve's steam-launcher
NOOP = ["/usr/bin/true"]                   # replaces in check mode everything that would be the real Steam
X_SOCKET_DIR = "/tmp/.X11-unix"

EXIT_NOT_IN_SESSION = 2                    # started by hand, outside the Game Mode session
EXIT_NO_DISPLAY = 3                        # Gamescope gone; the Home reports the same number (main.EXIT_NO_DISPLAY)

# What is meant only for Steam and harms the Home (blueprint 3.3, report 01 section 8.2)
HOME_STRIP = ("GTK_IM_MODULE", "QT_IM_MODULE", "XCURSOR_THEME", "XCURSOR_SCALE",
              "WINEDLLOVERRIDES", "SRT_URLOPEN_PREFER_STEAM", "MANGOHUD", "LD_PRELOAD",
              # Everything else that Valve's /usr/lib/steamos/gamescope-session exports for Steam and that the nested
              # test launcher (launcher-gamescope.fish) never has: the Home and its games run with the same
              # environment in both, so a game that works in the window also works in the real session
              "GAMESCOPE_DISABLE_ASYNC_FLIPS", "GAMESCOPE_MODE_SAVE_FILE", "GAMESCOPE_NV12_COLORSPACE",
              "GAMESCOPE_PATCHED_EDID_FILE", "GAMESCOPE_STATS", "MANGOHUD_CONFIGFILE", "QT_QPA_PLATFORM_THEME",
              "RADV_FORCE_VRS_CONFIG_FILE", "STEAM_ALLOW_DRIVE_ADOPT", "STEAM_ALLOW_DRIVE_UNMOUNT",
              "STEAM_DISABLE_AUDIO_DEVICE_SWITCHING", "STEAM_DISPLAY_REFRESH_LIMITS", "STEAM_ENABLE_CEC",
              "STEAM_ENABLE_DYNAMIC_BACKLIGHT", "STEAM_ENABLE_FAN_CONTROL", "STEAM_ENABLE_STATUS_LED_BRIGHTNESS",
              "STEAM_ENABLE_VOLUME_HANDLER", "STEAM_GAMESCOPE_COLOR_MANAGED",
              "STEAM_GAMESCOPE_DYNAMIC_REFRESH_IN_STEAM_SUPPORTED", "STEAM_GAMESCOPE_FORCE_HDR_DEFAULT",
              "STEAM_GAMESCOPE_FORCE_OUTPUT_TO_HDR10PQ_DEFAULT", "STEAM_GAMESCOPE_HAS_TEARING_SUPPORT",
              "STEAM_GAMESCOPE_TEARING_SUPPORTED", "STEAM_GAMESCOPE_VIRTUAL_WHITE", "STEAM_LAUNCH_WRAPPER_SCOPE",
              "STEAM_UPDATEUI_PNG_BACKGROUND", "STEAM_USE_DYNAMIC_VRS", "VKD3D_SWAPCHAIN_LATENCY_FRAMES")

PR_SET_CHILD_SUBREAPER = 36

# Input (linux/input-event-codes.h)
EV_SYN, EV_KEY, SYN_DROPPED = 0, 1, 3
KEY_A, KEY_POWER = 30, 116
BTN_SOUTH, BTN_SELECT, BTN_START, BTN_MODE = 304, 314, 315, 316
CHORD = frozenset((BTN_MODE, BTN_SELECT, BTN_START))     # PS + Create + Options
INPUT_EVENT = struct.Struct("llHHi")                     # struct input_event, 24 bytes on 64-bit
LONG_BITS = struct.calcsize("l") * 8
EVIOCGKEY = (2 << 30) | (96 << 16) | (ord("E") << 8) | 0x18   # key state, 768 bits
STEAM_VIRTUAL_PAD = ("28de", "11ff")
BUS_HOST = "0019"                                        # ACPI buttons (power button), not USB/Bluetooth
BT_ADAPTER = re.compile(r"^/org/bluez/hci[0-9]{1,3}$")    # as settings/backends/bluez.valid_adapter_path

# Own app IDs of started apps (E3): the supervisor only cleans up reapers with such IDs
OWN_APPID_MIN, OWN_APPID_MAX = 0x7F100000, 0x7FFFFFFF

LOG_LIMIT = 512 * 1024
URI_OK = re.compile(r"^steam://[A-Za-z0-9/_.:?=&%+,~@-]{1,400}$")
# Switches from Settings › Games that the Home passes along for a Steam game (handover.json "env").
# Steam passes its environment on to the game; only these names, only simple values.
HANDOVER_ENV = ("PROTON_FSR4_UPGRADE", "FSR4_UPGRADE")   # Big Picture handles HDR itself
HANDOVER_ENV_VALUE = re.compile(r"^[A-Za-z0-9._-]{1,32}$")


# ----------------------------------------------------------------------------- small helpers
def env_number(env, name, default, minimum=0.0):
    try:
        value = float(env.get(name, ""))
    except ValueError:
        return default
    return value if value >= minimum else default      # NaN falls through here too


def read_first_line(path):
    """First line without surrounding whitespace, "" for an empty file, None if not readable."""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.readline().strip()
    except OSError:
        return None


def write_atomic(path, text, mode=0o600):
    """Writes via a neighboring file and rename. False instead of an exception: state is only an extra."""
    tmp = "%s.%d.tmp" % (path, os.getpid())
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
        with os.fdopen(fd, "wb") as f:
            f.write(text if isinstance(text, bytes) else text.encode("utf-8"))
        os.replace(tmp, path)
        return True
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        return False


def remove_file(path):
    """The only delete function: just a single file or a link, never a folder."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISDIR(st.st_mode):
        return False
    try:
        os.unlink(path)
        return True
    except OSError:
        return False


def which(cmd, env):
    if os.sep in cmd:
        return cmd
    for folder in (env.get("PATH") or os.defpath).split(os.pathsep):
        path = os.path.join(folder or ".", cmd)
        if os.access(path, os.X_OK) and not os.path.isdir(path):
            return path
    return None


def x_socket_path(display, folder=X_SOCKET_DIR):
    """Socket file for a local DISPLAY (":1", ":1.0"); None if the name looks different."""
    m = re.fullmatch(r":(\d+)(?:\.\d+)?", display or "")
    return os.path.join(folder, "X" + m.group(1)) if m else None


def x_socket_dead(path):
    """True only if surely nobody is listening on this X socket any more (file missing or connection
    refused). Timeout and anything unclear count as "alive": when in doubt it stays
    with the usual flow with the failed-start counter."""
    addresses = [path]
    dirfd = None
    try:
        if len(os.fsencode(path)) > 100:        # sun_path holds 107 bytes (only that long in tests)
            try:
                dirfd = os.open(os.path.dirname(path), os.O_PATH | os.O_DIRECTORY)
            except FileNotFoundError:
                return True
            except OSError:
                return False
            addresses = ["/proc/self/fd/%d/%s" % (dirfd, os.path.basename(path))]
        else:
            addresses.append("\0" + path)       # depending on version Xwayland also listens on an abstract socket
        for address in addresses:
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM | socket.SOCK_CLOEXEC)
            try:
                sock.settimeout(0.5)
                sock.connect(address)
                return False
            except (FileNotFoundError, ConnectionRefusedError):
                continue
            except OSError:
                return False
            finally:
                sock.close()
        return True
    finally:
        if dirfd is not None:
            os.close(dirfd)


def crash_clock():
    """Clock of the crash limit: BOOTTIME counts sleep mode, MONOTONIC does not. With the monotonic
    clock, two crashes from the evening and one in the morning after waking up were "within 600 s" (E99)."""
    try:
        return time.clock_gettime(time.CLOCK_BOOTTIME)
    except (AttributeError, OSError):
        return time.monotonic()


def release_id(release=RELEASE):
    """ID of the release; sessions.d-steam computes the same one (VERSION@folder name)."""
    version = read_first_line(os.path.join(release, "VERSION")) or "0"
    return "%s@%s" % (version, os.path.basename(release))


class Paths:
    """Same rule as app/couch/paths.py (no shared code: standard library only)."""

    def __init__(self, env):
        root = env.get("COUCH_TEST_ROOT")
        if root:
            self.config, self.data, self.state, self.run, self.cache = (
                os.path.join(root, name) for name in ("config", "data", "state", "run", "cache"))
        else:
            home = os.path.expanduser("~")
            runtime = env.get("XDG_RUNTIME_DIR") or "/run/user/%d" % os.getuid()
            self.config = os.path.join(home, ".config", "couch")
            self.data = os.path.join(home, ".local", "share", "couch")
            self.state = os.path.join(home, ".local", "state", "couch")
            self.run = os.path.join(runtime, "couch")
            self.cache = os.path.join(home, ".cache", "couch")
        self.disabled = os.path.join(self.config, "disabled")
        self.start_steam = os.path.join(self.config, "start-steam")
        self.sink_before = os.path.join(self.state, "sink-before")
        self.log = os.path.join(self.state, "supervisor.log")
        self.writes = os.path.join(self.state, "writes.log")
        self.fails = os.path.join(self.state, "failed-starts")
        self.deliberate = os.path.join(self.state, "deliberate-exit")
        self.bt_trial = os.path.join(self.state, "bt-off-trial")
        self.last_good = os.path.join(self.state, "last-good")
        self.in_use = os.path.join(self.run, "releases-in-use")
        self.session_env = os.path.join(self.run, "session.env")
        self.exiting = os.path.join(self.run, "exiting")
        self.steamos_quick = os.path.join(self.state, "steamos-quick")    # E104 d, SteamOS only

    def fuse(self, name):
        return os.path.join(self.state, name)


# ----------------------------------------------------------------------------- Processes via /proc
def proc_table():
    """{pid: (ppid, comm, start_time, state)} of all processes."""
    table = {}
    try:
        names = os.listdir("/proc")
    except OSError:
        return table
    for name in names:
        if not name.isdigit():
            continue
        try:
            with open("/proc/%s/stat" % name, "rb") as f:
                raw = f.read()
            close = raw.rindex(b")")               # comm may contain parentheses and spaces
            rest = raw[close + 2:].split()
            table[int(name)] = (int(rest[1]), raw[raw.index(b"(") + 1:close].decode("utf-8", "replace"),
                                rest[19].decode(), rest[0].decode())
        except (OSError, ValueError, IndexError):
            continue
    return table


def descendants(table, root):
    kids = {}
    for pid, row in table.items():
        kids.setdefault(row[0], []).append(pid)
    out, todo = [], [root]
    while todo:
        for kid in kids.get(todo.pop(), ()):
            out.append(kid)
            todo.append(kid)
    return out


def reaper_appid(pid, comm):
    """App ID of a "reaper SteamLaunch AppId=<n> -- …", otherwise None. Same rule as Gamescope."""
    if comm != "reaper":
        return None
    try:
        with open("/proc/%d/cmdline" % pid, "rb") as f:
            args = f.read().split(b"\0")
    except OSError:
        return None
    if b"--" in args:
        args = args[:args.index(b"--")]
    if b"SteamLaunch" not in args:
        return None
    for arg in args[args.index(b"SteamLaunch") + 1:]:
        if arg.startswith(b"AppId="):
            try:
                return int(arg[6:].decode("ascii", "replace"), 0)
            except ValueError:
                return -1
    return None


def same_process(pid, start):
    """Is exactly this process still alive (PID and start time, not a zombie)?"""
    try:
        with open("/proc/%d/stat" % pid, "rb") as f:
            raw = f.read()
        rest = raw[raw.rindex(b")") + 2:].split()
        return rest[19].decode() == start and rest[0] != b"Z"
    except (OSError, ValueError, IndexError):
        return False


def send_signal(pid, signum):
    try:
        os.kill(pid, signum)
        return True
    except OSError:
        return False


# ----------------------------------------------------------------------------- Input watcher
def parse_input_devices(text):
    """From /proc/bus/input/devices: [(eventN, "pad"|"power", name)].

    pad   = device with BTN_SOUTH and all three keys of the emergency handle, except Steam's virtual pad
    power = power button on the case: KEY_POWER on an ACPI device (bus 0019). Keyboards
            report the key too (as a USB device); those do not count, as before under Steam.
    """
    found = []
    for block in text.split("\n\n"):
        bus, ids, name, node, keys = "", (None, None), "", None, 0
        for line in block.splitlines():
            if line.startswith("I:"):
                m = re.search(r"Bus=([0-9a-fA-F]+)\s+Vendor=([0-9a-fA-F]+)\s+Product=([0-9a-fA-F]+)", line)
                if m:
                    bus, ids = m.group(1).lower(), (m.group(2).lower(), m.group(3).lower())
            elif line.startswith("N: Name="):
                name = line[8:].strip().strip('"')
            elif line.startswith("H: Handlers="):
                for handler in line.split("=", 1)[1].split():
                    if re.fullmatch(r"event\d+", handler):
                        node = handler
            elif line.startswith("B: KEY="):
                try:
                    for word in line.split("=", 1)[1].split():
                        keys = (keys << LONG_BITS) | int(word, 16)
                except ValueError:
                    keys = 0
        if node is None or not keys or ids == STEAM_VIRTUAL_PAD:
            continue
        has = lambda code: bool(keys >> code & 1)
        if has(BTN_SOUTH) and all(has(code) for code in CHORD):
            found.append((node, "pad", name))
        elif has(KEY_POWER) and bus == BUS_HOST and not has(KEY_A):
            found.append((node, "power", name))
    return found


class Device:
    __slots__ = ("path", "kind", "fd", "buf", "down", "since", "fired", "polled")

    def __init__(self, path, kind, fd, polled):
        self.path, self.kind, self.fd, self.polled = path, kind, fd, polled
        self.buf = b""
        self.down = set()        # pressed keys of the emergency handle
        self.since = None        # since when all three have been pressed
        self.fired = False


class Watcher:
    """Reads gamepads and power buttons raw (24-byte events), without python-evdev, without grab.

    In check mode NO real device is opened (otherwise the real controller drives the tests);
    only the files/FIFOs in COUCH_WATCH_DEVICES are read then.
    """

    def __init__(self, sup):
        self.sup = sup
        self.devices = {}        # fd -> Device
        self.next_scan = 0.0
        self.complained = set()
        self.last_power = -1e9
        self.power_pending = False

    # -- Finding devices
    def wanted(self):
        if self.sup.test:
            out = {}
            for path in self.sup.env.get("COUCH_WATCH_DEVICES", "").split(","):
                path = path.strip()
                if not path:
                    continue
                if os.path.realpath(path).startswith("/dev/"):
                    self.complain(path, "Test mode: real devices are not opened")
                    continue
                out[path] = "any"
            return out
        try:
            with open("/proc/bus/input/devices", encoding="utf-8", errors="replace") as f:
                text = f.read()
        except OSError:
            return {}
        return {"/dev/input/" + node: kind for node, kind, _name in parse_input_devices(text)}

    def complain(self, path, text):
        if path not in self.complained:
            self.complained.add(path)
            self.sup.log("Watchdog: %s: %s" % (path, text))

    def scan(self):
        wanted = self.wanted()
        for dev in list(self.devices.values()):
            if dev.path not in wanted:
                self.drop(dev, "no longer present")
        have = {dev.path for dev in self.devices.values()}
        for path, kind in wanted.items():
            if path not in have:
                self.open(path, kind)

    def open(self, path, kind):
        try:
            mode = os.stat(path).st_mode
            if stat.S_ISCHR(mode) and not self.sup.test:
                flags, polled = os.O_RDONLY, True
            elif stat.S_ISFIFO(mode) and self.sup.test:
                flags, polled = os.O_RDWR, True       # RDWR: otherwise poll reports HUP constantly when there is no writer
            elif stat.S_ISREG(mode) and self.sup.test:
                flags, polled = os.O_RDONLY, False    # poll always reports files as readable: read on the tick
            else:
                self.complain(path, "no readable device type")
                return
            fd = os.open(path, flags | os.O_NONBLOCK | os.O_CLOEXEC)
        except OSError as e:                          # EACCES, ENOENT, ENODEV: again at the next scan
            self.complain(path, "can't be opened (%s)" % e.strerror)
            return
        dev = Device(path, kind, fd, polled)
        self.devices[fd] = dev
        self.complained.discard(path)
        if polled:
            self.sup.poller.register(fd, select.POLLIN)
        if not self.sup.test:
            self.resync(dev, time.monotonic())
        self.sup.log("Watchdog: reading %s (%s)" % (path, kind))

    def drop(self, dev, why):
        if self.devices.pop(dev.fd, None) is None:
            return
        if dev.polled:
            try:
                self.sup.poller.unregister(dev.fd)
            except (KeyError, OSError, ValueError):
                pass
        try:
            os.close(dev.fd)
        except OSError:
            pass
        self.sup.log("Watchdog: %s closed (%s)" % (dev.path, why))

    def close_all(self):
        for dev in list(self.devices.values()):
            self.drop(dev, "Ende")

    # -- reading
    def resync(self, dev, now):
        """Fetch the key state from the kernel: on open and after lost events."""
        if dev.kind == "power":
            return
        state = bytearray(96)
        try:
            fcntl.ioctl(dev.fd, EVIOCGKEY, state)
        except OSError:
            return
        dev.down = {code for code in CHORD if state[code // 8] >> (code % 8) & 1}
        self.update_chord(dev, now)

    def update_chord(self, dev, now):
        if len(dev.down) == len(CHORD):
            if dev.since is None:
                dev.since, dev.fired = now, False
        else:
            dev.since, dev.fired = None, False

    def on_fd(self, fd, flags, now):
        dev = self.devices.get(fd)
        if dev is None:
            return False
        if flags & select.POLLIN:
            self.read(dev, now)
        elif flags & (select.POLLERR | select.POLLHUP | select.POLLNVAL):
            self.drop(dev, "Device gone")
        return True

    def read(self, dev, now):
        try:
            data = os.read(dev.fd, INPUT_EVENT.size * 64)
        except BlockingIOError:
            return
        except OSError as e:                          # ENODEV: pad switched off or unplugged
            self.drop(dev, e.strerror)
            return
        if not data:
            if dev.polled and not self.sup.test:
                self.drop(dev, "End of device stream")
            return
        data = dev.buf + data
        whole = len(data) - len(data) % INPUT_EVENT.size
        dev.buf = data[whole:]
        for offset in range(0, whole, INPUT_EVENT.size):
            _sec, _usec, etype, code, value = INPUT_EVENT.unpack_from(data, offset)
            if etype == EV_KEY:
                self.key(dev, code, value, now)
            elif etype == EV_SYN and code == SYN_DROPPED:
                self.resync(dev, now)

    def key(self, dev, code, value, now):
        if code in CHORD and dev.kind in ("pad", "any"):
            if value:
                dev.down.add(code)
            else:
                dev.down.discard(code)
            self.update_chord(dev, now)
        elif code == KEY_POWER and value == 1 and dev.kind in ("power", "any"):
            # One press can arrive at two nodes (PNP0C0C and LNXPWRBN): debounce
            if now - self.last_power >= 1.0:
                self.last_power = now
                self.power_pending = True

    def tick(self, now):
        """Looks for devices, reads files without poll and reports what to do: [("chord", path) | ("power", path)].

        The watcher does not act itself: an error here may only cost the watcher, not the
        session (see Supervisor.watch).
        """
        if now >= self.next_scan:
            self.next_scan = now + self.sup.rescan
            self.scan()
        for dev in list(self.devices.values()):
            if not dev.polled:
                self.read(dev, now)
        actions = []
        for dev in self.devices.values():
            if dev.since is not None and not dev.fired and now - dev.since >= self.sup.chord_hold:
                dev.fired = True
                actions.append(("chord", dev.path))
                break
        if self.power_pending:
            self.power_pending = False
            actions.append(("power", ""))
        return actions


# ----------------------------------------------------------------------------- Supervisor
class Supervisor:
    HOME, STEAM = "HOME", "STEAM"

    def __init__(self, env=None):
        self.env = dict(SESSION_ENV if env is None else env)
        e = self.env
        self.test = bool(e.get("COUCH_TEST_ROOT")) or e.get("COUCH_TEST") == "1"
        self.paths = Paths(e)
        self.id = release_id()
        self.state = "START"
        self.started = time.monotonic()

        self.ready_timeout = env_number(e, "COUCH_READY_TIMEOUT", 30.0, 0.1)
        self.beat_max_age = env_number(e, "COUCH_BEAT_MAX_AGE", 25.0, 0.1)
        self.crash_window = env_number(e, "COUCH_CRASH_WINDOW", 600.0, 1.0)
        self.max_fails = int(env_number(e, "COUCH_MAX_FAILS", 3, 1))
        self.kill_grace = env_number(e, "COUCH_KILL_GRACE", 8.0, 0.1)
        self.chord_hold = env_number(e, "COUCH_CHORD_HOLD", 5.0, 0.1)
        self.steam_game_wait = env_number(e, "COUCH_STEAM_GAME_WAIT", 180.0, 0.1)
        # If no game appears after Big Picture starts, send the address again at these times (s):
        # Big Picture sometimes swallows it on a cold start (E53)
        raw = e.get("COUCH_STEAM_RESEND", "15,35")
        try:
            self.steam_resend_after = sorted(float(x) for x in raw.split(",") if x.strip())
        except ValueError:
            self.steam_resend_after = [15.0, 35.0]
        # Not named in the blueprint, but just as shortenable for tests:
        self.steam_game_gone = env_number(e, "COUCH_STEAM_GAME_GONE", 5.0, 0.0)       # reaper gone this long = game over
        self.steam_shutdown_wait = env_number(e, "COUCH_STEAM_SHUTDOWN_WAIT", 30.0, 0.1)
        self.steam_scan = env_number(e, "COUCH_STEAM_SCAN", 1.0, 0.05)                # interval of the /proc scan
        self.poweroff_wait = env_number(e, "COUCH_POWEROFF_WAIT", 60.0, 0.1)
        self.restart_delay = env_number(e, "COUCH_RESTART_DELAY", 1.0, 0.0)
        self.tick = env_number(e, "COUCH_TICK", 0.25, 0.01)
        self.rescan = env_number(e, "COUCH_RESCAN", 2.0, 0.05)
        self.power_confirm = env_number(e, "COUCH_POWER_CONFIRM", 5.0, 0.1)
        self.power_wake_guard = env_number(e, "COUCH_POWER_WAKE_GUARD", 3.0, 0.0)
        self.exit_wait = env_number(e, "COUCH_EXIT_WAIT", 20.0, 0.1)

        self.fallback_cmd = self.command("COUCH_FALLBACK_CMD", DEFAULT_FALLBACK)
        self.shutdown_cmd = self.command("COUCH_STEAM_SHUTDOWN_CMD", DEFAULT_SHUTDOWN)
        self.pactl = e.get("COUCH_PACTL") or "pactl"

        # E104 d: SteamOS. Without COUCH_PLATFORM=steamos, steam_cmd and fallback_cmd are the same as before.
        self.steamos = e.get("COUCH_PLATFORM") == "steamos"
        self.steam_cmd = (self.command("COUCH_STEAM_CMD", DEFAULT_STEAMOS_STEAM) if self.steamos
                          else self.fallback_cmd)
        self.desktop_wait = env_number(e, "COUCH_DESKTOP_WAIT", 60.0, 0.1)
        self.lost_wait = env_number(e, "COUCH_STEAMOS_LOST_WAIT", 30.0, 0.1)
        self.quick_window = env_number(e, "COUCH_STEAMOS_QUICK_WINDOW", 180.0, 1.0)
        self.valve_restart_wait = env_number(e, "COUCH_VALVE_RESTART_WAIT", 5.0, 0.0)
        self.valve = False            # Steam child is Valve's launcher (fallback), not the handover
        self.valve_exec_at = None     # Valve's launcher ended by itself: from then on exec into it
        self.hold_until = None        # waits for SIGTERM (desktop switch, Gamescope gone); then Home again
        self.hold_why = ""
        self.quick_noted = False

        # Children
        self.known = set()            # PIDs whose return value somebody collects
        self.exited = {}              # pid -> return value
        self.home_pid = None
        self.home_spawned = None      # PID of the most recently started Home (also after it has ended)
        self.steam_pid = None
        self.wake_r = self.wake_w = None
        self.poller = None
        self.watcher = None
        self.term_signal = None
        self.exit_code = None

        # State HOME
        self.stages = []
        self.stage_i = 0
        self.previous_release = None  # folder of stage previous (from <data>/previous), otherwise None
        self.fails = []               # times (crash_clock) of the failed starts and crashes of this stage
        self.crash_clock = crash_clock
        self.pending = None           # time of a start that is not ready yet
        self.home_started = 0.0
        self.home_ready = False
        self.beat_sig = None
        self.beat_seen = 0.0
        self.exiting_seen = None      # when <run>/exiting of the running Home was first seen
        self.restart_at = None
        self.poweroff_at = None

        # State STEAM
        self.steam_started = 0.0
        self.game_phase = None        # "appear" | "gone" | None
        self.gone_since = None
        self.next_game_scan = 0.0
        self.steam_uri = None
        self.steam_resends = []
        self.handover_env = {}
        self.shutdown_stage = 0       # 1 = asked politely, 2 = SIGTERM, 3 = SIGKILL
        self.shutdown_at = 0.0
        self.steam_tree = []

        self.sink = None
        self.watch_errors = 0
        self.raise_at = e.get("COUCH_TEST_RAISE", "") if self.test else ""
        self.x_socket_dir = (e.get("COUCH_X_SOCKET_DIR") if self.test else "") or X_SOCKET_DIR

        # Power button
        self.power_lone = None        # when a press without a living Home was noted (E38)
        self.suspended = self.suspended_total()
        self.woke_at = None           # when the loop noticed a wake-up

    # -- Commands, log
    def command(self, name, default):
        raw = (self.env.get(name) or "").strip() or default
        try:
            argv = shlex.split(raw)
        except ValueError:
            argv = shlex.split(default)
        return argv or shlex.split(default)

    def guard(self, argv):
        """In check mode the real Steam never runs, not even by accident (the user may be playing alongside)."""
        if self.test and os.path.basename(argv[0]) == "steam":
            self.note_write("(test mode, not started) " + shlex.join(argv))
            return list(NOOP)
        try:    # a fallback that starts couch-session again would be an endless loop
            target = which(argv[0], self.env)
            if target and os.path.realpath(target) == os.path.join(SESSION_DIR, "couch-session"):
                self.log("fallback command points to couch-session, using the default")
                return self.guard(shlex.split(DEFAULT_FALLBACK))
        except OSError:
            pass
        return argv

    def log(self, text):
        line = "%s [%s] %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), self.state, text)
        try:
            sys.stderr.write("couch-supervisor: [%s] %s\n" % (self.state, text))
            sys.stderr.flush()
        except (OSError, ValueError):
            pass
        try:
            try:
                if os.path.getsize(self.paths.log) > LOG_LIMIT:
                    os.replace(self.paths.log, self.paths.log + ".1")
            except OSError:
                pass
            with open(self.paths.log, "a", encoding="utf-8") as f:
                f.write(line)
        except OSError:
            pass                       # state folder full or locked: the journal has the line

    def note_write(self, text):
        try:
            with open(self.paths.writes, "a", encoding="utf-8") as f:
                f.write("%s supervisor: %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), text))
        except OSError:
            pass
        self.log("test mode, only logged: " + text)

    def run_write(self, argv, timeout=10.0):
        """The ONE way for commands that change the machine. In check mode just a line."""
        if self.test:
            self.note_write(shlex.join(argv))
            return True
        code, _out = self.run_cmd(argv, timeout)
        if code != 0:
            self.log("command failed (%s): %s" % (code, shlex.join(argv)))
        return code == 0

    # -- Children
    def spawn(self, argv, env, stdout=None):
        pid = os.fork()
        if pid == 0:
            try:
                restore_signals()
                if stdout is not None:
                    os.dup2(stdout, 1)
                os.execvpe(argv[0], argv, env)
            except BaseException as e:      # nothing may run back into the parent's loop from the child
                try:
                    os.write(2, ("couch-supervisor: %s: %s\n" % (argv[0], e)).encode("utf-8", "replace"))
                except OSError:
                    pass
            os._exit(127)
        return pid

    def reap(self):
        """Collects all finished children. As a subreaper this includes adopted orphans."""
        while True:
            try:
                pid, status = os.waitpid(-1, os.WNOHANG)
            except ChildProcessError:
                return
            if pid == 0:
                return
            if pid in self.known:
                code = os.waitstatus_to_exitcode(status)
                self.exited[pid] = code if code >= 0 else 128 - code

    def nap(self, seconds):
        """Waits at most this long; a signal (SIGCHLD) wakes immediately."""
        try:
            ready, _, _ = select.select([self.wake_r], [], [], max(0.0, seconds))
            if ready:
                os.read(self.wake_r, 512)
        except (OSError, ValueError, TypeError):
            time.sleep(max(0.0, min(seconds, 0.05)))

    def wait_exit(self, pid, timeout):
        """Return value of pid, or None after the timeout. Always bounded."""
        self.known.add(pid)
        end = time.monotonic() + timeout
        while True:
            self.reap()
            if pid in self.exited:
                self.known.discard(pid)
                return self.exited.pop(pid)
            left = end - time.monotonic()
            if left <= 0:
                return None
            self.nap(min(left, 0.2))

    def run_cmd(self, argv, timeout=5.0, capture=False):
        """Short helper command with a time limit: (return value or None, output)."""
        r = w = None
        if capture:
            r, w = os.pipe()
        try:
            pid = self.spawn(argv, self.env, stdout=w)
        finally:
            if w is not None:
                os.close(w)
        code = self.wait_exit(pid, timeout)
        if code is None:
            send_signal(pid, signal.SIGKILL)
            self.wait_exit(pid, 2.0)
        out = b""
        if r is not None:
            try:
                os.set_blocking(r, False)
                out = os.read(r, 65536)
            except OSError:
                pass
            os.close(r)
        return code, out.decode("utf-8", "replace")

    # -- Setup
    def setup(self):
        try:    # subreaper: orphaned reapers of a crashed Home end up with us
            ctypes.CDLL(None, use_errno=True).prctl(PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0)
        except (OSError, AttributeError):
            pass
        self.wake_r, self.wake_w = os.pipe()
        os.set_blocking(self.wake_r, False)
        os.set_blocking(self.wake_w, False)
        signal.set_wakeup_fd(self.wake_w, warn_on_full_buffer=False)
        signal.signal(signal.SIGCHLD, lambda *_: None)      # only so that the loop wakes up
        for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal.signal(signum, self.on_term)
        self.poller = select.poll()
        self.poller.register(self.wake_r, select.POLLIN)
        for folder in (self.paths.state, self.paths.run):
            try:
                os.makedirs(folder, mode=0o700, exist_ok=True)
            except OSError:
                pass
        # The Home starts games with the session environment; Steam gets it from us directly.
        blob = b"".join(k + b"=" + v + b"\0" for k, v in SESSION_ENVB.items())
        if not write_atomic(self.paths.session_env, blob):
            self.log("session.env is not writable: " + self.paths.session_env)

    def on_term(self, signum, _frame):
        self.term_signal = signum

    def short_session_marker(self):
        """Deliberate end of session (marker from the Home): the session's short-session counter does not count it."""
        if not os.path.lexists(self.paths.deliberate):
            return
        if self.steamos:
            # E104 d: Valve's counter belongs to Valve; only our own marker is removed
            remove_file(self.paths.deliberate)
            self.log("last session end was deliberate (SteamOS: no short-session counter is touched)")
            return
        tracker = self.env.get("COUCH_SHORT_SESSION_TRACKER")
        if tracker:
            remove_file(tracker)
        elif self.test:
            self.note_write("rm " + DEFAULT_TRACKER)
        else:
            remove_file(DEFAULT_TRACKER)
        remove_file(self.paths.deliberate)
        self.log("last session end was deliberate: short-session counter cleared")

    def fuse_valid(self, name):
        """Fuse set and for this release? One for a different release is dropped here."""
        path = self.paths.fuse(name)
        if not os.path.lexists(path):
            return False
        owner = read_first_line(path)
        if owner and owner != self.id:
            self.log("backup %s was for %s, now %s: deleted" % (name, owner, self.id))
            remove_file(path)
            return False
        return True                    # empty or unreadable counts as set

    def set_fuse(self, name, why):
        text = "%s\n%s %s\n" % (self.id, time.strftime("%Y-%m-%d %H:%M:%S"), why)
        if not write_atomic(self.paths.fuse(name), text, 0o644):
            self.log("backup %s is not writable (applies to this session only)" % name)

    def build_stages(self):
        stages = []
        raw = (self.env.get("COUCH_HOME_CMD") or "").strip()
        home = os.path.join(RELEASE, "app", "couch-home")
        if raw:
            stages.append(("current", shlex.split(raw)))
        elif os.access(home, os.X_OK):
            stages.append(("current", [home]))
        else:
            self.log("no executable Home in this version: " + home)
        raw = (self.env.get("COUCH_PREVIOUS_HOME_CMD") or "").strip()
        previous = os.path.realpath(os.path.join(self.paths.data, "previous"))
        home = os.path.join(previous, "app", "couch-home")
        self.previous_release = None
        if raw:
            stages.append(("previous", shlex.split(raw)))
        elif previous != RELEASE and os.access(home, os.X_OK):
            stages.append(("previous", [home]))
            self.previous_release = previous
        return stages

    def note_in_use(self):
        """<run>/releases-in-use: from these releases the session can start a Home, even hours
        later after a crash. tools/install-release therefore never cleans them up (E99)."""
        folders = [RELEASE] + ([self.previous_release] if self.previous_release else [])
        if not write_atomic(self.paths.in_use, "".join(f + "\n" for f in folders), 0o644):
            self.log("releases-in-use is not writable: " + self.paths.in_use)

    def note_good(self):
        """<state>/last-good: this release made it to the ready signal (stage current).
        tools/install-release takes it as previous, instead of one known to be broken (E99)."""
        text = "%s\n%s\n" % (self.id, RELEASE)
        try:
            with open(self.paths.last_good, encoding="utf-8") as f:
                if f.read() == text:
                    return
        except OSError:
            pass
        if not write_atomic(self.paths.last_good, text, 0o644):
            self.log("last-good is not writable: " + self.paths.last_good)

    def drop_good(self):
        """This release breaks the crash limit in stage current: it no longer counts as proven.
        fuse-current alone is not enough, the next release deletes it at startup (fuse_valid);
        if last-good stayed, install-release would later make it previous again (E99)."""
        if read_first_line(self.paths.last_good) == self.id:
            remove_file(self.paths.last_good)
            self.log("last-good discarded: version %s exceeds the crash limit" % self.id)

    # -- Counters across sessions (copy only; memory is authoritative)
    def stage_name(self):
        return self.stages[self.stage_i][0] if self.stages else "-"

    def persist(self):
        self.tidy("Save counters", self._persist)

    def _persist(self):
        boot, wall = self.crash_clock(), time.time()
        data = {"id": self.id, "stage": self.stage_name(), "pending": self.pending,
                "fails": [round(wall - (boot - t), 1) for t in self.fails]}
        write_atomic(self.paths.fails, json.dumps(data) + "\n")

    def load_fails(self):
        self.tidy("Load counters", self._load_fails)

    def _load_fails(self):
        try:
            with open(self.paths.fails, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            return
        if not isinstance(data, dict) or data.get("id") != self.id or data.get("stage") != self.stage_name():
            return
        stamps = data.get("fails") if isinstance(data.get("fails"), list) else []
        if data.get("pending"):        # last session ended before the Home was ready
            stamps = stamps + [data["pending"]]
        boot, wall = self.crash_clock(), time.time()
        for stamp in stamps:
            if isinstance(stamp, (int, float)) and not isinstance(stamp, bool):
                age = max(0.0, wall - stamp)
                if age < self.crash_window:
                    self.fails.append(boot - age)
        if self.fails:
            self.log("%d failed start(s) taken over from earlier sessions" % len(self.fails))

    def tidy(self, what, fn, *args):
        """Extras (sound, cleanup, counters): their failure must never change where the session goes."""
        try:
            return fn(*args)
        except Exception:
            self.log("Error in %s (no consequences for the flow):\n%s" % (what, traceback.format_exc()))
            return None

    # -- Bluetooth
    def bt_restore(self, why):
        self.tidy("Bluetooth trial period", self._bt_restore, why)

    def _bt_restore(self, why):
        """If <state>/bt-off-trial exists, a Home switched Bluetooth off on trial and never
        ended the trial period (crash, hang, ended midway). Without a Home nobody can
        confirm it any more: Bluetooth back on, otherwise a Bluetooth pad stays dead (also for Steam and
        the emergency handle). Call only while no Home is running."""
        line = read_first_line(self.paths.bt_trial)
        if line is None:
            return
        adapter = (line.split() or [""])[0]
        if BT_ADAPTER.match(adapter):
            self.log("trial period “Bluetooth off” did not end (%s): turning Bluetooth back on (%s)"
                     % (why, adapter))
            argv = ["busctl", "--system", "set-property", "org.bluez", adapter, "org.bluez.Adapter1",
                    "Powered", "b", "true"]
            if not any(self.run_write(argv, timeout=5.0) for _ in range(2)):
                self.log("Bluetooth could not be turned back on; the marker stays for the next attempt")
                return
        else:
            self.log("marker of the Bluetooth trial period unusable, discarded: %r" % line[:80])
        remove_file(self.paths.bt_trial)

    # -- Sound
    def sink_get(self):
        return self.tidy("Read sound output", self._sink_get)

    def _sink_get(self):
        code, out = self.run_cmd([self.pactl, "get-default-sink"], 3.0, capture=True)
        name = out.strip().splitlines()[0].strip() if code == 0 and out.strip() else ""
        return name or None

    def sink_restore(self):
        """Restore the default output from before the session (finding 14); only if it has changed."""
        self.tidy("Reset sound output", self._sink_restore)

    def _sink_restore(self):
        if not self.sink:
            # At startup the output was not readable: only the note knows what applied before.
            # It stays for the next session (E99).
            return
        now = self._sink_get()
        if not now:
            self.log("sound output unreadable: note stays for the next session")
            return
        if now != self.sink:
            self.log("sound output back to " + self.sink)
            if not self.run_write([self.pactl, "set-default-sink", self.sink]):
                # Output not there right now (Focusrite off): without the note the next session would
                # take the TV for the previous output (E99)
                self.log("sound output could not be restored: note stays for the next attempt")
                return
        # Restored (or never changed): the Home's note is obsolete.
        remove_file(self.paths.sink_before)

    def sink_at_start(self):
        """Which output should apply again at the end of the session.

        Normally that is the current default. But if the last session ended without
        restoring (powering off ends us hard), the TV is still the
        default, and the desk output would be forgotten. For that the Home creates, when
        switching, <state>/sink-before: line 1 = output before, line 2 = what it
        switched to. If line 2 still holds, line 1 is restored and remembered. If
        someone has meanwhile chosen something else (on the desktop), their choice applies."""
        self.sink = self.sink_get()
        self.tidy("Sound output memo", self._sink_from_note)

    def _sink_from_note(self):
        try:
            with open(self.paths.sink_before, encoding="utf-8", errors="replace") as f:
                lines = [line.strip() for line in f.read().splitlines()]
        except OSError:
            return
        before = lines[0] if lines else ""
        during = lines[1] if len(lines) > 1 else ""
        ok = bool(before) and len(before) < 300 and not before.startswith("-") and before.isprintable()
        if ok and self.sink is None:
            # Output not readable: whether the note is outdated cannot be said (E99)
            self.log("sound output unreadable: the sound output note stays")
            return
        if ok and during and self.sink == during and before != during:
            self.log("last session did not restore the sound output: back to %s (instead of %s)"
                     % (before, during))
            self.sink = before          # at the end of the session this counts as "before", even if it fails now
            if not self.run_write([self.pactl, "set-default-sink", before]):
                self.log("sound output could not be restored: note stays, the session end tries again")
                return
        else:
            self.log("sound output note is outdated (now %s): discarded" % self.sink)
        remove_file(self.paths.sink_before)

    # -- Home
    def home_env(self):
        env = {k: v for k, v in self.env.items() if k not in HOME_STRIP}
        # Like the nested launcher (the user's own session PATH): ~/.local/bin first (aurelia, umu-run, couch tools).
        # Valve's session PATH (set by the gamescope-session drop-in) does not have it.
        local_bin = os.path.join(os.path.expanduser("~"), ".local", "bin")
        parts = [p for p in env.get("PATH", "").split(":") if p]
        if local_bin not in parts:
            env["PATH"] = ":".join([local_bin] + parts)
        env["GDK_BACKEND"] = "x11"
        env["COUCH_SUPERVISED"] = "1"
        env["COUCH_SESSION_ENV"] = self.paths.session_env
        return env

    def start_home(self):
        name, cmd = self.stages[self.stage_i]
        for leftover in ("ready", "beat", "handover.json", "exiting"):
            remove_file(os.path.join(self.paths.run, leftover))
        self.pending = round(time.time(), 1)     # pessimistic: counts as a failed start until "ready" is there
        self.persist()
        self.state = self.HOME
        self.restart_at = None
        self.home_ready = False
        self.beat_sig = None
        self.exiting_seen = None
        self.home_started = time.monotonic()
        if self.steamos and not self.quick_noted:
            self.quick_noted = True
            self.tidy("Quick-start backup", self.note_quick)
        self.home_pid = self.spawn(cmd, self.home_env())
        self.home_spawned = self.home_pid
        self.known.add(self.home_pid)
        self.log("Home started (%s, PID %d): %s" % (name, self.home_pid, shlex.join(cmd)))

    def stop_home(self, why):
        """Stops the Home (this PID only): politely, hard after the grace period. Its reapers stay."""
        pid, self.home_pid = self.home_pid, None
        if not pid:
            return
        self.log("ending Home (PID %d): %s" % (pid, why))
        send_signal(pid, signal.SIGTERM)
        if self.wait_exit(pid, self.kill_grace) is None:
            send_signal(pid, signal.SIGKILL)
            if self.wait_exit(pid, 5.0) is None:
                self.log("Home (PID %d) doesn't react to SIGKILL either" % pid)

    def beat_signature(self):
        try:
            st = os.stat(os.path.join(self.paths.run, "beat"))
            return (st.st_mtime_ns, st.st_size, st.st_ino)
        except OSError:
            return None

    def tick_home(self, now):
        if self.home_pid is None:
            if self.hold_until is not None:
                # SteamOS only: the service ends via SIGTERM (desktop switch, end of session). If
                # none comes, the Home continues instead of a dark screen.
                if now < self.hold_until:
                    return
                self.log("%s: no SIGTERM came, restarting Home" % self.hold_why)
                self.hold_until = None
                self.restart_at = now
            if self.poweroff_at is not None:
                if now - self.poweroff_at < self.poweroff_wait:
                    return
                self.poweroff_at = None
                self.log("computer is still running: powering off didn't take effect, restarting Home")
                self.restart_at = now
            if self.restart_at is not None and now >= self.restart_at:
                self.start_home()
            return
        code = self.exited.pop(self.home_pid, None)
        if code is not None:
            self.known.discard(self.home_pid)
            self.home_pid = None
            if not self.home_ready and os.path.lexists(os.path.join(self.paths.run, "ready")):
                # Ready signal and exit fell into the same tick (handover right after start):
                # the Home was ready, the end is not a failed start.
                self.mark_ready(now)
            intended = self.read_exiting()
            if intended in (0, 10) and code != intended and self.home_ready:
                self.log("Home ended with %d but had announced %d: counts as %d" % (code, intended, intended))
                code = intended
            self.home_exited(code)
            return
        if not self.home_ready:
            if os.path.lexists(os.path.join(self.paths.run, "ready")):
                self.mark_ready(now)
            elif now - self.home_started > self.ready_timeout:
                self.stop_home("no ready signal after %.0f s" % self.ready_timeout)
                self.fail("Failed start: never became ready")
            return
        intended = self.read_exiting()
        if intended is not None:
            # The Home ends deliberately; the heartbeat no longer counts. If the end hangs (a
            # worker thread, the backup), kill hard after COUCH_EXIT_WAIT and take the
            # announced code: a handover to Steam is not lost that way.
            if self.exiting_seen is None:
                self.exiting_seen = now
                self.log("Home announces its end (return value %d)" % intended)
            elif now - self.exiting_seen > self.exit_wait:
                self.stop_home("not exiting, %.0f s after the announcement (exit code %d)"
                               % (now - self.exiting_seen, intended))
                self.home_exited(intended)
            return
        # Heartbeat: we measure when the file last changed, with our own clock.
        # That way neither a jump of the system time nor the content format interferes.
        sig = self.beat_signature()
        if sig != self.beat_sig:
            self.beat_sig, self.beat_seen = sig, now
        elif now - self.beat_seen > self.beat_max_age:
            self.stop_home("Heartbeat has stopped for %.0f s" % (now - self.beat_seen))
            self.fail("Home hung (no heartbeat)")

    def mark_ready(self, now):
        self.home_ready = True
        self.beat_sig = self.beat_signature()
        self.beat_seen = now
        self.pending = None
        self.persist()
        self.log("Home is ready (after %.1f s)" % (now - self.home_started))
        if self.stage_name() == "current":
            self.tidy("last-good", self.note_good)
        if self.steamos:
            self.tidy("Quick-start backup", remove_file, self.paths.steamos_quick)

    def read_exiting(self):
        """Announced return value from <run>/exiting, only from the most recently started Home; otherwise None."""
        line = read_first_line(self.paths.exiting)
        if not line:
            return None
        parts = line.split()
        try:
            code, pid = int(parts[0]), int(parts[1])
        except (IndexError, ValueError):
            return None
        return code if pid == self.home_spawned else None

    def home_alive(self, now):
        return bool(self.home_pid and self.home_ready and now - self.beat_seen <= self.beat_max_age
                    and self.exiting_seen is None)

    def display_gone(self):
        """Does nobody listen on the X socket from $DISPLAY any more? Then Gamescope has crashed or
        exited. True only in an unambiguous situation; without a local display name (the tests' cage)
        nothing can be checked."""
        path = x_socket_path(self.env.get("DISPLAY", ""), self.x_socket_dir)
        return bool(path) and x_socket_dead(path)

    def session_lost(self, why):
        """Gamescope or its X server is gone. That is not the Home's fault: do not count, no
        backup, do not hand over to Steam (that would have no display either). The session ends
        quickly with an error code; the session management restarts it."""
        if self.steamos:
            self.log("no Gamescope display (%s; DISPLAY=%s): not counted, no backup"
                     % (why, self.env.get("DISPLAY", "") or "not set"))
        else:
            self.log("no Gamescope display (%s; DISPLAY=%s): session ends with %d, without failed start and "
                     "without backup"
                     % (why, self.env.get("DISPLAY", "") or "not set", EXIT_NO_DISPLAY))
        # What was counted shortly before was probably already a consequence (the Home dies
        # with its X connection before the socket has disappeared): take nothing into the next
        # session.
        self.fails = []
        self.pending = None
        self.restart_at = self.poweroff_at = None
        self.persist()
        self.cleanup_reapers(grace=min(self.kill_grace, 3.0))
        self.sink_restore()
        if self.steamos:
            # E104 d: no exit (Valve's counter); the end of the session arrives as SIGTERM
            self.hold("no Gamescope display", self.lost_wait)
            return
        self.exit_code = EXIT_NO_DISPLAY

    def hold(self, why, seconds):
        """SteamOS only: no Home, no Steam; wait until systemd ends the session with SIGTERM."""
        self.log("%s: waiting up to %g s for the session to end (SIGTERM)" % (why, seconds))
        self.state = self.HOME
        self.hold_why = why
        self.hold_until = time.monotonic() + seconds
        self.restart_at = None

    def to_desktop(self):
        """SteamOS only: "end session" means switching to the desktop there (an ended service would come back at once via
        Upholds=). Afterwards the session ends via SIGTERM; if the switch fails,
        Valve's launcher runs as a child."""
        self.pending = None
        self.persist()
        self.cleanup_reapers()
        self.sink_restore()
        self.bt_restore("Switch to desktop")
        if self.run_write([os.path.join(os.path.dirname(SELF), "..", "app", "bin", "couch-switch-desktop")], timeout=30.0):
            self.hold("Switch to desktop requested", self.desktop_wait)
        else:
            self.start_valve("Switch to desktop failed")

    def home_exited(self, code):
        if code == EXIT_NO_DISPLAY:
            # The Home itself determined that $DISPLAY is not a Gamescope Xwayland
            self.session_lost("Home exited with %d" % code)
            return
        if not self.home_ready:
            # Before the first picture nobody can have chosen anything: 0 and 10 are failed starts too.
            self.fail("Failed start: exited with %d before the ready signal" % code)
        elif code == 0 and self.steamos:
            self.log("Home ended the session: SteamOS, switch to the desktop")
            self.to_desktop()
        elif code == 0:
            self.log("Home ended the session")
            self.finish(0)
        elif code == 10:
            uri, mode = self.read_handover()
            self.log("handing over to Steam (uri=%s, back=%s)" % (uri, mode))
            self.pending = None
            self.persist()
            self.to_steam(uri, mode)
        else:
            self.fail("Home crashed (exit code %d)" % code)

    def fail(self, why):
        if self.display_gone():
            self.session_lost(why)
            return
        self.bt_restore(why)
        now, boot = time.monotonic(), self.crash_clock()
        self.fails = [t for t in self.fails if boot - t < self.crash_window] + [boot]
        self.pending = None
        self.persist()
        self.log("%s – %d of %d in %.0f s (%s)" % (why, len(self.fails), self.max_fails,
                                                   self.crash_window, self.stage_name()))
        if len(self.fails) >= self.max_fails:
            self.next_stage()
        else:
            self.restart_at = now + self.restart_delay

    def next_stage(self):
        name = self.stage_name()
        if name == "current":
            self.tidy("last-good", self.drop_good)
        if self.stage_i + 1 < len(self.stages):
            if name == "current":
                # remember, otherwise the user would wait out three failed starts again at every power-on
                self.set_fuse("fuse-current", "Home of this version doesn't start, using previous")
            self.stage_i += 1
            self.fails = []
            self.pending = None
            self.persist()
            self.log("stage %s given up, continuing with %s" % (name, self.stage_name()))
            self.restart_at = time.monotonic()
            return
        self.set_fuse("fuse-launcher", "Home doesn't start (%s), session runs with Steam" % name)
        self.cleanup_reapers()
        self.sink_restore()
        self.exec_fallback("all stages given up, backup fuse-launcher set")

    def read_handover(self):
        try:
            with open(os.path.join(self.paths.run, "handover.json"), encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            return None, "manual"
        if not isinstance(data, dict):
            return None, "manual"
        uri = data.get("uri")
        if not (isinstance(uri, str) and URI_OK.match(uri)):     # ends up on Steam's command line
            uri = None
        env = data.get("env")
        self.handover_env = {k: v for k, v in env.items()
                             if k in HANDOVER_ENV and isinstance(v, str) and HANDOVER_ENV_VALUE.match(v)} \
            if isinstance(env, dict) else {}
        mode = data.get("return")
        return uri, mode if (mode == "on-game-exit" and uri) else "manual"

    # -- own reapers (games of the Home)
    def own_reapers(self, table):
        me = os.getpid()
        return [pid for pid in descendants(table, me)
                if OWN_APPID_MIN <= (reaper_appid(pid, table[pid][1]) or 0) <= OWN_APPID_MAX]

    def cleanup_reapers(self, grace=None):
        self.tidy("clean up reapers", self._cleanup_reapers, grace)

    def _cleanup_reapers(self, grace=None):
        """Before every handover to Steam and at the end of the session: thaw and end the Home's games.

        Only processes from the tree of own reapers (descendants of ours, app ID 0x7F1…), only via
        PIDs. First SIGCONT (a stopped game otherwise hears no SIGTERM), then politely, after
        the grace period SIGKILL to all descendants.
        """
        grace = self.kill_grace if grace is None else grace
        table = proc_table()
        reapers = self.own_reapers(table)
        if not reapers:
            return
        self.log("clearing %d own reapers: %s" % (len(reapers), reapers))
        marks = []
        for reaper in reapers:
            tree = descendants(table, reaper)
            for pid in tree + [reaper]:
                send_signal(pid, signal.SIGCONT)
            send_signal(reaper, signal.SIGTERM)          # our reaper passes it on to all descendants
            for pid in tree:
                if table[pid][0] == reaper:
                    send_signal(pid, signal.SIGTERM)     # the main child directly too, to be safe
            marks.append((reaper, table[reaper][2]))
        end = time.monotonic() + grace
        while time.monotonic() < end:
            self.reap()
            if not any(same_process(pid, start) for pid, start in marks):
                return
            self.nap(0.1)
        table = proc_table()
        for reaper, start in marks:
            if reaper in table and table[reaper][2] == start:
                self.log("reaper %d doesn't respond, SIGKILL to its tree" % reaper)
                for pid in descendants(table, reaper) + [reaper]:
                    send_signal(pid, signal.SIGKILL)
        end = time.monotonic() + 3.0
        while time.monotonic() < end:
            self.reap()
            if not any(same_process(pid, start) for pid, start in marks):
                return
            self.nap(0.1)

    # -- Steam
    def steam_env(self):
        env = dict(self.env)
        shims = os.path.join(SESSION_DIR, "shims")
        if os.path.isdir(shims):       # "Switch to desktop" in Steam leads back to the Home this way
            env["PATH"] = shims + os.pathsep + env.get("PATH", os.defpath)
        return env

    def sentinel(self, var):
        """Path of the sentinel file from the session environment; in check mode only inside the cage."""
        path = self.env.get(var)
        if not path:
            return None
        root = self.env.get("COUCH_TEST_ROOT")
        if self.test and not (root and os.path.realpath(path).startswith(os.path.realpath(root) + os.sep)):
            return None
        return path

    def clear_sentinels(self):
        for var in ("STEAMOS_STEAM_REBOOT_SENTINEL", "STEAMOS_STEAM_SHUTDOWN_SENTINEL"):
            path = self.sentinel(var)
            if path and remove_file(path):
                self.log("old sentinel file removed: " + path)

    def to_steam(self, uri, mode):
        """Home has already ended: clean up, restore sound, start Steam as a child."""
        self.cleanup_reapers()
        self.sink_restore()
        self.bt_restore("Handover to Steam")
        self.state = self.STEAM
        self.tidy("old sentinel files", self.clear_sentinels)
        base = self.guard(self.steam_cmd)          # without SteamOS the same as fallback_cmd
        # Always Big Picture (E53, 2026-10-18): the invisible Steam client (-silent) left the picture
        # black (Steam then does not set GAMESCOPECTRL_BASELAYER_APPID, and during a Steam
        # update nothing was visible at all). But Big Picture swallows the address on a cold start
        # sometimes; then tick_steam sends it to the running Steam once more (resend_uri).
        argv = base + ([uri] if uri else [])
        env = self.steam_env()
        if uri and mode == "on-game-exit":
            env.update(self.handover_env)
        now = time.monotonic()
        self.steam_started = now
        self.steam_uri = uri if (uri and mode == "on-game-exit" and base != list(NOOP)) else None
        self.steam_resends = list(self.steam_resend_after) if self.steam_uri else []
        self.game_phase = "appear" if mode == "on-game-exit" else None
        self.gone_since = None
        self.next_game_scan = now + self.steam_scan
        self.shutdown_stage = 0
        self.steam_pid = self.spawn(argv, env)
        self.known.add(self.steam_pid)
        self.log("Steam started (PID %d): %s" % (self.steam_pid, shlex.join(argv)))

    def steam_reapers(self):
        table = proc_table()
        return [pid for pid in descendants(table, self.steam_pid)
                if reaper_appid(pid, table[pid][1]) is not None]

    def request_steam_shutdown(self, why):
        if self.shutdown_stage or not self.steam_pid:
            return
        argv = self.guard(self.shutdown_cmd)
        self.log("asking Steam to end (%s): %s" % (why, shlex.join(argv)))
        self.spawn(argv, self.steam_env())      # return value irrelevant, reap() collects it
        self.shutdown_stage, self.shutdown_at = 1, time.monotonic()

    def start_valve(self, why):
        """SteamOS only: Valve's steam-launcher as a child instead of exit or exec (E104 d). The supervisor stays
        the main process of the service and ends Steam calmly itself on SIGTERM. With the unchanged
        session environment (without shims): "Switch to desktop" in Steam then takes Valve's way."""
        self.log("SteamOS: Valve's launcher as a child (%s)" % why)
        self.bt_restore("Falling back to Valve's launcher")
        if self.watcher is None:
            self.watcher = Watcher(self)
        self.state = self.STEAM
        self.valve = True
        self.valve_exec_at = None
        self.hold_until = None
        self.restart_at = self.poweroff_at = None
        argv = self.guard(self.fallback_cmd)
        now = time.monotonic()
        self.steam_started = now
        self.steam_uri = None
        self.steam_resends = []
        self.game_phase = None
        self.gone_since = None
        self.shutdown_stage = 0
        self.steam_pid = self.spawn(argv, dict(self.env))
        self.known.add(self.steam_pid)
        self.log("Valve's launcher started (PID %d): %s" % (self.steam_pid, shlex.join(argv)))

    def tick_steam(self, now):
        if self.steam_pid is None and self.valve:
            # SteamOS only: Valve's launcher ended by itself. If no SIGTERM came within the grace period (switch to the
            # desktop), the supervisor turns into it: from then on it is Valve's session.
            if self.valve_exec_at is not None and now >= self.valve_exec_at:
                self.valve_exec_at = None
                self.exec_valve_now("Valve's launcher exited on its own")
            return
        code = self.exited.pop(self.steam_pid, None)
        if code is not None:
            self.known.discard(self.steam_pid)
            self.steam_pid = None
            self.steam_exited(code)
            return
        if self.shutdown_stage == 1 and now - self.shutdown_at > self.steam_shutdown_wait:
            # Steam does not heed the request: end its tree (our child and its descendants)
            table = proc_table()
            self.steam_tree = [(pid, table[pid][2]) for pid in [self.steam_pid] + descendants(table, self.steam_pid)
                               if pid in table]
            self.log("Steam doesn't end, SIGTERM to %d processes" % len(self.steam_tree))
            for pid, _start in self.steam_tree:
                send_signal(pid, signal.SIGTERM)
            self.shutdown_stage, self.shutdown_at = 2, now
        if self.shutdown_stage or self.game_phase is None or now < self.next_game_scan:
            return
        self.next_game_scan = now + self.steam_scan
        running = self.steam_reapers()
        if self.game_phase == "appear":
            if running:
                self.game_phase = "gone"
                self.log("Steam game is running (reaper %s)" % running)
            elif self.steam_resends and now - self.steam_started >= self.steam_resends[0]:
                # Big Picture swallowed the address on a cold start: send it to the running Steam
                # once more (a second steam invocation passes it on via its IPC)
                self.steam_resends.pop(0)
                argv = [self.guard(self.steam_cmd)[0], self.steam_uri]
                self.log("no game yet after %.0f s: sending the address to Steam again: %s"
                         % (now - self.steam_started, shlex.join(argv)))
                self.spawn(argv, self.steam_env())
            elif now - self.steam_started > self.steam_game_wait:
                self.game_phase = None
                self.log("no game started within %.0f s: Steam stays open" % self.steam_game_wait)
        elif running:
            self.gone_since = None
        elif self.gone_since is None:
            self.gone_since = now      # wait briefly: setup steps run in their own reapers
        elif now - self.gone_since >= self.steam_game_gone:
            self.game_phase = None
            self.request_steam_shutdown("Game ended")

    def tick_steam_kill(self, now):
        """Last stage for a hanging Steam; keeps running even when the start script is already gone."""
        if self.shutdown_stage == 2 and now - self.shutdown_at > self.kill_grace:
            left = [pid for pid, start in self.steam_tree if same_process(pid, start)]
            if left:
                self.log("SIGKILL to %d remaining Steam processes" % len(left))
                for pid in left:
                    send_signal(pid, signal.SIGKILL)
            self.shutdown_stage, self.steam_tree = 3, []

    def steam_exited(self, code):
        self.log("Steam ended (return value %d)" % code)
        if self.shutdown_stage < 2:
            self.shutdown_stage = 0
        if self.valve:
            # SteamOS only: wait briefly for a SIGTERM (Valve's "Switch to desktop" first ends Steam,
            # then the session), otherwise Steam would be started again right in the middle of the switch
            self.valve_exec_at = time.monotonic() + self.valve_restart_wait
            return
        for var, method in (("STEAMOS_STEAM_REBOOT_SENTINEL", "Reboot"),
                            ("STEAMOS_STEAM_SHUTDOWN_SENTINEL", "PowerOff")):
            path = self.sentinel(var)
            if path and os.path.lexists(path):
                # Steam wanted to restart or power off. The file stays: the session
                # evaluates it itself once more after our end (second safety net).
                self.log("sentinel %s is present: %s via logind" % (path, method))
                self.sink_restore()
                self.tidy("logind", self.logind, method)
                if self.steamos:
                    self.hold("Steam wanted %s" % ("restart" if method == "Reboot" else "power off"),
                              self.poweroff_wait)
                    return
                self.exit_code = 0
                return
        if os.path.lexists(self.paths.disabled):
            if self.steamos:
                self.sink_restore()
                self.start_valve("Kill switch present")
                return
            self.log("Kill switch present: session ends with Steam")
            self.sink_restore()
            self.exit_code = code
            return
        self.state = self.HOME
        self.restart_at = time.monotonic()

    # -- Emergency handle, power button, power off
    def on_chord(self, source):
        if self.valve:
            # SteamOS in fallback only: the Home does not come back in this session (emergency switch, backup)
            self.log("emergency exit (%s): fallback to Valve's launcher is running, nothing to do" % source)
            return
        if self.state == self.HOME:
            self.log("Emergency exit (%s): ending Home, starting Steam" % source)
            self.stop_home("Emergency shortcut")
            self.pending = None
            self.persist()
            # A wait for SIGTERM (SteamOS, hold) also ends: otherwise after Steam everything would stay black until its timeout
            # expires, instead of the Home coming up
            self.restart_at = self.poweroff_at = self.hold_until = None
            self.to_steam(None, "manual")
        elif self.state == self.STEAM:
            self.log("Emergency exit (%s): ending Steam, then Home" % source)
            self.game_phase = None
            self.request_steam_shutdown("Emergency shortcut")

    def send_control(self, line):
        """One line to the Home's check-mode control; never blocking."""
        dirfd = None
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM | socket.SOCK_CLOEXEC)
        try:
            address = os.path.join(self.paths.run, "control.sock")
            if len(os.fsencode(address)) > 100:      # sun_path holds 107 bytes: go via the folder
                dirfd = os.open(self.paths.run, os.O_PATH | os.O_DIRECTORY)
                address = "/proc/self/fd/%d/control.sock" % dirfd
            sock.settimeout(0.5)
            sock.connect(address)
            sock.sendall((line + "\n").encode("ascii"))
            return True
        except OSError:
            return False
        finally:
            sock.close()
            if dirfd is not None:
                os.close(dirfd)

    @staticmethod
    def suspended_total():
        """Seconds the machine has spent in sleep mode since boot (BOOTTIME counts them,
        MONOTONIC does not). If the value grows, the machine has just woken up."""
        try:
            return time.clock_gettime(time.CLOCK_BOOTTIME) - time.clock_gettime(time.CLOCK_MONOTONIC)
        except (AttributeError, OSError):
            return 0.0

    def note_wake(self, now, total=None):
        total = self.suspended_total() if total is None else total
        if total - self.suspended > 1.0:
            self.woke_at = now
            self.power_lone = None
            self.log("aufgewacht (Ruhemodus %.0f s)" % (total - self.suspended))
        self.suspended = total

    def on_power(self, now=None):
        """E38 (version of 2026-10-14): if the Home is alive, every press goes to the Home; there
        the core asks before powering off (second press = prompt, third = confirmed). The
        supervisor then never powers off itself. Without a living Home nobody can ask: only a
        second press within COUCH_POWER_CONFIRM powers off, a single one never."""
        now = time.monotonic() if now is None else now
        if self.state != self.HOME:
            return                     # under Steam steamos-powerbuttond does the work
        if self.woke_at is not None and now - self.woke_at < self.power_wake_guard:
            # The press that woke the machine still arrives here: it may neither open the
            # menu nor count as a second press.
            self.log("power button right after waking up: ignored")
            return
        if self.home_alive(now):
            if self.send_control("power-key"):
                self.power_lone = None          # a press passed to the Home is not a first one "without Home"
                self.log("power button handed to Home (Home asks before powering off)")
                return
            self.log("power button: control.sock doesn't respond")
        if self.power_lone is not None and now - self.power_lone <= self.power_confirm:
            # Second press without a living Home: the way without pad and without picture. Otherwise only
            # the long press = hard off would remain.
            self.power_lone = None
            self.power_off("Power button pressed twice, no live Home")
            return
        self.power_lone = now
        self.log("power button without a live Home: only noted, another press within %.0f s powers off"
                 % self.power_confirm)

    def logind(self, method):
        return self.run_write(["busctl", "--system", "call", "org.freedesktop.login1",
                               "/org/freedesktop/login1", "org.freedesktop.login1.Manager",
                               method, "b", "false"])     # false = never ask for a password

    def power_off(self, why):
        self.log("shutting down: " + why)
        self.stop_home("Turn off")
        self.pending = None
        self.persist()
        self.cleanup_reapers()
        self.sink_restore()
        self.tidy("logind", self.logind, "PowerOff")
        # If the power-off does not take effect, the Home starts again after the wait.
        self.poweroff_at = time.monotonic()
        self.restart_at = None

    # -- End
    def finish(self, code):
        self.pending = None
        self.persist()
        self.cleanup_reapers()
        self.sink_restore()
        self.bt_restore("Sitzungsende")
        self.exit_code = code

    def end_by_signal(self):
        self.log("signal %d: ending the session" % self.term_signal)
        self.stop_home("Signal")
        if self.steam_pid:
            self.request_steam_shutdown("Signal")
            self.wait_exit(self.steam_pid, self.kill_grace)
        self.finish(0)

    def exec_fallback(self, why):
        """Replaces the supervisor with the fallback command, with the unchanged session environment.
        On SteamOS it returns: there Valve's launcher runs as a child (E104 d)."""
        if self.steamos:
            self.start_valve(why)
            return
        self.log("handing the session over to: %s (%s)" % (shlex.join(self.fallback_cmd), why))
        self.bt_restore("Handover to the fallback")
        if self.watcher:
            self.watcher.close_all()
        exec_fallback(self.guard(self.fallback_cmd), self.test)

    def exec_valve_now(self, why):
        """SteamOS only: the supervisor turns into Valve's launcher (exec), e.g. after it ended as a child
        by itself. A quick end after that is Valve's business (its counter, its repair)."""
        self.log("handing the session over to Valve's launcher: %s (%s)" % (shlex.join(self.fallback_cmd), why))
        self.sink_restore()
        if self.watcher:
            self.watcher.close_all()
        exec_fallback(self.guard(self.fallback_cmd), self.test)

    def quick_start_guard(self):
        """SteamOS only: if <state>/steamos-quick holds a start from at most quick_window seconds ago whose
        Home never became ready, this is the second quick start: set the fuse (True). Valve's counter unpacks
        Steam anew only at the third short run; our fuse takes effect before that."""
        now = time.time()
        try:
            with open(self.paths.steamos_quick, encoding="utf-8", errors="replace") as f:
                stamps = [float(x) for x in f.read().split()[:20]]
        except (OSError, ValueError):
            stamps = []
        recent = [t for t in stamps if 0.0 <= now - t < self.quick_window]
        if not recent:
            return False
        self.log("second start without ready signal within %.0f s (last one %.0f s ago)"
                 % (self.quick_window, now - max(recent)))
        self.set_fuse("fuse-launcher", "SteamOS: second quick start without ready signal")
        remove_file(self.paths.steamos_quick)
        return True

    def note_quick(self):
        if not write_atomic(self.paths.steamos_quick, "%.1f\n" % time.time(), 0o644):
            self.log("steamos-quick is not writable: " + self.paths.steamos_quick)

    # -- Loop
    def test_raise(self, where):
        if self.raise_at == where:
            self.raise_at = ""
            raise RuntimeError("Test: intentional error (%s)" % where)

    def watch(self, events, now):
        """Serve the watcher. Its failure costs only the watcher: a healthy Home keeps running,
        and a hanging one is still caught by the heartbeat."""
        try:
            for fd, flags in events:
                if not self.watcher.on_fd(fd, flags, now):
                    try:
                        self.poller.unregister(fd)
                    except (KeyError, OSError, ValueError):
                        pass
            self.test_raise("watcher")
            return self.watcher.tick(now)
        except Exception:
            self.watch_errors += 1
            self.log("Error in the input watcher (%d):\n%s" % (self.watch_errors, traceback.format_exc()))
            old, self.watcher = self.watcher, Watcher(self)
            for dev in list(old.devices.values()):
                try:
                    old.drop(dev, "Error in the watchdog")
                except Exception:
                    pass
            if self.watch_errors >= 5:
                self.log("input watcher switched off: emergency exit and power button have no effect")
                self.watcher.next_scan = float("inf")
            else:
                self.watcher.next_scan = now + self.rescan * 5      # try again a bit later
            return []

    def loop_once(self):
        events = []
        for fd, flags in self.poller.poll(int(self.tick * 1000)):
            if fd == self.wake_r:
                try:
                    os.read(self.wake_r, 512)
                except OSError:
                    pass
            else:
                events.append((fd, flags))
        self.reap()
        if self.term_signal is not None:
            self.end_by_signal()
            return
        now = time.monotonic()
        self.note_wake(now)
        for action, source in self.watch(events, now):
            if action == "chord":
                self.on_chord(source)
            else:
                self.on_power(now)
            if self.exit_code is not None:
                return
        self.tick_steam_kill(now)
        if self.state == self.HOME:
            self.tick_home(now)
            if self.home_ready and self.home_pid:
                self.test_raise("home")
        elif self.state == self.STEAM:
            self.tick_steam(now)
            if self.steam_pid and now - self.steam_started > 0.3:
                self.test_raise("steam")
        self.test_raise("loop")

    def run(self):
        self.setup()
        self.log("Start: version %s, PID %d%s" % (self.id, os.getpid(), ", test mode" if self.test else ""))
        self.test_raise("start")
        self.tidy("short-session counter", self.short_session_marker)
        self.bt_restore("Session start")
        self.begin()
        while self.exit_code is None:
            self.loop_once()
        self.log("end with return value %d" % self.exit_code)
        return self.exit_code

    def begin(self):
        """First step of the session. Every exec_fallback here only returns on SteamOS (Valve's
        launcher then runs as a child), otherwise never."""
        if os.path.lexists(self.paths.disabled):
            return self.exec_fallback("Kill switch " + self.paths.disabled)
        if self.fuse_valid("fuse-launcher"):
            return self.exec_fallback("backup fuse-launcher set")
        if self.steamos and self.tidy("Quick-start backup", self.quick_start_guard):
            return self.exec_fallback("quick-start backup set")
        self.stages = self.build_stages()
        if not self.stages:
            return self.exec_fallback("no startable Home")
        self.tidy("releases-in-use", self.note_in_use)
        if len(self.stages) > 1 and self.fuse_valid("fuse-current"):
            self.stage_i = 1
            self.log("backup fuse-current set: starting with previous")
        self.sink_at_start()
        self.watcher = Watcher(self)
        self.load_fails()
        self.state = self.HOME
        if len(self.fails) >= self.max_fails:
            self.next_stage()
        elif os.path.lexists(self.paths.start_steam):
            # Soft choice from the settings (E26): start with Steam, but stay awake.
            # Emergency handle and Steam's end lead into the Home.
            self.log("choice start-steam present: session begins with Steam Big Picture")
            self.to_steam(None, "manual")
        else:
            self.start_home()
        return None


# ----------------------------------------------------------------------------- last stage
def restore_signals():
    """Python ignores SIGPIPE and SIGXFSZ; what is ignored survives exec. Children should see the normal case."""
    for name in ("SIGPIPE", "SIGXFSZ"):
        signum = getattr(signal, name, None)
        if signum is not None:
            try:
                signal.signal(signum, signal.SIG_DFL)
            except (OSError, ValueError):
                pass


def exec_fallback(argv, test=False):
    """execvp of the fallback command with the session environment. Never returns."""
    try:
        signal.set_wakeup_fd(-1)
    except (OSError, ValueError):
        pass
    try:    # Steam must not start as a subreaper of foreign orphans
        ctypes.CDLL(None).prctl(PR_SET_CHILD_SUBREAPER, 0, 0, 0, 0)
    except (OSError, AttributeError):
        pass
    restore_signals()
    tries = [argv]
    if not test:                       # default and fixed path as further attempts; never in check mode
        default = shlex.split(DEFAULT_FALLBACK)
        tries += [default, ["/usr/bin/steam"] + default[1:]]
    for cmd in tries:
        try:
            sys.stderr.flush()
            os.execvpe(cmd[0], cmd, SESSION_ENV)
        except OSError as e:
            try:
                sys.stderr.write("couch-supervisor: %s not executable: %s\n" % (cmd[0], e))
            except (OSError, ValueError):
                pass
    # Nothing executable: end quickly. Then the session's own safety net takes effect
    # (short-session counter -> short_session_recover), instead of a dark screen.
    os._exit(1)


def panic(sup, info):
    """Unexpected error in the supervisor: stop the Home, then the fallback command. Never returns."""
    text = ""
    try:
        text = "".join(traceback.format_exception(*info))
        sup.state = "ERROR"
        sup.log("unexpected error, switching to fallback:\n" + text)
    except BaseException:
        try:                           # without a supervisor object at least into the journal
            sys.stderr.write("couch-supervisor: unexpected error before start:\n" + text)
            sys.stderr.flush()
        except BaseException:
            pass
    home, steam = getattr(sup, "home_pid", None), getattr(sup, "steam_pid", None)
    try:
        if home:
            send_signal(home, signal.SIGTERM)
            end = time.monotonic() + 3.0
            while time.monotonic() < end:
                try:
                    if os.waitpid(home, os.WNOHANG)[0] == home:
                        break
                except ChildProcessError:
                    break
                time.sleep(0.05)
            else:
                send_signal(home, signal.SIGKILL)
    except BaseException:
        pass
    try:
        if getattr(sup, "wake_r", None) is not None:
            sup.cleanup_reapers(grace=3.0)
    except BaseException:
        pass
    if SESSION_ENV.get("COUCH_PLATFORM") == "steamos":
        steamos_last_resort(sup, steam)        # never returns
    if steam:
        # Steam is already running as our child. A second invocation would only attach to the running one
        # and end immediately (= end of session). So just wait until it ends by itself.
        code = getattr(sup, "exited", {}).get(steam)
        while code is None:
            try:
                _pid, status = os.waitpid(steam, 0)
                code = os.waitstatus_to_exitcode(status)
                code = code if code >= 0 else 128 - code
            except InterruptedError:
                continue
            except ChildProcessError:
                code = 0                   # already collected
            except BaseException:
                code = 1                   # never get stuck in a loop
        os._exit(code & 0xFF)
    try:
        argv = sup.guard(sup.fallback_cmd)
        test = sup.test
    except BaseException:
        test = bool(SESSION_ENV.get("COUCH_TEST_ROOT")) or SESSION_ENV.get("COUCH_TEST") == "1"
        argv = list(NOOP) if test else shlex.split(DEFAULT_FALLBACK)
    exec_fallback(argv, test)


def steamos_last_resort(sup, steam=None):
    """SteamOS (E104 d) after an unexpected error: the supervisor stays the main process of the service,
    with Valve's launcher as a child (or the already running Steam), and ends only on SIGTERM. Then it asks
    Steam to end, as Valve's ExecStop would. If the child ends by itself, it turns into Valve's launcher
    (exec). Standard library and own signals only, no supervisor loop. Never returns."""
    try:
        test = bool(sup.test)
        valve = sup.guard(sup.fallback_cmd)
        shutdown = sup.guard(sup.shutdown_cmd)
        grace = sup.kill_grace
        restart_wait = sup.valve_restart_wait
    except BaseException:
        test = bool(SESSION_ENV.get("COUCH_TEST_ROOT")) or SESSION_ENV.get("COUCH_TEST") == "1"
        valve = list(NOOP) if test else shlex.split(SESSION_ENV.get("COUCH_FALLBACK_CMD") or DEFAULT_FALLBACK)
        shutdown = list(NOOP) if test else shlex.split(DEFAULT_SHUTDOWN)
        grace, restart_wait = 8.0, 5.0
    term = []
    try:
        signal.set_wakeup_fd(-1)
    except (OSError, ValueError):
        pass
    for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        try:
            signal.signal(signum, lambda s, _f: term.append(s))
        except (OSError, ValueError):
            pass

    def launch(argv):
        pid = os.fork()
        if pid == 0:
            try:
                restore_signals()
                os.execvpe(argv[0], argv, SESSION_ENV)
            except BaseException:
                pass
            os._exit(127)
        return pid

    def gone(pid, wait):
        end = time.monotonic() + wait
        while True:
            try:
                if os.waitpid(pid, os.WNOHANG)[0] == pid:
                    return True
            except ChildProcessError:
                return True
            except OSError:
                pass
            if time.monotonic() >= end or (term and wait == float("inf")):
                return False
            time.sleep(0.2)

    child = steam
    if not child:
        try:
            child = launch(valve)
        except OSError:
            child = None
    while child and not term:
        if gone(child, float("inf")):
            child = None
    if term:
        # End of session: ask Steam politely, then its tree via SIGTERM, finally SIGKILL (own children only)
        if child:
            try:
                helper = launch(shutdown)
                gone(helper, 5.0)
            except OSError:
                pass
            if not gone(child, grace):
                for pid in descendants(proc_table(), child) + [child]:
                    send_signal(pid, signal.SIGTERM)
                if not gone(child, 3.0):
                    send_signal(child, signal.SIGKILL)
                    gone(child, 2.0)
        os._exit(0)
    # Child ended by itself: wait briefly for a SIGTERM (switch to the desktop), then Valve's session
    end = time.monotonic() + restart_wait
    while not term and time.monotonic() < end:
        time.sleep(0.1)
    if term:
        os._exit(0)
    exec_fallback(valve, test)


# ----------------------------------------------------------------------------- Command line
def status(sup):
    p = sup.paths
    sup.log = lambda _text: None       # only display, write nothing to the log
    print("Version:      %s  (%s)" % (sup.id, RELEASE))
    stages = sup.build_stages()
    print("Stages:       %s -> Steam" % (" -> ".join("%s [%s]" % (n, shlex.join(c)) for n, c in stages) or "(no Home)"))
    print("Fallback:     %s" % shlex.join(sup.fallback_cmd))
    if sup.steamos:
        quick = "present" if os.path.lexists(p.steamos_quick) else "aus"
        print("Platform:     SteamOS (ends only on SIGTERM; quick-start backup %s)" % quick)
    print("Kill switch:  %s  (%s)" % ("SET" if os.path.lexists(p.disabled) else "aus", p.disabled))
    print("Start:        %s  (%s)" % ("with Steam Big Picture, then Home" if os.path.lexists(p.start_steam)
                                      else "with Home", p.start_steam))
    for name in ("fuse-launcher", "fuse-current"):
        path = p.fuse(name)
        if os.path.lexists(path):
            owner = read_first_line(path)
            valid = "applies" if (not owner or owner == sup.id) else "stale (for %s), dropped at next start" % owner
            print("Backup:       %s SET, %s" % (name, valid))
        else:
            print("Backup:       %s off" % name)
    try:
        with open(p.fails, encoding="utf-8") as f:
            print("Failed starts: %s" % f.read().strip())
    except OSError:
        print("Failed starts: none")
    print("Log:          %s" % p.log)
    # What the watcher would read (read only from the device list, nothing opened)
    if sup.test:
        print("Watcher:      test mode, only reads COUCH_WATCH_DEVICES=%s" % sup.env.get("COUCH_WATCH_DEVICES", ""))
    else:
        try:
            with open("/proc/bus/input/devices", encoding="utf-8", errors="replace") as f:
                found = parse_input_devices(f.read())
        except OSError:
            found = []
        for node, kind, name in found:
            readable = "readable" if os.access("/dev/input/" + node, os.R_OK) else "NOT readable"
            print("Watcher:      %s %s (%s, %s)" % ("Emergency exit on" if kind == "pad" else "Power button", node, name, readable))
        if not any(kind == "pad" for _node, kind, _name in found):
            print("Watcher:      no pad with PS, Create and Options buttons connected (emergency exit only after connecting)")
    return 0


def reset(sup):
    p = sup.paths
    names = []
    try:
        names = [n for n in os.listdir(p.state) if n.startswith("fuse-") or n == "failed-starts"]
    except OSError:
        pass
    for name in sorted(names):
        if remove_file(os.path.join(p.state, name)):
            print("deleted: " + os.path.join(p.state, name))
    print("backups reset")
    return 0


def main(argv):
    arg = argv[1] if len(argv) > 1 else ""
    if arg == "--selftest":
        ctypes.CDLL(None).prctl
        select.poll()
        print("ok")
        return 0
    if SESSION_ENV.get("COUCH_TEST") == "1" and not SESSION_ENV.get("COUCH_TEST_ROOT"):
        # Check mode without a check folder: all locations would point to the user's real folders (backups,
        # counters, runtime files). Then do nothing at all, not even --reset.
        sys.stderr.write("couch-supervisor: COUCH_TEST=1 without COUCH_TEST_ROOT. Test mode needs its folder; "
                         "nothing done.\n")
        return EXIT_NOT_IN_SESSION
    if arg in ("--status", "--reset"):
        try:
            sys.stdout.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass
        return status(Supervisor()) if arg == "--status" else reset(Supervisor())
    if arg:
        sys.stderr.write(__doc__)
        return 2
    if not SESSION_ENV.get("GAMESCOPE_WAYLAND_DISPLAY") and SESSION_ENV.get("COUCH_PLATFORM") == "steamos":
        # E104 d: Started from Valve's service, but without a Gamescope environment. An exit with 2 would count towards Valve's
        # short-session counter; better to go straight to Valve's launcher.
        sys.stderr.write("couch-supervisor: SteamOS without GAMESCOPE_WAYLAND_DISPLAY: handing over to Valve's launcher\n")
        test = bool(SESSION_ENV.get("COUCH_TEST_ROOT")) or SESSION_ENV.get("COUCH_TEST") == "1"
        try:
            argv = Supervisor().guard(shlex.split(SESSION_ENV.get("COUCH_FALLBACK_CMD") or DEFAULT_FALLBACK))
        except Exception:
            argv = list(NOOP) if test else shlex.split(DEFAULT_FALLBACK)
        exec_fallback(argv, test)
    if not SESSION_ENV.get("GAMESCOPE_WAYLAND_DISPLAY"):
        # Started by hand in a terminal: without Gamescope the Home would end three times, the
        # backup would lapse, and finally Steam Big Picture would start on the desktop.
        sys.stderr.write("couch-supervisor: This is not a Game Mode session (GAMESCOPE_WAYLAND_DISPLAY missing). "
                         "Nothing started.\nView status: couch-session --status\n")
        return EXIT_NOT_IN_SESSION
    sup = None
    try:
        sup = Supervisor()
        return sup.run()
    except SystemExit:
        raise
    except BaseException:
        panic(sup, sys.exc_info())
        return 1                       # unreachable: panic does not return


if __name__ == "__main__":
    code = main(sys.argv)
    try:
        sys.stdout.flush()
        sys.stderr.flush()
    except (OSError, ValueError):
        pass
    os._exit(code)                     # without the interpreter's cleanup work, which could still hang
