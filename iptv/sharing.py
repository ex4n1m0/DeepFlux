"""LAN sharing: show the Play tab's lineup to the players on the local
network — a TV, Kodi, Plex/Jellyfin/Emby, any Xtream Codes app.

OFF by default. When the user turns it on (Play → Settings → Network
Sharing) one port answers three protocols:

* HDHomeRun — ``device.xml``, ``discover.json``, ``lineup.json``,
  ``lineup_status.json``, ``/auto/v<channel number>`` and ``epg.xml``.
  Media servers find it by SSDP or the HDHomeRun discovery packet, or by
  the address typed in.
* Xtream Codes — ``player_api.php`` (and its actions), ``get.php``,
  ``xmltv.php`` and the ``/live`` ``/movie`` ``/series`` addresses, behind
  the sharing credentials this app generates.
* Discovery — SSDP M-SEARCH on 239.255.255.250:1900, and the HDHomeRun UDP
  discovery packet on port 65001 (layout and constants: Silicondust's own
  libhdhomerun, hdhomerun_pkt.h / hdhomerun_pkt.c).

Streams are handed out as REDIRECTS to the provider's own address, so no
video flows through this PC. An entry a TV could not play by itself — a
stream that needs headers, or an address that carries an account — is
RELAYED instead (``share_proxy_mode``: auto/always/never), and those
relays are what the stream cap and the Stop button govern.

Durable rules — do not regress:

* Nothing here ever puts a provider address, a sharing credential or a
  request path into a log. The handler's ``log_message`` is a no-op and
  failures are logged by exception TYPE only.
* Every request comes from an allowed network (private ranges by default)
  and carries the sharing credentials wherever the protocol has room for
  them. HDHomeRun has no credentials by design — a media server fetches the
  lineup and the streams unauthenticated — so that surface is exactly as
  open as the network is; the settings page says so.
* A relay only fetches what a link of this server's names. A link is a
  random token standing for (entry, address, expiry) in this server's own
  memory: the address never reaches the player (an Xtream one carries the
  account), and nothing about a link can be worked out from another one —
  by a player holding the sharing login included. Links die with the
  server that made them.
* A relay goes only where the stream checker goes: HTTP(S), public hosts
  unless the playlist itself came from the user's own network, every
  redirect hop checked. Nothing on disk is ever served, and the listening
  socket is bound exclusively (a port already taken fails loudly instead
  of being shared with whoever holds it).
* What is broadcast about the device (its HDHomeRun id) is a random number
  of this install's — never a function of the sharing password.
"""
from __future__ import annotations

import hmac
import logging
import re
import secrets
import select
import socket
import socketserver
import string
import struct
import threading
import time
import warnings
import zlib
from contextlib import contextmanager
from dataclasses import dataclass
from email.utils import formatdate
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import IPv4Network, ip_address, ip_network
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, quote, urljoin, urlsplit

import requests
from requests.exceptions import SSLError as _SSLError

from . import share_catalog as sc
from .health import (DIRECT, MAX_REDIRECTS, answered_from_private_network, cut_response,
                     host_is_private, source_allows_private)

logger = logging.getLogger(__name__)

DEFAULT_PORT = 5005
SSDP_PORT = 1900
SSDP_GROUP = "239.255.255.250"
HDHR_DISCOVER_PORT = 65001
PRIVATE_NETWORKS = ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
                    "127.0.0.0/8", "169.254.0.0/16", "100.64.0.0/10")
ANY_NETWORK = ("any", "*", "all", "0.0.0.0/0")

RELAY_LIFETIME = 6 * 3600        # s: how long a relay link stays good
STREAM_GRACE = 20                # s a player may go quiet between parts of one stream
BLOCK_SECONDS = 60               # s: a stopped client is refused this long
XMLTV_MAX_AGE = 15 * 60          # s: the guide is built again after this
XMLTV_HOURS = 24                 # hours of programmes per channel in the guide
XMLTV_ROWS = 600                 # programmes per channel in the guide
XMLTV_MAX_ROWS = sc.XMLTV_MAX_ROWS   # programmes in the whole guide, however many channels
MAX_CONNECTIONS = 48
PER_ADDRESS_CONNECTIONS = 12     # connections one address may hold at once
HEAD_DEADLINE = 15.0             # s for a player's request line to arrive, whatever its pace
BODY_DEADLINE = 15.0             # s for a request body
HEAVY_INTERVAL = 1.0             # s between two big documents to one address
RATE_ADDRESSES = 512             # asking addresses the discovery limit remembers
LOGIN_MIN = 3
PASSWORD_MIN = 8
LOGIN_FAILURES = 5               # wrong logins from one address inside LOGIN_WINDOW …
LOGIN_WINDOW = 60.0              # … s …
LOGIN_LOCKOUT = 60.0             # … after which its next login is not even looked at
CREDENTIAL_CHARS = frozenset(string.ascii_letters + string.digits + "-._~")
MAX_URI = 2048
NETWORKS_MAX = 400             # characters of allowed networks the config keeps (config.from_file cuts there)
MAX_BODY = 64 * 1024
MAX_PLAYLIST_BYTES = 4 * 1024 * 1024
RELAY_CHUNK = 8 * 1024       # small: the player gets what the provider sends as it comes
RELAY_LINKS = 50000              # relay links kept at most (a film's playlist holds thousands)
RATE_PER_SECOND = 8              # discovery answers per asking address
RELAY_USER_AGENT = "VLC/3.0.21 LibVLC/3.0.21"   # when the source names none

# HDHomeRun discovery protocol (libhdhomerun): a frame is a little-endian
# CRC-32 of everything after it, then a big-endian 16-bit type and length,
# then tag/length/value entries (a length under 128 is one byte).
_HDHR_DISCOVER_REQ = 0x0002
_HDHR_DISCOVER_RPY = 0x0003
_HDHR_TYPE_TUNER = 0x00000001
_TAG_DEVICE_TYPE = 0x01
_TAG_DEVICE_ID = 0x02
_TAG_TUNER_COUNT = 0x10
_TAG_BASE_URL = 0x2A
_TAG_DEVICE_AUTH_STR = 0x2B

_SSDP_ANSWERED = {"ssdp:all", "upnp:rootdevice",
                  "urn:schemas-upnp-org:device:mediaserver:1"}
_STREAM_KINDS = {"live": sc.KIND_LIVE, "movie": sc.KIND_MOVIE, "series": sc.KIND_EPISODE}
_SCHEMES = ("http", "https")
_REDIRECT_STATUSES = (301, 302, 303, 307, 308)

_URI_ATTR_RE = re.compile(r'(\bURI=")([^"]*)(")')
_STREAM_RE = re.compile(r"^/(live|movie|series)/([^/]+)/([^/]+)/(\d+)(?:\.([A-Za-z0-9]{1,8}))?$")
_RANGE_RE = re.compile(r"^bytes=[0-9\- ,]{1,200}$")     # the one Range a relay passes on
_DEVICE_ID_RE = re.compile(r"[0-9A-F]{8}")


def _int_or(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _safe_ext(value: str) -> str:
    value = (value or "").lower()
    return value if value.isalnum() and len(value) <= 8 else ""


def _same(given: Any, expected: str) -> bool:
    """A constant-time comparison that takes ANY text: ``compare_digest``
    answers a non-ASCII string with an exception, and what a player sends
    is not ours to choose."""
    try:
        return hmac.compare_digest(str(given or "").encode("utf-8"),
                                   str(expected).encode("utf-8"))
    except (TypeError, ValueError, UnicodeError):
        return False


def relay_may_fetch(url: str, allow_private: bool) -> bool:
    """Whether a relay may fetch ``url`` for a player: HTTP(S) only, and —
    the stream checker's rule (iptv.health) — a public host unless the
    playlist itself came from the user's own network or is a file of theirs.
    (A playlist fetched from the internet must never make this PC fetch
    addresses inside the user's network, or serve its own disk.)"""
    try:
        parts = urlsplit(str(url or ""))
        port = parts.port
    except ValueError:
        return False
    scheme = parts.scheme.lower()
    if scheme not in _SCHEMES or not parts.hostname:
        return False
    if allow_private:
        return True
    return not host_is_private(parts.hostname, port or (443 if scheme == "https" else 80))


def _redirect_target(url: str) -> Optional[str]:
    """What a redirect's ``Location`` may hold for a playlist address —
    ``None`` when the address cannot travel in a header (a control
    character would end the header early). Addresses are percent-encoded
    as players expect; anything already encoded stays as it is."""
    url = str(url or "")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in url):
        return None
    return quote(url, safe=":/?#[]@!$&'()*+,;=%")


# -- HDHomeRun discovery framing ---------------------------------------------------

def hdhr_frame(msg_type: int, payload: bytes) -> bytes:
    head = struct.pack(">HH", msg_type, len(payload))
    crc = zlib.crc32(head + payload) & 0xFFFFFFFF
    return struct.pack("<I", crc) + head + payload


def hdhr_parse(data: bytes) -> Optional[Tuple[int, bytes]]:
    """``(type, payload)`` of a frame whose checksum holds, else ``None``."""
    if len(data) < 8:
        return None
    (crc,) = struct.unpack_from("<I", data, 0)
    if zlib.crc32(data[4:]) & 0xFFFFFFFF != crc:
        return None
    msg_type, length = struct.unpack_from(">HH", data, 4)
    if 8 + length > len(data):
        return None
    return msg_type, data[8:8 + length]


def hdhr_tlv(tag: int, value: bytes) -> bytes:
    n = len(value)
    length = bytes([n]) if n < 128 else bytes([(n & 0x7F) | 0x80, n >> 7])
    return bytes([tag]) + length + value


def hdhr_discovery_reply(device_id: int, tuners: int, base_url: str, auth: str) -> bytes:
    """What an HDHomeRun answers a discovery request with: a tuner of this
    id, reachable at ``base_url``."""
    payload = (hdhr_tlv(_TAG_DEVICE_TYPE, struct.pack(">I", _HDHR_TYPE_TUNER))
               + hdhr_tlv(_TAG_DEVICE_ID, struct.pack(">I", device_id & 0xFFFFFFFF))
               + hdhr_tlv(_TAG_TUNER_COUNT, bytes([max(1, min(255, tuners))]))
               + hdhr_tlv(_TAG_BASE_URL, base_url.encode("ascii", "replace"))
               + hdhr_tlv(_TAG_DEVICE_AUTH_STR, auth.encode("ascii", "replace")))
    return hdhr_frame(_HDHR_DISCOVER_RPY, payload)


# -- settings ------------------------------------------------------------------------

def parse_networks(text: str) -> Optional[List[IPv4Network]]:
    """The networks a client may come from: ``None`` for no restriction,
    else a list of IPv4 networks. Raises ``ValueError`` on a bad range."""
    words = [w.strip() for w in str(text or "").replace(";", ",").replace("\n", ",").split(",")
             if w.strip()]
    if not words:
        return [ip_network(n) for n in PRIVATE_NETWORKS]
    if all(w.lower() in ANY_NETWORK for w in words):
        return None
    return [ip_network(w, strict=False) for w in words]


def network_allowed(ip: str, networks: Optional[List[IPv4Network]]) -> bool:
    if networks is None:
        return True
    try:
        address = ip_address(ip)
    except ValueError:
        return False
    return address.version == 4 and any(address in net for net in networks)


def generate_credentials() -> Tuple[str, str]:
    """A sharing login of this app's own — never a provider's."""
    return "df" + secrets.token_hex(3), secrets.token_urlsafe(12)


def make_device_id() -> str:
    """A new device id for this install (8 hex digits, as an HDHomeRun's)."""
    return secrets.token_hex(4).upper()


def valid_device_id(value: str) -> bool:
    """Whether ``value`` is a device id as this app keeps it."""
    return bool(_DEVICE_ID_RE.fullmatch(str(value or "").strip().upper()))


def credential_problem(value: str, minimum: int = LOGIN_MIN) -> str:
    """Why ``value`` cannot be a sharing credential ('' = it can). Players
    paste the login into addresses unencoded, so only characters an address
    carries as they are will do — no spaces, ``+``, ``&`` or non-ASCII."""
    value = str(value or "")
    if not minimum <= len(value) <= 64:
        return "length"
    if any(ch not in CREDENTIAL_CHARS for ch in value):
        return "characters"
    return ""


@dataclass(frozen=True)
class ShareSettings:
    enabled: bool = False
    host: str = "0.0.0.0"            # the bind address (tests use the loopback)
    port: int = DEFAULT_PORT
    username: str = ""
    password: str = ""
    max_streams: int = 4
    proxy_mode: str = "auto"
    discovery: bool = True
    networks: str = ""               # "" = private networks only; "any"; else CIDRs
    friendly: str = "DeepFlux"
    ssdp_port: int = SSDP_PORT
    discover_port: int = HDHR_DISCOVER_PORT
    multicast: bool = True
    device_id: str = ""              # the HDHomeRun device id (8 hex) of this install, "" = any

    @property
    def complete(self) -> bool:
        """Everything a start needs: a usable port and both credentials."""
        port_ok = int(self.port) == 0 or 1024 <= int(self.port) <= 65535   # 0 = any free port
        return (port_ok and not credential_problem(self.username)
                and not credential_problem(self.password, PASSWORD_MIN))


def settings_from_config(config: Any) -> ShareSettings:
    """The sharing switches as the config holds them (config.IPTVConfig)."""
    iptv = getattr(config, "iptv", None)

    def get(name: str, default: Any) -> Any:
        return getattr(iptv, name, default)
    mode = str(get("share_proxy_mode", "auto") or "auto")
    return ShareSettings(
        enabled=bool(get("share_enabled", False)),
        port=max(1024, min(65535, _int_or(get("share_port", DEFAULT_PORT), DEFAULT_PORT))),
        username=str(get("share_username", "") or ""),
        password=str(get("share_password", "") or ""),
        max_streams=max(1, min(32, _int_or(get("share_max_streams", 4), 4))),
        proxy_mode=mode if mode in sc.PROXY_MODES else "auto",
        discovery=bool(get("share_discovery", True)),
        networks=str(get("share_allowed_networks", "") or "")[:400],
        device_id=str(get("share_device_id", "") or "")[:16],
    )


class _Refused(Exception):
    """A stream request that gets a status instead of a stream."""

    def __init__(self, status: int, retry_after: int) -> None:
        super().__init__(status)
        self.status = status
        self.retry_after = retry_after


class _Upstream(Exception):
    """The provider did not answer with a stream."""

    def __init__(self, status: int) -> None:
        super().__init__(status)
        self.status = status


class _Stopped(Exception):
    """A relay stopped on purpose (Stop button, server stopping)."""


class _Session:
    """One PLAYER (its address) using this PC as its relay — whatever it is
    playing: a player that zaps through channels or records several at once
    is still one player, and the cap counts players."""
    __slots__ = ("ip", "sid", "name", "sids", "started", "last", "bytes", "refs",
                 "killed", "streams", "players")

    def __init__(self, ip: str, sid: int, name: str) -> None:
        self.ip = ip
        self.sid = sid                # the entry it asked for last
        self.name = name
        self.sids = {sid}             # every entry it asked for
        self.started = time.time()
        self.last = self.started
        self.bytes = 0
        self.refs = 0                 # relays running right now
        self.killed = False
        self.streams: List[Any] = []  # the provider answers those relays are reading
        self.players: List[Any] = []  # the player's connections those relays write to


def _close_now(sock: Any) -> None:
    """Close a socket another thread may be waiting on."""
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


def _cut(response: Any) -> None:
    """End the provider answer a relay is reading (``iptv.health.cut_response``)."""
    cut_response(response)


class _Rate:
    """At most ``RATE_PER_SECOND`` answers a second per asking address — and
    it remembers at most ``RATE_ADDRESSES`` addresses: past that, addresses
    that have gone quiet are forgotten, and if none has, a new address
    simply gets no answer (a flood of spoofed senders cannot grow this)."""

    def __init__(self) -> None:
        self._seen: Dict[str, Deque[float]] = {}
        self._lock = threading.Lock()

    def allow(self, ip: str) -> bool:
        now = time.monotonic()
        with self._lock:
            queue = self._seen.get(ip)
            if queue is None:
                if len(self._seen) >= RATE_ADDRESSES:
                    for key in [k for k, q in self._seen.items() if not q or now - q[-1] > 1.0]:
                        del self._seen[key]
                    if len(self._seen) >= RATE_ADDRESSES:
                        return False
                queue = self._seen[ip] = Deque()
            while queue and now - queue[0] > 1.0:
                queue.popleft()
            if len(queue) >= RATE_PER_SECOND:
                return False
            queue.append(now)
            return True


def local_addresses() -> List[str]:
    """This PC's IPv4 addresses a player could reach it on — the one the
    default route uses first."""
    found: List[str] = []

    def _add(ip: str) -> None:
        ip = (ip or "").split("%", 1)[0]
        if ip and ip not in found and not ip.startswith("0."):
            found.append(ip)

    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(("8.8.8.8", 53))          # no packet is sent
            _add(probe.getsockname()[0])
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            _add(info[4][0])
    except OSError:
        pass
    if not found:
        found.append("127.0.0.1")
    return found


class _Server(ThreadingHTTPServer):
    # A port already taken must fail here, not be shared silently: on
    # Windows SO_REUSEADDR lets two sockets bind the same port.
    allow_reuse_address = False
    daemon_threads = True

    def __init__(self, address: Tuple[str, int], handler: type, share: "ShareServer") -> None:
        self.share = share
        self._slots = threading.BoundedSemaphore(MAX_CONNECTIONS)
        self._by_ip: Dict[str, int] = {}
        self._count_lock = threading.Lock()
        super().__init__(address, handler)

    def server_bind(self) -> None:
        # HTTPServer.server_bind looks the bind address up in DNS first — and
        # this runs on the thread that started the server (the GUI's).
        socketserver.TCPServer.server_bind(self)
        self.server_name = "deepflux"
        self.server_port = self.server_address[1]

    def _count(self, ip: str, delta: int) -> bool:
        """Count a connection for its address; ``False`` when that address
        holds too many already."""
        with self._count_lock:
            held = self._by_ip.get(ip, 0)
            if delta > 0:
                if held >= PER_ADDRESS_CONNECTIONS:
                    return False
                self._by_ip[ip] = held + 1
                return True
            if held <= 1:
                self._by_ip.pop(ip, None)
            else:
                self._by_ip[ip] = held - 1
            return True

    def process_request(self, request: socket.socket, client_address: Any) -> None:
        # A bounded number of connections at once — in all, and per address:
        # a flood gets closed, not a thread each.
        ip = client_address[0]
        slot = self._slots.acquire(blocking=False)
        counted = slot and self._count(ip, 1)
        if not counted:
            if slot:
                self._slots.release()
            self.share._note_refusal()
            try:
                request.close()
            except OSError:
                pass
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._count(ip, -1)
            self._slots.release()
            raise

    def process_request_thread(self, request: socket.socket, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._count(client_address[0], -1)
            self._slots.release()

    def handle_error(self, request: socket.socket, client_address: Any) -> None:
        # A traceback could carry a provider address in an exception's
        # message — only the type is logged.
        import sys
        error = sys.exc_info()[1]
        logger.debug("sharing: %s while serving a player",
                     type(error).__name__ if error is not None else "error")


# -- discovery responders ------------------------------------------------------------

class _Responder(threading.Thread):
    """A daemon thread answering UDP datagrams until ``stop()`` closes its socket."""

    def __init__(self, name: str, share: "ShareServer") -> None:
        super().__init__(name=name, daemon=True)
        self._share = share
        self._sock: Optional[socket.socket] = None
        self._rate = _Rate()

    def _answer(self, data: bytes, addr: Tuple[str, int]) -> None:
        raise NotImplementedError

    def run(self) -> None:
        sock = self._sock
        while sock is not None:
            try:
                ready = select.select([sock], [], [], 0.5)[0]
            except (OSError, ValueError):
                break
            if not ready:
                if self._sock is None:
                    break
                continue
            try:
                data, addr = sock.recvfrom(4096)
            except OSError:
                if self._sock is None:
                    break
                continue            # e.g. a reset left over from an earlier reply
            try:
                self._answer(data, addr)
            except Exception as exc:
                logger.debug("sharing: %s while answering discovery", type(exc).__name__)

    def stop(self) -> None:
        sock, self._sock = self._sock, None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        if self.ident is not None:          # never started: nothing to wait for
            self.join(timeout=2.0)


def _udp_socket(host: str, port: int) -> socket.socket:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind((host, port))
    except OSError:
        sock.close()
        raise
    return sock


class _SsdpResponder(_Responder):

    def __init__(self, share: "ShareServer", host: str, port: int, multicast: bool) -> None:
        super().__init__("iptv-share-ssdp", share)
        sock = _udp_socket(host, port)
        if multicast:
            # Receiving the group's datagrams is what the join is for; a
            # failure to join only costs passive discovery (searches sent
            # to this address still arrive).
            try:
                sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP,
                                socket.inet_aton(SSDP_GROUP) + socket.inet_aton("0.0.0.0"))
                sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
            except OSError:
                logger.info("sharing: could not join the SSDP group")
        self._sock = sock

    def _answer(self, data: bytes, addr: Tuple[str, int]) -> None:
        if b"M-SEARCH" not in data[:64]:
            return
        want = ""
        for line in data[8:].split(b"\r\n"):
            name, _, value = line.partition(b":")
            if name.strip().upper() == b"ST":
                want = value.strip().decode("latin-1").lower()
        if not want:
            want = "ssdp:all"
        if want not in _SSDP_ANSWERED and not want.startswith("uuid:"):
            return
        share = self._share
        if not share.allows(addr[0]) or not self._rate.allow(addr[0]):
            return
        st = want if want in _SSDP_ANSWERED and want != "ssdp:all" else "upnp:rootdevice"
        reply = ("HTTP/1.1 200 OK\r\n"
                 "CACHE-CONTROL: max-age=1800\r\n"
                 f"DATE: {formatdate(usegmt=True)}\r\n"
                 "EXT:\r\n"
                 f"LOCATION: {share.base_url_for(addr[0])}/device.xml\r\n"
                 "SERVER: DeepFlux UPnP/1.0\r\n"
                 f"ST: {st}\r\n"
                 f"USN: uuid:{share.device_uuid}::{st}\r\n"
                 "BOOTID.UPNP.ORG: 1\r\n"
                 "CONFIGID.UPNP.ORG: 1\r\n"
                 "\r\n")
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as out:
            out.sendto(reply.encode("latin-1"), addr)

    def announce(self) -> None:
        """Tell the network once that the device is here, so players that
        keep a list from earlier announcements see it without searching."""
        sock = self._sock
        if sock is None or not self._share.multicast:
            return
        share = self._share
        share._addresses_done.wait(3)      # they are found off the GUI thread
        for round_no in range(2):
            if round_no:
                time.sleep(0.3)
            if self._sock is None or not share.running:
                return
            for ip in share.addresses:
                note = ("NOTIFY * HTTP/1.1\r\n"
                        f"HOST: {SSDP_GROUP}:{SSDP_PORT}\r\n"
                        "CACHE-CONTROL: max-age=1800\r\n"
                        f"LOCATION: http://{ip}:{share.port}/device.xml\r\n"
                        "NT: upnp:rootdevice\r\n"
                        "NTS: ssdp:alive\r\n"
                        "SERVER: DeepFlux UPnP/1.0\r\n"
                        f"USN: uuid:{share.device_uuid}::upnp:rootdevice\r\n"
                        "\r\n").encode("latin-1")
                try:
                    sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF,
                                    socket.inet_aton(ip))
                    sock.sendto(note, (SSDP_GROUP, SSDP_PORT))
                except OSError:
                    continue


class _HdhrResponder(_Responder):

    def __init__(self, share: "ShareServer", host: str, port: int) -> None:
        super().__init__("iptv-share-hdhr", share)
        sock = _udp_socket(host, port)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        except OSError:
            pass
        self._sock = sock

    def _answer(self, data: bytes, addr: Tuple[str, int]) -> None:
        parsed = hdhr_parse(data)
        if parsed is None or parsed[0] != _HDHR_DISCOVER_REQ:
            return
        share = self._share
        if not share.allows(addr[0]) or not self._rate.allow(addr[0]):
            return
        reply = hdhr_discovery_reply(
            share.device_number, share._settings.max_streams,
            share.base_url_for(addr[0]), share.device_hex.lower())
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as out:
            out.sendto(reply, addr)


# -- the HTTP surface -----------------------------------------------------------------

class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"     # one answer per connection: no chunking, no keep-alive
    server_version = "DeepFlux"
    sys_version = ""
    timeout = 30                      # a player that stops reading loses its relay

    def version_string(self) -> str:
        return "DeepFlux"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return          # request paths carry credentials and addresses: never logged

    def handle_one_request(self) -> None:
        # The request line must be in within a deadline, whatever the
        # player's pace: a connection dribbling bytes cannot hold a slot.
        self._head_timer = threading.Timer(HEAD_DEADLINE, _close_now, args=(self.connection,))
        self._head_timer.daemon = True
        self._head_timer.start()
        try:
            super().handle_one_request()
        finally:
            self._head_timer.cancel()

    def parse_request(self) -> bool:
        ok = super().parse_request()
        self._head_timer.cancel()      # the head is in: the answer may take as long as it takes
        return ok

    def end_headers(self) -> None:
        super().end_headers()
        self._answered = True

    @contextmanager
    def _deadline(self, seconds: float):
        """Close the connection if the block is not done in time."""
        timer = threading.Timer(seconds, _close_now, args=(self.connection,))
        timer.daemon = True
        timer.start()
        try:
            yield
        finally:
            timer.cancel()

    def _fail(self) -> None:
        """A plain 500 — unless part of an answer is already out: a second
        status line after that would only corrupt what the player got."""
        if getattr(self, "_answered", False):
            return
        self._headers_buffer = []      # a status line that was only buffered is dropped
        try:
            self._send(500, b"Server error", "text/plain")
        except OSError:
            pass

    # -- plumbing -----------------------------------------------------------
    def _share(self) -> "ShareServer":
        return self.server.share  # type: ignore[attr-defined]

    def _send(self, status: int, body: bytes, ctype: str,
              extra: Optional[Dict[str, str]] = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD" and body:
            self.wfile.write(body)

    def _json(self, document: Any, status: int = 200,
              extra: Optional[Dict[str, str]] = None) -> None:
        self._send(status, sc.compact_json(document).encode("utf-8"),
                   "application/json; charset=utf-8", extra)

    def _xml(self, text: str) -> None:
        self._send(200, text.encode("utf-8"), "application/xml; charset=utf-8")

    def _bytes(self, data: bytes) -> None:
        """A JSON document that is kept ready-made (no work per request)."""
        self._send(200, data, "application/json; charset=utf-8")

    def _refuse(self, status: int, retry_after: int = 0) -> None:
        extra = {"Retry-After": str(retry_after)} if retry_after else None
        self._send(status, b"", "text/plain", extra)

    def do_GET(self) -> None:  # noqa: N802
        self._handle()

    def do_HEAD(self) -> None:  # noqa: N802
        self._handle()

    def do_POST(self) -> None:  # noqa: N802
        self._handle()

    def _handle(self) -> None:
        try:
            self._route()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError,
                socket.timeout, TimeoutError):
            pass                # the player went away mid-answer
        except Exception as exc:
            logger.debug("sharing: %s while answering a request", type(exc).__name__)
            self._fail()

    def _query(self, name: str, default: str = "") -> str:
        values = self._qs.get(name) or [default]
        return values[0] if values else default

    # -- routing ----------------------------------------------------------------
    def _route(self) -> None:
        share = self._share()
        if not share.running:
            return
        ip = self.client_address[0]
        if not share.allows(ip):
            share._note_refusal()
            self._refuse(403)
            return
        if len(self.path) > MAX_URI:
            self._refuse(414)
            return
        if self.command == "POST":
            length = _int_or(self.headers.get("Content-Length"), 0)
            if length > MAX_BODY:
                self._refuse(413)
                return
            if length > 0:
                with self._deadline(BODY_DEADLINE):
                    self.rfile.read(length)
        parts = urlsplit(self.path)
        path = parts.path
        self._qs = parse_qs(parts.query, keep_blank_values=True)
        self._base = share.base_url_for(ip)

        # ---- HDHomeRun: no credentials in the protocol ----
        if path == "/device.xml":
            self._xml(share.device_xml(self._base))
        elif path == "/discover.json":
            self._json(share.discover(self._base))
        elif path == "/lineup.json":
            if not share.heavy_ok(ip, "lineup"):
                self._refuse(429, 2)
            else:
                self._bytes(share.lineup(share.catalog(), self._base))
        elif path == "/lineup_status.json":
            self._json(sc.lineup_status(len(share.catalog().live)))
        elif path in ("/lineup.post", "/lineup.post.json", "/lineup.html"):
            self._json([])
        elif path == "/epg.xml":
            self._guide(ip)
        elif path.startswith("/auto/v"):
            number, ext = _split_auto(path[len("/auto/v"):])
            self._stream(share.catalog().by_number.get(number), "live", ext)

        # ---- Xtream Codes: the sharing credentials ----
        elif path in ("/player_api.php", "/panel_api.php", "/get.php", "/xmltv.php"):
            self._xtream(path)
        elif path.startswith(("/live/", "/movie/", "/series/")):
            self._xtream_stream(path)
        elif path.startswith("/relay/"):
            self._relay(path)
        else:
            self._refuse(404)

    # ---- streams ----
    def _stream(self, entry: Optional[sc.Entry], kind: str, ext: str = "") -> None:
        """Hand ``entry`` to this player: a redirect, or a relay when the
        entry is one the TV could not play by itself."""
        share = self._share()
        if entry is None or entry.kind != _STREAM_KINDS[kind]:
            self._refuse(404)
            return
        if share.blocked_for(self.client_address[0]):
            self._refuse(429, BLOCK_SECONDS)
            return
        if not entry.proxied:
            # A redirect: nothing flows through this PC, so nothing to cap.
            target = _redirect_target(entry.url)
            if target is None:
                self._refuse(404)
                return
            share._note_handout()
            self.send_response(302)
            self.send_header("Location", target)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        try:
            session = share._admit(self.client_address[0], entry)
        except _Refused as refused:
            self._refuse(refused.status, refused.retry_after)
            return
        try:
            self._relay_of(session, entry, entry.url, ext or entry.ext)
        finally:
            share._release(session)

    def _xtream_stream(self, path: str) -> None:
        share = self._share()
        ip = self.client_address[0]
        m = _STREAM_RE.match(path)
        if m is None:
            self._refuse(404)
            return
        allowed, wait = share.login(ip, m.group(2), m.group(3))
        if not allowed:
            self._refuse(429 if wait else 401, wait)
            return
        entry = share.catalog().by_sid.get(_int_or(m.group(4), -1))
        self._stream(entry, m.group(1), m.group(5) or "")

    def _relay(self, path: str) -> None:
        share = self._share()
        ip = self.client_address[0]
        number, _, ext = path[len("/relay/"):].partition(".")
        target = share.relay_target(self._query("t"))
        if target is None or target[0].sid != _int_or(number, -1):
            share._note_refusal()
            self._refuse(403)
            return
        entry, url = target
        if share.blocked_for(ip):
            self._refuse(429, BLOCK_SECONDS)
            return
        try:
            session = share._admit(ip, entry)
        except _Refused as refused:
            self._refuse(refused.status, refused.retry_after)
            return
        try:
            self._relay_of(session, entry, url, ext)
        finally:
            share._release(session)

    def _open_upstream(self, url: str, entry: sc.Entry, playlist: bool) -> requests.Response:
        """The provider's answer to a request for ``url`` — redirects are
        followed by hand so that every hop is one a relay may fetch."""
        headers = {"User-Agent": RELAY_USER_AGENT, "Accept": "*/*",
                   "Accept-Encoding": "identity"}
        headers.update(entry.headers)
        byte_range = self.headers.get("Range") or ""
        if _RANGE_RE.match(byte_range) and not playlist:
            headers["Range"] = byte_range            # anything else (a folded header) is not passed on
        allow_private = source_allows_private(entry.source)
        current = url
        for hop in range(MAX_REDIRECTS + 1):
            if not relay_may_fetch(current, allow_private):
                logger.debug("sharing: a relay address was not fetched")
                raise _Upstream(403)
            try:
                with _no_library_chatter():
                    response = _fetch_upstream(current, headers)
            except requests.RequestException as exc:
                raise _Upstream(502) from exc
            if not allow_private and answered_from_private_network(response):
                # The name was resolved for the check and is resolved again
                # for the connection: what counts is who ACTUALLY answered
                # (the stream checker's rule — a name can answer public once
                # and from inside the user's network the next time).
                response.close()
                raise _Upstream(403)
            status = response.status_code
            if status in _REDIRECT_STATUSES:
                location = response.headers.get("Location", "")
                response.close()
                if not location:
                    raise _Upstream(502)
                current = urljoin(current, location)
                continue
            if status >= 400:
                response.close()
                raise _Upstream(status)
            return response
        raise _Upstream(502)              # too many redirects

    def _relay_of(self, session: _Session, entry: sc.Entry, url: str, ext: str) -> None:
        """Relay ``url`` for ``entry`` to this player: a playlist is
        rewritten to point its parts back at this server, anything else is
        piped through as it comes."""
        share = self._share()
        playlist = _safe_ext(ext) == "m3u8"
        if _safe_ext(ext) == "mpd":
            self._refuse(404)       # a DASH manifest names its own addresses: not something to hand on
            return
        try:
            response = self._open_upstream(url, entry, playlist)
        except _Upstream as upstream:
            self._refuse(502 if upstream.status >= 500 else upstream.status, 10)
            return
        with response:
            share._attach(session, response)
            if session.killed:
                return                  # stopped while the provider was answering
            share._watch(session, self.connection)
            try:
                chunks = response.iter_content(chunk_size=RELAY_CHUNK)
                first = next(_quiet(chunks), b"")
                ctype = (response.headers.get("Content-Type")
                         or "application/octet-stream").strip()
                if first.lstrip()[:7] == b"#EXTM3U" or "mpegurl" in ctype.lower():
                    self._send_playlist(session, entry, first, chunks, response.url)
                    return
                if "dash" in ctype.lower() or first.lstrip()[:4] == b"<MPD":
                    self._refuse(404)       # the same for a DASH manifest, whatever it is called
                    return
                self._pump(session, response, first, chunks, ctype)
            finally:
                share._unwatch(session, self.connection)
                share._detach(session, response)

    def _send_playlist(self, session: _Session, entry: sc.Entry, first: bytes,
                       chunks: Any, final_url: str) -> None:
        try:
            rest = bytearray(first)
            for chunk in chunks:
                rest += chunk
                if len(rest) > MAX_PLAYLIST_BYTES:
                    self._refuse(502)
                    return
        except (requests.RequestException, OSError, ValueError):
            self._refuse(502)       # a half-read playlist is no playlist
            return
        body = self._rewrite(bytes(rest), final_url, entry, session)
        if body is None:
            self._refuse(429, BLOCK_SECONDS)
            return
        self._send(200, body, "application/vnd.apple.mpegurl",
                   {"Cache-Control": "no-cache, no-store"})

    def _pump(self, session: _Session, response: requests.Response, first: bytes,
              chunks: Any, ctype: str) -> None:
        status = response.status_code
        self.send_response(status)
        self.send_header("Content-Type", ctype[:200])
        self.send_header("Accept-Ranges", "bytes")
        if response.headers.get("Content-Range"):
            self.send_header("Content-Range", response.headers["Content-Range"][:200])
        # The length is the provider's only when nothing is decoded on the way.
        encoding = (response.headers.get("Content-Encoding") or "").strip().lower()
        if (status == 200 and encoding in ("", "identity")
                and response.headers.get("Content-Length")):
            self.send_header("Content-Length", response.headers["Content-Length"][:20])
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        if self.command == "HEAD":
            return
        # The pump: every chunk checks whether the stream was stopped. The
        # provider hanging up (or being closed by a Stop) ends the stream;
        # the player asks again if it wants more.
        try:
            if first:
                self._write(session, first)
            for chunk in _quiet(chunks):
                self._write(session, chunk)
        except _Stopped:
            pass
        except OSError:
            pass            # the player went away

    def _write(self, session: _Session, chunk: bytes) -> None:
        if self._share().stopping or session.killed:
            raise _Stopped()
        if chunk:
            self.wfile.write(chunk)
            session.bytes += len(chunk)

    def _rewrite(self, body: bytes, final_url: str, entry: sc.Entry,
                 session: _Session) -> Optional[bytes]:
        """A playlist whose every address points at this server instead — as
        links only this server can read back, so only what it handed out is
        ever fetched."""
        share = self._share()
        if share.stopping or session.killed:
            return None

        def relay(target: str) -> str:
            absolute = urljoin(final_url, target.strip())
            return share.link_relay(absolute, entry,
                                     sc.extension_of(absolute) or "ts", self._base)

        out = []
        for line in body.decode("utf-8", "replace").splitlines():
            stripped = line.strip()
            if stripped.startswith("#"):
                line = _URI_ATTR_RE.sub(
                    lambda m: f"{m.group(1)}{relay(m.group(2))}{m.group(3)}", line)
            elif stripped:
                line = relay(stripped)
            out.append(line)
        return ("\n".join(out) + "\n").encode("utf-8")

    # ---- Xtream Codes ----
    def _xtream(self, path: str) -> None:
        share = self._share()
        ip = self.client_address[0]
        user, password = self._query("username"), self._query("password")
        allowed, wait = share.login(ip, user, password)
        if not allowed:
            extra = {"Cache-Control": "no-store"}
            if wait:
                extra["Retry-After"] = str(wait)
            self._json({"user_info": {"auth": 0}}, 429 if wait else 401, extra)
            return
        if path == "/xmltv.php":
            self._guide(ip)
        elif path == "/get.php":
            # Two documents exist: "ts" and "m3u8"; anything else is "ts".
            # (The value as sent used to name the document — a client could
            # ask for endless "new" ones and have each built and kept.)
            output = self._query("output", "ts")
            output = output if output in ("ts", "m3u8") else "ts"
            if not share.heavy_ok(ip, "get.php:" + output):      # another format is another document
                self._refuse(429, 2)
                return
            self._send(200, share.m3u(self._base, user, password, output),
                       "text/plain; charset=utf-8")
        else:
            self._player_api(ip, user, password)

    def _player_api(self, ip: str, user: str, password: str) -> None:
        share = self._share()
        action = self._query("action")
        if not action:
            self._json(share.login_document(self._base, user, password))
            return
        cat = share.catalog()
        if action in ("get_live_categories", "get_vod_categories", "get_series_categories"):
            entries = {"get_live_categories": cat.live, "get_vod_categories": cat.movies,
                       "get_series_categories": [f for f in cat.shows if f.episodes]}[action]
            data = share.cached(cat, action, lambda: sc.compact_json(
                sc.xtream_categories(entries)).encode("utf-8"))
        elif action in ("get_live_streams", "get_vod_streams", "get_series"):
            # The big lists: built once per catalog, and at most once in a
            # while to one address — a request only writes the bytes out.
            if not share.heavy_ok(ip, action):
                self._refuse(429, 2)
                return
            build = {"get_live_streams": sc.xtream_live, "get_vod_streams": sc.xtream_vod,
                     "get_series": sc.xtream_series}[action]
            data = share.cached(cat, action, lambda: sc.compact_json(build(cat)).encode("utf-8"))
        elif action in ("get_vod_info", "get_series_info"):
            entry = cat.by_sid.get(_int_or(self._query("vod_id") or self._query("series_id"), -1))
            kind = sc.KIND_MOVIE if action == "get_vod_info" else sc.KIND_SERIES
            if entry is None or entry.kind != kind:
                self._json({"error": "Unknown id"}, 404)
                return
            self._json(sc.xtream_vod_info(entry) if kind == sc.KIND_MOVIE
                       else sc.xtream_series_info(entry))
            return
        elif action in ("get_short_epg", "get_simple_data_table"):
            limit = max(1, min(7 * 24, _int_or(self._query("limit"), 24)))
            self._json(share.epg(self._query("stream_id"), limit))
            return
        else:
            self._json({"error": "Unknown action"}, 400)
            return
        self._bytes(data)

    def _guide(self, ip: str) -> None:
        data = self._share().guide()
        if data is None:
            self._refuse(503, 30)       # still being built: ask again
            return
        if not self._share().heavy_ok(ip, "guide"):
            self._refuse(429, 2)
            return
        self._send(200, data, "application/xml; charset=utf-8")


_LIB_LOCK = threading.Lock()
_LIB_DEPTH = 0                 # relays talking to a provider right now
_LIB_LEVEL: Optional[int] = None


@contextmanager
def _no_library_chatter():
    """urllib3 logs every request line at DEBUG — a provider's address (an
    Xtream one carries the account) would reach the log that way. Its DEBUG
    output stays off while a relay talks to a provider."""
    global _LIB_DEPTH, _LIB_LEVEL
    lib = logging.getLogger("urllib3")
    with _LIB_LOCK:
        if not _LIB_DEPTH:
            _LIB_LEVEL = lib.level
            lib.setLevel(logging.INFO)
        _LIB_DEPTH += 1
    try:
        yield
    finally:
        with _LIB_LOCK:
            _LIB_DEPTH -= 1
            if not _LIB_DEPTH and _LIB_LEVEL is not None:
                lib.setLevel(_LIB_LEVEL)


def _fetch_upstream(url: str, headers: Dict[str, str]) -> requests.Response:
    """One hop of a relay's request: straight from the provider, never
    through a proxy the system names (``health.DIRECT``) — a player connects
    the same way, and behind a local proxy every provider would answer from
    the proxy's own, private address. A certificate the system does not
    trust is tried once more without verifying it, as the stream checker
    does: the players play such streams. WHERE the request goes is decided
    by the caller, before every hop."""
    kw = dict(headers=headers, stream=True, timeout=(10, 10), allow_redirects=False,
              proxies=dict(DIRECT))
    try:
        return requests.get(url, **kw)
    except _SSLError:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")       # the library's own warning about this
            return requests.get(url, verify=False, **kw)


def _quiet(chunks: Any):
    """The provider's chunks until it fails, is closed or ends — a failure
    is simply the end of what this relay has to give."""
    while True:
        try:
            chunk = next(chunks)
        except StopIteration:
            return
        except (requests.RequestException, OSError, ValueError):
            return
        yield chunk


def _split_auto(rest: str) -> Tuple[str, str]:
    """``/auto/v<rest>``: the channel number and a stream extension if the
    player added one (``12``, ``2.1``, ``12.ts`` — a number may hold a dot
    of its own, so only known extensions are split off)."""
    head, dot, ext = rest.rpartition(".")
    if dot and _safe_ext(ext) in sc.KNOWN_EXTENSIONS:
        return head, ext.lower()
    return rest, ""


# -- the server -----------------------------------------------------------------------

class ShareServer:
    """The LAN sharing server of one Play tab: HTTP on one port, the two
    discovery answers, the stream relays and their sessions. One instance
    per app (``current()``); the settings page and the tab drive it through
    :meth:`apply` and :meth:`stop`."""

    def __init__(self, manager: Any) -> None:
        self._manager = manager
        self._settings = ShareSettings()
        self._lock = threading.RLock()
        self._cat_lock = threading.Lock()
        self._cat: Optional[sc.Catalog] = None
        self._cat_rebuilding = False
        self._xmltv: Optional[bytes] = None
        self._xmltv_at = 0.0
        self._xmltv_building = False
        self._httpd: Optional[_Server] = None
        self._thread: Optional[threading.Thread] = None
        self._ssdp: Optional[_SsdpResponder] = None
        self._hdhr: Optional[_HdhrResponder] = None
        self._house: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        self._sessions: Dict[str, _Session] = {}       # by player address
        self._blocked: Dict[str, float] = {}
        self._error = ""
        self._ssdp_state = ""
        self._hdhr_state = ""
        self._refused = 0
        self._handouts = 0
        self._addresses: List[str] = []
        self._addresses_done = threading.Event()
        self._local_for: Dict[str, str] = {}
        self._networks: Optional[List[IPv4Network]] = None
        self._serving = False
        self._random_device = ""
        self._relays: Dict[str, Tuple[int, str, float]] = {}  # link token -> (sid, address, expiry)
        self._relays_swept = 0.0
        self._failed: Dict[str, Deque[float]] = {}      # wrong logins per address
        self._heavy: Dict[Tuple[str, str], float] = {}  # when an address last had a big document

    # -- state the handlers read ------------------------------------------
    @property
    def running(self) -> bool:
        return self._httpd is not None

    @property
    def stopping(self) -> bool:
        return self._stop_event.is_set()

    @property
    def port(self) -> int:
        if self._httpd is not None:
            return self._httpd.server_address[1]
        return int(self._settings.port)

    @property
    def addresses(self) -> List[str]:
        return list(self._addresses)

    @property
    def device_hex(self) -> str:
        """The HDHomeRun device id: 8 hex digits, the same from one start to
        the next (media servers remember a tuner by it). It is a random
        number of this install's, kept in the config — and never a function
        of the sharing password, because this one is broadcast to the
        network. Without one it is drawn here, and lasts as long as the
        server does."""
        held = str(self._settings.device_id or "")
        if valid_device_id(held):
            return held.strip().upper()
        if not self._random_device:
            self._random_device = secrets.token_hex(4).upper()
        return self._random_device

    @property
    def device_number(self) -> int:
        return int(self.device_hex, 16)

    @property
    def device_uuid(self) -> str:
        return sc.device_uuid(self.device_hex)

    def allows(self, ip: str) -> bool:
        return network_allowed(ip, self._networks)

    def authorized(self, user: str, password: str) -> bool:
        return (bool(self._settings.username) and bool(self._settings.password)
                and _same(user, self._settings.username)
                and _same(password, self._settings.password))

    def login(self, ip: str, user: str, password: str) -> Tuple[bool, int]:
        """Whether the player at ``ip`` may use this login, and how long to
        wait when it may not. An address that keeps getting it wrong is
        refused without its next guess being looked at — a login chosen by
        the user (not made by the app) is worth protecting that way."""
        now = time.time()
        with self._lock:
            window = self._failed.get(ip)
            if window is not None:
                while window and window[0] < now - LOGIN_WINDOW:
                    window.popleft()
                if len(window) >= LOGIN_FAILURES:
                    return False, max(1, int(LOGIN_WINDOW - (now - window[0])))
        if self.authorized(user, password):
            with self._lock:
                self._failed.pop(ip, None)
            return True, 0
        with self._lock:
            if len(self._failed) >= RATE_ADDRESSES:
                for key in [k for k, q in self._failed.items() if not q or q[-1] < now - LOGIN_WINDOW]:
                    del self._failed[key]
            self._failed.setdefault(ip, Deque()).append(now)
        self._note_refusal()
        return False, 0

    def heavy_ok(self, ip: str, name: str) -> bool:
        """The big documents (the lists, the guide) go to one address at
        most once in ``HEAVY_INTERVAL``: sending them is the expensive part."""
        now = time.monotonic()
        with self._lock:
            last = self._heavy.get((ip, name))
            if len(self._heavy) >= RATE_ADDRESSES:
                for key in [k for k, at in self._heavy.items() if now - at > HEAVY_INTERVAL]:
                    del self._heavy[key]
            self._heavy[(ip, name)] = now
        return last is None or now - last >= HEAVY_INTERVAL

    def base_url_for(self, ip: str) -> str:
        """The server's address as THIS client must use it — the PC's own
        address on the network the client is on (a PC on several networks
        advertises the right one to each)."""
        return f"http://{self.local_ip_for(ip)}:{self.port}"

    def local_ip_for(self, ip: str) -> str:
        with self._lock:
            known = self._local_for.get(ip)
        if known:
            return known
        found = "127.0.0.1"
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
                probe.connect((ip, 9))            # no packet is sent
                found = probe.getsockname()[0]
        except OSError:
            pass
        with self._lock:
            if len(self._local_for) > 512:
                self._local_for.clear()
            self._local_for[ip] = found
        return found

    def blocked_for(self, ip: str) -> bool:
        with self._lock:
            until = self._blocked.get(ip)
            if until is not None and until < time.time():
                del self._blocked[ip]
                until = None
                session = self._sessions.get(ip)
                if session is not None and session.killed:
                    del self._sessions[ip]      # its refusal over, the player may start again
        return until is not None

    def _note_refusal(self) -> None:
        with self._lock:
            self._refused += 1

    def _note_handout(self) -> None:
        with self._lock:
            self._handouts += 1

    # -- sessions -----------------------------------------------------------
    def _admit(self, ip: str, entry: sc.Entry) -> _Session:
        """The session the player at ``ip`` plays ``entry`` in — or
        ``_Refused`` when the cap (players at once) is reached or that
        player was stopped."""
        with self._lock:
            now = time.time()
            session = self._sessions.get(ip)
            if session is None:
                active = sum(1 for other in self._sessions.values()
                             if not other.killed
                             and (other.refs or now - other.last < STREAM_GRACE))
                if active >= self._settings.max_streams:
                    raise _Refused(429, 30)
                session = _Session(ip, entry.sid, entry.name)
                self._sessions[ip] = session
            if session.killed:
                raise _Refused(429, BLOCK_SECONDS)
            session.sid, session.name = entry.sid, entry.name
            session.sids.add(entry.sid)
            session.last = now
            session.refs += 1
            return session

    def _release(self, session: _Session) -> None:
        with self._lock:
            session.refs = max(0, session.refs - 1)
            session.last = time.time()

    def active_streams(self) -> int:
        """How many streams are going through this PC right now (what the
        cap counts)."""
        return len(self.sessions())

    def sessions(self) -> List[Dict[str, Any]]:
        """The players this PC is relaying for right now (one row each: what
        the page lists and the cap counts)."""
        now = time.time()
        with self._lock:
            rows = [session for session in self._sessions.values() if not session.killed
                    and (session.refs or now - session.last < STREAM_GRACE)]
            return [{"ip": s.ip, "sid": s.sid, "name": s.name, "started": s.started,
                     "last": s.last, "bytes": s.bytes, "live": s.refs > 0}
                    for s in sorted(rows, key=lambda s: s.started)]

    def kill(self, ip: str, sid: int) -> bool:
        """Stop a player's streams and refuse that address for a while (a
        player would otherwise be back at once). ``sid`` is the entry the
        page listed for it — anything it asked for counts."""
        with self._lock:
            session = self._sessions.get(ip)
            if session is None or int(sid) not in session.sids:
                return False
            session.killed = True
            self._blocked[ip] = time.time() + BLOCK_SECONDS
            streams = list(session.streams)
            players = list(session.players)
        for sock in players:           # the player's stream ends now …
            _close_now(sock)
        for response in streams:       # … and each relay lets go of its provider
            try:
                _cut(response)
            except Exception:
                pass
        return True

    def _watch(self, session: _Session, sock: Any) -> None:
        with self._lock:
            session.players.append(sock)
            closed = session.killed
        if closed:
            _close_now(sock)

    def _unwatch(self, session: _Session, sock: Any) -> None:
        with self._lock:
            if sock in session.players:
                session.players.remove(sock)

    def _attach(self, session: _Session, response: Any) -> None:
        with self._lock:
            session.streams.append(response)
            closed = session.killed
        if closed:
            try:
                _cut(response)
            except Exception:
                pass

    def _detach(self, session: _Session, response: Any) -> None:
        with self._lock:
            if response in session.streams:
                session.streams.remove(response)

    def _purge(self) -> None:
        now = time.time()
        with self._lock:
            for key in [k for k, s in self._sessions.items()
                        if s.killed or (not s.refs and now - s.last > STREAM_GRACE)]:
                del self._sessions[key]
            for ip in [ip for ip, until in self._blocked.items() if until < now]:
                del self._blocked[ip]
            for ip in [ip for ip, q in self._failed.items() if not q or q[-1] < now - LOGIN_WINDOW]:
                del self._failed[ip]
            if now - self._relays_swept > 30.0:
                self._relays_swept = now
                self._sweep_relays(now)

    # -- relay links -------------------------------------------------------------
    def link_relay(self, url: str, entry: sc.Entry, ext: str, base: str) -> str:
        """A link to ``url`` that only this server can read back: a random
        token. The address itself never reaches the player (an Xtream one
        carries the account), and nothing about a link can be worked out
        from another one — by a player holding the sharing login included."""
        token = secrets.token_urlsafe(18)
        with self._lock:
            self._relays[token] = (entry.sid, url, time.time() + RELAY_LIFETIME)
            if len(self._relays) > RELAY_LINKS:
                self._sweep_relays(time.time())
                overflow = len(self._relays) - RELAY_LINKS
                if overflow > 0:          # everything still fresh: the oldest go first
                    for old in sorted(self._relays, key=lambda t: self._relays[t][2])[:overflow]:
                        del self._relays[old]
        return f"{base}/relay/{entry.sid}.{_safe_ext(ext) or 'bin'}?t={token}"

    def relay_target(self, token: str) -> Optional[Tuple[sc.Entry, str]]:
        """What a relay link stands for — ``(entry, address)`` — or ``None``
        for a link this server never made, one that expired, or one for an
        entry that is no longer sent through this PC."""
        with self._lock:
            held = self._relays.get(str(token or "")) if token else None
        if held is None or held[2] < time.time():
            return None
        entry = self.catalog().by_sid.get(held[0])
        if entry is None or not entry.proxied:
            return None
        return entry, held[1]

    def _sweep_relays(self, now: float) -> None:
        for token in [t for t, held in self._relays.items() if held[2] < now]:
            del self._relays[token]

    # -- documents ------------------------------------------------------------
    def catalog(self) -> sc.Catalog:
        """The Play tab's lists, indexed. Changed lists are re-indexed in the
        background (a first request builds on the spot). A catalog built for
        another proxy mode is worth nothing — the mode decides what is
        relayed — so it is dropped HERE, by the one reader that hands catalogs
        out, before anything is served from it."""
        with self._cat_lock:
            if self._cat is not None and self._cat.proxy_mode != self._settings.proxy_mode:
                self._cat = None
            if self._cat is None:
                self._cat = sc.build(self._manager, self._settings.proxy_mode)
            elif not sc.same_stamp(self._manager, self._cat):
                if not self._cat_rebuilding:
                    self._cat_rebuilding = True
                    threading.Thread(target=self._rebuild_catalog, daemon=True,
                                     name="iptv-share-catalog").start()
            return self._cat

    def _rebuild_catalog(self) -> None:
        """Index the lists again, off the request path. The lists or the mode
        may move on while it builds; ``catalog`` looks at what this left
        every time, so nothing built for what was left is ever served."""
        try:
            catalog = sc.build(self._manager, self._settings.proxy_mode)
            with self._cat_lock:
                self._cat = catalog
        except Exception as exc:
            logger.debug("sharing: %s while indexing the lists", type(exc).__name__)
        finally:
            self._cat_rebuilding = False

    def cached(self, cat: sc.Catalog, name: str, build: Callable[[], bytes]) -> bytes:
        """A document built from ``cat``, built once per catalog and kept
        as the bytes that go out. It lives on the catalog: a new one never
        serves the old one's documents, and a request only writes."""
        data = cat.documents.get(name)
        if data is None:
            data = build()
            cat.documents[name] = data
        return data

    def device_xml(self, base: str) -> str:
        return sc.device_xml(self._settings.friendly, base, self.device_hex)

    def discover(self, base: str) -> Dict[str, Any]:
        return sc.discover_json(self._settings.friendly, base, self.device_hex,
                                self._settings.max_streams)

    def lineup(self, cat: sc.Catalog, base: str) -> bytes:
        data = cat.lineups.get(base)
        if data is None:
            data = sc.compact_json(sc.hdhr_lineup(cat, base)).encode("utf-8")
            if len(cat.lineups) > 4:
                cat.lineups.clear()
            cat.lineups[base] = data
        return data

    def m3u(self, base: str, username: str, password: str, output: str) -> bytes:
        key = f"m3u|{base}|{username}|{password}|{output}"
        return self.cached(self.catalog(), key, lambda: sc.xtream_m3u(
            self.catalog(), base, username, password, output).encode("utf-8"))

    def login_document(self, base: str, username: str, password: str) -> Dict[str, Any]:
        host = urlsplit(base).hostname or "127.0.0.1"
        return sc.player_api_document(host, self.port, username, password,
                                      self._settings.max_streams,
                                      time.strftime("%Z") or "UTC")

    def epg(self, stream_id: str, hours: int) -> Dict[str, Any]:
        try:
            entry = self.catalog().by_sid.get(int(stream_id))
        except ValueError:
            entry = None
        if entry is None or entry.kind != sc.KIND_LIVE or not entry.epg_id:
            return {"epg_listings": []}
        now = time.time()
        rows = self._manager.cache.epg_programmes(
            entry.epg_id, now - 3600, now + 3600 * hours, XMLTV_ROWS)
        return sc.epg_listings(rows, entry.epg_id)

    def guide(self) -> Optional[bytes]:
        """The XMLTV guide as the bytes that go out, or ``None`` while it is
        still being built. A stale copy is served until the new one is ready."""
        if not self.running:
            return None
        if self._xmltv is None:
            self._build_guide_async()
            return None
        if time.time() - self._xmltv_at > XMLTV_MAX_AGE:
            self._build_guide_async()
        return self._xmltv

    def _build_guide_async(self) -> None:
        with self._lock:
            if self._xmltv_building:
                return
            self._xmltv_building = True
        threading.Thread(target=self._build_guide, daemon=True,
                         name="iptv-share-guide").start()

    def _build_guide(self) -> None:
        try:
            now = time.time()

            def lookup(entry: sc.Entry) -> List[Dict[str, Any]]:
                return self._manager.cache.epg_programmes(
                    entry.epg_id, now - 3600, now + XMLTV_HOURS * 3600, XMLTV_ROWS)

            data = sc.xmltv(self.catalog(), lookup, XMLTV_MAX_ROWS).encode("utf-8")
            with self._lock:
                self._xmltv = data
                self._xmltv_at = time.time()
        except Exception as exc:
            logger.debug("sharing: %s while building the guide", type(exc).__name__)
        finally:
            self._xmltv_building = False

    # -- lifecycle ---------------------------------------------------------------
    def apply(self, settings: ShareSettings) -> None:
        """Bring the server in line with ``settings``: start, restart to
        apply a change, or stop. Calling again with the same values does
        nothing."""
        if self.running and settings == self._settings:
            return
        self.stop("")
        with self._lock:
            self._settings = settings
            self._error = ""
        if not settings.enabled:
            return
        self.start(settings)

    def start(self, settings: ShareSettings) -> bool:
        """Listen for players. ``False`` (with :meth:`status` saying why)
        when the port cannot be taken."""
        if not settings.complete:
            with self._lock:
                self._settings = settings
                self._error = "credentials"
            return False
        self.stop("")
        try:
            networks = parse_networks(settings.networks)
        except ValueError:
            # A list that cannot be read narrows to the private networks —
            # never widens to "any". Said, not logged with its text.
            networks = [ip_network(n) for n in PRIVATE_NETWORKS]
            logger.warning("sharing: the allowed networks could not be read — "
                           "private networks only")
        with self._lock:
            self._settings = settings
            self._networks = networks
            self._random_device = ""
            self._addresses = [] if settings.host == "0.0.0.0" else [settings.host]
            self._addresses_done.clear()
            self._relays.clear()      # a link dies with the server that made it
            self._failed.clear()
            self._heavy.clear()
            self._stop_event.clear()
            self._error = ""
            self._ssdp_state = ""
            self._hdhr_state = ""
        try:
            self._httpd = _Server((settings.host, settings.port), _Handler, self)
        except OSError:
            self._httpd = None
            with self._lock:
                self._error = "port"
            logger.warning("sharing: port %d could not be opened", settings.port)
            return False
        server = self._httpd
        try:
            # This PC's addresses ask DNS — never on the thread that called (the GUI's).
            threading.Thread(target=self._resolve_addresses, daemon=True,
                             name="iptv-share-addresses").start()
            self._serving = False
            self._thread = threading.Thread(
                target=lambda: server.serve_forever(poll_interval=0.1),
                daemon=True, name="iptv-share-http")
            self._thread.start()
        except BaseException:           # could not start: nothing is left half-open
            self._thread = self._httpd = None
            self._addresses_done.set()
            self._stop_event.set()
            server.server_close()
            raise
        self._serving = True
        try:
            if settings.discovery:
                self._start_ssdp(settings)
                self._start_hdhr(settings)
            self._house = threading.Thread(target=self._housekeeping, daemon=True,
                                           name="iptv-share-house")
            self._house.start()
        except BaseException:           # a thread that could not start: nothing stays half-open
            self.stop("")
            raise
        logger.info("sharing: on, port %d", self.port)
        return True

    def _resolve_addresses(self) -> None:
        settings = self._settings
        found = local_addresses() if settings.host == "0.0.0.0" else [settings.host]
        with self._lock:
            if self._httpd is not None and self._settings == settings:
                self._addresses = found
        self._addresses_done.set()

    def discovery_ports(self) -> Dict[str, int]:
        """The UDP ports the two discovery answers listen on (0 = not listening)."""
        ports = {"ssdp": 0, "hdhr": 0}
        for name, responder in (("ssdp", self._ssdp), ("hdhr", self._hdhr)):
            sock = responder._sock if responder is not None else None
            if sock is not None:
                try:
                    ports[name] = sock.getsockname()[1]
                except OSError:
                    pass
        return ports

    def _start_ssdp(self, settings: ShareSettings) -> None:
        try:
            self._ssdp = _SsdpResponder(self, settings.host, settings.ssdp_port,
                                        settings.multicast)
        except OSError:
            self._ssdp = None
            with self._lock:
                self._ssdp_state = "port"
            logger.warning("sharing: SSDP port %d could not be opened", settings.ssdp_port)
            return
        self._ssdp.start()
        threading.Thread(target=self._ssdp.announce, daemon=True,
                         name="iptv-share-announce").start()

    def _start_hdhr(self, settings: ShareSettings) -> None:
        try:
            self._hdhr = _HdhrResponder(self, settings.host, settings.discover_port)
        except OSError:
            self._hdhr = None
            with self._lock:
                self._hdhr_state = "port"
            logger.warning("sharing: discovery port %d could not be opened",
                           settings.discover_port)
            return
        self._hdhr.start()

    @property
    def multicast(self) -> bool:
        return self._settings.multicast

    def _housekeeping(self) -> None:
        while not self._stop_event.wait(2.0):
            try:
                self._purge()
            except Exception as exc:
                logger.debug("sharing: %s in housekeeping", type(exc).__name__)

    def stop(self, why: str = "") -> None:
        """Stop listening — and end the relays at once: with the server off,
        nothing keeps being fetched from a provider and no player's
        connection stays open (a relay blocked on a slow provider would
        otherwise outlive the server that made it)."""
        self._stop_event.set()
        with self._lock:
            players, streams = [], []
            for session in self._sessions.values():
                session.killed = True
                players += list(session.players)
                streams += list(session.streams)
        for sock in players:           # the player's stream ends now …
            _close_now(sock)
        for response in streams:       # … and each relay lets go of its provider
            try:
                _cut(response)
            except Exception:
                pass
        for responder in (self._ssdp, self._hdhr):
            if responder is not None:
                responder.stop()
        self._ssdp = self._hdhr = None
        httpd, self._httpd = self._httpd, None
        if httpd is not None:
            if self._thread is not None and self._serving:
                httpd.shutdown()       # returns once the serve loop is out
            httpd.server_close()
        if (self._house is not None and self._house is not threading.current_thread()
                and self._house.ident is not None):
            self._house.join(timeout=2.0)
        self._thread = self._house = None
        self._serving = False
        with self._lock:
            self._sessions.clear()
            self._blocked.clear()
            self._local_for.clear()
            self._relays.clear()
            self._failed.clear()
            self._heavy.clear()
        if httpd is not None and not why:
            logger.info("sharing: off")

    def status(self) -> Dict[str, Any]:
        """What the settings page shows."""
        with self._lock:
            return {
                "running": self.running,
                "enabled": bool(self._settings.enabled),
                "port": self.port,
                "addresses": list(self._addresses),
                "error": self._error,
                "ssdp": self._ssdp_state,
                "hdhr": self._hdhr_state,
                "discovery": self._ssdp is not None or self._hdhr is not None,
                "refused": self._refused,
                "handouts": self._handouts,
                "active": len(self.sessions()),
                "max_streams": self._settings.max_streams,
                "entries": self._cat.total if self._cat is not None else 0,
                "username": self._settings.username,
                "proxy_mode": self._settings.proxy_mode,
            }


_current: Optional[ShareServer] = None
_current_lock = threading.Lock()


def current(manager: Any = None) -> Optional[ShareServer]:
    """The app's server — created on first use for ``manager``."""
    global _current
    with _current_lock:
        if _current is None and manager is not None:
            _current = ShareServer(manager)
        return _current


def apply_settings(config: Any, manager: Any) -> Dict[str, Any]:
    """Bring the app's server in line with the config; returns its status.
    With sharing off anything still listening from before stops."""
    settings = settings_from_config(config)
    if not settings.enabled:
        with _current_lock:
            server = _current
        if server is not None:
            server.apply(settings)
        return {"running": False, "enabled": False, "port": settings.port, "error": "",
                "addresses": [], "active": 0, "max_streams": settings.max_streams,
                "username": settings.username, "proxy_mode": settings.proxy_mode}
    server = current(manager)
    if server is None:
        return {"running": False, "enabled": True, "port": settings.port,
                "error": "manager"}
    server.apply(settings)
    return server.status()


def shutdown() -> None:
    """App exit: nothing may keep listening."""
    global _current
    with _current_lock:
        server, _current = _current, None
    if server is not None:
        server.stop("")
