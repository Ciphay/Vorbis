"""File explorer in the core (blueprint E62): RPC files.* and the events files.progress/files.done.
Plus the text editor (E99): files.textOpen/files.textSave via textedit.py.

The disk is touched by files.py; this module only registers handlers and bridges into other parts (library, Kodi).
Everything that reads or writes runs in the worker thread (wiring._bg) or in the jobs of
files.FileOps; results reach the page through the main loop.
"""
from __future__ import annotations

import os
import re
import time
import urllib.parse
import uuid
from typing import Any

from . import files, log, textedit, xdgtrash

_log = log.get("wiring.files")


def extend(wiring: Any) -> None:
    app = wiring.app
    rpc = app.rpc
    ops = files.FileOps(emit=lambda event, payload: rpc.emit(event, payload, "home"),
                        post=wiring.main.post, notify=getattr(app, "notify", None))
    wiring.file_ops = ops

    def bg(fn):
        return lambda params: wiring._bg(fn, params or {})

    def list_(params: dict) -> dict:
        return files.listing(params.get("path") or None, hidden=bool(params.get("hidden")))

    def text(params: dict) -> dict:
        return files.read_text(str(params.get("path") or ""))

    def image(params: dict) -> dict:
        path = str(params.get("path") or "")
        if files.kind_of(path) != "image" or not files.allowed(path):
            return {"ok": False, "message": files.TEXT_OUTSIDE}
        return {"ok": True, "url": "couch://files" + urllib.parse.quote(os.path.abspath(path))}

    def op(params: dict) -> dict:
        return ops.start(str(params.get("op") or ""), params.get("paths"), str(params.get("dest") or ""),
                         str(params.get("name") or ""))

    def cancel(params: dict) -> dict:
        return ops.cancel(str(params.get("jobId") or ""))

    def trash_list(params: dict) -> dict:
        # {sizes: false} returns only the entries right away (E99): the page shows them at once and
        # fetches the sizes afterwards; complete says whether all sizes fit within the deadline
        sizes = params.get("sizes") is not False
        items = xdgtrash.list_items(xdgtrash.trash_dirs(files.roots()), sizes=sizes)
        return {"ok": True, "items": items, "size": sum(i["size"] or 0 for i in items),
                "complete": sizes and all(i["size"] is not None for i in items)}

    def add(params: dict) -> dict:
        return add_to_library(app, str(params.get("path") or ""))

    def run(params: dict) -> dict:
        return entry_for_file(app, str(params.get("path") or ""))

    def library_state(params: dict) -> dict:
        """Is this launch file in the library, and is it hidden there? The explorer's menu shows Add / Hide / Show from it."""
        path = str(params.get("path") or "")
        if files.kind_of(path) not in ("windows", "linux") or not files.allowed(path) or not os.path.isfile(path):
            return {"ok": True, "id": None, "hidden": False}
        found = library_entry_of(app, path)
        return {"ok": True, "id": found.id if found else None, "hidden": bool(found and found.hidden),
                "title": found.title if found else ""}

    def props(params: dict) -> dict:
        return files.properties(str(params.get("path") or ""))

    def set_exec(params: dict) -> dict:
        return files.set_executable(str(params.get("path") or ""), bool(params.get("on")))

    def play(params: dict) -> dict:
        return play_with_kodi(app, str(params.get("path") or ""))

    # Text editor (E99, textedit.py): open and save only at the explorer's locations. Old
    # backups are removed by textedit.default_trash (trash; in test mode the one in the cage, hence
    # no trash=files.gio_trash here: Gio would create its own trash in /tmp)
    def text_open(params: dict) -> dict:
        return textedit.open_text(params.get("path"))

    def text_save(params: dict) -> dict:
        return textedit.save_text(params.get("path"), params.get("text"), params.get("expect"))

    # files.image asks files.allowed (realpath, mounts under /run/media): in the worker thread, a
    # sleeping FUSE disk would otherwise freeze the UI. files.play needs the shell (main loop).
    for name, fn in (("files.list", bg(list_)), ("files.text", bg(text)), ("files.image", bg(image)),
                     ("files.op", bg(op)), ("files.cancel", cancel), ("files.add", bg(add)), ("files.run", bg(run)),
                     ("files.play", play), ("files.trashList", bg(trash_list)),
                     ("files.libraryState", bg(library_state)), ("files.props", bg(props)), ("files.setExec", bg(set_exec)),
                     ("files.textOpen", bg(text_open)), ("files.textSave", bg(text_save))):
        rpc.register(name, fn)


def _need_wiring(app: Any) -> Any:
    from . import wiring_library
    return wiring_library._need_part(app).wiring


# Folders that only organise the game and are not its name ("…/Binaries/Win64/Game.exe"): the title climbs up to the first one that says something
GENERIC_DIRS = frozenset({"win64", "win32", "x64", "x86", "x86_64", "bin", "bin32", "bin64", "binaries", "binary", "game", "games",
                          "release", "debug", "shipping", "retail", "app", "application", "program", "programs", "build", "data",
                          "windows", "client", "launcher", "exe", "files", "common"})


def _camel_split(text: str) -> str:
    return re.sub(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", " ", text).replace("_", " ").strip()


def game_title(path: str, places: list[str]) -> str:
    """Game name for a manually added .exe: the first folder above it that is not generic (Win64, Binaries, bin …);
    if the folder is just the .exe name written together (rocketleague / RocketLeague.exe), the .exe with the words separated applies."""
    stem = os.path.splitext(os.path.basename(path))[0]
    spaced = _camel_split(stem) or stem
    squash = lambda text: re.sub(r"[^a-z0-9]", "", text.lower())
    cur = os.path.dirname(path)
    for _ in range(8):
        name = os.path.basename(cur.rstrip(os.sep))
        if not name or os.path.realpath(cur) in places:
            break                                   # reached a root (Downloads …): the .exe gives the name
        if name.lower() not in GENERIC_DIRS:
            return spaced if squash(name) == squash(stem) and spaced != name else name
        cur = os.path.dirname(cur)
    return spaced


def _aurelia_add(app: Any, path: str, title: str) -> dict | None:
    """Manually added Windows game: as an Aurelia shortcut (aurelia shortcut add), the way Steam treats a game outside it (own id and
    prefix, same launch path as Steam games). None if it has to work without Aurelia. Blocking."""
    import json
    import subprocess
    from . import wiring_library
    from .launch import aurelia_binary, aurelia_env
    from .library import aurelia as aurelia_lib
    if not aurelia_lib.backend_wanted(app):
        return None
    exe = aurelia_binary(None)
    if not exe:
        return None
    try:
        done = subprocess.run([exe, "--json", "shortcut", "add", title, path], stdin=subprocess.DEVNULL, env=aurelia_env(),
                              capture_output=True, text=True, timeout=30)
        sc = json.loads(done.stdout or "null") if done.returncode == 0 else None
        app_id = int(sc["app_id"])
    except Exception:  # noqa: BLE001
        _log.exception("aurelia shortcut add")
        return None
    try:
        # Same file + same name = same id (CRC): an old record from the image search (an earlier mistake) no longer counts
        resolver = getattr(_need_wiring(app), "art", None)
        fetcher = resolver._get_fetcher() if resolver is not None and hasattr(resolver, "_get_fetcher") else None
        if fetcher is not None:
            fetcher.forget("steam:%d" % app_id)
            fetcher.forget_choice("steam:%d" % app_id)
    except Exception:  # noqa: BLE001
        _log.exception("Image search record")
    try:
        wiring_library.rescan(app).result(timeout=60)
    except Exception:  # noqa: BLE001
        _log.exception("Re-reading the library")
    return {"ok": True, "id": "steam:%d" % app_id, "message": "“%s” is now in the Library." % title}


def add_to_library(app: Any, path: str) -> dict:
    """Launch file (.exe, .sh …) as its own library entry (as with P.T. and Superliminal
    by hand on 2026-10-18). Windows files run through Aurelia (shortcut, own prefix) where it is present, otherwise through Proton."""
    from . import wiring_library
    kind = files.kind_of(path)
    if kind not in ("windows", "linux") or not files.allowed(path) or not os.path.isfile(path):
        return {"ok": False, "message": "Only executables (.exe, .sh …) can be added."}
    folder = os.path.dirname(path)
    places = [os.path.realpath(r["path"]) for r in files.roots()]
    title = game_title(path, places)
    if kind == "windows":
        added = _aurelia_add(app, path, title)
        if added is not None:
            return added
    record = {"id": "local:" + uuid.uuid4().hex, "title": title, "platform": kind, "install_dir": folder,
              "exe": os.path.basename(path), "args": "", "archive": "from the file explorer", "marker": ""}
    try:
        entry_id = wiring_library.add_local_record(app, record)
    except Exception as e:  # noqa: BLE001
        _log.exception("Adding to the library")
        return {"ok": False, "message": "That didn't work: %s" % e}
    if not entry_id:
        return {"ok": False, "message": "That didn't work."}
    return {"ok": True, "id": entry_id, "message": "“%s” is now in the Library." % title}


def library_entry_of(app: Any, path: str) -> Any:
    """The library entry (hidden ones too) whose launch file is exactly this one, or None."""
    real = os.path.realpath(path)
    for entry in app.library.entries():
        if not isinstance(entry.detail, dict):
            continue
        if entry.source == "steam" and entry.detail.get("shortcut"):      # Aurelia shortcut with this .exe
            sc_exe = str(entry.detail.get("exe") or "")
            if sc_exe and os.path.realpath(sc_exe) == real:
                return entry
            continue
        if entry.source != "local":
            continue
        exe = entry.detail.get("exe_path") or os.path.join(str(entry.detail.get("install_dir") or ""),
                                                           str(entry.detail.get("exe") or ""))
        if isinstance(exe, str) and os.path.isabs(exe) and os.path.realpath(exe) == real:
            return entry
    return None


def entry_for_file(app: Any, path: str) -> dict:
    """'Launch' of a launch file from Downloads or the file explorer (E93): the entry with
    exactly this launch file, otherwise a new one as with 'Add to library' (own prefix,
    next time also in the library). It is launched through the page's usual path
    (app.launch). Blocking (worker thread). -> {"ok", "id", "title", "new"} or {"ok": False, "message"}."""
    if files.kind_of(path) not in ("windows", "linux") or not files.allowed(path) or not os.path.isfile(path):
        return {"ok": False, "message": "Only executables (.exe, .sh …) can be started."}
    found = library_entry_of(app, path)
    if found is not None:
        return {"ok": True, "id": found.id, "title": found.title, "new": False}
    added = add_to_library(app, path)
    if not added.get("ok"):
        return added
    entry = app.library.get(added["id"])
    return {"ok": True, "id": added["id"], "title": entry.title if entry else os.path.basename(path), "new": True}


def play_with_kodi(app: Any, path: str) -> dict:
    """Video or music with Kodi (Flatpak, may read /run/media and the media folders)."""
    from .launch import apps
    if files.kind_of(path) not in ("video", "audio") or not files.allowed(path):
        return {"ok": False, "message": "That can't be played."}
    if app.procs.by_entry("app:kodi") is not None:
        return {"ok": False, "message": "Kodi is already running. Close it first, then it starts with this file."}
    apps.PENDING_OPEN["app:kodi"] = (path, time.monotonic())
    try:
        return app.shell.launch("app:kodi")
    except Exception as e:  # noqa: BLE001
        apps.PENDING_OPEN.pop("app:kodi", None)
        return {"ok": False, "message": getattr(e, "message", str(e))}
