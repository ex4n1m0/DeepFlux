"""Alternate feeds for the same channel (iptv.alternates).

Qt-free and offline. The rule pinned here: a lookup never changes the
channel it is asked about, the playlists or the cache — it only hands out
addresses, best first.
"""
from __future__ import annotations

import time
from unittest import mock

import pytest

from iptv import alternates, health
from iptv.manager import IPTVManager
from iptv.models import Channel, Playlist, PlaylistSource, SECTION_LIVE, SECTION_MOVIES, make_id


@pytest.fixture(autouse=True)
def _offline():
    with mock.patch("requests.Session.request", side_effect=OSError("offline")), \
         mock.patch("requests.get", side_effect=OSError("offline")):
        yield


def _ch(sid, name, url, tvg_id="", group="News", section=SECTION_LIVE):
    return Channel(id=make_id(sid, name, url), name=name, url=url, tvg_id=tvg_id, group=group,
                   section=section)


def _manager(tmp_path):
    mgr = IPTVManager(sources=[
        PlaylistSource(id="a", name="Provider A", kind="m3u_url", url="http://a/p.m3u",
                       user_agent="UA-A"),
        PlaylistSource(id="b", name="Provider B", kind="m3u_url", url="http://b/p.m3u",
                       user_agent="UA-B"),
        PlaylistSource(id="off", name="Off", kind="m3u_url", url="http://off/p.m3u",
                       enabled=False),
        PlaylistSource(id="notloaded", name="Not loaded", kind="m3u_url", url="http://n/p.m3u"),
    ], tmdb_api_key="", data_dir=str(tmp_path))
    a = Playlist(source_id="a")
    # "CNN" carries the channel number cnn.us; "CNN Backup" is a second
    # listing of it in the same source; "BBC One" has no number.
    a.channels = [
        _ch("a", "CNN", "http://a/cnn.ts", "cnn.us"),
        _ch("a", "CNN Backup", "http://a/cnn-backup.ts", "cnn.us"),
        _ch("a", "BBC One", "http://a/bbc.ts", "", "BBC"),
    ]
    b = Playlist(source_id="b")
    # "CNN HD" is the same channel by number AND by name; "CNN Dead" shares
    # only the number; "UK: BBC One FHD" differs from "BBC One" by its
    # decorations only; "CNN Radio" is neither (another channel).
    b.channels = [
        _ch("b", "CNN HD", "http://b/cnn.ts", "cnn.us"),
        _ch("b", "UK: BBC One FHD", "http://b/bbc.ts", "", "UK"),
        _ch("b", "CNN Dead", "http://b/cnn-dead.ts", "cnn.us"),
        _ch("b", "CNN Radio", "http://b/cnn-radio.ts", "", "Radio"),
    ]
    mgr._playlists["a"] = a
    mgr._playlists["b"] = b
    mgr._active_source_id = "a"
    return mgr, a, b


def test_the_same_channel_number_comes_first_and_other_sources_before_the_own_one(tmp_path):
    mgr, a, b = _manager(tmp_path)
    try:
        feeds = alternates.find_alternates(mgr, a.channels[0])
        assert [(f.url, f.source_id, f.why) for f in feeds] == [
            ("http://b/cnn.ts", "b", "channel number"),
            ("http://b/cnn-dead.ts", "b", "channel number"),
            ("http://a/cnn-backup.ts", "a", "channel number"),
        ]
        # Each address carries ITS source's headers (User-Agent/Referer).
        assert feeds[0].headers == {"User-Agent": "UA-B"}
        assert feeds[2].headers == {"User-Agent": "UA-A"}
        assert feeds[0].label == "Provider B" and feeds[0].name == "CNN HD"
        # The channel asked about is not among them, and it is unchanged.
        assert all(f.url != "http://a/cnn.ts" for f in feeds)
        assert a.channels[0].url == "http://a/cnn.ts" and len(a.channels) == 3
    finally:
        mgr.shutdown()


def test_the_same_name_matches_like_the_guide_matcher(tmp_path):
    mgr, a, b = _manager(tmp_path)
    try:
        # "BBC One" (a, no number) ~ "UK: BBC One FHD" (b): country and
        # quality are decorations; "CNN Radio" is not "CNN".
        feeds = alternates.find_alternates(mgr, a.channels[2])
        assert [(f.url, f.why) for f in feeds] == [("http://b/bbc.ts", "name")]
        # The number tier comes before the name tier.
        feeds = alternates.find_alternates(mgr, a.channels[0])
        assert [f.why for f in feeds] == ["channel number"] * 3
        # A channel that loses its number is still found by name.
        b.channels[0].tvg_id = ""
        feeds = alternates.find_alternates(mgr, a.channels[0])
        assert [(f.url, f.why) for f in feeds] == [
            ("http://b/cnn-dead.ts", "channel number"),
            ("http://a/cnn-backup.ts", "channel number"),
            ("http://b/cnn.ts", "name"),
        ]
    finally:
        mgr.shutdown()


def test_dead_and_hidden_addresses_limits_and_duplicates(tmp_path):
    mgr, a, b = _manager(tmp_path)
    try:
        # An address the stream check found dead is not offered …
        mgr._stream_health["b"] = {
            b.channels[2].id: {"status": health.DEAD, "http": 0, "latency_ms": 0,
                               "detail": "", "checked_at": time.time()}}
        mgr._stream_health_loaded = True
        urls = [f.url for f in alternates.find_alternates(mgr, a.channels[0])]
        assert urls == ["http://b/cnn.ts", "http://a/cnn-backup.ts"]
        # … a connection-limit answer says nothing about the channel.
        mgr._stream_health["b"][b.channels[2].id]["status"] = health.LIMIT
        assert "http://b/cnn-dead.ts" in [f.url for f in alternates.find_alternates(mgr, a.channels[0])]
        # … and a verdict from hours ago no longer does: streams come back,
        # and the next check looks again.
        mgr._stream_health["b"][b.channels[2].id].update({
            "status": health.DEAD, "checked_at": time.time() - alternates.VERDICT_FRESH_FOR - 1})
        assert alternates.health_problem(mgr, b.channels[2]) is False
        assert "http://b/cnn-dead.ts" in [f.url for f in alternates.find_alternates(mgr, a.channels[0])]
        # Entries the source's hide patterns remove are skipped.
        mgr.sources[1].exclude_names = "hd"
        mgr.set_sources(mgr.sources)
        assert "http://b/cnn.ts" not in [f.url for f in alternates.find_alternates(mgr, a.channels[0])]
        mgr.sources[1].exclude_names = ""
        mgr.set_sources(mgr.sources)
        assert len(alternates.find_alternates(mgr, a.channels[0], limit=2)) == 2
        # A duplicated address (several listings of one URL) is offered once.
        b.channels.append(_ch("b", "CNN Again", "http://b/cnn.ts", "cnn.us"))
        assert [f.url for f in alternates.find_alternates(mgr, a.channels[0])].count("http://b/cnn.ts") == 1
    finally:
        mgr.shutdown()


def test_only_live_channels_and_only_what_is_loaded(tmp_path):
    mgr, a, b = _manager(tmp_path)
    try:
        # Only a live channel has alternates — not a movie that carries a
        # channel's name and number (it would be handed the channel's stream).
        film = _ch("a", "CNN", "http://a/cnn-film.mp4", "cnn.us", section=SECTION_MOVIES)
        assert alternates.find_alternates(mgr, film) == []
        # A channel nothing else carries has no alternate at all.
        a.channels.append(_ch("a", "Lone Channel", "http://a/lone.ts", "only-here"))
        assert alternates.find_alternates(mgr, a.channels[-1]) == []
        # Nothing loaded anywhere: nothing to offer.
        empty = IPTVManager(sources=[], tmdb_api_key="", data_dir=str(tmp_path))
        try:
            assert alternates.find_alternates(empty, a.channels[0]) == []
            assert alternates.source_of(empty, a.channels[0]) is None
            assert alternates.target_of(empty, a.channels[0]).url == "http://a/cnn.ts"
            assert alternates.target_of(empty, a.channels[0]).headers == {}
        finally:
            empty.shutdown()
    finally:
        mgr.shutdown()


def test_only_web_addresses_are_alternates(tmp_path):
    """Another source's entry that merely carries the channel's number or
    name must not make the player open a file, a share or anything else."""
    mgr, a, b = _manager(tmp_path)
    try:
        for url in ("file:///C:/Users/me/private.mp4", "smb://nas/share/x.mp4",
                    "rtsp://cam.lan/stream", "javascript:alert(1)", "C:\\videos\\x.mkv", "ftp://x/y.ts"):
            b.channels.append(_ch("b", "CNN", url, "cnn.us"))
        b.channels.append(_ch("b", "CNN", "https://ok.example/live.m3u8", "cnn.us"))
        urls = [feed.url for feed in alternates.find_alternates(mgr, a.channels[0], limit=50)]
        assert "https://ok.example/live.m3u8" in urls
        assert all(u in ("http", "https") for u in [u.split("://", 1)[0] for u in urls])
        assert not [u for u in urls if "private" in u or "smb:" in u or "rtsp:" in u]
    finally:
        mgr.shutdown()


def test_the_player_backends_set_the_whole_header_set_every_time():
    """A player option survives the end of a stream: a User-Agent or Referer
    left by the previous stream would go to the next one's CDN (a
    hotlink-protected one refuses it). So every play sets all of them."""
    from iptv.player import LibVLCBackend, MpvBackend

    set_to = {}

    class _Mpv:
        def __setitem__(self, key, value):
            set_to[key] = value

        def play(self, url):
            set_to["url"] = url

    mpv = MpvBackend(None)
    mpv._mpv = _Mpv()
    mpv.play("http://x/1.ts", headers={"User-Agent": "UA-1", "Referer": "http://r/1"})
    assert set_to == {"http-header-fields": ["User-Agent: UA-1", "Referer: http://r/1"],
                      "user-agent": "UA-1", "referrer": "http://r/1", "url": "http://x/1.ts"}
    # The next stream names another header only: nothing of the one before remains.
    mpv.play("http://x/2.ts", headers={"Cookie": "c=1"})
    assert set_to == {"http-header-fields": ["Cookie: c=1"], "user-agent": "", "referrer": "",
                      "url": "http://x/2.ts"}
    mpv.play("http://x/3.ts", headers={"Referer": "http://r/3"})
    assert (set_to["user-agent"], set_to["referrer"]) == ("", "http://r/3")
    mpv.play("http://x/4.ts")
    assert set_to == {"http-header-fields": [], "user-agent": "", "referrer": "", "url": "http://x/4.ts"}

    calls = []

    class _Media:
        def __init__(self):
            self.options = []

        def add_option(self, option):
            self.options.append(option)

    class _Instance:
        def set_user_agent(self, name, ua):
            calls.append(("ua", ua))

        def media_new(self, url):
            media = _Media()
            calls.append(("media", url, media))
            return media

    class _Player:
        def set_media(self, media):
            calls.append(("set", media))

        def play(self):
            pass

    vlc = LibVLCBackend(None)
    vlc._instance, vlc._player = _Instance(), _Player()
    vlc.play("http://x/1.ts", headers={"User-Agent": "UA-1", "Referer": "http://r/1"})
    vlc.play("http://x/2.ts", headers={"Cookie": "c=1"})
    vlc.play("http://x/3.ts")
    # The User-Agent is an instance option in VLC: it is set every time, the
    # default when a stream names none; the Referer is per media, and the
    # startup buffer always rides along as network-caching (ms).
    assert [c for c in calls if c[0] == "ua"] == [("ua", "UA-1"), ("ua", health.DEFAULT_USER_AGENT),
                                                 ("ua", health.DEFAULT_USER_AGENT)]
    assert [c[2].options for c in calls if c[0] == "media"] == [
        ["http-referrer=http://r/1", "network-caching=15000"],
        ["network-caching=15000"], ["network-caching=15000"]]


def test_the_item_s_own_address_uses_its_own_source(tmp_path):
    mgr, a, b = _manager(tmp_path)
    try:
        src = alternates.source_of(mgr, a.channels[0])
        assert src is not None and src.id == "a"          # found by the item, not by "active"
        target = alternates.target_of(mgr, a.channels[0])
        assert (target.url, target.headers, target.source_name, target.why) == (
            "http://a/cnn.ts", {"User-Agent": "UA-A"}, "Provider A", "")
        # An entry of a source that is gone has no headers to send.
        lone = _ch("zzz", "X", "http://x/x.ts")
        assert alternates.source_of(mgr, lone) is None
        assert alternates.target_of(mgr, lone).headers == {}
        assert alternates.health_problem(mgr, a.channels[0]) is False
        mgr._stream_health["a"] = {a.channels[0].id: {"status": health.AUTH}}
        mgr._stream_health_loaded = True
        assert alternates.health_problem(mgr, a.channels[0]) is True
    finally:
        mgr.shutdown()
