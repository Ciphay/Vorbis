"""Common parts of the image sources: the one HTTP access, error kinds, the shape of a source.

Rules of the HTTP access (the same for all sources, nowhere else is the network touched):
  * only https and only host names that a source has registered; http exclusively to
    127.0.0.0/8 or localhost (the test dummies run there)
  * redirects are not followed blindly: the target must again be an allowed host
  * time limit per connection and per response, size limit already while reading
  * one request at a time in the whole process, a polite gap per service
  * in test mode (COUCH_TEST_ROOT) no request to real hosts, unless COUCH_ART_NET=1
  * headers (keys!) never appear in error texts or in the log

Everything here BLOCKS and belongs in a background thread.
"""
from __future__ import annotations

import ipaddress
import json
import os
import threading
import time
from urllib.parse import urljoin, urlsplit

USER_AGENT = "couch-console-mode/0.1 (private home project; cover lookup for the own game library)"

TIMEOUT = 6.0                      # seconds for connection setup and each read pause
TOTAL_TIMEOUT = 45.0               # upper limit for a whole response (dribbling connection)
MAX_BYTES = 15 * 1024 * 1024       # per image
MAX_JSON_BYTES = 2 * 1024 * 1024
MIN_INTERVAL = 1.0                 # polite gap between two requests to the same service
MAX_REDIRECTS = 3

JSON_TYPES = ("application/json", "text/json", "text/javascript")
IMAGE_TYPES = ("image/jpeg", "image/jpg", "image/png")

# One request at a time, even if several fetchers exist
_NET_LOCK = threading.Lock()


class FetchError(Exception):
    """Fetch failed. transient = try again later (network, time limit, server error)."""

    def __init__(self, reason: str, transient: bool = False, detail: str = ""):
        super().__init__(reason + (": " + detail if detail else ""))
        self.reason = reason
        self.transient = transient
        self.detail = detail


def is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def host_of(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""


def real_net_allowed() -> bool:
    """In test mode real services stay untouched (test runs with invented titles should
    not query any shop). COUCH_ART_NET=1 lifts that for deliberate runs."""
    return not os.environ.get("COUCH_TEST_ROOT") or os.environ.get("COUCH_ART_NET") == "1"


class Http:
    """The only way to the network. One object per fetcher; the lock applies process-wide."""

    def __init__(self, session=None, *, timeout: float = TIMEOUT, total_timeout: float = TOTAL_TIMEOUT,
                 min_interval: float = MIN_INTERVAL, image_interval: float | None = None,
                 user_agent: str | None = USER_AGENT, sleep=time.sleep, monotonic=time.monotonic):
        self._session = session
        self.timeout = timeout
        self.total_timeout = total_timeout
        self.min_interval = min_interval
        self.image_interval = min_interval if image_interval is None else image_interval
        self.user_agent = user_agent
        self._sleep = sleep
        self._monotonic = monotonic
        self._hosts = set()                 # exact names
        self._suffixes = set()              # ".steamstatic.com"
        self._last_end = {}                 # service -> point in time
        self.cancelled = threading.Event()  # Home is ending: running fetches abort
        self.requests_made = 0              # counter for tests and reports

    # -------------------------------------------------------------- Allow-list

    def allow(self, hosts) -> None:
        for host in hosts or ():
            host = (host or "").strip().lower()
            if host.startswith("."):
                self._suffixes.add(host)
            elif host:
                self._hosts.add(host)

    def allowed(self, url: str) -> bool:
        try:
            parts = urlsplit(url)
            host = (parts.hostname or "").lower()
        except ValueError:
            return False
        if not host or parts.username or parts.password:
            return False
        if parts.scheme != "https" and not (parts.scheme == "http" and is_loopback(host)):
            return False
        return host in self._hosts or any(host.endswith(s) for s in self._suffixes)

    # -------------------------------------------------------------- Request

    def _get_session(self):
        if self._session is None:
            import requests                     # only here: the import otherwise costs time at startup
            self._session = requests.Session()
        return self._session

    def get(self, url: str, params=None, *, accept: tuple, max_bytes: int, headers=None,
            service: str = "", image: bool = False) -> tuple:
        """One request (including allowed redirects). Returns (bytes, content_type).
        Blocks; raises FetchError. headers go only to the first host."""
        import requests
        if not self.allowed(url):
            raise FetchError("forbidden-url", detail=host_of(url) or "without host name")
        if not is_loopback(host_of(url)) and not real_net_allowed():
            raise FetchError("test-mode", transient=True, detail="no real network in test mode")
        gap = self.image_interval if image else self.min_interval
        service = service or host_of(url)
        # Do not wait indefinitely behind another request ("Choose match" has a deadline).
        # Own reason "busy" (E99): that is not a fault of this service, but another request
        if not _NET_LOCK.acquire(timeout=max(0.1, self.total_timeout)):
            raise FetchError("busy", transient=True, detail="another request is stuck")
        try:
            hops = 0
            started = None
            while True:
                if self.cancelled.is_set():
                    raise FetchError("cancelled", transient=True)
                last = self._last_end.get(service)
                if last is not None:
                    wait = gap - (self._monotonic() - last)
                    if wait > 0:
                        self._sleep(wait)
                # The total deadline applies to the request including redirects, not anew per hop (E99)
                if started is None:
                    started = self._monotonic()
                elif self._monotonic() - started > self.total_timeout:
                    raise FetchError("timeout", transient=True, detail="Redirects too slow")
                self.requests_made += 1
                resp = None
                try:
                    # "*/*" only as a suffix, so that no service answers with 406; the
                    # Content-Type of the response below is still checked strictly
                    send = {"Accept": ", ".join(accept) + ", */*;q=0.1"}
                    if self.user_agent:
                        send["User-Agent"] = self.user_agent
                    if headers and hops == 0:
                        send.update(headers)
                    resp = self._get_session().get(
                        url, params=params if hops == 0 else None, timeout=(self.timeout, self.timeout),
                        stream=True, headers=send, allow_redirects=False)
                    code = resp.status_code
                    if code in (301, 302, 303, 307, 308):
                        target = urljoin(url, resp.headers.get("Location", "") or "")
                        hops += 1
                        if hops > MAX_REDIRECTS:
                            raise FetchError("redirect-loop")
                        if not self.allowed(target):
                            # foreign host: never follow (not even "just for the image")
                            raise FetchError("redirect-foreign", detail=host_of(target) or "without target")
                        url = target
                        continue
                    if code != 200:
                        raise FetchError("http-%d" % code, transient=(code == 429 or code >= 500),
                                         detail=str(resp.headers.get("Retry-After", ""))[:12] if code == 429 else "")
                    ctype = resp.headers.get("Content-Type", "").split(";")[0].strip().lower()
                    if not any(ctype == a or (a.endswith("/") and ctype.startswith(a)) for a in accept):
                        raise FetchError("content-type", detail=ctype or "fehlt")
                    try:
                        declared = int(resp.headers.get("Content-Length", "0") or 0)
                    except ValueError:
                        declared = 0
                    if declared > max_bytes:
                        raise FetchError("too-large", detail="%d bytes declared" % declared)
                    chunks, total = [], 0
                    for chunk in _pieces(resp):
                        if self.cancelled.is_set():
                            raise FetchError("cancelled", transient=True)     # ArtWorker.stop/cancel
                        total += len(chunk)
                        if total > max_bytes:
                            raise FetchError("too-large", detail="more than %d bytes" % max_bytes)
                        if self._monotonic() - started > self.total_timeout:
                            raise FetchError("timeout", transient=True, detail="Response is trickling in")
                        chunks.append(chunk)
                    return b"".join(chunks), ctype
                except requests.Timeout as exc:
                    raise FetchError("timeout", transient=True, detail=type(exc).__name__) from None
                except requests.ConnectionError as exc:
                    raise FetchError("connection", transient=True, detail=type(exc).__name__) from None
                except requests.RequestException as exc:
                    raise FetchError("request", transient=True, detail=type(exc).__name__) from None
                finally:
                    if resp is not None:
                        resp.close()
                    self._last_end[service] = self._monotonic()
        finally:
            _NET_LOCK.release()

    def get_json(self, url: str, params=None, *, headers=None, service: str = ""):
        """JSON response (dict or list). Blocks; raises FetchError."""
        body, _ctype = self.get(url, params, accept=JSON_TYPES, max_bytes=MAX_JSON_BYTES,
                                headers=headers, service=service)
        try:
            return json.loads(body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise FetchError("bad-json") from None


def _pieces(resp):
    """The content of a response in pieces, as it arrives. iter_content(65536) only returns a
    full block: with a dribbling response (40 bytes/s) Http.get checked its deadline only
    after 27 minutes (E99). read1 reads exactly once from the network and returns what is there; the
    read time limit applies to every pause. Without read1 (older urllib3, dummies) small blocks."""
    raw = getattr(resp, "raw", None)
    read1 = getattr(raw, "read1", None)
    if not callable(read1):
        yield from resp.iter_content(1024)
        return
    while True:
        try:
            chunk = read1(65536, decode_content=True)
        except Exception as exc:
            # urllib3 raises its own errors here (requests only translates them in iter_content)
            raise _read_error(exc) from None
        if not chunk:
            return
        yield chunk


def _read_error(exc: Exception) -> FetchError:
    """Error while reading the content as FetchError: timeout, otherwise connection (both retry later)."""
    try:
        from urllib3.exceptions import DecodeError, ReadTimeoutError
    except ImportError:                         # pragma: no cover - urllib3 comes with requests
        DecodeError = ReadTimeoutError = ()     # type: ignore[assignment,misc]
    if isinstance(exc, (ReadTimeoutError, TimeoutError)):
        return FetchError("timeout", transient=True, detail=type(exc).__name__)
    if isinstance(exc, DecodeError):
        return FetchError("bad-encoding", detail=type(exc).__name__)
    return FetchError("connection", transient=True, detail=type(exc).__name__)


def https_url(value) -> str | None:
    """Fix up an address from a response ("//host/path" -> https)."""
    if not isinstance(value, str) or not value.strip():
        return None
    value = value.strip()
    if value.startswith("//"):
        value = "https:" + value
    return value if value.startswith(("https://", "http://")) else None


def image(url, width=None, height=None) -> dict | None:
    """An image entry as images() delivers it: {"url", "width", "height"} (size None = unknown)."""
    url = https_url(url)
    if not url:
        return None
    try:
        width, height = (int(width) or None), (int(height) or None)
    except (TypeError, ValueError):
        width = height = None
    return {"url": url, "width": width, "height": height}


class Source:
    """Shape of every source. All methods with network block and raise FetchError.

    search(title, hints)  -> candidates [{"source", "ref", "name", "game", "thumb_url", …}]
                             game: True = game, False = accessory, None = only details() knows
    details(candidates)   -> the same candidates, extended by kind and image data (one request)
    images(candidate)     -> {"cover"|"hero"|"logo"|"tile": [{"url", "width", "height"}, …]},
                             per image kind the best version first; if the candidate lacks
                             the data (only "ref" known), the source fetches it itself
    """
    name = ""
    label = ""
    systems: tuple = ()                 # for which library sources: () = PC games
    kinds: tuple = ("cover", "hero", "logo")
    hosts: tuple = ()

    def __init__(self, http: Http):
        self.http = http
        http.allow(self.hosts)

    def available(self) -> bool:
        return True

    def search(self, title: str, hints: dict | None = None) -> list:
        raise NotImplementedError

    def details(self, candidates: list) -> list:
        return candidates

    def images(self, candidate: dict, kinds=None) -> dict:
        raise NotImplementedError

    def thumb(self, candidate: dict) -> str | None:
        """Address of a small preview image for "Choose match" (or None)."""
        return candidate.get("thumb_url")

    def _candidate(self, ref, name: str, game=True, thumb=None, **more) -> dict:
        out = {"source": self.name, "ref": str(ref), "name": str(name or ""), "game": game,
               "thumb_url": https_url(thumb)}
        out.update(more)
        return out
