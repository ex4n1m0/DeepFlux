"""Stream and source health — short, bounded probes of provider streams.

Before this module the Play tab could not answer "is this channel dead, or
was it only this play attempt?": the only way to find out was to press Play.
A check opens each stream for a moment, reads a little, closes it, and says
what came back — stream data, a web page (a Cloudflare challenge, a login
page), an HTTP error, or nothing at all.

Bounds, everywhere: bytes read (``MAX_BYTES``), redirects (``MAX_REDIRECTS``),
connect and read timeouts, the schemes that are opened (HTTP(S) only — a
``file:`` or ``rtmp:`` entry is "not checked", never opened) and WHERE a
check goes: a link that points into a private network is followed only when
the playlist itself came from one (a host whose every address is private).
Otherwise a hostile playlist could make the app knock on addresses inside
the user's own network, in bulk, without one click — and the address that
actually answers is held to the same rule (a name can be resolved one way
for the check and another for the connection). A check the AGENT asked for
never follows a link into the user's network at all: that one can be
triggered by text the agent read, and its answers go back out through it.

What a check reports never contains a stream URL: an Xtream one carries the
account's password.
"""
from __future__ import annotations

import ipaddress
import math
import random
import socket
import threading
import time
import warnings
from dataclasses import dataclass
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import urljoin, urlparse

import requests

from .headers import playback_headers

# -- verdicts ---------------------------------------------------------------
# ``limit`` is deliberately NOT a verdict on the channel: a provider that
# caps concurrent connections answers an extra one with 429 or 458 — which
# is exactly what a check gets while a stream is playing on the same account.
# ``skipped`` means "not checked at all".
OK = "ok"
EMPTY = "empty"
BLOCKED = "blocked"
AUTH = "auth"
LIMIT = "limit"
MISSING = "missing"
HTTP = "http"
DEAD = "dead"
SKIPPED = "skipped"

PROBLEM_STATUSES = frozenset({EMPTY, BLOCKED, AUTH, MISSING, HTTP, DEAD})

LABELS = {
    OK: "OK",
    EMPTY: "No data",
    BLOCKED: "Blocked (web page, not a stream)",
    AUTH: "Access denied",
    LIMIT: "Connection limit",
    MISSING: "Not found",
    HTTP: "Server error",
    DEAD: "Dead",
    SKIPPED: "Not checked",
}

# -- bounds -------------------------------------------------------------------
MAX_REDIRECTS = 5
CONNECT_TIMEOUT = 8.0      # seconds to establish a connection
READ_TIMEOUT = 6.0         # seconds to wait for the next piece of data
TOTAL_TIMEOUT = 25.0       # whole check, redirects included. The player waits
                           # ~60 s for a slow stream to start; the checker must
                           # not call one dead for taking 16 s to send its first
                           # piece (2026-12-30: was 15 s — too strict, slow
                           # CDNs played fine but read "no answer in time")
MAX_BYTES = 64 * 1024      # read from a stream before it is closed
READ_CHUNK = 4096          # bytes per read — a read waits for its whole piece, so a
                           # slow stream (a 32 kbps radio sends 4 KB/s) must not wait
                           # for a big one, or it reads as "no data" while it plays
STALL_SECONDS = 5.0        # nothing for this long right up to the check's end = "no
                           # answer in time" (kept under READ_TIMEOUT, which says so
                           # by itself once a single read waits that long)
ERROR_BODY_BYTES = 2048    # read from an error answer, to tell a page from a refusal
SEGMENT_BYTES = 32 * 1024  # thorough check: read from the first HLS segment
MIN_DATA_BYTES = 188       # one MPEG-TS packet — less than this is "no data"
DEFAULT_USER_AGENT = "VLC/3.0.18 LibVLC/3.0.18"   # what the reference tester sends; widely accepted
# Never through a proxy the system or the environment names: the player
# connects straight to the provider, and behind a local proxy every provider
# would answer from the proxy's own (private) address — every stream "a link
# into a private network", every relay refused. Shared with the sharing relay.
DIRECT = {"http": None, "https": None}
_CHECKED_SCHEMES = ("http", "https")
_REDIRECT_STATUSES = (301, 302, 303, 307, 308)
_PRIVATE_NAME_SUFFIXES = (".localhost", ".local", ".lan", ".home", ".internal")
_MAX_HOST_CACHE = 256

_ERROR_DETAILS = {
    "timeout": "no answer in time",
    "connection": "connection failed",
    "ssl": "TLS error",
    "request": "request failed",
    "redirect": "too many redirects",
}


@dataclass(frozen=True)
class Verdict:
    """What one check found. ``detail`` is short and never a URL."""
    status: str
    http: Optional[int] = None
    latency_ms: int = 0
    bytes_read: int = 0
    detail: str = ""

    @property
    def is_problem(self) -> bool:
        return self.status in PROBLEM_STATUSES

    @property
    def label(self) -> str:
        return LABELS.get(self.status, self.status)

    def as_row(self) -> Dict[str, Any]:
        return {"status": self.status, "http": self.http,
                "latency_ms": self.latency_ms, "detail": self.detail}


@dataclass
class _Probe:
    status: Optional[int] = None
    content_type: str = ""
    body: bytes = b""
    cf_ray: str = ""
    error: str = ""          # "", or one of timeout/connection/ssl/request/scheme/redirect/private/cancel
    error_name: str = ""     # exception class name only
    elapsed_ms: int = 0
    untrusted: bool = False  # the answer came over a certificate the system does not trust


# -- where a check may go ------------------------------------------------------

_host_cache: Dict[str, bool] = {}
_home_cache: Dict[str, bool] = {}
_host_cache_lock = threading.Lock()


def _address_is_private(ip: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip.split("%", 1)[0])
    except ValueError:
        return True        # not an address we understand — do not follow it
    return not addr.is_global


def _addresses_of(host: str, port: int) -> set:
    """The addresses ``host`` resolves to (an empty set when it does not)."""
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError, ValueError):
        return set()
    return {info[4][0] for info in infos if info and info[4]}


def _written_as_address(host: str) -> Optional[bool]:
    """Whether ``host`` is private when it is an address written as one, or
    a name of this machine (``localhost``, ``*.lan``…); ``None`` when it is
    a name to look up."""
    if not host:
        return True
    host = host.rstrip(".").lower()
    if host == "localhost" or host.endswith(_PRIVATE_NAME_SUFFIXES):
        return True
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return None
    return _address_is_private(host)


def host_is_private(host: str, port: int = 80) -> bool:
    """True when ``host`` is, or resolves to, anything but a public address
    (loopback, LAN, link-local, CGNAT, reserved).

    A name that does not resolve is NOT private: the request is left to run
    and fail on its own, so the verdict says "connection failed" instead of
    something untrue about the user's network."""
    decided = _written_as_address(host)
    if decided is not None:
        return decided
    name = host.rstrip(".").lower()
    with _host_cache_lock:
        cached = _host_cache.get(name)
    if cached is not None:
        return cached
    private = any(_address_is_private(a) for a in _addresses_of(name, port))
    with _host_cache_lock:
        if len(_host_cache) >= _MAX_HOST_CACHE:
            _host_cache.clear()
        _host_cache[name] = private
    return private


def host_is_home(host: str, port: int = 80) -> bool:
    """True when ``host`` is a name on the user's OWN network: every address
    it has is a private one. A name that answers with a public address as
    well is not a home server, whatever else it answers."""
    if not host:
        return False
    decided = _written_as_address(host)
    if decided is not None:
        return decided
    name = host.rstrip(".").lower()
    with _host_cache_lock:
        cached = _home_cache.get(name)
    if cached is not None:
        return cached
    addrs = _addresses_of(name, port)
    home = bool(addrs) and all(_address_is_private(a) for a in addrs)
    with _host_cache_lock:
        if len(_home_cache) >= _MAX_HOST_CACHE:
            _home_cache.clear()
        _home_cache[name] = home
    return home


def source_allows_private(source: Any) -> bool:
    """A playlist fetched from a host on the user's own network may link to
    private hosts — that is a home-server setup. One fetched from the
    internet may not.

    A file the user picked (``m3u_file`` / ``local_folder``) has no host of
    its own and is treated as the user's own list. Nothing else is: no
    source, or one whose address says nothing, allows nothing private."""
    kind = getattr(source, "kind", "") or ""
    if kind in ("m3u_file", "local_folder"):
        return True
    url = getattr(source, "url", "") or ""
    parts = urlparse(url)
    host = parts.hostname
    if not host:
        return False
    return host_is_home(host, parts.port or (443 if parts.scheme == "https" else 80))


def cut_response(response: Any) -> None:
    """End the provider answer something is reading: shut its socket. (A
    plain close() from another thread waits for that read to finish, and on
    Windows a read that is waiting on the socket is woken only by a
    shutdown.) Used by the checker's deadline and by the sharing server's
    Stop."""
    connection = getattr(getattr(response, "raw", None), "_connection", None)
    sock = getattr(connection, "sock", None)
    if sock is None:
        sock = getattr(getattr(getattr(getattr(getattr(response, "raw", None), "_fp", None),
                                       "fp", None), "raw", None), "_sock", None)
    if sock is None:
        return
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    try:
        sock.close()
    except OSError:
        pass


def _peer_is_private(response: Any) -> Optional[bool]:
    """Whether the connection that produced ``response`` goes to a private
    address — ``None`` when that cannot be told."""
    sock = getattr(getattr(getattr(response, "raw", None), "_connection", None), "sock", None)
    try:
        peer = sock.getpeername()[0] if sock is not None else None
    except OSError:
        return None
    if not peer:
        return None
    return _address_is_private(str(peer).split("%", 1)[0])


def answered_from_private_network(response: Any) -> bool:
    """True when the connection behind ``response`` goes to a private
    address; False when that cannot be told (the check made before the
    request stands). For everything that fetches what a playlist names —
    the checker and the sharing relay alike: the name is resolved once to
    decide, and again to connect, and a hostile name can answer differently
    each time."""
    return _peer_is_private(response) is True


# -- the probe -------------------------------------------------------------------

def _read_body(resp, limit: int, deadline: float) -> Tuple[bytes, str, float]:
    """Up to ``limit`` bytes, within ``deadline``. Returns (data, error, when
    the last piece arrived — 0.0 when none did)."""
    buf = bytearray()
    last_at = 0.0

    def _out(error: str) -> Tuple[bytes, str, float]:
        return bytes(buf[:limit]), error, last_at

    try:
        for chunk in resp.iter_content(chunk_size=min(READ_CHUNK, limit)):
            if not chunk:
                continue
            buf += chunk
            last_at = time.monotonic()
            if len(buf) >= limit or last_at > deadline:
                break
    except (requests.exceptions.ReadTimeout, requests.exceptions.Timeout):
        return _out("timeout")
    except requests.exceptions.SSLError:
        return _out("ssl")
    except requests.exceptions.ConnectionError:
        return _out("connection")
    except (requests.exceptions.RequestException, OSError, ValueError, UnicodeError):
        return _out("request")
    return _out("")


def _request(url: str, hdrs: Dict[str, str], connect: float, read: float):
    """The request itself: straight to the provider (``DIRECT``), redirects
    left to the caller. A certificate the system does not trust is tried once
    more without verifying it — the players play such streams (nothing makes
    mpv verify one), and a stream that plays is not dead. Returns
    (response, whether the certificate was not trusted)."""
    kw = dict(headers=hdrs, stream=True, allow_redirects=False,
              timeout=(connect, read), proxies=dict(DIRECT))
    try:
        return requests.get(url, **kw), False
    except requests.exceptions.SSLError:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")       # the library's own warning about this
            return requests.get(url, verify=False, **kw), True


def probe(url: str, headers: Optional[Dict[str, str]] = None,
          max_bytes: int = MAX_BYTES, connect: float = CONNECT_TIMEOUT,
          read: float = READ_TIMEOUT, total: float = TOTAL_TIMEOUT,
          allow_private: bool = False,
          is_cancelled: Optional[Callable[[], bool]] = None) -> _Probe:
    """One bounded GET: follows redirects by hand so every hop is checked
    for its scheme and its host, reads at most ``max_bytes`` and closes."""
    hdrs = dict(headers or {})
    hdrs.setdefault("Accept", "*/*")
    hdrs.setdefault("User-Agent", DEFAULT_USER_AGENT)
    started = time.monotonic()
    deadline = started + total

    def _done(**kw) -> _Probe:
        kw.setdefault("elapsed_ms", int((time.monotonic() - started) * 1000))
        return _Probe(**kw)

    current = url
    redirects = 0
    untrusted = False
    while True:
        if is_cancelled is not None and is_cancelled():
            return _done(error="cancel")
        if time.monotonic() > deadline:
            return _done(error="timeout")
        parts = urlparse(current)
        scheme = parts.scheme.lower()
        if scheme not in _CHECKED_SCHEMES or not parts.hostname:
            return _done(error="scheme")
        if not allow_private and host_is_private(
                parts.hostname, parts.port or (443 if scheme == "https" else 80)):
            return _done(error="private")
        try:
            resp, insecure = _request(current, hdrs, connect, read)
        except requests.exceptions.SSLError as exc:
            return _done(error="ssl", error_name=type(exc).__name__)
        except requests.exceptions.Timeout as exc:
            return _done(error="timeout", error_name=type(exc).__name__)
        except requests.exceptions.ConnectionError as exc:
            return _done(error="connection", error_name=type(exc).__name__)
        except requests.exceptions.RequestException as exc:
            return _done(error="request", error_name=type(exc).__name__)
        except (OSError, ValueError, UnicodeError) as exc:
            return _done(error="request", error_name=type(exc).__name__)
        try:
            # The name was resolved for the check and is resolved again for
            # the connection: the address that ACTUALLY answered is what counts.
            if not allow_private and _peer_is_private(resp):
                return _done(status=resp.status_code, error="private")
            status = resp.status_code
            if status in _REDIRECT_STATUSES:
                location = resp.headers.get("Location", "")
                if not location or redirects >= MAX_REDIRECTS:
                    return _done(status=status, error="redirect")
                redirects += 1
                current = urljoin(current, location)
                untrusted = untrusted or insecure
                continue
            limit = max_bytes if status < 400 else ERROR_BODY_BYTES
            # A hard end to the whole probe: a server that trickles bytes
            # keeps every per-read timeout happy. At the deadline its socket
            # is shut from another thread — the only thing that wakes the read.
            cut = threading.Event()

            def _at_deadline() -> None:
                cut.set()
                cut_response(resp)

            watchdog = threading.Timer(max(0.0, deadline - time.monotonic()), _at_deadline)
            watchdog.daemon = True
            watchdog.start()
            try:
                body, error, last_at = _read_body(resp, limit, deadline)
            finally:
                watchdog.cancel()
            if cut.is_set() and len(body) < limit:
                # The deadline ended this read; what a shut socket raises is
                # only how the deadline arrived. A stream that was still
                # sending as it came is alive — a slow radio, not "no answer
                # in time". One that had sent its last piece earlier, and
                # then went quiet, is as dead as it always was.
                quiet = time.monotonic() - last_at
                error = "" if len(body) >= MIN_DATA_BYTES and quiet <= STALL_SECONDS else "timeout"
            ctype = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            cf_ray = resp.headers.get("cf-ray") or ""
            return _done(status=status, content_type=ctype, body=body,
                         cf_ray=cf_ray, error=error, untrusted=untrusted or insecure)
        finally:
            resp.close()


# -- classification ---------------------------------------------------------------

def _looks_like_html(body: bytes, content_type: str) -> bool:
    """HTML by its own bytes first.

    The PLAYER trusts the bytes and ignores the header, so the checker must
    too: a provider that mislabels a stream ``text/html`` (a broken header
    on a real TS/HLS answer) plays fine, and must not read "blocked". The
    content type only counts when the bytes prove nothing either way — a
    short non-stream answer on an HTML type."""
    head = body[:512].lstrip(b"\xef\xbb\xbf \t\r\n").lower()
    if head.startswith((b"<!doctype", b"<html", b"<?xml", b"<")):
        return True
    return (content_type in ("text/html", "application/xhtml+xml")
            and bool(body) and not _is_stream_body(body))


def _is_stream_body(data: bytes) -> bool:
    """The bytes look like one of the container/stream formats the players
    open. Keep in sync with ``_sniff`` (the same signatures)."""
    if len(data) >= 3 * 188 and data[0] == 0x47 and data[188] == 0x47 and data[376] == 0x47:
        return True
    if data[4:8] == b"ftyp":
        return True
    if data[:4] == b"\x1a\x45\xdf\xa3":
        return True
    if data[:4] in (b"RIFF", b"RIFX") and data[8:12] in (b"AVI ", b"WAVE"):
        return True
    if data[:4] == b"OggS":
        return True
    if data[:3] == b"ID3" or (len(data) > 2 and data[0] == 0xFF and data[1] & 0xE0 == 0xE0):
        return True
    if data[:7] == b"#EXTM3U":
        return True
    return False


def _is_dash_manifest(body: bytes, content_type: str) -> bool:
    """A DASH manifest is what a player opens — an XML document, but a
    stream's own; an error in XML still has its error status."""
    head = body[:512].lstrip(b"\xef\xbb\xbf \t\r\n").lower()
    return head.startswith(b"<mpd") or content_type.split(";")[0].strip().lower() == "application/dash+xml"


def _sniff(data: bytes) -> str:
    if len(data) >= 3 * 188 and data[0] == 0x47 and data[188] == 0x47 and data[376] == 0x47:
        return "MPEG-TS stream"
    if data[4:8] == b"ftyp":
        return "MP4 stream"
    if data[:4] == b"\x1a\x45\xdf\xa3":
        return "Matroska/WebM stream"
    if data[:4] in (b"RIFF", b"RIFX") and data[8:12] in (b"AVI ", b"WAVE"):
        return "AVI/WAV stream"
    if data[:4] == b"OggS":
        return "Ogg stream"
    if data[:3] == b"ID3" or (len(data) > 2 and data[0] == 0xFF and data[1] & 0xE0 == 0xE0):
        return "MPEG audio stream"
    if data[:7] == b"#EXTM3U":
        return "HLS playlist"
    return "stream data"


def _classify(p: _Probe) -> Verdict:
    """Turn what came back into a verdict (connection errors included)."""
    latency = p.elapsed_ms
    if p.error == "cancel":
        return Verdict(SKIPPED, p.status, latency, len(p.body), "cancelled")
    if p.error == "private":
        return Verdict(SKIPPED, p.status, latency, 0, "link into a private network")
    if p.error == "scheme":
        return Verdict(SKIPPED, p.status, latency, 0, "redirected to a non-web address")
    if p.error in _ERROR_DETAILS:
        detail = _ERROR_DETAILS[p.error]
        if p.error == "request" and p.error_name:
            detail = f"request failed ({p.error_name})"
        return Verdict(DEAD, p.status, latency, len(p.body), detail)

    status = p.status or 0
    body = p.body
    if status < 400 and _is_dash_manifest(body, p.content_type):
        return Verdict(OK, status, latency, len(body), "DASH manifest")
    if _looks_like_html(body, p.content_type):
        if p.cf_ray:
            return Verdict(BLOCKED, status, latency, len(body), "Cloudflare page (CF-RAY)")
        if status in (401, 403, 407):
            return Verdict(AUTH, status, latency, len(body), "login or subscription required")
        return Verdict(BLOCKED, status, latency, len(body), "web page instead of a stream")
    if status in (429, 458):
        return Verdict(LIMIT, status, latency, len(body), "provider refused another connection")
    if status in (401, 403, 407):
        return Verdict(AUTH, status, latency, len(body), "subscription or credentials refused")
    if status in (404, 410):
        return Verdict(MISSING, status, latency, len(body), "removed from the server")
    if status >= 400:
        return Verdict(HTTP, status, latency, len(body), f"HTTP {status}")
    # WHAT came back is judged before how much of it: an error document and
    # a small playlist are both short, and neither is "no data".
    head = body[:512].lstrip(b"\xef\xbb\xbf \t\r\n")
    # JSON by its own bytes — the header may mislabel anything (a broken
    # "application/json" on a real stream must not read "blocked": the
    # player ignores it, so the checker does too).
    if head[:1] in (b"{", b"["):
        return Verdict(BLOCKED, status, latency, len(body), "server sent JSON, not a stream")
    if body[:7] == b"#EXTM3U":
        return Verdict(OK, status, latency, len(body), "HLS playlist")
    if not body:
        if p.error in ("timeout", "connection", "ssl"):
            return Verdict(EMPTY, status, latency, 0, "connected, sent no data")
        return Verdict(EMPTY, status, latency, 0, "no data")
    if len(body) < MIN_DATA_BYTES:
        return Verdict(EMPTY, status, latency, len(body), f"only {len(body)} bytes")
    what = _sniff(body)
    if p.untrusted:
        what += " (certificate not trusted)"
    return Verdict(OK, status, latency, len(body), what)


# -- HLS (thorough) ---------------------------------------------------------------

def _hls_uris(text: str) -> Tuple[List[str], List[str]]:
    """(variant URIs, segment URIs) of a playlist, in order."""
    variants: List[str] = []
    segments: List[str] = []
    expect_variant = False
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#EXT-X-STREAM-INF"):
            expect_variant = True
        elif line.startswith("#"):
            continue
        elif expect_variant:
            variants.append(line)
            expect_variant = False
        else:
            segments.append(line)
    return variants, segments


def _prefixed(what: str, v: Verdict) -> Verdict:
    return Verdict(v.status, v.http, v.latency_ms, v.bytes_read,
                   f"{what}: {v.detail}" if v.detail else f"{what} failed")


def _first_segment_verdict(manifest_text: str, manifest_url: str, headers: Dict[str, str],
                           allow_private: bool,
                           is_cancelled: Optional[Callable[[], bool]]) -> Verdict:
    """Follow an HLS playlist to its first segment and read from that."""
    variants, segments = _hls_uris(manifest_text)
    if variants:
        # The LAST variant — commonly the top quality of a master playlist.
        media_url = urljoin(manifest_url, variants[-1])
        media = probe(media_url, headers, allow_private=allow_private,
                      total=10.0, is_cancelled=is_cancelled)
        v = _classify(media)
        if v.status != OK:
            return _prefixed("variant playlist", v)
        if media.body[:7] != b"#EXTM3U":
            return Verdict(EMPTY, media.status, v.latency_ms, v.bytes_read,
                           "variant playlist is not a playlist")
        variants, segments = _hls_uris(media.body.decode("utf-8", errors="replace"))
        manifest_url = media_url
    if not segments:
        return Verdict(EMPTY, None, 0, 0, "HLS playlist lists no segments")
    seg_url = urljoin(manifest_url, segments[0])
    seg = probe(seg_url, headers, max_bytes=SEGMENT_BYTES, allow_private=allow_private,
                total=10.0, is_cancelled=is_cancelled)
    v = _classify(seg)
    return _prefixed("segment", v)


# -- public API ---------------------------------------------------------------------

def check_url(url: str, headers: Optional[Dict[str, str]] = None, deep: bool = False,
              allow_private: bool = False,
              is_cancelled: Optional[Callable[[], bool]] = None) -> Verdict:
    """Check one stream address."""
    if not isinstance(url, str) or not url.strip():
        return Verdict(SKIPPED, detail="no address")
    parts = urlparse(url)
    scheme = parts.scheme.lower()
    if scheme not in _CHECKED_SCHEMES:
        return Verdict(SKIPPED, detail="not an HTTP stream" if scheme else "not a web address")
    if not allow_private and host_is_private(
            parts.hostname or "", parts.port or (443 if scheme == "https" else 80)):
        return Verdict(SKIPPED, detail="link into a private network")
    p = probe(url, headers, allow_private=allow_private, total=TOTAL_TIMEOUT,
              is_cancelled=is_cancelled)
    v = _classify(p)
    if deep and v.status == OK and p.body[:7] == b"#EXTM3U":
        return _first_segment_verdict(
            p.body.decode("utf-8", errors="replace"), url, dict(headers or {}),
            allow_private, is_cancelled)
    return v


def check_item(item: Any, source: Any = None, deep: bool = False,
               allow_private: Optional[bool] = None,
               is_cancelled: Optional[Callable[[], bool]] = None) -> Verdict:
    """Check one playlist entry with the headers the player would send."""
    if allow_private is None:
        allow_private = source_allows_private(source)
    headers = playback_headers(item, source)
    url = getattr(item, "url", "")
    return check_url(url, headers, deep=deep, allow_private=allow_private,
                     is_cancelled=is_cancelled)


def sample_items(items: Sequence[Any], limit: int, seed: str) -> List[Any]:
    """Up to ``limit`` entries, picked the same way for the same ``seed``
    (a re-run that day covers the same sample; only the results change)."""
    if limit <= 0 or not items:
        return []
    if len(items) <= limit:
        return list(items)
    rng = random.Random(seed)
    return rng.sample(list(items), limit)


# -- server reachability --------------------------------------------------------------

@dataclass(frozen=True)
class HostReport:
    host: str = ""
    port: int = 0
    attempts: int = 0
    failures: int = 0
    samples_ms: Tuple[int, ...] = ()

    @property
    def min_ms(self) -> Optional[int]:
        return min(self.samples_ms) if self.samples_ms else None

    @property
    def avg_ms(self) -> Optional[int]:
        return int(sum(self.samples_ms) / len(self.samples_ms)) if self.samples_ms else None

    @property
    def max_ms(self) -> Optional[int]:
        return max(self.samples_ms) if self.samples_ms else None

    @property
    def jitter_ms(self) -> Optional[int]:
        """Spread of the connect times (standard deviation)."""
        n = len(self.samples_ms)
        if n < 2:
            return None
        mean = sum(self.samples_ms) / n
        return int(math.sqrt(sum((s - mean) ** 2 for s in self.samples_ms) / n))

    @property
    def reachable(self) -> bool:
        return bool(self.samples_ms)

    def as_dict(self) -> Dict[str, Any]:
        return {"host": self.host, "port": self.port, "attempts": self.attempts,
                "failures": self.failures, "reachable": self.reachable,
                "min_ms": self.min_ms, "avg_ms": self.avg_ms, "max_ms": self.max_ms,
                "jitter_ms": self.jitter_ms}


def host_report(url: str, attempts: int = 5, timeout: float = 3.0,
                total: float = 20.0,
                is_cancelled: Optional[Callable[[], bool]] = None) -> HostReport:
    """TCP connect times to a server — latency and, from repeated connects,
    how steady the path is. Connect FAILURES are counted as such; this is
    not a packet-loss measurement."""
    parts = urlparse(url or "")
    host = parts.hostname or ""
    port = parts.port or (443 if parts.scheme == "https" else 80)
    if not host:
        return HostReport()
    samples: List[int] = []
    failures = 0
    deadline = time.monotonic() + total
    done = 0
    for _ in range(max(0, int(attempts))):
        if (is_cancelled is not None and is_cancelled()) or time.monotonic() > deadline:
            break
        done += 1
        t0 = time.monotonic()
        try:
            sock = socket.create_connection((host, port), timeout=timeout)
            sock.close()
            samples.append(max(0, int((time.monotonic() - t0) * 1000)))
        except (socket.timeout, OSError, ValueError, UnicodeError):
            failures += 1
    return HostReport(host=host, port=port, attempts=done, failures=failures,
                      samples_ms=tuple(samples))


def source_server_url(source: Any) -> str:
    """The server a source is fetched from (empty for files and folders)."""
    kind = getattr(source, "kind", "") or ""
    if kind in ("m3u_file", "local_folder"):
        return ""
    return str(getattr(source, "url", "") or "")


# -- provider account (Xtream) ---------------------------------------------------------

# ``player_api.php`` answers with the account next to the channel lists.
# Only these scalar facts are kept — never username, password or message
# text, which the same object carries.
_ACCOUNT_USER_FIELDS = ("status", "exp_date", "is_trial", "active_cons",
                        "max_connections", "created_at")


def account_summary(info: Any) -> Dict[str, str]:
    """The account facts worth showing, from an Xtream authentication reply."""
    out: Dict[str, str] = {}
    user = info.get("user_info") if isinstance(info, Mapping) else None
    if not isinstance(user, Mapping):
        return out
    for key in _ACCOUNT_USER_FIELDS:
        value = user.get(key)
        if value is None or isinstance(value, bool):
            continue
        if isinstance(value, (str, int, float)):
            text = str(value).strip()
            if text:
                out[key] = text[:64]
    return out


def account_expiry_text(account: Optional[Mapping[str, str]]) -> str:
    """Expiry as a date, or '' when the account carries none."""
    if not account:
        return ""
    raw = str(account.get("exp_date", "") or "")
    try:
        when = int(float(raw))
    except (TypeError, ValueError, OverflowError):     # a provider may send anything
        return ""
    if when <= 0:
        return ""
    try:
        return time.strftime("%Y-%m-%d", time.localtime(when))
    except (OSError, OverflowError, ValueError):
        return ""


def account_days_left(account: Optional[Mapping[str, str]], now: Optional[float] = None) -> Optional[int]:
    """Whole days until the account expires, rounded UP (2.99 days left read
    "in 2 days" with a floor — wrong by one for most of every day); None when
    it carries no date."""
    if not account:
        return None
    raw = str(account.get("exp_date", "") or "")
    try:
        when = int(float(raw))
    except (TypeError, ValueError, OverflowError):     # "1e400", "inf", a list …
        return None
    if when <= 0:
        return None
    now = time.time() if now is None else now
    return math.ceil((when - now) / 86400)


def summarize(verdicts: Iterable[str]) -> Dict[str, int]:
    """Count verdicts by status."""
    counts: Dict[str, int] = {}
    for status in verdicts:
        counts[status] = counts.get(status, 0) + 1
    return counts
