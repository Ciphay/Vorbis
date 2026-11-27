"""What runs in the terminal (pure Python, no GTK): start-menu commands, environment, pseudo-terminal.

The start menu (term.js) sends an identifier from ACTIONS; argv_for() turns it into the command.
Claude Code runs in the home folder like in the desktop terminal, so that "Continue" (--continue) finds
the conversations from there.
"""
from __future__ import annotations

import errno
import fcntl
import os
import pty
import shutil
import signal
import struct
import subprocess
import termios

# Identifier -> (program, switch). "shell" is the user's command line.
ACTIONS = {
    "continue": ("claude", ["--continue"]),
    "resume": ("claude", ["--resume"]),
    "new": ("claude", []),
    "update": ("claude", ["update"]),
    "shell": ("bash", ["-l"]),
}

# Only set the console resp. this window; the program in the terminal should not inherit them
DROP_ENV = ("GDK_BACKEND", "GDK_SCALE", "WEBKIT_FORCE_VBLANK_TIMER", "DISABLE_GAMESCOPE_WSI", "PYTHONDONTWRITEBYTECODE",
            "COUCH_PYTHON", "COUCH_LANG")
DROP_PREFIX = ("COUCH_TERM_",)
# Markers of a running Claude Code session: if inherited (console restarted from a Claude terminal),
# the new Claude would take itself for a sub-session and not save a conversation
CLAUDE_MARKERS = ("CLAUDECODE", "CLAUDE_PID", "CLAUDE_EFFORT", "AI_AGENT", "CLAUDE_CODE_CHILD_SESSION",
                  "CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_SESSION_ATTENDED", "CLAUDE_CODE_ENTRYPOINT",
                  "CLAUDE_CODE_EXECPATH", "CLAUDE_CODE_MESSAGING_SOCKET", "CLAUDE_CODE_MESSAGING_TOKEN",
                  "CLAUDE_CODE_BRIDGE_SESSION_ID", "CLAUDE_CODE_SSE_PORT")
MIN_COLS, MIN_ROWS = 20, 5


def search_path(env: dict, home: str) -> str:
    """PATH with ~/.local/bin (Claude Code installs itself there), without duplicates."""
    parts = [p for p in env.get("PATH", "/usr/local/bin:/usr/bin:/bin").split(":") if p]
    local = os.path.join(home, ".local", "bin")
    if local not in parts:
        parts.insert(0, local)
    return ":".join(parts)


def child_env(env: dict, home: str, app_dir: str = "") -> dict:
    """Environment for the program in the terminal: like the app's, without the switches for GTK/WebKit
    and without the own folder in PYTHONPATH (only bin/couch-terminal sets that)."""
    out = {k: v for k, v in env.items()
           if k not in DROP_ENV and k not in CLAUDE_MARKERS and not k.startswith(DROP_PREFIX)}
    if app_dir and out.get("PYTHONPATH"):
        rest = [p for p in out["PYTHONPATH"].split(":") if p and os.path.realpath(p) != os.path.realpath(app_dir)]
        if rest:
            out["PYTHONPATH"] = ":".join(rest)
        else:
            del out["PYTHONPATH"]
    out["TERM"] = "xterm-256color"
    out["COLORTERM"] = "truecolor"
    out["HOME"] = home
    out["PATH"] = search_path(env, home)
    return out


def autorun(env: dict) -> str:
    """Start mode from COUCH_TERM_RUN (an identifier from ACTIONS), otherwise "". E141: "continue" when Claude Code starts with
    Vorbis OS; the child does not inherit the variable (DROP_PREFIX)."""
    action = str(env.get("COUCH_TERM_RUN") or "")
    return action if action in ACTIONS else ""


def argv_for(action: str, env: dict) -> list[str] | None:
    """Command for an identifier; None if the identifier or the program does not exist."""
    if action not in ACTIONS:
        return None
    program, args = ACTIONS[action]
    exe = shutil.which(program, path=env.get("PATH"))
    return [exe, *args] if exe else None


def clamp_size(cols, rows) -> tuple[int, int]:
    try:
        cols, rows = int(cols), int(rows)
    except (TypeError, ValueError):
        cols, rows = 80, 24
    return max(MIN_COLS, min(cols, 1000)), max(MIN_ROWS, min(rows, 500))


class Pty:
    """A program on a pseudo-terminal. Reading and writing without blocking; the window
    watches fd (GLib) and the process (pid)."""

    def __init__(self, argv: list[str], cwd: str, env: dict, cols: int, rows: int):
        master, slave = pty.openpty()
        try:
            self._set_size(slave, cols, rows)
            # setsid -c: own session with the terminal as controlling terminal (Ctrl+C, size,
            # hangup). Without preexec_fn, which is not safe in a program with threads (GTK)
            self.proc = subprocess.Popen(["setsid", "-c", *argv], stdin=slave, stdout=slave, stderr=slave,
                                         cwd=cwd, env=env, close_fds=True)
        except BaseException:
            os.close(master)
            raise
        finally:
            os.close(slave)
        os.set_blocking(master, False)
        self.fd = master
        self.pid = self.proc.pid
        self._pending = b""

    @staticmethod
    def _set_size(fd: int, cols: int, rows: int) -> None:
        fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))

    def resize(self, cols: int, rows: int) -> None:
        if self.fd >= 0:
            self._set_size(self.fd, cols, rows)        # the kernel sends SIGWINCH to the foreground group

    def read(self, limit: int = 65536) -> bytes | None:
        """What the program has written; b"" = nothing right now, None = end (program gone)."""
        try:
            return os.read(self.fd, limit) or None
        except BlockingIOError:
            return b""
        except OSError as e:
            if e.errno == errno.EIO:                    # Linux: all writers closed
                return None
            raise

    def write(self, data: bytes) -> bool:
        """Input to the program. False if something is still waiting (flush() later)."""
        self._pending += data
        return self.flush()

    def flush(self) -> bool:
        while self._pending and self.fd >= 0:
            try:
                n = os.write(self.fd, self._pending)
            except BlockingIOError:
                return False
            except OSError:
                self._pending = b""                     # program gone: input is discarded
                return True
            self._pending = self._pending[n:]
        return True

    def signal(self, sig: int = signal.SIGHUP) -> None:
        """To the whole session (the program and everything it started)."""
        try:
            os.killpg(self.pid, sig)
        except (ProcessLookupError, PermissionError):
            pass

    def close(self) -> None:
        if self.fd >= 0:
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = -1
