"""Guide (EPG) matching: iptv.epg_match, the guide's channel directory in the
cache and the XMLTV parser, and the manager's resolution order.

Everything here is Qt-free and offline (any HTTP request raises).
"""
from __future__ import annotations

import threading
import time
from unittest import mock

import pytest

from iptv import epg_match
from iptv.cache import IPTVCache
from iptv.epg import parse_xmltv
from iptv.manager import IPTVManager
from iptv.models import Channel, Playlist, SECTION_LIVE, make_id


@pytest.fixture(autouse=True)
def _offline():
    with mock.patch("requests.Session.request", side_effect=OSError("offline")), \
         mock.patch("requests.get", side_effect=OSError("offline")), \
         mock.patch("requests.head", side_effect=OSError("offline")):
        yield


@pytest.fixture
def mgr(tmp_path):
    m = IPTVManager(sources=[], tmdb_api_key="", data_dir=str(tmp_path))
    yield m
    m.shutdown()


def _guide(m, channels, now=None, programmes=None):
    """Save one guide: ``channels`` rows are (channel id, name[, more names])."""
    now = now if now is not None else time.time()
    rows = []
    for row in channels:
        cid, names = row[0], row[1:]
        for n in (names or ("",)):
            rows.append((cid, n))
    progs = programmes if programmes is not None else [
        {"channel_id": cid, "start": int(now - 600), "end": int(now + 3600),
         "title": f"On {cid}", "desc": ""} for cid in {r[0] for r in rows}]
    m.cache.save_epg("guide", progs, rows)
    m.epg.channels_version += 1      # what EPGManager.update does after a save


def _pl(mgr, *channels, source_id="s1"):
    """A playlist of live channels named as given. Ids are REAL ones
    (``<source>::<hash>``): the manager files user overrides by the source
    it reads out of the id."""
    pl = Playlist(source_id=source_id)
    pl.channels = [Channel(id=make_id(source_id, n), name=n, url=f"http://x/{i}.ts",
                           section=SECTION_LIVE)
                   for i, n in enumerate(channels)]
    mgr._playlists[source_id] = pl
    mgr._active_source_id = source_id
    return pl


# -- the matcher ---------------------------------------------------------------

def test_exact_name_first_guide_channel_wins():
    g = epg_match.GuideIndex([("cnn.us", "CNN"), ("cnn.uk", "CNN HD")])
    # 'HD' is a decoration: both normalise to 'cnn', the first one wins.
    assert g.exact("CNN FHD") == "cnn.us"
    assert g.resolve("CNN") == ("cnn.us", "exact")
    assert g.exact("Nothing Like It") is None
    assert g.resolve("Nothing Like It") == ("", "")


def test_a_pack_prefix_is_dropped_when_the_rest_is_an_exact_name():
    g = epg_match.GuideIndex([("espn.us", "ESPN"), ("news.us", "CNN News")])
    assert g.resolve("SLING: ESPN HD") == ("espn.us", "prefix")
    assert g.resolve("PLUTO | CNN News") == ("news.us", "prefix")
    # A noise word in front ('VIP') was always dropped by the exact tier.
    assert g.resolve("VIP | CNN News") == ("news.us", "exact")
    # Capitals only: 'NatGeo: Wild' is a name, not a pack.
    wild = epg_match.GuideIndex([("wild.x", "Wild")])
    assert wild.resolve("NatGeo: Wild") == ("", "")
    assert epg_match.strip_pack_prefix("SLING: ESPN") == "ESPN"
    assert epg_match.strip_pack_prefix("ESPN") is None
    assert epg_match.strip_pack_prefix("") is None


def test_a_similar_name_needs_exactly_one_guide_channel():
    g = epg_match.GuideIndex([
        ("fox.news", "FOX News Channel"),          # 'channel' says what, not which
        ("fox.biz", "Fox Business News"),
        ("natgeo.w", "Nat Geo Wild"),
        ("hist.1", "History"), ("hist.2", "History Channel"),
    ])
    assert g.resolve("Fox News") == ("fox.news", "name")
    assert g.resolve("Nat Geo Wild FHD") == ("natgeo.w", "exact")
    assert g.resolve("Fox") == ("", "")            # too short / only one of the words
    # 'the' is filler too: 'The History Channel' has the words of BOTH History
    # channels — ambiguous, so no match (a wrong guide is worse than none).
    assert g.resolve("The History Channel") == ("", "")
    assert g.resolve("History Channel") == ("hist.2", "exact")   # exact is untouched


def test_loop_channels_are_never_matched_by_name():
    g = epg_match.GuideIndex([("office", "The Office"), ("cnn", "CNN")])
    assert g.resolve("24/7: The Office") == ("", "")
    assert g.resolve("24/7 | CNN") == ("", "")
    assert g.resolve("24/7: SLING: CNN") == ("", "")
    assert epg_match.is_loop_channel("24/7: The Office")
    assert not epg_match.is_loop_channel("CNN")
    assert not epg_match.is_loop_channel("")


def test_a_primary_name_beats_an_alternate_one_for_the_key():
    rows = [("ap.uk", "Animal Planet"), ("ap2.uk", "Other"),
            ("ap2.uk", "Animal Planet HD")]      # the second channel's other name
    g = epg_match.GuideIndex(rows)
    assert g.exact("Animal Planet") == "ap.uk"
    assert g.exact("Other") == "ap2.uk"


def test_index_directory_search_and_candidates():
    rows = [("c1", "CNN International"), ("c1", "CNN"), ("c2", "CNN en Español"),
            ("c3", "Discovery"), ("c4", "Nat Geo Wild")]
    g = epg_match.GuideIndex(rows)
    assert g.has("c1") and not g.has("nope")
    assert g.names == {"c1": "CNN International", "c2": "CNN en Español",
                       "c3": "Discovery", "c4": "Nat Geo Wild"}
    # Search: every word must appear, in any name of the channel.
    assert {cid for cid, _n in g.search("cnn")} == {"c1", "c2"}
    assert [cid for cid, _n in g.search("CNN INT", limit=5)] == ["c1"]
    assert g.search("") == [] and g.search("zzz") == []
    assert g.search("discovery", limit=1) and len(g.search("discovery", limit=1)) == 1
    # Candidates: ordered by how much of the name they share.
    cands = g.candidates("Nat Geo Wild HD")
    assert cands and cands[0] == ("c4", "Nat Geo Wild")
    assert g.candidates("Fox News") == []
    assert g.candidates("Nat Geo Wild", limit=1) == [("c4", "Nat Geo Wild")]


def test_empty_rows_and_blank_names_are_harmless():
    g = epg_match.GuideIndex([("", "No id"), ("x", ""), ("y", "Name")])
    assert g.names == {"x": "", "y": "Name"}
    assert g.exact("") is None and g.fuzzy("") == (None, "")


# -- the guide's channel directory in the cache ----------------------------------

def test_cache_keeps_the_first_name_and_every_other_name(tmp_path):
    c = IPTVCache(str(tmp_path))
    c.save_epg("u", [], [("a", "Alpha"), ("a", "Alpha One"), ("a", "A1"),
                         ("b", "Beta")])
    # The first name per channel is what matching asks first.
    assert c.epg_channels() == [("a", "Alpha"), ("b", "Beta")]
    assert c.epg_channel_names() == [
        ("a", "Alpha"), ("b", "Beta"), ("a", "Alpha One"), ("a", "A1")]
    # A re-save replaces this guide's names and leaves other guides alone.
    c.save_epg("u2", [], [("z", "Zeta")])
    c.save_epg("u", [], [("a", "Alpha")])
    assert sorted(c.epg_channel_names()) == [("a", "Alpha"), ("z", "Zeta")]
    # Guide rows from before this table existed (one name, the old call) work.
    c._conn().execute("DELETE FROM epg_channel_names")
    c._conn().commit()
    assert sorted(c.epg_channel_names()) == [("a", "Alpha"), ("z", "Zeta")]


def test_parser_collects_every_display_name_primary_first(tmp_path):
    p = tmp_path / "e.xml"
    p.write_bytes(
        b'<?xml version="1.0"?><tv>'
        b'<channel id="c1"><display-name>CNN International</display-name>'
        b'<display-name> CNN </display-name><display-name>  </display-name></channel>'
        b'<channel id="c2"><icon src="http://x/i.png"/></channel>'
        b'<channel id="c3"><display-name>First</display-name><display-name>Third</display-name>'
        b'<display-name>Second</display-name></channel>'
        b'<programme start="20260830120000 +0000" stop="20260830130000 +0000" channel="c1">'
        b"<title>T</title></programme></tv>"
    )
    programs, channels = parse_xmltv(str(p), with_channels=True)
    assert programs[0]["title"] == "T"
    assert channels == [("c1", "CNN International"), ("c1", "CNN"),
                        ("c2", ""), ("c3", "First"), ("c3", "Third"), ("c3", "Second")]


def test_parsed_names_reach_the_index_through_the_cache(tmp_path):
    p = tmp_path / "e.xml"
    p.write_bytes(
        b'<tv><channel id="d.sc"><display-name>Discovery Science</display-name>'
        b'<display-name>Discovery Sci</display-name></channel></tv>')
    _programs, channels = parse_xmltv(str(p), with_channels=True)
    c = IPTVCache(str(tmp_path / "db"))
    c.save_epg("u", [], channels)
    g = epg_match.GuideIndex(c.epg_channel_names())
    assert g.exact("Discovery Sci FHD") == "d.sc"


# -- the manager's resolution order ------------------------------------------------

def test_manager_resolution_order(mgr):
    _guide(mgr, [("by.id", "Id Channel"), ("manual.x", "Manual Channel"),
                 ("exact.x", "Exact Name"), ("pre.x", "Pre Name"),
                 ("sim.x", "Similar Name Channel")])
    pl = _pl(mgr, "Whatever", "Exact Name FHD", "PACK: Pre Name", "Similar Name",
             "Unknown")
    a, b, c, d, e = pl.channels
    assert mgr.epg_channel_id("", "Whatever") == ""
    assert mgr.epg_channel_id("", "Exact Name FHD") == "exact.x"
    assert mgr.epg_channel_id("", "PACK: Pre Name") == "pre.x"
    assert mgr.epg_channel_id("", "Similar Name") == "sim.x"
    assert mgr.epg_channel_id("", "Unknown") == ""
    assert mgr.epg_match_method(b) == "exact"
    assert mgr.epg_match_method(c) == "prefix"
    assert mgr.epg_match_method(d) == "name"
    assert mgr.epg_match_method(e) == ""
    # now/next and the guide follow the same resolution.
    assert mgr.epg_now_next_for("", "Similar Name", d)["now"] == "On sim.x"
    assert mgr.epg_guide_for("", "Similar Name", item=d)["channel_id"] == "sim.x"


def test_manager_channel_number_beats_the_name(mgr):
    _guide(mgr, [("id.1", "Something Else"), ("exact.x", "Exact Name")])
    pl = _pl(mgr, "Exact Name")
    pl.channels[0].tvg_id = "id.1"
    assert mgr.epg_channel_id("id.1", "Exact Name", pl.channels[0]) == "id.1"
    assert mgr.epg_match_method(pl.channels[0]) == "id"
    # A channel number the guide does not carry falls through to the name.
    assert mgr.epg_channel_id("not.in.guide", "Exact Name") == "exact.x"


def test_manual_mapping_wins_and_survives_a_reload(mgr):
    _guide(mgr, [("auto.x", "News"), ("picked.x", "Picked")])
    pl = _pl(mgr, "News")
    ch = pl.channels[0]
    assert mgr.epg_channel_id("", "News", ch) == "auto.x"
    mgr.set_epg_override(ch, "picked.x")
    assert ch.epg_channel == "picked.x"
    assert mgr.epg_channel_id("", "News", ch) == "picked.x"
    assert mgr.epg_match_method(ch) == "manual"
    assert mgr.epg_now_next_for("", "News", ch)["now"] == "On picked.x"
    assert mgr.epg_guide_for("", "News", item=ch)["channel_id"] == "picked.x"

    # A fresh load of the same playlist stamps the mapping from the store.
    pl2 = Playlist(source_id="s1")
    pl2.channels = [Channel(id=ch.id, name="News", url="http://x/0.ts", section=SECTION_LIVE)]
    mgr._apply_overrides(pl2)
    assert pl2.channels[0].epg_channel == "picked.x"
    assert mgr.epg_channel_id("", "News", pl2.channels[0]) == "picked.x"
    # The store is the only place it lives: the playlist cache payload stays
    # parse-time state.
    assert mgr.cache.get_override("s1", ch.id) == {"epg_channel_id": "picked.x"}


def test_manual_mapping_is_not_memoized_into_other_copies(mgr):
    _guide(mgr, [("auto.x", "News"), ("picked.x", "Picked")])
    pl = _pl(mgr, "News")
    mgr.set_epg_override(pl.channels[0], "picked.x")
    assert mgr.cache.get_override("s1", pl.channels[0].id) == {"epg_channel_id": "picked.x"}
    # The memo is shared by every copy of the channel: an unmapped copy —
    # and a caller that passes no item at all — still get the automatic match.
    assert mgr.epg_channel_id("", "News") == "auto.x"
    copy = Channel(id=pl.channels[0].id, name="News", url="http://x/0.ts", section=SECTION_LIVE)
    assert mgr.epg_channel_id("", "News", copy) == "auto.x"


def test_manual_mapping_to_a_channel_the_guide_lacks_falls_back(mgr):
    _guide(mgr, [("auto.x", "News")])
    pl = _pl(mgr, "News")
    ch = pl.channels[0]
    mgr.set_epg_override(ch, "gone.x")
    assert ch.epg_channel == "gone.x"
    assert mgr.epg_channel_id("", "News", ch) == "auto.x"
    assert mgr.epg_match_method(ch) == "exact"
    # … until the guide carries that channel again.
    _guide(mgr, [("auto.x", "News"), ("gone.x", "Gone")])
    assert mgr.epg_channel_id("", "News", ch) == "gone.x"


def test_clear_keeps_the_other_overrides_and_the_automatic_match(mgr):
    _guide(mgr, [("auto.x", "News"), ("picked.x", "Picked")])
    pl = _pl(mgr, "News")
    ch = pl.channels[0]
    mgr.set_entry_override(ch, {"poster": "http://x/p.jpg"})
    mgr.set_epg_override(ch, "picked.x")
    assert ch.poster == "http://x/p.jpg" and ch.epg_channel == "picked.x"
    mgr.clear_epg_override(ch)
    assert ch.epg_channel == ""
    assert mgr.epg_channel_id("", "News", ch) == "auto.x"
    assert ch.poster == "http://x/p.jpg"            # the poster stays
    assert mgr.cache.get_override("s1", ch.id) == {"poster": "http://x/p.jpg"}
    # Clearing again is harmless, and the whole-override clear drops the map.
    mgr.clear_epg_override(ch)
    assert mgr.cache.get_override("s1", ch.id) == {"poster": "http://x/p.jpg"}
    mgr.set_epg_override(ch, "picked.x")
    mgr.clear_entry_override(ch)
    assert ch.epg_channel == ""
    assert not mgr.cache.get_override("s1", ch.id)
    assert mgr.epg_channel_id("", "News", ch) == "auto.x"


def test_a_guide_mapping_alone_is_not_an_identify_match(mgr):
    _guide(mgr, [("picked.x", "Picked")])
    pl = _pl(mgr, "News")
    ch = pl.channels[0]
    mgr.set_epg_override(ch, "picked.x")
    assert ch.manual_match is False      # no "Clear match" for a guide mapping
    mgr.set_entry_override(ch, {"poster": "http://x/p.jpg"})
    assert ch.manual_match is True and ch.epg_channel == "picked.x"
    mgr.set_entry_override(ch, {"display_title": "Translated"})
    assert ch.manual_match is True


def test_a_new_guide_replaces_the_index_and_old_answers(mgr):
    """A channel resolved once must not keep its old answer when the guide
    is updated (the memo used to outlive the guide it was built from)."""
    _guide(mgr, [("old.x", "News"), ("gone.x", "Going")])
    assert mgr.epg_channel_id("", "News") == "old.x"
    assert mgr.epg_channel_id("", "News FHD") == "old.x"
    assert mgr.epg_channel_id("", "Not Yet") == ""            # miss, memoized
    assert mgr.epg_channel_id("lat.er", "Nothing") == ""
    _guide(mgr, [("new.x", "News"), ("not.yet", "Not Yet"), ("lat.er", "Later")])
    assert mgr.epg_channel_id("", "News") == "new.x"
    assert mgr.epg_channel_id("", "News FHD") == "new.x"
    assert mgr.epg_channel_id("", "Not Yet") == "not.yet"
    assert mgr.epg_channel_id("lat.er", "Nothing") == "lat.er"


def test_report_helpers(mgr):
    _guide(mgr, [("auto.x", "News"), ("picked.x", "Picked News")])
    pl = _pl(mgr, "News", "24/7: News", "Nothing")
    pl.channels[0].tvg_id = "auto.x"
    mgr.set_epg_override(pl.channels[1], "picked.x")
    report = mgr.epg_channel_report(pl)
    assert [(getattr(c, "name"), cid, how) for c, cid, how in report] == [
        ("News", "auto.x", "id"), ("24/7: News", "picked.x", "manual"), ("Nothing", "", "")]
    assert mgr.epg_guide_name("picked.x") == "Picked News"
    assert mgr.epg_guide_name("nope") == "" and mgr.epg_guide_name("") == ""
    assert mgr.epg_candidates("Picked")[0][0] == "picked.x"
    assert [cid for cid, _n in mgr.epg_guide_search("news")] == ["auto.x", "picked.x"]

    done = threading.Event()
    got: list = []
    assert mgr.epg_channel_report_async("no-such-source", on_done=got.append) is False
    assert mgr.epg_channel_report_async(
        "s1", on_done=lambda rows: (got.append(rows), done.set())) is True
    assert done.wait(10)
    assert len(got[0]) == 3 and got[0][0][1] == "auto.x"


def test_split_country_is_unchanged_and_exposes_its_words():
    from iptv.metadata import IptvOrgLogos
    assert IptvOrgLogos._split_country("60 UK: Sky News FHD") == ("skynews", "uk")
    assert IptvOrgLogos._split_country("BBC One HD") == ("bbcone", "")
    assert IptvOrgLogos._split_country("Discovery Channel") == ("discoverychannel", "")
    assert IptvOrgLogos._split_country_tokens("BBC One HD") == ["bbc", "one"]
    assert IptvOrgLogos._split_country_tokens("") == []
    # The invariant behind "the exact tier is what it always was": the joined
    # words ARE _normalize, on everything the decoration strip leaves.
    for name in ("BBC One HD", "A&E FHD", "CNN en Español 4K", "C4 [UK]",
                 "sky-sport-1", "Nat Geo Wild"):
        assert "".join(IptvOrgLogos._split_country_tokens(name)) == IptvOrgLogos._normalize(name), name
