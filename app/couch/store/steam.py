"""Read the Steam shop (blueprint E68): lists, search, details, Steam Deck and ProtonDB ratings.

Sources are the interfaces the shop page itself uses (no login):
    /api/featuredcategories     specials, top sellers, new releases, coming soon
    /search/results             lists and search (like the shop page, E70)
    /api/appdetails             details of a game (price, texts, images, data)
    /saleaction/ajaxgetdeckappcompatibilityreport   Steam Deck rating
    protondb.com/api/v1/reports/summaries/<id>.json  rating by Linux players
Prices in the user's country and currency (cc=<country>), texts in the UI language (configure()). Responses are cached
(lists 30 min, details 6 h, store/cache.py, keyed by country and language); without network the last state applies,
otherwise StoreError with a German sentence.
"""
from __future__ import annotations

import hashlib
import html
import json
import re
import time
import urllib.parse
import urllib.request

from . import cache
from .cache import StoreError  # noqa: F401 (the other shops take it from here)


class NotListed(StoreError):
    """appdetails says success:false: the shop does not (or no longer) carry the game. Not a network error (E99)."""

SHOP = "https://store.steampowered.com"
CDN = "https://shared.akamai.steamstatic.com/store_item_assets/steam/apps/%d/%s"
# Newer games store their images under steam/apps/<id>/<check id>/<name>; the real address
# is given only by GetItems (asset_url_format). The fixed address above then returns 404 (2026-10-21)
ASSET_BASE = "https://shared.akamai.steamstatic.com/store_item_assets/"
ITEMS_URL = "https://api.steampowered.com/IStoreBrowseService/GetItems/v1"
CC, LANG = "us", "english"       # set by configure() at startup (country of the user, UI language)
STEAM_LANGUAGES = {"de": "german", "en": "english"}


def detect_country(environ=None) -> str:
    """Two-letter country code (lower case) for prices: COUCH_STORE_CC, then the region of the monetary locale
    (LC_MONETARY, LC_ALL, LANG: "pt_BR.UTF-8" -> "br"), otherwise "us"."""
    import os
    env = os.environ if environ is None else environ
    forced = str(env.get("COUCH_STORE_CC") or "").strip().lower()
    if re.fullmatch(r"[a-z]{2}", forced):
        return forced
    for key in ("LC_MONETARY", "LC_ALL", "LANG"):
        m = re.match(r"^[A-Za-z]{2,3}_([A-Za-z]{2})", str(env.get(key) or ""))
        if m:
            return m.group(1).lower()
    return "us"


def configure(country: str = "", language: str = "") -> None:
    """Country for prices and language of the texts (the UI language: de | en). Called once by the wiring."""
    global CC, LANG
    cc = str(country or "").strip().lower()
    CC = cc if re.fullmatch(r"[a-z]{2}", cc) else detect_country()
    LANG = STEAM_LANGUAGES.get(str(language or "").strip().lower(), "english")
USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) VorbisOS"
TIMEOUT_S = 15.0
LIST_TTL = 30 * 60
DETAIL_TTL = 6 * 3600
SECTIONS = (("specials", "Deals"), ("top_sellers", "Top sellers"), ("new_releases", "New"),
            ("coming_soon", "Coming soon"))
# Steam also sells devices; only games appear in the console's store
HARDWARE = re.compile(r"^(steam (machine|controller|deck|frame|link)|valve index)\b", re.I)
DECK = {3: "verified", 2: "playable", 1: "unsupported"}
PAGE = 50
# Shop search lists (E70): per tab the search switches; always games only (category1=998)
LISTS = {"specials": {"specials": "1"}, "top_sellers": {"filter": "topsellers"},
         "new_releases": {"filter": "popularnew"}, "coming_soon": {"filter": "comingsoon"}}
# Genres (E70, request: "filter by categories … i.e. by genre"): Steam tags
GENRES = (("action", "Action", 19), ("adventure", "Adventure", 21), ("rpg", "Role-playing", 122),
          ("strategy", "Strategy", 9), ("simulation", "Simulation", 599), ("shooter", "Shooter", 1774),
          ("horror", "Horror", 1667), ("openworld", "Open World", 1695), ("survival", "Survival", 1662),
          ("racing", "Racing", 699), ("sports", "Sports", 701), ("fighting", "Fighting", 1743),
          ("platformer", "Platformer", 1625), ("puzzle", "Puzzle", 1664), ("coop", "Co-op", 1685),
          ("indie", "Indie", 492), ("casual", "Casual", 597))


def _get(url: str, timeout: float = TIMEOUT_S):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:   # noqa: S310 (fixed https addresses)
        return json.loads(resp.read(8 * 1024 * 1024).decode("utf-8"))


# Currency -> (symbol, symbol first?, decimal separator, thousands separator)
CURRENCIES = {"EUR": ("€", False, ",", "."), "BRL": ("R$", True, ",", "."), "USD": ("$", True, ".", ","),
              "GBP": ("£", True, ".", ","), "CAD": ("CDN$", True, ".", ","), "AUD": ("A$", True, ".", ","),
              "MXN": ("Mex$", True, ".", ","), "ARS": ("ARS$", True, ",", "."), "CLP": ("CLP$", True, ",", "."),
              "PLN": ("zł", False, ",", " "), "RUB": ("pуб.", False, ",", " "), "JPY": ("¥", True, ".", ","),
              "CHF": ("CHF", True, ".", "'")}


def price_text(cents, currency: str = "EUR") -> str:
    """Amount in cents as text in the currency's usual style: "R$ 1.234,50", "$12.34", "9,99 €"."""
    try:
        value = int(cents) / 100.0
    except (TypeError, ValueError):
        return ""
    code = str(currency or "EUR").upper()
    symbol, before, dec, thou = CURRENCIES.get(code, (code, True, ".", ","))
    whole, frac = ("%.2f" % value).split(".")
    whole = re.sub(r"(?<=\d)(?=(\d{3})+$)", thou, whole)
    amount = whole + dec + frac
    return (symbol + " " + amount) if before and len(symbol) > 1 else (symbol + amount) if before else (amount + " " + symbol)


def tidy_price(text: str) -> str:
    """Prices from the shop pages: a space between a euro sign or "R$" and the amount as elsewhere ("9,99 €", "R$ 39,80")."""
    text = str(text or "").replace("€", " €").replace("  ", " ").strip()
    return re.sub(r"^R\$\s*(?=\d)", "R$ ", text)


def strip_html(text: str) -> str:
    """Descriptions come as HTML; the console shows plain text with paragraphs."""
    text = re.sub(r"(?i)<br\s*/?>|</p>|</li>|</h\d>", "\n", text or "")
    text = re.sub(r"(?i)<li[^>]*>", "• ", text)
    text = re.sub(r"<[^>]+>", "", text)
    text = html.unescape(text)
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    return re.sub(r"\n\s*\n+", "\n\n", text).strip()


def clip(text: str, limit: int = 400) -> str:
    """Short description at most limit characters, cut at a sentence or word end with "…" (GOG used to end
    mid-word otherwise: "… sonnigen und ries", 2026-10-22)."""
    text = re.sub(r"\s+", " ", str(text or "")).strip()
    if len(text) <= limit:
        return text
    cut = text[:limit]
    end = max(cut.rfind(". "), cut.rfind("! "), cut.rfind("? "))
    if end >= limit // 2:
        return cut[:end + 1]
    return cut[:cut.rfind(" ")].rstrip(" ,;:–-") + " …" if " " in cut else cut + "…"


class SteamStore:
    def __init__(self, cache_dir: str, get=_get, clock=time.time):
        self.cache_dir = cache_dir
        self._get = get
        self._clock = clock

    # ------------------------------------------------------------ Zwischenspeicher
    def _cached(self, key: str, url: str, ttl: float):
        return cache.cached(self.cache_dir, "%s-%s-%s" % (CC, LANG, key), lambda: self._get(url), ttl, clock=self._clock,
                            unreachable="The Steam store can't be reached right now.")

    # ------------------------------------------------------------ Bilder
    def assets(self, appids: list) -> dict:
        """Real image addresses via GetItems: {appid: {"hero", "cover", "header"}}, the largest
        version (background 3840x1240, where there is one). Cached. Raises StoreError."""
        ids = sorted({int(a) for a in appids})
        if not ids:
            return {}
        req = {"ids": [{"appid": a} for a in ids], "context": {"language": LANG, "country_code": CC.upper()},
               "data_request": {"include_assets": True}}
        url = ITEMS_URL + "?input_json=" + urllib.parse.quote(json.dumps(req, separators=(",", ":")))
        # Key over all ids (like GOG): truncated, lists that differ only at the end (among the new
        # games with the largest ids) shared one response, and the new games stayed without an image
        key = "assets-" + hashlib.sha1(",".join(str(a) for a in ids).encode()).hexdigest()[:20]
        data = self._cached(key, url, DETAIL_TTL)
        out: dict = {}
        items = ((data.get("response") if isinstance(data, dict) else None) or {}).get("store_items") or []
        for it in items:
            a = it.get("assets") if isinstance(it, dict) and isinstance(it.get("assets"), dict) else {}
            fmt = str(a.get("asset_url_format") or "")
            if not fmt or not str(it.get("appid") or "").isdigit():
                continue

            def pick(*keys: str) -> str:
                return next((ASSET_BASE + fmt.replace("${FILENAME}", str(a[k])) for k in keys if a.get(k)), "")
            out[int(it["appid"])] = {"hero": pick("library_hero_2x", "library_hero"),
                                     "cover": pick("library_capsule_2x", "library_capsule"),
                                     "header": pick("header_2x", "header")}
        return out

    def _real_images(self, cards: list) -> list:
        """Preview images with the real address (header image, double size, where available): the
        fixed address from card() was missing on 2026-10-21 for 3 to 5 of 12 games per tab.
        Without a response from GetItems it stays as it is."""
        ids = [int(c["id"]) for c in cards if str(c.get("id") or "").isdigit()]
        try:
            real = self.assets(ids)
        except StoreError:
            return cards
        for c in cards:
            header = (real.get(int(c["id"])) or {}).get("header") if str(c.get("id") or "").isdigit() else ""
            if header:
                c["image"] = header
        return cards

    # ------------------------------------------------------------ Listen
    @staticmethod
    def card(appid: int, name: str, image: str = "", final=None, original=None, discount: int = 0,
             currency: str = "EUR", free: bool = False) -> dict:
        out = {"store": "steam", "id": str(appid), "title": name, "image": image or CDN % (appid, "header.jpg"),
               "price": "", "original": "", "discount": int(discount or 0)}
        if free:
            out["price"] = "Free"
        elif final is not None:
            out["price"] = "Free" if int(final) == 0 else price_text(final, currency)
            if out["discount"] and original:
                out["original"] = price_text(original, currency)
        return out

    def front(self) -> list[dict]:
        """[{id, title, items: [card]}] for the store's tabs."""
        data = self._cached("featured", "%s/api/featuredcategories?cc=%s&l=%s" % (SHOP, CC, LANG), LIST_TTL)
        out = []
        for key, title in SECTIONS:
            seen, items = set(), []
            for it in ((data.get(key) or {}).get("items") or []) if isinstance(data, dict) else []:
                appid = it.get("id")
                if not isinstance(appid, int) or appid in seen or HARDWARE.search(str(it.get("name") or "")):
                    continue
                seen.add(appid)
                card = self.card(appid, str(it.get("name") or ""), str(it.get("header_image") or ""),
                                 it.get("final_price"), it.get("original_price"),
                                 it.get("discount_percent") if it.get("discounted") else 0,
                                 str(it.get("currency") or "EUR"))
                if key == "coming_soon" and not it.get("final_price") and "demo" not in card["title"].lower():
                    card["price"] = "Coming soon"          # no price yet, not free
                items.append(card)
            out.append({"id": key, "title": title, "items": items})
        return out

    # ------------------------------------------------------------ Einzelheiten
    def browse(self, kind: str, page: int = 0, genre: str = "", term: str = "") -> dict:
        """One page of a list (tab) or of the search: {items, total, more}. Pages of PAGE each."""
        params = {"query": "", "start": str(max(0, int(page)) * PAGE), "count": str(PAGE), "category1": "998",
                  "cc": CC, "l": LANG, "infinite": "1", **LISTS.get(kind, {})}
        if kind == "search":
            params["term"] = (term or "").strip()[:100]
            if not params["term"]:
                return {"items": [], "total": 0, "more": False}
        tag = next((g[2] for g in GENRES if g[0] == genre), None)
        if tag:
            params["tags"] = str(tag)
        url = SHOP + "/search/results/?" + urllib.parse.urlencode(params)
        data = self._cached("list-" + re.sub(r"[^\w]", "_", "%s-%s-%s-%s" % (kind, genre, page, params.get("term", "")))[:120],
                            url, LIST_TTL)
        if not isinstance(data, dict):
            raise StoreError("The Steam store didn't return a list.")
        items = parse_results(str(data.get("results_html") or ""))
        if kind == "coming_soon":
            for c in items:                 # no price yet does not mean free
                if c["price"] in ("", "Free", "Kostenlos") and "demo" not in c["title"].lower():
                    c["price"] = "Coming soon"
        total = int(data.get("total_count") or 0)
        return {"items": self._real_images(items), "total": total, "more": (int(page) + 1) * PAGE < total and bool(items)}

    def details(self, appid: int) -> dict:
        url = "%s/api/appdetails?appids=%d&cc=%s&l=%s" % (SHOP, appid, CC, LANG)
        raw = self._cached("app-%d" % appid, url, DETAIL_TTL)
        node = (raw or {}).get(str(appid)) if isinstance(raw, dict) else None
        if not isinstance(node, dict) or not node.get("success") or not isinstance(node.get("data"), dict):
            raise NotListed("The Steam store has no details for this game.")
        d = node["data"]
        po = d.get("price_overview") if isinstance(d.get("price_overview"), dict) else {}
        shots = [s.get("path_full") for s in d.get("screenshots") or [] if isinstance(s, dict) and s.get("path_full")]
        req = d.get("pc_requirements") if isinstance(d.get("pc_requirements"), dict) else {}
        platforms = d.get("platforms") if isinstance(d.get("platforms"), dict) else {}
        out = {
            "store": "steam", "id": str(appid), "type": str(d.get("type") or ""),
            "title": str(d.get("name") or ""), "short": strip_html(str(d.get("short_description") or "")),
            "about": strip_html(str(d.get("about_the_game") or d.get("detailed_description") or ""))[:6000],
            "image": str(d.get("header_image") or CDN % (appid, "header.jpg")),
            "hero": CDN % (appid, "library_hero.jpg"), "cover": CDN % (appid, "library_600x900.jpg"),   # s. u. (assets)
            "screenshots": shots[:12],
            "free": bool(d.get("is_free")),
            "price": "Free" if d.get("is_free") else tidy_price(po.get("final_formatted")),
            "original": tidy_price(po.get("initial_formatted")) if po.get("discount_percent") else "",
            "discount": int(po.get("discount_percent") or 0),
            "buyable": bool(po) or bool(d.get("is_free")),
            "release": str((d.get("release_date") or {}).get("date") or ""),
            "coming_soon": bool((d.get("release_date") or {}).get("coming_soon")),
            "developers": [str(x) for x in d.get("developers") or []][:3],
            "publishers": [str(x) for x in d.get("publishers") or []][:3],
            "genres": [str(g.get("description")) for g in d.get("genres") or [] if isinstance(g, dict)][:4],
            "metacritic": int((d.get("metacritic") or {}).get("score") or 0),
            "controller": str(d.get("controller_support") or ""),
            "linux": bool(platforms.get("linux")),
            "size_gb": required_gb(str(req.get("minimum") or "")),
            "url": "%s/app/%d/" % (SHOP, appid),
        }
        try:
            real = self.assets([appid]).get(appid) or {}
        except StoreError:
            real = {}                               # without a response the fixed address stays (older games)
        for key in ("hero", "cover"):
            if real.get(key):
                out[key] = real[key]
        if real and not real.get("hero") and shots:
            out["hero"] = shots[0]                  # no wide header image on file: first screenshot
        return out

    def deck(self, appid: int) -> str:
        """"verified" | "playable" | "unsupported" | "" (unbekannt)."""
        url = "%s/saleaction/ajaxgetdeckappcompatibilityreport?nAppID=%d&l=%s" % (SHOP, appid, LANG)
        try:
            data = self._cached("deck-%d" % appid, url, DETAIL_TTL)
            return DECK.get(int(((data or {}).get("results") or {}).get("resolved_category") or 0), "")
        except (StoreError, TypeError, ValueError, AttributeError):
            return ""

    def protondb(self, appid: int) -> str:
        """Rating by Linux players: platinum, gold, silver, bronze, borked or ""."""
        url = "https://www.protondb.com/api/v1/reports/summaries/%d.json" % appid
        try:
            data = self._cached("protondb-%d" % appid, url, DETAIL_TTL)
            tier = str((data or {}).get("tier") or "")
            return tier if tier in ("platinum", "gold", "silver", "bronze", "borked") else ""
        except (StoreError, AttributeError):
            return ""


def required_gb(text: str) -> float:
    """Disk space from the minimum requirements ("Storage: 70 GB available" in the German text), otherwise 0."""
    plain = strip_html(text)
    m = re.search(r"(?:Speicherplatz|Storage|Festplatte)[^0-9]{0,40}(\d+(?:[.,]\d+)?)\s*(GB|MB|TB)", plain, re.I)
    if not m:
        return 0.0
    value = float(m.group(1).replace(",", "."))
    unit = m.group(2).upper()
    return value / 1024.0 if unit == "MB" else value * 1024.0 if unit == "TB" else value


def parse_results(html_text: str) -> list[dict]:
    """Cards from the HTML of the shop search (data-ds-appid, title, discount, prices). Bundles and
    packages (several ids) and devices are dropped."""
    out, seen = [], set()
    for m in re.finditer(r'<a href="https://store\.steampowered\.com/app/(\d+)/[^"]*"[^>]*data-ds-appid="(\d+)"(.*?)</a>',
                         html_text, re.S):
        appid = int(m.group(1))
        body = m.group(3)
        title_m = re.search(r'<span class="title">(.*?)</span>', body, re.S)
        title = html.unescape(title_m.group(1)).strip() if title_m else ""
        if not title or appid in seen or HARDWARE.search(title):
            continue
        seen.add(appid)
        disc = re.search(r'data-discount="(\d+)"', body)
        final = re.search(r'class="discount_final_price[^"]*">([^<]+)<', body)
        original = re.search(r'class="discount_original_price">([^<]+)<', body)
        discount = int(disc.group(1)) if disc else 0
        price = tidy_price(html.unescape(final.group(1))) if final else ""
        if not price:
            cents = re.search(r'data-price-final="(\d+)"', body)
            price = "Free" if cents and cents.group(1) == "0" else ""
        if price.lower().startswith(("free", "kostenlos")):
            price = "Free"
        card = SteamStore.card(appid, title)
        card.update(price=price, discount=discount,
                    original=tidy_price(html.unescape(original.group(1))) if original and discount else "")
        out.append(card)
    return out


def genres() -> list[dict]:
    return [{"id": key, "label": label} for key, label, _tag in GENRES]
