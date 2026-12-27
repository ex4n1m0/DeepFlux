"""What the Play tab shows of a playlist: hide patterns per source, the
order of the lists and the words of a search (iptv.visibility, and the
manager layer that applies them).

Qt-free and offline. The rule pinned again and again here: a hide pattern
is a VIEW rule — the playlist, its cache payload and its change signature
keep every entry, and a favorite is never hidden.
"""
from __future__ import annotations

import fnmatch
import random
import time
from unittest import mock

import pytest

from iptv import visibility as v
from iptv.manager import (IPTVManager, _playlist_from_cache, _playlist_signature,
                          _playlist_to_cache, _rebuild_categories)
from iptv.models import (Channel, Movie, Playlist, PlaylistSource, Series,
                         SECTION_LIVE, SECTION_MOVIES, SECTION_SERIES, make_id)


@pytest.fixture(autouse=True)
def _offline():
    with mock.patch("requests.Session.request", side_effect=OSError("offline")), \
         mock.patch("requests.get", side_effect=OSError("offline")):
        yield


@pytest.fixture
def make_mgr(tmp_path):
    made = []

    def _make(groups: str = "", names: str = ""):
        src = PlaylistSource(id="s1", name="S1", kind="m3u_url", url="http://s/p.m3u",
                             exclude_groups=groups, exclude_names=names)
        mgr = IPTVManager(sources=[src], tmdb_api_key="", data_dir=str(tmp_path))
        made.append(mgr)
        return mgr
    yield _make
    for m in made:
        m.shutdown()


def _ch(name, group, section=SECTION_LIVE, chno="", **kw):
    extra = {"tvg-chno": chno} if chno else {}
    extra.update(kw.pop("extra", {}))
    return Channel(id=make_id("s1", name, section), name=name, url=f"http://x/{name}",
                   group=group, section=section, extra=extra, **kw)


# rows: (name, group, section)
_ROWS = [
    ("News 24", "News", SECTION_LIVE), ("Radio One", "Radio", SECTION_LIVE),
    ("Fox News", "News", SECTION_LIVE), ("Shop TV", "Shop", SECTION_LIVE),
    ("Ad Film", "VOD|Movies", SECTION_MOVIES), ("Trailer A", "VOD|Trailers", SECTION_MOVIES),
    ("Trailer B", "VOD|Trailers", SECTION_MOVIES), ("Shop Show", "VOD|Series", SECTION_SERIES),
]


def _load(mgr, rows=None, source_id="s1"):
    """Install a classified playlist the way the load path does (categories
    built from the items, favorites applied)."""
    rows = rows or _ROWS
    pl = Playlist(source_id=source_id)
    for name, group, section in rows:
        if section == SECTION_MOVIES:
            pl.movies.append(Movie(id=make_id(source_id, name, section), name=name,
                                   url=f"http://x/{name}", group=group))
        elif section == SECTION_SERIES:
            pl.series.append(Series(id=make_id(source_id, name, section), name=name,
                                    url="", group=group, episodes=[]))
        else:
            pl.channels.append(_ch(name, group))
    _rebuild_categories(pl)
    mgr._apply_favorites(pl)
    pl.signature = _playlist_signature(pl)
    mgr._playlists[source_id] = pl
    mgr._active_source_id = source_id
    return pl


def _names(items):
    return [getattr(i, "name", "") for i in items]


def _cats(cats):
    return [(c.name, c.count) for c in cats]


# -- patterns --------------------------------------------------------------------

def test_patterns_are_split_trimmed_and_case_insensitive():
    assert v.parse_patterns(" News, Radio ; sports\n, \n shop* ,,, ") == [
        "News", "Radio", "sports", "shop*"]
    assert v.parse_patterns("") == [] and v.parse_patterns(" , ;") == []
    rules = v.HideRules("radio, NEWS", "")
    assert rules.active
    assert rules.hides(_ch("Radio One", "Radio"))
    assert rules.hides(_ch("Radio One", "Sports Radio HD"))      # part of the group
    assert rules.hides(_ch("Anything", "UK: News"))
    assert not rules.hides(_ch("News 24", "General"))            # names are not groups
    # Wildcards: the WHOLE group must match, like a file name.
    glob = v.HideRules("shop*, *|trailers", "")
    assert glob.hides(_ch("A", "Shopping")) and glob.hides(_ch("B", "shop"))
    assert glob.hides(_ch("C", "VOD|Trailers"))
    assert not glob.hides(_ch("D", "The Shop Channel")) and not glob.hides(_ch("E", "Trailers"))
    # … without a wildcard the same words are plain parts:
    assert v.HideRules("shop", "").hides(_ch("D", "The Shop Channel"))


def test_names_are_matched_on_the_name_and_a_favorite_is_never_hidden():
    rules = v.HideRules("", "radio, *promo*")
    assert rules.hides(_ch("Radio Marte", "Sports"))           # by name
    assert not rules.hides(_ch("Sports Round", "Radio"))       # the group is not looked at
    assert rules.hides(_ch("CNN Promo 2", "News"))
    fav = _ch("Radio Marte", "Sports", favorite=True)
    assert not rules.hides(fav)
    assert not v.HideRules("sports", "").hides(fav)
    # No pattern at all: nothing is hidden, whatever it looks like.
    assert not v.HideRules().active and not v.HideRules().hides(_ch("Radio", "Radio"))
    assert not v.HideRules("", "").hides(_ch("Radio", "Radio"))


def test_a_groupless_entry_matches_as_uncategorized():
    assert v.HideRules("uncategorized", "").hides(_ch("Loose", ""))
    assert not v.HideRules("uncategorized", "").hides(_ch("Loose", "News"))


def _plain_patterns(text, lowered):
    """The rule in plain words, one test per pattern — what the one compiled
    test of a field must decide like."""
    for pattern in v.parse_patterns(text):
        if "*" in pattern or "?" in pattern:
            if fnmatch.fnmatchcase(lowered, pattern.lower()):     # the WHOLE entry
                return True
        elif pattern.lower() in lowered:                          # a part of it
            return True
    return False


def test_the_patterns_decide_as_one_test_per_pattern_on_any_text():
    """The rules are applied to every entry of a list on the GUI thread each
    time they change, so a field is ONE compiled test (200 patterns over
    80,000 names: 11.3 s as single calls, 0.08 s merged). That test must
    decide exactly as the plain reading of the rule — on regex characters,
    wildcards and non-ASCII letters too."""
    rng = random.Random(7)
    alphabet = ["news", "sport", "hd", "radio", "c++", "c#", "a+b", "(x)", "[ab]", r"\d", "ü",
                "ß", "étv", "*", "?", "|", "vod", ".", "$", "^", "shop", "24", "4k"]
    for _ in range(120):
        text = ", ".join("".join(rng.choice(alphabet) for _ in range(rng.randint(1, 4)))
                         for _ in range(rng.randint(1, 12)))
        merged = v._Merged(text)
        assert bool(merged) is bool(v.parse_patterns(text))
        rules = v.HideRules(text, "")
        for _ in range(25):
            name = "".join(rng.choice(alphabet) for _ in range(rng.randint(1, 5)))
            lowered = name.lower()
            assert merged(lowered) is _plain_patterns(text, lowered), (text, name)
            assert rules.hides(_ch("Any", name)) is _plain_patterns(text, lowered), (text, name)
    # An empty field hides nothing.
    assert not v._Merged(" , ; ") and not v.HideRules(" , ; ", "").active


def test_a_full_set_of_patterns_still_costs_one_pass_over_a_big_list():
    """A generous bound on a big list: a return to one Python call per
    pattern per entry (measured at 11 s for this list) cannot slip back."""
    rng = random.Random(1)
    patterns = ", ".join(f"zz{i} channel" for i in range(v.MAX_PATTERNS))
    names = [" ".join(rng.choice(["news", "sport", "hd", "tv", "4k", "radio"])
                      for _ in range(rng.randint(1, 4))) for _ in range(80000)]
    rules = v.HideRules("", patterns)
    started = time.perf_counter()
    hidden = [n for n in names if rules.hides(_ch(n, "News"))]
    assert hidden == []                              # no name carries a pattern
    assert time.perf_counter() - started < 3.0


def test_above_the_cap_only_the_first_patterns_apply():
    """The settings page and the agent's tools refuse a longer list; one that
    arrives another way (a settings file written by hand) is cut — it would
    be applied to every entry on each change."""
    assert v.MAX_PATTERNS == 200
    above = ", ".join(f"q{i:03d}" for i in range(v.MAX_PATTERNS + 3))     # q000 … q202
    rules = v.HideRules(above, "")
    assert rules.active
    assert rules.hides(_ch("A", "the q000 group")) and rules.hides(_ch("B", "the q199 group"))
    assert not rules.hides(_ch("C", "the q200 group")) and not rules.hides(_ch("D", "q202"))


# -- order ------------------------------------------------------------------------

def test_channel_number_and_natural_order():
    assert v.channel_number(_ch("A", "g", chno="5")) == 5.0
    assert v.channel_number(_ch("A", "g", chno=" 12.1 ")) == 12.1
    assert v.channel_number(_ch("A", "g", chno="012")) == 12.0
    assert v.channel_number(_ch("A", "g", chno="5HD")) == 5.0
    assert v.channel_number(_ch("A", "g", chno="abc")) is None
    assert v.channel_number(_ch("A", "g", chno="")) is None
    assert v.channel_number(_ch("A", "g")) is None
    assert v.natural_key("BBC 2") < v.natural_key("BBC 10")
    assert v.natural_key("abc") == v.natural_key("ABC")


def test_the_name_order_survives_a_number_too_long_to_read():
    """Python refuses to read thousands of digits at once: a name carrying
    such a run (a hash for a title) used to raise out of the name sort. It is
    text now, and lands before the numbered names."""
    long = "Channel " + "7" * 5000
    assert v.natural_key(long) == ((0, "channel "), (0, "7" * 5000), (0, ""))
    assert v.natural_key("X" + "3" * 18) == ((0, "x"), (1, int("3" * 18)), (0, ""))
    items = [_ch("Channel 10", "g"), _ch(long, "g"), _ch("Channel 2", "g")]
    assert _names(v.sort_items(items, v.SORT_NAME)) == [long, "Channel 2", "Channel 10"]


def test_sort_orders():
    ten, two, two1, none = (_ch("Ten", "g", chno="10"), _ch("Two", "g", chno="2"),
                            _ch("Two 1", "g", chno="2.1"), _ch("Zoo", "g"))
    items = [ten, two, none, two1]
    assert v.sort_items(items, v.SORT_PLAYLIST) == items and v.sort_items(items, v.SORT_PLAYLIST) is not items
    assert v.sort_items(items, v.SORT_CHNO) == [two, two1, ten, none]
    assert v.sort_items(items, v.SORT_NAME) == [ten, two, two1, none]
    # By channel number is for live channels only.
    assert v.sort_items(items, v.SORT_CHNO, SECTION_MOVIES) == items
    assert v.sort_items(items, "nonsense") == items


# -- search -----------------------------------------------------------------------

def test_every_word_of_a_search_must_appear_in_any_order():
    fox = _ch("Fox News", "US")
    assert v.search_tokens("  News   FOX ") == ["news", "fox"]
    assert v.matches_query(fox, v.search_tokens("news fox"))
    assert v.matches_query(fox, v.search_tokens("FOX news"))
    assert v.matches_query(fox, ["us"])                    # a word of the group counts
    assert not v.matches_query(fox, v.search_tokens("fox cnn"))   # every word, not any
    assert not v.matches_query(fox, []) and v.search_tokens("   ") == []
    # One word is the substring match there always was.
    assert v.matches_query(fox, ["news"]) and not v.matches_query(fox, ["cn"])


# -- the manager layer --------------------------------------------------------------

def test_hidden_entries_leave_the_lists_not_the_playlist(make_mgr):
    mgr = make_mgr(groups="radio, trailers")
    pl = _load(mgr)
    before = _playlist_signature(pl)
    assert _names(mgr.items_for(SECTION_LIVE)) == ["News 24", "Fox News", "Shop TV"]
    assert _names(mgr.items_for(SECTION_MOVIES)) == ["Ad Film"]
    assert _names(mgr.items_for(SECTION_SERIES)) == ["Shop Show"]
    # The playlist keeps every entry: its lists, its change signature and
    # what the cache would store.
    assert len(pl.channels) == 4 and len(pl.movies) == 3 and pl.total == 8
    assert _playlist_signature(pl) == before == pl.signature
    stored = _playlist_to_cache(pl)
    assert (len(stored["channels"]), len(stored["movies"])) == (4, 3)
    again = _playlist_from_cache("s1", stored)
    assert again.total == 8 and any(m.name == "Trailer A" for m in again.movies)
    # The counts the tab shows.
    assert mgr.visible_total() == 5 and mgr.hidden_count() == 3


def test_the_folder_tree_is_counted_without_the_hidden_entries(make_mgr):
    mgr = make_mgr(groups="radio, trailers")
    pl = _load(mgr)
    assert _cats(pl.categories) == [
        ("News", 2), ("Radio", 1), ("Shop", 1), ("VOD", 3), ("VOD|Movies", 1),
        ("VOD|Trailers", 2), ("VOD", 1), ("VOD|Series", 1)]      # "VOD" once per section
    assert _cats(mgr.categories_for(SECTION_LIVE)) == [("News", 2), ("Shop", 1)]
    assert _cats(mgr.categories_for(SECTION_MOVIES)) == [("VOD", 1), ("VOD|Movies", 1)]
    assert _cats(mgr.categories_for(SECTION_SERIES)) == [("VOD", 1), ("VOD|Series", 1)]
    # The playlist's own tree is untouched, and a folder click still shows
    # exactly what its count says (subtrees included).
    assert _cats(pl.categories)[3] == ("VOD", 3)
    assert _names(mgr.items_for(SECTION_MOVIES, "VOD")) == ["Ad Film"]
    assert _names(mgr.items_for(SECTION_MOVIES, "VOD|Trailers")) == []
    # A parent emptied by the patterns goes too.
    only_ads = make_mgr(groups="vod")
    _load(only_ads)
    assert _cats(only_ads.categories_for(SECTION_MOVIES)) == []
    assert only_ads.categories_for(SECTION_MOVIES, source_id="s1") == []
    # Without patterns the playlist's own categories are handed out as before.
    plain = make_mgr()
    plain_pl = _load(plain)
    assert plain.categories_for(SECTION_LIVE) is not None and \
        _cats(plain.categories_for(SECTION_LIVE)) == [("News", 2), ("Radio", 1), ("Shop", 1)]
    assert plain.items_for(SECTION_LIVE) is plain_pl.channels
    assert plain.visible_total() == 8 and plain.hidden_count() == 0


def test_a_favorite_stays_visible(make_mgr):
    mgr = make_mgr(groups="radio")
    mgr.cache.add_favorite("s1", make_id("s1", "Radio One", SECTION_LIVE), SECTION_LIVE)
    pl = _load(mgr)
    radio = pl.channels[1]
    assert radio.favorite
    assert _names(mgr.items_for(SECTION_LIVE)) == ["News 24", "Radio One", "Fox News", "Shop TV"]
    assert _cats(mgr.categories_for(SECTION_LIVE)) == [("News", 2), ("Radio", 1), ("Shop", 1)]
    assert mgr.hidden_count() == 0
    # Un-favoriting it hides it at once; favoriting a hidden entry shows it.
    assert mgr.toggle_favorite(radio) is False
    assert _names(mgr.items_for(SECTION_LIVE)) == ["News 24", "Fox News", "Shop TV"]
    assert _cats(mgr.categories_for(SECTION_LIVE)) == [("News", 2), ("Shop", 1)]
    assert mgr.toggle_favorite(radio) is True
    assert "Radio One" in _names(mgr.items_for(SECTION_LIVE))


def test_only_a_favorite_a_pattern_matches_moves_the_lists(make_mgr):
    """A favorite is never hidden — so toggling one changes what the patterns
    remove only when a pattern matches that very entry. Any other toggle
    moves nothing: not the lists, not even the compiled view."""
    mgr = make_mgr(groups="radio, trailers")
    pl = _load(mgr)
    radio, news = pl.channels[1], pl.channels[0]
    assert mgr.pattern_hides(radio) is True and mgr.pattern_hides(news) is False
    assert mgr.pattern_hides(pl.movies[1]) is True and mgr.pattern_hides(pl.series[0]) is False
    rules = v.HideRules("radio")
    assert rules.matches_entry(radio) and rules.matches_entry(_ch("R", "Radio", favorite=True))
    assert not rules.matches_entry(news) and not v.HideRules().matches_entry(radio)
    stamp = mgr._view_stamp
    assert mgr.toggle_favorite(news) is True and mgr._view_stamp == stamp
    assert mgr.toggle_favorite(news) is False and mgr._view_stamp == stamp
    # Toggling one a pattern matches: what the lists leave out changes.
    assert mgr.toggle_favorite(radio) is True and mgr._view_stamp == stamp + 1
    assert "Radio One" in _names(mgr.items_for(SECTION_LIVE))
    assert mgr.toggle_favorite(radio) is False and mgr._view_stamp == stamp + 2
    assert "Radio One" not in _names(mgr.items_for(SECTION_LIVE))
    # Without patterns nothing is matched and nothing moves.
    plain = make_mgr()
    plain_pl = _load(plain)
    stamp = plain._view_stamp
    assert plain.pattern_hides(plain_pl.channels[0]) is False
    assert plain.toggle_favorite(plain_pl.channels[0]) is True and plain._view_stamp == stamp


def test_the_entry_a_loaded_playlist_holds_now(make_mgr):
    """``fresh_copy`` / ``entry_in``: the entry with an item's id in the
    playlist as loaded NOW — a live channel, a film or a series; the item
    itself for an episode (it has no id of its own); None when the playlist
    no longer has it."""
    from types import SimpleNamespace
    from iptv.manager import entry_in
    from iptv.models import Episode
    mgr = make_mgr()
    old_pl = _load(mgr)
    old = old_pl.movies[0]
    new_pl = _load(mgr)                       # the refresh: new objects, the same ids
    served = mgr.fresh_copy(old)
    assert served is new_pl.movies[0] and served is not old and served.id == old.id
    assert mgr.fresh_copy(new_pl.channels[0]) is new_pl.channels[0]
    assert mgr.fresh_copy(new_pl.series[0]) is new_pl.series[0]
    episode = Episode(season=1, episode=1, url="http://x/e.mkv")
    assert mgr.fresh_copy(episode) is episode and entry_in(new_pl, episode) is episode
    assert mgr.fresh_copy(SimpleNamespace()) is not None
    assert mgr.fresh_copy(Movie(id="s1::gone", name="Gone", url="http://x/g.mp4")) is None
    assert entry_in(old_pl, old) is old and entry_in(None, old) is None
    assert entry_in(None, None) is None


def test_hidden_entries_are_not_searched_and_search_takes_any_word_order(make_mgr):
    mgr = make_mgr(names="trailer")
    pl = _load(mgr)
    assert _names(mgr.search("news fox")[SECTION_LIVE]) == ["Fox News"]
    assert mgr.search("trailer a") == {}                  # hidden entries are not offered
    assert mgr.search("film") == {SECTION_MOVIES: [pl.movies[0]]}
    assert mgr.search("   ") == {} and mgr.search("") == {}
    # A word may sit in the name, another in the group.
    assert mgr.search("shop vod") == {SECTION_SERIES: [pl.series[0]]}
    # Without patterns the same search finds the trailers ("a" is in their group too).
    plain = make_mgr()
    plain_pl = _load(plain)
    assert plain.search("trailer a") == {SECTION_MOVIES: plain_pl.movies[1:]}


def test_the_order_of_the_lists_and_how_a_folder_keeps_it(make_mgr):
    mgr = make_mgr()
    rows = [("Ten", "g", SECTION_LIVE), ("Two", "g", SECTION_LIVE),
            ("Two 1", "h", SECTION_LIVE), ("Zoo", "g", SECTION_LIVE),
            ("Beta", "m", SECTION_MOVIES), ("Alpha 10", "m", SECTION_MOVIES),
            ("Alpha 2", "m", SECTION_MOVIES)]
    pl = _load(mgr, rows)
    pl.channels[0].extra["tvg-chno"] = "10"
    pl.channels[1].extra["tvg-chno"] = "2"
    pl.channels[2].extra["tvg-chno"] = "2.1"
    assert mgr.sort_mode == v.SORT_PLAYLIST
    version = mgr.view_version
    assert mgr.set_sort_mode(v.SORT_CHNO) is True
    assert mgr.view_version == version + 1 and mgr.rules_changed_since(version)
    assert mgr.set_sort_mode(v.SORT_CHNO) is False            # nothing moved
    assert mgr.view_version == version + 1 and not mgr.rules_changed_since(version + 1)
    assert mgr.set_sort_mode("nonsense") is False             # ignored, nothing moved
    assert _names(mgr.items_for(SECTION_LIVE)) == ["Two", "Two 1", "Ten", "Zoo"]
    assert _names(mgr.items_for(SECTION_MOVIES)) == ["Beta", "Alpha 10", "Alpha 2"]  # no numbers there
    # A folder (a slice) keeps the section's order.
    assert _names(mgr.items_for(SECTION_LIVE, "g")) == ["Two", "Ten", "Zoo"]
    assert _names(mgr.items_for(SECTION_LIVE, "h")) == ["Two 1"]
    # Search answers stay in playlist order.
    assert _names(mgr.search("t")[SECTION_LIVE]) == ["Ten", "Two", "Two 1"]
    # The lists handed out are copies: the cached order cannot be damaged.
    handed = mgr.items_for(SECTION_LIVE)
    handed.reverse()
    assert _names(mgr.items_for(SECTION_LIVE)) == ["Two", "Two 1", "Ten", "Zoo"]
    mgr.set_sort_mode(v.SORT_NAME)
    assert _names(mgr.items_for(SECTION_LIVE)) == ["Ten", "Two", "Two 1", "Zoo"]
    assert _names(mgr.items_for(SECTION_MOVIES)) == ["Alpha 2", "Alpha 10", "Beta"]  # 2 before 10
    mgr.set_sort_mode(v.SORT_PLAYLIST)
    assert mgr.items_for(SECTION_LIVE) is pl.channels           # the playlist's own list again


def test_patterns_and_order_together_and_a_new_playlist_object(make_mgr):
    mgr = make_mgr(names="zoo")
    rows = [("Ten", "g", SECTION_LIVE), ("Zoo", "g", SECTION_LIVE), ("Two", "g", SECTION_LIVE)]
    pl = _load(mgr, rows)

    def _number(playlist):
        playlist.channels[0].extra["tvg-chno"] = "10"
        playlist.channels[2].extra["tvg-chno"] = "2"
    _number(pl)
    mgr.set_sort_mode(v.SORT_CHNO)
    assert _names(mgr.items_for(SECTION_LIVE)) == ["Two", "Ten"]
    view = mgr._views["s1"]
    assert mgr.items_for(SECTION_LIVE) and mgr._views["s1"] is view      # built once
    # A reload hands the manager a new playlist object: the next list built
    # follows it (lazily — nothing is computed until something asks).
    pl2 = _load(mgr, rows)
    _number(pl2)
    assert mgr._views["s1"] is view
    assert _names(mgr.items_for(SECTION_LIVE)) == ["Two", "Ten"]
    assert mgr._views["s1"] is not view and mgr._views["s1"].playlist is pl2


def test_patterns_change_through_set_sources_only_when_they_really_change(make_mgr):
    mgr = make_mgr(groups="radio")
    _load(mgr)
    version = mgr.view_version
    same = PlaylistSource(id="s1", name="S1", kind="m3u_url", url="http://s/p.m3u",
                          exclude_groups="radio", exclude_names="")
    mgr.set_sources([same])
    assert mgr.view_version == version and not mgr.rules_changed_since(version)
    assert "Radio One" not in _names(mgr.items_for(SECTION_LIVE))
    changed = PlaylistSource(id="s1", name="S1", kind="m3u_url", url="http://s/p.m3u",
                             exclude_groups="", exclude_names="trailer")
    mgr.set_sources([changed])
    assert mgr.view_version == version + 1 and mgr.rules_changed_since(version)
    assert _names(mgr.items_for(SECTION_LIVE)) == ["News 24", "Radio One", "Fox News", "Shop TV"]
    assert _names(mgr.items_for(SECTION_MOVIES)) == ["Ad Film"]
    # Nothing loaded (yet): the counts are simply zero.
    assert mgr.hidden_count("nope") == 0 and mgr.visible_total("nope") == 0


def test_a_pattern_field_is_read_as_text_whatever_the_config_file_put_there(tmp_path):
    """The field is read while the Play tab is built. A hand-edited config
    that holds a list instead of one line (the natural mistake) must not
    bring the tab down with an exception: it is the list's entries, one
    pattern each."""
    assert v.pattern_text(None) == "" and v.pattern_text("") == ""
    assert v.pattern_text("news, sport") == "news, sport"
    assert v.pattern_text(["News", "Radio", None, "Shop*"]) == "News\nRadio\n\nShop*"
    assert v.pattern_text(("a", "b")) == "a\nb" and v.pattern_text(5) == "5"
    assert v.parse_patterns(["News", " Radio ", "", "Shop*"]) == ["News", "Radio", "Shop*"]
    assert v.parse_patterns(None) == []
    assert v.HideRules(["radio"], None).hides(_ch("Radio One", "Radio"))

    # Through the config file and the manager, the way the tab builds it.
    import json
    from config import DeeptorrentConfig
    path = str(tmp_path / "config.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"iptv": {"sources": [
            {"id": "s1", "name": "S1", "url": "http://s/p.m3u",
             "exclude_groups": ["radio", "trailers"], "exclude_names": 12}]}}, f)
    loaded = DeeptorrentConfig.from_file(path).iptv.sources[0]
    src = PlaylistSource(id=loaded.id, name=loaded.name, kind="m3u_url", url=loaded.url,
                         exclude_groups=getattr(loaded, "exclude_groups", "") or "",
                         exclude_names=getattr(loaded, "exclude_names", "") or "")
    mgr = IPTVManager(sources=[src], tmdb_api_key="", data_dir=str(tmp_path / "data"))
    try:
        pl = _load(mgr)
        assert _names(mgr.items_for(SECTION_LIVE)) == ["News 24", "Fox News", "Shop TV"]
        assert mgr.hidden_count() == 3
    finally:
        mgr.shutdown()


def test_the_whole_source_is_listed_as_the_lists_have_it(make_mgr):
    """The domain of a search scoped to a whole source is what the lists
    offer — hidden entries left out, the sort order the one on show."""
    mgr = make_mgr(groups="radio, trailers")
    _load(mgr)
    assert _names(mgr.listed_items()) == ["News 24", "Fox News", "Shop TV", "Ad Film", "Shop Show"]
    mgr.set_sort_mode(v.SORT_NAME)
    assert _names(mgr.listed_items("s1")) == [
        "Fox News", "News 24", "Shop TV", "Ad Film", "Shop Show"]
    assert mgr.listed_items("nope") == []
    # Without rules and order the lists are the playlist's own, as before.
    plain = make_mgr()
    pl = _load(plain)
    assert _names(plain.listed_items()) == _names(pl.channels + pl.movies + pl.series)


def test_recently_watched_offers_what_the_lists_offer(make_mgr):
    """"Recently Watched" is a list like the others: an entry the source's
    hide patterns remove is not offered there either; a favorite stays."""
    mgr = make_mgr(groups="shop")
    pl = _load(mgr)
    for item in pl.channels + pl.movies + pl.series:
        mgr.record_recent(item)
    seen = lambda m: sorted(r["name"] for r in m.recent_visible("s1"))   # noqa: E731
    assert seen(mgr) == ["Ad Film", "Fox News", "News 24", "Radio One", "Shop Show", "Trailer A",
                         "Trailer B"]
    assert "Shop TV" in [r["name"] for r in mgr.recent("s1")]          # the history itself keeps it
    # A favorite is never hidden.
    mgr.cache.add_favorite("s1", make_id("s1", "Shop TV", SECTION_LIVE), SECTION_LIVE)
    _load(mgr)
    assert "Shop TV" in seen(mgr)
    # The patterns off again: every row is back.
    mgr.set_sources([PlaylistSource(id="s1", name="S1", kind="m3u_url", url="http://s/p.m3u")])
    assert "Shop TV" in seen(mgr) and len(seen(mgr)) == 8
    assert mgr.recent_visible("nope") == []


def test_config_round_trips_the_patterns_and_the_order(tmp_path):
    import json
    from config import DeeptorrentConfig, IPTVSourceConfig
    path = str(tmp_path / "config.json")
    cfg = DeeptorrentConfig()
    cfg.iptv.sources = [IPTVSourceConfig(id="a", name="A", url="http://a/p.m3u",
                                         exclude_groups="radio, shop*", exclude_names="promo")]
    cfg.ui_iptv_sort = "chno"
    cfg.to_file(path)
    loaded = DeeptorrentConfig.from_file(path)
    assert loaded.iptv.sources[0].exclude_groups == "radio, shop*"
    assert loaded.iptv.sources[0].exclude_names == "promo"
    assert loaded.ui_iptv_sort == "chno"
    # An unknown order falls back to the provider's; a missing one too.
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"ui_iptv_sort": "random", "iptv": {"sources": [
            {"id": "b", "name": "B", "url": "http://b", "exclude_groups": "x",
             "exclude_names": "y", "unknown_future_field": 1}]}}, f)
    loaded = DeeptorrentConfig.from_file(path)
    assert loaded.ui_iptv_sort == "" and loaded.iptv.sources[0].exclude_groups == "x"
    assert DeeptorrentConfig.from_file(str(tmp_path / "none.json")).ui_iptv_sort == ""


def test_xtream_carries_the_server_s_channel_number():
    from iptv import xtream
    src = PlaylistSource(id="x1", name="X", kind="xtream", url="http://host:8080",
                         username="u", password="p")

    def _fake_get(url, headers=None, timeout=30, **_kw):
        from urllib.parse import parse_qs, urlparse
        resp = mock.Mock()
        resp.raise_for_status = mock.Mock()
        action = (parse_qs(urlparse(url).query).get("action", [""])[0]) or ""
        answers = {
            "": {"user_info": {"auth": 1}, "server_info": {"url": "host", "port": "8080",
                                                            "http_protocol": "http"}},
            "get_live_categories": [{"category_id": "1", "category_name": "News"}],
            "get_live_streams": [
                {"stream_id": 11, "name": "CNN", "num": 5, "epg_channel_id": "cnn.us"},
                {"stream_id": 12, "name": "BBC", "num": "7", "epg_channel_id": ""},
                {"stream_id": 13, "name": "No Num", "epg_channel_id": ""},
            ],
            "get_vod_categories": [], "get_series_categories": [],
        }
        resp.json = lambda: answers.get(action, [])
        return resp

    with mock.patch("iptv.xtream.requests.get", side_effect=_fake_get):
        pl = xtream.load_playlist(src)
    assert [c.name for c in pl.channels] == ["CNN", "BBC", "No Num"]
    assert [v.channel_number(c) for c in pl.channels] == [5.0, 7.0, None]
    assert pl.channels[0].extra["stream_id"] == "11" and pl.channels[0].tvg_id == "cnn.us"
    assert "tvg-chno" not in pl.channels[2].extra
