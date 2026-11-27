"""UI language: German or English (request 2026-10-25: "Also create an English version of the UI").

The page (app/web) has its texts in strings.js (English) and strings-de.js and receives the language via ?lang= (ui/host.py).
The core writes its texts in English (source language, 2026-11-21); what it sends to the page (bridge replies and events)
is translated for German by Rpc.out_filter = translate_tree in one place:

  * de.json: {English template: German template}. Templates with placeholders
    (%s, %d, %.1f, {0}, {name}) match the fully substituted text; the substituted values (titles, numbers)
    stay as they are.
  * en.json: {German template: English template} for the few core texts that are still written in German;
    for English only these (plus German dates and decimal numbers) are translated.
  * If a whole text does not match, it is translated sentence by sentence (composite messages); whatever is still missing
    stays German.
  * Never translated: identifiers, paths, addresses and values of selection rows (SKIP_KEYS, _skip_value), so the page
    does not send anything translated back.
"""
from __future__ import annotations

import json
import os
import re
import threading
from typing import Any

LANGS = ("de", "en")
NAMES = {"de": "Deutsch", "en": "English"}
_HERE = os.path.dirname(os.path.abspath(__file__))
# Real placeholders (a space as format flag does not count: "50 % sparen" is not one) and the doubled ones
_MARK = re.compile(r"%(?:\([^)]*\))?[-+#0]*\d*(?:\.\d+)?[sdifr]|\{[A-Za-z0-9_]*\}")
_PH = re.compile(r"%%|\{\{|\}\}|" + _MARK.pattern)
_MONTHS_EN = ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
              "November", "December")
_MONTHS_DE = ("Januar", "Februar", "März", "April", "Mai", "Juni", "Juli", "August", "September", "Oktober",
              "November", "Dezember")
_DAYS_EN = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
_DAYS_DE = ("Montag", "Dienstag", "Mittwoch", "Donnerstag", "Freitag", "Samstag", "Sonntag")
_SHORT_EN = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
_SHORT_DE = ("Jan.", "Feb.", "März", "Apr.", "Mai", "Juni", "Juli", "Aug.", "Sept.", "Okt.", "Nov.", "Dez.")
# The core writes dates and numbers the English way; for German they are converted here:
# “Saturday, November 21, 2026, 17:30” -> „Samstag, 21. November 2026, 17:30 Uhr“, “21 Oct” -> „21 Okt.“, “1.5 GB” -> „1,5 GB“
_DATE_FULL = re.compile(r"\b(?:(%s), )?(%s) (\d{1,2}), (\d{4})(?:, (\d{1,2}:\d{2}))?" % ("|".join(_DAYS_EN), "|".join(_MONTHS_EN)))
_MONTH_YEAR = re.compile(r"\b(%s) (\d{4})\b" % "|".join(_MONTHS_EN))
_SHORT_DATE = re.compile(r"\b(\d{1,2}) (%s)\b" % "|".join(_SHORT_EN))
_NUMBER_UNIT = re.compile(r"(?<![\d.,])(\d{1,3}(?:,\d{3})+|\d+)\.(\d{1,2})(?=\s?(?:(?:GB|MB|KB|TB|Mbit/s|Mb/s|ms|Hz|GHz|MHz|Nits)(?![A-Za-z])|%))")
_SENTENCE = re.compile(r"(?<=[.!?…“”])\s+(?=[A-ZÄÖÜ„“])")
MAX_TEMPLATE_LEN = 4000       # longer texts are only translated when they are an exact catalog key
SKIP_KEYS = frozenset({"svg", "steam",       # texts from Steam (E123) already arrive in the UI language
                       "id", "ids", "path", "paths", "url", "uri", "href", "src", "appId", "app_id", "entryId",
                       "entry_id", "exe", "dir", "file", "files", "icon", "art", "cover", "tile", "hero", "logo",
                       "key", "kind", "type", "page", "rows_page", "role", "state", "source", "store", "sid",
                       "slug", "code", "reason", "phase", "action", "event", "method", "name_id", "uuid", "mac",
                       "address", "ssid", "sink", "profile", "connector", "lang", "language", "version",
                       "error", "exts", "flatpak", "game_id", "gameId",
                       "theme", "themeCss"})       # Design (E113): CSS stays as it is ("hsl(200,50%)" is not a decimal number)


def language(config: Any = None, env: Any = None) -> str:
    """Chosen language (ui.language); empty = by system language (de* -> German, otherwise English)."""
    try:
        value = str(config.get("ui.language", "") or "") if config is not None else ""
    except Exception:
        value = ""
    if value in LANGS:
        return value
    env = os.environ if env is None else env
    loc = env.get("LC_ALL") or env.get("LC_MESSAGES") or env.get("LANG") or ""
    return "de" if loc.lower().startswith("de") else "en"


def _literal(text: str) -> str:
    return text.replace("%%", "%").replace("{{", "{").replace("}}", "}")


def _unescape_marks(text: str) -> str:
    """Hide doubled characters so that "%%s" or "{{x}}" do not count as placeholders."""
    return text.replace("%%", "\0").replace("{{", "\1").replace("}}", "\2")


def _split(text: str) -> list[str]:
    """Split a template at the real placeholders; doubled characters stay in the text (later _literal)."""
    hidden = _unescape_marks(text)
    parts = _MARK.split(hidden)
    return [p.replace("\0", "%%").replace("\1", "{{").replace("\2", "}}") for p in parts]


class Catalog:
    def __init__(self, pairs: dict, lang: str = "en"):
        self.de = lang == "de"                  # dates and decimal numbers are converted to the German way
        self.exact: dict[str, str] = {}
        self.buckets: dict[str, list] = {}
        self.prefixes: list = []                # prefix like "Last checked: " + value (composed in code)
        for de, en in pairs.items():
            if not isinstance(de, str) or not isinstance(en, str) or not de or de == en:
                continue
            marks = _MARK.findall(_unescape_marks(de))
            if not marks:
                self.exact.setdefault(_literal(de), _literal(en))
                if de.endswith((": ", " · ", " – ", "/")) and len(de) > 3:
                    self.prefixes.append((_literal(de), _literal(en)))
                continue
            parts = _split(de)
            literals = [_literal(p) for p in parts]
            if not "".join(literals).strip():
                continue                            # placeholders only: nothing to translate
            rx = "".join(re.escape(lit) + ("(.+?)" if i < len(marks) else "") for i, lit in enumerate(literals))
            self.buckets.setdefault(literals[0][:3], []).append((re.compile(rx + r"\Z", re.S), marks, en))

    def _template(self, text: str) -> str | None:
        for key in (text[:3], text[:2], text[:1], ""):
            for rx, marks, en in self.buckets.get(key, ()):
                m = rx.match(text)
                if m:
                    # Substituted parts that are themselves console text ("wird installiert"), are translated too;
                    # titles and numbers are not in the list and stay
                    return _fill(en, marks, tuple(self.exact.get(g, g) for g in m.groups()))
        return None

    def translate(self, text: str) -> str:
        out = self._translate(text)
        return _numbers_de(_dates_de(out)) if self.de and any(c.isdigit() for c in out) else out

    def _translate(self, text: str) -> str:
        hit = self.exact.get(text)
        if hit is not None:
            return hit
        if len(text) < 2 or len(text) > MAX_TEMPLATE_LEN or not any(c.isalpha() for c in text):
            return text                         # (big payloads such as an svg would make the template regexes crawl)
        hit = self._template(text)
        if hit is not None:
            return hit
        parts = _SENTENCE.split(text)
        if len(parts) > 1:
            out = [self.exact.get(p) or self._template(p) or p for p in parts]
            if out != parts:
                return " ".join(out)
        for de, en in self.prefixes:
            if text.startswith(de):
                rest = text[len(de):]
                return en + (self.exact.get(rest) or self._template(rest) or rest)
        return text



def _dates_de(text: str) -> str:
    """English dates to German (see _DATE_FULL)."""
    def full(m: re.Match) -> str:
        day, month, d, y, clock = m.groups()
        out = "%s%s. %s %s" % (_DAYS_DE[_DAYS_EN.index(day)] + ", " if day else "", d, _MONTHS_DE[_MONTHS_EN.index(month)], y)
        return out + (", %s Uhr" % clock if clock else "")
    text = _DATE_FULL.sub(full, text)
    text = _MONTH_YEAR.sub(lambda m: "%s %s" % (_MONTHS_DE[_MONTHS_EN.index(m.group(1))], m.group(2)), text)
    return _SHORT_DATE.sub(lambda m: "%s %s" % (m.group(1), _SHORT_DE[_SHORT_EN.index(m.group(2))]), text)


def _numbers_de(text: str) -> str:
    """"1,234.5 GB" -> "1.234,5 GB": comma and point swap places before a unit."""
    return _NUMBER_UNIT.sub(lambda m: m.group(1).replace(",", ".") + "," + m.group(2), text)


def _fill(en: str, marks: list, values: tuple) -> str:
    """English template with the values of the German text: %-placeholders in order, {x} by name."""
    named = {m: v for m, v in zip(marks, values) if m.startswith("{")}
    pos = iter(v for m, v in zip(marks, values) if m.startswith("%"))

    def put(m: re.Match) -> str:
        tok = m.group(0)
        if tok == "%%":
            return "%"
        if tok == "{{":
            return "{"
        if tok == "}}":
            return "}"
        if tok.startswith("{"):
            return named.get(tok, tok)
        return next(pos, tok)
    return _PH.sub(put, en)


_lock = threading.Lock()
_catalogs: dict[str, Catalog] = {}


def catalog(lang: str = "en") -> Catalog:
    with _lock:
        if lang not in _catalogs:
            try:
                with open(os.path.join(_HERE, lang + ".json"), encoding="utf-8") as f:
                    pairs = json.load(f)
            except (OSError, ValueError):
                pairs = {}
            _catalogs[lang] = Catalog(pairs if isinstance(pairs, dict) else {}, lang)
        return _catalogs[lang]


def _skip_value(obj: dict) -> bool:
    """Values of selection rows and their options go back to the core: never translate."""
    # Every row has an options field (mostly None): only real selection lists count, otherwise info values
    # ("Verbunden") would stay German too
    return bool(obj.get("options")) or ("label" in obj and "value" in obj and "type" not in obj) or \
        obj.get("type") in ("select", "toggle", "slider")


def translate_tree(obj: Any, cat: Catalog | None = None) -> Any:
    """Copy of obj with translated texts (dicts, lists, strings)."""
    cat = cat or catalog("en")
    if isinstance(obj, str):
        return cat.translate(obj)
    if isinstance(obj, list):
        return [translate_tree(v, cat) for v in obj]
    if isinstance(obj, tuple):
        return tuple(translate_tree(v, cat) for v in obj)
    if isinstance(obj, dict):
        keep_value = _skip_value(obj)
        out = {}
        for k, v in obj.items():
            if k in SKIP_KEYS or (k == "value" and keep_value) or (isinstance(k, str) and k.endswith(("Id", "_id", "Path", "_path"))):
                out[k] = v
            else:
                out[k] = translate_tree(v, cat)
        return out
    return obj


def filter_for(lang: str):
    """The out_filter of the bridge for a UI language."""
    cat = catalog(lang if lang in LANGS else "en")
    return lambda obj: translate_tree(obj, cat)


def t(text: str, lang: str) -> str:
    """A text for windows outside the page (browser, terminal)."""
    return catalog(lang if lang in LANGS else "en").translate(text)
