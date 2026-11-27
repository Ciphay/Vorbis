"""Deals on the Steam wishlist (E122): check the prices once a day, report each game and discount once.

The Store reads the wishlist via the sign-in in the browser (steam_account.userdata, rgWishlist). The prices
come bundled and without sign-in from appdetails?appids=a,b,…&filters=price_overview&cc=<country> (several
numbers work there only with exactly this filter), the names of the new deals from GetItems (one request for all).

What is remembered goes in <state>/wishlist-deals.json: when the last check was and which discount per game has
already been reported. The same game with the same discount does not come again; a different discount does. When the
deal ends (Steam reports the regular price), the game is forgotten so that the next deal comes again; if
a game is missing from only one response, it stays remembered. Everything here blocks (network, disk): worker thread.
"""
from __future__ import annotations

import json
import os
import threading
import time
import urllib.error
import urllib.parse
from typing import Any, Callable

from .. import jsontext, log
from .steam import SHOP

_log = log.get("store.wishlist")
ITEMS_URL = "https://api.steampowered.com/IStoreBrowseService/GetItems/v1"
STATE_NAME = "wishlist-deals.json"
CHECK_EVERY_S = 24 * 3600.0
DUE_SLACK_S = 600.0             # this much earlier the check already counts as due (timer cadence)
RETRY_AFTER_S = 3 * 3600.0      # after an error, only then again by itself
CHUNK = 50                      # numbers per price query
MAX_APPS = 500                  # very long wishlists: the first 500 (ten queries)
GAP_S = 1.5                     # between two price queries (appdetails throttles)
SINGLE = 3                      # this many deals individually; more at once (Steam sale) as one collective notification
LANGS = {"de": "german", "en": "english"}


def price_text(formatted: Any) -> str:
    """19,99€ -> 19,99 € (the Store spelling)."""
    text = str(formatted or "").strip()
    return text.replace("€", " €").replace("  ", " ").strip() if "€" in text and " €" not in text else text


def parse_prices(raw: Any) -> dict[int, dict]:
    """Response of appdetails (price_overview) -> {appid: {"discount", "price"}}; only games with a price."""
    out: dict[int, dict] = {}
    if not isinstance(raw, dict):
        return out
    for key, node in raw.items():
        if not str(key).isdigit() or not isinstance(node, dict) or not node.get("success"):
            continue
        data = node.get("data")
        po = data.get("price_overview") if isinstance(data, dict) else None
        if not isinstance(po, dict):
            # Without a price (free, not yet released): no deal. Steam then returns [] instead of {}
            out[int(key)] = {"discount": 0, "price": ""}
            continue
        try:
            discount = int(po.get("discount_percent") or 0)
        except (TypeError, ValueError):
            discount = 0
        out[int(key)] = {"discount": max(0, min(100, discount)), "price": price_text(po.get("final_formatted"))}
    return out


def messages(deals: list[dict]) -> list[tuple[str, str]]:
    """(title, text) per notification: up to SINGLE individually, above that the first SINGLE - 1 individually and the rest
    together (during the Steam sale dozens of games are often on offer at once)."""
    def one(d: dict) -> tuple[str, str]:
        # The title of the pop-up is short ("from your wishlist …" cut off the discount, finding 2026-10-27)
        if d.get("price"):
            body = "Your wishlist: −%d %% (%s)" % (d["discount"], d["price"])
        else:
            body = "Your wishlist: −%d %%" % d["discount"]
        return ("“%s” is on sale" % d["title"], body)
    if len(deals) <= SINGLE:
        return [one(d) for d in deals]
    head, rest = deals[:SINGLE - 1], deals[SINGLE - 1:]
    names = ", ".join("%s (−%d %%)" % (d["title"], d["discount"]) for d in rest)
    return [one(d) for d in head] + [("%d more games from your wishlist are on sale" % len(rest), names)]


class WishlistDeals:
    def __init__(self, state_dir: str, get: Callable[[str], bytes], clock: Callable[[], float] = time.time,
                 sleep: Callable[[float], None] = time.sleep, shop: str = SHOP, items_url: str = ITEMS_URL):
        self.state_dir = state_dir
        self._get = get
        self._clock = clock
        self._sleep = sleep
        self.shop = shop.rstrip("/")
        self.items_url = items_url
        self.lock = threading.Lock()
        self.checking = False

    @property
    def state_file(self) -> str:
        return os.path.join(self.state_dir, STATE_NAME)

    def _load(self) -> dict:
        try:
            with open(self.state_file, encoding="utf-8") as f:
                data = json.load(f)
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as e:
            _log.warning("%s unreadable, starting over: %s", self.state_file, e)
            return {}
        return data if isinstance(data, dict) else {}

    def _save(self, data: dict) -> None:
        try:
            from .. import system
            system.write_atomic(self.state_file, jsontext.dumps(data, indent=1, sort_keys=True) + "\n")
        except OSError as e:
            _log.warning("%s not writable: %s", self.state_file, e)

    def due(self, now: float | None = None) -> bool:
        st = self._load()
        now = self._clock() if now is None else now
        last, err = st.get("checked_at"), st.get("error_at")
        if isinstance(err, (int, float)) and not isinstance(err, bool) and 0 <= now - err < RETRY_AFTER_S:
            return False
        if not isinstance(last, (int, float)) or isinstance(last, bool):
            return True
        passed = now - last
        # If the clock went far back (before the last check), it counts as due
        return passed < -DUE_SLACK_S or passed >= CHECK_EVERY_S - DUE_SLACK_S

    def _json(self, url: str) -> Any:
        return json.loads(self._get(url).decode("utf-8"))

    def prices(self, appids: list[int], cc: str) -> dict[int, dict]:
        out: dict[int, dict] = {}
        for n in range(0, len(appids), CHUNK):
            if n:
                self._sleep(GAP_S)
            ids = ",".join(str(a) for a in appids[n:n + CHUNK])
            out.update(parse_prices(self._json("%s/api/appdetails?appids=%s&filters=price_overview&cc=%s"
                                               % (self.shop, ids, urllib.parse.quote(cc)))))
        return out

    def names(self, appids: list[int], cc: str, lang: str) -> dict[int, str]:
        """Names from GetItems; if one is missing, the number stays (the deal is reported anyway)."""
        if not appids:
            return {}
        req = {"ids": [{"appid": a} for a in appids], "context": {"language": LANGS.get(lang, "english"),
                                                                 "country_code": cc.upper()}, "data_request": {}}
        try:
            data = self._json(self.items_url + "?input_json=" + urllib.parse.quote(json.dumps(req, separators=(",", ":"))))
        except Exception as e:  # noqa: BLE001 (names are extras)
            _log.warning("Wishlist: names not readable: %s", e)
            return {}
        items = ((data.get("response") if isinstance(data, dict) else None) or {}).get("store_items") or []
        out = {}
        for it in items:
            if isinstance(it, dict) and str(it.get("appid") or "").isdigit() and it.get("name"):
                out[int(it["appid"])] = str(it["name"])[:120]
        return out

    def check(self, wishlist: list[int], cc: str = "de", lang: str = "de", force: bool = False) -> list[dict]:
        """Worker thread: check the prices if due. Returns the newly to be reported deals
        [{"appid", "title", "discount", "price"}]; never raises (an error is remembered, return [])."""
        with self.lock:
            if self.checking:
                return []
            now = self._clock()
            if not force and not self.due(now):
                return []
            self.checking = True
        try:
            st = self._load()
            ids = list(dict.fromkeys(int(a) for a in wishlist if (isinstance(a, int) and not isinstance(a, bool) and a > 0)
                                     or (isinstance(a, str) and a.isdigit())))[:MAX_APPS]
            reported = {str(k): int(v) for k, v in (st.get("reported") or {}).items()
                        if str(k).isdigit() and isinstance(v, int) and not isinstance(v, bool)}
            try:
                prices = self.prices(ids, (cc or "de").lower())
            except Exception as e:  # noqa: BLE001 (network, throttling, broken response: again in three hours)
                _log.warning("Wishlist: prices not readable: %s", e)
                if isinstance(e, urllib.error.HTTPError):
                    e.close()
                st["error_at"] = now
                self._save(st)
                return []
            new = []
            for appid in ids:
                p = prices.get(appid)
                if p is None:
                    continue                    # no response this time: forget nothing, report nothing
                if p["discount"] <= 0:
                    reported.pop(str(appid), None)     # deal over: the next one will be reported again
                elif reported.get(str(appid)) != p["discount"]:
                    new.append({"appid": appid, "discount": p["discount"], "price": p["price"]})
            # Removed from the wishlist: remember nothing more
            keep = {str(a) for a in ids}
            reported = {k: v for k, v in reported.items() if k in keep}
            names = self.names([d["appid"] for d in new], (cc or "de").lower(), lang)
            for d in new:
                d["title"] = names.get(d["appid"]) or "Steam game %d" % d["appid"]
                reported[str(d["appid"])] = d["discount"]
            st.update(checked_at=now, reported=reported)
            st.pop("error_at", None)
            self._save(st)
            if new:
                _log.info("Wishlist: %d new deals", len(new))
            return new
        finally:
            with self.lock:
                self.checking = False
