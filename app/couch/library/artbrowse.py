"""File picker for "Change image" (lib.artBrowse): one folder, containing subfolders and image files.

Like the archive installer's file picker (install.browse), but for images: same shape of the
response, entries of type "dir" and "image", images with the newest first (the cover that was just
downloaded is at the top). Other files are not listed.

Read-only, never recursive, only below the given roots (paths.browse_roots()); hidden
entries are left out, links that lead out of the roots are not followed.
list_images() blocks (disk) and belongs in a thread.
"""
from __future__ import annotations

import os

IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tga")
ENTRY_LIMIT = 400        # at most this many entries go to the UI
SCAN_LIMIT = 5000        # at most this many directory entries are read


def _roots(roots) -> list[dict]:
    out = []
    for item in roots or []:
        if isinstance(item, dict):
            path, name = item.get("path"), item.get("name")
        else:
            path, name = item, None
        if not isinstance(path, str) or not os.path.isabs(path):
            continue
        real = os.path.realpath(path)
        if not os.path.isdir(real) or any(r["path"] == real for r in out):
            continue
        out.append({"name": str(name or os.path.basename(real.rstrip("/")) or real), "path": real})
    return out


def _root_of(real: str, roots: list[dict]) -> dict | None:
    best = None
    for root in roots:
        base = root["path"]
        if (real == base or real.startswith(base.rstrip("/") + "/")) \
                and (best is None or len(base) > len(best["path"])):
            best = root
    return best


def start_dir(roots) -> str | None:
    """The folder where the picker starts: the download folder, if it is under the roots."""
    for root in _roots(roots):
        if os.path.basename(root["path"]).lower() in ("downloads", "download"):
            return root["path"]
    return None


def allowed_image(path, roots) -> bool:
    """Is the file (resolved) under a root, not hidden, with an image extension?"""
    if not isinstance(path, str) or not os.path.isabs(path) or "\0" in path:
        return False
    real = os.path.realpath(path)
    root = _root_of(real, _roots(roots))
    if root is None or not os.path.isfile(real) or not real.lower().endswith(IMAGE_SUFFIXES):
        return False
    inside = real[len(root["path"].rstrip("/")):].strip("/")
    return not any(part.startswith(".") for part in inside.split("/") if part)


def _fail(code: str, message: str, path) -> dict:
    return {"ok": False, "code": code, "message": message, "path": path, "parent": None, "name": "",
            "entries": [], "truncated": False, "total": 0}


def list_images(path: str | None, roots, limit: int = ENTRY_LIMIT) -> dict:
    """One folder of the image picker. path None or "" = the list of roots.

    -> {"ok", "path", "parent", "name", "entries": [{"name", "path", "type": "dir"|"image",
        "size", "mtime"}], "truncated", "total", "message"}; on error "ok": False with
    "code" and a German sentence in "message". parent is None at a root."""
    roots = _roots(roots)
    if path is None or path == "":
        entries = [{"name": r["name"], "path": r["path"], "type": "dir", "size": None, "mtime": None}
                   for r in roots]
        return {"ok": True, "path": None, "parent": None, "name": "", "entries": entries,
                "truncated": False, "total": len(entries), "message": ""}
    if not isinstance(path, str) or not os.path.isabs(path) or "\0" in path:
        return _fail("bad-path", "This folder can't be displayed.", path)
    real = os.path.realpath(path)
    root = _root_of(real, roots)
    if root is None:
        return _fail("outside-roots", "This folder is outside the allowed locations.", path)
    inside = real[len(root["path"].rstrip("/")):].strip("/")
    if any(part.startswith(".") for part in inside.split("/") if part):
        return _fail("hidden", "Hidden folders are not shown.", path)
    if not os.path.isdir(real):
        return _fail("not-a-dir", "This folder doesn't exist.", path)
    dirs, images, scanned, truncated = [], [], 0, False
    try:
        with os.scandir(real) as it:
            for entry in it:
                if entry.name.startswith("."):
                    continue
                scanned += 1
                if scanned > SCAN_LIMIT:
                    truncated = True
                    break
                try:
                    target = os.path.realpath(entry.path) if entry.is_symlink() else entry.path
                    if entry.is_symlink() and _root_of(target, roots) is None:
                        continue                    # leads outside: do not show, do not follow
                    if os.path.isdir(target):
                        dirs.append(entry.name)
                    elif entry.name.lower().endswith(IMAGE_SUFFIXES) and os.path.isfile(target):
                        st = os.stat(target)
                        images.append((st.st_mtime, entry.name, st.st_size))
                except OSError:
                    continue
    except OSError:
        return _fail("unreadable", "This folder can't be read.", path)
    dirs.sort(key=str.casefold)
    images.sort(key=lambda item: (-item[0], item[1].casefold()))
    total = len(dirs) + len(images)
    if total > limit:
        truncated = True
    dirs = dirs[:limit]
    images = images[:max(0, limit - len(dirs))]
    entries = [{"name": name, "path": os.path.join(real, name), "type": "dir", "size": None, "mtime": None}
               for name in dirs]
    entries += [{"name": name, "path": os.path.join(real, name), "type": "image", "size": size, "mtime": mtime}
                for mtime, name, size in images]
    parent = None if real == root["path"] else os.path.dirname(real)
    message = "Only the first %d entries are shown." % len(entries) if truncated else ""
    return {"ok": True, "path": real, "parent": parent,
            "name": root["name"] if parent is None else os.path.basename(real),
            "entries": entries, "truncated": truncated, "total": total, "message": message}
