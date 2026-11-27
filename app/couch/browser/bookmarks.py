"""Bookmarks from the Google account (E89): Chrome on this PC keeps them in its profile.

Request 2026-10-21: "I would also like to have my bookmarks that exist in my Google account
in this browser." Chrome stores the account's bookmarks as AccountBookmarks (those only on the
device as Bookmarks, both JSON). The browser only reads them (never writes: the files
belong to Chrome) and builds a page <data>/browser/bookmarks.html from them, anew at every start and at
every press of the button. New bookmarks in the account arrive as soon as Chrome has run once on the PC
and synced. Standard library only (testable without GTK).
"""
from __future__ import annotations

import html
import json
import os
import time

from .prefs import BADGE_COLORS, _web_url, host_of

# Profiles in search order; the first one with bookmarks wins
PROFILES = (".var/app/com.google.Chrome/config/google-chrome/Default", ".config/google-chrome/Default")
FILES = (("AccountBookmarks", True), ("Bookmarks", False))     # (file, from the Google account)
ROOTS = ("bookmark_bar", "other", "synced")
MAX_ITEMS = 3000
MAX_DEPTH = 12


def sources(home: str) -> list[tuple[str, bool]]:
    """[(path, from the account)] of the first Chrome profile that has bookmarks."""
    for profile in PROFILES:
        found = [(os.path.join(home, profile, name), account) for name, account in FILES
                 if os.path.isfile(os.path.join(home, profile, name))]
        if found:
            return found
    return []


def parse(data: object, prefix: str = "") -> list[dict]:
    """Sections [{title, items: [{title, url}]}] from a Chrome bookmarks file, in Chrome's
    order. Folders are flattened, their title is the path (“Auto › Tuning”)."""
    roots = data.get("roots") if isinstance(data, dict) else None
    out: list[dict] = []
    if not isinstance(roots, dict):
        return out
    budget = [MAX_ITEMS]
    for key in ROOTS:
        node = roots.get(key)
        if isinstance(node, dict):
            name = str(node.get("name") or "").strip() or "Bookmarks"
            # The bar is the home of the folders: its name does not precede every subfolder
            _walk(node, prefix + name, "" if key == "bookmark_bar" else name, out, budget, prefix, 0)
    return out


def _walk(node: dict, title: str, path: str, out: list, budget: list, prefix: str, depth: int) -> None:
    items, folders = [], []
    children = node.get("children")
    for child in children if isinstance(children, list) else []:
        if not isinstance(child, dict):
            continue
        if child.get("type") == "url" and budget[0] > 0:
            url = _web_url(child.get("url"))            # javascript: and chrome:// do not work here
            if url:
                budget[0] -= 1
                items.append({"title": (str(child.get("name") or "").strip() or host_of(url))[:120], "url": url})
        elif child.get("type") == "folder" and depth < MAX_DEPTH:
            folders.append(child)
    if items:
        out.append({"title": title, "items": items})
    for folder in folders:
        name = str(folder.get("name") or "").strip() or "Folder"
        sub = path + " › " + name if path else name
        _walk(folder, prefix + sub, sub, out, budget, prefix, depth + 1)


def load(home: str) -> dict:
    """{sections, count, stamp, account}: all bookmarks of the profile, the account's first."""
    sections: list[dict] = []
    stamp, account = 0.0, False
    for path, from_account in sources(home):
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            stamp = max(stamp, os.path.getmtime(path))
        except (OSError, ValueError):
            continue
        part = parse(data, "" if from_account else "On this device · ")
        account = account or (from_account and bool(part))
        sections += part
    return {"sections": sections, "count": sum(len(s["items"]) for s in sections), "stamp": stamp,
            "account": account}


def render(book: dict, t=lambda text: text) -> str:
    sections = book.get("sections") or []
    if not sections:
        body = ('<p class="empty">No bookmarks found. Sign in to your Google account in Chrome in Desktop Mode; '
                'they\'ll show up here afterwards.</p>')
        return PAGE.replace("Bookmarks", t("Bookmarks")).replace("{{NAV}}", "").replace("{{SOURCE}}", "").replace("{{BODY}}", t(body))
    nav, parts, n = [], [], 0
    for i, sec in enumerate(sections):
        title = html.escape(sec["title"])
        nav.append('<a href="#s%d">%s <b>%d</b></a>' % (i, title, len(sec["items"])))
        tiles = []
        for item in sec["items"]:
            host = host_of(item["url"])
            letter = html.escape(next((c for c in item["title"] + host if c.isalnum()), "?").upper())
            tiles.append('<a class="bm" href="%s"><i style="background:%s">%s</i><div><b>%s</b><span>%s</span></div></a>'
                         % (html.escape(item["url"], quote=True), BADGE_COLORS[n % len(BADGE_COLORS)], letter,
                            html.escape(item["title"]), html.escape(host)))
            n += 1
        parts.append('<section id="s%d"><h2>%s</h2><div class="grid">%s</div></section>' % (i, title, "".join(tiles)))
    origin = "from your Google account" if book.get("account") else "from Chrome on this PC"
    source = "%d bookmarks %s" % (book.get("count") or 0, origin)
    if book.get("stamp"):
        source += ", as of %s (last synced with Chrome)" % time.strftime("%Y-%m-%d, %H:%M",
                                                                              time.localtime(book["stamp"]))
    return (PAGE.replace("Bookmarks", t("Bookmarks")).replace("{{NAV}}", '<nav>%s</nav>' % "".join(nav)).replace("{{SOURCE}}", html.escape(t(source)))
            .replace("{{BODY}}", "\n".join(parts)))


PAGE = """<!doctype html>
<html lang="de">
<head>
<meta charset="utf-8">
<title>Bookmarks</title>
<style>
  :root { --bg: #0b0c10; --tile: #1b1e26; --tile-hover: #2b3140; --text: #eef1f6; --muted: #9aa1b0; --accent: #3d8bfd; }
  * { box-sizing: border-box; }
  html, body { margin: 0; background: var(--bg); color: var(--text); font-family: "Noto Sans", sans-serif; }
  main { max-width: 1480px; margin: 0 auto; padding: 36px 28px 80px; }
  h1 { margin: 0 0 6px; font-size: 40px; font-weight: 600; }
  p.source, p.empty { margin: 0 0 24px; font-size: 19px; color: var(--muted); }
  p.empty { font-size: 22px; margin-top: 40px; }
  nav { display: flex; flex-wrap: wrap; gap: 12px; margin-bottom: 12px; }
  nav a { padding: 12px 20px; border-radius: 26px; background: var(--tile); color: var(--text); text-decoration: none;
          font-size: 20px; border: 3px solid transparent; }
  nav a b { color: var(--muted); font-weight: 400; margin-left: 6px; }
  nav a:hover, nav a:focus { background: var(--tile-hover); border-color: var(--accent); outline: none; }
  h2 { font-size: 26px; font-weight: 600; margin: 36px 0 14px; }
  .grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(330px, 1fr)); gap: 14px; }
  a.bm { display: flex; align-items: center; gap: 16px; padding: 14px 18px; min-height: 84px; border-radius: 18px;
         background: var(--tile); color: var(--text); text-decoration: none; border: 3px solid transparent; overflow: hidden; }
  a.bm:hover, a.bm:focus { background: var(--tile-hover); border-color: var(--accent); outline: none; }
  a.bm i { flex: none; width: 48px; height: 48px; border-radius: 14px; display: flex; align-items: center;
           justify-content: center; font-style: normal; font-size: 24px; font-weight: 700; color: #fff; }
  a.bm div { min-width: 0; display: flex; flex-direction: column; gap: 3px; }
  a.bm b, a.bm span { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  a.bm b { font-size: 20px; font-weight: 600; }
  a.bm span { font-size: 16px; color: var(--muted); }
</style>
</head>
<body>
<main>
  <h1>Bookmarks</h1>
  <p class="source">{{SOURCE}}</p>
  {{NAV}}
  {{BODY}}
</main>
</body>
</html>
"""
