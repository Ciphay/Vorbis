"""Trailer as a data stream for the page (E132).

The core fetches the pieces of a Steam trailer (HLS version, fMP4) one after another from the video CDN and passes them on as
ONE continuous MP4 file to WebKit, through a small HTTP service on 127.0.0.1 only. In memory there is
at most one piece per track (about 1 MB) plus the connection buffers; nothing goes to disk.

Why this way (measured 2026-10-27, WebKitGTK 2.54.1, GStreamer 1.28.8, docs/ARCHITECTURE.md E132):
  * Blob (E123): GStreamer reads a blob through queue2 in pull mode. A full trailer (23 MB) brought the
    web process to a standstill within seconds (no heartbeat) or crashed it in gst_queue2_create_read (memcpy), as did
    a blob that played for the second time. Those were the hangs on the TV.
  * The custom scheme couch:// does not work for <video>: GStreamer has no URI handler for it ("No
    URI handler implemented for "couch""), even with WEBKIT_GST_ALLOWED_URI_PROTOCOLS. Hence HTTP on 127.0.0.1,
    one random key per trailer in the address.
  * Without length and without Range, WebKit plays the stream only forwards (push mode, "Live stream detected", no
    buffer on disk) with the hardware decoder (vah264dec); a full trailer (77 s) played through in 4K.
  * Steam's pieces (styp, sidx, moof, mdat) concatenated give a file whose duration GStreamer takes from the
    first piece: it ended after 3 s ("the trailers are only very short"). Hence styp/sidx are dropped, and the
    initial piece carries the total duration (mehd).

Steam delivers picture and sound separately. Kinds per key:
    video.mp4   picture only (silent background)
    audio.m4a   sound only (game music without picture)
    av.mp4      picture and sound in one file (two tracks, pieces interleaved by time): sound matches picture without alignment
Games whose folder belongs to the console (marker, installer/trash.open_own_dir) get the trailer at the same time as a
file in <game folder>/.vorbis-trailer/ (size limit; goes to the trash with the folder on uninstall);
after that the file plays. Everything else is only streamed (2026-10-27).

Time limits: FETCH_TIMEOUT_S per fetch, STREAM_LIMIT_S per stream above the length of the trailer; at most STREAMS
streams at once. The page for its part discards a trailer that does not start or hangs (components/trailer.js).
"""
from __future__ import annotations

import errno
import os
import re
import secrets
import stat
import struct
import threading
import time
import urllib.error
import urllib.request
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable, Iterator

from . import log

_log = log.get("trailerfeed")

USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) VorbisOS"
CHUNK = 256 * 1024
SEGMENT_MAX = 8 * 1024 * 1024           # largest piece that is fetched
STREAM_MAX = 160 * 1024 * 1024          # at most this much goes through one stream
FILE_MAX = {"video": 56 * 1024 * 1024, "audio": 8 * 1024 * 1024}    # file in the own game folder per track
FETCH_TIMEOUT_S = 15.0
STREAM_LIMIT_S = 120.0                  # stream ends at the latest length + this much
STREAMS = 4                             # streams at once (background, store, old ones that are just ending)
PLAY_SLACK_S = 30.0                     # hang protection: for this long after the estimated end a trailer still counts as running
TOKENS = 64
FOLDER = ".vorbis-trailer"
FILES = {"video": "video.mp4", "audio": "audio.m4a", "av": "av.mp4"}
CTYPES = {"video": "video/mp4", "audio": "audio/mp4", "av": "video/mp4"}
KEY_RE = re.compile(r"^[0-9]{1,10}-[0-9a-f]{12}-[0-9]{2,4}$")
OWN_FILE_RE = re.compile(r"^[0-9]{1,10}-[0-9a-f]{12}-[0-9]{2,4}-(video\.mp4|audio\.m4a)(\.part)?$")
PATH_RE = re.compile(r"^/t/([A-Za-z0-9_-]{16,64})/(video\.mp4|audio\.m4a|av\.mp4)$")


class FeedError(Exception):
    pass


# ====================================================================== fMP4
def boxes(data: bytes, start: int = 0, end: int | None = None) -> list[tuple[bytes, bytes]]:
    """Boxes of one level: [(type, whole box)]. Raises FeedError on broken sizes."""
    end = len(data) if end is None else end
    out, off = [], start
    while off < end:
        if end - off < 8:
            raise FeedError("cut-off box")
        size, typ = struct.unpack(">I4s", data[off:off + 8])
        if size == 1:
            if end - off < 16:
                raise FeedError("cut-off box")
            size = struct.unpack(">Q", data[off + 8:off + 16])[0]
        elif size == 0:
            size = end - off
        if size < 8 or off + size > end:
            raise FeedError("Box %r with wrong size" % typ)
        out.append((typ, data[off:off + size]))
        off += size
    return out


def _box(typ: bytes, payload: bytes) -> bytes:
    return struct.pack(">I4s", 8 + len(payload), typ) + payload


def _children(box: bytes) -> list[tuple[bytes, bytes]]:
    return boxes(box, 8)


def _find(box_list: list[tuple[bytes, bytes]], typ: bytes) -> bytes | None:
    return next((b for t, b in box_list if t == typ), None)


def strip_segment(data: bytes) -> bytes:
    """A piece without styp/sidx/prft (only moof and mdat, in order). Raises FeedError without moof+mdat."""
    kept = [(t, b) for t, b in boxes(data) if t in (b"moof", b"mdat")]
    if not any(t == b"moof" for t, _b in kept) or not any(t == b"mdat" for t, _b in kept):
        raise FeedError("Segment without moof/mdat")
    return b"".join(b for _t, b in kept)


def _mvhd_timescale(mvhd: bytes) -> int:
    v = mvhd[8]
    return struct.unpack(">I", mvhd[20:24] if v == 0 else mvhd[28:32])[0]


def _mvhd_with(mvhd: bytes, duration: int, next_track: int | None = None) -> bytes:
    v = mvhd[8]
    if v == 0:
        out = mvhd[:24] + struct.pack(">I", min(duration, 0xFFFFFFFF)) + mvhd[28:]
    else:
        out = mvhd[:32] + struct.pack(">Q", duration) + mvhd[40:]
    if next_track is not None:
        out = out[:-4] + struct.pack(">I", next_track)
    return out


def _mehd(duration: int) -> bytes:
    if duration > 0xFFFFFFFF:
        return _box(b"mehd", struct.pack(">IQ", 1 << 24, duration))
    return _box(b"mehd", struct.pack(">II", 0, duration))


def _split_init(init: bytes) -> tuple[bytes, list[tuple[bytes, bytes]]]:
    """(ftyp, children of moov). Raises FeedError."""
    top = boxes(init)
    ftyp, moov = _find(top, b"ftyp"), _find(top, b"moov")
    if moov is None:
        raise FeedError("Initial segment without moov")
    kids = _children(moov)
    if _find(kids, b"mvhd") is None or _find(kids, b"trak") is None:
        raise FeedError("Initial segment without mvhd/trak")
    return ftyp or b"", kids


def with_duration(init: bytes, seconds: float) -> bytes:
    """Initial piece with the total duration (mehd in mvex, mvhd): without it GStreamer takes the duration of the first piece."""
    ftyp, kids = _split_init(init)
    mvhd = _find(kids, b"mvhd")
    duration = max(1, int(round(float(seconds) * _mvhd_timescale(mvhd))))
    out = []
    for typ, box in kids:
        if typ == b"mvhd":
            box = _mvhd_with(box, duration)
        elif typ == b"mvex":
            box = _box(b"mvex", _mehd(duration) + b"".join(b for t, b in _children(box) if t != b"mehd"))
        out.append(box)
    return ftyp + _box(b"moov", b"".join(out))


def _set_u32(box: bytes, offset: int, value: int) -> bytes:
    return box[:offset] + struct.pack(">I", value) + box[offset + 4:]


def _retrack_trak(trak: bytes, track_id: int) -> bytes:
    out = []
    for typ, box in _children(trak):
        if typ == b"tkhd":
            box = _set_u32(box, 20 if box[8] == 0 else 28, track_id)
        out.append(box)
    return _box(b"trak", b"".join(out))


def track_timescale(init: bytes) -> int:
    """Time scale (mdhd) of the first track of an initial piece."""
    _ftyp, kids = _split_init(init)
    trak = _find(kids, b"trak")
    mdia = _find(_children(trak), b"mdia")
    mdhd = _find(_children(mdia), b"mdhd") if mdia else None
    if mdhd is None:
        raise FeedError("Track without mdhd")
    return struct.unpack(">I", mdhd[20:24] if mdhd[8] == 0 else mdhd[28:32])[0] or 1


def mux_init(video: bytes, audio: bytes, seconds: float) -> bytes:
    """An initial piece with both tracks: picture as track 1, sound as track 2, total duration in mehd."""
    ftyp, vkids = _split_init(video)
    _aftyp, akids = _split_init(audio)
    vmvhd, amvhd = _find(vkids, b"mvhd"), _find(akids, b"mvhd")
    scale = _mvhd_timescale(vmvhd)
    if _mvhd_timescale(amvhd) != scale:
        raise FeedError("Picture and sound with different timescales")
    duration = max(1, int(round(float(seconds) * scale)))
    vtrex = _find(_children(_find(vkids, b"mvex") or _box(b"mvex", b"")), b"trex")
    atrex = _find(_children(_find(akids, b"mvex") or _box(b"mvex", b"")), b"trex")
    if vtrex is None or atrex is None:
        raise FeedError("Initial segment without trex")
    mvex = _box(b"mvex", _mehd(duration) + _set_u32(vtrex, 12, 1) + _set_u32(atrex, 12, 2))
    moov = _box(b"moov", _mvhd_with(vmvhd, duration, next_track=3) + _retrack_trak(_find(vkids, b"trak"), 1)
                + _retrack_trak(_find(akids, b"trak"), 2) + mvex)
    return ftyp + moov


def retrack(segment: bytes, track_id: int, seq: int) -> tuple[bytes, int]:
    """Piece (moof+mdat …) with a new track number (tfhd) and running sequence number (mfhd). -> (piece, next number).
    The trun data pointers count from moof (default-base-is-moof), reordering the pieces does not change them."""
    out = []
    for typ, box in boxes(segment):
        if typ == b"moof":
            kids = []
            for t2, b2 in _children(box):
                if t2 == b"mfhd":
                    b2 = _set_u32(b2, 12, seq)
                    seq += 1
                elif t2 == b"traf":
                    b2 = _box(b"traf", b"".join(_set_u32(b3, 12, track_id) if t3 == b"tfhd" else b3
                                                for t3, b3 in _children(b2)))
                kids.append(b2)
            box = _box(b"moof", b"".join(kids))
        out.append(box)
    return b"".join(out), seq


def segment_time(segment: bytes, timescale: int) -> float:
    """Start of a piece in seconds (tfdt of the first traf)."""
    for typ, box in boxes(segment):
        if typ != b"moof":
            continue
        for t2, b2 in _children(box):
            if t2 != b"traf":
                continue
            tfdt = _find(_children(b2), b"tfdt")
            if tfdt is not None:
                base = struct.unpack(">I", tfdt[12:16])[0] if tfdt[8] == 0 else struct.unpack(">Q", tfdt[12:20])[0]
                return base / float(timescale or 1)
    return 0.0


# ====================================================================== Fetch
def fetch(url: str, timeout: float = FETCH_TIMEOUT_S, limit: int = SEGMENT_MAX) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:      # noqa: S310 (addresses checked, see Feed)
        data = resp.read(limit + 1)
    if len(data) > limit:
        raise FeedError("Segment too large")
    return data


# ====================================================================== own game folder
class OwnDir:
    """<game folder>/.vorbis-trailer of an own game, via descriptors (never across a path).
    open_dir() returns the descriptor of the checked game folder (installer/trash.open_own_dir)."""

    def __init__(self, open_dir: Callable[[], int], label: str = ""):
        self.open_dir = open_dir
        self.label = label

    def open(self) -> int:
        from .installer import trash
        game_fd = self.open_dir()
        try:
            return trash.open_own_subdir(game_fd, FOLDER)
        finally:
            os.close(game_fd)


_writing: set = set()                    # (device, inode of the folder, name): a partial file has exactly one writer
_writing_lock = threading.Lock()


def _is_file(dir_fd: int, name: str) -> os.stat_result | None:
    try:
        st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None
    return st if stat.S_ISREG(st.st_mode) else None


def _unlink_own(dir_fd: int, name: str) -> None:
    """Remove an own file individually (name per OWN_FILE_RE, regular file); everything else stays."""
    if OWN_FILE_RE.match(name) and _is_file(dir_fd, name) is not None:
        try:
            os.unlink(name, dir_fd=dir_fd)
        except FileNotFoundError:
            pass


class Tee:
    """Writes the processed bytes of a track to <key>-<track>.part and renames the finished file."""

    def __init__(self, dir_fd: int, name: str, limit: int):
        self.dir_fd, self.name, self.limit = dir_fd, name, limit
        self.part = name + ".part"
        st = os.fstat(dir_fd)
        self.slot = (st.st_dev, st.st_ino, name)
        with _writing_lock:
            if self.slot in _writing:
                raise FeedError("already writing")
            _writing.add(self.slot)
        self.fd = -1
        try:
            _unlink_own(dir_fd, self.part)               # leftover of an aborted run
            self.fd = os.open(self.part, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o644,
                              dir_fd=dir_fd)
        except BaseException:
            self._release()
            raise
        self.size = 0
        self.failed = False

    def _release(self) -> None:
        with _writing_lock:
            _writing.discard(self.slot)

    def write(self, data: bytes) -> None:
        if self.failed:
            return
        if self.size + len(data) > self.limit:
            self.abort("too large")
            return
        try:
            view = memoryview(data)
            while view:
                n = os.write(self.fd, view)
                view = view[n:]
            self.size += len(data)
        except OSError as e:
            self.abort(e.strerror or "Write error")

    def abort(self, why: str = "") -> None:
        if self.failed:
            return
        self.failed = True
        if why:
            _log.info("Trailer file %s not stored: %s", self.name, why)
        if self.fd >= 0:
            os.close(self.fd)
            self.fd = -1
        _unlink_own(self.dir_fd, self.part)
        self._release()

    def commit(self) -> bool:
        if self.failed:
            return False
        try:
            os.fsync(self.fd)
            os.close(self.fd)
            self.fd = -1
            from .installer import trash
            trash.rename_noreplace(self.part, self.name, src_dir_fd=self.dir_fd, dst_dir_fd=self.dir_fd)
        except Exception as e:  # noqa: BLE001 (OSError, Refuse from trash)
            self.abort(str(e))
            return False
        self.failed = True                               # done: write nothing more
        self._release()
        return True


# ====================================================================== Sources of a track
class Track:
    """A track: initial piece and pieces from the CDN or from the stored file; also writes when needed."""

    def __init__(self, feed: "Feed", kind: str, spec: dict, own_fd: int | None, key: str, cancel: threading.Event,
                 estimate: float = 0.0):
        self.feed, self.kind, self.spec, self.key, self.cancel = feed, kind, spec, key, cancel
        self.own_fd = own_fd
        self.file = None
        self.tee: Tee | None = None
        self.next = 0                                    # next piece from the CDN
        name = "%s-%s" % (key, FILES[kind])
        self.name = name
        if own_fd is not None:
            st = _is_file(own_fd, name)
            if st is not None and 0 < st.st_size <= FILE_MAX[kind]:
                fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=own_fd)
                self.file = os.fdopen(fd, "rb")
            elif estimate <= FILE_MAX[kind]:
                try:
                    self.tee = Tee(own_fd, name, FILE_MAX[kind])
                except (FeedError, OSError) as e:
                    _log.info("Trailer %s is only streamed (%s)", name, e)

    @property
    def saved(self) -> bool:
        return self.file is not None

    def _get(self, url: str) -> bytes:
        if self.cancel.is_set():
            raise FeedError("abgebrochen")
        return self.feed.get(url)

    def init(self) -> bytes:
        if self.file is not None:
            top = []
            while len(top) < 2:
                head = self.file.read(8)
                if len(head) < 8:
                    raise FeedError("stored file truncated")
                size = struct.unpack(">I", head[:4])[0]
                if size < 8 or size > SEGMENT_MAX:
                    raise FeedError("stored file broken")
                top.append(head + self.file.read(size - 8))
            return b"".join(top)
        data = with_duration(self._get(self.spec["init"]), self.spec["seconds"])
        if self.tee:
            self.tee.write(data)
        return data

    def segments(self) -> Iterator[bytes]:
        """The pieces in order (each moof+mdat, or a whole piece from the CDN)."""
        if self.file is not None:
            while True:
                head = self.file.read(8)
                if not head:
                    return
                if len(head) < 8:
                    raise FeedError("stored file truncated")
                size = struct.unpack(">I", head[:4])[0]
                if size < 8 or size > SEGMENT_MAX:
                    raise FeedError("stored file broken")
                box = head + self.file.read(size - 8)
                if box[4:8] == b"moof":
                    head = self.file.read(8)
                    msize = struct.unpack(">I", head[:4])[0] if len(head) == 8 else 0
                    if msize < 8 or msize > SEGMENT_MAX or head[4:8] != b"mdat":
                        raise FeedError("stored file broken")
                    box += head + self.file.read(msize - 8)
                yield box
        parts = self.spec["parts"]
        while self.next < len(parts):
            url = parts[self.next][0]
            data = strip_segment(self._get(url))
            self.next += 1
            if self.tee:
                self.tee.write(data)
            yield data
        if self.tee:
            if self.tee.commit():
                self.feed.saved(self.key, self.kind)
            self.tee = None

    def finish(self) -> None:
        """The page is no longer listening: only fetch the rest into the file (own games), nothing else."""
        if self.tee is None or self.tee.failed:
            self.close()
            return
        try:
            for _ in self.segments():
                if self.feed.closed.is_set():
                    raise FeedError("Home is closing")
                if self.tee is None or self.tee.failed:
                    break                       # file discarded (disk full, too large): do not load the rest
        except Exception as e:  # noqa: BLE001
            if self.tee:
                self.tee.abort(str(e))
        self.close()

    def close(self) -> None:
        if self.tee is not None:
            self.tee.abort()
            self.tee = None
        if self.file is not None:
            self.file.close()
            self.file = None


# ====================================================================== Service
class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False
    feed: "Feed"

    def handle_error(self, request, client_address):  # noqa: D401 (no traces on stderr)
        _log.debug("Trailer connection ended with an error")


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "couch"
    sys_version = ""
    timeout = 30                    # reading the request; while sending, the stream's deadline applies (do_GET)

    def log_message(self, fmt, *args):
        pass

    def _fail(self, code: int) -> None:
        self.send_response(code)
        self.send_header("Content-Length", "0")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True

    def do_HEAD(self):
        self._fail(405)

    def do_POST(self):
        self._fail(405)

    def do_GET(self):
        feed = self.server.feed
        # Only our own address (no foreign hostname via DNS to 127.0.0.1), only known keys
        if self.headers.get("Host", "") != feed.host:
            return self._fail(403)
        m = PATH_RE.match(self.path)
        if not m:
            return self._fail(404)
        token, file_name = m.group(1), m.group(2)
        kind = next(k for k, v in FILES.items() if v == file_name)
        spec = feed.lookup(token)
        if spec is None or (kind != "video" and spec.get("audio") is None):
            return self._fail(404)
        rng = self.headers.get("Range", "")
        if rng and not re.fullmatch(r"bytes=0-\d*", rng.strip()):
            return self._fail(416)                      # a stream cannot seek forward
        stream = feed.open_stream(token, spec, kind)
        if stream is None:
            return self._fail(503)
        try:
            self.send_response(200)
            self.send_header("Content-Type", CTYPES[kind])
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            # If the page stops reading, wfile.write without a time limit held the stream's slot (at most 4) forever;
            # Stream._limit only checks the deadline between two pieces
            deadline = stream.started + float(spec.get("seconds") or 0) + STREAM_LIMIT_S
            for chunk in stream.chunks():
                view = memoryview(chunk)
                for off in range(0, len(view), CHUNK):
                    self.connection.settimeout(max(1.0, deadline - time.monotonic()))
                    self.wfile.write(view[off:off + CHUNK])
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            pass                                        # page has stopped (other game, end, error)
        except FeedError as e:
            _log.info("Trailer stream %s ends: %s", spec.get("key"), e)
        except OSError as e:
            if e.errno not in (errno.EPIPE, errno.ECONNRESET):
                _log.info("Trailer stream: %s", e)
        except Exception:
            _log.exception("Trailer stream %s", spec.get("key"))
        finally:
            stream.close()


class Stream:
    def __init__(self, feed: "Feed", token: str, spec: dict, kind: str):
        self.feed, self.token, self.spec, self.kind = feed, token, spec, kind
        self.cancel = threading.Event()
        self.tracks: list[Track] = []
        self.started = time.monotonic()
        self.sent = 0
        self.dir_fd: int | None = None

    def _own(self) -> int | None:
        own = self.spec.get("own")
        if own is None:
            return None
        try:
            return own.open()
        except Exception as e:  # noqa: BLE001 (Refuse, OSError): then just stream
            _log.info("Trailer for %s only streamed: %s", own.label or self.spec.get("key"), e)
            return None

    def _limit(self, data: bytes) -> bytes:
        self.sent += len(data)
        if self.sent > STREAM_MAX:
            raise FeedError("Stream too large")
        if time.monotonic() - self.started > float(self.spec.get("seconds") or 0) + STREAM_LIMIT_S:
            raise FeedError("Stream time limit")
        if self.feed.closed.is_set():
            raise FeedError("Home is closing")
        return data

    def chunks(self) -> Iterator[bytes]:
        self.dir_fd = self._own()
        key = self.spec["key"]
        if self.kind in ("video", "av"):
            self.tracks.append(Track(self.feed, "video", self.spec["video"], self.dir_fd, key, self.cancel,
                                     float(self.spec.get("estimate") or 0)))
        if self.kind in ("audio", "av"):
            self.tracks.append(Track(self.feed, "audio", self.spec["audio"], self.dir_fd, key, self.cancel))
        if self.kind != "av":
            track = self.tracks[0]
            yield self._limit(track.init())
            for seg in track.segments():
                yield self._limit(seg)
            return
        video, audio = self.tracks
        vinit, ainit = video.init(), audio.init()
        yield self._limit(mux_init(vinit, ainit, self.spec["video"]["seconds"]))
        vscale, ascale = track_timescale(vinit), track_timescale(ainit)
        seq = 1
        vit, ait = video.segments(), audio.segments()
        vnext, anext = next(vit, None), next(ait, None)
        while vnext is not None or anext is not None:
            take_video = anext is None or (vnext is not None and segment_time(vnext, vscale) <= segment_time(anext, ascale))
            if take_video:
                out, seq = retrack(vnext, 1, seq)
                vnext = next(vit, None)
            else:
                out, seq = retrack(anext, 2, seq)
                anext = next(ait, None)
            yield self._limit(out)

    def close(self) -> None:
        self.cancel.set()
        self.feed.stream_done(self)                     # the page is no longer playing: room for the next stream
        try:
            for track in self.tracks:
                # own games: still fetch the rest into the file (without abort marker), nothing else
                track.cancel = threading.Event()
                track.finish()
        finally:
            if self.dir_fd is not None:
                os.close(self.dir_fd)
                self.dir_fd = None


class Feed:
    """The service: register(spec) -> key, url(key, kind). spec = {"key", "seconds", "estimate",
    "video": {"init", "parts", "seconds"}, "audio": {…} | None, "own": OwnDir | None}."""

    def __init__(self, get: Callable[[str], bytes] = fetch, allowed: Callable[[str], bool] | None = None):
        self._get = get
        self._allowed = allowed
        self._lock = threading.Lock()
        self._specs: "OrderedDict[str, dict]" = OrderedDict()
        self._by_key: dict[str, str] = {}
        self._streams: set = set()
        # (start, estimated end of playback, key) for the hang protection. The stream itself is usually done after seconds
        # (WebKit's network process reads ahead), playback lasts until start + length: that long it counts as active.
        self._plays: list[tuple[float, float, str]] = []
        self._server: _Server | None = None
        self._thread: threading.Thread | None = None
        self.closed = threading.Event()
        self.on_saved: Callable[[str, str], None] | None = None
        self.host = ""
        self.port = 0

    # ------------------------------------------------------------ Lifecycle
    def start(self) -> None:
        with self._lock:
            if self._server is not None or self.closed.is_set():
                return
            server = _Server(("127.0.0.1", 0), _Handler)
            server.feed = self
            self.port = server.server_address[1]
            self.host = "127.0.0.1:%d" % self.port
            self._server = server
            self._thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.5},
                                            name="couch-trailerfeed", daemon=True)
            self._thread.start()
        _log.info("Trailer service on %s", self.host)

    def stop(self) -> None:
        self.closed.set()
        with self._lock:
            server, self._server = self._server, None
        if server is not None:
            server.shutdown()
            server.server_close()

    # ------------------------------------------------------------ Keys
    def register(self, spec: dict) -> str:
        """Key for a trailer; the same key gets the same token (the page remembers answers)."""
        key = str(spec.get("key") or "")
        if not KEY_RE.match(key):
            raise FeedError("invalid key")
        for track in (spec.get("video"), spec.get("audio")):
            if track is None:
                continue
            for url in [track["init"]] + [p[0] for p in track["parts"]]:
                if self._allowed is not None and not self._allowed(url):
                    raise FeedError("Address not allowed")
        if spec.get("video") is None:
            raise FeedError("without an image")
        self.start()
        with self._lock:
            token = self._by_key.get(key)
            if token is None or token not in self._specs:
                token = secrets.token_urlsafe(24)
            self._specs[token] = dict(spec)
            self._specs.move_to_end(token)
            self._by_key[key] = token
            while len(self._specs) > TOKENS:
                old, gone = self._specs.popitem(last=False)
                if self._by_key.get(gone.get("key")) == old:
                    del self._by_key[gone["key"]]
        return token

    def lookup(self, token: str) -> dict | None:
        with self._lock:
            return self._specs.get(token)

    def url(self, token: str, kind: str) -> str:
        return "http://%s/t/%s/%s" % (self.host, token, FILES[kind])

    # ------------------------------------------------------------ Streams
    def get(self, url: str) -> bytes:
        if self._allowed is not None and not self._allowed(url):
            raise FeedError("Address not allowed")
        try:
            return self._get(url)
        except urllib.error.HTTPError as e:
            e.close()
            raise FeedError("HTTP %d" % e.code)
        except (OSError, ValueError) as e:
            raise FeedError(str(e) or type(e).__name__)

    def open_stream(self, token: str, spec: dict, kind: str) -> Stream | None:
        with self._lock:
            if len(self._streams) >= STREAMS or self.closed.is_set():
                return None
            stream = Stream(self, token, spec, kind)
            self._streams.add(stream)
            now = time.monotonic()
            self._plays.append((now, now + float(spec.get("seconds") or 0) + PLAY_SLACK_S, str(spec.get("key") or "")))
            self._plays = self._plays[-16:]
        return stream

    def stream_done(self, stream: Stream) -> None:
        with self._lock:
            self._streams.discard(stream)

    def active(self) -> set[str]:
        """Keys (key) of the trailers that are streaming right now or might still be playing after their start
        (start to start + length + PLAY_SLACK_S): if the page hangs now, it may have been this one."""
        now = time.monotonic()
        with self._lock:
            keys = {s.spec.get("key", "") for s in self._streams}
            keys |= {k for start, end, k in self._plays if start <= now <= end}
        return keys

    def saved(self, key: str, kind: str) -> None:
        _log.info("Trailer %s (%s) stored in the game folder", key, kind)
        if self.on_saved is not None:
            try:
                self.on_saved(key, kind)
            except Exception:
                _log.exception("on_saved")


def own_files(dir_fd: int, key: str) -> dict:
    """Which tracks of a trailer are finished in the own folder: {"video": bool, "audio": bool}."""
    out = {}
    for kind in ("video", "audio"):
        st = _is_file(dir_fd, "%s-%s" % (key, FILES[kind]))
        out[kind] = bool(st is not None and 0 < st.st_size <= FILE_MAX[kind])
    return out


def prune(dir_fd: int, keep_key: str) -> int:
    """Older own trailer files in the folder, remove individually (only names per OWN_FILE_RE, only regular
    files, no partial file, no one currently writing). → Number of files removed."""
    st = os.fstat(dir_fd)
    gone = 0
    for name in os.listdir(dir_fd):
        if not OWN_FILE_RE.match(name) or name.startswith(keep_key + "-"):
            continue
        with _writing_lock:
            busy = (st.st_dev, st.st_ino, name[:-5] if name.endswith(".part") else name) in _writing
        if busy:
            continue
        _unlink_own(dir_fd, name)
        gone += 1
    return gone
