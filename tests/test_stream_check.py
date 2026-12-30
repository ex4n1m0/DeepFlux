"""Stream and source health (iptv.health) and the manager's check run.

Everything here is offline: no request leaves the process (``requests.get``
is replaced, name resolution answers a public address, and real connects
are refused by an autouse fixture).
"""
from __future__ import annotations

import socket
import ssl
import threading
import time
import warnings
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest import mock

import pytest
import requests

from iptv import health
from iptv.cache import IPTVCache
from iptv.manager import IPTVManager
from iptv.models import Channel, Movie, Playlist, PlaylistSource, make_id

_PUBLIC = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]


@pytest.fixture(autouse=True)
def _offline():
    """A public answer for every name, and no real connect anywhere."""
    health._host_cache.clear()
    health._home_cache.clear()
    with mock.patch("socket.getaddrinfo", return_value=_PUBLIC), \
         mock.patch("socket.create_connection", side_effect=OSError("offline")), \
         mock.patch("socket.gethostbyname", side_effect=OSError("offline")):
        yield
    health._host_cache.clear()
    health._home_cache.clear()


class _Resp:
    def __init__(self, status=200, body=b"", ctype="application/octet-stream",
                 headers=None, chunks=None):
        self.status_code = status
        # The real header type: case-insensitive, like a server's answer.
        self.headers = requests.structures.CaseInsensitiveDict({"Content-Type": ctype})
        self.headers.update(headers or {})
        self._body = body
        self._chunks = chunks
        self.closed = False

    def iter_content(self, chunk_size):
        if self._chunks is not None:
            for c in self._chunks:
                yield c
        else:
            for i in range(0, len(self._body), chunk_size):
                yield self._body[i:i + chunk_size]

    def close(self):
        self.closed = True


def _ts(n=4):
    return b"\x47" + b"\x00" * 187 if n == 1 else (b"\x47" + b"\x00" * 187) * n


def _get_with(answers):
    """A ``requests.get`` replacement: answers map URL -> _Resp or exception.
    ``calls`` holds (url, headers) per request; ``get.options`` the keyword
    options each one was asked with."""
    calls = []
    options = []

    def _get(url, headers=None, **kw):
        calls.append((url, dict(headers or {})))
        options.append(kw)
        a = answers[url]
        if isinstance(a, Exception):
            raise a
        return a
    _get.options = options
    return _get, calls


# -- verdicts ---------------------------------------------------------------------

@pytest.mark.parametrize("resp, status, detail_part", [
    (_Resp(200, _ts(8)), health.OK, "MPEG-TS"),
    (_Resp(206, _ts(8)), health.OK, "MPEG-TS"),
    (_Resp(200, b""), health.EMPTY, "no data"),
    (_Resp(200, b"x" * 100), health.EMPTY, "only 100 bytes"),
    (_Resp(200, b"<html><body>Please wait</body></html>", "text/html"), health.BLOCKED, "web page"),
    (_Resp(200, b"  <!DOCTYPE html><html></html>"), health.BLOCKED, "web page"),
    (_Resp(403, b"<html>cf</html>", "text/html", {"cf-ray": "abc-LIS"}),
     health.BLOCKED, "Cloudflare"),
    (_Resp(503, b"<html>just a moment</html>", "text/html", {"CF-RAY": "x"}),
     health.BLOCKED, "Cloudflare"),
    (_Resp(401, b"", "text/plain"), health.AUTH, "refused"),
    (_Resp(403, b"", "text/plain"), health.AUTH, "refused"),
    (_Resp(407, b""), health.AUTH, ""),
    (_Resp(429, b"too many"), health.LIMIT, "another connection"),
    (_Resp(458, b""), health.LIMIT, ""),
    (_Resp(404, b"gone", "text/plain"), health.MISSING, "removed"),
    (_Resp(410, b""), health.MISSING, ""),
    (_Resp(502, b"", "text/plain"), health.HTTP, "HTTP 502"),
    (_Resp(200, b'{"error": "nope"}', "application/json"), health.BLOCKED, "JSON"),
    (_Resp(200, b'[{"error": "nope"}]', "text/plain"), health.BLOCKED, "JSON"),
    (_Resp(200, b"#EXTM3U\n#EXTINF:10,\n1.ts\n"), health.OK, "HLS playlist"),   # 27 bytes, still a playlist
    (_Resp(200, b"\x00\x00\x00\x18ftypisom" + b"\x00" * 400), health.OK, "MP4"),
    (_Resp(200, b"\x1a\x45\xdf\xa3" + b"\x00" * 400), health.OK, "Matroska"),
    # A DASH manifest is a stream's own document, not a web page — while an
    # error sent as XML keeps its error status.
    (_Resp(200, b'<?xml version="1.0"?><MPD xmlns="urn:mpeg:dash:schema:mpd:2011"></MPD>',
           "application/dash+xml"), health.OK, "DASH manifest"),
    (_Resp(200, b'<MPD type="static"></MPD>'), health.OK, "DASH manifest"),
    (_Resp(403, b"<Error><Code>AccessDenied</Code></Error>", "application/xml"),
     health.AUTH, "subscription"),
    (_Resp(200, b"<Error><Code>AccessDenied</Code></Error>" + b" " * 400, "application/xml"),
     health.BLOCKED, "web page"),
    # The player trusts the BYTES and ignores the header — the checker must
    # agree: a stream mislabeled with a web content type plays fine and must
    # not read "blocked" (2026-12-30).
    (_Resp(200, _ts(8), "text/html"), health.OK, "MPEG-TS"),
    (_Resp(200, b"#EXTM3U\n#EXTINF:10,\n1.ts\n", "text/html"), health.OK, "HLS playlist"),
    (_Resp(200, b"\x00\x00\x00\x18ftypisom" + b"\x00" * 400, "application/json"),
     health.OK, "MP4"),
    (_Resp(200, b"", "text/html"), health.EMPTY, "no data"),
    # And the reverse: a page served with a stream's content type is still a
    # page; JSON is judged by its bytes whatever the header says.
    (_Resp(200, b"<html>hi</html>", "video/mp2t"), health.BLOCKED, "web page"),
    (_Resp(200, b'{"error": "nope"}', "text/plain"), health.BLOCKED, "JSON"),
])
def test_verdict_from_what_the_server_sent(resp, status, detail_part):
    get, calls = _get_with({"http://s.example/x": resp})
    with mock.patch.object(health.requests, "get", side_effect=get):
        v = health.check_url("http://s.example/x")
    assert (v.status, v.http) == (status, resp.status_code)
    assert detail_part in v.detail
    assert resp.closed, "the connection is closed after the check"
    # The tester's own User-Agent goes out when nothing else says one.
    assert calls[0][1]["User-Agent"] == health.DEFAULT_USER_AGENT


@pytest.mark.parametrize("exc, detail", [
    (requests.exceptions.ConnectTimeout("ConnectTimeout: http://u:p@s.example/x"),
     "no answer in time"),
    (requests.exceptions.ReadTimeout("read timed out"), "no answer in time"),
    (requests.exceptions.SSLError("bad cert"), "TLS error"),
    (requests.exceptions.ConnectionError(
        "HTTPConnectionPool(host='s.example', port=80): Max retries exceeded "
        "with url: /live/USER/PASS/1.ts"), "connection failed"),
    (requests.exceptions.InvalidURL("Failed to parse: http://x"), "request failed (InvalidURL)"),
])
def test_a_failed_connection_is_dead_and_never_shows_the_address(exc, detail):
    get, _ = _get_with({"http://s.example/x": exc})
    with mock.patch.object(health.requests, "get", side_effect=get):
        v = health.check_url("http://s.example/x")
    assert v.status == health.DEAD and v.detail == detail
    assert "USER" not in v.detail and "PASS" not in v.detail and "http" not in v.detail


def test_connection_limit_is_not_a_verdict_on_the_channel():
    """"limit" (429/458) is what a check gets while a stream is playing on
    an account that caps connections — it must not mark the channel dead."""
    assert not health.Verdict(health.LIMIT).is_problem
    assert not health.Verdict(health.OK).is_problem
    assert not health.Verdict(health.SKIPPED).is_problem
    for s in (health.EMPTY, health.BLOCKED, health.AUTH, health.MISSING, health.HTTP, health.DEAD):
        assert health.Verdict(s).is_problem
    assert set(health.PROBLEM_STATUSES) == {
        health.EMPTY, health.BLOCKED, health.AUTH, health.MISSING, health.HTTP, health.DEAD}


# -- where a check may go ------------------------------------------------------------

def test_streams_that_are_not_http_are_never_opened():
    get, calls = _get_with({})
    with mock.patch.object(health.requests, "get", side_effect=get):
        for url in ("rtmp://s.example/live/x", "rtsp://s.example/x", "udp://@239.1.1.1:1234",
                    "file:///C:/videos/x.mkv", "C:\\videos\\x.mkv", "", "   ", None, 123):
            v = health.check_url(url)
            assert v.status == health.SKIPPED
    assert calls == []


def test_links_into_a_private_network_are_followed_only_for_a_home_playlist():
    """"allow_private" is decided once per source. Without it, an address
    inside the user's network — a literal or a name that resolves to one —
    is never contacted: a hostile playlist must not make the app knock on
    the user's own machines in bulk."""
    get, calls = _get_with({"http://10.0.0.5/cam.ts": _Resp(200, _ts(8)),
                            "http://cam.lan/cam.ts": _Resp(200, _ts(8)),
                            "http://s.example/x.ts": _Resp(200, _ts(8))})
    with mock.patch.object(health.requests, "get", side_effect=get):
        for url in ("http://10.0.0.5/cam.ts", "http://192.168.1.1/admin",
                    "http://127.0.0.1:8080/x", "http://[::1]/x", "http://localhost/x",
                    "http://cam.lan/cam.ts", "http://printer.local/x"):
            v = health.check_url(url)
            assert (v.status, v.detail) == (health.SKIPPED, "link into a private network"), url
        assert calls == []
        assert health.check_url("http://10.0.0.5/cam.ts", allow_private=True).status == health.OK
        assert health.check_url("http://s.example/x.ts").status == health.OK
    assert len(calls) == 2


def test_name_resolution_decides_and_is_cached():
    answers = {"nas.example": [(socket.AF_INET, 1, 6, "", ("192.168.0.2", 0))],
               "pub.example": _PUBLIC,
               "mix.example": _PUBLIC + [(socket.AF_INET, 1, 6, "", ("10.1.1.1", 0))]}
    with mock.patch("socket.getaddrinfo",
                    side_effect=lambda h, p, type=None: answers[h]) as gai:
        assert health.host_is_private("nas.example") is True
        assert health.host_is_private("nas.example") is True      # cached: one lookup
        assert gai.call_count == 1
        assert health.host_is_private("pub.example") is False
        assert health.host_is_private("mix.example") is True       # ANY private answer counts
        assert health.host_is_private("8.8.8.8") is False           # literal: no lookup
        assert health.host_is_private("fe80::1") is True
        assert health.host_is_private("") is True
    # A name that does not resolve is not "private" — the request runs and
    # the verdict says what really happened.
    health._host_cache.clear()
    with mock.patch("socket.getaddrinfo", side_effect=socket.gaierror("nope")):
        assert health.host_is_private("nx.example") is False


def test_every_redirect_hop_is_checked():
    loop = {"http://s.example/a": _Resp(302, headers={"Location": "http://s.example/b"}),
            "http://s.example/b": _Resp(302, headers={"Location": "http://s.example/a"})}
    get, _ = _get_with(loop)
    with mock.patch.object(health.requests, "get", side_effect=get):
        v = health.check_url("http://s.example/a")
    assert (v.status, v.detail) == (health.DEAD, "too many redirects")

    into_lan = {"http://s.example/a": _Resp(302, headers={"Location": "http://10.0.0.9/x"})}
    get, calls = _get_with(into_lan)
    with mock.patch.object(health.requests, "get", side_effect=get):
        v = health.check_url("http://s.example/a")
    assert (v.status, v.detail) == (health.SKIPPED, "link into a private network")
    assert [u for u, _ in calls] == ["http://s.example/a"], "the LAN hop was never requested"

    to_file = {"http://s.example/a": _Resp(301, headers={"Location": "file:///C:/Windows/win.ini"})}
    get, calls = _get_with(to_file)
    with mock.patch.object(health.requests, "get", side_effect=get):
        v = health.check_url("http://s.example/a")
    assert (v.status, v.detail) == (health.SKIPPED, "redirected to a non-web address")
    assert len(calls) == 1

    # A relative Location resolves against the address it came from.
    rel = {"http://s.example/live/a.m3u8": _Resp(302, headers={"Location": "/moved/b.m3u8"}),
           "http://s.example/moved/b.m3u8": _Resp(200, b"#EXTM3U\n")}
    get, calls = _get_with(rel)
    with mock.patch.object(health.requests, "get", side_effect=get):
        assert health.check_url("http://s.example/live/a.m3u8").status == health.OK
    assert [u for u, _ in calls] == ["http://s.example/live/a.m3u8",
                                     "http://s.example/moved/b.m3u8"]


def test_which_playlist_may_link_into_a_private_network():
    with mock.patch.object(health, "host_is_home", return_value=False):
        assert health.source_allows_private(PlaylistSource(
            id="a", name="a", kind="m3u_url", url="https://provider.example/list.m3u")) is False
        assert health.source_allows_private(PlaylistSource(
            id="b", name="b", kind="xtream", url="http://tv.example:8080")) is False
    with mock.patch.object(health, "host_is_home", return_value=True):
        assert health.source_allows_private(PlaylistSource(
            id="c", name="c", kind="m3u_url", url="http://192.168.1.10/list.m3u")) is True
        assert health.source_allows_private(PlaylistSource(
            id="d", name="d", kind="xtream", url="http://nas.lan:8080")) is True
    # … but a name that answers with a PUBLIC address as well is not a home
    # playlist, however many private addresses it also has.
    with mock.patch.object(health, "host_is_private", return_value=True):
        assert health.source_allows_private(PlaylistSource(
            id="g", name="g", kind="m3u_url", url="http://both.example/list.m3u")) is False
    # A file the user picked, or a folder, is the user's own list.
    assert health.source_allows_private(PlaylistSource(
        id="e", name="e", kind="m3u_file", url="C:/lists/mine.m3u")) is True
    assert health.source_allows_private(PlaylistSource(
        id="f", name="f", kind="local_folder", url="D:/media")) is True
    # … also when its path reads like an address (a network share's path as
    # the file dialog hands it): the KIND decides, not where it lies.
    with mock.patch.object(health, "host_is_home", return_value=False):
        assert health.source_allows_private(PlaylistSource(
            id="h", name="h", kind="m3u_file", url="//nas.example/list.m3u")) is True
    # No source, or one whose address says nothing, allows nothing private:
    # the old default for "no host" was to allow it.
    assert health.source_allows_private(None) is False
    assert health.source_allows_private(SimpleNamespace()) is False
    assert health.source_allows_private(PlaylistSource(id="i", name="i", url="")) is False
    get, calls = _get_with({})
    with mock.patch.object(health.requests, "get", side_effect=get):
        v = health.check_item(Channel(id="1", name="Cam", url="http://10.0.0.5/cam.ts"))
    assert (v.status, v.detail) == (health.SKIPPED, "link into a private network") and calls == []


def test_a_playlist_host_is_home_only_when_every_address_it_has_is_private():
    answers = {"nas.example": [(socket.AF_INET, 1, 6, "", ("192.168.0.2", 0)),
                               (socket.AF_INET, 1, 6, "", ("192.168.0.3", 0))],
               "mix.example": _PUBLIC + [(socket.AF_INET, 1, 6, "", ("10.1.1.1", 0))],
               "pub.example": _PUBLIC}
    with mock.patch("socket.getaddrinfo",
                    side_effect=lambda h, p, type=None: answers[h]) as gai:
        assert health.host_is_home("nas.example") is True
        assert health.host_is_home("nas.example") is True and gai.call_count == 1   # cached
        assert health.host_is_home("mix.example") is False      # one public answer disqualifies
        assert health.host_is_home("pub.example") is False
        assert gai.call_count == 3
    assert health.host_is_home("192.168.1.10") is True          # an address written as one: no lookup
    assert health.host_is_home("nas.lan") is True and health.host_is_home("localhost") is True
    assert health.host_is_home("") is False
    health._home_cache.clear()
    with mock.patch("socket.getaddrinfo", side_effect=socket.gaierror("nope")):
        assert health.host_is_home("nx.example") is False       # nothing to go by is not "home"


def test_the_address_that_actually_answers_is_what_counts():
    """The name is resolved for the check and again for the connection: a
    name that answers with a public address first and a private one after
    is caught by looking at WHO answered."""
    class _Sock:
        def __init__(self, peer):
            self.peer = peer

        def getpeername(self):
            return (self.peer, 443)

    class _Conn:
        def __init__(self, sock):
            self.sock = sock

    def _answered_by(peer):
        resp = _Resp(200, _ts(8))
        resp.raw = SimpleNamespace(_connection=_Conn(_Sock(peer)))
        return resp

    with mock.patch.object(health.requests, "get", return_value=_answered_by("10.0.0.5")) as get:
        v = health.check_url("http://s.example/x")       # the name itself resolves to a public address
    assert (v.status, v.detail) == (health.SKIPPED, "link into a private network")
    assert get.return_value.closed and get.return_value._body            # closed, nothing read
    with mock.patch.object(health.requests, "get", return_value=_answered_by("10.0.0.5")):
        assert health.check_url("http://s.example/x", allow_private=True).status == health.OK
    with mock.patch.object(health.requests, "get", return_value=_answered_by("93.184.216.34")):
        assert health.check_url("http://s.example/x").status == health.OK
    # A redirect answered from inside the network is not followed either.
    moved = _Resp(302, headers={"Location": "http://s.example/next"})
    moved.raw = SimpleNamespace(_connection=_Conn(_Sock("192.168.0.7")))
    with mock.patch.object(health.requests, "get", return_value=moved):
        v = health.check_url("http://s.example/x")
    assert (v.status, v.detail) == (health.SKIPPED, "link into a private network")
    # When it cannot be told who answered, the check made before the request stands.
    with mock.patch.object(health.requests, "get", return_value=_Resp(200, _ts(8))):
        assert health.check_url("http://s.example/x").status == health.OK


def test_a_trickling_server_cannot_hold_a_checker_worker():
    """A server that sends one byte at a time keeps every per-read timeout
    happy. Without a hard end to the probe it held a worker for hours — and
    three of them wedged the checker until restart. (The one test here that
    talks to a real server: on the loopback interface.)"""
    class _Trickle(BaseHTTPRequestHandler):
        def log_message(self, *args):
            return

        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "video/mp2t")
            self.send_header("Content-Length", "10000000")
            self.end_headers()
            stopped = self.server.stopped
            try:
                while not stopped.is_set():
                    self.wfile.write(b"\x47")
                    self.wfile.flush()
                    stopped.wait(0.02)
            except OSError:
                pass                                     # the checker shut its side

    httpd = _Server(("127.0.0.1", 0), _Trickle)
    threading.Thread(target=lambda: httpd.serve_forever(0.05), daemon=True).start()
    port = httpd.server_address[1]
    try:
        lookups = lambda host, *a, **k: [  # noqa: E731   this machine's address, nothing else
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]
        started = time.monotonic()
        with mock.patch("socket.getaddrinfo", side_effect=lookups), \
             mock.patch.object(health, "TOTAL_TIMEOUT", 1.0), \
             mock.patch.object(health, "READ_TIMEOUT", 5.0):
            v = health.check_url(f"http://127.0.0.1:{port}/live.ts", allow_private=True)
        assert time.monotonic() - started < 6
        assert (v.status, v.detail) == (health.DEAD, "no answer in time")
    finally:
        ended = httpd.stop()
    assert ended, "a handler of the test's server outlived its test"


def test_an_account_date_the_provider_garbled_cannot_crash_a_page():
    for raw in ("1e400", "inf", "-inf", "nan", None, 0, "", "tomorrow", ["2027"], {}):
        assert health.account_expiry_text({"exp_date": raw}) == "", raw
        assert health.account_days_left({"exp_date": raw}) is None, raw
    now = 1_800_000_000.0
    assert health.account_days_left({"exp_date": str(now + 3 * 86400 - 1)}, now) == 3
    assert health.account_days_left({"exp_date": 1.5e9 + 86400 * 5}, 1.5e9) == 5
    assert health.account_expiry_text({"exp_date": 1.5e9}) == time.strftime("%Y-%m-%d", time.localtime(1.5e9))
    assert health.account_expiry_text(None) == "" and health.account_days_left(None) is None


# -- bounds -------------------------------------------------------------------------

def test_an_endless_stream_is_read_only_up_to_the_cap_and_closed():
    def endless():
        while True:
            yield b"\x47" + b"\x00" * 16383
    resp = _Resp(200, chunks=endless())
    get, _ = _get_with({"http://s.example/live": resp})
    with mock.patch.object(health, "MAX_BYTES", 64 * 1024), \
         mock.patch.object(health.requests, "get", side_effect=get):
        v = health.check_url("http://s.example/live")
    assert v.status == health.OK
    assert v.bytes_read == 64 * 1024
    assert resp.closed


def test_an_error_answer_is_read_only_a_little():
    resp = _Resp(403, b"n" * 100_000, "text/plain")
    get, _ = _get_with({"http://s.example/x": resp})
    with mock.patch.object(health.requests, "get", side_effect=get):
        v = health.check_url("http://s.example/x")
    assert v.status == health.AUTH and v.bytes_read == health.ERROR_BODY_BYTES


def test_a_cancelled_check_says_so_and_opens_nothing():
    get, calls = _get_with({"http://s.example/x": _Resp(200, _ts())})
    with mock.patch.object(health.requests, "get", side_effect=get):
        v = health.check_url("http://s.example/x", is_cancelled=lambda: True)
    assert (v.status, v.detail) == (health.SKIPPED, "cancelled") and calls == []


def test_request_bounds_are_passed_to_the_transport():
    get, _ = _get_with({"http://s.example/x": _Resp(200, _ts())})
    with mock.patch.object(health.requests, "get", side_effect=get):
        health.check_url("http://s.example/x")
    assert get.options == [{"stream": True, "allow_redirects": False,
                            "timeout": (health.CONNECT_TIMEOUT, health.READ_TIMEOUT),
                            "proxies": {"http": None, "https": None}}]   # verified, and direct


# -- HLS, thorough ----------------------------------------------------------------------

def _hls(depth_ok=True):
    master = ("#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=800000\nlow.m3u8\n"
              "#EXT-X-STREAM-INF:BANDWIDTH=4000000\nhi.m3u8\n")
    media = "#EXTM3U\n#EXT-X-TARGETDURATION:10\n#EXTINF:10,\nseg0.ts\n#EXTINF:10,\nseg1.ts\n"
    return {"http://cdn.example/ch/master.m3u8": _Resp(200, master.encode()),
            "http://cdn.example/ch/hi.m3u8": _Resp(200, media.encode()),
            "http://cdn.example/ch/seg0.ts": _Resp(200, _ts(8) if depth_ok else b""),
            "http://cdn.example/ch/seg1.ts": _Resp(200, _ts(8)),
            "http://cdn.example/ch/low.m3u8": _Resp(200, media.encode())}


def test_shallow_check_reads_the_playlist_only():
    get, calls = _get_with(_hls())
    with mock.patch.object(health.requests, "get", side_effect=get):
        v = health.check_url("http://cdn.example/ch/master.m3u8")
    assert (v.status, v.detail) == (health.OK, "HLS playlist")
    assert [u for u, _ in calls] == ["http://cdn.example/ch/master.m3u8"]


def test_thorough_check_follows_to_the_first_segment():
    get, calls = _get_with(_hls())
    with mock.patch.object(health.requests, "get", side_effect=get):
        v = health.check_url("http://cdn.example/ch/master.m3u8", deep=True)
    assert (v.status, v.detail) == (health.OK, "segment: MPEG-TS stream")
    # The LAST variant of the master (commonly the top quality), then the first segment.
    assert [u for u, _ in calls] == ["http://cdn.example/ch/master.m3u8",
                                     "http://cdn.example/ch/hi.m3u8",
                                     "http://cdn.example/ch/seg0.ts"]

    answers = _hls(depth_ok=False)
    answers["http://cdn.example/ch/seg0.ts"] = _Resp(404, b"gone")
    get, _ = _get_with(answers)
    with mock.patch.object(health.requests, "get", side_effect=get):
        v = health.check_url("http://cdn.example/ch/master.m3u8", deep=True)
    assert (v.status, v.detail) == (health.MISSING, "segment: removed from the server")

    # A variant that answers with a web page, or with something that is no
    # playlist at all, is reported for what it is.
    answers = _hls()
    answers["http://cdn.example/ch/hi.m3u8"] = _Resp(200, b"<html>login</html>", "text/html")
    get, _ = _get_with(answers)
    with mock.patch.object(health.requests, "get", side_effect=get):
        v = health.check_url("http://cdn.example/ch/master.m3u8", deep=True)
    assert (v.status, v.detail) == (health.BLOCKED, "variant playlist: web page instead of a stream")
    answers["http://cdn.example/ch/hi.m3u8"] = _Resp(200, _ts(8))
    get, _ = _get_with(answers)
    with mock.patch.object(health.requests, "get", side_effect=get):
        v = health.check_url("http://cdn.example/ch/master.m3u8", deep=True)
    assert (v.status, v.detail) == (health.EMPTY, "variant playlist is not a playlist")

    # The segment hop is bound by the same network rule as the first one.
    answers = _hls()
    answers["http://cdn.example/ch/seg0.ts"] = _Resp(302, headers={"Location": "http://10.9.9.9/s"})
    get, calls = _get_with(answers)
    with mock.patch.object(health.requests, "get", side_effect=get):
        v = health.check_url("http://cdn.example/ch/master.m3u8", deep=True)
    assert v.status == health.SKIPPED and "private network" in v.detail
    assert "http://10.9.9.9/s" not in [u for u, _ in calls]

    # The variant's and the segment's OWN addresses go by the same rules:
    # one inside the user's network, or not a web address at all, is never
    # requested (only the probe looks at these — nothing screens them first).
    master = "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=4000000\nhi.m3u8\n"
    answers = {"http://cdn.example/ch/master.m3u8": _Resp(200, master.encode()),
               "http://cdn.example/ch/hi.m3u8": _Resp(
                   200, b"#EXTM3U\n#EXTINF:10,\nhttp://10.0.0.5/s0.ts\n"),
               "http://10.0.0.5/s0.ts": _Resp(200, _ts(8))}
    get, calls = _get_with(answers)
    with mock.patch.object(health.requests, "get", side_effect=get):
        v = health.check_url("http://cdn.example/ch/master.m3u8", deep=True)
    assert (v.status, v.detail) == (health.SKIPPED, "segment: link into a private network")
    assert "http://10.0.0.5/s0.ts" not in [u for u, _ in calls]

    answers = {"http://cdn.example/ch/master.m3u8": _Resp(
                   200, b"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1\nrtsp://cam.example/live\n"),
               "rtsp://cam.example/live": _Resp(200, _ts(8))}
    get, calls = _get_with(answers)
    with mock.patch.object(health.requests, "get", side_effect=get):
        v = health.check_url("http://cdn.example/ch/master.m3u8", deep=True)
    assert v.status == health.SKIPPED and v.detail.startswith("variant playlist: ")
    assert "rtsp://cam.example/live" not in [u for u, _ in calls]


def test_the_whole_check_ends_at_its_deadline_between_redirects_too():
    """Every hop has its own timeouts; without an eye on the whole check, a
    chain of slow redirects could hold a worker for several times its limit."""
    clock = SimpleNamespace(now=0.0)
    answers = {"http://s.example/a": _Resp(302, headers={"Location": "http://s.example/b"}),
               "http://s.example/b": _Resp(302, headers={"Location": "http://s.example/a"})}
    calls = []

    def _get(url, headers=None, **kw):
        calls.append(url)
        clock.now += 13.0                 # every hop takes thirteen seconds of the check's twenty-five
        return answers[url]
    with mock.patch.object(health.requests, "get", side_effect=_get), \
         mock.patch.object(health, "time", SimpleNamespace(monotonic=lambda: clock.now)):
        v = health.check_url("http://s.example/a")
    assert (v.status, v.detail) == (health.DEAD, "no answer in time")
    assert calls == ["http://s.example/a", "http://s.example/b"]     # the third hop never began


# -- what a check sees: slow streams, proxies, certificates --------------------------
# (Real requests to real servers on the loopback interface: these are about how
# the library connects, which no stand-in for it can show.)

class _Server(ThreadingHTTPServer):
    """A loopback server whose handlers end when their test does. ``stop()``
    tells every handler to stop and waits until each one is gone: nothing
    of a test may still be asleep in time.sleep() when the interpreter
    shuts down — ONE daemon thread left that way made the whole process
    abort at exit on Windows (measured 2026-12-27; with a thread like that
    the unchanged code aborted too)."""
    daemon_threads = True

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.stopped = threading.Event()
        self._handlers = []
        self._handlers_lock = threading.Lock()

    def process_request(self, request, client_address):
        thread = threading.Thread(target=self.process_request_thread,
                                  args=(request, client_address), daemon=True)
        with self._handlers_lock:
            self._handlers.append(thread)
        thread.start()

    def stop(self) -> bool:
        """Stop serving, end the handlers and wait for them — False when one
        is still alive five seconds later."""
        self.stopped.set()
        self.shutdown()
        self.server_close()
        with self._handlers_lock:
            handlers = list(self._handlers)
        for thread in handlers:
            thread.join(timeout=5.0)
        return not any(thread.is_alive() for thread in handlers)


@contextmanager
def _served(handler):
    """A loopback HTTP server for as long as the block runs; yields its port."""
    httpd = _Server(("127.0.0.1", 0), handler)
    threading.Thread(target=lambda: httpd.serve_forever(0.05), daemon=True).start()
    try:
        yield httpd.server_address[1]
    finally:
        ended = httpd.stop()
    assert ended, "a handler of the test's server outlived its test"


def _loopback():
    """Name resolution for a real request to this machine's server (the
    autouse fixture answers every name with a public address). A loopback
    name is this machine AT THE PORT THAT WAS ASKED FOR — a proxy's port
    included, or a stand-in for a proxy would quietly be the server itself."""
    def lookups(host, asked, *a, **k):
        if str(host) in ("127.0.0.1", "localhost"):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", int(asked)))]
        return _PUBLIC
    return mock.patch("socket.getaddrinfo", side_effect=lookups)


class _Stream(BaseHTTPRequestHandler):
    """An endless stream of TS packets at a low bitrate — about 9 KB/s, a
    72 kbps radio — paced by the clock, so it is the same on every machine."""
    INTERVAL = 0.02      # seconds between packets

    def log_message(self, *args):
        return

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "video/mp2t")
        self.end_headers()
        started, n = time.monotonic(), 0
        stopped = self.server.stopped
        try:
            while not stopped.is_set():
                wait = started + n * self.INTERVAL - time.monotonic()
                if wait > 0:
                    stopped.wait(wait)             # ends at once when the test does
                self.wfile.write(_ts(1))
                self.wfile.flush()
                n += 1
        except OSError:
            pass                                     # the checker shut its side


def test_a_slow_stream_is_alive_not_dead():
    """A check reads for a while and judges what came. A low-bitrate stream
    keeps sending the whole time but never fills a big read inside the check's
    window — that was "no answer in time", DEAD, for a channel that plays."""
    with _served(_Stream) as port, _loopback(), \
         mock.patch.object(health, "TOTAL_TIMEOUT", 1.0):
        started = time.monotonic()
        v = health.check_url(f"http://127.0.0.1:{port}/radio.ts", allow_private=True)
        took = time.monotonic() - started
    assert took < 5
    assert (v.status, v.detail) == (health.OK, "MPEG-TS stream")
    assert health.MIN_DATA_BYTES <= v.bytes_read < health.MAX_BYTES


class _BurstThenSilence(BaseHTTPRequestHandler):
    """One piece of stream data at once, then nothing — a server that is
    breaking up."""

    def log_message(self, *args):
        return

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "video/mp2t")
        self.end_headers()
        try:
            self.wfile.write(_ts(40))            # 7.5 KB of real stream data …
            self.wfile.flush()
            self.server.stopped.wait(30)         # … and then nothing at all
        except OSError:
            pass                                  # the checker shut its side


def test_a_stream_that_went_quiet_is_dead_as_it_always_was():
    """The other side of the rule above: data that came once and then stopped
    is not a stream that plays. Alive means a piece arrived shortly before
    the check's end — not merely that something arrived sometime."""
    with _served(_BurstThenSilence) as port, _loopback(), \
         mock.patch.object(health, "STALL_SECONDS", 0.3):
        v = health._classify(health.probe(f"http://127.0.0.1:{port}/live.ts",
                                          allow_private=True, total=1.0))
    assert (v.status, v.detail) == (health.DEAD, "no answer in time")
    assert v.bytes_read >= health.MIN_DATA_BYTES    # data did come — once


@contextmanager
def _stand_in_proxy():
    """A listener that accepts every connection, notes it and hangs up —
    where a proxy the system names would be. (A closed port is no good here:
    the test's own server can be handed the very port that was just freed.)"""
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(8)
    asked = []

    def _accept():
        while True:
            try:
                conn, _ = srv.accept()
            except OSError:
                return
            asked.append(conn.getpeername())
            conn.close()
    threading.Thread(target=_accept, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{srv.getsockname()[1]}", asked
    finally:
        srv.close()


def test_a_proxy_the_system_names_is_not_between_the_check_and_the_stream():
    """The player connects straight to the provider. A check that went through
    a proxy would see every provider answer from the proxy's own address — a
    private one — and read every stream as "a link into a private network"
    (and refuse every relay of the sharing server)."""
    with _stand_in_proxy() as (proxy, asked), _served(_Stream) as port, _loopback(), \
         mock.patch("requests.sessions.get_environ_proxies",
                    lambda url, no_proxy=None: {"http": proxy, "https": proxy}):
        v = health.check_url(f"http://127.0.0.1:{port}/live.ts", allow_private=True)
    assert asked == [], "the check asked the proxy"
    assert (v.status, v.detail) == (health.OK, "MPEG-TS stream")


def test_a_certificate_the_system_does_not_trust_does_not_make_a_stream_dead():
    """With a stand-in for the transport: the first request is verified, the
    second — only after a certificate failure — is not; any other failure is
    not retried; and what a hop was verified as is kept across a redirect."""
    seen = []

    class _Transport:
        @staticmethod
        def get(url, headers=None, **kw):
            seen.append(kw)
            if kw.get("verify", True):
                raise requests.exceptions.SSLError("CERTIFICATE_VERIFY_FAILED")
            return _Resp(200, _ts(8))

    with mock.patch.object(health.requests, "get", side_effect=_Transport.get):
        v = health.check_url("https://s.example/x")
    assert (v.status, v.detail) == (health.OK, "MPEG-TS stream (certificate not trusted)")
    assert [kw.get("verify", True) for kw in seen] == [True, False]
    assert all(kw["proxies"] == {"http": None, "https": None} for kw in seen)

    # Nothing else is tried twice.
    for exc in (requests.exceptions.ConnectTimeout("slow"), requests.exceptions.ConnectionError("down")):
        get, calls = _get_with({"http://s.example/x": exc})
        with mock.patch.object(health.requests, "get", side_effect=get):
            assert health.check_url("http://s.example/x").status == health.DEAD
        assert len(calls) == 1, exc

    hop = {"https://s.example/a": _Resp(302, headers={"Location": "https://s.example/b"}),
           "https://s.example/b": _Resp(200, _ts(8))}
    order = []

    class _Redirect:
        @staticmethod
        def get(url, headers=None, **kw):
            order.append((url, kw.get("verify", True)))
            if url.endswith("/a") and kw.get("verify", True):
                raise requests.exceptions.SSLError("CERTIFICATE_VERIFY_FAILED")
            return hop[url]
    with mock.patch.object(health.requests, "get", side_effect=_Redirect.get):
        v = health.check_url("https://s.example/a")
    assert (v.status, v.detail) == (health.OK, "MPEG-TS stream (certificate not trusted)")
    assert order == [("https://s.example/a", True), ("https://s.example/a", False),
                     ("https://s.example/b", True)]


def test_an_untrusted_certificate_against_a_real_server(tmp_path):
    """The same with the real library and a real server on this machine whose
    certificate nothing trusts — and the library's own warning about the
    unverified retry stays inside the check."""
    x509 = pytest.importorskip("cryptography.x509")
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.now(timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(days=1)).not_valid_after(now + timedelta(days=1))
            .sign(key, hashes.SHA256()))
    cert_file, key_file = tmp_path / "cert.pem", tmp_path / "key.pem"
    cert_file.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_file.write_bytes(key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption()))

    class _Once(_Stream):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "video/mp2t")
            self.send_header("Content-Length", "4096")
            self.end_headers()
            self.wfile.write(_ts(21) + b"\x00" * (4096 - 188 * 21))

    httpd = _Server(("127.0.0.1", 0), _Once)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(str(cert_file), str(key_file))
    httpd.socket = tls.wrap_socket(httpd.socket, server_side=True)
    threading.Thread(target=lambda: httpd.serve_forever(0.05), daemon=True).start()
    port = httpd.server_address[1]
    try:
        with _loopback(), warnings.catch_warnings(record=True) as emitted:
            warnings.simplefilter("always")
            v = health.check_url(f"https://127.0.0.1:{port}/live.ts", allow_private=True)
        assert (v.status, v.detail) == (health.OK, "MPEG-TS stream (certificate not trusted)")
        assert v.bytes_read == 4096
        assert [w.category.__name__ for w in emitted] == []
    finally:
        ended = httpd.stop()
    assert ended, "a handler of the test's server outlived its test"


def test_a_media_playlist_with_no_segments():
    answers = {"http://cdn.example/ch/m.m3u8": _Resp(200, b"#EXTM3U\n#EXT-X-TARGETDURATION:10\n")}
    get, _ = _get_with(answers)
    with mock.patch.object(health.requests, "get", side_effect=get):
        v = health.check_url("http://cdn.example/ch/m.m3u8", deep=True)
    assert (v.status, v.detail) == (health.EMPTY, "HLS playlist lists no segments")


# -- headers ------------------------------------------------------------------------------

def test_the_check_sends_what_the_player_would_send():
    source = PlaylistSource(id="s", name="s", kind="m3u_url", url="http://s.example/p.m3u",
                            user_agent="SourceUA/1", referer="http://s.example/")
    plain = Channel(id="s::1", name="A", url="http://s.example/a.ts")
    own = Channel(id="s::2", name="B", url="http://s.example/b.ts",
                  extra={"extvlcopt": ["http-user-agent=EntryUA/2", "http-referrer=http://r.example/"]})
    extra = Channel(id="s::3", name="C", url="http://s.example/c.ts",
                    extra={"headers": {"Cookie": "sid=1", "User-Agent": "ExtraUA/3"}})
    get, calls = _get_with({c.url: _Resp(200, _ts(4)) for c in (plain, own, extra)})
    with mock.patch.object(health.requests, "get", side_effect=get):
        for c in (plain, own, extra):
            assert health.check_item(c, source).status == health.OK
    sent = {url: h for url, h in calls}
    assert sent["http://s.example/a.ts"]["User-Agent"] == "SourceUA/1"
    assert sent["http://s.example/a.ts"]["Referer"] == "http://s.example/"
    assert sent["http://s.example/b.ts"]["User-Agent"] == "EntryUA/2"      # the entry wins
    assert sent["http://s.example/b.ts"]["Referer"] == "http://r.example/"
    assert sent["http://s.example/c.ts"]["User-Agent"] == "ExtraUA/3"      # passed headers win
    assert sent["http://s.example/c.ts"]["Cookie"] == "sid=1"
    # …and with no source at all the tester's own User-Agent goes out.
    with mock.patch.object(health.requests, "get", side_effect=get):
        health.check_item(plain)
    assert calls[-1][1]["User-Agent"] == health.DEFAULT_USER_AGENT


# -- server reachability and the account --------------------------------------------------

def test_host_report_measures_connect_times_and_failures():
    clock = {"t": 0.0}
    times = iter([0.020, 0.030, 0.010])

    class _Sock:
        def close(self):
            pass

    def _connect(addr, timeout=None):
        clock["t"] += next(times)
        if addr != ("s.example", 8080):
            raise OSError("refused")
        return _Sock()
    with mock.patch("socket.create_connection", side_effect=_connect), \
         mock.patch.object(health.time, "monotonic", side_effect=lambda: clock["t"]):
        r = health.host_report("http://s.example:8080/x", attempts=3)
    assert (r.host, r.port, r.attempts, r.failures) == ("s.example", 8080, 3, 0)
    assert r.reachable and r.min_ms == 10 and r.max_ms == 30 and r.avg_ms == 20
    assert r.jitter_ms == 8            # sqrt(((20-20)^2 + (30-20)^2 + (10-20)^2) / 3)
    assert r.as_dict()["failures"] == 0

    # Nothing answers: failures are counted as connect failures — this is
    # not called "packet loss".
    with mock.patch("socket.create_connection", side_effect=socket.timeout("t")):
        r = health.host_report("https://s.example/x", attempts=4)
    assert (r.port, r.attempts, r.failures, r.reachable) == (443, 4, 4, False)
    assert r.jitter_ms is None
    assert health.host_report("").attempts == 0


def test_account_summary_keeps_facts_and_never_credentials():
    info = {"user_info": {"username": "bob", "password": "hunter2", "auth": 1,
                          "status": "Active", "exp_date": "1800000000",
                          "is_trial": "0", "active_cons": "1", "max_connections": "3",
                          "created_at": "1600000000", "message": "welcome"},
            "server_info": {"url": "http://x", "port": "8080"}}
    acct = health.account_summary(info)
    assert acct == {"status": "Active", "exp_date": "1800000000", "is_trial": "0",
                    "active_cons": "1", "max_connections": "3", "created_at": "1600000000"}
    assert "hunter2" not in str(acct) and "bob" not in str(acct)
    assert health.account_summary(None) == {} and health.account_summary({"user_info": "x"}) == {}
    assert health.account_summary({"user_info": {"status": "S" * 500}}) == {
        "status": "S" * 64}
    assert health.account_expiry_text(acct) == time.strftime("%Y-%m-%d", time.localtime(1800000000))
    assert health.account_expiry_text({"exp_date": "0"}) == ""
    assert health.account_expiry_text({"exp_date": "soon"}) == ""
    assert health.account_expiry_text(None) == ""
    # Rounded UP: 2.5 days left is "in 3 days" until it is under 2.
    assert health.account_days_left(acct, now=1800000000 - 2.5 * 86400) == 3
    assert health.account_days_left(acct, now=1800000000 - 3 * 86400) == 3
    assert health.account_days_left(acct, now=1800000000 - 3 * 86400 - 1) == 4
    assert health.account_days_left(acct, now=1800000000 + 10) == 0   # just expired
    assert health.account_days_left({"exp_date": "junk"}) is None
    assert health.account_days_left(None) is None


def test_sample_is_stable_for_a_seed_and_bounded():
    items = list(range(1000))
    a = health.sample_items(items, 50, "s1:20261227:live")
    b = health.sample_items(items, 50, "s1:20261227:live")
    c = health.sample_items(items, 50, "s1:20261228:live")
    assert a == b and a != c and len(set(a)) == 50
    assert health.sample_items(items, 0, "x") == []
    assert health.sample_items([1, 2], 50, "x") == [1, 2]
    assert health.sample_items([], 50, "x") == []


# -- cache -----------------------------------------------------------------------------------

def test_stream_health_cache_roundtrip(tmp_path):
    c = IPTVCache(str(tmp_path))
    try:
        assert c.load_stream_health() == []
        rows = [("s", "s::a", health.DEAD, None, 0, "no answer in time", 1000.0),
                ("s", "s::b", health.OK, 200, 120, "MPEG-TS stream", 1001.0),
                ("t", "t::c", health.OK, 200, 90, "HLS playlist", 1002.0)]
        c.save_stream_health(rows)
        c.save_stream_health([])                       # nothing to write is not an error
        c.save_stream_health([("s", "s::a", health.OK, 200, 80, "MPEG-TS stream", 1003.0)])
        got = {(r["source_id"], r["item_id"]): r for r in c.load_stream_health()}
        assert len(got) == 3
        assert (got[("s", "s::a")]["status"], got[("s", "s::a")]["checked_at"]) == (health.OK, 1003.0)
        assert got[("t", "t::c")]["http"] == 200 and got[("t", "t::c")]["latency_ms"] == 90
        assert c.clear_stream_health("nowhere") == 0
        assert c.clear_stream_health("s") == 2
        assert [r["source_id"] for r in c.load_stream_health()] == ["t"]
        c.clear_all()
        assert c.load_stream_health() == []
    finally:
        c.close()


# -- the manager's check run ----------------------------------------------------------------

def _manager_with(tmp_path, channels=6, movies=2):
    src = PlaylistSource(id="s", name="S", kind="m3u_url", url="http://s.example/p.m3u")
    mgr = IPTVManager(sources=[src], data_dir=str(tmp_path))
    pl = Playlist(source_id="s")
    for i in range(channels):
        pl.channels.append(Channel(id=make_id("s", f"c{i}"), name=f"Chan {i}",
                                   url=f"http://s.example/live/{i}.ts", group="News"))
    for i in range(movies):
        pl.movies.append(Movie(id=make_id("s", f"m{i}"), name=f"Film {i}",
                               url=f"http://s.example/vod/{i}.mkv", group="Films"))
    mgr._playlists["s"] = pl
    return mgr, src, pl


def test_manager_check_records_persists_and_summarizes(tmp_path):
    mgr, src, pl = _manager_with(tmp_path)
    done = threading.Event()
    got = []
    seen = []

    def fake_check(item, source=None, deep=False, allow_private=None, is_cancelled=None):
        seen.append((item.name, source.id, deep))
        if "live/3" in item.url:
            return health.Verdict(health.DEAD, detail="no answer in time")
        if "live/4" in item.url:
            return health.Verdict(health.LIMIT, 429)
        if "vod/1" in item.url:
            return health.Verdict(health.BLOCKED, 403, detail="Cloudflare page (CF-RAY)")
        return health.Verdict(health.OK, 200, 100 + len(seen), "MPEG-TS stream")
    try:
        assert mgr.item_health(pl.channels[0]) is None
        with mock.patch.object(health, "check_item", side_effect=fake_check):
            # Limits at or above the section sizes: the sample is everything,
            # so the counts below do not depend on the day's seed.
            assert mgr.check_streams_async(
                "s", live_limit=6, vod_limit=2, deep=True,
                on_result=lambda item, v: got.append((item.id, v.status)),
                on_done=lambda summary: (got.append(summary), done.set())) is True
            assert mgr.stream_check_running() is True
            # One check at a time; and never for a source that is not on show.
            assert mgr.check_streams_async("s") is False
            assert mgr.check_streams_async("nowhere") is False
            assert done.wait(20)
        assert mgr.stream_check_running() is False
        summary = got[-1]
        assert (summary["source_id"], summary["total"], summary["unchecked"],
                summary["cancelled"]) == ("s", 8, 0, False)
        assert summary["counts"] == {health.OK: 5, health.DEAD: 1, health.LIMIT: 1,
                                     health.BLOCKED: 1}
        assert {i for i, _ in got[:-1]} == (
            {c.id for c in pl.channels} | {m.id for m in pl.movies})
        assert all(s == "s" and d for _, s, d in seen)
        # The limit answer is not a problem; everything else is on record.
        row = mgr.item_health(pl.channels[3])
        assert (row["status"], row["detail"]) == (health.DEAD, "no answer in time")
        assert row["checked_at"] > 0
        assert mgr.item_health(pl.channels[4])["status"] == health.LIMIT
        s = mgr.stream_health_summary("s")
        assert s["checked"] == 8 and s["counts"][health.OK] == 5 and s["last_checked"]
        assert mgr.stream_health_summary("nowhere") == {"counts": {}, "checked": 0, "last_checked": None}
        assert len(mgr.stream_health("s")) == 8
        # Persisted: a fresh manager (next start) serves the same verdicts
        # — from the database, without a check.
        other = IPTVManager(sources=[src], data_dir=str(tmp_path))
        try:
            assert other.item_health(pl.channels[3])["status"] == health.DEAD
            assert other.item_health(pl.channels[3])["latency_ms"] == row["latency_ms"]
            assert other.stream_health_summary("s")["checked"] == 8
        finally:
            other.shutdown()
        # "Only what was a problem" re-checks exactly those.
        seen.clear()
        done2 = threading.Event()
        with mock.patch.object(health, "check_item", return_value=health.Verdict(health.OK, 200)):
            assert mgr.check_streams_async("s", only_problems=True,
                                           on_result=lambda item, _v: seen.append(item.name),
                                           on_done=lambda _s: done2.set())
            assert done2.wait(20)
        assert sorted(seen) == ["Chan 3", "Film 1"]
        assert mgr.stream_health_summary("s")["counts"] == {
            health.OK: 7, health.LIMIT: 1}       # 5 + the two re-checked; the limit answer stays
        assert mgr.clear_stream_health("s") == 8
        assert mgr.stream_health_summary("s") == {"counts": {}, "checked": 0, "last_checked": None}
        assert mgr.clear_stream_health() == 0
    finally:
        mgr.shutdown()


def test_a_check_the_agent_asked_for_never_enters_the_users_network_and_waits_between_runs(tmp_path):
    mgr, _src, _pl = _manager_with(tmp_path, channels=3, movies=0)
    seen, done = [], threading.Event()
    try:
        def fake(item, source=None, deep=False, allow_private=None, is_cancelled=None):
            seen.append(allow_private)
            return health.Verdict(health.OK)

        with mock.patch.object(health, "check_item", side_effect=fake):
            assert mgr.check_streams_async("s", live_limit=5, allow_private=False, by_agent=True,
                                           on_done=lambda _s: done.set()) is True
            assert done.wait(20) and seen == [False, False, False]
            # … and not again for a minute.
            assert mgr.agent_check_blocked() is True
            assert mgr.check_streams_async("s", by_agent=True) is False
            assert mgr.check_streams_async("s", by_agent=True, only_problems=True) is False
            # The user's own check is not held back …
            done2 = threading.Event()
            assert mgr.check_streams_async("s", live_limit=5, on_done=lambda _s: done2.set()) is True
            assert done2.wait(20)
            # … and keeps the rule of the playlist's own origin.
            assert seen == [False, False, False, None, None, None]
            mgr._agent_check_at = time.time() - mgr.AGENT_CHECK_COOLDOWN
            assert mgr.agent_check_blocked() is False
            done3 = threading.Event()
            assert mgr.check_streams_async("s", live_limit=5, by_agent=True,
                                           on_done=lambda _s: done3.set()) is True
            assert done3.wait(20)
    finally:
        mgr.shutdown()


def test_hidden_entries_are_not_checked(tmp_path):
    """A channel the source's hide patterns remove is not spent a probe on."""
    mgr, src, pl = _manager_with(tmp_path, channels=4, movies=1)
    seen, done = [], threading.Event()
    try:
        src.exclude_names = "Chan 1"
        mgr.set_sources(mgr.sources)          # the way a settings save applies the patterns
        with mock.patch.object(health, "check_item",
                               side_effect=lambda item, *a, **k: seen.append(item.name)
                               or health.Verdict(health.OK)):
            assert mgr.check_streams_async("s", live_limit=10, vod_limit=10,
                                           on_done=lambda _s: done.set()) is True
            assert done.wait(20)
        assert sorted(seen) == ["Chan 0", "Chan 2", "Chan 3", "Film 0"]
        assert mgr.stream_health("s").keys() == {
            pl.channels[i].id for i in (0, 2, 3)} | {pl.movies[0].id}
        # A favorite is never hidden — so it is checked. (Through the manager:
        # toggling it there is what moves the view's stamp.)
        assert mgr.toggle_favorite(pl.channels[1]) is True
        seen.clear()
        done2 = threading.Event()
        with mock.patch.object(health, "check_item",
                               side_effect=lambda item, *a, **k: seen.append(item.name)
                               or health.Verdict(health.OK)):
            assert mgr.check_streams_async("s", live_limit=10, vod_limit=0,
                                           on_done=lambda _s: done2.set()) is True
            assert done2.wait(20)
        assert sorted(seen) == ["Chan 0", "Chan 1", "Chan 2", "Chan 3"]
    finally:
        mgr.shutdown()


def test_manager_check_cap_sample_and_empty_run(tmp_path):
    mgr, src, pl = _manager_with(tmp_path, channels=1000, movies=0)
    seen = []
    done = threading.Event()
    try:
        with mock.patch.object(health, "check_item",
                               side_effect=lambda item, *a, **k: seen.append(item) or
                               health.Verdict(health.OK)):
            # The cap is pinned at a small value to prove a run is truncated
            # to it (the real value is 100,000 since 2026-12-30).
            with mock.patch.object(mgr, "STREAM_CHECK_MAX_ITEMS", 12):
                assert mgr.check_streams_async("s", live_limit=5000, on_done=lambda _s: done.set())
                assert done.wait(60)
            assert len(seen) == 12
            assert mgr.stream_health_summary("s")["checked"] == 12
        # Limits of zero check nothing — and still report an empty run.
        done2 = threading.Event()
        answers = []
        with mock.patch.object(health, "check_item", side_effect=AssertionError("must not run")):
            assert mgr.check_streams_async("s", live_limit=0, vod_limit=0,
                                           on_done=lambda s: (answers.append(s), done2.set())) is False
        assert done2.wait(5) and answers[0]["total"] == 0
        assert mgr.stream_check_running() is False
        # A switched-off source is not checked.
        src.enabled = False
        assert mgr.check_streams_async("s") is False
    finally:
        mgr.shutdown()


def test_manager_check_runs_above_the_old_500_cap(tmp_path):
    """2026-12-30: the page allows ~100,000 entries per run; a 600-entry run
    must no longer be truncated at 500."""
    mgr, src, pl = _manager_with(tmp_path, channels=600, movies=0)
    seen = []
    done = threading.Event()
    try:
        with mock.patch.object(health, "check_item",
                               side_effect=lambda item, *a, **k: seen.append(item) or
                               health.Verdict(health.OK)):
            assert mgr.check_streams_async("s", live_limit=600, on_done=lambda _s: done.set())
            assert done.wait(60)
        assert len(seen) == 600
        assert mgr.stream_health_summary("s")["checked"] == 600
    finally:
        mgr.shutdown()


def test_manager_check_cancel_leaves_the_old_verdicts_alone(tmp_path):
    mgr, src, pl = _manager_with(tmp_path, channels=12, movies=0)
    # An earlier check's verdict that must survive a cancelled run.
    mgr._stream_health["s"] = {pl.channels[0].id: {
        "status": health.MISSING, "http": 404, "latency_ms": 5, "detail": "removed",
        "checked_at": 1.0}}
    mgr._stream_health_loaded = True
    entered, release = threading.Event(), threading.Event()
    done = threading.Event()
    answers = []

    def slow(item, *a, is_cancelled=None, **k):
        # What a probe answers when the check is cancelled mid-way.
        entered.set()
        release.wait(20)
        return health.Verdict(health.SKIPPED, detail="cancelled")
    try:
        with mock.patch.object(health, "check_item", side_effect=slow):
            assert mgr.check_streams_async("s", live_limit=20, on_done=lambda s: (answers.append(s), done.set()))
            assert entered.wait(10)
            mgr.cancel_stream_check()
            release.set()
            assert done.wait(20)
        summary = answers[0]
        assert (summary["cancelled"], summary["total"], summary["unchecked"]) == (True, 12, 12)
        assert summary["counts"] == {}
        # Nothing of the run was recorded — the verdict from before stays.
        assert mgr.stream_health("s") == {pl.channels[0].id: {
            "status": health.MISSING, "http": 404, "latency_ms": 5, "detail": "removed",
            "checked_at": 1.0}}
        assert mgr.stream_check_running() is False
        # Cancelling when nothing runs is harmless.
        mgr.cancel_stream_check()
    finally:
        mgr.shutdown()


def test_a_raising_check_counts_and_ends_the_run(tmp_path):
    """A worker that dies must not leave the run waiting for an answer
    that never comes — the entry gets "not checked" and the run ends."""
    mgr, src, pl = _manager_with(tmp_path, channels=3, movies=0)
    done = threading.Event()
    answers = []
    try:
        with mock.patch.object(health, "check_item", side_effect=RuntimeError("boom")):
            assert mgr.check_streams_async("s", on_done=lambda s: (answers.append(s), done.set()))
            assert done.wait(20)
        assert answers[0]["total"] == 3 and answers[0]["counts"] == {health.SKIPPED: 3}
        assert mgr.item_health(pl.channels[0])["detail"] == "check failed"
    finally:
        mgr.shutdown()


def test_account_facts_come_from_the_xtream_load(tmp_path):
    from iptv import xtream
    src = PlaylistSource(id="x", name="X", kind="xtream", url="http://tv.example:8080",
                         username="bob", password="hunter2")
    mgr = IPTVManager(sources=[src], data_dir=str(tmp_path))
    info = {"user_info": {"auth": 1, "status": "Active", "exp_date": "1800000000",
                          "max_connections": "2", "active_cons": "0",
                          "username": "bob", "password": "hunter2"},
            "server_info": {"url": "http://tv.example:8080", "port": "8080"}}
    try:
        assert mgr.account_status("x") is None
        with mock.patch.object(xtream, "_authenticate", return_value=(info, None)), \
             mock.patch.object(xtream, "_get", return_value=[]), \
             mock.patch.object(mgr.epg, "update_async"), \
             mock.patch.object(mgr.cache, "save_playlist"):
            mgr._load_one(src, None, None, False)
        acct = mgr.account_status("x")
        assert acct == {"status": "Active", "exp_date": "1800000000",
                        "max_connections": "2", "active_cons": "0"}
        assert "hunter2" not in str(acct)
        assert mgr.account_status("nope") is None
    finally:
        mgr.shutdown()


def test_host_report_runs_off_the_caller(tmp_path):
    mgr, src, pl = _manager_with(tmp_path)
    got = []
    try:
        assert mgr.host_report_async("nowhere") is False
        with mock.patch.object(health, "host_report",
                               return_value=health.HostReport("s.example", 80, 5, 1, (12, 14))) as hr:
            assert mgr.host_report_async("s", on_done=lambda r: got.append(r)) is True
            for _ in range(200):
                if got:
                    break
                time.sleep(0.01)
        assert hr.call_args.args[0] == "http://s.example/p.m3u"
        assert got and got[0]["attempts"] == 5 and got[0]["failures"] == 1
        # A file source has no server to time.
        mgr.sources[0].kind = "m3u_file"
        assert mgr.host_report_async("s") is False
    finally:
        mgr.shutdown()
