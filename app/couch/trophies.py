"""Steam trophies (E124): achievements from Steam's cache, their rarity and icons.

Request 2026-10-27: progress per game, rarity, tiers and
a notification on unlock. Steam stores the achievements itself; this module only reads them (SAFETY 5
and 13: never write Steam files). Non-Steam games have none.

Files under <steam>/appcache/stats, binary KeyValues (parse_kv):
    UserGameStatsSchema_<appid>.bin      <appid> → stats → <statid> → type (4 resp. "ACHIEVEMENTS") → bits → <bit> →
                                         {name (API name), display → {name {english, german, …}, desc {…}, hidden,
                                         icon, icon_gray}}
    UserGameStats_<account>_<appid>.bin  cache → <statid> → {data (bit field of the unlocked ones), AchievementTimes
                                         {<bit>: Unix time}}; for numeric values (type INT) data is not a bit field
Account = SteamID64 − 76561197960265728 from loginusers.vdf (MostRecent, library.steam.account_id), otherwise the most recently
written user file. Verified on 2026-10-27 against 47 games on this machine (Resident Evil Village: 25 of 56).

Rarity: GetGlobalAchievementPercentagesForApp (public, no key; percent as text), cached for 7 days per game in
<cache>/trophies (store/cache.py; without network the last state applies, a 403 for unknown games counts
as "no data"). Tiers (our own definition): under 10 % gold, under 35 % silver, otherwise bronze; all of a
game's = platinum. Without rarity no tier (tier None).

Icons: Steam's CDN (ICON_URL; checked 2026-10-27: 64x64 JPEG, names as sha1 or, as with Portal 2, "WAKE_UP.jpg").
Loaded only on request of the page (icons) into <cache>/trophies/icons/<appid>/<name>, served through
couch://art (wiring_trophies registers the folder as a root). Hidden, locked trophies reveal neither name
nor description nor icon until they are unlocked.

Remembered state for the notifications: <state>/trophies-seen.json (Seen). Everything here blocks (disk, network): call
from the worker thread (wiring_trophies, lane "couch-trophies").
"""
from __future__ import annotations

import json
import os
import re
import struct
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from types import SimpleNamespace
from typing import Any, Callable

from . import jsontext, log
from .store import cache as store_cache
from .store.cache import StoreError

_log = log.get("trophies")

STEAMID64_BASE = 76561197960265728
API = "https://api.steampowered.com"
CDN = "https://cdn.cloudflare.steamstatic.com"
PCT_PATH = "/ISteamUserStats/GetGlobalAchievementPercentagesForApp/v0002/?gameid=%d&format=json"
ICON_PATH = "/steamcommunity/public/images/apps/%d/%s"
USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) VorbisOS"
TIMEOUT_S = 10.0
PCT_TTL = 7 * 86400.0
OFFLINE_PAUSE_S = 300.0         # after a fetch without network, do not ask again for this long
FETCH_GAP_S = 0.25              # between two rarity fetches (overview with many games)
GOLD_BELOW, SILVER_BELOW = 10.0, 35.0
TIERS = ("bronze", "silver", "gold")
LANGS = {"de": "german", "en": "english"}
MAX_FILE = 16 * 1024 * 1024     # largest file so far 0.55 MB (Company of Heroes 2, 452 achievements)
MAX_ICON = 256 * 1024
MAX_DEPTH = 32
ICONS_PER_CALL = 24
SINCE_SLACK_S = 120.0           # Steam's clock and the session start are not exactly the same
MARKER = ".couch-trophies"
SEEN_FILE = "trophies-seen.json"
_ICON_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,120}\.(?:jpg|jpeg|png)")
_USER_FILE = re.compile(r"UserGameStats_(\d{1,10})_(\d{1,10})\.bin")
_SCHEMA_FILE = re.compile(r"UserGameStatsSchema_(\d{1,10})\.bin")

# Type bytes of the binary KeyValues
T_NODE, T_STRING, T_INT32, T_FLOAT, T_UINT64, T_END, T_INT64 = 0, 1, 2, 3, 7, 8, 10


class KvError(ValueError):
    """File not readable: unknown type (4, 5, 6 …), too short, too deep."""


# ---------------------------------------------------------------- binary KeyValues
def _cstr(data: bytes, pos: int) -> tuple[str, int]:
    end = data.find(b"\0", pos)
    if end < 0:
        raise KvError("Unterminated string at byte %d" % pos)
    return data[pos:end].decode("utf-8", "replace"), end + 1


def _node(data: bytes, pos: int, depth: int) -> tuple[dict, int]:
    if depth > MAX_DEPTH:
        raise KvError("zu tief verschachtelt")
    out: dict = {}
    size = len(data)
    while pos < size:
        kind = data[pos]
        pos += 1
        if kind == T_END:
            return out, pos
        key, pos = _cstr(data, pos)
        if kind == T_NODE:
            value, pos = _node(data, pos, depth + 1)
        elif kind == T_STRING:
            value, pos = _cstr(data, pos)
        elif kind in (T_INT32, T_FLOAT, T_UINT64, T_INT64):
            fmt = {T_INT32: "<i", T_FLOAT: "<f", T_UINT64: "<Q", T_INT64: "<q"}[kind]
            width = struct.calcsize(fmt)
            if pos + width > size:
                raise KvError("File ends inside a value")
            (value,) = struct.unpack_from(fmt, data, pos)
            pos += width
        else:
            # 4 (wstring), 5 (colour), 6 (pointer) and unknown: better nothing than guessed
            raise KvError("Type %d at byte %d" % (kind, pos - 1))
        out[key] = value
    if depth:
        raise KvError("File ends inside a subtree")
    return out, pos


def parse_kv(data: bytes) -> dict:
    """A whole file; the top level ends with 0x08 or at the end of the file."""
    return _node(bytes(data), 0, 0)[0]


def read_kv(path: str) -> dict:
    with open(path, "rb") as f:
        data = f.read(MAX_FILE + 1)
    if len(data) > MAX_FILE:
        raise KvError("File larger than %d bytes" % MAX_FILE)
    return parse_kv(data)


# ---------------------------------------------------------------- Schema and state
def _texts(value: Any) -> dict[str, str]:
    """{language: text} without the "token" tag; a single text counts as English."""
    if isinstance(value, str):
        return {"english": value} if value else {}
    if not isinstance(value, dict):
        return {}
    return {str(k): v.strip() for k, v in value.items() if isinstance(v, str) and v.strip() and k != "token"}


def pick(texts: dict, lang: str) -> str:
    """Text in the UI language, otherwise English, otherwise any."""
    want = LANGS.get(lang, "english")
    return texts.get(want) or texts.get("english") or next(iter(texts.values()), "")


def _flag(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    return str(value or "").strip() not in ("", "0", "false")


def _icon(value: Any) -> str:
    name = str(value or "")
    return name if _ICON_NAME.fullmatch(name) and ".." not in name else ""


def _num(text: Any) -> tuple:
    return (int(text), "") if str(text).isdigit() else (1 << 40, str(text))


def achievements(tree: dict, appid: int) -> list[dict]:
    """Errungenschaften eines Schemas in Steams Reihenfolge (Stat, dann Bit)."""
    root = tree.get(str(appid)) if isinstance(tree, dict) else None
    if not isinstance(root, dict):
        root = next((v for v in (tree or {}).values() if isinstance(v, dict)), {})
    stats = root.get("stats")
    out: list[dict] = []
    for sid, st in sorted((stats or {}).items() if isinstance(stats, dict) else (), key=lambda kv: _num(kv[0])):
        if not isinstance(st, dict) or str(st.get("type")) not in ("4", "ACHIEVEMENTS"):
            continue
        bits = st.get("bits")
        for bit, b in sorted(bits.items() if isinstance(bits, dict) else (), key=lambda kv: _num(kv[0])):
            if not str(bit).isdigit() or int(bit) > 31 or not isinstance(b, dict):
                continue
            disp = b.get("display") if isinstance(b.get("display"), dict) else {}
            out.append({"key": "%s:%d" % (sid, int(bit)), "stat": str(sid), "bit": int(bit),
                        "api": str(b.get("name") or ""), "names": _texts(disp.get("name")),
                        "descs": _texts(disp.get("desc")), "hidden": _flag(disp.get("hidden")),
                        "icon": _icon(disp.get("icon")), "icon_gray": _icon(disp.get("icon_gray"))})
    return out


def game_name(tree: dict, appid: int) -> str:
    """"gamename" of the schema; Steam's placeholders ("ValveTestApp…") do not count."""
    root = tree.get(str(appid)) if isinstance(tree, dict) else None
    name = str((root or {}).get("gamename") or "") if isinstance(root, dict) else ""
    return "" if not name or name.startswith("ValveTestApp") or name.startswith("StudioSFApp") else name


def unlocked(tree: dict, items: list[dict]) -> dict[str, int]:
    """{key: Unix time (0 = unknown)} of the unlocked ones. The bit field data decides; if it is missing, a time counts."""
    cache = tree.get("cache") if isinstance(tree, dict) else None
    if not isinstance(cache, dict):
        return {}
    out: dict[str, int] = {}
    for item in items:
        st = cache.get(item["stat"])
        if not isinstance(st, dict):
            continue
        data = st.get("data")
        times = st.get("AchievementTimes") if isinstance(st.get("AchievementTimes"), dict) else {}
        stamp = times.get(str(item["bit"]))
        stamp = int(stamp) if isinstance(stamp, int) and not isinstance(stamp, bool) and stamp > 0 else 0
        if isinstance(data, int) and not isinstance(data, bool):
            got = (data & 0xFFFFFFFF) >> item["bit"] & 1
        else:
            got = stamp > 0
        if got:
            out[item["key"]] = stamp
    return out


def tier_of(percent: float | None) -> str | None:
    if percent is None:
        return None
    return "gold" if percent < GOLD_BELOW else "silver" if percent < SILVER_BELOW else "bronze"


def parse_percentages(raw: Any) -> dict[str, float]:
    """Answer of GetGlobalAchievementPercentagesForApp -> {API name: percent}."""
    node = raw.get("achievementpercentages") if isinstance(raw, dict) else None
    items = node.get("achievements") if isinstance(node, dict) else None
    out: dict[str, float] = {}
    for it in items if isinstance(items, list) else ():
        if not isinstance(it, dict) or not isinstance(it.get("name"), str):
            continue
        try:
            value = float(it.get("percent"))
        except (TypeError, ValueError):
            continue
        if 0.0 <= value <= 100.0:
            out[it["name"]] = value
    return out


# ---------------------------------------------------------------- Orte
def stats_dir(root: str) -> str:
    return os.path.join(root, "appcache", "stats")


def schema_path(root: str, appid: int) -> str:
    return os.path.join(stats_dir(root), "UserGameStatsSchema_%d.bin" % appid)


def user_path(root: str, account: int, appid: int) -> str:
    return os.path.join(stats_dir(root), "UserGameStats_%d_%d.bin" % (account, appid))


def account_of(root: str) -> int | None:
    """Account number of the user files: the most recently logged-in account (loginusers.vdf) if it has files, otherwise the
    account of the most recently written file."""
    try:
        names = os.listdir(stats_dir(root))
    except OSError:
        return None
    newest: dict[int, float] = {}
    for name in names:
        m = _USER_FILE.fullmatch(name)
        if not m:
            continue
        try:
            mtime = os.stat(os.path.join(stats_dir(root), name)).st_mtime
        except OSError:
            continue
        acct = int(m.group(1))
        newest[acct] = max(newest.get(acct, 0.0), mtime)
    if not newest:
        return None
    try:
        from .library import steam
        login = steam.account_id(SimpleNamespace(steam_root=root))
    except Exception:  # noqa: BLE001 (loginusers.vdf broken: then go by the files)
        login = None
    if login in newest:
        return login
    return max(newest, key=lambda a: newest[a])


def schema_appids(root: str) -> list[int]:
    try:
        names = os.listdir(stats_dir(root))
    except OSError:
        return []
    return sorted(int(m.group(1)) for m in (_SCHEMA_FILE.fullmatch(n) for n in names) if m and int(m.group(1)) > 0)


def _http_get(url: str, timeout: float = TIMEOUT_S, limit: int = 4 * 1024 * 1024) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json, image/*"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:      # noqa: S310 (addresses from fixed parts)
        return resp.read(limit + 1)


def _image_kind(data: bytes) -> str:
    if data[:3] == b"\xff\xd8\xff":
        return "jpg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    return ""


# ---------------------------------------------------------------- gemerkter Stand
class Seen:
    """What has already been reported: {"apps": {"<appid>": {"keys": [...], "all": bool}}}. A game without an entry has no
    state yet (on the first look it is only remembered, not reported)."""

    def __init__(self, state_dir: str):
        self.path = os.path.join(state_dir, SEEN_FILE)
        self.lock = threading.Lock()

    def _load(self) -> dict:
        try:
            with open(self.path, encoding="utf-8") as f:
                data = json.load(f)
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as e:
            _log.warning("%s unreadable, starting over: %s", self.path, e)
            return {}
        apps = data.get("apps") if isinstance(data, dict) else None
        return apps if isinstance(apps, dict) else {}

    def get(self, appid: int) -> tuple[set, bool] | None:
        node = self._load().get(str(appid))
        if not isinstance(node, dict) or not isinstance(node.get("keys"), list):
            return None
        return {k for k in node["keys"] if isinstance(k, str)}, bool(node.get("all"))

    def put(self, appid: int, keys: set, done: bool) -> None:
        apps = self._load()
        apps[str(appid)] = {"keys": sorted(keys), "all": bool(done)}
        try:
            from . import system
            system.write_atomic(self.path, jsontext.dumps({"apps": apps}, indent=1, sort_keys=True) + "\n")
        except OSError as e:
            _log.warning("%s not writable: %s", self.path, e)


# ---------------------------------------------------------------- Dienst
class Trophies:
    """Reading, rarity, icons, state for notifications. steam_root: path or function that returns it (None =
    no Steam). get(url) -> bytes; None = no network (test mode without a dummy). api/cdn: base of the addresses (in
    test mode the dummy on 127.0.0.1)."""

    def __init__(self, steam_root: Any, cache_dir: str, state_dir: str, get: Callable[[str], bytes] | None = _http_get,
                 clock: Callable[[], float] = time.time, monotonic: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep, api: str = API, cdn: str = CDN,
                 art_url: Callable[[str], str] | None = None, external: Any = None):
        self._root = steam_root
        self._external = external       # Aurelia: Stand ohne Steam-Dateien (store/aurelia_trophies.py)
        self.cache_dir = cache_dir
        self.icon_dir = os.path.join(cache_dir, "icons")
        self._get = get
        self._clock = clock
        self._mono = monotonic
        self._sleep = sleep
        self.api = api.rstrip("/")
        self.cdn = cdn.rstrip("/")
        self._art_url = art_url or (lambda p: "couch://art/" + urllib.parse.quote(os.path.abspath(p), safe=""))
        self.seen = Seen(state_dir)
        self._lock = threading.Lock()
        self._memo: dict[str, tuple] = {}       # path -> (id of the file, result)
        self._offline_until = -1e9
        self._last_fetch = -1e9

    # ------------------------------------------------------------ Locations and files
    def root(self) -> str | None:
        value = self._root() if callable(self._root) else self._root
        return value if isinstance(value, str) and value and os.path.isdir(stats_dir(value)) else None

    def usable(self) -> bool:
        return self.root() is not None or self._external is not None

    def ensure_cache(self) -> bool:
        """Create the cache together with its marker (before registering as an image root). False = not usable."""
        try:
            if os.path.islink(self.cache_dir):
                return False
            os.makedirs(self.icon_dir, exist_ok=True)
            marker = os.path.join(self.cache_dir, MARKER)
            if not os.path.isfile(marker):
                with open(marker, "w", encoding="utf-8") as f:
                    f.write("Rarity and icons of Steam trophies (Vorbis OS). Contents may be deleted.\n")
            return True
        except OSError as e:
            _log.warning("Trophies: cache %s cannot be created: %s", self.cache_dir, e)
            return False

    def _parsed(self, path: str, fn: Callable[[dict], Any]) -> Any:
        """fn(tree) of a file, remembered by mtime and size; None if it is missing or broken."""
        try:
            st = os.stat(path)
        except OSError:
            return None
        sig = (st.st_mtime_ns, st.st_size)
        with self._lock:
            hit = self._memo.get(path)
        if hit and hit[0] == sig:
            return hit[1]
        try:
            value = fn(read_kv(path))
        except (OSError, KvError) as e:
            _log.info("Trophies: %s not readable (%s)", os.path.basename(path), e)
            value = None
        with self._lock:
            self._memo[path] = (sig, value)
        return value

    def _schema(self, root: str, appid: int) -> dict | None:
        return self._parsed(schema_path(root, appid), lambda t: {"items": achievements(t, appid), "name": game_name(t, appid)})

    def _account(self, root: str) -> int | None:
        """account_of, remembered until the folder changes (the overview would otherwise ask it again per game)."""
        try:
            sig = os.stat(stats_dir(root)).st_mtime_ns
        except OSError:
            return None
        key = "account:" + root
        with self._lock:
            hit = self._memo.get(key)
        if hit and hit[0] == sig:
            return hit[1]
        acct = account_of(root)
        with self._lock:
            self._memo[key] = (sig, acct)
        return acct

    def user_file(self, appid: int) -> str | None:
        root = self.root()
        acct = self._account(root) if root else None
        return user_path(root, acct, appid) if acct is not None else None

    def state(self, appid: int, source: str = "files") -> tuple[list[dict], dict[str, int], str] | None:
        """(achievements, unlocked {key: time}, name from the schema) or None (no achievements).

        source: "files" Steam's own files (the ones the notices compare against); "memo" Aurelia's last answer if there is one; "live" Aurelia's
        answer (kept for a while, fetched if missing). The games run through Aurelia, not through the Steam client, so Steam's user file never
        learns about an unlock: where Aurelia answers, that answer wins, and Steam's files only fill in when it does not."""
        root = self.root()
        if not isinstance(appid, int) or appid <= 0:
            return None
        if self._external is not None:
            # Aurelia is the only source (the games do not run through the Steam client, so its files never learn an unlock)
            return self._external.fetch(appid) if source == "live" else self._external.peek(appid)
        schema = self._schema(root, appid) if root is not None else None
        if not schema or not schema["items"]:
            return self._external.fetch(appid) if self._external is not None else None
        items = schema["items"]
        path = self.user_file(appid)
        got = (self._parsed(path, lambda t: unlocked(t, items)) if path else None) or {}
        return items, got, schema["name"]

    # ------------------------------------------------------------ Netz
    def _net(self, url: str) -> bytes:
        if self._get is None:
            raise StoreError("no network")
        wait = self._last_fetch + FETCH_GAP_S - self._mono()
        if wait > 0:
            self._sleep(wait)
        self._last_fetch = self._mono()
        return self._get(url)

    def rarity(self, appid: int, fetch: bool = True) -> dict[str, float]:
        """{API name: percent}; without network the last state, otherwise {}. fetch False: only the cache."""
        key = "pct-%d" % appid
        path = store_cache.path_for(self.cache_dir, key)

        def stored() -> dict[str, float]:
            try:
                with open(path, encoding="utf-8") as f:
                    return parse_percentages(json.load(f))
            except (OSError, ValueError):
                return {}

        if not fetch or self._get is None or self._mono() < self._offline_until:
            return stored()

        def get() -> Any:
            try:
                return json.loads(self._net(self.api + PCT_PATH % appid).decode("utf-8"))
            except urllib.error.HTTPError as e:
                code = e.code
                e.close()
                if code in (400, 403, 404):
                    return {"achievementpercentages": {"achievements": []}}     # Steam does not know the game
                raise

        def failed(_error: BaseException) -> None:
            # No network or Steam is throttling: do not ask at all for a while (otherwise the overview has a wait per game)
            self._offline_until = self._mono() + OFFLINE_PAUSE_S

        try:
            return parse_percentages(store_cache.cached(self.cache_dir, key, get, PCT_TTL, clock=self._clock,
                                                        unreachable="Steam can't be reached right now.", on_error=failed))
        except StoreError:
            return {}

    def _icon_file(self, appid: int, name: str) -> str:
        return os.path.join(self.icon_dir, str(appid), name)

    def icon_url(self, appid: int, name: str) -> str | None:
        if not name:
            return None
        path = self._icon_file(appid, name)
        return self._art_url(path) if os.path.isfile(path) else None

    def _load_icon(self, appid: int, name: str) -> str | None:
        """One icon from the CDN into the cache; only JPEG/PNG up to MAX_ICON."""
        path = self._icon_file(appid, name)
        if os.path.isfile(path):
            return self._art_url(path)
        if self._get is None or self._mono() < self._offline_until or not self.ensure_cache():
            return None
        try:
            data = self._net(self.cdn + ICON_PATH % (appid, urllib.parse.quote(name)))
        except urllib.error.HTTPError as e:
            e.close()
            return None
        except Exception as e:  # noqa: BLE001 (no network: do not ask again for a while)
            _log.info("Trophies: icon %s/%s not loaded (%s)", appid, name, e)
            self._offline_until = self._mono() + OFFLINE_PAUSE_S
            return None
        if len(data) > MAX_ICON or not _image_kind(data):
            return None
        tmp = "%s.tmp-%d-%d" % (path, os.getpid(), threading.get_ident())
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(tmp, "wb") as f:
                f.write(data)
            os.replace(tmp, path)
        except OSError as e:
            _log.warning("Trophies: icon cannot be saved: %s", e)
            try:
                os.unlink(tmp)                  # only our own half-written file
            except OSError:
                pass
            return None
        return self._art_url(path)

    # ------------------------------------------------------------ View for the page
    @staticmethod
    def _shown_icon(item: dict, got: bool) -> str:
        if got:
            return item["icon"] or item["icon_gray"]
        return "" if item["hidden"] else (item["icon_gray"] or item["icon"])

    def game(self, appid: int, lang: str = "de", fetch: bool = True) -> dict | None:
        """Progress and list of a game: unlocked first (newest first), then locked (Steam's
        order). Hidden locked ones without name, text and icon. None = no achievements."""
        found = self.state(appid, "live")
        if found is None:
            return None
        items, got, name = found
        pct = self.rarity(appid, fetch)
        rows = []
        for n, item in enumerate(items):
            on = item["key"] in got
            secret = item["hidden"] and not on
            rarity = pct.get(item["api"]) if item["api"] else None
            rows.append({"key": item["key"], "unlocked": on, "time": got.get(item["key"], 0), "hidden": secret,
                         "name": "" if secret else pick(item["names"], lang), "desc": "" if secret else pick(item["descs"], lang),
                         "rarity": rarity, "tier": tier_of(rarity), "icon": self.icon_url(appid, self._shown_icon(item, on)),
                         "_n": n})
        rows.sort(key=lambda r: (not r["unlocked"], -r["time"] if r["unlocked"] else 0, r["_n"]))
        for r in rows:
            del r["_n"]
        return {"appid": appid, "name": name, "progress": progress(rows), "items": rows}

    def icons(self, appid: int, keys: Any) -> dict[str, str | None]:
        """Load the icons of the named trophies (at most ICONS_PER_CALL): {key: couch://art/… | None}."""
        found = self.state(appid, "memo")
        if found is None or not isinstance(keys, list):
            return {}
        items, got, _name = found
        by_key = {i["key"]: i for i in items}
        out: dict[str, str | None] = {}
        for key in [k for k in keys if isinstance(k, str)][:ICONS_PER_CALL]:
            item = by_key.get(key)
            if item is None:
                continue
            file = self._shown_icon(item, key in got)
            out[key] = self._load_icon(appid, file) if file else None
        return out

    def summary(self, titles: Callable[[int], str] | None = None, fetch: bool = True) -> dict:
        """Overview of all games with achievements: totals per tier and the games with progress (most recently
        unlocked first). Rarity only for games with progress (otherwise there is nothing to grade)."""
        root = self.root()
        totals = {"platinum": 0, "gold": 0, "silver": 0, "bronze": 0, "unknown": 0, "unlocked": 0, "total": 0, "games": 0}
        games = []
        if self._external is not None:
            ids = list(self._external.appids())
        else:
            ids = list(schema_appids(root)) if root else []
        for appid in ids:
            found = self.state(appid, "memo")
            if found is None:
                continue
            items, got, name = found
            totals["total"] += len(items)
            totals["games"] += 1
            if not got:
                continue
            pct = self.rarity(appid, fetch)
            rows = [{"unlocked": i["key"] in got, "time": got.get(i["key"], 0), "tier": tier_of(pct.get(i["api"]))}
                    for i in items]
            prog = progress(rows)
            for tier in ("platinum", "gold", "silver", "bronze", "unknown"):
                totals[tier] += prog["tiers"][tier]
            totals["unlocked"] += prog["unlocked"]
            title = (titles(appid) if titles else "") or name or "Steam game %d" % appid
            games.append({"appid": appid, "title": title, **prog})
        games.sort(key=lambda g: (-g["last"], g["title"].casefold()))
        return {"totals": totals, "games": games}

    # ------------------------------------------------------------ Mitteilungen
    def check(self, appid: int, lang: str = "de", since: float | None = None, start: bool = False) -> list[dict]:
        """Newly unlocked since the remembered state: [{"key", "name", "tier", "rarity"}], plus {"platinum": True}
        if the game became complete as a result. Everything unlocked is remembered afterwards (never twice).

        New is whatever Steam recorded with a time from since (session start, SINCE_SLACK_S margin); without a
        time only if it is not the baseline at start (start=True). So neither trophies from Steam's cloud
        (old times, e.g. after a reinstall) nor those earned outside the console arrive as a flood."""
        if self._external is not None:
            return []                       # with Aurelia the unlock notice comes from the game itself (the shim), not from comparing files
        found = self.state(appid)
        if found is None:
            return []
        items, got, _name = found
        floor = (since or 0.0) - SINCE_SLACK_S
        with self.seen.lock:
            before = self.seen.get(appid)
            keys, was_done = before if before is not None else (set(), False)
            now = set(got)
            done = len(now) == len(items)

            def fresh_one(key: str) -> bool:
                stamp = got.get(key, 0)
                return stamp >= floor if stamp else not start and before is not None
            fresh = [i for i in items if i["key"] in now and i["key"] not in keys and fresh_one(i["key"])]
            if before is not None and not (now - keys):
                return []
            self.seen.put(appid, keys | now, done or was_done)
        if not fresh:
            return []
        pct = self.rarity(appid)
        fresh.sort(key=lambda i: (got.get(i["key"], 0), i["key"]))
        out = [{"key": i["key"], "name": pick(i["names"], lang) or i["api"], "tier": tier_of(pct.get(i["api"])),
                "rarity": pct.get(i["api"])} for i in fresh]
        if done and not was_done:
            out.append({"platinum": True})
        return out


def progress(rows: list[dict]) -> dict:
    """Numbers of a game from its rows ({unlocked, time, tier}): platinum = all unlocked."""
    total = len(rows)
    on = [r for r in rows if r["unlocked"]]
    tiers = {"platinum": 1 if total and len(on) == total else 0, "gold": 0, "silver": 0, "bronze": 0, "unknown": 0}
    for r in on:
        tiers[r["tier"] or "unknown"] += 1
    return {"total": total, "unlocked": len(on), "percent": (len(on) * 100) // total if total else 0,
            "tiers": tiers, "platinum": bool(tiers["platinum"]), "last": max((r["time"] for r in on), default=0)}


# ---------------------------------------------------------------- Texts of the notifications
TITLES = {"bronze": "Bronze trophy unlocked", "silver": "Silver trophy unlocked",
          "gold": "Gold trophy unlocked", None: "Trophy unlocked"}
PLATINUM_TITLE = "Platinum trophy unlocked"
SINGLE = 3                      # this many individually; more at once (Steam wrote after the game) together


def icon_of(tier: str | None) -> str:
    """Icon in icons.svg: colored trophy per tier, otherwise the neutral one."""
    return "trophy-" + tier if tier in TIERS or tier == "platinum" else "trophy"


def messages(game: str, found: list[dict]) -> list[tuple[str, str, str]]:
    """(title, text, icon) per notification. Platinum always comes alone and last."""
    plain = [f for f in found if not f.get("platinum")]
    out: list[tuple[str, str, str]] = []
    shown = plain if len(plain) <= SINGLE else plain[:SINGLE - 1]
    for f in shown:
        out.append((TITLES.get(f.get("tier"), TITLES[None]), "“%s” · %s" % (f["name"], game), icon_of(f.get("tier"))))
    rest = plain[len(shown):]
    if rest:
        out.append(("%d more trophies unlocked" % len(rest), game, "trophy"))
    if any(f.get("platinum") for f in found):
        out.append((PLATINUM_TITLE, "All trophies in “%s”" % game, icon_of("platinum")))
    return out
