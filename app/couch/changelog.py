""""What's new" in Vorbis OS (E133, wish 2026-10-27: "There should be a changelog for Vorbis OS too.
Especially for new updates.").

Zwei Quellen:
  CHANGELOG.md   German, sections "## X.Y.Z (YYYY-MM-DD)" and "## Nächste Fassung" (not yet released).
                 In the package it lies next to VERSION (tools/make-dist: packaging/ is the root of the package, vorbis_install
                 copies everything from MANIFEST.sha256), since E133 also in builds from tools/install-release; in the
                 working folder under packaging/.
  Release note  text of the GitHub release, which selfupdate gets anyway when it looks for updates (<state>/selfupdate.json,
                 "notes"): Markdown, so far English first, after a line "---" a short German version (for
                 0.2.0 the other way round). Which half is which language is decided by a word comparison.
Markdown becomes readable text: bullet lists with "•", without asterisks, backslashes and addresses. Sections on
installation ("### Install") are dropped: in the launcher the button updates, not install.sh.

The response (payload) goes to the page as {title, version, sections: [{label, value, note}], empty}. The texts of the
sections are under "value" next to "label": so the bridge's filter (i18n.translate_tree, rows with
label and value without type) does not translate them sentence by sentence for English; this file chooses the language itself.
"""
from __future__ import annotations

import os
import re
import stat

MAX_FILE = 512 * 1024           # CHANGELOG.md was about 9 KB in 2026-10
MAX_NOTE = 12000                # characters per release note in the state (0.3.1: 2.6 KB)
MAX_SECTIONS = 12               # this many versions "What's new" shows at most

_HEAD = re.compile(r"^##\s+(.+?)\s*$")
_VERSION_HEAD = re.compile(r"^v?(\d{1,4}\.\d{1,4}\.\d{1,4})\b\s*(?:\((\d{4})-(\d{2})-(\d{2})\))?")
# Umlauts as \u sequences: otherwise tools/i18n-extract would take the patterns for UI text
_NEXT_HEAD = re.compile(r"^(?:n\u00e4chste|next|unreleased)\b", re.I)
_VERSION = re.compile(r"^v?(\d{1,4})\.(\d{1,4})\.(\d{1,4})")

_RULE = re.compile(r"^\s{0,3}(?:-\s*){3,}$|^\s{0,3}(?:\*\s*){3,}$|^\s{0,3}(?:_\s*){3,}$")
_HEADING = re.compile(r"^\s{0,3}#{1,6}\s+(.*?)\s*#*\s*$")
_BULLET = re.compile(r"^(\s*)[-*+]\s+(.*)$")
_NUMBERED = re.compile(r"^(\s*)(\d{1,3})[.)]\s+(.*)$")
_FENCE = re.compile(r"^\s*(```|~~~)")
_LINK = re.compile(r"!?\[([^\]]*)\]\([^)\s]*(?:\s+\"[^\"]*\")?\)")
_AUTOLINK = re.compile(r"<(https?://[^>\s]+)>")
_BOLD = re.compile(r"\*\*(.+?)\*\*|__(.+?)__")
_ITALIC = re.compile(r"(?<![\w*])\*(?![\s*])(.+?)(?<![\s*])\*(?![\w*])|(?<![\w_])_(?![\s_])(.+?)(?<![\s_])_(?![\w_])")
_CODE = re.compile(r"`([^`]*)`")
# installation sections: pointless in the launcher (it updates with a button)
_DROP = frozenset("install/installation/installing/update/updating/installieren/aktualisieren".split("/"))

# Word comparison for the language of a release note (as a list with "/" so that tools/i18n-extract does not take it for
# UI text)
_DE = frozenset(("der/die/das/und/nicht/ist/mit/für/ein/eine/einen/auf/wird/werden/bei/oder/auch/jetzt/nach/dem/den/"
                 "sich/von/zum/zur/im/kein/keine/über/unter/wenn/es/als/du/dein/deine/neu/neue/nur/noch").split("/"))
_EN = frozenset(("the/and/not/is/with/for/a/an/on/will/be/when/or/also/now/after/from/to/no/over/under/if/it/as/you/"
                 "your/this/that/are/new/only/still/of/by/can/its").split("/"))
_WORD = re.compile(r"[A-Za-z\u00c4\u00d6\u00dc\u00e4\u00f6\u00fc\u00df]+")
_UMLAUT = re.compile(r"[\u00c4\u00d6\u00dc\u00e4\u00f6\u00fc\u00df]")


# ================================================================ Reading
def read_own(path: str, limit: int = MAX_FILE) -> str:
    """Read an own text file, never through a link, only an ordinary file; "" if it does not exist or
    is not readable (also for selfupdate.read_small)."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        return ""
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return ""
        return os.read(fd, limit).decode("utf-8", "replace")
    except OSError:
        return ""
    finally:
        os.close(fd)


def read_text(release_dir: str) -> str:
    """CHANGELOG.md of the running version: in the package or from install-release next to VERSION, in the working folder under
    packaging/. "" if there is none."""
    for rel in ("CHANGELOG.md", os.path.join("packaging", "CHANGELOG.md")):
        text = read_own(os.path.join(release_dir or "", rel))
        if text.strip():
            return text
    return ""


def version_key(text) -> tuple[int, int, int] | None:
    m = _VERSION.match(str(text or "").strip())
    return (int(m.group(1)), int(m.group(2)), int(m.group(3))) if m else None


def parse(text: str) -> list[dict]:
    """Sections of CHANGELOG.md in file order: [{version ("" for "Nächste Fassung"), date
    (YYYY-MM-DD or ""), next, body (Markdown)}]. Other sections (without a version) are skipped."""
    out: list[dict] = []
    cur: dict | None = None
    for line in str(text or "").splitlines():
        m = _HEAD.match(line)
        if m:
            head = m.group(1)
            v = _VERSION_HEAD.match(head)
            if v:
                date = "%s-%s-%s" % v.group(2, 3, 4) if v.group(2) else ""
                cur = {"version": v.group(1), "date": date, "next": False, "lines": []}
            elif _NEXT_HEAD.match(head):
                cur = {"version": "", "date": "", "next": True, "lines": []}
            else:
                cur = None
            if cur is not None:
                out.append(cur)
            continue
        if cur is not None:
            cur["lines"].append(line)
    return [{"version": s["version"], "date": s["date"], "next": s["next"], "body": "\n".join(s["lines"]).strip()}
            for s in out]


# ================================================================ Markdown to text
def _inline(text: str) -> str:
    text = _LINK.sub(lambda m: m.group(1), text)
    text = _AUTOLINK.sub(lambda m: m.group(1), text)
    text = _CODE.sub(lambda m: m.group(1), text)
    text = _BOLD.sub(lambda m: m.group(1) or m.group(2) or "", text)
    text = _ITALIC.sub(lambda m: m.group(1) or m.group(2) or "", text)
    return re.sub(r"[ \t]+", " ", text).strip()


def to_text(md: str) -> str:
    """Markdown (CHANGELOG, release note) as readable text: paragraphs with a blank line, bullet lists with "•",
    headings as their own line, code indented. Installation sections are dropped."""
    blocks: list[list] = []          # [kind, text]: head | para | item | code
    cur: list | None = None
    fence = False
    dropping = False
    for raw in str(md or "").splitlines():
        line = raw.rstrip()
        if _FENCE.match(line):
            fence = not fence
            cur = None
            continue
        if fence:
            if not dropping:
                blocks.append(["code", line.strip()])
            continue
        if not line.strip():
            cur = None
            continue
        h = _HEADING.match(line)
        if h:
            title = _inline(h.group(1))
            dropping = title.strip(" :.").lower() in _DROP
            cur = None
            if not dropping and title:
                blocks.append(["head", title])
            continue
        if _RULE.match(line):
            dropping = False
            cur = None
            continue
        if dropping:
            continue
        b = _BULLET.match(line) or _NUMBERED.match(line)
        if b:
            text = b.group(b.lastindex)
            mark = "•" if b.re is _BULLET else b.group(2) + "."
            cur = ["item", "%s %s" % (mark, _inline(text)), len(b.group(1))]
            blocks.append(cur)
            continue
        indent = len(line) - len(line.lstrip())
        if cur is not None and cur[0] in ("item", "para"):
            cur[1] += " " + _inline(line)        # soft line break in the paragraph or continuation of the item
            continue
        if indent >= 4:
            blocks.append(["code", line.strip()])
            continue
        cur = ["para", _inline(line)]
        blocks.append(cur)
    lines: list[str] = []
    last = ""
    for block in blocks:
        kind, text = block[0], block[1]
        if not text:
            continue
        # Bullet lists and code sit close together, everything else with a blank line
        if lines and not (kind == last and kind in ("item", "code")):
            lines.append("")
        lines.append(("  " if kind == "code" else "") + text)
        last = kind
    return "\n".join(lines).strip()


# ================================================================ Language
def guess_language(text: str) -> str:
    """"de" or "en" by common words (and umlauts); on a tie German (the file's language)."""
    words = [w.lower() for w in _WORD.findall(str(text or ""))]
    de = sum(1 for w in words if w in _DE) + 2 * len(_UMLAUT.findall(str(text or "")))
    en = sum(1 for w in words if w in _EN)
    return "en" if en > de else "de"


def split_languages(md: str) -> dict[str, str]:
    """Parts of a release note split at lines "---", merged per language: {"en": …, "de": …} (Markdown)."""
    parts = [p.strip() for p in re.split(r"(?m)^\s{0,3}-{3,}\s*$", str(md or "")) if p.strip()]
    out: dict[str, str] = {}
    for part in parts:
        lang = guess_language(part)
        out[lang] = (out[lang] + "\n\n" + part) if lang in out else part
    return out


# ================================================================ Response for the page
def _date_text(date: str, lang: str) -> str:
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})$", date or "")
    if not m:
        return ""
    return "%s-%s-%s" % m.groups() if lang == "en" else "%s.%s.%s" % (m.group(3), m.group(2), m.group(1))


def _pick(lang: str, changelog_md: str, note_md: str) -> tuple[str, str]:
    """(text, language of the text) of a version. German: CHANGELOG.md (more detailed than the German short version
    of the release note), otherwise the German part of the note. English: the English part of the note, otherwise German."""
    parts = split_languages(note_md) if note_md else {}
    if lang == "en":
        order = [("en", parts.get("en", "")), ("de", changelog_md), ("de", parts.get("de", ""))]
    else:
        order = [("de", changelog_md), ("de", parts.get("de", "")), ("en", parts.get("en", ""))]
    for text_lang, md in order:
        text = to_text(md) if md else ""
        if text:
            return text, text_lang
    return "", ""


def _section(label: str, text: str, text_lang: str, lang: str) -> dict:
    note = ""
    if text_lang and text_lang != lang:
        note = "German only" if text_lang == "de" else "English only"
    return {"label": label, "value": text, "note": note}


def payload(*, own: str, kind: str = "dev", lang: str = "de", changelog_text: str = "", notes: dict | None = None,
            available: str = "", pending: str = "", which: str = "all", since: str = "") -> dict:
    """Content for "What's new".

    which "all": first a found update (available or pending, with all versions in between, from the
                 release notes), for an own install (kind "dev") "Nächste Fassung" of the file, then the
                 installed and the earlier versions.
    which "new": what was added since since up to the running version (after an update; without since only this one).
    notes: {version: {"body": Markdown, "date": YYYY-MM-DD}} from selfupdate; lang: "de" | "en"."""
    lang = "en" if lang == "en" else "de"
    notes = notes if isinstance(notes, dict) else {}
    own_key = version_key(own)
    own_plain = "%d.%d.%d" % own_key if own_key else str(own or "")
    log = parse(changelog_text)
    by_version = {s["version"]: s for s in log if s["version"]}

    def note_md(version: str) -> str:
        item = notes.get(version)
        return str(item.get("body") or "")[:MAX_NOTE] if isinstance(item, dict) else ""

    def note_date(version: str) -> str:
        item = notes.get(version)
        return str(item.get("date") or "") if isinstance(item, dict) else ""

    sections: list[dict] = []
    if which == "new":
        low = version_key(since)
        versions = [s["version"] for s in log if s["version"]] + [v for v in notes if version_key(v)]
        wanted = sorted({v for v in versions if version_key(v) and own_key and version_key(v) <= own_key
                         and (version_key(v) == own_key if low is None else version_key(v) > low)},
                        key=version_key, reverse=True)
        if own_key and own_plain not in wanted:
            wanted.insert(0, own_plain)
        for v in wanted:
            entry = by_version.get(v) or {}
            text, text_lang = _pick(lang, entry.get("body", ""), note_md(v))
            if text:
                date = _date_text(entry.get("date") or note_date(v), lang)
                label = "%s · installed" % v if v == own_plain else (v + (" · " + date if date else ""))
                sections.append(_section(label, text, text_lang, lang))
        title = "New in Vorbis OS %s" % own_plain
    else:
        target = pending or available
        target_key = version_key(target)
        if target_key and own_key and target_key > own_key:
            ahead = sorted({v for v in notes if version_key(v) and own_key < version_key(v) <= target_key} | {target},
                           key=version_key, reverse=True)
            for v in ahead:
                text, text_lang = _pick(lang, "", note_md(v))
                if not text:
                    continue
                label = ("%s · installed, takes effect after a restart" % v if v == pending else "%s · available" % v)
                sections.append(_section(label, text, text_lang, lang))
        if kind != "package":
            nxt = next((s for s in log if s["next"]), None)
            if nxt is not None:
                text = to_text(nxt["body"])
                if text:
                    sections.append(_section("After %s · not released yet" % own_plain, text, "de", lang))
        for s in log:
            key = version_key(s["version"])
            if not key or not own_key or key > own_key:
                continue
            text, text_lang = _pick(lang, s["body"], note_md(s["version"]))
            if not text:
                continue
            if key == own_key:
                label = "%s · installed" % s["version"]
            else:
                date = _date_text(s["date"] or note_date(s["version"]), lang)
                label = s["version"] + (" · " + date if date else "")
            sections.append(_section(label, text, text_lang, lang))
        title = "What's new in Vorbis OS"
    return {"title": title, "version": own_plain, "sections": sections[:MAX_SECTIONS],
            "empty": "No changes are listed for this version."}


def release_notes(data, limit: int = 10) -> dict:
    """Texts of the releases from GET /releases: {X.Y.Z: {"body", "date"}} for releases with tag vX.Y.Z (no drafts),
    at most limit, texts shortened. No packages needed for this (older versions have notes too)."""
    out: dict = {}
    for rel in data if isinstance(data, list) else []:
        if not isinstance(rel, dict) or rel.get("draft") is not False:
            continue
        m = re.match(r"^v(\d{1,4})\.(\d{1,4})\.(\d{1,4})$", str(rel.get("tag_name") or ""))
        if not m:
            continue
        version = "%d.%d.%d" % tuple(int(x) for x in m.groups())
        if version in out:
            continue
        body = rel.get("body")
        if not isinstance(body, str) or not body.strip():
            continue
        date = str(rel.get("published_at") or "")[:10]
        out[version] = {"body": body[:MAX_NOTE], "date": date if re.match(r"^\d{4}-\d{2}-\d{2}$", date) else ""}
        if len(out) >= limit:
            break
    return out
