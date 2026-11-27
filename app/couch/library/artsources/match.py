"""Title matching for the artwork search: better no hit than a wrong one.

Two passes per source:

  strict     the same title, at most with a typo distance (``score`` >= 0.9), or an abbreviation
             in the search term stands for the initial letters of several words ("SotT").
  tolerant   only if the strict pass finds nothing:
             Edition     same title once the edition words at the end are dropped
                         („Horizon Zero Dawn“ / „Horizon Zero Dawn™ Remastered“)
             Subtitle    the search term ends in a number, the store title begins with it
                         and is then followed by a separator ("The Witcher 3" / "The Witcher 3: Wild
                         Hunt"), never a number or another title word
             Insertion   the store title inserts a subtitle between two separators
                         („Broken Sword - Reforged“ / „Broken Sword - Shadow of the Templars: Reforged“)

Guards in the tolerant pass: accessories (DLC, upgrade, soundtrack, demo, tool) never count;
several equally good candidates give no hit; if the hit list names another
game with the search term in its name ("Shadow of the Tomb Raider"), the search term is a
series name and there is nothing. For console games the system field counts.

Everything here is pure (no disk, no network) and fast.
"""
from __future__ import annotations

import difflib
import re
import unicodedata

MIN_SCORE = 0.9                    # strict: below this a name does not count as the same
SCORE_ACRONYM = 0.95
SCORE_EDITION = 0.88
SCORE_SUBTITLE = 0.8
SCORE_INFIX = 0.75

STRICT_LEVELS = ("strict", "acronym")
LEVEL_ORDER = ("strict", "acronym", "edition", "subtitle", "infix")

_MARKS = re.compile(r"[™®©℠]")
# Bracket suffixes that only name the platform. Others stay: "Resident Evil 2 (1998)"
# is a different game from "Resident Evil 2", the year is part of the name there.
_BRACKETS = re.compile(
    r"[(\[][^()\[\]]*\b(?:xbox|pc|windows|win ?1[01]|playstation|ps ?[45]|switch|steam|mac|linux)\b[^()\[\]]*[)\]]",
    re.I)
_WORD = re.compile(r"[^\W_]+", re.UNICODE)
# Separator between two words: colon, em dash, hyphen with spaces
_SEP_GAP = re.compile(r":|[–—]|\s-+\s")
_ROMAN = frozenset("i ii iii iv v vi vii viii ix x xi xii xiii xiv xv xvi xvii xviii xix xx".split())

# Edition suffixes: they only count as a suffix at the END of a title ("Ultimate Chicken Horse"
# stays). Adjectives count only together with "Edition": "Tomb Raider: Anniversary",
# "Mario Kart 8 Deluxe" and "Super Smash Bros. Ultimate" are games of their own.
_EDITION_KINDS = ("definitive", "complete", "enhanced", "deluxe", "ultimate", "gold", "premium", "standard",
                  "digital", "legendary", "anniversary", "special", "collectors", "collector s", "royal",
                  "game of the year", "goty")
EDITION_PHRASES = tuple(sorted((tuple(p.split()) for p in (
    "game of the year", "goty", "director s cut", "directors cut", "master collection", "stand alone",
    "standalone", "the final cut", "final cut", "for windows", "remastered", "remaster", "enhanced",
    "hd", "edition", "version", "pc", "windows",
) + tuple(k + " edition" for k in _EDITION_KINDS)), key=len, reverse=True))

# Accessories and tools: not a game, unless the search term names the same word
NONGAME_PHRASES = tuple(sorted((tuple(p.split()) for p in (
    "dlc", "soundtrack", "original soundtrack", "ost", "upgrade", "season pass", "expansion pass",
    "demo", "artbook", "art book", "bonus content", "pack", "bundle", "add on", "addon", "sdk",
    "redkit", "modkit", "toolkit", "devkit", "editor", "mod tools", "modding tools",
    "creation kit", "dedicated server", "benchmark", "playtest", "trailer", "wallpaper",
    "wallpapers", "erweiterung", "erweiterungspass", "saisonpass", "zusatzinhalt",
    "zusatzinhalte", "zusatzszenario", "paket", "sprachpaket", "language pack", "kostum", "kostume",
    "costume", "costumes", "skin", "skins", "trial", "testversion", "cashcard",
)), key=len, reverse=True))


# ------------------------------------------------------------------ Basic forms

def norm(text: str) -> str:
    """Lowercase, only a-z and 0-9, single spaces."""
    # Remove characters like ™ first: NFKD would turn them into the letters "TM"
    text = _MARKS.sub("", text or "").replace("&", " and ")
    text = unicodedata.normalize("NFKD", text)
    text = "".join(c for c in text if not unicodedata.combining(c))
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


def strip_brackets(text: str) -> str:
    """Remove bracket suffixes with the platform ("(Xbox One)", "[PC]")."""
    out = _BRACKETS.sub(" ", text or "")
    return out if _WORD.search(out) else (text or "")


def parts(text: str) -> list:
    """[(word, separator_before)] in lowercase. Unlike norm(), foreign letters are kept
    as a word ("Δ"): they are another title word, not a separator."""
    text = _MARKS.sub("", strip_brackets(text)).replace("&", " and ")
    text = unicodedata.normalize("NFKD", text)
    text = "".join(c for c in text if not unicodedata.combining(c)).lower()
    out, pos = [], 0
    for m in _WORD.finditer(text):
        gap = text[pos:m.start()]
        out.append((m.group(), bool(out) and bool(_SEP_GAP.search(gap))))
        pos = m.end()
    return out


def words(text: str) -> list:
    return [w for w, _sep in parts(text)]


def _numbers(tokens: list) -> list:
    return sorted(t for t in tokens if t.isdigit() or t in _ROMAN)


def _same_word(a: str, b: str) -> bool:
    """Same word up to a typo? Short words and plurals count as different."""
    if a == b:
        return True
    if len(a) < 5 or len(b) < 5:
        return False                                   # "Doom" / "Room"
    if a.rstrip("s") == b.rstrip("s"):
        return False                                   # "Alien" / "Aliens" are different games
    return difflib.SequenceMatcher(None, a, b).ratio() >= 0.8


def score(query: str, name: str) -> float:
    """Similarity 0…1. Certain (>= 0.9) is only the same title, at most with a typo distance.

    Pure character similarity is not enough: "Resident Evil 2" and "Resident Evil 3" would come
    to 0.93, "Alan Wake 2" and "Alan Wake" to 0.90. Hence guards: one word more or
    less (sequel, subtitle, DLC), differing numbers (also Roman), a different
    word at the same position. The store is full of games with almost the same name.
    """
    q, n = norm(query), norm(name)
    if not q or not n:
        return 0.0
    if q == n:
        return 1.0
    if q.replace(" ", "") == n.replace(" ", ""):
        return 0.98                                    # "Spider-Man" / "Spiderman"
    ratio = difflib.SequenceMatcher(None, q, n).ratio()
    qt, nt = q.split(), n.split()
    if len(qt) != len(nt):
        return min(ratio, 0.85)
    if _numbers(qt) != _numbers(nt):
        return min(ratio, 0.80)
    if not all(_same_word(a, b) for a, b in zip(qt, nt)):
        return min(ratio, 0.85)
    return ratio


def variants(title: str) -> list:
    """Spellings of a title for services whose search fails on ' - '."""
    seen, out = set(), []
    for v in (title, title.replace(" - ", ": "), title.replace(" - ", " "),
              re.sub(r"\(.*?\)|\[.*?\]", "", title).strip()):
        v = re.sub(r"\s+", " ", v).strip()
        if v and v.lower() not in seen:
            seen.add(v.lower())
            out.append(v)
    return out


def query_text(term: str) -> str:
    """Search term as it goes to a service: without trademark signs, brackets and
    hyphens (Steam search does not find "A - B", but "A B" it does)."""
    text = _MARKS.sub("", strip_brackets(term or ""))
    text = re.sub(r"\s[-–—]+\s|[–—_()\[\]]", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def slugify(term: str) -> str:
    """"Alan Wake 2" -> "alan-wake-2" (address form of the shops)."""
    return "-".join(norm(strip_brackets(term)).split())


def search_terms(*names) -> list:
    """Search terms of an entry without duplicates (compared by norm): title first, then
    folder name, then the slug as words."""
    out, seen = [], set()
    for name in names:
        if not isinstance(name, str):
            continue
        text = re.sub(r"\s+", " ", name.replace("_", " ")).strip()
        key = norm(strip_brackets(text))
        if len(key) < 2 or key in seen:
            continue
        seen.add(key)
        out.append(text)
    return out


# ------------------------------------------------------------------ Building blocks of the comparison

def _ends_with(tokens: list, phrase: tuple) -> bool:
    return len(tokens) >= len(phrase) and tuple(tokens[-len(phrase):]) == phrase


def strip_editions(tokens: list) -> tuple:
    """(Title without edition words at the end, number of removed words). Never down to nothing."""
    base, removed = list(tokens), 0
    changed = True
    while changed:
        changed = False
        for phrase in EDITION_PHRASES:
            if len(base) > len(phrase) and _ends_with(base, phrase):
                del base[-len(phrase):]
                removed += len(phrase)
                changed = True
                break
    return base, removed


def _contains(tokens: list, phrase) -> bool:
    n = len(phrase)
    return n > 0 and any(tuple(tokens[i:i + n]) == tuple(phrase) for i in range(len(tokens) - n + 1))


def is_accessory(name: str, term: str = "") -> bool:
    """Accessory instead of game (DLC, upgrade, soundtrack, demo, tool)? If the search term names
    the same word itself ("… Demo", "… Party Pack"), it is not one."""
    tokens, mine = words(name), words(term)
    return any(_contains(tokens, p) and not _contains(mine, p) for p in NONGAME_PHRASES)


def _acronym(short: list, full: list, used: bool = False) -> bool:
    """Does short fit full, when a word of short is the initial letters of several words?"""
    if not short:
        return used and not full
    if not full:
        return False
    if short[0] == full[0] and _acronym(short[1:], full[1:], used):
        return True
    w = short[0]
    if len(w) >= 3 and w.isalpha() and len(full) >= len(w) and all(full[i][:1] == w[i] for i in range(len(w))):
        return _acronym(short[1:], full[len(w):], True)
    return False


def relate(term: str, name: str) -> tuple:
    """How does a store title relate to the search term? (level, value): level from LEVEL_ORDER or None."""
    sc = score(strip_brackets(term), strip_brackets(name))
    if sc >= MIN_SCORE:
        return "strict", sc
    cparts = parts(name)
    tt, ct = words(term), [w for w, _s in cparts]
    if not tt or not ct:
        return None, 0.0
    if len(tt) <= 12 and len(ct) <= 12 and (_acronym(tt, ct) or _acronym(ct, tt)):
        return "acronym", SCORE_ACRONYM
    tb, _tn = strip_editions(tt)
    cb, _cn = strip_editions(ct)
    if tb == cb or score(" ".join(tb), " ".join(cb)) >= MIN_SCORE:
        return "edition", SCORE_EDITION
    n = len(tb)
    # Subtitle only after a number: "The Witcher 3" means exactly one part, "Tomb Raider"
    # on the other hand a whole series ("Tomb Raider: Legend" would be a different game)
    numbered = n >= 2 and (tb[-1].isdigit() or tb[-1] in _ROMAN)
    if numbered and len(cb) > n and cb[:n] == tb and cparts[n][1]:
        # exactly ONE subtitle: "X 3: Wild Hunt — Songs of the Past" is an addition to
        # "X 3: Wild Hunt", not another name for "X 3"
        if sum(1 for _w, sep in cparts[n:len(cb)] if sep) == 1:
            return "subtitle", SCORE_SUBTITLE
    if len(cb) > n >= 3:
        for k in range(2, n):                          # start at least two words, end at least one
            tail = tb[k:]
            cut = len(cb) - len(tail)
            if cb[:k] == tb[:k] and cb[cut:] == tail and cparts[k][1] and cparts[cut][1]:
                return "infix", SCORE_INFIX
    return None, 0.0


# ------------------------------------------------------------------ Selection

def _system_tier(cand: dict, system) -> int:
    """0 = matches the system (or no information), 1 = sister system, 2 = foreign."""
    if not system:
        return 0
    have = cand.get("systems")
    if not have:
        return 0
    if system in have:
        return 0
    return 1 if set(have) & {"switch", "wiiu"} else 2


def pick(terms, candidates, system=None) -> tuple:
    """Choose the certain hit from a candidate list.

    terms       search terms of the entry (title, folder name, slug as words)
    candidates  [{"name", "ref", "game": True|False|None, "systems"?: [..]}, …]; game None =
                not yet known (the source clarifies that with details())
    system      "switch" | "wiiu" | None

    Return (candidate | None, info) with info = {"score", "level", "term", "reason",
    "unverified": [candidates whose kind carries the decision and is not yet known]}.
    """
    terms = [t for t in terms if t]
    usable = [c for c in candidates if isinstance(c, dict) and c.get("name") and c.get("game") is not False]
    for tier in (0, 1):
        pool = [c for c in usable if _system_tier(c, system) == tier]
        if not pool:
            continue
        hit, info = _pick_in(terms, pool, usable)
        if hit is not None or info.get("unverified") or info.get("reason") == "mehrdeutig":
            return hit, info
    return None, {"score": 0.0, "level": None, "term": "", "reason": "no confident match", "unverified": []}


def _rate(terms, pool) -> list:
    rated = []
    for c in pool:
        best = None
        for term in terms:
            level, sc = relate(term, c["name"])
            if level is None:
                continue
            if level not in STRICT_LEVELS and is_accessory(c["name"], term):
                continue
            rank = (LEVEL_ORDER.index(level), -sc)
            if best is None or rank < best[0]:
                best = (rank, level, sc, term)
        if best:
            rated.append({"cand": c, "level": best[1], "score": best[2], "term": best[3]})
    return rated


def _same_ref(a: dict, b: dict) -> bool:
    return a.get("ref") is not None and a.get("ref") == b.get("ref") and a.get("source") == b.get("source")


def _result(rate: dict, reason: str = "") -> tuple:
    c = rate["cand"]
    info = {"score": round(float(rate["score"]), 3), "level": rate["level"], "term": rate["term"],
            "reason": reason, "unverified": [c] if c.get("game") is None else []}
    return (None if info["unverified"] else c), info


def _none(reason: str, unverified=()) -> tuple:
    return None, {"score": 0.0, "level": None, "term": "", "reason": reason,
                  "unverified": [c for c in unverified if c.get("game") is None]}


def _pick_in(terms, pool, everything) -> tuple:
    rated = _rate(terms, pool)
    if not rated:
        return _none("no confident match")
    # ---- strict: the best value wins; two different games with equally good names = nothing
    strict = [r for r in rated if r["level"] in STRICT_LEVELS]
    if strict:
        unknown = [r["cand"] for r in strict if r["cand"].get("game") is None]
        if unknown:
            # First clarify which of these is a game (the search also names DLC and music)
            return _none("unchecked", unknown[:5])
        top = max(r["score"] for r in strict)
        best = [r for r in strict if r["score"] == top]
        if len(best) > 1 and not all(_same_ref(best[0]["cand"], r["cand"]) for r in best[1:]):
            return _none("mehrdeutig")
        return _result(best[0])
    # ---- tolerant, level “Output” (edition): the same title in another edition
    editions = [r for r in rated if r["level"] == "edition"]
    if editions:
        for r in editions:
            r["extra"] = strip_editions(words(r["cand"]["name"]))[1]
        least = min(r["extra"] for r in editions)
        best = [r for r in editions if r["extra"] == least]
        unknown = [r["cand"] for r in best if r["cand"].get("game") is None]
        if unknown:
            return _none("unchecked", unknown[:5])
        if len(best) > 1:
            return _none("mehrdeutig")
        return _result(best[0])
    # ---- tolerant, levels "Untertitel" (subtitle) and "Einschub" (insertion)
    loose = [r for r in rated if r["level"] in ("subtitle", "infix")]
    for r in loose:
        r["parts"] = parts(r["cand"]["name"])
        r["base"], r["extra"] = strip_editions([w for w, _s in r["parts"]])
    roots = []
    for r in loose:
        # "X: Subtitle - Addition" belongs to "X: Subtitle" if that also exists
        owned = any(o is not r and len(o["base"]) < len(r["base"]) and r["base"][:len(o["base"])] == o["base"]
                    for o in loose)
        if not owned:
            roots.append(r)
    bases = {tuple(r["base"]) for r in roots}
    if len(bases) != 1:
        return _none("mehrdeutig")
    least = min(r["extra"] for r in roots)
    best = [r for r in roots if r["extra"] == least]
    unknown = [r["cand"] for r in best if r["cand"].get("game") is None]
    if unknown:
        return _none("unchecked", unknown[:5])
    if len(best) > 1:
        return _none("mehrdeutig")
    winner = best[0]
    # Series guard: if the list names another game with the search term in its name,
    # the search term is a series name ("Tomb Raider") and the subtitle hit is only one of many
    phrase = strip_editions(words(winner["term"]))[0]
    family = winner["base"]
    for c in everything:
        if c is winner["cand"] or is_accessory(c["name"], winner["term"]):
            continue
        tokens = strip_editions(words(c["name"]))[0]
        if tokens[:len(family)] == family:
            continue                                   # edition or addition of the same game
        if _contains(tokens, phrase):
            return _none("series name")
    return _result(winner)
