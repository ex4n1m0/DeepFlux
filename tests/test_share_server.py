"""LAN sharing (iptv/sharing.py and iptv/share_catalog.py): what a player on
the local network is answered, and what never leaves this PC.

Everything here runs on the loopback interface of this machine — the
sharing server, a fake provider it relays from, the discovery packets. No
test opens anything else (every HTTP request is checked to be loopback).
"""
from __future__ import annotations

import json
import logging
import select
import socket
import struct
import threading
import time
import xml.etree.ElementTree as ET
import zlib
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
import requests

from config import DeeptorrentConfig
from iptv import share_catalog as sc
from iptv import sharing
from iptv.manager import IPTVManager
from iptv.models import (Channel, Episode, Movie, Playlist, PlaylistSource, Series,
                         make_id)

USER, PASSWORD = "dfuser", "pw-TEST_only"


# -- fixtures -----------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _loopback_only(monkeypatch):
    """No test may reach past this machine — with a request, nor with a name
    lookup (a made-up provider name once went to the real resolver: a lookup
    is a packet, whatever the name). Loopback names resolve, any other name
    resolves to nothing — which the checker reads as "not private", as an
    unknown name does. A test that needs other answers patches the lookup
    itself."""
    real = requests.Session.request

    def guarded(self, method, url, *args, **kwargs):
        host = urlsplit(url).hostname or ""
        assert host in ("127.0.0.1", "localhost"), f"a test tried to reach {host}"
        return real(self, method, url, *args, **kwargs)

    monkeypatch.setattr(requests.Session, "request", guarded)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    real_lookup = socket.getaddrinfo

    def lookup(host, *args, **kwargs):
        if host in (None, "", b"") or str(host) in ("127.0.0.1", "localhost", "::1"):
            return real_lookup(host, *args, **kwargs)
        raise socket.gaierror(socket.EAI_NONAME, "no such name in a test")
    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    from iptv import health
    health._host_cache.clear()
    health._home_cache.clear()
    yield
    health._host_cache.clear()
    health._home_cache.clear()


@pytest.fixture
def servers():
    made = []

    def _start(manager, **settings):
        server = sharing.ShareServer(manager)
        base = dict(enabled=True, host="127.0.0.1", port=0, ssdp_port=0, discover_port=0,
                    multicast=False, username=USER, password=PASSWORD)
        base.update(settings)
        assert server.start(sharing.ShareSettings(**base)), server.status()
        made.append(server)
        return server
    yield _start
    for server in made:
        server.stop("")


@pytest.fixture
def client():
    session = requests.Session()
    session.trust_env = False          # a proxy set on this machine must not interfere
    yield session
    session.close()


def _source(sid, **kw):
    kw.setdefault("name", sid.upper())
    return PlaylistSource(id=sid, **kw)


@contextmanager
def _stand_in_proxy():
    """A listener that accepts every connection, notes it and hangs up —
    where a proxy the system names would be. (Not a closed port: the test's
    own provider can be handed the very port that was just freed.)"""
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


@contextmanager
def _manager(tmp_path, *sources):
    mgr = IPTVManager(sources=list(sources), tmdb_api_key="",
                      data_dir=str(tmp_path / "data"))
    try:
        yield mgr
    finally:
        mgr.shutdown()


def _load(mgr, source, channels=(), movies=(), series=()):
    pl = Playlist(source_id=source.id)
    for row in channels:
        fields = {k: v for k, v in row.items() if k != "name"}
        pl.channels.append(Channel(id=make_id(source.id, row["name"]), name=row["name"], **fields))
    for row in movies:
        fields = {k: v for k, v in row.items() if k != "name"}
        pl.movies.append(Movie(id=make_id(source.id, row["name"]), name=row["name"], **fields))
    for row in series:
        fields = {k: v for k, v in row.items() if k != "name"}
        pl.series.append(Series(id=make_id(source.id, row["name"]), name=row["name"], **fields))
    mgr._playlists[source.id] = pl
    mgr._active_source_id = source.id
    return pl


def _base(server):
    return f"http://127.0.0.1:{server.port}"


def _wait_until(cond, timeout=10.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if cond():
            return True
        time.sleep(0.05)
    return cond()


def _share_threads():
    return sorted(t.name for t in threading.enumerate() if t.name.startswith("iptv-share-"))


# -- settings -----------------------------------------------------------------------

def test_networks_default_to_private_ones_and_can_be_widened_or_narrowed():
    default = sharing.parse_networks("")
    assert sharing.network_allowed("192.168.1.20", default)
    assert sharing.network_allowed("10.0.0.5", default)
    assert sharing.network_allowed("172.16.4.4", default)
    assert sharing.network_allowed("127.0.0.1", default)
    assert not sharing.network_allowed("8.8.8.8", default)
    assert sharing.network_allowed("100.64.0.9", default)       # the range some ISPs use for home networks
    assert not sharing.network_allowed("::1", default)
    assert not sharing.network_allowed("nonsense", default)
    assert sharing.parse_networks("any") is None              # no restriction
    assert sharing.parse_networks("* ;  all") is None
    assert sharing.network_allowed("8.8.8.8", None)
    only = sharing.parse_networks("192.168.1.0/24, 10.0.0.5\n192.168.2.7/32")
    assert sharing.network_allowed("192.168.1.200", only)
    assert sharing.network_allowed("10.0.0.5", only)
    assert not sharing.network_allowed("127.0.0.1", only)     # the loopback is not special
    assert not sharing.network_allowed("192.168.2.8", only)
    assert len(only) == 3
    for bad in ("192.168.1.0/99", "not a network", "any, 10.0.0.0/8"):
        with pytest.raises(ValueError):
            sharing.parse_networks(bad)                        # "any" must stand alone too


def test_the_sharing_login_is_generated_and_checked():
    first, second = sharing.generate_credentials(), sharing.generate_credentials()
    assert first != second
    for value in first:
        assert not sharing.credential_problem(value)
    assert sharing.credential_problem("") == "length"
    assert sharing.credential_problem("x" * 65) == "length"
    assert sharing.credential_problem("ab") == "length"
    assert sharing.credential_problem("pw-TEST_only", 8) == ""
    assert sharing.credential_problem("short", sharing.PASSWORD_MIN) == "length"
    for bad in ("a b", "a/b", "a?b", "a&b", "a%b", 'a"b', "a+b", "a=b", "p\xe4ss"):
        assert sharing.credential_problem(bad) == "characters", bad
    # The device id is a number of its own (8 hex digits), not something worked out.
    assert sharing.valid_device_id("00ff00ff") and sharing.valid_device_id("00FF00FF")
    assert not sharing.valid_device_id("00ff00f") and not sharing.valid_device_id("password")
    made = {sharing.make_device_id() for _ in range(200)}
    assert len(made) == 200 and all(sharing.valid_device_id(value) for value in made)


def test_settings_follow_the_config_and_the_config_round_trips(tmp_path):
    config = DeeptorrentConfig()
    iptv = config.iptv
    assert iptv.share_enabled is False                 # OFF until the user turns it on
    assert iptv.share_proxy_mode == "auto" and iptv.share_discovery is True
    assert iptv.share_allowed_networks == ""           # private networks only
    settings = sharing.settings_from_config(config)
    assert settings.enabled is False and not settings.complete
    iptv.share_enabled = True
    iptv.share_username, iptv.share_password = "dfuser", "long-password"
    iptv.share_port = 70000
    iptv.share_max_streams = 99
    iptv.share_proxy_mode = "sideways"
    settings = sharing.settings_from_config(config)
    assert settings.enabled and settings.complete
    assert settings.port == 65535 and settings.max_streams == 32 and settings.proxy_mode == "auto"
    assert settings.port <= 65535                   # what came out of the config is a port that can exist
    path = tmp_path / "config.json"
    config.to_file(str(path))
    loaded = DeeptorrentConfig.from_file(str(path))
    assert loaded.iptv.share_enabled is True
    assert loaded.iptv.share_username == "dfuser" and loaded.iptv.share_password == "long-password"
    assert loaded.iptv.share_port == 65535              # clamped to what a port can be
    assert loaded.iptv.share_max_streams == 32 and loaded.iptv.share_proxy_mode == "auto"
    raw = json.loads(path.read_text(encoding="utf-8"))
    raw["iptv"].update({"share_port": 80, "share_max_streams": 0, "share_proxy_mode": "always"})
    path.write_text(json.dumps(raw), encoding="utf-8")
    loaded = DeeptorrentConfig.from_file(str(path))
    assert loaded.iptv.share_port == 1024 and loaded.iptv.share_max_streams == 4   # a stored 0 reads as the default
    assert loaded.iptv.share_proxy_mode == "always"
    # … and a stored 0 port is the default too, not a port clamped upwards.
    raw["iptv"]["share_port"] = 0
    path.write_text(json.dumps(raw), encoding="utf-8")
    assert DeeptorrentConfig.from_file(str(path)).iptv.share_port == 5005
    # A damaged entry never keeps the config from loading — it reads as the default.
    raw["iptv"].update({"share_port": "abc", "share_max_streams": None, "share_device_id": "nothex"})
    path.write_text(json.dumps(raw), encoding="utf-8")
    loaded = DeeptorrentConfig.from_file(str(path))
    assert loaded.iptv.share_port == 5005 and loaded.iptv.share_max_streams == 4
    assert loaded.iptv.share_device_id == ""
    raw["iptv"]["share_device_id"] = "00ff00ff"
    path.write_text(json.dumps(raw), encoding="utf-8")
    assert DeeptorrentConfig.from_file(str(path)).iptv.share_device_id == "00FF00FF"
    assert sharing.settings_from_config(config).device_id == ""
    config.iptv.share_device_id = "00FF00FF"
    assert sharing.settings_from_config(config).device_id == "00FF00FF"
    assert not sharing.ShareSettings(username="dfuser").complete
    assert not sharing.ShareSettings(port=80, username="dfuser", password="long-password").complete
    assert not sharing.ShareSettings(port=99999, username="dfuser", password="long-password").complete
    # A password under 8 characters — or one no address can carry as it is — is not one.
    assert not sharing.ShareSettings(port=0, username="dfuser", password="short").complete
    assert not sharing.ShareSettings(port=0, username="dfuser", password="long+password").complete
    assert not sharing.ShareSettings(port=0, username="dfuser", password="long password").complete
    assert sharing.ShareSettings(port=0, username="dfuser", password="long-password").complete


def test_the_agent_can_neither_switch_sharing_on_nor_change_it():
    from dataclasses import dataclass
    from agent.tools import _SETTINGS_DENY_PATHS, _is_denied_setting, _iter_setting_fields
    for name in ("share_enabled", "share_port", "share_username", "share_password",
                 "share_max_streams", "share_proxy_mode", "share_discovery",
                 "share_allowed_networks"):
        assert ("iptv", name) in _SETTINGS_DENY_PATHS
    config = DeeptorrentConfig()
    config.iptv.share_enabled = True
    config.iptv.share_password = "never-shown"
    # The one walk that listing AND writing go through (tools._set_settings
    # builds its writable map from it).
    listed = {path for path, _value in _iter_setting_fields(config)}
    assert not [path for path in listed if path[0] == "iptv" and path[1].startswith("share_")]
    assert ("iptv", "auto_try_next_source") in listed              # the walk still yields the rest
    # A sharing field added some day is denied from its first day.
    assert _is_denied_setting("iptv", "share_something_new")

    @dataclass
    class _Later(type(config.iptv)):       # the iptv section of a later version
        share_future: str = ""

    config = DeeptorrentConfig()
    config.iptv = _Later()
    listed = {path for path, _value in _iter_setting_fields(config)}
    assert ("iptv", "share_future") not in listed and ("iptv", "share_enabled") not in listed
    assert ("iptv", "auto_try_next_source") in listed


# -- the catalog ----------------------------------------------------------------------

def _catalog_manager(tmp_path):
    plain = _source("plain")
    locked = _source("locked", user_agent="SecretUA")
    account = _source("acct", kind="xtream", username="bob", password="s3cret")
    hidden = _source("hidden", exclude_groups="Radio")
    mgr = IPTVManager(sources=[plain, locked, account, hidden], tmdb_api_key="",
                      data_dir=str(tmp_path / "data"))
    _load(mgr, plain, channels=[
        {"name": "News 5", "url": "http://p/n.ts", "group": "News",
         "extra": {"tvg-chno": "5"}, "tvg_id": "news.tv", "logo": "http://p/n.png"},
        {"name": "Radio 2", "url": "http://p/r.ts", "group": "Radio", "extra": {"tvg-chno": "2"}},
        {"name": "No Number", "url": "http://p/x.ts", "group": "News"},
        {"name": "Sub 2.1", "url": "http://p/s.ts", "group": "News", "extra": {"tvg-chno": "2.1"}},
    ], movies=[{"name": "Film A", "url": "http://p/a.mkv", "group": "VOD|Movies", "year": "2021"}],
        series=[{"name": "Show", "url": "", "group": "VOD|Series", "episodes": [
            Episode(season=1, episode=1, title="Pilot", url="http://p/e1.mp4"),
            Episode(season=1, episode=2, url="http://p/e2.mp4"),
            Episode(season=2, episode=1, url=""),          # nothing to play
        ]}])
    _load(mgr, locked, channels=[
        {"name": "Locked 7", "url": "http://l/7.m3u8", "group": "Sport", "extra": {"tvg-chno": "7"}},
        {"name": "No Answer", "url": "", "group": "Sport"},
    ])
    _load(mgr, account, channels=[
        {"name": "Bob TV", "url": "http://a:8080/live/bob/s3cret/12.ts", "group": "Bob",
         "extra": {"tvg-chno": "5"}},                    # a number the first source claims too
    ])
    _load(mgr, hidden, channels=[
        {"name": "Kept", "url": "http://h/k.ts", "group": "News"},
        {"name": "Gone", "url": "http://h/g.ts", "group": "Radio"},   # hidden by the pattern
    ])
    return mgr


def _guide(mgr, title="On now", start_in=-600):
    """A guide on record for ``news.tv`` only."""
    now = time.time()
    mgr.cache.save_epg("guide", [
        {"channel_id": "news.tv", "start": int(now + start_in), "end": int(now + 3600),
         "title": title, "desc": "d"}], [("news.tv", "News 5")])
    mgr.epg.channels_version += 1


def test_the_catalog_follows_the_lists_numbers_and_ids(tmp_path):
    mgr = _catalog_manager(tmp_path)
    try:
        cat = sc.build(mgr)
        assert [(e.name, e.number) for e in cat.live] == [
            ("News 5", "5"), ("Radio 2", "2"), ("No Number", "1"), ("Sub 2.1", "2.1"),
            ("Locked 7", "7"), ("Bob TV", "3"), ("Kept", "4")]
        assert "Gone" not in [e.name for e in cat.live]          # hide patterns hold
        assert "No Answer" not in [e.name for e in cat.live]     # nothing to play
        assert [e.name for e in cat.movies] == ["Film A"]
        assert len(cat.shows) == 1 and len(cat.episodes) == 2    # the episode without an address
        assert cat.by_number["2.1"].name == "Sub 2.1" and cat.by_number["5"].name == "News 5"
        assert cat.total == 10                      # … and the show's folder has an id of its own
        assert len(cat.by_sid) == 11 and len(set(cat.by_sid)) == 11
        assert sc.same_stamp(mgr, cat)
        assert [e.sid for e in sc.build(mgr).live] == [e.sid for e in cat.live]   # stable ids
        assert [e.name for e in cat.shows[0].episodes] == ["Pilot", "S01E02"]
        assert cat.shows[0].episodes[1].series is cat.shows[0].item
        # A changed list is a changed catalog.
        _load(mgr, mgr.sources[0], channels=[{"name": "Other", "url": "http://p/o.ts"}])
        assert not sc.same_stamp(mgr, cat)
    finally:
        mgr.shutdown()


def test_what_is_relayed_depends_on_the_mode(tmp_path):
    mgr = _catalog_manager(tmp_path)
    try:
        auto = {e.name: e.proxied for e in sc.build(mgr, "auto").live}
        assert auto["News 5"] is False                  # a TV can play it by itself
        assert auto["Locked 7"] is True                 # needs the source's header
        assert auto["Bob TV"] is True                   # the address carries the account
        assert sc.build(mgr, "never").by_number["7"].proxied is False
        assert sc.build(mgr, "always").by_number["5"].proxied is True
        assert sc.build(mgr, "always").movies[0].proxied is True
        assert sc.build(mgr, "nonsense").proxy_mode == "auto"
    finally:
        mgr.shutdown()

def test_the_documents_a_player_is_given(tmp_path):
    mgr = _catalog_manager(tmp_path)
    try:
        cat = sc.build(mgr)
        base = "http://192.168.1.9:5005"
        lineup = sc.hdhr_lineup(cat, base)
        assert lineup[0] == {
            "GuideNumber": "5", "GuideName": "News 5", "GuideSourceID": "news.tv", "HD": 1,
            "URL": base + "/auto/v5", "Favorite": 0, "DRM": 0, "VideoCodec": "H264",
            "AudioCodec": "AAC", "ImageURL": "http://p/n.png",
            "NetworkName": "News", "NetworkAffiliate": "News"}
        assert lineup[1]["URL"] == base + "/auto/v2" and "ImageURL" not in lineup[1]
        root = ET.fromstring(sc.device_xml("DeepFlux", base, "DEADBEEF"))
        ns = {"d": "urn:schemas-upnp-org:device-1-0"}
        assert root.find("d:device/d:modelName", ns).text == "HDHomeRun"
        assert root.find("d:URLBase", ns).text == base + "/"
        uuid = root.find("d:device/d:UDN", ns).text
        assert uuid == "uuid:" + sc.device_uuid("DEADBEEF") and len(uuid) == 5 + 36
        assert sc.device_uuid("DEADBEEF") == sc.device_uuid("deadbeef")
        assert sc.device_xml("A<b>", base, "DEADBEEF").count("A&lt;b&gt;") == 1
        discover = sc.discover_json("DeepFlux", base, "DEADBEEF", 4)
        assert discover["LineupURL"] == base + "/lineup.json"
        assert discover["BaseURL"] == base and discover["TunerCount"] == 4
        assert discover["HTTPPort"] == 5005 and discover["DeviceID"] == "DEADBEEF"
        live = sc.xtream_live(cat)
        assert [r["name"] for r in live][:2] == ["News 5", "Radio 2"]
        assert live[0]["stream_id"] == cat.by_number["5"].sid
        assert live[0]["category_name"] == "News" and live[0]["stream_type"] == "live"
        assert live[0]["category_id"] == sc._category_id("News")
        vod = sc.xtream_vod(cat)
        assert vod[0]["container_extension"] == "mkv" and vod[0]["name"] == "Film A"
        shows = sc.xtream_series(cat)
        assert shows[0]["series_id"] == cat.shows[0].sid and shows[0]["name"] == "Show"
        info = sc.xtream_series_info(cat.shows[0])
        assert list(info["episodes"]) == ["1"]
        assert [e["id"] for e in info["episodes"]["1"]] == [str(e.sid) for e in cat.shows[0].episodes]
        assert info["episodes"]["1"][0]["container_extension"] == "mp4"
        assert info["info"]["name"] == "Show"
        movie = sc.xtream_vod_info(cat.movies[0])
        assert movie["movie_data"]["stream_id"] == cat.movies[0].sid
        assert movie["info"]["name"] == "Film A" and movie["info"]["release_date"] == "2021"
        assert [c["category_name"] for c in sc.xtream_categories(cat.live)] == [
            "Bob", "News", "Radio", "Sport"]
        assert [c["category_name"] for c in sc.xtream_categories([f for f in cat.shows if f.episodes])] == ["VOD|Series"]
        assert sc.lineup_status(3) == {
            "ScanInProgress": "false", "ScanPossible": "false", "Source": "Cable",
            "SourceList": ["Cable"], "Found": 3}
        m3u = sc.xtream_m3u(cat, base, "u", "p", "ts")
        assert m3u.startswith("#EXTM3U\n")
        assert f"\n{base}/live/u/p/{cat.by_number['5'].sid}.ts\n" in m3u
        assert f"{base}/movie/u/p/{cat.movies[0].sid}.mkv\n" in m3u
        assert "Gone" not in m3u and 'tvg-logo="http://p/n.png",News 5' in m3u
        login = sc.player_api_document("192.168.1.9", 5005, "u", "p", 4, "UTC")
        assert login["user_info"]["auth"] == 1 and login["user_info"]["max_connections"] == "4"
        assert login["server_info"]["url"] == "192.168.1.9" and login["server_info"]["port"] == "5005"
        assert sc.compact_json({"a": "é"}) == '{"a":"é"}'
    finally:
        mgr.shutdown()


def test_the_guide_is_xmltv_with_everything_escaped(tmp_path):
    mgr = _catalog_manager(tmp_path)
    try:
        _guide(mgr)
        cat = sc.build(mgr)
        news = cat.by_number["5"]
        assert news.epg_id == "news.tv"

        def lookup(entry):
            return ([{"start": 1_800_000_000, "end": 1_800_000_900,
                      "title": 'A <b> & "quot"', "desc": "It's > this"}]
                    if entry is news else [])
        text = sc.xmltv(cat, lookup)
        assert text.startswith('<?xml version="1.0" encoding="UTF-8"?>\n<tv generator-info-name="DeepFlux"')
        root = ET.fromstring(text)                      # it must parse
        channels = root.findall("channel")
        assert len(channels) == 1                       # nothing else has a guide channel here
        assert channels[0].get("id") == "news.tv"
        assert [c.text for c in channels[0].findall("display-name")] == ["5 News 5", "News 5"]
        assert channels[0].find("lcn").text == "5"
        assert channels[0].find("icon").get("src") == "http://p/n.png"
        programme = root.find("programme")
        assert programme.find("title").text == 'A <b> & "quot"'
        assert programme.find("desc").text == "It's > this"
        stamp = 1_800_000_000
        offset = datetime.fromtimestamp(stamp).astimezone().utcoffset()
        total = abs(int(offset.total_seconds()))
        sign = "+" if offset >= timedelta(0) else "-"
        assert sc.xmltv_time(stamp).endswith(f" {sign}{total // 3600:02d}{total % 3600 // 60:02d}")
        assert sc.xmltv_time(stamp)[:14].isdigit()
        # Two entries of one guide channel: one <channel>, both programmes.
        radio = cat.by_number["2"]
        radio.epg_id = news.epg_id
        twice = ET.fromstring(sc.xmltv(cat, lookup))
        assert len(twice.findall("channel")) == 1
        listings = sc.epg_listings([{"start": 10, "end": 20, "title": "T", "desc": ""}], "c1")
        row = listings["epg_listings"][0]
        assert row["channel_id"] == "c1" and row["start_timestamp"] == 10 and row["stop_timestamp"] == 20
        assert row["now"] == 0 and len(row["start"]) == 19
        assert sc.epg_listings([], "c1") == {"epg_listings": []}
    finally:
        mgr.shutdown()


# -- HDHomeRun discovery framing -----------------------------------------------------

def test_the_discovery_frame_round_trips_and_rejects_what_is_broken():
    payload = (sharing.hdhr_tlv(0x01, struct.pack(">I", 1))
               + sharing.hdhr_tlv(0x2A, b"http://192.168.1.9:5005")
               + sharing.hdhr_tlv(0x2B, b"deadbeef"))
    frame = sharing.hdhr_frame(2, payload)
    assert len(frame) == 8 + len(payload)
    assert struct.unpack(">HH", frame[4:8]) == (2, len(payload))
    assert struct.unpack("<I", frame[:4])[0] == zlib.crc32(frame[4:]) & 0xFFFFFFFF
    assert sharing.hdhr_parse(frame) == (2, payload)
    broken = (frame[:-1], b"", frame[:4], bytes([frame[0] ^ 1]) + frame[1:],
              frame[:5] + bytes([255]) + frame[6:], frame + b"\x00" * 3)
    for candidate in broken:
        assert sharing.hdhr_parse(candidate) is None
    # A length of 128 or more takes two bytes: low 7 bits first, then the rest.
    assert sharing.hdhr_tlv(0x2A, b"x" * 300)[1:3] == bytes([0xAC, 2])
    assert sharing.hdhr_tlv(0x10, b"\x04") == b"\x10\x01\x04"


def test_the_discovery_reply_says_tuner_and_address():
    reply = sharing.hdhr_discovery_reply(0x1024A1B2, 4, "http://192.168.1.9:5005", "a1b2")
    kind, payload = sharing.hdhr_parse(reply)
    assert kind == 3
    assert sharing.hdhr_tlv(0x01, struct.pack(">I", 1)) in payload
    assert sharing.hdhr_tlv(0x02, struct.pack(">I", 0x1024A1B2)) in payload
    assert b"http://192.168.1.9:5005" in payload and b"a1b2" in payload
    assert sharing.hdhr_tlv(0x10, bytes([4])) in payload
    assert sharing.hdhr_parse(sharing.hdhr_discovery_reply(1, 400, "http://x:1", "a"))[1].count(
        b"\x10\x01\xff") == 1                       # a tuner count is one byte, at most 255


# -- the HTTP surface: HDHomeRun -------------------------------------------------------

def test_a_media_server_is_answered_without_a_login(tmp_path, servers, client):
    mgr = _catalog_manager(tmp_path)
    try:
        server = servers(mgr, proxy_mode="never")       # only addresses are handed out here
        base = _base(server)
        xml = client.get(base + "/device.xml").text
        assert "HDHomeRun" in xml and f"<URLBase>{base}/</URLBase>" in xml
        discover = client.get(base + "/discover.json").json()
        assert discover["BaseURL"] == base and discover["LineupURL"] == base + "/lineup.json"
        assert discover["TunerCount"] == 4 and discover["HTTPPort"] == server.port
        lineup = client.get(base + "/lineup.json").json()
        assert [row["GuideNumber"] for row in lineup] == ["5", "2", "1", "2.1", "7", "3", "4"]
        assert lineup[0]["URL"] == base + "/auto/v5" and lineup[3]["GuideName"] == "Sub 2.1"
        assert client.get(base + "/lineup_status.json").json()["Found"] == 7
        assert client.post(base + "/lineup.post?startup=1", data=b"").status_code == 200
        assert client.get(base + "/lineup.html").status_code == 200
        # Every stream is handed out as a redirect to the provider's address.
        for number, target in (("5", "http://p/n.ts"), ("2.1.ts", "http://p/s.ts"), ("7", "http://l/7.m3u8")):
            answer = client.get(base + "/auto/v" + number, allow_redirects=False)
            assert answer.status_code == 302 and answer.headers["Location"] == target
        assert client.get(base + "/auto/v999", allow_redirects=False).status_code == 404
        assert client.get(base + "/auto/", allow_redirects=False).status_code == 404
        assert client.get(base + "/nowhere", allow_redirects=False).status_code == 404
        head = client.head(base + "/discover.json")
        assert head.status_code == 200 and head.content == b""
        # What a redirecting provider looks like is the player's business: the
        # redirect carries nothing of this app's own.
        answer = client.get(base + "/auto/v3", allow_redirects=False)
        assert answer.headers["Location"] == "http://a:8080/live/bob/s3cret/12.ts"
        assert PASSWORD not in answer.text
        state = server.status()
        assert state["running"] and state["port"] == server.port
        assert state["addresses"] == ["127.0.0.1"] and state["entries"] == 10
        assert state["handouts"] == 4 and state["active"] == 0
        assert state["username"] == USER and state["error"] == ""
        assert state["max_streams"] == 4 and state["proxy_mode"] == "never"
    finally:
        mgr.shutdown()


def test_the_guide_is_served_once_it_is_built(tmp_path, servers, client, monkeypatch):
    mgr = _catalog_manager(tmp_path)
    try:
        _guide(mgr, title="News <today>")
        server = servers(mgr)
        base = _base(server)
        # The whole guide is built under one bound, however many channels
        # the lists hold (the server names it; the builder has none of its own).
        real_xmltv, bounds = sc.xmltv, []

        def _xmltv(cat, lookup, max_rows):
            bounds.append(max_rows)
            return real_xmltv(cat, lookup, max_rows)
        monkeypatch.setattr(sc, "xmltv", _xmltv)
        first = client.get(base + "/epg.xml")
        assert first.status_code == 503 and first.headers["Retry-After"] == "30"
        assert _wait_until(lambda: server._xmltv is not None)
        assert bounds == [sharing.XMLTV_MAX_ROWS]
        text = client.get(base + "/epg.xml").text
        root = ET.fromstring(text)
        assert [c.get("id") for c in root.findall("channel")] == ["news.tv"]
        assert root.find("programme").find("title").text == "News <today>"
        assert server.catalog().by_number["5"].epg_id == "news.tv"
        # A guide read does not hand out streams.
        assert server.status()["handouts"] == 0
    finally:
        mgr.shutdown()


# -- the HTTP surface: Xtream Codes ------------------------------------------------------

def _api(client, base, action="", **params):
    query = {"username": USER, "password": PASSWORD}
    query.update(params)
    if action:
        query["action"] = action
    return client.get(base + "/player_api.php", params=query)


def test_the_xtream_surface_needs_the_sharing_login(tmp_path, servers, client):
    mgr = _catalog_manager(tmp_path)
    try:
        server = servers(mgr)
        base = _base(server)
        denied = {"user_info": {"auth": 0}}
        for query in ({"username": USER}, {"password": PASSWORD}, {}, {"username": USER, "password": "nope"}):
            answer = client.get(base + "/player_api.php", params=query)
            assert answer.status_code == 401 and answer.json() == denied
            assert answer.headers["Cache-Control"] == "no-store"
        # A fifth miss from one address is still looked at …
        assert client.get(base + "/get.php").status_code == 401
        # … the sixth is not, for a while — on every surface the login guards.
        for path in ("/xmltv.php", "/panel_api.php",
                     "/player_api.php?username=&password=&action=get_live_streams"):
            answer = client.get(base + path)
            assert answer.status_code == 429 and 0 < int(answer.headers["Retry-After"]) <= 60, path
        live = server.catalog().live[0]
        for path in (f"/live/{USER}/nope/{live.sid}.ts", f"/live/{USER}/{PASSWORD}/{live.sid}.ts",
                     f"/movie/{USER}/nope/{live.sid}.mp4", f"/series/{USER}/nope/1.mp4"):
            answer = client.get(base + path, allow_redirects=False)
            assert answer.status_code == 429, path
            assert 0 < int(answer.headers["Retry-After"]) <= 60
        assert server.status()["refused"] == sharing.LOGIN_FAILURES
        assert server._xmltv is None                     # nothing behind the login was started
        # … until the window has passed; a good login then forgets the misses.
        with server._lock:
            server._failed["127.0.0.1"] = __import__("collections").deque(
                [time.time() - sharing.LOGIN_WINDOW - 1] * sharing.LOGIN_FAILURES)
        assert _api(client, base).json()["user_info"]["auth"] == 1
        with server._lock:
            assert "127.0.0.1" not in server._failed
        # Every guarded surface answers a miss with the plain refusal again …
        for path in ("/get.php", "/xmltv.php", "/panel_api.php",
                     "/player_api.php?username=&password=&action=get_live_streams"):
            assert client.get(base + path).status_code == 401, path
            with server._lock:
                server._failed.clear()
        for path in (f"/live/{USER}/nope/{live.sid}.ts", f"/live/x/{PASSWORD}/{live.sid}.ts",
                     f"/movie/{USER}/nope/{live.sid}.mp4", f"/series/{USER}/nope/1.mp4"):
            assert client.get(base + path, allow_redirects=False).status_code == 401, path
            with server._lock:
                server._failed.clear()
        # … and one address guessing says nothing about another.
        assert server.login("192.168.1.44", USER, PASSWORD) == (True, 0)
        answer = _api(client, base, "make_admin")
        assert answer.status_code == 400 and answer.json() == {"error": "Unknown action"}
        assert server.status()["handouts"] == 0
    finally:
        mgr.shutdown()


def test_the_xtream_documents_and_the_stream_addresses(tmp_path, servers, client, monkeypatch):
    mgr = _catalog_manager(tmp_path)
    try:
        _guide(mgr, title="On now")
        server = servers(mgr)
        base = _base(server)
        cat = server.catalog()
        login = _api(client, base).json()
        assert login["user_info"]["username"] == USER and login["user_info"]["auth"] == 1
        assert login["user_info"]["max_connections"] == "4"
        assert login["server_info"]["url"] == "127.0.0.1" and login["server_info"]["port"] == str(server.port)
        assert login["server_info"]["server_protocol"] == "http"
        assert [c["category_name"] for c in _api(client, base, "get_live_categories").json()] == [
            "Bob", "News", "Radio", "Sport"]
        assert [c["category_name"] for c in _api(client, base, "get_vod_categories").json()] == ["VOD|Movies"]
        assert [c["category_name"] for c in _api(client, base, "get_series_categories").json()] == ["VOD|Series"]
        live = _api(client, base, "get_live_streams").json()
        assert [r["stream_id"] for r in live] == [e.sid for e in cat.live]
        assert live[0]["epg_channel_id"] == "news.tv" and live[0]["stream_icon"] == "http://p/n.png"
        assert live[1]["epg_channel_id"] == ""                 # no guide channel for that one
        vod = _api(client, base, "get_vod_streams").json()
        assert vod[0]["stream_id"] == cat.movies[0].sid and vod[0]["container_extension"] == "mkv"
        shows = _api(client, base, "get_series").json()
        assert shows[0]["series_id"] == cat.shows[0].sid and shows[0]["name"] == "Show"
        info = _api(client, base, "get_series_info", series_id=cat.shows[0].sid).json()
        assert [e["id"] for e in info["episodes"]["1"]] == [str(e.sid) for e in cat.shows[0].episodes]
        assert info["episodes"]["1"][0]["name"] == "Pilot" and info["episodes"]["1"][1]["name"] == "S01E02"
        movie = _api(client, base, "get_vod_info", vod_id=cat.movies[0].sid).json()
        assert movie["info"]["name"] == "Film A" and movie["movie_data"]["container_extension"] == "mkv"
        assert _api(client, base, "get_vod_info", vod_id=cat.live[0].sid).status_code == 404
        assert _api(client, base, "get_vod_info", vod_id="abc").status_code == 404
        assert _api(client, base, "get_series_info", series_id=cat.movies[0].sid).status_code == 404
        listings = _api(client, base, "get_short_epg", stream_id=cat.live[0].sid, limit=2).json()
        assert [r["title"] for r in listings["epg_listings"]] == ["On now"]
        assert listings["epg_listings"][0]["channel_id"] == "news.tv"
        assert _api(client, base, "get_short_epg", stream_id=cat.live[1].sid).json() == {"epg_listings": []}
        assert _api(client, base, "get_simple_data_table", stream_id="x").json() == {"epg_listings": []}
        m3u = client.get(base + "/get.php", params={
            "username": USER, "password": PASSWORD, "type": "m3u_plus", "output": "ts"}).text
        assert m3u.startswith("#EXTM3U\n") and f"\n{base}/live/{USER}/{PASSWORD}/{cat.live[0].sid}.ts\n" in m3u
        assert f"{base}/movie/{USER}/{PASSWORD}/{cat.movies[0].sid}.mkv\n" in m3u
        # An unknown format is the plain one — the same document again, which
        # the per-second limit would otherwise refuse.
        monkeypatch.setattr(sharing, "HEAVY_INTERVAL", 0.0)
        weird = client.get(base + "/get.php", params={"username": USER, "password": PASSWORD,
                                                      "output": "weird"})
        assert weird.status_code == 200
        weird = weird.text
        assert ".weird" not in weird and ".ts\n" in weird
        # The stream addresses redirect to the provider — for the entries a TV
        # can play by itself.
        redirect = client.get(f"{base}/live/{USER}/{PASSWORD}/{cat.by_number['5'].sid}.ts",
                              allow_redirects=False)
        assert redirect.status_code == 302 and redirect.headers["Location"] == "http://p/n.ts"
        assert client.get(f"{base}/live/{USER}/{PASSWORD}/{cat.by_number['5'].sid}.m3u8",
                          allow_redirects=False).headers["Location"] == "http://p/n.ts"
        assert client.get(f"{base}/movie/{USER}/{PASSWORD}/{cat.movies[0].sid}.mkv",
                          allow_redirects=False).headers["Location"] == "http://p/a.mkv"
        episode = cat.shows[0].episodes[0]
        assert client.get(f"{base}/series/{USER}/{PASSWORD}/{episode.sid}.mp4",
                          allow_redirects=False).headers["Location"] == "http://p/e1.mp4"
        # An id is only what it says it is.
        assert client.get(f"{base}/movie/{USER}/{PASSWORD}/{cat.live[0].sid}.mp4",
                          allow_redirects=False).status_code == 404     # a channel is not a movie
        assert client.get(f"{base}/series/{USER}/{PASSWORD}/{cat.shows[0].sid}.mp4",
                          allow_redirects=False).status_code == 404     # a show is not an episode
        assert client.get(f"{base}/live/{USER}/{PASSWORD}/1.ts", allow_redirects=False).status_code == 404
        assert client.get(f"{base}/live/{USER}/{PASSWORD}/x.ts", allow_redirects=False).status_code == 404
        # The guide, behind the same login: asked for, built, asked for again.
        asked = client.get(base + "/xmltv.php", params={"username": USER, "password": PASSWORD})
        assert asked.status_code == 503
        assert _wait_until(lambda: server._xmltv is not None)
        guide = client.get(base + "/xmltv.php", params={"username": USER, "password": PASSWORD})
        assert [c.get("id") for c in ET.fromstring(guide.text).findall("channel")] == ["news.tv"]
    finally:
        mgr.shutdown()


# -- who may ask -----------------------------------------------------------------------

def test_only_allowed_networks_are_answered(tmp_path, servers, client):
    mgr = _catalog_manager(tmp_path)
    try:
        open_server = servers(mgr, networks="any")
        assert client.get(_base(open_server) + "/discover.json").status_code == 200
        closed = servers(mgr, networks="10.0.0.0/8")
        assert client.get(_base(closed) + "/discover.json").status_code == 403
        assert closed.status()["refused"] == 1
        assert client.get(_base(closed) + "/lineup.json").status_code == 403
        assert client.get(
            _base(closed) + f"/live/{USER}/{PASSWORD}/{closed.catalog().live[0].sid}.ts",
            allow_redirects=False).status_code == 403
        # A range the config cannot parse falls back to the private networks.
        fallback = servers(mgr, networks="not-a-network")
        assert client.get(_base(fallback) + "/discover.json").status_code == 200
        assert fallback._networks == sharing.parse_networks("")
    finally:
        mgr.shutdown()


# -- logs ------------------------------------------------------------------------------

def test_no_log_ever_carries_an_address_a_login_or_a_request_path(tmp_path, servers, client, caplog,
                                                                capsys):
    mgr = _catalog_manager(tmp_path)
    try:
        server = servers(mgr)
        base = _base(server)
        caplog.set_level(logging.DEBUG)
        client.get(base + "/player_api.php", params={"username": USER, "password": "wrong"})
        client.get(f"{base}/live/{USER}/{PASSWORD}/5.ts", allow_redirects=False)
        client.get(f"{base}/relay/5.ts?u=http://p/n.ts&e=1&s=" + "0" * 32)
        client.get(base + "/" + "x" * 3000)
        client.get(base + "/auto/v5", allow_redirects=False)
        client.get(base + "/does-not-exist")
        client.post(base + "/lineup.post", data=b"x" * 100000)
        server.stop("")
        ours = "\n".join(record.getMessage() for record in caplog.records
                         if record.name.startswith("iptv."))
        assert "sharing: off" in ours                    # the server did log — and only that
        assert PASSWORD not in ours and USER not in ours
        assert "http://p/" not in ours and "/live/" not in ours and "/relay/" not in ours
        # … nor on the error stream, where the stock server class writes its
        # request lines (an address and a login travel in each of them).
        err = capsys.readouterr().err
        assert PASSWORD not in err and USER not in err
        assert "http://p/" not in err and "/live/" not in err and "/relay/" not in err
        assert "does-not-exist" not in ours and "xxx" not in ours
    finally:
        mgr.shutdown()


# -- relays: what a TV cannot play by itself ---------------------------------------------

class _Provider(BaseHTTPRequestHandler):
    """A stand-in provider on the loopback interface: playlists with
    relative addresses, segments, a key, a raw stream, a film with ranges —
    and everything only for a player that sends the source's header."""
    slow = threading.Event()
    seen = []
    held = []

    def log_message(self, *args):
        return

    def _body(self, status, body, ctype="video/mp2t", extra=None):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Accept-Ranges", "bytes")
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_GET(self):
        _Provider.seen.append((self.path, self.headers.get("User-Agent"), self.headers.get("Range")))
        if self.headers.get("User-Agent") != "SecretUA":
            return self._body(403, b"no")
        self.path = urlsplit(self.path).path          # the query is part of the address, not the route
        if self.path == "/master.m3u8":
            body = (b"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=2000000\n"
                    b"v/720.m3u8?token=abc&x=1\n")
            return self._body(200, body, "application/vnd.apple.mpegurl")
        if self.path == "/v/720.m3u8":
            body = (b"#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:6\n"
                    b'#EXT-X-KEY:METHOD=AES-128,URI="../key.key",IV=0x01\n'
                    b"#EXTINF:6.0,\nseg0.ts\n#EXTINF:6.0,\nseg1.ts\n#EXT-X-ENDLIST\n")
            return self._body(200, body, "application/vnd.apple.mpegurl")
        if self.path.endswith("/seg0.ts"):            # /seg0.ts and the one under /v/
            return self._body(200, b"\x47" + bytes(range(256)) * 99)
        if self.path.endswith("/seg1.ts"):
            return self._body(200, b"\x47" + bytes(range(255, -1, -1)) * 50)
        if self.path == "/key.key":
            return self._body(200, bytes(range(16)), "application/octet-stream")
        if self.path == "/raw.ts":
            return self._body(200, b"\x47RAW" * 8192)
        if self.path == "/start.ts":           # a provider that answers with a redirect
            self.send_response(302)
            self.send_header("Location", "/raw.ts")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if self.path == "/deflate.ts":        # its length is not what arrives after decoding
            return self._body(200, zlib.compress(b"\x47DEF" * 4096), "video/mp2t",
                              {"Content-Encoding": "deflate"})
        if self.path == "/film.mpd":
            return self._body(200, b'<?xml version="1.0"?><MPD></MPD>', "application/dash+xml")
        if self.path == "/slow.ts":
            self.send_response(200)
            self.send_header("Content-Type", "video/mp2t")
            self.end_headers()
            try:
                self.wfile.write(b"\x47" + bytes(16384))     # then silence until the test ends
                _Provider.slow.wait(15)
            except OSError:
                pass
            return
        if self.path == "/hold.ts":
            # A little data, then silence until the one asking lets go or a
            # quarter of a minute passes — and a note of which, and when.
            self.send_response(200)
            self.send_header("Content-Type", "video/mp2t")
            self.end_headers()
            try:
                self.wfile.write(b"\x47" + bytes(16384))
                let_go = bool(select.select([self.connection], [], [], 15.0)[0])
                _Provider.held.append((time.time(), "let go" if let_go else "timed out"))
            except OSError:
                _Provider.held.append((time.time(), "let go"))
            return
        if self.path == "/movie.mp4":
            data = bytes(range(256)) * 64
            byte_range = self.headers.get("Range") or ""
            if byte_range.startswith("bytes="):
                lo, _, hi = byte_range[6:].partition("-")
                lo, hi = int(lo or 0), int(hi or len(data) - 1)
                return self._body(206, data[lo:hi + 1], "video/mp4",
                                  {"Content-Range": f"bytes {lo}-{hi}/{len(data)}"})
            return self._body(200, data, "video/mp4")
        if self.path == "/noext/play":
            return self._body(200, b"#EXTM3U\n#EXTINF:4,\n../seg0.ts\n", "application/octet-stream")
        return self._body(404, b"gone")


@contextmanager
def _provider():
    _Provider.seen = []
    _Provider.slow = threading.Event()
    _Provider.held = []
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Provider)
    threading.Thread(target=lambda: httpd.serve_forever(0.05), daemon=True).start()
    try:
        yield f"http://127.0.0.1:{httpd.server_address[1]}"
    finally:
        _Provider.slow.set()
        httpd.shutdown()
        httpd.server_close()


def _relay_sources(root):
    # The playlist itself sits on the loopback provider: a list from the
    # user's own network may link into it (iptv.health's rule) — a list from
    # the internet may not (test_a_relay_only_goes_where_the_stream_checker_goes).
    locked = _source("locked", user_agent="SecretUA", url=root + "/list.m3u")
    plain = _source("plain", url=root + "/list.m3u")
    rows = [
        {"name": "HLS", "url": root + "/master.m3u8", "group": "Sport", "extra": {"tvg-chno": "7"}},
        {"name": "Raw", "url": root + "/raw.ts", "group": "Sport", "extra": {"tvg-chno": "8"}},
        {"name": "Slow", "url": root + "/slow.ts", "group": "Sport", "extra": {"tvg-chno": "9"}},
        {"name": "Film", "url": root + "/movie.mp4", "group": "Sport", "extra": {"tvg-chno": "10"}},
        {"name": "NoExt", "url": root + "/noext/play", "group": "Sport", "extra": {"tvg-chno": "11"}},
        {"name": "Missing", "url": root + "/gone.ts", "group": "Sport", "extra": {"tvg-chno": "12"}},
        {"name": "Hop", "url": root + "/start.ts", "group": "Sport", "extra": {"tvg-chno": "13"}},
    ]
    return locked, plain, rows


def test_a_playlist_is_rewritten_to_signed_addresses_and_everything_flows(
        tmp_path, servers, client, caplog):
    with _provider() as root, _manager(tmp_path, *_relay_sources(root)[:2]) as mgr:
        locked, _plain, rows = _relay_sources(root)
        _load(mgr, locked, channels=rows)
        server = servers(mgr, max_streams=8)
        base = _base(server)
        cat = server.catalog()
        hls, raw = cat.by_number["7"], cat.by_number["8"]
        assert hls.proxied and raw.proxied and hls.headers == {"User-Agent": "SecretUA"}
        caplog.set_level(logging.DEBUG)
        # The master playlist: every address is this server's, signed.
        master = client.get(f"{base}/live/{USER}/{PASSWORD}/{hls.sid}.m3u8")
        assert master.status_code == 200 and "mpegurl" in master.headers["Content-Type"]
        assert master.headers["Cache-Control"] == "no-cache, no-store"
        assert root not in master.text and master.text.startswith("#EXTM3U\n")
        line = master.text.splitlines()[2]
        assert line.startswith(f"{base}/relay/{hls.sid}.m3u8?t=")
        # The link says nothing about the address it stands for — the provider's
        # own address (and whatever it carries) stays on this PC.
        assert server.relay_target(parse_qs(urlsplit(line).query)["t"][0]) == (
            hls, root + "/v/720.m3u8?token=abc&x=1")
        assert root not in master.text and "/v/" not in master.text
        # Follow it the way a player does.
        variant = client.get(line)
        assert variant.status_code == 200 and root not in variant.text
        addresses = [l for l in variant.text.splitlines() if l and not l.startswith("#")]
        key = [l for l in variant.text.splitlines() if l.startswith("#EXT-X-KEY")][0]
        assert key.startswith('#EXT-X-KEY:METHOD=AES-128,URI="') and key.endswith(',IV=0x01')
        assert f'URI="{base}/relay/{hls.sid}.key?' in key
        assert len(addresses) == 2 and all(a.startswith(f"{base}/relay/{hls.sid}.ts?") for a in addresses)
        first = client.get(addresses[0])
        assert first.status_code == 200 and first.content == b"\x47" + bytes(range(256)) * 99
        assert client.get(addresses[1]).content == b"\x47" + bytes(range(255, -1, -1)) * 50
        assert client.get(key.split('URI="')[1].split('"')[0]).content == bytes(range(16))
        # The provider saw the header the TV could not have sent, and nothing else was asked of it.
        assert [ua for path, ua, _ in _Provider.seen] == ["SecretUA"] * 5
        assert [path for path, _ua, _r in _Provider.seen][:2] == ["/master.m3u8", "/v/720.m3u8?token=abc&x=1"]
        # A raw stream comes through whole, with the provider's content type.
        raw_answer = client.get(f"{base}/live/{USER}/{PASSWORD}/{raw.sid}.ts")
        assert raw_answer.content == b"\x47RAW" * 8192
        assert raw_answer.headers["Content-Type"].startswith("video/mp2t")
        assert raw_answer.headers["Accept-Ranges"] == "bytes"
        assert len(raw_answer.content) == int(raw_answer.headers["Content-Length"])
        # A film answers a range request the way the provider did.
        film = cat.by_number["10"]
        film_url = f"{base}/live/{USER}/{PASSWORD}/{film.sid}.mp4"     # listed as a channel here
        whole = client.get(film_url)
        assert whole.status_code == 200 and len(whole.content) == 16384
        part = client.get(film_url, headers={"Range": "bytes=10-19"})
        assert part.status_code == 206 and part.content == bytes(range(10, 20))
        assert part.headers["Content-Range"] == "bytes 10-19/16384"
        assert ("/movie.mp4", "SecretUA", "bytes=10-19") in _Provider.seen
        head = client.head(f"{base}/live/{USER}/{PASSWORD}/{raw.sid}.ts")
        assert head.status_code == 200 and head.content == b""
        # A playlist served without an extension is still recognised.
        noext = cat.by_number["11"]
        playlist = client.get(f"{base}/live/{USER}/{PASSWORD}/{noext.sid}.ts")
        assert playlist.status_code == 200 and playlist.text.startswith("#EXTM3U")
        assert root not in playlist.text and "/../" not in playlist.text
        noext_line = playlist.text.splitlines()[2]
        assert server.relay_target(parse_qs(urlsplit(noext_line).query)["t"][0]) == (
            noext, root + "/seg0.ts")
        # The provider has nothing: the player is told so.
        missing = cat.by_number["12"]
        assert client.get(f"{base}/live/{USER}/{PASSWORD}/{missing.sid}.ts").status_code == 404
        # (the player has its answer a moment before the relay has let go of its slot)
        assert _wait_until(lambda: all(not s["live"] for s in server.sessions()))
        # Through the HDHomeRun route the same entry is relayed too.
        hdhr = client.get(f"{base}/auto/v7.m3u8")
        assert hdhr.status_code == 200 and root not in hdhr.text
        # Not even the HTTP library's own DEBUG chatter names what the relay
        # fetched from the provider.
        chatter = [r.getMessage() for r in caplog.records if r.name.startswith("urllib3")]
        assert chatter                                        # the library does log (the player's side)
        assert not [m for m in chatter if any(part in m for part in (
            "/master.m3u8", "/720.m3u8", "/seg0.ts", "/seg1.ts", "/key.key", "/raw.ts",
            "/movie.mp4", "/noext/play", "/gone.ts"))]


def test_a_relay_address_must_come_from_this_server(tmp_path, servers, client):
    """A relay link is a random token this server keeps: nothing in it can be
    worked out from another one, an address in the clear is not a link, and
    a link dies with its entry's mode, its time, or the server."""
    with _provider() as root, _manager(tmp_path, *_relay_sources(root)[:2]) as mgr:
        locked, _plain, rows = _relay_sources(root)
        _load(mgr, locked, channels=rows)
        server = servers(mgr)
        base = _base(server)
        hls = server.catalog().by_number["7"]
        good = client.get(f"{base}/live/{USER}/{PASSWORD}/{hls.sid}.m3u8").text.splitlines()[2]
        query = parse_qs(urlsplit(good).query)
        token = query["t"][0]
        assert set(query) == {"t"} and len(token) >= 20
        assert client.get(good).status_code == 200
        other = "A" if token[-1] != "A" else "B"
        forged = [
            f"{base}/relay/{hls.sid}.ts?t={'x' * 24}",                      # a made-up link
            f"{base}/relay/{hls.sid}.ts?t={token[:-1]}{other}",             # this one, one character off
            f"{base}/relay/{hls.sid}.ts?u={root}/raw.ts&e=9999999999&s={'0' * 32}",   # an address in the clear is no link
            f"{base}/relay/{hls.sid}.ts",                                   # no link at all
            f"{base}/relay/{hls.sid}.ts?t=",
            f"{base}/relay/{hls.sid + 1}.ts?t={token}",                     # another entry's number
            f"{base}/relay/notanumber.ts?t={token}",
        ]
        for address in forged:
            answer = client.get(address)
            assert answer.status_code == 403, address
        # A link for an entry that is no longer sent through this PC is dead …
        # (the entry's own flag, as a new catalog would set it: a catalog of
        # another mode is never installed — see the mode-change test)
        hls.proxied = False
        assert client.get(good).status_code == 403
        hls.proxied = True
        assert client.get(good).status_code == 200                        # … and lives again with the mode
        # … and so is one that ran out of time.
        with server._lock:
            sid, url, _until = server._relays[token]
            server._relays[token] = (sid, url, time.time() - 1)
        assert client.get(good).status_code == 403
        assert len(_Provider.seen) == 3                 # the two playlists, then the same one once more: nothing else
        # The link table is bounded: when a link is made past the bound, what
        # expired goes first …
        with server._lock:
            for n in range(sharing.RELAY_LINKS + 10):
                server._relays[f"old{n}"] = (hls.sid, root + "/raw.ts", 1.0)      # long expired
        fresh = server.link_relay(root + "/raw.ts", hls, "ts", base)
        with server._lock:
            assert len(server._relays) < 20 and not [key for key in server._relays if key.startswith("old")]
        assert client.get(fresh).status_code == 200
        # … and if nothing has, the oldest links go.
        with server._lock:
            server._relays.clear()
            for n in range(sharing.RELAY_LINKS + 10):
                server._relays[f"new{n}"] = (hls.sid, root + "/raw.ts", time.time() + 100 + n)
        newest = server.link_relay(root + "/raw.ts", hls, "ts", base)
        with server._lock:
            assert len(server._relays) == sharing.RELAY_LINKS
            assert "new0" not in server._relays and "new10" not in server._relays
            assert "new11" in server._relays
        assert client.get(newest).status_code == 200
        assert _Provider.seen[-1] == ("/raw.ts", "SecretUA", None)
        # Nothing on disk is served either.
        assert client.get(base + "/relay/" + USER + ".ts").status_code == 403
        assert client.get(base + "/../sharing.py").status_code == 404


def test_the_cap_and_the_stop_button_govern_what_flows_through_this_pc(
        tmp_path, servers, client, monkeypatch):
    monkeypatch.setattr(sharing, "STREAM_GRACE", 2)
    with _provider() as root, _manager(tmp_path, *_relay_sources(root)[:2]) as mgr:
        locked, plain, rows = _relay_sources(root)
        _load(mgr, locked, channels=rows)
        _load(mgr, plain, channels=[{"name": "Free", "url": "http://p/x.ts",
                                     "extra": {"tvg-chno": "20"}}])
        server = servers(mgr, max_streams=1)
        base = _base(server)
        cat = server.catalog()
        slow, raw = cat.by_number["9"], cat.by_number["8"]
        # One stream through this PC at a time: the slow one holds the slot.
        held, statuses = [], []

        def _pull(sid, keep):
            answer = client.get(f"{base}/live/{USER}/{PASSWORD}/{sid}.ts", stream=True)
            statuses.append(answer.status_code)
            if keep:
                held.append(answer.content)
            else:
                answer.close()

        reader = threading.Thread(target=_pull, args=(slow.sid, True), daemon=True)
        reader.start()
        assert _wait_until(lambda: server.active_streams() == 1)
        session = server.sessions()[0]
        assert session["ip"] == "127.0.0.1" and session["sid"] == slow.sid
        assert session["name"] == "Slow" and session["live"] is True
        # The cap counts players: a second player is refused until the slot
        # is free …
        with pytest.raises(sharing._Refused) as refused:
            server._admit("10.0.0.9", raw)
        assert refused.value.status == 429 and refused.value.retry_after == 30
        # … while the same player may pull whatever it likes — zapping
        # through channels is not five players.
        other = client.get(f"{base}/live/{USER}/{PASSWORD}/{raw.sid}.ts", stream=True)
        assert other.status_code == 200
        other.close()
        assert server.active_streams() == 1
        again = threading.Thread(target=_pull, args=(slow.sid, False), daemon=True)
        again.start()
        assert _wait_until(lambda: len(statuses) == 2)
        assert statuses == [200, 200] and server.active_streams() == 1
        assert server.sessions()[0]["sid"] == slow.sid        # what it asked for last
        # A redirect costs nothing: it is handed out over the cap.
        free = server.catalog().by_number["20"]
        assert client.get(f"{base}/auto/v20", allow_redirects=False).status_code == 302
        # Stop it: the stream ends at once and that player is refused for a while.
        assert server.kill("10.0.0.9", slow.sid) is False     # not a player
        assert server.kill("127.0.0.1", 999999) is False      # not something it asked for
        stopped = time.time()
        assert server.kill("127.0.0.1", slow.sid) is True
        reader.join(timeout=5)
        again.join(timeout=5)
        assert not reader.is_alive() and not again.is_alive()
        assert time.time() - stopped < 4                   # ended at once, not at a provider timeout
        assert held and len(held[0]) >= 8192               # what came before the Stop …
        assert server.blocked_for("127.0.0.1")
        assert client.get(f"{base}/live/{USER}/{PASSWORD}/{raw.sid}.ts").status_code == 429
        # The admission itself refuses that player too, whoever asks for it.
        with pytest.raises(sharing._Refused) as refused:
            server._admit("127.0.0.1", raw)
        assert refused.value.status == 429 and refused.value.retry_after == sharing.BLOCK_SECONDS
        assert client.get(f"{base}/auto/v20", allow_redirects=False).status_code == 429
        assert client.get(base + "/lineup.json").status_code == 200     # the lists stay readable
        assert server.active_streams() == 0                # the stopped stream's slot is free at once
        # Once the refusal is over, streams flow again.
        with server._lock:
            server._blocked["127.0.0.1"] = time.time() - 1
        assert client.get(f"{base}/live/{USER}/{PASSWORD}/{raw.sid}.ts").status_code == 200
        assert _wait_until(lambda: server.active_streams() == 0, 15)   # idle ones are forgotten
        assert server.sessions() == []
        # What was stopped is not resumed from the old session.
        fresh = client.get(f"{base}/live/{USER}/{PASSWORD}/{slow.sid}.ts", stream=True)
        assert fresh.status_code == 200
        fresh.close()


def test_a_provider_that_is_down_is_reported_not_hung(tmp_path, servers, client):
    home = _source("locked", user_agent="SecretUA", url="http://127.0.0.1:9/list.m3u")
    with _manager(tmp_path, home) as mgr:
        probe = socket.socket()
        probe.bind(("127.0.0.1", 0))
        dead_port = probe.getsockname()[1]            # nothing listens here
        probe.close()
        _load(mgr, mgr.sources[0], channels=[
            {"name": "Down", "url": f"http://127.0.0.1:{dead_port}/x.ts", "group": "G"},
            {"name": "Plain", "url": "http://p/x.ts", "group": "G"}])
        server = servers(mgr, proxy_mode="always")
        base = _base(server)
        down = server.catalog().by_number["1"]
        assert down.proxied
        started = time.time()
        answer = client.get(f"{base}/live/{USER}/{PASSWORD}/{down.sid}.ts")
        assert answer.status_code == 502 and time.time() - started < 20
        assert _wait_until(lambda: all(not s["live"] for s in server.sessions()))
        # "Only hand out addresses": nothing is relayed, whatever the entry.
        never = servers(mgr, proxy_mode="never")
        assert never.catalog().by_number["1"].proxied is False
        assert client.get(f"{_base(never)}/auto/v1", allow_redirects=False).status_code == 302
        # A source without the header is not relayed in "auto" …
        auto = servers(mgr, proxy_mode="auto")
        assert auto.catalog().by_number["1"].proxied is True      # its source names one
        assert auto.catalog().by_number["2"].proxied is True


# -- where a relay may go --------------------------------------------------------------

class _Answer:
    """What a (faked) provider answered: just what the relay reads."""

    def __init__(self, status, headers=None, body=b"", peer=None):
        self.status_code = status
        self.headers = headers or {}
        self.url = ""
        self.closed = False
        self._body = body
        if peer is not None:
            # Who ACTUALLY answered (the connection's peer) — what is looked
            # at again once the request was made.
            sock = SimpleNamespace(getpeername=lambda: (peer, 443))
            self.raw = SimpleNamespace(_connection=SimpleNamespace(sock=sock))

    def close(self):
        self.closed = True

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def iter_content(self, chunk_size=1):
        yield self._body


def test_a_relay_only_goes_where_the_stream_checker_goes(
        tmp_path, servers, client, monkeypatch):
    """A playlist fetched from the internet may not make this PC fetch what
    is inside the user's own network or on its own disk — the stream
    checker's rule (iptv.health), checked again at every redirect hop. A
    playlist that came from the user's own network is a home-server setup
    and may."""
    with _provider() as root:
        # … A list from the internet whose entries point at this PC's network
        # and at files: nothing is fetched for any of them.
        web = _source("web", kind="m3u_url", url="https://provider.example/list.m3u",
                      user_agent="SecretUA")
        with _manager(tmp_path, web) as mgr:
            _load(mgr, web, channels=[
                {"name": "Lan", "url": root + "/raw.ts", "group": "G"},
                {"name": "Localhost", "url": root.replace("127.0.0.1", "localhost") + "/raw.ts",
                 "group": "G"},
                {"name": "File", "url": "file:///C:/Windows/win.ini", "group": "G"},
                {"name": "Share", "url": "file://nas/media/film.mp4", "group": "G"},
            ])
            server = servers(mgr, proxy_mode="auto")
            base = _base(server)
            cat = server.catalog()
            assert len(cat.live) == 4 and all(e.proxied for e in cat.live)   # each needs the header
            for entry in cat.live:
                answer = client.get(f"{base}/live/{USER}/{PASSWORD}/{entry.sid}.ts")
                assert answer.status_code == 403, entry.name
            assert client.get(f"{base}/auto/v3", allow_redirects=False).status_code == 403
            assert client.get(f"{base}/auto/v4.mp4", allow_redirects=False).status_code == 403
            assert _Provider.seen == []                       # the provider was never asked
            assert _wait_until(lambda: all(not row["live"] for row in server.sessions()))
        # … The same rule at every hop: a public address that redirects into
        # the network (or to a file, or to another scheme) is not followed.
        public = _source("cdn", kind="m3u_url", url="https://provider.example/list.m3u",
                         user_agent="SecretUA")
        with _manager(tmp_path, public) as mgr, monkeypatch.context() as scoped:
            _load(mgr, public, channels=[
                {"name": "A", "url": "https://cdn.example/a.ts", "group": "G"},
                {"name": "B", "url": "https://cdn.example/b.ts", "group": "G"},
                {"name": "C", "url": "https://cdn.example/loop.ts", "group": "G"},
            ])
            server = servers(mgr, proxy_mode="always")
            base = _base(server)
            cat = server.catalog()
            calls, answers = [], []

            class _Transport:
                """The relay's view of the provider: answers are staged by the test."""
                RequestException = requests.RequestException

                @staticmethod
                def get(url, headers=None, stream=True, timeout=None, allow_redirects=True,
                        proxies=None, verify=True):
                    assert allow_redirects is False        # hops are followed by hand, each one checked
                    assert proxies == {"http": None, "https": None}   # straight to the provider, never a proxy
                    assert verify is True                   # … over a certificate that is trusted
                    calls.append(url)
                    return answers.pop(0)

            scoped.setattr(sharing, "requests", _Transport)
            scoped.setattr(sharing, "host_is_private",
                           lambda host, port=80: host != "cdn.example")
            a, c = cat.by_number["1"], cat.by_number["3"]

            def _ask(entry, *sequence):
                del calls[:]
                answers[:] = list(sequence)
                return client.get(f"{base}/live/{USER}/{PASSWORD}/{entry.sid}.ts")

            answer = _ask(a, _Answer(302, {"Location": "http://192.168.1.1/router"}))
            assert answer.status_code == 403 and calls == ["https://cdn.example/a.ts"]
            answer = _ask(a, _Answer(302, {"Location": "file:///C:/Windows/win.ini"}))
            assert answer.status_code == 403 and calls == ["https://cdn.example/a.ts"]
            answer = _ask(a, _Answer(302, {"Location": "ftp://cdn.example/a.ts"}))
            assert answer.status_code == 403 and calls == ["https://cdn.example/a.ts"]
            answer = _ask(a, _Answer(302, {}))                          # a redirect to nowhere
            assert answer.status_code == 502 and calls == ["https://cdn.example/a.ts"]
            # … and so is a name that answered public for the check and from
            # inside the network for the request: who ACTUALLY answered counts.
            inside = _Answer(200, {"Content-Type": "video/mp2t"}, b"DATA", peer="192.168.0.7")
            answer = _ask(a, inside)
            assert answer.status_code == 403 and answer.content != b"DATA"
            assert calls == ["https://cdn.example/a.ts"] and inside.closed
            # A public redirect to a public address is followed, and the answer flows.
            answer = _ask(a, _Answer(302, {"Location": "https://cdn.example/b.ts"}),
                          _Answer(200, {"Content-Type": "video/mp2t"}, b"DATA"))
            assert answer.status_code == 200 and answer.content == b"DATA"
            assert answer.headers["Content-Type"] == "video/mp2t"
            assert calls == ["https://cdn.example/a.ts", "https://cdn.example/b.ts"]
            # A redirect that never ends is cut off, not followed forever.
            answer = _ask(c, *[_Answer(302, {"Location": "https://cdn.example/loop.ts"})
                               for _ in range(20)])
            assert answer.status_code == 502
            assert calls == ["https://cdn.example/loop.ts"] * (sharing.MAX_REDIRECTS + 1)
            assert _wait_until(lambda: all(row["live"] is False for row in server.sessions()))
        # … A list from the user's own network may link inside it: the
        # provider's own redirect is followed and the stream comes through.
        locked, _plain, rows = _relay_sources(root)
        with _manager(tmp_path, locked) as mgr:
            _load(mgr, locked, channels=rows)
            server = servers(mgr)
            base = _base(server)
            hop = server.catalog().by_number["13"]
            answer = client.get(f"{base}/live/{USER}/{PASSWORD}/{hop.sid}.ts")
            assert answer.status_code == 200 and answer.content == b"\x47RAW" * 8192
            assert _Provider.seen == [("/start.ts", "SecretUA", None), ("/raw.ts", "SecretUA", None)]
            # A proxy the system names is not between the relay and the
            # provider: the player it stands in for connects straight, and so
            # does the relay (through a local proxy every provider would answer
            # from a private address, and every relay would be refused).
            with _stand_in_proxy() as (proxy, asked), monkeypatch.context() as scoped:
                scoped.setattr("requests.sessions.get_environ_proxies",
                               lambda url, no_proxy=None: {"http": proxy, "https": proxy})
                del _Provider.seen[:]
                answer = client.get(f"{base}/live/{USER}/{PASSWORD}/{hop.sid}.ts")
            assert answer.status_code == 200 and answer.content == b"\x47RAW" * 8192
            assert asked == [] and _Provider.seen == [("/start.ts", "SecretUA", None),
                                                      ("/raw.ts", "SecretUA", None)]


def test_what_a_relay_asks_of_the_library_and_what_it_tries_twice(monkeypatch):
    """The relay's request, one hop at a time: straight to the provider
    (never a proxy), verified — and only a certificate failure is tried once
    more without verifying it, the way the stream checker does; the players
    play such streams, and a relay is the player's leg."""
    seen = []

    class _Transport:
        @staticmethod
        def get(url, headers=None, **kw):
            seen.append(dict(kw, headers=headers))
            if kw.get("verify", True):
                raise requests.exceptions.SSLError("CERTIFICATE_VERIFY_FAILED")
            return "ANSWER"

    monkeypatch.setattr(sharing, "requests", _Transport)
    headers = {"User-Agent": "VLC", "Accept": "*/*"}
    assert sharing._fetch_upstream("https://cdn.example/a.ts", headers) == "ANSWER"
    asked = {"headers": headers, "stream": True, "timeout": (10, 10),
             "allow_redirects": False, "proxies": {"http": None, "https": None}}
    assert seen == [dict(asked), dict(asked, verify=False)]    # verified first, unverified only after

    # Nothing else is tried twice …
    for exc in (requests.exceptions.ConnectTimeout("slow"), requests.exceptions.ConnectionError("down")):
        seen.clear()

        class _Fails:
            @staticmethod
            def get(url, headers=None, **kw):
                seen.append(kw)
                raise exc
        monkeypatch.setattr(sharing, "requests", _Fails)
        with pytest.raises(type(exc)):
            sharing._fetch_upstream("https://cdn.example/a.ts", headers)
        assert len(seen) == 1, exc
    # … and a certificate that fails unverified too is the caller's to report.
    seen.clear()

    class _Never:
        @staticmethod
        def get(url, headers=None, **kw):
            seen.append(kw)
            raise requests.exceptions.SSLError("handshake failed")
    monkeypatch.setattr(sharing, "requests", _Never)
    with pytest.raises(requests.exceptions.SSLError):
        sharing._fetch_upstream("https://cdn.example/a.ts", headers)
    assert len(seen) == 2


def test_an_account_inside_an_address_is_seen_however_it_is_written(tmp_path):
    """An Xtream panel puts the account into every address, encoded the way
    an address has to encode it. Such an entry is relayed — never handed
    out as a redirect, whoever asks."""
    acct = _source("acct", kind="xtream", username="me@x", password="p w/1")
    other = _source("o", kind="xtream", username="bob", password="s3cret")
    # The source's own login, in the address however it is written …
    assert sc._seems_embedded("http://h/play/12.ts?u=me%40x&p=p%20w%2F1", acct)
    assert sc._seems_embedded("http://h/play/12.ts?u=me@x&p=p w/1", acct)
    assert not sc._seems_embedded("http://h/play/12.ts?u=bob&p=s3cret", acct)     # someone else's login
    assert not sc._seems_embedded("http://h/play/12.ts?u=bob", _source("half", username="bob"))
    # … and Xtream's shape gives an account away whatever the login is.
    for url in ("http://h:8080/live/me%40x/p%20w%2F1/12.ts", "http://h:8080/live/me@x/p w/1/12.ts",
                "http://h:8080/live/bob/s3cret/12.ts", "http://h/live/x/y/z.m3u8"):
        assert sc._seems_embedded(url, acct), url
        assert sc._seems_embedded(url, other) and sc._seems_embedded(url, _source("any")), url
    assert not sc._seems_embedded("http://h:8080/live/bob/12.ts", _source("half", username="bob"))
    # A paid list handed out as a playlist: its lines carry the login the
    # playlist itself was fetched with — and Xtream's shape, whatever the login.
    paid = _source("paid", kind="m3u_url",
                   url="http://host:8080/get.php?username=bob&password=s3cret&type=m3u_plus")
    assert sc._account_of(paid) == ("bob", "s3cret")
    assert sc._seems_embedded("http://host:8080/live/bob/s3cret/12.ts", paid)
    assert sc._seems_embedded("http://host:8080/movie/bob/s3cret/44.mp4", paid)
    any_source = _source("any", kind="m3u_url", url="https://list.example/tv.m3u")
    assert sc._account_of(any_source) == ("", "")
    assert sc._seems_embedded("http://host:8080/live/me/secret/12.ts", any_source)
    assert sc._seems_embedded("http://host:8080/series/al/wood/7.mp4", any_source)
    for shape in ("http://cdn.example/hls/ch.m3u8?token=abc", "http://cdn.example/play?TOKEN=abc",
                  "http://cdn.example/get?key=abc&x=1", "http://x/y?auth=&z=1",
                  "http://x/get.php?username=bob&password=s3cret&type=m3u_plus",
                  "http://p/live/hls/ch1/index.m3u8"):       # Xtream's shape, account or not: relayed to be safe
        assert sc._seems_embedded(shape, any_source), shape
    for plain in ("http://p/n.ts", "http://p/live.m3u8", "http://192.168.1.5:9981/stream/5",
                  "http://p/hls/ch/index.m3u8?quality=hd"):
        assert not sc._seems_embedded(plain, any_source), plain
    with _manager(tmp_path, acct) as mgr:
        _load(mgr, acct, channels=[
            {"name": "Encoded", "url": "http://h:8080/live/me%40x/p%20w%2F1/12.ts", "group": "G"}])
        assert sc.build(mgr, "auto").live[0].proxied is True
        assert sc.build(mgr, "never").live[0].proxied is False    # the user's explicit choice
    tokened = _source("tok", kind="m3u_url", url="https://list.example/tv.m3u")
    with _manager(tmp_path, tokened) as mgr:
        _load(mgr, tokened, channels=[
            {"name": "Tokened", "url": "http://cdn.example/hls/ch.m3u8?token=abc"},
            {"name": "Open", "url": "http://cdn.example/open.ts"}])
        auto = {e.name: e.proxied for e in sc.build(mgr, "auto").live}
        assert auto == {"Tokened": True, "Open": False}


def test_a_login_that_is_not_plain_text_is_refused_not_an_error(tmp_path, servers, client):
    """Whatever text a player puts where the login goes, the answer is the
    plain refusal — never a server error."""
    mgr = _catalog_manager(tmp_path)
    try:
        server = servers(mgr)
        base = _base(server)
        denied = {"user_info": {"auth": 0}}
        for query in ({"username": "\u00fcs", "password": PASSWORD},
                      {"username": USER, "password": "p\u00e4ss \u4e00"}):
            answer = client.get(base + "/player_api.php", params=query)
            assert answer.status_code == 401 and answer.json() == denied, query
        live = server.catalog().live[0]
        assert client.get(base + f"/live/\u00fcs/{PASSWORD}/{live.sid}.ts",
                          allow_redirects=False).status_code == 401
        # A signature of the right length that is not plain text is simply
        # not the signature.
        forged = client.get(base + f"/relay/{live.sid}.ts?u=http://p/n.ts&e=9999999999&s=" + "\u00df" * 32)
        assert forged.status_code == 403
        assert server.authorized("\u00fcs", PASSWORD) is False
        assert server.authorized(USER, "p\u00e4ss") is False
        assert server.authorized(USER, PASSWORD) is True
        assert _api(client, base).json()["user_info"]["auth"] == 1      # the login itself still works
    finally:
        mgr.shutdown()


def test_a_redirect_carries_an_address_a_player_can_use_and_nothing_else(
        tmp_path, servers, client):
    plain = _source("plain")
    with _manager(tmp_path, plain) as mgr:
        _load(mgr, plain, channels=[
            {"name": "Space", "url": "http://p/a b/\u0444.ts", "group": "G", "extra": {"tvg-chno": "1"}},
            {"name": "Ctl", "url": "http://p/x.ts\r\nX-Injected: yes", "group": "G",
             "extra": {"tvg-chno": "2"}},
            {"name": "Kept", "url": "http://p/a%20b/%D1%84.ts?x=1&y=2#f", "group": "G",
             "extra": {"tvg-chno": "3"}},
        ])
        server = servers(mgr)
        base = _base(server)
        assert [e.proxied for e in server.catalog().live] == [False, False, False]
        answer = client.get(base + "/auto/v1", allow_redirects=False)
        assert answer.status_code == 302 and answer.headers["Location"] == "http://p/a%20b/%D1%84.ts"
        answer = client.get(base + "/auto/v2", allow_redirects=False)
        assert answer.status_code == 404 and "X-Injected" not in answer.headers
        answer = client.get(base + "/auto/v3", allow_redirects=False)
        assert answer.headers["Location"] == "http://p/a%20b/%D1%84.ts?x=1&y=2#f"   # encoded stays as it is
        assert client.get(base + "/auto/v2.m3u8", allow_redirects=False).status_code == 404
        assert client.get(base + f"/live/{USER}/{PASSWORD}/{server.catalog().by_number['2'].sid}.ts",
                          allow_redirects=False).status_code == 404


# -- what the second security pass pinned --------------------------------------------------

def test_the_device_id_is_this_install_s_own_and_never_made_of_the_password():
    """The id in every discovery reply is a random number of this install's:
    the same from one start to the next whatever the sharing password is."""
    def _server(password, device_id):
        server = sharing.ShareServer(None)
        with server._lock:
            server._settings = sharing.ShareSettings(password=password, device_id=device_id)
        return server
    kept = _server("one-pass-123", "00ff00ff")
    assert kept.device_hex == "00FF00FF" and kept.device_number == int("00FF00FF", 16)
    assert _server("another-pass", "00ff00ff").device_hex == kept.device_hex
    assert kept.device_uuid == sc.device_uuid("00FF00FF")
    drawn = _server("one-pass-123", "")
    assert sharing.valid_device_id(drawn.device_hex) and drawn.device_hex == drawn.device_hex
    assert sharing.valid_device_id(_server("one-pass-123", "not hex").device_hex)


def test_a_failing_start_leaves_nothing_half_open(tmp_path, monkeypatch):
    """When the serving thread cannot be started nothing stays open — and
    stopping does not wait for a loop that never ran (that froze the GUI)."""
    mgr = _catalog_manager(tmp_path)
    server = sharing.ShareServer(mgr)
    settings = sharing.ShareSettings(enabled=True, host="127.0.0.1", port=0, ssdp_port=0,
                                     discover_port=0, multicast=False, discovery=False,
                                     username=USER, password=PASSWORD)
    real = threading.Thread.start

    def no_http_thread(self):
        if self.name == "iptv-share-http":
            raise RuntimeError("can't start new thread")
        return real(self)

    monkeypatch.setattr(threading.Thread, "start", no_http_thread)
    try:
        with pytest.raises(RuntimeError):
            server.start(settings)
        assert not server.running and server._httpd is None and server._thread is None
        started = time.time()
        server.stop("")
        assert time.time() - started < 3
        monkeypatch.setattr(threading.Thread, "start", real)
        assert server.start(settings)                   # the next start is a clean one
        assert server._httpd.server_name == "deepflux"   # no name lookup happened on the way
    finally:
        monkeypatch.setattr(threading.Thread, "start", real)
        server.stop("")
        mgr.shutdown()


def test_this_pc_s_addresses_are_found_off_the_calling_thread(tmp_path, monkeypatch):
    """Finding this PC's addresses asks DNS — that must never run on the
    thread that starts the server (the GUI's)."""
    mgr = _catalog_manager(tmp_path)
    seen, gate = [], threading.Event()

    def slow():
        gate.wait(5)
        seen.append(threading.current_thread().name)
        return ["192.168.1.9"]

    monkeypatch.setattr(sharing, "local_addresses", slow)
    real_server = sharing._Server

    class _LoopbackOnly(real_server):          # the test never binds every interface
        def __init__(self, address, handler, share):
            super().__init__(("127.0.0.1", address[1]), handler, share)

    monkeypatch.setattr(sharing, "_Server", _LoopbackOnly)
    server = sharing.ShareServer(mgr)
    settings = sharing.ShareSettings(enabled=True, host="0.0.0.0", port=0, ssdp_port=0,
                                     discover_port=0, multicast=False, discovery=False,
                                     username=USER, password=PASSWORD)
    try:
        assert server.start(settings)
        assert seen == [] and server.addresses == []        # nothing was waited for
        gate.set()
        assert _wait_until(lambda: server.addresses == ["192.168.1.9"])
        assert seen == ["iptv-share-addresses"]
        assert server.status()["addresses"] == ["192.168.1.9"]
    finally:
        gate.set()
        server.stop("")
        mgr.shutdown()


def test_connections_are_bounded_per_address_and_by_time(tmp_path, servers, client, monkeypatch):
    """One address cannot hold every connection slot — nor can a connection
    that never finishes its request hold one for long."""
    monkeypatch.setattr(sharing, "HEAD_DEADLINE", 0.5)
    monkeypatch.setattr(sharing, "BODY_DEADLINE", 0.5)
    mgr = _catalog_manager(tmp_path)
    try:
        server = servers(mgr)
        base, port = _base(server), server.port
        held = []
        for _ in range(sharing.PER_ADDRESS_CONNECTIONS):
            held.append(socket.create_connection(("127.0.0.1", port)))
        # The next connection from this address is closed at once …
        with socket.create_connection(("127.0.0.1", port)) as extra:
            extra.settimeout(5)
            assert extra.recv(1) == b""
        assert server.status()["refused"] == 1
        # … while the ones holding their peace lose their slot when the
        # deadline passes, whatever they might still have sent.
        for sock in held:
            sock.settimeout(5)
            assert sock.recv(1) == b""
            sock.close()
        assert _wait_until(lambda: not server._httpd._by_ip)
        # A body that never arrives gets the same deadline.
        started = time.time()
        with socket.create_connection(("127.0.0.1", port)) as slow:
            slow.settimeout(5)
            slow.sendall(b"POST /lineup.post HTTP/1.0\r\nContent-Length: 60000\r\n\r\n")
            assert slow.recv(1) == b""
        assert time.time() - started < 4
        # A request that arrives in time is answered as before.
        with socket.create_connection(("127.0.0.1", port)) as quick:
            quick.settimeout(5)
            quick.sendall(b"GET /discover.json HTTP/1.0\r\n\r\n")
            answer = b""
            while True:
                chunk = quick.recv(65536)
                if not chunk:
                    break
                answer += chunk
        assert answer.startswith(b"HTTP/1.0 200 OK\r\n") and b"hdhomerun_atsc" in answer
        assert client.get(base + "/discover.json").status_code == 200
    finally:
        for sock in held:
            sock.close()
        mgr.shutdown()


def test_big_documents_are_built_once_sent_as_kept_bytes_and_not_too_often(
        tmp_path, servers, client, monkeypatch):
    mgr = _catalog_manager(tmp_path)
    try:
        server = servers(mgr)
        base = _base(server)
        first = _api(client, base, "get_live_streams")
        assert first.status_code == 200 and len(first.json()) == 7
        cat = server.catalog()
        assert isinstance(cat.documents.get("get_live_streams"), bytes)
        lineup = client.get(base + "/lineup.json")
        m3u = client.get(base + "/get.php", params={"username": USER, "password": PASSWORD})
        assert lineup.status_code == 200 and m3u.status_code == 200
        # The same big document is not sent twice in a roll to one address …
        again = _api(client, base, "get_live_streams")
        assert again.status_code == 429 and again.headers["Retry-After"] == "2"
        assert client.get(base + "/lineup.json").status_code == 429
        # … another one is another one.
        assert _api(client, base, "get_vod_streams").status_code == 200
        # And what was built once is sent as it was kept: nothing is built again.
        # … a different format of the playlist is a different document.
        other_format = client.get(base + "/get.php", params={"username": USER, "password": PASSWORD,
                                                             "output": "m3u8"})
        assert other_format.status_code == 200 and ".m3u8\n" in other_format.text
        # "output" names one of two documents. The value as sent used to NAME
        # the document: a client could ask for endless "new" ones and have
        # each built and kept.
        for n in range(12):
            client.get(base + "/get.php", params={"username": USER, "password": PASSWORD,
                                                  "output": f"x{n}"})
        assert sorted(key.rsplit("|", 1)[-1] for key in cat.documents
                      if key.startswith("m3u|")) == ["m3u8", "ts"]
        monkeypatch.setattr(sharing, "HEAVY_INTERVAL", 0.0)
        for name in ("xtream_live", "xtream_vod", "hdhr_lineup", "xtream_m3u"):
            monkeypatch.setattr(sc, name, lambda *a, **k: pytest.fail("built again"))
        assert _api(client, base, "get_live_streams").content == first.content
        assert _api(client, base, "get_vod_streams").status_code == 200
        assert client.get(base + "/lineup.json").content == lineup.content
        assert client.get(base + "/get.php", params={
            "username": USER, "password": PASSWORD}).content == m3u.content
        # The documents belong to the lists they were built from: new lists,
        # new documents (never the old ones with stale ids).
        server._cat = sc.build(mgr)
        assert server.catalog().documents == {} and server.catalog().lineups == {}
    finally:
        mgr.shutdown()


def test_the_guide_is_bounded_however_many_channels():
    cat = sc.Catalog()
    for n in range(4):
        entry = sc.Entry(f"k{n}", sc.KIND_LIVE, type("Item", (), {"name": f"C{n}"})(), None)
        entry.epg_id, entry.number = f"id{n}", str(n + 1)
        cat._add(entry)
        cat.live.append(entry)
    asked = []

    def lookup(entry):
        asked.append(entry.epg_id)
        return [{"start": 100 * i, "end": 200, "title": f"t{i}"} for i in range(3)]

    root = ET.fromstring(sc.xmltv(cat, lookup, max_rows=5))
    assert [c.get("id") for c in root.findall("channel")] == ["id0", "id1"]
    assert len(root.findall("programme")) == 5        # three and then two: the budget, and no third lookup
    assert asked == ["id0", "id1"]
    assert len(ET.fromstring(sc.xmltv(cat, lookup)).findall("programme")) == 12
    assert len(ET.fromstring(sc.xmltv(cat, lookup, max_rows=0)).findall("channel")) == 0


def test_what_a_relay_passes_on_and_what_it_leaves_out(tmp_path, servers, client):
    """The source's headers go with every relay, in every mode; a folded
    Range line is not passed to the provider; a length that a decoding will
    change is not promised; a DASH manifest is not handed on."""
    with _provider() as root:
        locked, _plain, _rows = _relay_sources(root)
        with _manager(tmp_path, locked) as mgr:
            _load(mgr, locked, channels=[
                {"name": "Deflated", "url": root + "/deflate.ts", "group": "Sport", "extra": {"tvg-chno": "14"}},
                {"name": "Dash", "url": root + "/film.mpd", "group": "Sport", "extra": {"tvg-chno": "15"}},
                {"name": "Plain", "url": root + "/raw.ts", "group": "Sport", "extra": {"tvg-chno": "16"}},
            ])
            assert sc.build(mgr, "always").by_number["16"].headers == {"User-Agent": "SecretUA"}
            server = servers(mgr, proxy_mode="always")
            base = _base(server)
            cat = server.catalog()
            deflated, dash, plain = (cat.by_number[str(n)] for n in (14, 15, 16))
            answer = client.get(f"{base}/live/{USER}/{PASSWORD}/{deflated.sid}.ts")
            assert answer.status_code == 200 and answer.content == b"\x47DEF" * 4096
            assert "Content-Length" not in answer.headers          # the provider's was the compressed length
            assert client.get(f"{base}/live/{USER}/{PASSWORD}/{plain.sid}.ts").status_code == 200
            assert _Provider.seen[-1] == ("/raw.ts", "SecretUA", None)   # "always" sends the source's header
            # A DASH manifest names its own addresses: it is not relayed, by name or by content.
            for ext in ("mpd", "ts"):
                answer = client.get(f"{base}/live/{USER}/{PASSWORD}/{dash.sid}.{ext}")
                assert answer.status_code == 404 and "MPD" not in answer.text
            assert [path for path, _ua, _r in _Provider.seen].count("/film.mpd") == 1
            # A Range line that carries a folded line inside it reaches the provider as no Range at all.
            asked = len(_Provider.seen)
            with socket.create_connection(("127.0.0.1", server.port)) as raw:
                raw.settimeout(10)
                raw.sendall((f"GET /live/{USER}/{PASSWORD}/{plain.sid}.ts HTTP/1.0\r\n"
                             "Range: bytes=0-100\r\n X-Folded: yes\r\n\r\n").encode("latin-1"))
                data = b""
                while True:
                    chunk = raw.recv(65536)
                    if not chunk:
                        break
                    data += chunk
            assert data.startswith(b"HTTP/1.0 200 OK\r\n") and b"\x47RAW" in data
            assert len(_Provider.seen) == asked + 1 and _Provider.seen[-1] == ("/raw.ts", "SecretUA", None)
            # An ordinary Range is passed on as it was.
            client.get(f"{base}/live/{USER}/{PASSWORD}/{plain.sid}.ts", headers={"Range": "bytes=0-100"})
            assert _Provider.seen[-1] == ("/raw.ts", "SecretUA", "bytes=0-100")
            client.get(f"{base}/live/{USER}/{PASSWORD}/{plain.sid}.ts", headers={"Range": "bytes=0-100, 5-9"})
            assert _Provider.seen[-1][2] == "bytes=0-100, 5-9"


def test_an_error_after_the_head_is_out_adds_no_second_status_line(monkeypatch):
    handler = sharing._Handler.__new__(sharing._Handler)       # never bound to a socket
    sent = []
    monkeypatch.setattr(sharing._Handler, "_send",
                        lambda self, status, body, ctype, extra=None: sent.append(status))
    handler._answered = True
    handler._fail()                                           # an answer is under way: nothing is added
    assert sent == []
    handler._answered = False
    handler._headers_buffer = [b"HTTP/1.0 302 Found\r\n"]      # a status line only buffered so far
    handler._fail()
    assert sent == [500] and handler._headers_buffer == []


def test_the_discovery_limit_remembers_a_bounded_number_of_addresses():
    rate = sharing._Rate()
    for n in range(sharing.RATE_ADDRESSES):
        assert rate.allow(f"10.{n // 256}.{n % 256}.1")
    assert rate.allow("10.0.0.1")             # an address it knows still gets its answers …
    assert not rate.allow("10.9.9.9")         # … while a new one waits, the map being full
    assert len(rate._seen) == sharing.RATE_ADDRESSES
    quiet = sharing._Rate()
    for n in range(600):                      # … and what went quiet is forgotten
        quiet.allow(f"10.{n // 256}.{n % 256}.1")
    assert len(quiet._seen) == sharing.RATE_ADDRESSES


def test_a_media_folder_is_not_put_on_the_network(tmp_path):
    """A media folder's entries are paths on this PC — nothing a TV can
    play, and not something to tell the network about."""
    folder, plain = _source("files", kind="local_folder"), _source("plain")
    with _manager(tmp_path, folder, plain) as mgr:
        _load(mgr, folder, channels=[
            {"name": "Home clip", "url": "C:\\Users\\me\\Videos\\clip.mp4"}])
        _load(mgr, plain, channels=[{"name": "News", "url": "http://p/n.ts"}])
        cat = sc.build(mgr)
        assert [e.name for e in cat.live] == ["News"] and cat.total == 1


def test_private_networks_include_the_shared_range_some_isps_use_for_lans():
    nets = sharing.parse_networks("")
    assert "100.64.0.0/10" in [str(n) for n in nets]
    assert sharing.network_allowed("100.64.0.7", nets) and sharing.network_allowed("192.168.1.2", nets)
    assert not sharing.network_allowed("8.8.8.8", nets)


# -- lifecycle --------------------------------------------------------------------------

def test_start_stop_apply_and_a_port_that_is_taken(tmp_path, servers, client):
    mgr = _catalog_manager(tmp_path)
    try:
        server = sharing.ShareServer(mgr)
        # Off / incomplete: nothing listens.
        server.apply(sharing.ShareSettings())
        assert not server.running and server.status()["enabled"] is False
        server.apply(sharing.ShareSettings(enabled=True, username="u"))
        assert not server.running and server.status()["error"] == "credentials"
        # On: it listens for players …
        settings = sharing.ShareSettings(enabled=True, host="127.0.0.1", port=0, ssdp_port=0,
                                         discover_port=0, multicast=False,
                                         username=USER, password=PASSWORD)
        server.apply(settings)
        assert server.running and server.status()["error"] == ""
        port = server.port
        assert client.get(f"http://127.0.0.1:{port}/discover.json").status_code == 200
        # … and the same settings again change nothing …
        server.apply(settings)
        assert server.port == port and server.running
        # … but any changed value restarts it.
        server.apply(replace(settings, max_streams=5))
        assert server.running and server.port != port and server.status()["max_streams"] == 5
        # A relay link dies with the server that made it — a restart brings
        # none of them back, on whatever port.
        with server._lock:
            server._relays["a-link"] = (5, "http://p/x.ts", time.time() + 100)
        server.stop("")
        with server._lock:
            assert "a-link" not in server._relays
        assert server.start(replace(settings, max_streams=5)) and server.running
        with server._lock:
            assert "a-link" not in server._relays
        server.stop("")
        assert not server.running and not _wait_until(lambda: _share_threads(), 0.1)
        server.stop("")                                     # stopping twice is harmless
        # A port another program holds is reported, not shared.
        holder = socket.socket()
        holder.bind(("127.0.0.1", 0))
        holder.listen(1)
        taken = holder.getsockname()[1]
        try:
            assert server.start(replace(settings, port=taken)) is False
            assert not server.running and server.status()["error"] == "port"
        finally:
            holder.close()
        # The port a stopped server used can be taken again at once — twice.
        fixed = replace(settings, port=taken)
        assert server.start(fixed) and server.port == taken
        assert client.get(f"http://127.0.0.1:{taken}/discover.json").status_code == 200
        server.stop("")
        assert server.start(fixed) and server.port == taken
        assert client.get(f"http://127.0.0.1:{taken}/discover.json").status_code == 200
        server.stop("")
        assert not server.running and not _wait_until(lambda: _share_threads(), 0.1)
    finally:
        mgr.shutdown()


def test_apply_settings_follows_the_config_and_shutdown_stops_everything(
        tmp_path, client, monkeypatch):
    # The config path binds every interface by default (that is what sharing
    # is for); this test must not — it is pinned to the loopback.
    real_settings = sharing.settings_from_config
    monkeypatch.setattr(sharing, "settings_from_config", lambda config: replace(
        real_settings(config), host="127.0.0.1", ssdp_port=0, discover_port=0,
        multicast=False, discovery=False))
    mgr = _catalog_manager(tmp_path)
    try:
        sharing.shutdown()                                  # a clean slate
        probe = socket.socket()                             # a port nothing holds
        probe.bind(("127.0.0.1", 0))
        free_port = probe.getsockname()[1]
        probe.close()
        config = DeeptorrentConfig()
        config.iptv.share_port = free_port
        state = sharing.apply_settings(config, mgr)
        assert state["running"] is False and state["enabled"] is False
        assert sharing.current() is None                    # off: no server was even made
        config.iptv.share_enabled = True                    # no login yet: still nothing
        state = sharing.apply_settings(config, mgr)
        assert state["running"] is False and state["error"] == "credentials"
        config.iptv.share_username, config.iptv.share_password = USER, PASSWORD
        config.iptv.share_discovery = False
        state = sharing.apply_settings(config, mgr)
        assert state["running"] and state["port"] == free_port
        assert client.get(f"http://127.0.0.1:{free_port}/discover.json").status_code == 200
        assert sharing.current() is sharing.current(mgr)
        config.iptv.share_enabled = False
        state = sharing.apply_settings(config, mgr)
        assert state["running"] is False and not sharing.current().running
        config.iptv.share_enabled = True
        assert sharing.apply_settings(config, mgr)["running"]
        sharing.shutdown()
        assert sharing.current() is None and not _wait_until(lambda: _share_threads(), 0.5)
    finally:
        sharing.shutdown()
        mgr.shutdown()


# -- discovery ----------------------------------------------------------------------------

def _udp():
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("127.0.0.1", 0))
    sock.settimeout(2.0)
    return sock


def _m_search(st):
    return (f"M-SEARCH * HTTP/1.1\r\nHOST: 239.255.255.250:1900\r\n"
            f'MAN: "ssdp:discover"\r\nMX: 2\r\nST: {st}\r\n\r\n').encode()


def test_ssdp_searches_are_answered_with_this_server(tmp_path, servers, client):
    mgr = _catalog_manager(tmp_path)
    try:
        server = servers(mgr, discovery=True)
        ports = server.discovery_ports()
        assert ports["ssdp"] and ports["hdhr"] and server.status()["discovery"]
        sock = _udp()
        try:
            sock.sendto(_m_search("ssdp:all"), ("127.0.0.1", ports["ssdp"]))
            reply = sock.recv(4096).decode()
            assert reply.startswith("HTTP/1.1 200 OK\r\n")
            assert f"LOCATION: http://127.0.0.1:{server.port}/device.xml\r\n" in reply
            assert "ST: upnp:rootdevice\r\n" in reply and "SERVER: DeepFlux UPnP/1.0\r\n" in reply
            assert f"USN: uuid:{server.device_uuid}::upnp:rootdevice\r\n" in reply
            assert "CACHE-CONTROL: max-age=1800\r\n" in reply
            sock.sendto(_m_search("urn:schemas-upnp-org:device:MediaServer:1"),
                        ("127.0.0.1", ports["ssdp"]))
            echo = sock.recv(4096).decode()
            assert "ST: urn:schemas-upnp-org:device:mediaserver:1\r\n" in echo
            assert f"USN: uuid:{server.device_uuid}::urn:schemas-upnp-org:device:mediaserver:1\r\n" in echo
            assert f"LOCATION: http://127.0.0.1:{server.port}/device.xml\r\n" in echo
            # What is not a search for this device gets nothing.
            for noise in (b"NOTIFY * HTTP/1.1\r\n\r\n", b"\x00" * 20,
                          _m_search("urn:schemas-upnp-org:device:MediaRenderer:1"),
                          _m_search("urn:dial-multiscreen-org:service:dial:1")):
                sock.sendto(noise, ("127.0.0.1", ports["ssdp"]))
            with pytest.raises(socket.timeout):
                sock.recv(4096)
        finally:
            sock.close()
        # The announced address is the server's own.
        assert "HDHomeRun" in client.get(f"http://127.0.0.1:{server.port}/device.xml").text
        server.stop("")
        assert server.discovery_ports() == {"ssdp": 0, "hdhr": 0}
        assert not server.status()["discovery"]
    finally:
        mgr.shutdown()


def test_discovery_answers_at_most_a_few_a_second_per_address(tmp_path, servers):
    mgr = _catalog_manager(tmp_path)
    try:
        server = servers(mgr, discovery=True)
        port = server.discovery_ports()["ssdp"]
        burst = _udp()
        answers = 0
        try:
            for _ in range(20):
                burst.sendto(_m_search("ssdp:all"), ("127.0.0.1", port))
            burst.settimeout(0.8)
            for _ in range(20):
                try:
                    burst.recv(4096)
                    answers += 1
                except socket.timeout:
                    break
        finally:
            burst.close()
        assert answers == sharing.RATE_PER_SECOND
    finally:
        mgr.shutdown()


def test_the_hdhomerun_discovery_packet_is_answered(tmp_path, servers):
    mgr = _catalog_manager(tmp_path)
    try:
        server = servers(mgr, discovery=True)
        port = server.discovery_ports()["hdhr"]
        sock = _udp()
        try:
            request = sharing.hdhr_frame(2, sharing.hdhr_tlv(0x01, struct.pack(">I", 0xFFFFFFFF)))
            sock.sendto(request, ("127.0.0.1", port))
            reply = sock.recv(4096)
            kind, payload = sharing.hdhr_parse(reply)
            assert kind == 3
            assert sharing.hdhr_tlv(0x2A, f"http://127.0.0.1:{server.port}".encode()) in payload
            assert sharing.hdhr_tlv(0x02, struct.pack(">I", server.device_number)) in payload
            assert sharing.hdhr_tlv(0x01, struct.pack(">I", 1)) in payload
            assert server.device_hex.lower() in payload.decode("latin-1")
            assert len(server.device_hex) == 8 and server.device_uuid.startswith(server.device_hex.lower())
            # Anything that is not a checksummed discovery request gets nothing.
            for noise in (reply, b"\x00" * 12, request[:-2], bytes([request[0] ^ 0xFF]) + request[1:],
                          sharing.hdhr_frame(4, b"")):
                sock.sendto(noise, ("127.0.0.1", port))
            with pytest.raises(socket.timeout):
                sock.recv(4096)
        finally:
            sock.close()
        assert server.discovery_ports()["hdhr"] == port
    finally:
        mgr.shutdown()


def test_discovery_can_be_switched_off(tmp_path, servers):
    mgr = _catalog_manager(tmp_path)
    try:
        server = servers(mgr, discovery=False)
        assert server.discovery_ports() == {"ssdp": 0, "hdhr": 0}
        assert not [t for t in _share_threads() if "ssdp" in t or "hdhr" in t]
        assert not server.status()["discovery"]
    finally:
        mgr.shutdown()


# -- after the independent review (2026-12-27) -----------------------------------------

def _settings(**more):
    base = dict(enabled=True, host="127.0.0.1", port=0, ssdp_port=0, discover_port=0,
                multicast=False, username=USER, password=PASSWORD)
    base.update(more)
    return sharing.ShareSettings(**base)


def test_a_change_of_mode_reaches_the_lists_at_once(tmp_path, client):
    """The mode decides what is relayed, so a catalog built for another mode
    is worth nothing. It used to be served until a playlist changed: "send
    everything through this PC" went on handing addresses out, and "only
    hand out addresses" went on relaying."""
    with _provider() as root, _manager(tmp_path, *_relay_sources(root)[:2]) as mgr:
        locked, plain, rows = _relay_sources(root)
        _load(mgr, locked, channels=rows)
        _load(mgr, plain, channels=[{"name": "Free", "url": "http://127.0.0.1:9/x.ts",
                                     "group": "Sport", "extra": {"tvg-chno": "20"}}])
        server = sharing.ShareServer(mgr)
        try:
            server.apply(_settings())                              # "auto"
            base = _base(server)
            assert server.catalog().by_number["20"].proxied is False      # nothing to relay: a redirect
            assert server.catalog().by_number["8"].proxied is True        # needs its header: a relay
            assert client.get(f"{base}/auto/v20", allow_redirects=False).status_code == 302
            server.apply(_settings(proxy_mode="always"))
            base = _base(server)
            assert server.running and server.status()["proxy_mode"] == "always"
            assert server.catalog().by_number["20"].proxied is True
            # Now a relay — which finds nothing listening there: 502, never a redirect.
            assert client.get(f"{base}/auto/v20", allow_redirects=False).status_code == 502
            server.apply(_settings(proxy_mode="never"))
            base = _base(server)
            assert server.catalog().by_number["8"].proxied is False
            assert client.get(f"{base}/auto/v8", allow_redirects=False).status_code == 302
            # A catalog built for a mode that was left meanwhile — what a
            # rebuild that began before the change leaves behind — is never
            # served: the reader drops it and builds for the mode in force.
            stale = sc.build(mgr, "always")
            with server._cat_lock:
                server._cat = stale
            served = server.catalog()
            assert served is not stale and served.proxy_mode == "never"
            assert served.by_number["8"].proxied is False
        finally:
            server.stop("")


def test_one_malformed_address_does_not_take_the_lineup_down(tmp_path):
    """A playlist line whose address cannot even be read (an unclosed
    bracket) is that one entry's problem. It used to raise out of the index
    — and every document answered 500 until the playlist changed. An address
    that cannot be looked into is sent through this PC, never handed out."""
    good = _source("good", kind="m3u_url", url="https://provider.example/list.m3u")
    odd = _source("odd", kind="m3u_url", url="http://[bad/list.m3u")
    mgr = IPTVManager(sources=[good, odd], tmdb_api_key="", data_dir=str(tmp_path))
    try:
        _load(mgr, good, channels=[{"name": "Fine", "url": "http://x/fine.ts", "group": "G"}])
        _load(mgr, odd, channels=[
            {"name": "Bracket", "url": "http://[2001:db8::1/x.ts", "group": "G"},
            {"name": "Plain", "url": "http://x/plain.ts", "group": "G"}])
        cat = sc.build(mgr)
        by_name = {entry.name: entry for entry in cat.live}
        assert set(by_name) == {"Fine", "Bracket", "Plain"}
        assert by_name["Bracket"].ext == "" and by_name["Bracket"].proxied is True
        assert by_name["Plain"].proxied is False
        base = "http://127.0.0.1:5005"
        assert base + "/live/" + USER + "/" + PASSWORD in sc.xtream_m3u(cat, base, USER, PASSWORD)
        assert sc.compact_json(sc.hdhr_lineup(cat, base))
    finally:
        mgr.shutdown()


def test_a_discovery_thread_that_cannot_start_leaves_nothing_half_open(tmp_path, monkeypatch):
    """A thread that cannot be started is an error to the caller — and
    nothing may stay half-open behind it: the port, the HTTP thread, or a
    responder that then could not be stopped either (joining a thread that
    was never started raised, and cut the stop short of closing the port)."""
    mgr = _catalog_manager(tmp_path)
    server = sharing.ShareServer(mgr)

    def _cannot_start(self):
        raise RuntimeError("can't start new thread")
    monkeypatch.setattr(sharing._SsdpResponder, "start", _cannot_start)
    with pytest.raises(RuntimeError):
        server.start(_settings())
    monkeypatch.undo()
    try:
        assert not server.running
        assert not _wait_until(lambda: _share_threads(), 0.1)      # nothing of it is left
        server.stop("")                                             # … and a stop is harmless
        assert server.start(_settings()) and server.running        # the next start is a clean one
    finally:
        server.stop("")


def test_an_unreadable_list_of_networks_narrows_and_says_so(tmp_path, caplog):
    """A list that cannot be read narrows to the private networks — never
    widens to "any" — and says so without repeating the list."""
    mgr = _catalog_manager(tmp_path)
    server = sharing.ShareServer(mgr)
    try:
        with caplog.at_level(logging.WARNING, logger="iptv.sharing"):
            assert server.start(_settings(networks="10.0.0.0/8, 192.168.1"))   # cut on its way to the file
        notes = [record.getMessage() for record in caplog.records if record.name == "iptv.sharing"]
        assert any("allowed networks could not be read" in note for note in notes)
        assert not any("192.168.1" in note or "10.0.0" in note for note in notes)
        assert server.allows("192.168.1.20") and server.allows("172.16.4.4")
        assert not server.allows("8.8.8.8")
    finally:
        server.stop("")


def test_stopping_the_server_ends_the_relays_at_once(tmp_path, client):
    """Sharing off: nothing keeps being fetched from a provider, and no
    player's connection stays open, for a relay that was in flight (a slow
    provider used to hold its thread until the stream ended by itself)."""
    with _provider() as root, _manager(tmp_path, *_relay_sources(root)[:1]) as mgr:
        locked, _plain, rows = _relay_sources(root)
        _load(mgr, locked, channels=rows)
        server = sharing.ShareServer(mgr)
        assert server.start(_settings())
        base = _base(server)
        slow = server.catalog().by_number["9"]
        done = []

        def _pull():
            done.append(client.get(f"{base}/live/{USER}/{PASSWORD}/{slow.sid}.ts", stream=True))
        reader = threading.Thread(target=_pull, daemon=True)
        reader.start()
        try:
            assert _wait_until(lambda: server.active_streams() == 1)
            stopped = time.time()
            server.stop("")
            reader.join(timeout=5)
            assert not reader.is_alive() and done
            assert time.time() - stopped < 4                   # not the provider's quarter of a minute
        finally:
            _Provider.slow.set()
            server.stop("")


def test_sharing_off_is_felt_at_the_provider_at_once(tmp_path, client):
    """The other side of the rule above, seen from the provider: with sharing
    off, the connection a relay held open THERE is closed at once — not when
    the provider next sends, not when a read times out ten seconds later.
    (The player's own connection is closed by the server either way, so the
    player going away proves nothing about the relay.)"""
    with _provider() as root:
        held = _source("held", user_agent="SecretUA", url=root + "/list.m3u")
        with _manager(tmp_path, held) as mgr:
            _load(mgr, held, channels=[
                {"name": "Hold", "url": root + "/hold.ts", "group": "Sport", "extra": {"tvg-chno": "9"}}])
            server = sharing.ShareServer(mgr)
            assert server.start(_settings())
            base = _base(server)
            entry = server.catalog().by_number["9"]
            done = []

            def _pull():
                done.append(client.get(f"{base}/live/{USER}/{PASSWORD}/{entry.sid}.ts", stream=True))
            reader = threading.Thread(target=_pull, daemon=True)
            reader.start()
            try:
                assert _wait_until(lambda: server.active_streams() == 1)
                stopped = time.time()
                server.stop("")
                reader.join(timeout=5)
                assert not reader.is_alive() and done
                assert _wait_until(lambda: _Provider.held, 8), "the provider never saw this PC let go"
                when, what = _Provider.held[0]
                assert what == "let go" and when - stopped < 2.0
            finally:
                server.stop("")
