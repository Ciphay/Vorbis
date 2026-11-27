"""Browser ad blocker (E61): rules for WebKit's content filter (content blocker format).

Requests from third-party sites (load-type third-party) to known advertising and tracking
networks are blocked; opening the same site directly remains possible. Heavy pages mainly
get lighter this way: fewer scripts, videos and animations in the background (2026-10-18: "the browser's performance
degrades a lot after use", one page process at 1.2 GB and 59 % CPU).
Deliberately short, hand-maintained list; can be switched off in the menu. Standard library only.
"""
from __future__ import annotations

import json
import re
import urllib.parse

VERSION = "1"                # change when the list changes (WebKit then recompiles it)
IDENTIFIER = "couch-adblock-" + VERSION

DOMAINS = """
doubleclick.net googlesyndication.com googleadservices.com google-analytics.com adservice.google.com
pagead2.googlesyndication.com imasdk.googleapis.com adnxs.com adsrvr.org amazon-adsystem.com
taboola.com outbrain.com criteo.com criteo.net pubmatic.com rubiconproject.com openx.net casalemedia.com
scorecardresearch.com quantserve.com quantcount.com moatads.com advertising.com adform.net bidswitch.net
33across.com sharethrough.com smartadserver.com teads.tv yieldmo.com zedo.com indexww.com contextweb.com
lijit.com sovrn.com media.net revcontent.com mgid.com adblade.com triplelift.com gumgum.com
popads.net popcash.net propellerads.com propellerclick.com exoclick.com exosrv.com juicyads.com adcash.com
adsterra.com adsterratools.com hilltopads.net clickadu.com trafficjunky.net trafficfactory.biz
onclickads.net onclkds.com popunder.net adskeeper.com adskeeper.co.uk ad-maven.com admaven.com
hotjar.com mouseflow.com crazyegg.com fullstory.com clarity.ms
yandex.ru/ads an.yandex.ru mc.yandex.ru
facebook.net/tr connect.facebook.net/signals ads.linkedin.com ads.twitter.com static.ads-twitter.com
ads.pinterest.com analytics.tiktok.com ads.tiktok.com
serving-sys.com sizmek.com flashtalking.com adroll.com perfectaudience.com
bluekai.com krxd.net demdex.net omtrdc.net everesttech.net rlcdn.com agkn.com
""".split()


def rules(domains: list[str] | None = None) -> list[dict]:
    """One rule set per domain (including subdomains); entries with "/" block only that path."""
    out = []
    for item in domains if domains is not None else DOMAINS:
        host, _, path = item.partition("/")
        pattern = r"^[a-z]+://([^/]*\.)?" + _escape(host) + r"[:/]"
        if path:
            pattern += _escape(path)
        out.append({"trigger": {"url-filter": pattern, "load-type": ["third-party"]},
                    "action": {"type": "block"}})
    return out


def is_ad(uri: str, domains: list[str] | None = None) -> bool:
    """Does the address lead to a network on the list? For windows that open pages (E89): the rules
    above only apply to requests from third-party sites, but a new window loads as a page of its own."""
    parts = urllib.parse.urlsplit(uri or "")
    host = (parts.hostname or "").lower()
    if not host:
        return False
    for item in domains if domains is not None else DOMAINS:
        domain, _, path = item.partition("/")
        if (host == domain or host.endswith("." + domain)) and parts.path.lstrip("/").startswith(path):
            return True
    return False


def _escape(text: str) -> str:
    """Only "." is a special character in the domains and paths of the list; WebKit's filter regex does not
    know every escape that re.escape produces."""
    if not re.fullmatch(r"[A-Za-z0-9.\-/_]+", text):
        raise ValueError("unexpected character in %r" % text)
    return text.replace(".", r"\.")


def rules_json() -> str:
    return json.dumps(rules())
