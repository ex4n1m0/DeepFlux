"""The logo a channel shows: one chosen by hand ("Logo…" in the channel info
view) wins over the playlist's own and over the ones the tiles resolve by
name, survives a reload like every user override, and the playlist's logo
comes back when the choice is taken back.

Qt-free and offline (the manager side; the tiles' guards are pinned in
tests/test_iptv.py).
"""
from __future__ import annotations

from unittest import mock

import pytest

from iptv.manager import IPTVManager
from iptv.models import Channel, Playlist, PlaylistSource, SECTION_LIVE, make_id


@pytest.fixture(autouse=True)
def _offline():
    with mock.patch("requests.Session.request", side_effect=OSError("offline")), \
         mock.patch("requests.get", side_effect=OSError("offline")):
        yield


@pytest.fixture
def mgr(tmp_path):
    m = IPTVManager(sources=[], tmdb_api_key="", data_dir=str(tmp_path))
    yield m
    m.shutdown()


def _playlist(source_id="s1", logo="http://l/own.png"):
    """A live channel with the playlist's own logo, REAL id."""
    pl = Playlist(source_id=source_id)
    pl.channels = [Channel(id=make_id(source_id, "News 24"), name="News 24",
                           url="http://x/n.ts", logo=logo, section=SECTION_LIVE)]
    return pl


def _install(mgr, pl):
    mgr._playlists[pl.source_id] = pl
    mgr._active_source_id = pl.source_id
    return pl


def test_a_chosen_logo_replaces_the_playlists_own_and_is_kept(mgr):
    pl = _install(mgr, _playlist())
    ch = pl.channels[0]
    mgr.set_logo_override(ch, "  https://pick/l.png ")
    assert ch.logo == "https://pick/l.png"
    assert ch.logo_override == "https://pick/l.png"
    assert mgr.cache.get_override("s1", ch.id) == {"logo": "https://pick/l.png"}
    # Nothing else was filed as a title match: a logo is not an Identify pick.
    assert ch.manual_match is False


def test_the_choice_survives_a_reload_and_the_own_logo_is_remembered_per_copy(mgr):
    pl = _install(mgr, _playlist())
    mgr.set_logo_override(pl.channels[0], "https://pick/l.png")
    fresh = _install(mgr, _playlist())           # what the next load parses
    mgr._apply_overrides(fresh)
    assert fresh.channels[0].logo == "https://pick/l.png"
    assert fresh.channels[0].logo_override == "https://pick/l.png"
    # A new provider logo is what "back to the playlist's own" returns to.
    newer = _install(mgr, _playlist(logo="http://l/NEW.png"))
    mgr._apply_overrides(newer)
    assert newer.channels[0].logo == "https://pick/l.png"
    mgr.clear_logo_override(newer.channels[0])
    assert newer.channels[0].logo == "http://l/NEW.png"
    assert not mgr.cache.get_override("s1", newer.channels[0].id)


def test_a_choice_made_through_an_old_copy_lands_on_the_entry_served_now(mgr):
    """An open info view holds the object it was filled from. After a refresh
    the lists serve a new object for the same channel — a logo or a guide
    channel chosen from that view must land on THAT one (the tile the user
    looks at), not only on a copy nothing shows any more."""
    old = _install(mgr, _playlist())
    stale = old.channels[0]
    fresh = _install(mgr, _playlist())           # the refresh: new objects, same channel
    served = fresh.channels[0]
    assert served is not stale and served.id == stale.id
    mgr.set_logo_override(stale, "https://pick/l.png")
    assert served.logo_override == "https://pick/l.png" and served.logo == "https://pick/l.png"
    assert not getattr(stale, "logo_override", "")            # the old copy is left as it was
    mgr.set_epg_override(stale, "x.y")
    assert served.epg_channel == "x.y" and not getattr(stale, "epg_channel", "")
    mgr.clear_logo_override(stale)
    assert served.logo == "http://l/own.png" and served.logo_override == ""
    assert served.epg_channel == "x.y"
    mgr.clear_epg_override(stale)
    assert served.epg_channel == ""
    # An entry the loaded playlist no longer has is written as it is: there
    # is nothing else to write, and the stored choice waits for its return.
    gone = Channel(id=make_id("s1", "Gone"), name="Gone", url="http://x/g.ts", section=SECTION_LIVE)
    mgr.set_logo_override(gone, "https://pick/g.png")
    assert gone.logo_override == "https://pick/g.png"
    assert mgr.cache.get_override("s1", gone.id) == {"logo": "https://pick/g.png"}
    # A channel with no id of its own is left to the stray rule (nothing stored).
    loose = Channel(id="", name="Loose", url="http://x/l.ts", section=SECTION_LIVE)
    mgr.set_logo_override(loose, "https://pick/l.png")
    assert not getattr(loose, "logo_override", "")


def test_taking_the_choice_back_keeps_the_other_overrides(mgr):
    pl = _install(mgr, _playlist())
    ch = pl.channels[0]
    mgr.set_logo_override(ch, "https://pick/l.png")
    mgr.set_entry_override(ch, {"poster": "https://pick/p.jpg", "epg_channel_id": "x.y"})
    mgr.set_logo_override(ch, "")                # empty = back to the playlist's own
    assert ch.logo == "http://l/own.png" and ch.logo_override == ""
    assert not hasattr(ch, "_logo_before_override")
    assert mgr.cache.get_override("s1", ch.id) == {
        "poster": "https://pick/p.jpg", "epg_channel_id": "x.y"}
    assert ch.poster == "https://pick/p.jpg" and ch.epg_channel == "x.y"
    # The other way round: a later guide mapping or Identify pick keeps the logo.
    mgr.set_logo_override(ch, "https://pick/l.png")
    mgr.set_epg_override(ch, "z.z")
    mgr.clear_epg_override(ch)
    assert ch.logo == "https://pick/l.png" and ch.logo_override == "https://pick/l.png"
    mgr.set_logo_override(ch, "https://pick/second.png")
    assert ch.logo == "https://pick/second.png"
    mgr.clear_logo_override(ch)
    assert ch.logo == "http://l/own.png"


def test_clearing_everything_drops_the_logo_choice(mgr):
    pl = _install(mgr, _playlist())
    ch = pl.channels[0]
    mgr.set_logo_override(ch, "https://pick/l.png")
    mgr.clear_entry_override(ch)
    assert ch.logo == "http://l/own.png" and ch.logo_override == ""
    assert not hasattr(ch, "_logo_before_override")
    assert not mgr.cache.get_override("s1", ch.id)
    # Nothing is filed for an entry the manager cannot place.
    stray = Channel(id="x", name="x", url="u", logo="http://l/s.png", section=SECTION_LIVE)
    mgr.set_logo_override(stray, "https://pick/l.png")
    assert stray.logo == "http://l/s.png"
    assert mgr.cache.overrides("x") in (None, {})


def test_the_load_path_keeps_the_cache_and_the_change_check_free_of_the_choice(tmp_path):
    """A choice is stamped on the loaded copy — AFTER the cache copy and the
    content signature are taken. So the cache never holds it as if the
    playlist did, and a refreshed playlist that only changed its logos is
    neither mistaken for "unchanged" nor saved with the choice on board."""
    mgr = IPTVManager(sources=[PlaylistSource(id="s1", name="x", kind="m3u_url",
                                              url="http://example/x.m3u")],
                      data_dir=str(tmp_path))
    text = ('#EXTM3U\n'
            '#EXTINF:-1 group-title="News" tvg-logo="http://l/own.png",News 24\n'
            'http://x/n.ts\n')

    def refresh(body):
        with mock.patch.object(mgr, "_download_m3u", return_value=body), \
             mock.patch.object(mgr.epg, "update_async"):
            return mgr._refresh_source_inner(mgr.sources[0], None, None, False)
    try:
        pl = refresh(text)
        ch = pl.channels[0]
        assert ch.logo == "http://l/own.png"
        mgr.set_logo_override(ch, "https://pick/l.png")
        assert mgr.cache.load_playlist("s1")["channels"][0]["logo"] == "http://l/own.png"
        # An identical republish keeps the live objects — the choice with them.
        assert refresh(text) is pl and ch.logo == "https://pick/l.png"
        # The provider changes the logo: a new copy (the choice is stamped on
        # it, the new own logo remembered), and the cache holds the new own one.
        newer = refresh(text.replace("l/own.png", "l/own2.png"))
        assert newer is not pl
        assert newer.channels[0].logo == "https://pick/l.png"
        assert mgr.cache.load_playlist("s1")["channels"][0]["logo"] == "http://l/own2.png"
        mgr.clear_logo_override(newer.channels[0])
        assert newer.channels[0].logo == "http://l/own2.png"
    finally:
        mgr.shutdown()
