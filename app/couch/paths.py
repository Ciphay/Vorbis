"""All places where couch reads and writes. Paths are written out nowhere else.

With COUCH_TEST_ROOT=<R> all five runtime locations lie under <R> (config, data, state, run,
cache); so no test writes into the user's real folders. Path comparisons always go through
realpath, because /home on this system is a link to /var/home.
"""
from __future__ import annotations

import os
import pwd
import re
import shutil

_PKG_DIR = os.path.dirname(os.path.realpath(__file__))      # <release>/app/couch


# ---------------------------------------------------------------- Test mode
def test_root() -> str | None:
    return os.environ.get("COUCH_TEST_ROOT") or None


def test_mode() -> bool:
    """Test mode: nothing may change the machine (system.run_write only logs).
    The one definition for the whole home; settings backends and input ask here."""
    return bool(test_root()) or os.environ.get("COUCH_TEST") == "1"


def test_mode_incomplete() -> bool:
    """COUCH_TEST=1 without COUCH_TEST_ROOT: test mode, but all locations pointed to the real
    folders. Home and supervisor do not start like that (main.main, supervisor.main)."""
    return os.environ.get("COUCH_TEST") == "1" and not test_root()


def control_enabled() -> bool:
    """The test control accepts commands other than power-key only then."""
    return os.environ.get("COUCH_TEST") == "1"


def fixtures_dir() -> str | None:
    return os.environ.get("COUCH_FIXTURES") or None


# ---------------------------------------------------------------- Grundorte
def home() -> str:
    return os.path.expanduser("~")


def user_name() -> str:
    try:
        return pwd.getpwuid(os.getuid()).pw_name
    except KeyError:
        return os.environ.get("USER", "")


def _place(test_sub: str, real: str) -> str:
    root = test_root()
    return os.path.join(root, test_sub) if root else real


def user_place(sub: str) -> str:
    """Folder in the personal folder that the console writes to (downloads, backups, own
    trash). In test mode <COUCH_TEST_ROOT>/home/<sub> (E99): otherwise tests wrote into the user's real
    folders, because home() does not follow the cage."""
    return _place(os.path.join("home", sub), os.path.join(home(), sub))


def download_dir() -> str:
    """Session download folder (XDG, otherwise ~/Downloads) for home and the browser (E59,
    E60); in test mode the folder in the cage. COUCH_TEST=1 without a cage does not ask GLib."""
    if not test_mode():
        try:
            from gi.repository import GLib
            special = GLib.get_user_special_dir(GLib.UserDirectory.DIRECTORY_DOWNLOAD)
            if special and os.path.isdir(special):
                return special
        except Exception:
            pass
    return user_place("Downloads")


def config_dir() -> str:
    return _place("config", os.path.join(home(), ".config", "couch"))


def data_dir() -> str:
    return _place("data", os.path.join(home(), ".local", "share", "couch"))


def state_dir() -> str:
    return _place("state", os.path.join(home(), ".local", "state", "couch"))


def run_dir() -> str:
    runtime = os.environ.get("XDG_RUNTIME_DIR") or "/run/user/%d" % os.getuid()
    return _place("run", os.path.join(runtime, "couch"))


def cache_dir() -> str:
    return _place("cache", os.path.join(home(), ".cache", "couch"))


def ensure_dirs() -> list[str]:
    """Creates the five locations. Returns what could not be created (full disk or similar):
    Home should start anyway, settings then only apply until the restart."""
    failed = []
    for d in (config_dir(), data_dir(), state_dir(), run_dir(), cache_dir()):
        try:
            os.makedirs(d, mode=0o700, exist_ok=True)
        except OSError:
            failed.append(d)
    return failed


# ---------------------------------------------------------------- einzelne Dateien
def settings_file() -> str:
    return os.path.join(config_dir(), "settings.json")


def disabled_file() -> str:
    return os.path.join(config_dir(), "disabled")


def tv_dir() -> str:
    """E142: keys and paired TV (client.key, client.pem, adbkey, tv.json; folder 0700, files
    0600). In test mode under <COUCH_TEST_ROOT>/config/tv."""
    return os.path.join(config_dir(), "tv")


def library_file() -> str:
    return os.path.join(data_dir(), "library.json")


def library_cache_file() -> str:
    return os.path.join(data_dir(), "library-cache.json")


def art_dir() -> str:
    return os.path.join(data_dir(), "art")


def lutris_import_dir() -> str:
    """The images copied once from Lutris (E134, library/lutris_import.copy_art): <data>/lutris-import."""
    return os.path.join(data_dir(), "lutris-import")


def webkit_data_dir() -> str:
    return os.path.join(data_dir(), "webkit")


def webkit_cache_dir() -> str:
    return os.path.join(cache_dir(), "webkit")


def home_log() -> str:
    return os.path.join(state_dir(), "home.log")


def writes_log() -> str:
    return os.path.join(state_dir(), "writes.log")


def deliberate_exit_file() -> str:
    return os.path.join(state_dir(), "deliberate-exit")


def sink_before_file() -> str:
    """Note for the sound output from before the session (couch/sinknote.py)."""
    return os.path.join(state_dir(), "sink-before")


def apps_log_dir() -> str:
    return os.path.join(state_dir(), "apps")


def downloads_file() -> str:
    """Downloads (E59, E60): written by home alone (fetcher.py), the browser reads."""
    return os.path.join(state_dir(), "downloads.json")


def open_url_dir() -> str:
    """Addresses from programs under Wine (bin/couch-open-url, E94); home shows them in the browser."""
    return os.path.join(state_dir(), "open-url")


def osk_socket(app: str) -> str:
    """Entry point for on-screen keyboard text to an app of its own ("browser", "terminal"), past
    Gamescope: there Shift and AltGr get lost via XTEST (wish 2026-10-24: "@" became "2")."""
    return os.path.join(run_dir(), "osk-%s.sock" % app)


def aurelia_overlay_socket() -> str:
    """Channel between couch-aurelia-game (the helper of each Aurelia game) and the core: overlay requests of the game
    (keyboard, pages, purchases) go here and the answers come back (wiring_overlay.py)."""
    return os.path.join(run_dir(), "aurelia-overlay.sock")


def browser_open_file() -> str:
    """Address the running browser should open (E68: buy, sign in in the store); written by home."""
    return os.path.join(state_dir(), "browser-open.json")


def steam_cookies_file() -> str:
    """Cookies of Steam's web session for the fullscreen browser (steamweb.write_file); it imports them and deletes the file."""
    return os.path.join(state_dir(), "steam-cookies.json")


def steam_txn_file() -> str:
    """Result of the approval page of a game purchase (Aurelia, microtxn_request): the browser writes the address
    steam://close/authorize… or steam://close/cancel… where it ended; wiring_overlay reads it and passes it on to Aurelia."""
    return os.path.join(state_dir(), "steam-txn.json")


def download_requests_dir() -> str:
    """Download jobs from the browser to home (E60), one file per download."""
    return os.path.join(state_dir(), "download-requests")


def browser_downloads_file() -> str:
    """Downloads that WebKit loads itself (blob:, data:, POST; E99): written by the browser alone,
    home only displays them. Lies next to downloads.json (the browser derives the location from it)."""
    return os.path.join(state_dir(), "browser-downloads.json")


def app_log(entry_id: str) -> str:
    """Output of a started app. ":" and "/" in the library ID are replaced. Creates the
    folder: installers (GOG, Epic, launcher) write into it, even if no app has ever run."""
    try:
        os.makedirs(apps_log_dir(), mode=0o700, exist_ok=True)
    except OSError:
        pass
    return os.path.join(apps_log_dir(), re.sub(r"[^A-Za-z0-9._-]", "_", entry_id) + ".log")


def ready_file() -> str:
    return os.path.join(run_dir(), "ready")


def beat_file() -> str:
    return os.path.join(run_dir(), "beat")




def exiting_file() -> str:
    """Home ends deliberately: "<code> <pid> <time>". The supervisor evaluates the code, even
    if home hangs afterwards while exiting and has to be killed hard."""
    return os.path.join(run_dir(), "exiting")


def bt_trial_file() -> str:
    """Trial period "Bluetooth off" is running: adapter path and time. If the file is still there at start (or
    at the supervisor), nobody ended the trial period: switch Bluetooth back on."""
    return os.path.join(state_dir(), "bt-off-trial")


def running_file() -> str:
    return os.path.join(run_dir(), "running.json")


def control_socket() -> str:
    return os.path.join(run_dir(), "control.sock")


# ---------------------------------------------------------------- Programmdateien
def app_dir() -> str:
    """<release>/app"""
    return os.path.dirname(_PKG_DIR)


def release_dir() -> str:
    return os.path.dirname(app_dir())


def web_dir() -> str:
    """Folder of the UI. Can be changed via COUCH_WEB_DIR only in test mode (test page)."""
    override = os.environ.get("COUCH_WEB_DIR")
    if override and test_mode():
        return os.path.realpath(override)
    return os.path.join(app_dir(), "web")


def games_disk() -> str:
    """E104: the games location. library.games_disk (absolute), otherwise, for an existing install (installation from before E104, portable.existing)
    /run/media/<user>/Spiele, otherwise ~/Games (in test mode <COUCH_TEST_ROOT>/home/Games). Always returns a
    path, even if it is currently missing (Z12: disk gone = entries "not available", never deleted).
    Reads only (setting or settings.json, the marker of portable)."""
    value = _games_disk_setting()
    if value:
        return value
    from . import portable                      # here: portable builds on paths
    if portable.existing():
        return legacy_games_disk()
    return user_place("Games")


def legacy_games_disk() -> str:
    """Games location of an existing install (fixed until E104): /run/media/<user>/Spiele, whether mounted or not."""
    return os.path.join("/run/media", user_name(), "Spiele")


# Running settings of home (portable.migrate registers them); without them games_disk reads
# settings.json itself (tools, standalone modules), cached by timestamp and size
_config = None
_settings_seen: tuple = (None, None)


def use_config(config) -> None:
    global _config
    _config = config


def _games_disk_setting() -> str:
    global _settings_seen
    value = None
    if _config is not None:
        try:
            value = _config.get("library.games_disk", "")
        except Exception:
            value = None
    else:
        path = settings_file()
        try:
            st = os.stat(path)
            key = (st.st_mtime_ns, st.st_size)
        except OSError:
            key = None
        if key is not None and _settings_seen[0] == key:
            value = _settings_seen[1]
        elif key is not None:
            try:
                import json
                with open(path, encoding="utf-8", errors="replace") as f:
                    data = json.loads(f.read(1024 * 1024))
                value = data.get("library.games_disk") if isinstance(data, dict) else None
            except (OSError, ValueError):
                value = None
            _settings_seen = (key, value)
    if not isinstance(value, str) or not value.strip():
        return ""
    value = os.path.expanduser(value.strip())
    return os.path.normpath(value) if os.path.isabs(value) else ""


# ---------------------------------------------------------------- Wurzeln
def _real_unique(items: list[str]) -> list[str]:
    out: list[str] = []
    for p in items:
        r = os.path.realpath(p)
        if r not in out:
            out.append(r)
    return out


_extra_art_roots: list[str] = []


def add_art_root(path: str) -> bool:
    """Registers another root for couch://art: the Steam installation, if it is not
    under ~/.local/share/Steam (the library knows its location, wiring_library.setup).
    Call before the windows start; ui/host.py reads the list once. Only an
    existing folder that is deep enough is accepted (never /, home itself or a folder directly
    under the root)."""
    if not isinstance(path, str) or not os.path.isabs(path) or not os.path.isdir(path):
        return False
    real = os.path.realpath(path)
    if real.count(os.sep) < 3 or real == os.path.realpath(home()):
        return False
    if real not in _extra_art_roots:
        _extra_art_roots.append(real)
    return True


def art_roots() -> list[str]:
    """Allow list for couch://art/…: only below it does the home process serve files."""
    h = home()
    roots = [
        art_dir(),
        lutris_import_dir(),                # E134: the images copied once from Lutris
        os.path.join(h, ".local", "share", "Steam"),
        # Lutris' folder (also as Flatpak, E104): since E134 nothing reports images from there any more (the resolver
        # takes the copies). They stay allowed so that addresses from library-cache.json from before the update still
        # show an image until the first scan; only what the page requests with such an address is read
        os.path.join(h, ".local", "share", "lutris"),
        os.path.join(h, ".cache", "lutris"),
        os.path.join(h, ".var", "app", "net.lutris.Lutris", "data", "lutris"),
        os.path.join(h, ".var", "app", "net.lutris.Lutris", "cache", "lutris"),
        games_disk(),
        web_dir(),
    ]
    roots += _extra_art_roots
    fx = fixtures_dir()
    if fx and test_mode():
        roots.append(fx)
    return _real_unique(roots)


def browse_roots() -> list[str]:
    """Roots for the file picker of the archive installer: only what is already mounted.

    In test mode never the user's real folders, but COUCH_BROWSE_ROOTS (separated by ":") or
    <COUCH_FIXTURES>/browse.
    """
    if test_mode():
        listed = [p for p in os.environ.get("COUCH_BROWSE_ROOTS", "").split(":") if p]
        fx = fixtures_dir()
        if not listed and fx:
            listed = [os.path.join(fx, "browse")]
        return [p for p in _real_unique(listed) if os.path.isdir(p)]
    # E104: the download folder per XDG; drives also directly under /run/media and under /media/<user>
    roots = [user_dir("DOWNLOAD")] + media_roots()
    return [p for p in _real_unique(roots) if os.path.isdir(p)]


# Folders of the file explorer (files.roots) from which the installer also accepts archives (E99).
# Finally the home folder itself: the explorer offers "Install" for every archive in its locations,
# also in ~ and ~/Games. Hidden folders stay excluded from the file picker and
# from the check (installer/browse.py), so ~/.local and ~/.steam never.
# E104: kinds of XDG user folders (user_dir) instead of fixed German names
INSTALL_HOME_KINDS = ("DOCUMENTS", "PICTURES", "VIDEOS", "MUSIC")


def install_roots() -> list[str]:
    """Roots of the archive installer (check and file picker): browse_roots plus the locations
    of the explorer under ~ including ~ itself (E99: an archive in Documents or directly in ~ was otherwise called
    "outside the allowed locations"). In test mode exactly browse_roots, never the user's folders."""
    roots = browse_roots()
    if test_mode():
        return roots
    first = [user_dir(kind) for kind in ("DOWNLOAD",) + INSTALL_HOME_KINDS]
    return [p for p in _real_unique(first + [home()] + roots) if os.path.isdir(p)]


def is_under(path: str, roots: list[str]) -> bool:
    """Is path (after resolving all links) inside one of the roots?"""
    full = os.path.realpath(path)
    for root in roots:
        r = os.path.realpath(root)
        if full == r or full.startswith(r.rstrip(os.sep) + os.sep):
            return True
    return False


# ---------------------------------------------------------------- Sitzungsumgebung
def session_env() -> dict[str, str]:
    """The unmodified environment of the session (for started apps and for Steam).

    The supervisor stores it as `env -0` in the file from COUCH_SESSION_ENV, because it starts home
    itself with a cleaned environment. Without the file the own environment applies.
    """
    path = os.environ.get("COUCH_SESSION_ENV")
    if path:
        try:
            with open(path, "rb") as f:
                raw = f.read()
            env: dict[str, str] = {}
            for item in raw.split(b"\0"):
                if b"=" in item:
                    k, _, v = item.partition(b"=")
                    env[k.decode("utf-8", "surrogateescape")] = v.decode("utf-8", "surrogateescape")
            if env:
                return env
        except OSError:
            pass
    return dict(os.environ)


# ---------------------------------------------------------------- E104: user folders and tools (part P0)
# Kinds of XDG user folders (~/.config/user-dirs.dirs) and their names if nothing is set there:
# first the German name if the folder exists, otherwise the English one (default of xdg-user-dirs)
USER_DIR_NAMES = {
    "DOWNLOAD": ("Downloads", "Downloads"),
    "DOCUMENTS": ("Documents", "Documents"),
    "PICTURES": ("Pictures", "Pictures"),
    "VIDEOS": ("Videos", "Videos"),
    "MUSIC": ("Music", "Music"),
}
_USER_DIR_LINE = re.compile(r'^\s*XDG_([A-Z]+)_DIR\s*=\s*"([^"]*)"\s*$')


def _user_dirs_file(base: str) -> str:
    """The user's user-dirs.dirs; in test mode only the one in the cage (<COUCH_TEST_ROOT>/home/.config)."""
    if test_root():
        return os.path.join(base, ".config", "user-dirs.dirs")
    conf = os.environ.get("XDG_CONFIG_HOME") or os.path.join(base, ".config")
    return os.path.join(conf, "user-dirs.dirs")


def _read_user_dirs(path: str, base: str) -> dict[str, str]:
    """XDG_<KIND>_DIR="$HOME/…" or "/…" (xdg-user-dirs allows only these two forms). An entry
    that points to the personal folder itself means "switched off" and does not count."""
    out: dict[str, str] = {}
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            lines = f.read(64 * 1024).splitlines()
    except OSError:
        return out
    for line in lines:
        m = _USER_DIR_LINE.match(line)
        if not m:
            continue
        kind, value = m.group(1), m.group(2)
        if value == "$HOME" or value.startswith("$HOME/"):
            value = base + value[len("$HOME"):]
        elif not value.startswith("/"):
            continue
        value = os.path.normpath(value)
        if value.rstrip(os.sep) and os.path.realpath(value) != os.path.realpath(base):
            out[kind] = value
    return out


def user_dir(kind: str) -> str:
    """User folder of a kind ("DOWNLOAD", "DOCUMENTS", "PICTURES", "VIDEOS", "MUSIC"; E104 instead of
    fixed German names): from user-dirs.dirs, otherwise the German name if the folder exists,
    otherwise the English one. Always returns a path, even if it is missing; creates nothing.
    In test mode under <COUCH_TEST_ROOT>/home (never reads the user's real file)."""
    return user_dir_at(kind)


def tool(name: str) -> str | None:
    """A helper program (E104/E105): from the PATH, otherwise the own copy under <data>/tools/<name>
    or for umu-run <data>/tools/umu/umu-run (ZIP app of the assistant, E105). Full path or None."""
    if not isinstance(name, str) or not name or "/" in name or name in (".", ".."):
        return None
    found = shutil.which(name)
    if found:
        return found
    if name == "umu-run":
        own = os.path.join(data_dir(), "tools", "umu", "umu-run")
    else:
        own = os.path.join(data_dir(), "tools", name)
    if os.path.isfile(own) and os.access(own, os.X_OK):
        return own
    return None


# ---------------------------------------------------------------- E104: user folders and drives (part P3)
def user_dir_at(kind: str, base: str | None = None, missing: str = "en") -> str:
    """Like user_dir, but for an explicitly named personal folder base (installer/browse,
    tests; then only <base>/.config/user-dirs.dirs is read) and with a choice of the name when neither
    user-dirs.dirs names anything nor one of the two folders exists: missing="en" like user_dir, "de"
    for folders the console creates itself (UI German, e.g. screenshots)."""
    kind = str(kind or "").upper()
    if kind not in USER_DIR_NAMES:
        raise ValueError("unknown kind of user folder: %r" % kind)
    if base is None:
        root = test_root()
        base = os.path.join(root, "home") if root else home()
        conf = _user_dirs_file(base)
    else:
        conf = os.path.join(base, ".config", "user-dirs.dirs")
    configured = _read_user_dirs(conf, base).get(kind)
    if configured:
        return configured
    german, english = USER_DIR_NAMES[kind]
    for name in (german, english):
        if os.path.isdir(os.path.join(base, name)):
            return os.path.join(base, name)
    return os.path.join(base, german if missing == "de" else english)


def media_roots(run_media: str = "/run/media", media: str = "/media", user: str | None = None,
                ismount=os.path.ismount) -> list[str]:
    """Mounted drives (E104), only what is really mounted, never mount yourself:
    /run/media/<user>/<name> (udisks), directly /run/media/<name> (older SteamOS versions:
    /run/media/mmcblk0p1, unconfirmed) and /media/<user>/<name> (Debian, Ubuntu). Links and
    hidden names do not count. Reads only (listdir, ismount)."""
    user = user if user is not None else user_name()
    out: list[str] = []
    bases = [os.path.join(run_media, user)] if user else []
    bases += [run_media] + ([os.path.join(media, user)] if user else [])
    for base in bases:
        try:
            names = sorted(os.listdir(base))   # order as before in browse_roots and files.roots
        except OSError:
            continue
        for name in names:
            p = os.path.join(base, name)
            if name.startswith(".") or os.path.islink(p) or p in out:
                continue
            if ismount(p):
                out.append(p)
    return out
