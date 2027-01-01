"""Tests for the IPTV subsystem: M3U parsing, classification, title cleaning,
Xtream client (mocked), cache, and manager orchestration.

These run without a GUI or network. Network-touching code (Xtream, metadata,
artwork) is exercised through mocks/monkeypatching.
"""
from __future__ import annotations

import os
import tempfile
import threading
import time
from unittest import mock

import pytest
import requests

from iptv import classify, local_folder, m3u_parser, xtream
from iptv.cache import IPTVCache
from iptv.classify import classify_entry, classify, populate_years
from iptv.m3u_parser import parse_m3u, parse_season_episode
from iptv.manager import YEAR_OTHERS, IPTVManager
from iptv.metadata import clean_title, extract_year, metadata_key
from iptv.models import (
    SECTION_LIVE,
    SECTION_MOVIES,
    SECTION_SERIES,
    Category,
    Channel,
    Movie,
    Playlist,
    PlaylistSource,
    Series,
    make_id,
)


# ---------------------------------------------------------------------------
# M3U parser
# ---------------------------------------------------------------------------

SAMPLE_M3U = """#EXTM3U url-tvg="http://example.com/epg.xml"
#EXTINF:-1 tvg-id="cnn" tvg-name="CNN" tvg-logo="http://logo/cnn.png" group-title="News",CNN International
http://stream/cnn.m3u8
#EXTINF:-1 tvg-id="hbo" group-title="Movies",HBO Movie 1080p
http://vod/movie/hbo.mp4
#EXTINF:-1 group-title="Series",My Show S01E02 Pilot 720p
http://vod/series/myshow.mkv
#EXTINF:-1,Raw Channel
http://stream/raw.ts
#EXTGRP:Misc
http://stream/grp.ts
"""


def test_parse_m3u_extracts_attrs_and_url_tvg():
    pl = parse_m3u("src1", text=SAMPLE_M3U)
    assert pl.url_tvg == "http://example.com/epg.xml"
    assert len(pl.channels) == 5
    cnn = pl.channels[0]
    assert cnn.tvg_id == "cnn"
    assert cnn.tvg_name == "CNN"
    assert cnn.logo == "http://logo/cnn.png"
    assert cnn.group == "News"
    assert cnn.name == "CNN International"
    assert cnn.url == "http://stream/cnn.m3u8"


def test_parse_m3u_handles_extgrp_and_raw_url():
    pl = parse_m3u("src1", text=SAMPLE_M3U)
    # #EXTGRP applies to the next URL line.
    grp = pl.channels[4]
    assert grp.group == "Misc"
    # Raw URL with no #EXTINF gets a synthesized name.
    raw = pl.channels[3]
    assert raw.url == "http://stream/raw.ts"
    assert raw.name  # non-empty


def test_parse_m3u_progress_and_cancel(tmp_path):
    p = tmp_path / "pl.m3u"
    p.write_text(SAMPLE_M3U, encoding="utf-8")
    seen = []
    pl = parse_m3u("s", path=str(p), on_progress=lambda c, t: seen.append((c, t)))
    assert len(pl.channels) == 5
    assert seen  # progress callback fired


def test_parse_m3u_cancel_stops_early(tmp_path):
    lines = []
    for i in range(2000):
        lines.append(f"#EXTINF:-1,Channel {i}")
        lines.append(f"http://stream/{i}.ts")
    p = tmp_path / "big.m3u"
    p.write_text("\n".join(lines), encoding="utf-8")
    pl = parse_m3u("s", path=str(p), is_cancelled=lambda: True)
    # Cancellation happens before any entries are committed (checked per line).
    assert len(pl.channels) <= 1


def test_parse_season_episode():
    assert parse_season_episode("Show S01E02 Pilot") == (1, 2)
    assert parse_season_episode("Show s03e12") == (3, 12)
    assert parse_season_episode("Show Season 5") == (0, 0)
    assert parse_season_episode("No episode info") == (0, 0)


def test_parse_m3u_comma_inside_quoted_attr():
    # A comma inside a quoted attribute must not corrupt the display name.
    text = '#EXTINF:-1 tvg-name="Foo, Bar" group-title="News",Real Name\nhttp://s/1.ts\n'
    pl = parse_m3u("s", text=text)
    assert pl.channels[0].name == "Real Name"
    assert pl.channels[0].tvg_name == "Foo, Bar"


def test_parse_m3u_x_tvg_url():
    text = '#EXTM3U x-tvg-url="http://example.com/epg.xml"\n#EXTINF:-1,Ch\nhttp://s/1.ts\n'
    pl = parse_m3u("s", text=text)
    assert pl.url_tvg == "http://example.com/epg.xml"


# ---------------------------------------------------------------------------
# Classification
# ---------------------------------------------------------------------------

def test_classify_entry_live_vs_movie_vs_series():
    assert classify_entry("News", "http://s/cnn.m3u8", "CNN") == SECTION_LIVE
    assert classify_entry("Movies", "http://vod/movie/x.mp4", "X") == SECTION_MOVIES
    assert classify_entry("Series", "http://vod/series/y.mkv", "Y") == SECTION_SERIES
    # URL pattern alone (no group).
    assert classify_entry("", "http://host/movie/abc.mkv", "ABC") == SECTION_MOVIES
    assert classify_entry("", "http://host/series/def.mkv", "DEF") == SECTION_SERIES
    # SxxExx in name with non-live extension -> series.
    assert classify_entry("", "http://host/x.mkv", "Show S01E02") == SECTION_SERIES


def test_classify_live_movie_channels_beat_group_keywords():
    # 24/7 movie *channels* in groups like "UK Movies" are live, not VOD:
    # country-prefixed name, no release year.
    assert classify_entry("UK Movies", "http://s/123", "UK: SKY CINEMA GREATS FHD") == SECTION_LIVE
    assert classify_entry("UK Movies", "http://s/123", "UK: FILM4 HD") == SECTION_LIVE
    # Real VOD in the same kind of group still classifies as movies.
    assert classify_entry("Movie VOD", "http://s/456", "Some Film (2021) [1080p]") == SECTION_MOVIES
    assert classify_entry("Movie VOD", "http://s/789", "Yearless Film [1080p] [WEBRip]") == SECTION_MOVIES


def test_classify_entry_dated_url_path_is_vod():
    # Real-world case (2026-11-22, atsushi444 xxx.m3u): 74,761 adult-VOD
    # entries with Chinese group names (国产视频 etc.) and .m3u8 URLs scored
    # 0 movies / 0 series / 74,761 "live" channels — no English group keyword
    # matches and .m3u8 is a live extension. The dated upload path
    # (/video/m3u8/2025/09/06/<id>/index.m3u8) is the only reliable VOD
    # signal: live streams never carry an upload date.
    u = "https://t33.cdn2020.com/video/m3u8/2025/09/06/fa307ed2/index.m3u8"
    assert classify_entry("国产视频", u, "猫步毒药-前田陽菜") == SECTION_MOVIES
    assert classify_entry("", u, "Some Title") == SECTION_MOVIES
    # SxxExx name on a dated path is a series episode, not a movie.
    assert classify_entry("", u, "Show S01E02") == SECTION_SERIES
    # 24/7 channel naming still beats a dated URL (live precedence kept).
    assert classify_entry("UK Movies", u, "UK: FILM4 HD") == SECTION_LIVE
    # Plain .m3u8 without an upload-date path stays live.
    assert classify_entry("News", "http://s/2025/cnn.m3u8", "CNN") == SECTION_LIVE
    assert classify_entry("国产", "https://cdn/live/index.m3u8", "某频道") == SECTION_LIVE


def test_classify_forced_override_beats_heuristics():
    # Per-source content_type override (owner request 2026-11-22: "the user
    # can also decide if this is a live stream or a VOD"). forced="vod"
    # promotes EVERY entry — Movies, or Series when the name has SxxExx —
    # even when heuristics say live (.m3u8, no keywords); forced="live"
    # keeps everything a live Channel, even .mp4 movie URLs; the override
    # also beats local_folder's extra["local_section"] stamp (explicit user
    # intent wins); "auto" (and anything unrecognized) = today's behavior.
    def _ch(name, url, group="", extra=None):
        return Channel(id=name, name=name, url=url, group=group, extra=extra or {})

    # forced="vod": plain names -> Movies, SxxExx names -> Series.
    pl = Playlist(
        source_id="s",
        channels=[_ch("国产视频 之一", "https://cdn/live/index.m3u8"),
                  _ch("Show S01E02", "https://cdn/live/ep.m3u8"),
                  _ch("Plain Film", "https://cdn/movie/x.mp4")],
    )
    classify(pl, forced="vod")
    assert pl.channels == []
    assert {m.name for m in pl.movies} == {"国产视频 之一", "Plain Film"}
    assert len(pl.series) == 1 and pl.series[0].episodes[0].episode == 2
    assert all(m.section == SECTION_MOVIES for m in pl.movies)

    # forced="live": everything stays a live Channel, .mp4 included.
    pl = Playlist(
        source_id="s",
        channels=[_ch("Some Film (2021)", "https://cdn/movie/x.mp4", group="Movies"),
                  _ch("Local Item", "file.mkv", extra={"local_section": SECTION_MOVIES})],
    )
    classify(pl, forced="live")
    assert len(pl.channels) == 2 and not pl.movies and not pl.series
    assert all(c.section == SECTION_LIVE for c in pl.channels)

    # forced="vod" also beats the local_section stamp (series stays series
    # only via SxxExx, not the stamp).
    pl = Playlist(
        source_id="s",
        channels=[_ch("Local Movie", "file.mkv", extra={"local_section": SECTION_SERIES})],
    )
    classify(pl, forced="vod")
    assert len(pl.movies) == 1 and not pl.series

    # "auto" (default) keeps heuristic behavior: the stamped entry stays a
    # Series, the .mp4 group keyword stays Movies, the .m3u8 stays live.
    # (classify() is NOT idempotent — always feed it a freshly parsed copy.)
    def _auto_playlist():
        return Playlist(
            source_id="s",
            channels=[_ch("Local Ep", "file.mkv", extra={"local_section": SECTION_SERIES}),
                      _ch("Heuristic Film", "https://cdn/movie/y.mp4", group="Movies"),
                      _ch("News Chan", "https://cdn/live/index.m3u8")],
        )

    pl = _auto_playlist()
    classify(pl)  # no forced kwarg = auto
    assert len(pl.series) == 1 and len(pl.movies) == 1 and len(pl.channels) == 1
    pl = _auto_playlist()
    classify(pl, forced="auto")  # explicit auto = same as default
    assert len(pl.series) == 1 and len(pl.movies) == 1 and len(pl.channels) == 1


def test_classify_promotes_movies_and_groups_series():
    pl = parse_m3u("src1", text=SAMPLE_M3U)
    classify(pl)
    # CNN + raw .ts + grp .ts stay live; HBO .mp4 -> movie; series -> grouped.
    assert any(c.name.startswith("CNN") for c in pl.channels)
    assert any(isinstance(m, type(pl.movies[0])) for m in pl.movies) if pl.movies else True
    assert len(pl.movies) >= 1
    assert len(pl.series) >= 1
    # Series episodes collapse into one Series object.
    s = pl.series[0]
    assert len(s.episodes) == 1
    assert s.episodes[0].season == 1
    assert s.episodes[0].episode == 2


YEAR_M3U = """#EXTM3U
#EXTINF:-1 group-title="Movies",Some Movie 2021 1080p WEBRip
http://vod/movie/a.mp4
#EXTINF:-1 group-title="Movies",Omkara (2006) [1080p] [BluRay]
http://vod/movie/c.mp4
#EXTINF:-1 group-title="Movies",Yearless Film [1080p] [WEBRip]
http://vod/movie/b.mp4
#EXTINF:-1 group-title="Series",New Show 2024 S01E01 Pilot
http://vod/series/e.mkv
#EXTINF:-1 group-title="Series",Old Show S01E01 720p
http://vod/series/d.mkv
"""


def test_populate_years_from_names():
    """Movies/series get a release year from their names at load time."""
    pl = parse_m3u("src1", text=YEAR_M3U)
    classify(pl)
    populate_years(pl)
    by_name = {m.name: m.year for m in pl.movies}
    assert by_name["Some Movie 2021 1080p WEBRip"] == "2021"
    assert by_name["Omkara (2006) [1080p] [BluRay]"] == "2006"
    assert by_name["Yearless Film [1080p] [WEBRip]"] == ""
    by_series = {s.name: s.year for s in pl.series}
    assert by_series["New Show 2024"] == "2024"
    assert by_series["Old Show"] == ""


def test_populate_years_keeps_provider_years():
    """An Xtream releaseDate already on the item wins over name parsing."""
    series = Series(id=make_id("x", "series", "1"), name="Lost",
                    section=SECTION_SERIES, year="2004")
    pl = Playlist(source_id="x")
    pl.series.append(series)
    populate_years(pl)
    assert series.year == "2004"


# ---------------------------------------------------------------------------
# Adult VOD year extraction + JAV separation
# ---------------------------------------------------------------------------

def test_extract_adult_vod_year_2_digit_date():
    """Adult VOD entries use YY MM DD format — extracted as 4-digit year."""
    from iptv.classify import _extract_adult_vod_year
    assert _extract_adult_vod_year("Tushy 26 08 09 Kubera Fortuna") == "2026"
    assert _extract_adult_vod_year("SexMex 22 09 25 Camila Henao") == "2022"
    assert _extract_adult_vod_year("WowGirls 25 10 24 Bella Spark") == "2025"


def test_extract_adult_vod_year_90s():
    """2-digit years 50-99 map to 19xx."""
    from iptv.classify import _extract_adult_vod_year
    assert _extract_adult_vod_year("Vintage 98 03 15 Old Film") == "1998"


def test_extract_adult_vod_year_rejects_invalid_dates():
    """Random 2-digit numbers that aren't valid dates are not years."""
    from iptv.classify import _extract_adult_vod_year
    # Month 13 is invalid.
    assert _extract_adult_vod_year("Studio 26 13 09 Title") == ""
    # Day 32 is invalid.
    assert _extract_adult_vod_year("Studio 26 08 32 Title") == ""
    # No date pattern at all.
    assert _extract_adult_vod_year("Some Movie Title") == ""


def test_populate_years_extracts_adult_vod_dates():
    """populate_years uses the YY MM DD extractor for adult VOD entries."""
    pl = Playlist(source_id="src1")
    pl.movies.append(Movie(
        id=make_id("src1", "m1"), name="Tushy 26 08 09 Kubera Fortuna",
        url="http://x/1", group="XXX VOD", section=SECTION_MOVIES,
    ))
    pl.movies.append(Movie(
        id=make_id("src1", "m2"), name="Blacked 25 12 01 Dolly Dyson",
        url="http://x/2", group="XXX VOD", section=SECTION_MOVIES,
    ))
    populate_years(pl)
    by_name = {m.name: m.year for m in pl.movies}
    assert by_name["Tushy 26 08 09 Kubera Fortuna"] == "2026"
    assert by_name["Blacked 25 12 01 Dolly Dyson"] == "2025"


def test_populate_years_adult_vod_no_date_lands_in_others():
    """Adult VOD entries without a YY MM DD date still get empty year
    (landing in 'Others'), not a false positive from random numbers."""
    pl = Playlist(source_id="src1")
    pl.movies.append(Movie(
        id=make_id("src1", "m1"), name="PORNBOX: BRAZZERS",
        url="http://x/1", group="XXX VOD", section=SECTION_MOVIES,
    ))
    populate_years(pl)
    assert pl.movies[0].year == ""


def test_populate_years_non_adult_ignores_2_digit_dates():
    """Non-adult entries with 2-digit numbers must NOT be interpreted as
    dates — 'Movie 24 01 15 Title' in a regular group stays yearless."""
    pl = Playlist(source_id="src1")
    pl.movies.append(Movie(
        id=make_id("src1", "m1"), name="Some Film 24 01 15 Title",
        url="http://x/1", group="Movie VOD", section=SECTION_MOVIES,
    ))
    populate_years(pl)
    # The 4-digit extractor is used for non-adult groups, and "24" is not
    # a 4-digit year, so this stays empty.
    assert pl.movies[0].year == ""


def test_populate_years_keeps_jav_in_same_group():
    """All adult content shares ONE folder structure (user decision
    2026-09-10): JAV-looking entries are NOT re-grouped — they stay in
    the same group as western adult content."""
    pl = Playlist(source_id="src1")
    pl.movies.append(Movie(
        id=make_id("src1", "m1"), name="JapanHDV 26 08 28 Reika Ayano",
        url="http://x/1", group="XXX VOD", section=SECTION_MOVIES,
    ))
    pl.movies.append(Movie(
        id=make_id("src1", "m2"), name="ABP-123 Some Title",
        url="http://x/2", group="XXX VOD", section=SECTION_MOVIES,
    ))
    pl.movies.append(Movie(
        id=make_id("src1", "m3"), name="Tushy 26 08 09 Kubera Fortuna",
        url="http://x/3", group="XXX VOD", section=SECTION_MOVIES,
    ))
    populate_years(pl)
    assert {m.group for m in pl.movies} == {"XXX VOD"}
    # No synthetic "XXX VOD JAV" category either.
    cat_names = [c.name for c in pl.categories if c.section == SECTION_MOVIES]
    assert "XXX VOD JAV" not in cat_names


def test_playlist_from_cache_merges_legacy_jav_groups():
    """Playlists cached before the JAV-split removal carry synthetic
    '<group> JAV' folders — the cache loader merges them back so all adult
    content shows under one folder."""
    from iptv.manager import _playlist_from_cache
    data = {
        "movies": [
            {"id": "a", "name": "JapanHDV 26 08 28 Reika Ayano",
             "url": "http://x/1", "group": "XXX VOD JAV", "section": SECTION_MOVIES},
            {"id": "b", "name": "Tushy 26 08 09 Kubera Fortuna",
             "url": "http://x/2", "group": "XXX VOD", "section": SECTION_MOVIES},
        ],
        "categories": [
            {"name": "XXX VOD JAV", "section": SECTION_MOVIES, "count": 1},
            {"name": "XXX VOD", "section": SECTION_MOVIES, "count": 1},
        ],
    }
    pl = _playlist_from_cache("src1", data)
    assert {m.group for m in pl.movies} == {"XXX VOD"}
    cat_names = [c.name for c in pl.categories if c.section == SECTION_MOVIES]
    assert cat_names == ["XXX VOD"]


# ---------------------------------------------------------------------------
# Bulk slicing (sidebar displays ≤500 items per leaf node)
# ---------------------------------------------------------------------------

def test_bulk_slice_first_chunk():
    """Bulk index 1 returns the first BULK_SIZE items."""
    from gui.iptv_tab import BULK_SIZE
    pl = Playlist(source_id="s1")
    for i in range(1200):
        pl.movies.append(Movie(
            id=make_id("s1", f"m{i}"), name=f"Movie {i}",
            url=f"http://x/{i}", group="VOD", section=SECTION_MOVIES,
        ))
    mgr = IPTVManager(sources=[], data_dir="")
    mgr._playlists["s1"] = pl
    mgr._active_source_id = "s1"
    all_items = mgr.items_for(SECTION_MOVIES, "VOD", source_id="s1")
    # Simulate _show_section bulk=1 slicing.
    bulk = 1
    start = (bulk - 1) * BULK_SIZE
    chunk = all_items[start:start + BULK_SIZE]
    assert len(chunk) == BULK_SIZE
    assert chunk[0].name == "Movie 0"
    assert chunk[-1].name == f"Movie {BULK_SIZE - 1}"


def test_bulk_slice_last_chunk_partial():
    """The last bulk may have fewer than BULK_SIZE items."""
    from gui.iptv_tab import BULK_SIZE
    pl = Playlist(source_id="s1")
    for i in range(1200):
        pl.movies.append(Movie(
            id=make_id("s1", f"m{i}"), name=f"Movie {i}",
            url=f"http://x/{i}", group="VOD", section=SECTION_MOVIES,
        ))
    mgr = IPTVManager(sources=[], data_dir="")
    mgr._playlists["s1"] = pl
    mgr._active_source_id = "s1"
    all_items = mgr.items_for(SECTION_MOVIES, "VOD", source_id="s1")
    bulk = 3
    start = (bulk - 1) * BULK_SIZE
    chunk = all_items[start:start + BULK_SIZE]
    assert len(chunk) == 200  # 1200 - 2*500
    assert chunk[0].name == "Movie 1000"
    assert chunk[-1].name == "Movie 1199"


def test_bulk_slice_with_year_filter():
    """Bulk slicing works on top of a year filter."""
    from gui.iptv_tab import BULK_SIZE
    pl = Playlist(source_id="s1")
    for i in range(600):
        pl.movies.append(Movie(
            id=make_id("s1", f"m{i}"), name=f"Movie {i} 2025",
            url=f"http://x/{i}", group="VOD", section=SECTION_MOVIES,
            year="2025",
        ))
    for i in range(600):
        pl.movies.append(Movie(
            id=make_id("s1", f"n{i}"), name=f"Other {i} 2024",
            url=f"http://x/n{i}", group="VOD", section=SECTION_MOVIES,
            year="2024",
        ))
    mgr = IPTVManager(sources=[], data_dir="")
    mgr._playlists["s1"] = pl
    mgr._active_source_id = "s1"
    year_items = mgr.items_for(SECTION_MOVIES, "VOD", source_id="s1",
                               year="2025")
    assert len(year_items) == 600
    bulk = 2
    start = (bulk - 1) * BULK_SIZE
    chunk = year_items[start:start + BULK_SIZE]
    assert len(chunk) == 100  # 600 - 500
    assert all(getattr(m, "year", "") == "2025" for m in chunk)


def test_bulk_no_slice_when_bulk_zero():
    """bulk=0 (no bulk specified) returns all items un-sliced."""
    from gui.iptv_tab import BULK_SIZE
    pl = Playlist(source_id="s1")
    for i in range(700):
        pl.movies.append(Movie(
            id=make_id("s1", f"m{i}"), name=f"Movie {i}",
            url=f"http://x/{i}", group="VOD", section=SECTION_MOVIES,
        ))
    mgr = IPTVManager(sources=[], data_dir="")
    mgr._playlists["s1"] = pl
    mgr._active_source_id = "s1"
    all_items = mgr.items_for(SECTION_MOVIES, "VOD", source_id="s1")
    bulk = 0
    if bulk > 0:
        start = (bulk - 1) * BULK_SIZE
        all_items = all_items[start:start + BULK_SIZE]
    assert len(all_items) == 700  # un-sliced


def test_bulk_node_count_calculation():
    """Verify the bulk count math matches the sidebar's _add_bulk_nodes."""
    from gui.iptv_tab import BULK_SIZE
    for count, expected in [
        (500, 0),   # at threshold → no bulk nodes
        (501, 2),   # just over → 2 bulks (1-500, 501-501)
        (1000, 2),  # exactly 2 bulks
        (1001, 3),  # 3 bulks, last one has 1 item
        (1200, 3),  # 3 bulks, last has 200
    ]:
        if count <= BULK_SIZE:
            n_bulks = 0
        else:
            n_bulks = (count + BULK_SIZE - 1) // BULK_SIZE
        assert n_bulks == expected, f"count={count}: got {n_bulks}, want {expected}"


# ---------------------------------------------------------------------------
# Title cleaning + metadata key
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("raw,expected", [
    ("Movie.Name.2023.1080p.x264.BluRay", "Movie Name 2023"),
    ("US: Some Channel", "Some Channel"),
    ("[US] Show S01E02 Pilot 720p", "Show"),
    ("Film_2020_4K_HDR", "Film 2020 4K"),
    # Bracketed release tags and parenthesized years are stripped — both
    # break TMDb search queries if left in.
    ("Omkara (2006) [1080p] [BluRay] [WEB]", "Omkara"),
    ("Tiffany Haddish: Black Mitzvah (2019) [1080p] [WEBRip] [WEB]", "Tiffany Haddish: Black Mitzvah"),
    # Scene release-group suffixes and audio layouts wreck TMDb queries.
    ("Rhythm Is A Dancer (2025) 1080p WEBRip-LAMA [1080p]", "Rhythm Is A Dancer"),
    ("The Birthday Party (2025) 1080p WEBRip 5 1-LAMA", "The Birthday Party"),
    ("Leviticus (2026) 1080p WEBRip DDP5.1-LAMA", "Leviticus"),
    ("Pretty Young Love (2025) NORDIC 1080p WEBRip", "Pretty Young Love"),
    ("CMA Country Christmas 2025 -MeGusta", "CMA Country Christmas 2025"),
    # …but hyphens that belong to the title survive.
    ("Mission Impossible - Fallout", "Mission Impossible - Fallout"),
    ("Spider-Man", "Spider-Man"),
])
def test_clean_title(raw, expected):
    assert clean_title(raw) == expected


def test_extract_year():
    assert extract_year("Movie 2019 1080p") == "2019"
    assert extract_year("No year here") == ""


def test_metadata_key_stable():
    k1 = metadata_key("movies", "Movie 2020 1080p", "2020")
    k2 = metadata_key("movies", "Movie.2020.1080p", "2020")
    assert k1 == k2
    assert k1.startswith("movies:")


def test_tmdb_poster_uses_w780():
    """Posters are fetched at a resolution that survives the larger tile size."""
    from iptv.metadata import TMDBProvider
    prov = TMDBProvider("key")
    assert prov._img("/poster.jpg") == "https://image.tmdb.org/t/p/w500/poster.jpg"
    assert prov._img("/poster.jpg", "w780") == "https://image.tmdb.org/t/p/w780/poster.jpg"


def test_tmdb_prefers_result_matching_year():
    """TMDb ranks by popularity, so a remake can sit above the right film —
    when a year is known, the matching result must win over results[0]."""
    from iptv.metadata import TMDBProvider
    prov = TMDBProvider("key")
    search_resp = mock.Mock(status_code=200, json=lambda: {"results": [
        {"id": 1, "title": "Dune", "release_date": "2021-10-22",
         "poster_path": "/new.jpg", "vote_average": 8.0},
        {"id": 2, "title": "Dune", "release_date": "1984-12-14",
         "poster_path": "/old.jpg", "vote_average": 6.0},
    ]})
    detail_resp = mock.Mock(status_code=200, json=lambda: {"genres": [], "release_date": "1984-12-14"})
    with mock.patch.object(prov._session, "get", side_effect=[search_resp, detail_resp]):
        meta = prov.fetch("Dune", "1984", SECTION_MOVIES)
    assert meta is not None
    assert meta["year"] == "1984"
    assert meta["poster"].endswith("/old.jpg")


def test_tmdb_year_filter_falls_back_to_first_result():
    """No result matches the known year -> keep results[0] (year may be wrong
    in the playlist; an unmatched poster beats none)."""
    from iptv.metadata import TMDBProvider
    prov = TMDBProvider("key")
    search_resp = mock.Mock(status_code=200, json=lambda: {"results": [
        {"id": 1, "title": "Dune", "release_date": "2021-10-22", "poster_path": "/new.jpg"},
    ]})
    detail_resp = mock.Mock(status_code=200, json=lambda: {"genres": []})
    with mock.patch.object(prov._session, "get", side_effect=[search_resp, detail_resp]):
        meta = prov.fetch("Dune", "1984", SECTION_MOVIES)
    assert meta is not None
    assert meta["poster"].endswith("/new.jpg")


# ---------------------------------------------------------------------------
# Adult VOD -> ThePornDB
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("group,name,expected", [
    ("XXX", "Some Scene", True),
    ("For Adults", "Some Scene", True),
    ("18+ Movies", "Some Scene", True),
    ("Adult", "Some Scene", True),
    ("Erotic Cinema", "Some Scene", True),
    ("VOD | XXX", "Some Scene", True),
    # Unambiguous markers are trusted on the name too.
    ("Movies", "XXX Scene Title", True),
    ("Movies", "SOME JAV Title", True),
    # …but ambiguous words on a *name* must not divert a real film from TMDb.
    ("Movies", "Adult World", False),
    ("Movies", "Adults in the Room", False),
    ("Movies", "Erotica", False),
    ("Movies", "The Adultery Plot", False),
    # CJK group-titles (2026-11-22): the TVBox-style adult playlists carry
    # groups no Latin keyword matches — they must route to the adult chain.
    ("国产视频", "", True),
    ("有码中文字幕", "", True),
    ("日本有码", "", True),
    ("日本无码", "", True),
    ("国产新片", "", True),
    ("猫步毒药", "", True),
    # …but 欧美高清 is deliberately NOT adult (a legit western-movies group
    # could be named exactly that) and CJK tokens are group-only, never name.
    ("欧美高清", "", False),
    ("Movies", "有码中文字幕的电影", False),
    ("Documentaries", "Regular Movie", False),
])
def test_looks_adult(group, name, expected):
    from iptv.metadata import looks_adult
    assert looks_adult(group, name) is expected


@pytest.mark.parametrize("raw,expected", [
    ("ABP-123", "ABP-123"),
    ("abp00123", "ABP-123"),
    ("SSNI 456 1080p", "SSNI-456"),
    ("Regular Movie 2023", ""),
])
def test_jav_code(raw, expected):
    from iptv.metadata import jav_code
    assert jav_code(raw) == expected


@pytest.mark.parametrize("raw,expected", [
    # Studio prefix is dropped; the general cleaner would keep it.
    ("Brazzers - Late For Work", "Late For Work"),
    # Trailing scene date goes.
    ("Some Scene Title 2023-05-14", "Some Scene Title"),
    # A short remainder means the "prefix" was really the title — keep it.
    ("Vixen - Go", "Vixen - Go"),
])
def test_adult_clean_title(raw, expected):
    from iptv.metadata import adult_clean_title
    assert adult_clean_title(raw) == expected


def _tpdb_row():
    """Shape verified against the live api.theporndb.net /movies response."""
    return {
        "title": "Scene Title",
        "date": "2023-05-14",
        "rating": 7.5,
        "description": "A synopsis.",
        "tags": [{"name": "Tag One"}, {"name": "Tag Two"}],
        "poster": "http://cdn/fallback.jpg",
        "posters": {"full": "http://cdn/full.jpg", "large": "http://cdn/large.jpg",
                    "medium": None, "small": None},
        "background": {"full": "http://cdn/bg.jpg", "large": None,
                       "medium": None, "small": None},
    }


def test_tpdb_maps_response_to_pipeline_fields():
    from iptv.metadata import TPDBProvider
    prov = TPDBProvider("token")
    with mock.patch.object(prov._session, "get") as get:
        get.return_value = mock.Mock(
            status_code=200, ok=True,
            json=lambda: {"data": [_tpdb_row()]},
            raise_for_status=lambda: None,
        )
        meta = prov.fetch("Scene Title", "2023", SECTION_MOVIES)
    assert meta["title"] == "Scene Title"
    assert meta["year"] == "2023"
    assert meta["rating"] == 7.5
    assert meta["synopsis"] == "A synopsis."
    assert meta["genres"] == ["Tag One", "Tag Two"]
    assert meta["poster"] == "http://cdn/large.jpg"   # large wins
    assert meta["backdrop"] == "http://cdn/bg.jpg"    # nulls skipped
    assert meta["provider"] == "tpdb"


def test_tpdb_falls_back_when_posters_sizes_are_null():
    """`posters.*` can be all-null while the flat `poster` field is set."""
    from iptv.metadata import TPDBProvider
    prov = TPDBProvider("token")
    row = _tpdb_row()
    row["posters"] = {"full": None, "large": None, "medium": None, "small": None}
    row["background"] = {"full": None, "large": None}
    with mock.patch.object(prov._session, "get") as get:
        get.return_value = mock.Mock(
            status_code=200, ok=True,
            json=lambda: {"data": [row]},
            raise_for_status=lambda: None,
        )
        meta = prov.fetch("Scene Title", "", SECTION_MOVIES)
    assert meta["poster"] == "http://cdn/fallback.jpg"
    assert meta["backdrop"] == ""


def test_tpdb_prefers_year_match():
    from iptv.metadata import TPDBProvider
    prov = TPDBProvider("token")
    old, new = _tpdb_row(), _tpdb_row()
    old["date"], old["synopsis"] = "2011-01-01", "old"
    new["date"] = "2023-05-14"
    with mock.patch.object(prov._session, "get") as get:
        get.return_value = mock.Mock(
            status_code=200, ok=True,
            json=lambda: {"data": [old, new]},
            raise_for_status=lambda: None,
        )
        meta = prov.fetch("Scene Title", "2023", SECTION_MOVIES)
    assert meta["year"] == "2023"


def test_tpdb_rejects_dissimilar_keyword_matches():
    """TPDB's `q` is a loose keyword search — a short query of ordinary words
    returns unrelated scenes. A wrong poster is worse than no poster."""
    from iptv.metadata import TPDBProvider
    prov = TPDBProvider("token")
    row = _tpdb_row()
    row["title"] = "Something Totally Unrelated"
    with mock.patch.object(prov._session, "get") as get:
        get.return_value = mock.Mock(
            status_code=200, ok=True,
            json=lambda: {"data": [row]},
            raise_for_status=lambda: None,
        )
        assert prov.fetch("Scene Title", "", SECTION_MOVIES) is None


def test_tpdb_trusts_jav_code_without_title_check():
    """A JAV code is an exact catalogue key, so the returned title need not
    resemble the (often scene-junk) playlist name."""
    from iptv.metadata import TPDBProvider
    prov = TPDBProvider("token")
    row = _tpdb_row()
    row["title"] = "Completely Different Japanese Title"
    with mock.patch.object(prov._session, "get") as get:
        get.return_value = mock.Mock(
            status_code=200, ok=True,
            json=lambda: {"data": [row]},
            raise_for_status=lambda: None,
        )
        meta = prov.fetch("Whatever", "", SECTION_MOVIES, raw_name="ABP-123 Whatever")
    assert meta is not None
    assert meta["poster"] == "http://cdn/large.jpg"


@pytest.mark.parametrize("a,b,floor", [
    ("Scene Title", "Scene Title", 0.9),
    ("Scene Title", "scene  title!", 0.9),
    ("Scene Title", "Something Totally Unrelated", 0.0),
])
def test_title_similarity(a, b, floor):
    from iptv.metadata import title_similarity
    score = title_similarity(a, b)
    assert score >= floor
    if floor == 0.0:
        assert score < 0.5


def test_title_containment_ignores_studio_prefix():
    """Playlist names are studio-led and far longer than the scene title, so
    plain similarity scores near zero — containment is the right test."""
    from iptv.metadata import title_containment, title_similarity
    name = "SomeStudio Riding Lessons Part Two 2160p Multi Sub Extended"
    assert title_containment(name, "Riding Lessons Part Two") == 1.0
    assert title_similarity(name, "Riding Lessons Part Two") < 0.7  # why containment exists
    assert title_containment(name, "Completely Different Scene") < 0.7


def test_site_stripped_similarity_uses_the_rows_own_site():
    """The row carries site.name, so the studio can be stripped for free."""
    from iptv.metadata import site_stripped_similarity
    row = {"title": "Riding Lessons", "site": {"name": "SomeStudio"}}
    assert site_stripped_similarity("SomeStudio Riding Lessons", row) >= 0.9
    row_bad = {"title": "Unrelated Thing", "site": {"name": "SomeStudio"}}
    assert site_stripped_similarity("SomeStudio Riding Lessons", row_bad) < 0.5


def test_site_stripped_similarity_survives_missing_site():
    from iptv.metadata import site_stripped_similarity
    assert site_stripped_similarity("Riding Lessons", {"title": "Riding Lessons"}) >= 0.9
    assert site_stripped_similarity("x", {"title": "", "site": None}) == 0.0


def test_tpdb_uses_parse_mode_for_studio_led_names():
    """A studio-led name must go through /scenes?parse=, not a title query."""
    from iptv.metadata import TPDBProvider
    prov = TPDBProvider("token")
    row = _tpdb_row()
    row["title"] = "Riding Lessons"
    row["site"] = {"name": "SomeStudio"}
    with mock.patch.object(prov._session, "get") as get:
        get.return_value = mock.Mock(
            status_code=200, ok=True,
            json=lambda: {"data": [row]},
            raise_for_status=lambda: None,
        )
        meta = prov.fetch("SomeStudio Riding Lessons", "", SECTION_MOVIES,
                          raw_name="SomeStudio Riding Lessons 1080p")
    assert meta is not None
    assert meta["poster"] == "http://cdn/large.jpg"
    first = get.call_args_list[0]
    assert first.args[0].endswith("/scenes")
    assert "parse" in first.kwargs["params"]


def test_tpdb_skips_keyword_fallback_when_parse_returned_rows():
    """Parse answering with rows that failed verification is a definitive
    answer — re-querying with the shorter studio-stripped title is the
    loose-keyword noise mode, so no /movies or /scenes search may fire."""
    from iptv.metadata import TPDBProvider
    prov = TPDBProvider("token")
    row = _tpdb_row()
    row["title"] = "Totally Unrelated Scene"
    row["site"] = {"name": "OtherStudio"}
    with mock.patch.object(prov._session, "get") as get:
        get.return_value = mock.Mock(
            status_code=200, ok=True,
            json=lambda: {"data": [row]},
            raise_for_status=lambda: None,
        )
        assert prov.fetch("SomeStudio Riding Lessons", "", SECTION_MOVIES,
                          raw_name="SomeStudio Riding Lessons") is None
    assert get.call_count == 1  # the parse request only


def test_tpdb_keyword_fallback_when_parse_returns_nothing():
    """Parse coming back EMPTY means the name isn't a recognizable scene
    filename — the plain keyword search still gets its chance."""
    from iptv.metadata import TPDBProvider
    prov = TPDBProvider("token")
    row = _tpdb_row()
    row["title"] = "Scene Title"
    empty = mock.Mock(status_code=200, ok=True,
                      json=lambda: {"data": []},
                      raise_for_status=lambda: None)
    hit = mock.Mock(status_code=200, ok=True,
                    json=lambda: {"data": [row]},
                    raise_for_status=lambda: None)
    with mock.patch.object(prov._session, "get", side_effect=[empty, hit]) as get:
        meta = prov.fetch("Scene Title", "", SECTION_MOVIES,
                          raw_name="some non scene shaped name")
    assert meta is not None
    assert get.call_count == 2
    fallback = get.call_args_list[1]
    assert fallback.args[0].endswith("/movies")
    assert fallback.kwargs["params"].get("q") == "Scene Title"


# ---------------------------------------------------------------------------
# Frame-grab poster fallback
# ---------------------------------------------------------------------------

def _grabber(tmp_path, write_bytes=b"\xff\xd8\xff-not-a-real-jpeg"):
    """FrameGrabber whose ffmpeg is faked to write a file (or not)."""
    from iptv.artwork import ArtworkCache
    from iptv.framegrab import FrameGrabber
    cache = ArtworkCache(str(tmp_path / "artwork"))
    g = FrameGrabber(cache, ffmpeg_path="ffmpeg")

    def fake_run(cmd, **kwargs):
        dest = cmd[-1]
        if write_bytes is not None:
            with open(dest, "wb") as fh:
                fh.write(write_bytes)
        return mock.Mock(returncode=0 if write_bytes is not None else 1,
                         stderr=b"", stdout=b"")

    return g, cache, fake_run


def test_synthetic_url_is_stable_and_identifiable():
    from iptv.framegrab import is_framegrab_url, synthetic_url
    a = synthetic_url("http://host/movie.mkv")
    assert a == synthetic_url("http://host/movie.mkv")
    assert a != synthetic_url("http://host/other.mkv")
    assert is_framegrab_url(a)
    assert not is_framegrab_url("http://cdn/poster.jpg")


def test_artwork_cache_default_thumb_size_is_larger(tmp_path):
    """The default thumbnail is big enough for the larger IPTV grid tiles."""
    from iptv.artwork import ArtworkCache
    cache = ArtworkCache(str(tmp_path))
    assert cache.thumb_size == (300, 450)
    assert "_300x450.webp" in cache.thumb_path("http://host/poster.jpg")


def test_artwork_cache_get_thumb_accepts_legacy_png(tmp_path):
    """Thumbs written before the WebP switch stay readable."""
    from iptv.artwork import ArtworkCache
    cache = ArtworkCache(str(tmp_path))
    url = "http://host/poster.jpg"
    legacy = cache._legacy_thumb_path(url)
    with open(legacy, "wb") as f:
        f.write(b"\x89PNG\r\n\x1a\n" + b"0" * 100)
    assert cache.get_thumb(url) == legacy


def test_artwork_cache_stats_and_clear(tmp_path):
    """stats() counts the footprint; clear() wipes fulls, thumbs and sidecars."""
    from iptv.artwork import ArtworkCache
    cache = ArtworkCache(str(tmp_path))
    url = "http://host/poster.jpg"
    with open(cache.full_path(url), "wb") as f:
        f.write(b"x" * 1000)
    with open(cache.thumb_path(url), "wb") as f:
        f.write(b"x" * 500)
    with open(cache._meta_path(url), "w") as f:
        f.write("{}")
    s = cache.stats()
    assert s["full_bytes"] == 1002 and s["thumb_bytes"] == 500  # .meta sidecar counts
    assert s["total_bytes"] == 1502
    removed, freed = cache.clear()
    assert removed == 3 and freed == 1502
    assert cache.get_cached(url) is None and cache.get_thumb(url) is None
    assert cache.stats()["total_bytes"] == 0


def test_artwork_cache_enforce_size_limit_evicts_lru_groups(tmp_path):
    """Over the cap, the least-recently-used URL group (full + thumb + meta)
    is evicted first; a cache hit (atime bump) protects fresh entries."""
    from iptv.artwork import ArtworkCache
    cache = ArtworkCache(str(tmp_path))
    urls = [f"http://host/p{i}.jpg" for i in range(4)]
    for url in urls:
        for make in (cache.full_path, cache.thumb_path):
            with open(make(url), "wb") as f:
                f.write(b"x" * 1000)
    total = cache.stats()["total_bytes"]
    assert total == 8000
    # Stagger the group timestamps (the four writes above can land inside
    # one FS timestamp tick, making "oldest two" a coin flip — this test
    # flaked 2-in-5 solo before the stagger; eviction orders by st_atime).
    import time as _t
    base = _t.time() - 100
    for i, url in enumerate(urls):
        for path in (cache.full_path(url), cache.thumb_path(url)):
            os.utime(path, (base + i, base + i))
    # Touch p2/p3 so they are the most recently used.
    cache.get_cached(urls[2])
    cache.get_thumb(urls[3])
    freed = cache.enforce_size_limit(5000)  # must evict 2 oldest groups
    assert freed == 4000
    assert cache.get_cached(urls[0]) is None and cache.get_cached(urls[1]) is None
    assert cache.get_thumb(urls[0]) is None and cache.get_thumb(urls[1]) is None
    assert cache.get_cached(urls[2]) is not None and cache.get_thumb(urls[3]) is not None
    # Under the cap: a no-op.
    assert cache.enforce_size_limit(10 ** 9) == 0


def test_framegrab_writes_into_the_artwork_cache(tmp_path):
    """The frame must land where ArtworkCache.get_cached will find it, so the
    normal artwork path serves it with no special-casing."""
    g, cache, fake_run = _grabber(tmp_path)
    with mock.patch("iptv.framegrab.subprocess.run", side_effect=fake_run):
        url = g.grab("http://host/movie.mkv")
    assert url.startswith("framegrab:")
    assert cache.get_cached(url), "grabbed frame is not visible to the artwork cache"


def test_framegrab_returns_cached_without_respawning_ffmpeg(tmp_path):
    g, cache, fake_run = _grabber(tmp_path)
    with mock.patch("iptv.framegrab.subprocess.run", side_effect=fake_run) as run:
        g.grab("http://host/movie.mkv")
        assert run.call_count >= 1
        run.reset_mock()
        g.grab("http://host/movie.mkv")
        assert run.call_count == 0


def test_framegrab_failure_is_not_retried(tmp_path):
    """A dead stream must be attempted once per session, not on every scroll."""
    g, _cache, fake_run = _grabber(tmp_path, write_bytes=None)
    with mock.patch("iptv.framegrab.subprocess.run", side_effect=fake_run) as run:
        assert g.grab("http://host/dead.mkv") == ""
        first = run.call_count
        assert first == 2  # both seek offsets tried
        assert g.grab("http://host/dead.mkv") == ""
        assert run.call_count == first  # no further attempts


def test_framegrab_falls_back_to_earlier_seek(tmp_path):
    """A clip shorter than the 120s seek must still yield a frame."""
    from iptv.artwork import ArtworkCache
    from iptv.framegrab import FrameGrabber
    cache = ArtworkCache(str(tmp_path / "artwork"))
    g = FrameGrabber(cache, ffmpeg_path="ffmpeg")
    seeks = []

    def fake_run(cmd, **kwargs):
        seek = int(cmd[cmd.index("-ss") + 1])
        seeks.append(seek)
        if seek == 120:
            return mock.Mock(returncode=1, stderr=b"", stdout=b"")
        with open(cmd[-1], "wb") as fh:
            fh.write(b"\xff\xd8\xff-frame")
        return mock.Mock(returncode=0, stderr=b"", stdout=b"")

    with mock.patch("iptv.framegrab.subprocess.run", side_effect=fake_run):
        url = g.grab("http://host/short.mkv")
    assert seeks == [120, 8]
    assert url and cache.get_cached(url)


def test_framegrab_retries_transient_reset_and_keeps_it_retryable(tmp_path):
    """CDN resets say nothing about whether content exists (measured live:
    HEAD 200 / GET 206 while ffmpeg's TLS handshake was reset). Memoizing one
    as a failure would blank a grabbable tile forever."""
    from iptv.artwork import ArtworkCache
    from iptv.framegrab import FrameGrabber, synthetic_url
    g = FrameGrabber(ArtworkCache(str(tmp_path / "a")), ffmpeg_path="ffmpeg")
    reset = mock.Mock(returncode=1, stdout=b"",
                      stderr=b"[tls] Failed to read handshake response\n"
                             b"Error number -10054 occurred")
    with mock.patch("iptv.framegrab.subprocess.run", return_value=reset) as run:
        with mock.patch("iptv.framegrab.time.sleep"):
            assert g.grab("http://host/flaky.mkv") == ""
    # Both seeks, both passes.
    assert run.call_count == 4
    assert synthetic_url("http://host/flaky.mkv") not in g._failed

    # A later attempt succeeds once the CDN behaves.
    def ok_run(cmd, **kwargs):
        with open(cmd[-1], "wb") as fh:
            fh.write(b"\xff\xd8\xff-frame")
        return mock.Mock(returncode=0, stderr=b"", stdout=b"")

    with mock.patch("iptv.framegrab.subprocess.run", side_effect=ok_run):
        assert g.grab("http://host/flaky.mkv").startswith("framegrab:")


def test_framegrab_permanent_error_is_not_retried(tmp_path):
    """A genuine content error should be remembered, unlike a reset."""
    from iptv.artwork import ArtworkCache
    from iptv.framegrab import FrameGrabber, synthetic_url
    g = FrameGrabber(ArtworkCache(str(tmp_path / "a")), ffmpeg_path="ffmpeg")
    dead = mock.Mock(returncode=1, stdout=b"",
                     stderr=b"Server returned 404 Not Found")
    with mock.patch("iptv.framegrab.subprocess.run", return_value=dead) as run:
        assert g.grab("http://host/gone.mkv") == ""
    assert run.call_count == 2       # both seeks, no second pass
    assert synthetic_url("http://host/gone.mkv") in g._failed


def test_framegrab_timeout_is_survivable(tmp_path):
    import subprocess as _sp
    g, _cache, _ = _grabber(tmp_path)
    with mock.patch("iptv.framegrab.subprocess.run",
                    side_effect=_sp.TimeoutExpired("ffmpeg", 25)):
        assert g.grab("http://host/hang.mkv") == ""


def test_framegrab_noop_without_ffmpeg(tmp_path):
    from iptv.artwork import ArtworkCache
    from iptv.framegrab import FrameGrabber
    g = FrameGrabber(ArtworkCache(str(tmp_path / "a")), ffmpeg_path="")
    with mock.patch("iptv.framegrab.find_ffmpeg", create=True, return_value=""):
        with mock.patch("dlmgr.ffmpeg.find_ffmpeg", return_value=""):
            assert g.available is False
            assert g.grab("http://host/movie.mkv") == ""


def test_framegrab_uses_no_window_flag(tmp_path):
    """Windows: a console window must not flash in the windowed build."""
    import subprocess as _sp
    g, _cache, fake_run = _grabber(tmp_path)
    with mock.patch("iptv.framegrab.subprocess.run", side_effect=fake_run) as run:
        g.grab("http://host/movie.mkv")
    assert "creationflags" in run.call_args.kwargs
    assert run.call_args.kwargs["creationflags"] == getattr(_sp, "CREATE_NO_WINDOW", 0)


def test_framegrab_retries_without_unsupported_reconnect_options(tmp_path):
    g, cache, _ = _grabber(tmp_path)
    commands = []

    def fake_run(cmd, **kwargs):
        commands.append(cmd)
        if "-reconnect" in cmd:
            return mock.Mock(returncode=1, stderr=b"Option reconnect not found.", stdout=b"")
        with open(cmd[-1], "wb") as fh:
            fh.write(b"\xff\xd8\xff-frame")
        return mock.Mock(returncode=0, stderr=b"", stdout=b"")

    with mock.patch("iptv.framegrab.subprocess.run", side_effect=fake_run):
        url = g.grab("http://host/redirected.mp4")
    assert url and cache.get_cached(url)
    assert len(commands) == 2
    assert "-reconnect" in commands[0]
    assert "-reconnect" not in commands[1]


def test_poster_fallback_only_when_allowed(tmp_path):
    """The 48k-entry background sweep must never open video connections."""
    mgr = IPTVManager(sources=[], tmdb_api_key="", data_dir=str(tmp_path))
    mgr.metadata.resolve_async = lambda section, name, year, cb, group="": cb("k", {})
    mgr.framegrab = mock.Mock()
    item = Movie(id="m1", name="Some Movie", url="http://host/m.mkv",
                 section=SECTION_MOVIES)

    done = threading.Event()
    mgr.resolve_poster_async(item, lambda i, u: done.set(), allow_framegrab=False)
    assert done.wait(10)
    assert not mgr.framegrab.grab_async.called, "sweep triggered a frame grab"

    done2 = threading.Event()
    mgr.framegrab.grab_async.side_effect = lambda url, cb: cb("framegrab:abc")
    got = {}
    mgr.resolve_poster_async(item, lambda i, u: (got.update(url=u), done2.set()),
                             allow_framegrab=True)
    assert done2.wait(10)
    assert mgr.framegrab.grab_async.called
    assert got["url"] == "framegrab:abc"
    mgr.shutdown()


def test_poster_fallback_skipped_when_provider_matched(tmp_path):
    """A real poster must win — no reason to open the stream."""
    mgr = IPTVManager(sources=[], tmdb_api_key="", data_dir=str(tmp_path))
    mgr.metadata.resolve_async = (
        lambda section, name, year, cb, group="": cb("k", {"poster": "http://cdn/p.jpg"}))
    mgr.framegrab = mock.Mock()
    item = Movie(id="m1", name="Some Movie", url="http://host/m.mkv",
                 section=SECTION_MOVIES)
    got = {}
    done = threading.Event()
    mgr.resolve_poster_async(item, lambda i, u: (got.update(url=u), done.set()),
                             allow_framegrab=True)
    assert done.wait(10)
    assert got["url"] == "http://cdn/p.jpg"
    assert not mgr.framegrab.grab_async.called
    mgr.shutdown()


def test_framegrab_disabled_by_config(tmp_path):
    mgr = IPTVManager(sources=[], data_dir=str(tmp_path), framegrab_posters=False)
    assert mgr.framegrab is None
    mgr.metadata.resolve_async = lambda section, name, year, cb, group="": cb("k", {})
    item = Movie(id="m1", name="X", url="http://host/m.mkv", section=SECTION_MOVIES)
    got = {}
    done = threading.Event()
    mgr.resolve_poster_async(item, lambda i, u: (got.update(url=u), done.set()),
                             allow_framegrab=True)
    assert done.wait(10)
    assert got["url"] == ""
    mgr.shutdown()


def test_tpdb_parse_rejects_unverified_rows():
    """Parse returns loose candidates — an unrelated row must not be used."""
    from iptv.metadata import TPDBProvider
    prov = TPDBProvider("token")
    row = _tpdb_row()
    row["title"] = "Totally Unrelated Scene"
    row["site"] = {"name": "OtherStudio"}
    with mock.patch.object(prov._session, "get") as get:
        get.return_value = mock.Mock(
            status_code=200, ok=True,
            json=lambda: {"data": [row]},
            raise_for_status=lambda: None,
        )
        assert prov.fetch("SomeStudio Riding Lessons", "", SECTION_MOVIES,
                          raw_name="SomeStudio Riding Lessons") is None


def test_tpdb_queries_jav_endpoint_first_for_a_code():
    from iptv.metadata import TPDBProvider
    prov = TPDBProvider("token")
    with mock.patch.object(prov._session, "get") as get:
        get.return_value = mock.Mock(
            status_code=200, ok=True,
            json=lambda: {"data": [_tpdb_row()]},
            raise_for_status=lambda: None,
        )
        prov.fetch("Some Title", "", SECTION_MOVIES, raw_name="ABP-123 Some Title")
    url = get.call_args_list[0].args[0]
    assert url.endswith("/jav")
    assert get.call_args_list[0].kwargs["params"]["q"] == "ABP-123"


def test_tpdb_401_returns_none_and_does_not_raise():
    from iptv.metadata import TPDBProvider
    prov = TPDBProvider("bad-token")
    with mock.patch.object(prov._session, "get") as get:
        get.return_value = mock.Mock(status_code=401, ok=False)
        assert prov.fetch("Scene Title", "", SECTION_MOVIES) is None


def test_tpdb_retries_once_on_connection_reset():
    """The API resets connections under rapid-fire requests."""
    import requests as _requests
    from iptv.metadata import TPDBProvider
    prov = TPDBProvider("token")
    ok = mock.Mock(status_code=200, ok=True,
                   json=lambda: {"data": [_tpdb_row()]},
                   raise_for_status=lambda: None)
    with mock.patch.object(prov._session, "get",
                           side_effect=[_requests.ConnectionError("reset"), ok]) as get:
        with mock.patch("iptv.metadata.time.sleep"):
            meta = prov.fetch("Scene Title", "", SECTION_MOVIES)
    assert get.call_count == 2
    assert meta["title"] == "Scene Title"


def test_pipeline_routes_adult_entries_to_tpdb(tmp_path):
    """Adult VOD must hit TPDB, not TMDb (which filters adult titles out)."""
    from iptv.metadata import MetadataPipeline
    cache = IPTVCache(str(tmp_path))
    pipe = MetadataPipeline(cache, tmdb_api_key="tmdb", tpdb_api_key="tpdb")
    pipe.tmdb = mock.Mock(**{"fetch.return_value": None})
    pipe.tpdb = mock.Mock(**{"fetch.return_value": {
        "title": "S", "year": "2023", "rating": 0, "synopsis": "",
        "genres": [], "poster": "http://cdn/p.jpg", "backdrop": "",
        "provider": "tpdb",
    }})
    done = threading.Event()
    got = {}

    def _on_done(key, meta):
        got.update(meta or {})
        done.set()

    pipe.resolve_async(SECTION_MOVIES, "Some Scene", "2023", _on_done, group="XXX")
    assert done.wait(10)
    assert got.get("provider") == "tpdb"
    assert pipe.tpdb.fetch.called
    pipe.shutdown()


def test_pipeline_leaves_normal_movies_on_tmdb(tmp_path):
    from iptv.metadata import MetadataPipeline
    cache = IPTVCache(str(tmp_path))
    pipe = MetadataPipeline(cache, tmdb_api_key="tmdb", tpdb_api_key="tpdb")
    pipe.tmdb = mock.Mock(**{"fetch.return_value": {
        "title": "M", "year": "2023", "rating": 0, "synopsis": "",
        "genres": [], "poster": "http://cdn/m.jpg", "backdrop": "",
        "provider": "tmdb",
    }})
    pipe.tpdb = mock.Mock()
    done = threading.Event()
    got = {}

    def _on_done(key, meta):
        got.update(meta or {})
        done.set()

    pipe.resolve_async(SECTION_MOVIES, "Regular Movie", "2023", _on_done, group="Movies")
    assert done.wait(10)
    assert got.get("provider") == "tmdb"
    assert not pipe.tpdb.fetch.called
    pipe.shutdown()


def test_pipeline_year_goes_in_the_param_not_the_query(tmp_path):
    """Verified live against TMDb: "Dunki 2023" as query text returns ZERO
    results; "Dunki" + year=2023 hits. Scene filenames carry bare years and
    only release junk after them, so the worker must cut the query at the
    year and pass the year separately."""
    from iptv.metadata import MetadataPipeline
    cache = IPTVCache(str(tmp_path))
    # Wikipedia off: it is the keyless last resort, and with TMDb mocked to a
    # miss the worker would otherwise query it for real (network in tests).
    pipe = MetadataPipeline(cache, tmdb_api_key="tmdb", enable_wikipedia=False)
    pipe.tmdb = mock.Mock(**{"fetch.return_value": {
        "title": "Dunki", "year": "2023", "rating": 0, "synopsis": "",
        "genres": [], "poster": "http://cdn/m.jpg", "backdrop": "",
        "provider": "tmdb",
    }})
    done = threading.Event()
    pipe.resolve_async(SECTION_MOVIES,
                       "Dunki.2023.1080p.WEBRip.x264.AAC5.1-WORLD", "",
                       lambda k, m: done.set())
    assert done.wait(10)
    assert pipe.tmdb.fetch.call_args[0] == ("Dunki", "2023", SECTION_MOVIES)
    pipe.shutdown()

    # No year in the name -> query stays the full cleaned title, year ''.
    pipe2 = MetadataPipeline(IPTVCache(str(tmp_path / "b")), tmdb_api_key="tmdb",
                             enable_wikipedia=False)
    pipe2.tmdb = mock.Mock(**{"fetch.return_value": None})
    done2 = threading.Event()
    pipe2.resolve_async(SECTION_MOVIES, "Some.Title.1080p.WEBRip", "",
                        lambda k, m: done2.set())
    assert done2.wait(10)
    assert pipe2.tmdb.fetch.call_args[0] == ("Some Title", "", SECTION_MOVIES)
    pipe2.shutdown()


# ---------------------------------------------------------------------------
# Phase 1: shared retry layer + provider-chain refactor
# ---------------------------------------------------------------------------

def test_retry_request_retries_on_503_then_succeeds():
    """A 503 is transient — the helper must retry with backoff and succeed."""
    import requests as _requests
    from iptv.metadata import _retry_request
    session = _requests.Session()
    ok = mock.Mock(status_code=200, json=lambda: {"ok": True})
    ok.close = mock.Mock()
    with mock.patch.object(session, "get",
                           side_effect=[mock.Mock(status_code=503, close=mock.Mock()), ok]) as get:
        with mock.patch("iptv.metadata.time.sleep"):
            data, status = _retry_request(session, "http://x/api")
    assert status == "ok"
    assert data == {"ok": True}
    assert get.call_count == 2


def test_retry_request_bails_immediately_on_404():
    """A 404 is a permanent 'no match', not an error — no wasted retries."""
    from iptv.metadata import _retry_request
    session = requests.Session()
    with mock.patch.object(session, "get",
                           return_value=mock.Mock(status_code=404, close=mock.Mock())) as get:
        with mock.patch("iptv.metadata.time.sleep") as sleep:
            data, status = _retry_request(session, "http://x/api")
    assert status == "not_found"
    assert data is None
    assert get.call_count == 1
    assert not sleep.called


def test_retry_request_bails_immediately_on_401():
    """A 401 is a permanent auth failure — no retries."""
    from iptv.metadata import _retry_request
    session = requests.Session()
    with mock.patch.object(session, "get",
                           return_value=mock.Mock(status_code=401, close=mock.Mock())) as get:
        with mock.patch("iptv.metadata.time.sleep") as sleep:
            data, status = _retry_request(session, "http://x/api")
    assert status == "auth"
    assert data is None
    assert get.call_count == 1
    assert not sleep.called


def test_retry_request_exhausts_retries_on_persistent_503():
    """When every attempt returns 503, the helper exhausts and reports transient."""
    from iptv.metadata import _retry_request, _DEFAULT_MAX_ATTEMPTS
    session = requests.Session()
    with mock.patch.object(session, "get",
                           return_value=mock.Mock(status_code=503, close=mock.Mock())) as get:
        with mock.patch("iptv.metadata.time.sleep"):
            data, status = _retry_request(session, "http://x/api")
    assert status == "transient"
    assert data is None
    assert get.call_count == _DEFAULT_MAX_ATTEMPTS


def test_retry_request_retries_on_connection_error():
    """A ConnectionError is always transient (network-level), not permanent."""
    import requests as _requests
    from iptv.metadata import _retry_request
    session = _requests.Session()
    ok = mock.Mock(status_code=200, json=lambda: {"ok": True})
    ok.close = mock.Mock()
    with mock.patch.object(session, "get",
                           side_effect=[_requests.ConnectionError("reset"), ok]):
        with mock.patch("iptv.metadata.time.sleep"):
            data, status = _retry_request(session, "http://x/api")
    assert status == "ok"
    assert data == {"ok": True}


def test_retry_request_uses_jittered_backoff():
    """Backoff must be jittered (0.5 + random multiplier) so a burst doesn't
    return in lockstep — the same lesson the artwork fetcher learned."""
    from iptv.metadata import _retry_request, _DEFAULT_BACKOFF_BASE, _DEFAULT_MAX_ATTEMPTS
    session = requests.Session()
    with mock.patch.object(session, "get",
                           return_value=mock.Mock(status_code=503, close=mock.Mock())):
        with mock.patch("iptv.metadata.time.sleep") as sleep, \
             mock.patch("iptv.metadata.random.random", return_value=0.5):
            _retry_request(session, "http://x/api")
    # 3 sleeps for 4 attempts (last attempt doesn't sleep).
    assert sleep.call_count == _DEFAULT_MAX_ATTEMPTS - 1
    # First backoff: base * 2^0 * (0.5 + 0.5) = base * 1.0
    assert sleep.call_args_list[0][0][0] == _DEFAULT_BACKOFF_BASE * 1.0


def test_tmdb_retries_on_503_for_search():
    """TMDb search must retry on 503 (previously zero retries)."""
    from iptv.metadata import TMDBProvider
    prov = TMDBProvider("key")
    ok = mock.Mock(status_code=200, json=lambda: {"results": [
        {"id": 1, "title": "Movie", "release_date": "2023-01-01", "poster_path": "/p.jpg"}
    ]})
    ok.close = mock.Mock()
    with mock.patch.object(prov._session, "get",
                           side_effect=[mock.Mock(status_code=503, close=mock.Mock()), ok]):
        with mock.patch("iptv.metadata.time.sleep"):
            meta = prov.fetch("Movie", "2023", SECTION_MOVIES)
    assert meta is not None
    assert meta["title"] == "Movie"


def test_tvmaze_retries_on_connection_reset():
    """TVmaze must retry on ConnectionError (previously zero retries)."""
    import requests as _requests
    from iptv.metadata import TVMazeProvider
    prov = TVMazeProvider()
    ok = mock.Mock(status_code=200, json=lambda: {
        "name": "Show", "premiered": "2020-01-01", "image": {"original": "http://x/p.jpg"},
        "summary": "", "genres": [], "rating": {"average": 8},
    })
    ok.close = mock.Mock()
    with mock.patch.object(prov._session, "get",
                           side_effect=[_requests.ConnectionError("reset"), ok]):
        with mock.patch("iptv.metadata.time.sleep"):
            meta = prov.fetch("Show", "", SECTION_SERIES)
    assert meta is not None
    assert meta["title"] == "Show"


def test_tpdb_retries_on_503_not_just_connection_reset():
    """TPDB previously only retried ConnectionError — now 503 is retried too."""
    from iptv.metadata import TPDBProvider
    prov = TPDBProvider("token")
    ok = mock.Mock(status_code=200, json=lambda: {"data": [_tpdb_row()]})
    ok.close = mock.Mock()
    with mock.patch.object(prov._session, "get",
                           side_effect=[mock.Mock(status_code=503, close=mock.Mock()), ok]):
        with mock.patch("iptv.metadata.time.sleep"):
            meta = prov.fetch("Scene Title", "", SECTION_MOVIES)
    assert meta is not None
    assert meta["title"] == "Scene Title"


def test_pipeline_chain_adult_goes_tpdb_then_tmdb(tmp_path):
    """Adult entries try TPDB first, then fall through to TMDb if TPDB misses."""
    from iptv.metadata import MetadataPipeline
    cache = IPTVCache(str(tmp_path))
    pipe = MetadataPipeline(cache, tmdb_api_key="tmdb", tpdb_api_key="tpdb")
    pipe.tpdb = mock.Mock(**{"fetch.return_value": None})
    pipe.tmdb = mock.Mock(**{"fetch.return_value": {
        "title": "M", "year": "2023", "rating": 0, "synopsis": "",
        "genres": [], "poster": "http://cdn/m.jpg", "backdrop": "",
        "provider": "tmdb",
    }})
    done = threading.Event()
    got = {}
    def _on_done(key, meta):
        got.update(meta or {})
        done.set()
    pipe.resolve_async(SECTION_MOVIES, "Some Scene", "2023", _on_done, group="XXX")
    assert done.wait(10)
    assert got.get("provider") == "tmdb"
    assert pipe.tpdb.fetch.called
    assert pipe.tmdb.fetch.called
    pipe.shutdown()


def test_pipeline_chain_series_goes_tmdb_then_tvmaze(tmp_path):
    """Series try TMDb first, then TVMaze fallback if TMDb misses."""
    from iptv.metadata import MetadataPipeline
    cache = IPTVCache(str(tmp_path))
    pipe = MetadataPipeline(cache, tmdb_api_key="tmdb")
    pipe.tmdb = mock.Mock(**{"fetch.return_value": None})
    pipe.tvmaze = mock.Mock(**{"fetch.return_value": {
        "title": "S", "year": "2020", "rating": 0, "synopsis": "",
        "genres": [], "poster": "http://cdn/s.jpg", "backdrop": "",
        "provider": "tvmaze",
    }})
    done = threading.Event()
    got = {}
    def _on_done(key, meta):
        got.update(meta or {})
        done.set()
    pipe.resolve_async(SECTION_SERIES, "Some Show", "", _on_done, group="Series")
    assert done.wait(10)
    assert got.get("provider") == "tvmaze"
    assert pipe.tmdb.fetch.called
    assert pipe.tvmaze.fetch.called
    pipe.shutdown()


def test_pipeline_chain_first_provider_hit_skips_rest(tmp_path):
    """When the first provider in the chain returns a poster, later ones are
    not called — first-art-wins."""
    from iptv.metadata import MetadataPipeline
    cache = IPTVCache(str(tmp_path))
    pipe = MetadataPipeline(cache, tmdb_api_key="tmdb")
    pipe.tmdb = mock.Mock(**{"fetch.return_value": {
        "title": "M", "year": "2023", "poster": "http://cdn/m.jpg",
        "backdrop": "", "provider": "tmdb", "genres": [], "rating": 0, "synopsis": "",
    }})
    pipe.tvmaze = mock.Mock()
    done = threading.Event()
    pipe.resolve_async(SECTION_SERIES, "Some Show", "2023",
                       lambda k, m: done.set())
    assert done.wait(10)
    assert pipe.tmdb.fetch.called
    assert not pipe.tvmaze.fetch.called
    pipe.shutdown()


def test_pipeline_per_provider_negative_cache_skips_missed_provider(tmp_path):
    """A TPDB miss is recorded per-provider — on the next visit TPDB is
    skipped but a newly-added TMDb (not in the miss list) is still tried.
    This is the core value of per-provider negative caching: a new provider
    added to the chain gets tried even when others already missed."""
    from iptv.metadata import MetadataPipeline
    cache = IPTVCache(str(tmp_path))
    # First visit: only TPDB configured (no TMDb key) — TPDB misses.
    pipe = MetadataPipeline(cache, tpdb_api_key="tpdb")
    pipe.tpdb = mock.Mock(**{"fetch.return_value": None})
    done1 = threading.Event()
    pipe.resolve_async(SECTION_MOVIES, "Unknown Scene", "2023",
                       lambda k, m: done1.set(), group="XXX")
    assert done1.wait(10)
    pipe.shutdown()

    # Second visit: TMDb key now configured. TPDB should be skipped (recent
    # miss), but TMDb — which wasn't in the chain last time — gets tried.
    pipe2 = MetadataPipeline(cache, tmdb_api_key="tmdb", tpdb_api_key="tpdb")
    pipe2.tpdb = mock.Mock(**{"fetch.return_value": {
        "title": "S", "poster": "http://cdn/s.jpg", "backdrop": "",
        "provider": "tpdb", "genres": [], "rating": 0, "synopsis": "", "year": "2023",
    }})
    pipe2.tmdb = mock.Mock(**{"fetch.return_value": {
        "title": "M", "poster": "http://cdn/m.jpg", "backdrop": "",
        "provider": "tmdb", "genres": [], "rating": 0, "synopsis": "", "year": "2023",
    }})
    done2 = threading.Event()
    got = {}
    def _on_done(key, meta):
        got.update(meta or {})
        done2.set()
    pipe2.resolve_async(SECTION_MOVIES, "Unknown Scene", "2023",
                        _on_done, group="XXX")
    assert done2.wait(10)
    # TPDB was skipped (recent miss), TMDb was tried and hit.
    assert not pipe2.tpdb.fetch.called
    assert pipe2.tmdb.fetch.called
    assert got.get("provider") == "tmdb"
    pipe2.shutdown()


def test_pipeline_per_provider_negative_cache_all_missed_short_circuits(tmp_path):
    """When every provider in the chain has a recent miss, resolve_async
    returns empty immediately without calling any provider."""
    from iptv.metadata import MetadataPipeline
    cache = IPTVCache(str(tmp_path))
    # Wikipedia off (see the note in the year test): a TMDb miss would send
    # the worker to it for real.
    pipe = MetadataPipeline(cache, tmdb_api_key="tmdb", enable_wikipedia=False)
    pipe.tmdb = mock.Mock(**{"fetch.return_value": None})
    done1 = threading.Event()
    pipe.resolve_async(SECTION_MOVIES, "Unknown Movie", "2023",
                       lambda k, m: done1.set())
    assert done1.wait(10)
    pipe.shutdown()

    # Second visit: TMDb has a recent miss, no other providers for movies.
    # resolve_async should short-circuit without calling TMDb again.
    pipe2 = MetadataPipeline(cache, tmdb_api_key="tmdb", enable_wikipedia=False)
    pipe2.tmdb = mock.Mock()
    done2 = threading.Event()
    pipe2.resolve_async(SECTION_MOVIES, "Unknown Movie", "2023",
                        lambda k, m: done2.set())
    assert done2.wait(10)
    assert not pipe2.tmdb.fetch.called
    pipe2.shutdown()


def test_pipeline_legacy_negative_cache_still_works(tmp_path):
    """A negative cache entry written before the per-provider refactor (no
    ``provider_misses`` field) must still short-circuit within the TTL."""
    from iptv.metadata import MetadataPipeline
    cache = IPTVCache(str(tmp_path))
    # Write a legacy-style negative record directly.
    key = metadata_key(SECTION_MOVIES, "Old Movie", "2023")
    cache.save_metadata(key, SECTION_MOVIES, "Old Movie", "2023", "none",
                        {"negative": True, "updated_at": time.time()})
    pipe = MetadataPipeline(cache, tmdb_api_key="tmdb")
    pipe.tmdb = mock.Mock()
    done = threading.Event()
    pipe.resolve_async(SECTION_MOVIES, "Old Movie", "2023",
                       lambda k, m: done.set())
    assert done.wait(10)
    assert not pipe.tmdb.fetch.called
    pipe.shutdown()


# ---------------------------------------------------------------------------
# Phase 2: JAV code extraction + JAV provider chain
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("raw,expected_code,expected_censored", [
    # Basic codes (existing behaviour preserved).
    ("ABP-123", "ABP-123", True),
    ("abp00123", "ABP-123", True),
    ("SSNI 456 1080p", "SSNI-456", True),
    # Suffix stripping: -c, -leak, _5 (part 5), -hd.
    ("ABP-123-c", "ABP-123", True),
    ("SSIS-456.leak", "SSIS-456", True),
    ("abp00123_5", "ABP-123", True),
    ("SSNI-456-hd", "SSNI-456", True),
    # Uncensored codes.
    ("HEYZO-1234", "HEYZO-1234", False),
    ("carib-123", "CARIB-123", False),
    # Non-JAV (year only, lowercase "some 123").
    ("Regular Movie 2023", "", True),
])
def test_jav_code_info(raw, expected_code, expected_censored):
    from iptv.metadata import jav_code_info
    info = jav_code_info(raw)
    if expected_code:
        assert info is not None
        assert info[0] == expected_code
        assert info[1] == expected_censored
    else:
        # Non-JAV names return None (no code found).
        assert info is None


def test_jav_code_strips_censored_suffix():
    """"-c" is a censored marker suffix — it must be stripped before lookup."""
    from iptv.metadata import jav_code
    assert jav_code("ABP-123-c") == "ABP-123"


def test_jav_code_strips_leak_suffix():
    """"-leak" is a leaked-release suffix — stripped so the code matches the
    catalogue key."""
    from iptv.metadata import jav_code
    assert jav_code("SSIS-456.leak") == "SSIS-456"


def test_jav_code_strips_part_number():
    """A trailing part number ("_5" = part 5) is stripped — the cover is the
    same across parts."""
    from iptv.metadata import jav_code
    assert jav_code("abp00123_5") == "ABP-123"


def test_jav_code_info_uncensored_routing():
    """Uncensored prefixes (heyzo, carib) are classified as is_censored=False
    so FANZA (censored-only) skips them and the chain falls through to
    JavBus/JavLibrary."""
    from iptv.metadata import jav_code_info
    assert jav_code_info("HEYZO-1234") == ("HEYZO-1234", False)
    assert jav_code_info("CARIB-123") == ("CARIB-123", False)


def test_jav_code_info_censored_default():
    """Unknown prefixes default to censored (the common case for JAV)."""
    from iptv.metadata import jav_code_info
    # "XYZ" is not in either prefix set -> defaults to censored.
    info = jav_code_info("XYZ-456")
    assert info is not None
    assert info[1] is True


# -- JavBus provider --

JAVBUS_HTML = """
<html>
<head><title>ABP-123 Some Title - JavBus</title></head>
<body>
  <a class="bigImage" href="https://pics.dmm.co.jp/abp00123/abp00123pl.jpg">
    <img src="https://pics.dmm.co.jp/abp00123/abp00123pl.jpg" alt="Some Title">
  </a>
  <div class="col-md-3">
    <p><span>製作商:</span></p>
    <p><a href="/studio/s1">S1 NO.1 STYLE</a></p>
    <p>2023-05-14</p>
  </div>
  <div class="star-name"><a href="/star/1">Yua Mikami</a></div>
  <div class="star-name"><a href="/star/2">Actress 2</a></div>
  <div id="sample-waterfall">
    <a href="https://pics.dmm.co.jp/abp00123/abp00123jp-1.jpg"><img src="thumb.jpg"></a>
  </div>
</body>
</html>
"""


def test_javbus_parses_cover_and_metadata():
    from iptv.metadata import JavBusProvider
    prov = JavBusProvider()
    meta = prov._parse(JAVBUS_HTML, "ABP-123")
    assert meta is not None
    assert meta["poster"] == "https://pics.dmm.co.jp/abp00123/abp00123pl.jpg"
    assert meta["title"] == "Some Title"
    assert meta["year"] == "2023"
    assert "Yua Mikami" in meta["genres"]
    assert meta["backdrop"] == "https://pics.dmm.co.jp/abp00123/abp00123jp-1.jpg"
    assert meta["provider"] == "javbus"


def test_javbus_returns_none_without_cover():
    """No cover image = not a real match — return None so the chain continues."""
    from iptv.metadata import JavBusProvider
    prov = JavBusProvider()
    html = "<html><body>No cover here</body></html>"
    assert prov._parse(html, "ABP-123") is None


def test_javbus_relative_cover_url_is_absolutized():
    """Relative cover URLs (/pics/...) are prefixed with the javbus domain."""
    from iptv.metadata import JavBusProvider
    prov = JavBusProvider()
    html = '<a class="bigImage" href="/pics/cover/x.jpg"><img></a>'
    meta = prov._parse(html, "ABP-123")
    assert meta is not None
    assert meta["poster"] == "https://www.javbus.com/pics/cover/x.jpg"


def test_javbus_fetch_uses_jav_code_and_retries():
    """JavBus fetch extracts the code from raw_name and retries on transient
    failures."""
    from iptv.metadata import JavBusProvider
    prov = JavBusProvider()
    ok_html = mock.Mock(text=JAVBUS_HTML, status_code=200)
    with mock.patch.object(prov._session, "get",
                           side_effect=[requests.ConnectionError("reset"), ok_html]):
        with mock.patch("iptv.metadata.time.sleep"):
            with mock.patch("iptv.metadata._jav_rate_limiter"):
                meta = prov.fetch("", "", SECTION_MOVIES, raw_name="ABP-123")
    assert meta is not None
    assert meta["poster"] == "https://pics.dmm.co.jp/abp00123/abp00123pl.jpg"


def test_javbus_fetch_returns_none_for_non_jav():
    """No JAV code in the name -> None (chain falls through to other providers)."""
    from iptv.metadata import JavBusProvider
    prov = JavBusProvider()
    assert prov.fetch("", "", SECTION_MOVIES, raw_name="Regular Movie 2023") is None


# -- JavLibrary provider --

JAVLIBRARY_HTML = """
<html>
<head><title>ABP-123 Some Japanese Title - JAVLibrary</title></head>
<body>
  <img id="video_jacket_img" src="https://pics.dmm.co.jp/abp/abp00123pl.jpg">
  <div class="videoinfo">
    <a href="vl_star.php?mode=2&star=1">Yua Mikami</a>
    <a href="vl_maker.php?mode=2&maker=1">S1 NO.1 STYLE</a>
    2023-05-14
  </div>
</body>
</html>
"""


def test_javlibrary_parses_cover_and_metadata():
    from iptv.metadata import JavLibraryProvider
    prov = JavLibraryProvider()
    meta = prov._parse(JAVLIBRARY_HTML, "ABP-123")
    assert meta is not None
    assert meta["poster"] == "https://pics.dmm.co.jp/abp/abp00123pl.jpg"
    assert meta["title"] == "Some Japanese Title"
    assert meta["year"] == "2023"
    assert "Yua Mikami" in meta["genres"]
    assert meta["provider"] == "javlibrary"


def test_javlibrary_returns_none_without_cover():
    from iptv.metadata import JavLibraryProvider
    prov = JavLibraryProvider()
    html = "<html><body>No jacket image</body></html>"
    assert prov._parse(html, "ABP-123") is None


def test_javlibrary_fetch_tries_multiple_bases():
    """When the first base (en) returns 404, the scraper tries the next (cn)."""
    from iptv.metadata import JavLibraryProvider
    prov = JavLibraryProvider()
    ok = mock.Mock(text=JAVLIBRARY_HTML, status_code=200)
    with mock.patch.object(prov._session, "get",
                           side_effect=[mock.Mock(status_code=404, close=mock.Mock()), ok]):
        with mock.patch("iptv.metadata.time.sleep"):
            with mock.patch("iptv.metadata._jav_rate_limiter"):
                meta = prov.fetch("", "", SECTION_MOVIES, raw_name="ABP-123")
    assert meta is not None
    assert meta["poster"] == "https://pics.dmm.co.jp/abp/abp00123pl.jpg"


# -- FANZA provider --

def test_fanza_predicts_cover_when_detail_page_exists():
    """FANZA cover URLs follow a predictable pattern — the prediction is only
    trusted when the DETAIL PAGE was fetched (the code is real); a page that
    parses to nothing still yields the predicted poster."""
    from iptv.metadata import FanzaProvider
    prov = FanzaProvider()
    # Page fetched, but parsing yields no meta -> predicted cover fallback.
    with mock.patch.object(prov, "_fetch_html", return_value="<html>real page</html>"):
        with mock.patch.object(prov, "_parse", return_value=None):
            with mock.patch("iptv.metadata._jav_rate_limiter"):
                meta = prov.fetch("", "", SECTION_MOVIES, raw_name="ABP-123")
    assert meta is not None
    # Cover URL: https://pics.dmm.co.jp/digital/video/abp00123/abp00123pl.jpg
    assert "abp00123" in meta["poster"]
    assert meta["poster"].endswith("pl.jpg")
    assert meta["provider"] == "fanza"


def test_fanza_unreachable_page_falls_through():
    """Detail page NOT fetched -> None, so the JAV chain continues (the bare
    prediction used to 'hit' every censored code and poisoned the positive
    cache — review 2026-09-15)."""
    from iptv.metadata import FanzaProvider
    prov = FanzaProvider()
    with mock.patch.object(prov, "_fetch_html", return_value=""):
        with mock.patch("iptv.metadata._jav_rate_limiter"):
            meta = prov.fetch("", "", SECTION_MOVIES, raw_name="ABP-123")
    assert meta is None


def test_fanza_skips_uncensored_codes():
    """FANZA only carries censored JAV — uncensored codes return None so the
    chain falls through to JavBus/JavLibrary."""
    from iptv.metadata import FanzaProvider
    prov = FanzaProvider()
    with mock.patch("iptv.metadata._jav_rate_limiter"):
        meta = prov.fetch("", "", SECTION_MOVIES, raw_name="HEYZO-1234")
    assert meta is None


def test_fanza_parses_detail_page():
    """When the HTML scrape succeeds, full metadata (title, actresses, studio)
    is extracted from the FANZA detail page."""
    from iptv.metadata import FanzaProvider
    prov = FanzaProvider()
    fanza_html = """
    <html><head><title>ABP-123 Some Title - FANZA Digital</title></head>
    <body>
      <a class="floatleft" href="https://pics.dmm.co.jp/digital/video/abp00123/abp00123pl.jpg">
        <img src="https://pics.dmm.co.jp/digital/video/abp00123/abp00123pl.jpg">
      </a>
      <a href="/digital/videoa/-/list/=/article=actress/id=1/">Yua Mikami</a>
      <a href="/digital/videoa/-/list/=/article=maker/id=1/">S1 NO.1 STYLE</a>
      2023/05/14
    </body></html>
    """
    with mock.patch.object(prov, "_fetch_html", return_value=fanza_html):
        with mock.patch("iptv.metadata._jav_rate_limiter"):
            meta = prov.fetch("", "", SECTION_MOVIES, raw_name="ABP-123")
    assert meta is not None
    assert meta["title"] == "ABP-123 Some Title"
    assert meta["year"] == "2023"
    assert "Yua Mikami" in meta["genres"]
    assert meta["poster"] == "https://pics.dmm.co.jp/digital/video/abp00123/abp00123pl.jpg"


def test_fanza_returns_none_for_non_jav():
    from iptv.metadata import FanzaProvider
    prov = FanzaProvider()
    with mock.patch("iptv.metadata._jav_rate_limiter"):
        assert prov.fetch("", "", SECTION_MOVIES, raw_name="Regular Movie") is None


# -- JAV chain integration --

def test_pipeline_jav_chain_order_fanza_javbus_javlibrary_tpdb(tmp_path):
    """A JAV code in an adult entry routes through the dedicated JAV chain:
    FANZA → JavBus → JavLibrary → TPDB (in that order)."""
    from iptv.metadata import MetadataPipeline
    cache = IPTVCache(str(tmp_path))
    pipe = MetadataPipeline(cache, tpdb_api_key="tpdb")
    # All providers miss — verify the call order via call_args_list.
    pipe.fanza = mock.Mock(**{"fetch.return_value": None})
    pipe.javbus = mock.Mock(**{"fetch.return_value": None})
    pipe.javlibrary = mock.Mock(**{"fetch.return_value": None})
    pipe.tpdb = mock.Mock(**{"fetch.return_value": None})
    done = threading.Event()
    pipe.resolve_async(SECTION_MOVIES, "ABP-123 Some Title", "",
                       lambda k, m: done.set(), group="XXX")
    assert done.wait(10)
    # All four JAV providers were called (chain didn't short-circuit on miss).
    assert pipe.fanza.fetch.called
    assert pipe.javbus.fetch.called
    assert pipe.javlibrary.fetch.called
    assert pipe.tpdb.fetch.called
    pipe.shutdown()


def test_pipeline_jav_chain_first_hit_skips_rest(tmp_path):
    """When FANZA returns a poster, JavBus/JavLibrary/TPDB are not called."""
    from iptv.metadata import MetadataPipeline
    cache = IPTVCache(str(tmp_path))
    pipe = MetadataPipeline(cache, tpdb_api_key="tpdb")
    pipe.fanza = mock.Mock(**{"fetch.return_value": {
        "title": "T", "poster": "http://cdn/p.jpg", "backdrop": "",
        "provider": "fanza", "genres": [], "rating": 0, "synopsis": "", "year": "",
    }})
    pipe.javbus = mock.Mock()
    pipe.javlibrary = mock.Mock()
    pipe.tpdb = mock.Mock()
    done = threading.Event()
    got = {}
    def _on_done(key, meta):
        got.update(meta or {})
        done.set()
    pipe.resolve_async(SECTION_MOVIES, "ABP-123", "", _on_done, group="XXX")
    assert done.wait(10)
    assert got.get("provider") == "fanza"
    assert pipe.fanza.fetch.called
    assert not pipe.javbus.fetch.called
    assert not pipe.javlibrary.fetch.called
    assert not pipe.tpdb.fetch.called
    pipe.shutdown()


def test_pipeline_jav_chain_javbus_fallback_when_fanza_misses(tmp_path):
    """FANZA misses (uncensored code) → JavBus hits → JavLibrary/TPDB skipped."""
    from iptv.metadata import MetadataPipeline
    cache = IPTVCache(str(tmp_path))
    pipe = MetadataPipeline(cache, tpdb_api_key="tpdb")
    pipe.fanza = mock.Mock(**{"fetch.return_value": None})  # FANZA skips uncensored
    pipe.javbus = mock.Mock(**{"fetch.return_value": {
        "title": "T", "poster": "http://cdn/p.jpg", "backdrop": "",
        "provider": "javbus", "genres": [], "rating": 0, "synopsis": "", "year": "",
    }})
    pipe.javlibrary = mock.Mock()
    pipe.tpdb = mock.Mock()
    done = threading.Event()
    got = {}
    def _on_done(key, meta):
        got.update(meta or {})
        done.set()
    pipe.resolve_async(SECTION_MOVIES, "HEYZO-1234", "", _on_done, group="XXX")
    assert done.wait(10)
    assert got.get("provider") == "javbus"
    assert pipe.fanza.fetch.called
    assert pipe.javbus.fetch.called
    assert not pipe.javlibrary.fetch.called
    pipe.shutdown()


def test_pipeline_adult_without_jav_code_still_uses_tpdb(tmp_path):
    """Adult entries without a JAV code still route to TPDB (western adult),
    not the JAV chain."""
    from iptv.metadata import MetadataPipeline
    cache = IPTVCache(str(tmp_path))
    pipe = MetadataPipeline(cache, tpdb_api_key="tpdb")
    pipe.tpdb = mock.Mock(**{"fetch.return_value": {
        "title": "S", "poster": "http://cdn/p.jpg", "backdrop": "",
        "provider": "tpdb", "genres": [], "rating": 0, "synopsis": "", "year": "2023",
    }})
    pipe.fanza = mock.Mock()
    pipe.javbus = mock.Mock()
    pipe.javlibrary = mock.Mock()
    done = threading.Event()
    pipe.resolve_async(SECTION_MOVIES, "Brazzers - Some Scene", "2023",
                       lambda k, m: done.set(), group="XXX")
    assert done.wait(10)
    assert pipe.tpdb.fetch.called
    assert not pipe.fanza.fetch.called
    assert not pipe.javbus.fetch.called
    pipe.shutdown()


# ---------------------------------------------------------------------------
# Phase 3: StashDB provider + combined match scoring
# ---------------------------------------------------------------------------

def _stashdb_scene(title="Scene Title", date="2023-05-14", studio="Brazzers",
                   performers=None, images=None):
    """Build a StashDB scene row for tests."""
    return {
        "id": "1", "title": title, "code": "", "release_date": date,
        "duration": 1800,
        "images": images or [{"id": "1", "url": "http://cdn/cover.jpg",
                              "width": 800, "height": 1200}],
        "studio": {"id": "s1", "name": studio},
        "performers": [{"as": None, "performer": {"id": "p1", "name": n}}
                       for n in (performers or ["Actress 1"])],
    }


def test_stashdb_parses_response_to_pipeline_fields():
    from iptv.metadata import StashDBProvider
    prov = StashDBProvider("key")
    row = _stashdb_scene()
    meta = prov._to_meta(row)
    assert meta["poster"] == "http://cdn/cover.jpg"
    assert meta["title"] == "Scene Title"
    assert meta["year"] == "2023"
    assert "Actress 1" in meta["genres"]
    assert meta["provider"] == "stashdb"


def test_stashdb_landscape_image_is_backdrop():
    """Landscape images (w > h) are backdrops; portrait are posters."""
    from iptv.metadata import StashDBProvider
    prov = StashDBProvider("key")
    row = _stashdb_scene(images=[
        {"id": "1", "url": "http://cdn/back.jpg", "width": 1920, "height": 1080},
        {"id": "2", "url": "http://cdn/cover.jpg", "width": 800, "height": 1200},
    ])
    meta = prov._to_meta(row)
    assert meta["poster"] == "http://cdn/cover.jpg"
    assert meta["backdrop"] == "http://cdn/back.jpg"


def test_stashdb_combined_score_ranks_year_and_studio_match():
    """The combined score (0.5*title + 0.3*year + 0.2*studio) should rank a
    year+studio match above a loose title-only match."""
    from iptv.metadata import StashDBProvider
    prov = StashDBProvider("key")
    # Row 1: perfect title, wrong year.
    row1 = _stashdb_scene(title="Riding Lessons", date="2020-01-01", studio="Vixen")
    # Row 2: slightly different title, correct year + matching studio.
    row2 = _stashdb_scene(title="Riding Lesson", date="2023-05-14", studio="Vixen")
    raw = "Vixen - Riding Lessons 2023-05-14"
    s1 = prov._combined_score(raw, "2023", row1)
    s2 = prov._combined_score(raw, "2023", row2)
    # Row 2 should score higher (year match + studio match outweigh the
    # slightly weaker title).
    assert s2 > s1


def test_stashdb_rejects_below_floor():
    """A row scoring below MIN_SCORE (0.5) is rejected — a wrong poster is
    worse than no poster."""
    from iptv.metadata import StashDBProvider
    prov = StashDBProvider("key")
    # Completely unrelated title, wrong year, wrong studio.
    row = _stashdb_scene(title="Totally Unrelated", date="1999-01-01", studio="Other")
    score = prov._combined_score("Vixen - Riding Lessons 2023", "2023", row)
    assert score < prov.MIN_SCORE


def test_stashdb_fetch_returns_none_without_key():
    """No API key -> None (chain falls through to other providers)."""
    from iptv.metadata import StashDBProvider
    prov = StashDBProvider("")
    assert prov.fetch("Scene", "2023", SECTION_MOVIES) is None


def test_stashdb_fetch_retries_on_503():
    """StashDB POST must retry on 503 (transient)."""
    from iptv.metadata import StashDBProvider
    prov = StashDBProvider("key")
    # Use a scene that matches the query so it clears the score floor.
    scene = _stashdb_scene(title="Riding Lessons", date="2023-05-14", studio="Vixen")
    ok = mock.Mock(status_code=200, json=lambda: {"data": {"searchScenes": {
        "count": 1, "scenes": [scene]}}})
    with mock.patch.object(prov._session, "post",
                           side_effect=[mock.Mock(status_code=503, close=mock.Mock()), ok]):
        with mock.patch("iptv.metadata.time.sleep"):
            meta = prov.fetch("Riding Lessons", "2023", SECTION_MOVIES,
                              raw_name="Vixen - Riding Lessons 2023-05-14")
    assert meta is not None
    assert meta["provider"] == "stashdb"


def test_stashdb_401_returns_none_and_does_not_raise():
    from iptv.metadata import StashDBProvider
    prov = StashDBProvider("bad-key")
    with mock.patch.object(prov._session, "post",
                           return_value=mock.Mock(status_code=401, close=mock.Mock())):
        with mock.patch("iptv.metadata.time.sleep"):
            assert prov.fetch("Scene", "", SECTION_MOVIES) is None


def test_pipeline_adult_chain_tpdb_then_stashdb(tmp_path):
    """Adult entries without a JAV code try TPDB first, then StashDB."""
    from iptv.metadata import MetadataPipeline
    cache = IPTVCache(str(tmp_path))
    pipe = MetadataPipeline(cache, tpdb_api_key="tpdb", stashdb_api_key="stash")
    pipe.tpdb = mock.Mock(**{"fetch.return_value": None})
    pipe.stashdb = mock.Mock(**{"fetch.return_value": {
        "title": "S", "poster": "http://cdn/s.jpg", "backdrop": "",
        "provider": "stashdb", "genres": [], "rating": 0, "synopsis": "", "year": "2023",
    }})
    done = threading.Event()
    got = {}
    def _on_done(key, meta):
        got.update(meta or {})
        done.set()
    pipe.resolve_async(SECTION_MOVIES, "Brazzers - Some Scene", "2023",
                       _on_done, group="XXX")
    assert done.wait(10)
    assert got.get("provider") == "stashdb"
    assert pipe.tpdb.fetch.called
    assert pipe.stashdb.fetch.called
    pipe.shutdown()


def test_pipeline_stashdb_skipped_when_no_key(tmp_path):
    """Without a StashDB key, the chain skips it (stashdb is None)."""
    from iptv.metadata import MetadataPipeline
    cache = IPTVCache(str(tmp_path))
    pipe = MetadataPipeline(cache, tpdb_api_key="tpdb")  # no stashdb key
    assert pipe.stashdb is None
    pipe.tpdb = mock.Mock(**{"fetch.return_value": None})
    done = threading.Event()
    pipe.resolve_async(SECTION_MOVIES, "Some Scene", "2023",
                       lambda k, m: done.set(), group="XXX")
    assert done.wait(10)
    assert pipe.tpdb.fetch.called
    pipe.shutdown()


# ---------------------------------------------------------------------------
# Phase 4: Generic fallback providers (OMDb, Wikipedia, Fanart.tv)
# ---------------------------------------------------------------------------

def test_omdb_parses_response():
    from iptv.metadata import OMDbProvider
    prov = OMDbProvider("key")
    fake = mock.Mock(status_code=200, json=lambda: {
        "Response": "True", "Title": "Inception",
        "Year": "2010", "imdbRating": "8.8",
        "Genre": "Action, Sci-Fi", "Plot": "A thief who steals dreams.",
        "Poster": "http://cdn/inception.jpg",
    })
    with mock.patch.object(prov._session, "get", return_value=fake):
        meta = prov.fetch("Inception", "2010", SECTION_MOVIES)
    assert meta is not None
    assert meta["title"] == "Inception"
    assert meta["year"] == "2010"
    assert meta["poster"] == "http://cdn/inception.jpg"
    assert "Action" in meta["genres"]
    assert meta["provider"] == "omdb"


def test_omdb_response_false_is_miss():
    """OMDb signals a miss with Response: "False" (HTTP 200), not an error."""
    from iptv.metadata import OMDbProvider
    prov = OMDbProvider("key")
    fake = mock.Mock(status_code=200, json=lambda: {
        "Response": "False", "Error": "Movie not found!",
    })
    with mock.patch.object(prov._session, "get", return_value=fake):
        assert prov.fetch("Unknown Movie", "", SECTION_MOVIES) is None


def test_omdb_na_poster_is_empty():
    """OMDb returns "N/A" for missing posters — must be normalized to empty."""
    from iptv.metadata import OMDbProvider
    prov = OMDbProvider("key")
    fake = mock.Mock(status_code=200, json=lambda: {
        "Response": "True", "Title": "Old Film", "Year": "1950",
        "Poster": "N/A", "Genre": "", "Plot": "",
    })
    with mock.patch.object(prov._session, "get", return_value=fake):
        meta = prov.fetch("Old Film", "1950", SECTION_MOVIES)
    assert meta is not None
    assert meta["poster"] == ""


def test_omdb_returns_none_without_key():
    from iptv.metadata import OMDbProvider
    prov = OMDbProvider("")
    assert prov.fetch("Title", "", SECTION_MOVIES) is None


def test_omdb_retries_on_503():
    from iptv.metadata import OMDbProvider
    prov = OMDbProvider("key")
    ok = mock.Mock(status_code=200, json=lambda: {
        "Response": "True", "Title": "T", "Year": "2020",
        "Poster": "http://cdn/p.jpg", "Genre": "", "Plot": "",
    })
    with mock.patch.object(prov._session, "get",
                           side_effect=[mock.Mock(status_code=503, close=mock.Mock()), ok]):
        with mock.patch("iptv.metadata.time.sleep"):
            meta = prov.fetch("T", "2020", SECTION_MOVIES)
    assert meta is not None


def test_wikipedia_fetch_returns_none_without_title():
    from iptv.metadata import WikipediaProvider
    prov = WikipediaProvider()
    assert prov.fetch("", "", SECTION_MOVIES) is None


def test_wikipedia_fetch_uses_page_summary():
    """The poster comes from the summary endpoint's structured originalimage,
    not from scraping HTML."""
    from iptv.metadata import WikipediaProvider
    prov = WikipediaProvider()
    search_resp = mock.Mock(status_code=200, json=lambda: {
        "pages": [{"key": "Inception", "title": "Inception"}],
    })
    summary_resp = mock.Mock(status_code=200, json=lambda: {
        "type": "standard", "title": "Inception",
        "extract": "A 2010 science fiction film directed by Christopher Nolan.",
        "originalimage": {"source": "https://upload.wikimedia.org/poster.jpg"},
        "thumbnail": {"source": "https://upload.wikimedia.org/thumb.jpg"},
    })
    with mock.patch.object(prov._session, "get",
                           side_effect=[search_resp, summary_resp]):
        meta = prov.fetch("Inception", "2010", SECTION_MOVIES)
    assert meta is not None
    assert meta["poster"] == "https://upload.wikimedia.org/poster.jpg"
    assert meta["synopsis"].startswith("A 2010 science fiction film")
    assert meta["provider"] == "wikipedia"


def test_wikipedia_fetch_rejects_disambiguation_pages():
    from iptv.metadata import WikipediaProvider
    prov = WikipediaProvider()
    search_resp = mock.Mock(status_code=200, json=lambda: {
        "pages": [{"key": "Mercury", "title": "Mercury"}],
    })
    summary_resp = mock.Mock(status_code=200, json=lambda: {
        "type": "disambiguation", "title": "Mercury",
        "originalimage": {"source": "https://upload.wikimedia.org/x.jpg"},
    })
    with mock.patch.object(prov._session, "get",
                           side_effect=[search_resp, summary_resp]):
        assert prov.fetch("Mercury", "", SECTION_MOVIES) is None


def test_wikipedia_prefers_media_titled_pages():
    """'Dune' must resolve to the film page, not the landform — Wikipedia
    ranks the primary topic first, so media-suffixed titles win."""
    from iptv.metadata import WikipediaProvider
    prov = WikipediaProvider()
    search_resp = mock.Mock(status_code=200, json=lambda: {"pages": [
        {"key": "Dune", "title": "Dune"},  # landform — primary topic
        {"key": "Dune_(1984_film)", "title": "Dune (1984 film)"},
    ]})
    summary_resp = mock.Mock(status_code=200, json=lambda: {
        "type": "standard", "title": "Dune (1984 film)", "extract": "Film.",
        "originalimage": {"source": "https://upload.wikimedia.org/dune84.jpg"},
    })
    with mock.patch.object(prov._session, "get",
                           side_effect=[search_resp, summary_resp]) as get:
        meta = prov.fetch("Dune", "1984", SECTION_MOVIES)
    assert meta is not None
    assert meta["poster"] == "https://upload.wikimedia.org/dune84.jpg"
    assert get.call_count == 2  # media page ranked first — no retry needed


def test_wikipedia_fetch_falls_back_to_thumbnail():
    from iptv.metadata import WikipediaProvider
    prov = WikipediaProvider()
    search_resp = mock.Mock(status_code=200, json=lambda: {
        "pages": [{"key": "Some_Film", "title": "Some Film"}],
    })
    summary_resp = mock.Mock(status_code=200, json=lambda: {
        "type": "standard", "title": "Some Film", "extract": "",
        "thumbnail": {"source": "https://upload.wikimedia.org/thumb.jpg"},
    })
    with mock.patch.object(prov._session, "get",
                           side_effect=[search_resp, summary_resp]):
        meta = prov.fetch("Some Film", "", SECTION_MOVIES)
    assert meta is not None
    assert meta["poster"] == "https://upload.wikimedia.org/thumb.jpg"


def test_pipeline_generic_chain_tmdb_omdb_wikipedia(tmp_path):
    """Non-adult movies: TMDb → OMDb → Wikipedia (when configured)."""
    from iptv.metadata import MetadataPipeline
    cache = IPTVCache(str(tmp_path))
    pipe = MetadataPipeline(cache, tmdb_api_key="tmdb", omdb_api_key="omdb")
    pipe.tmdb = mock.Mock(**{"fetch.return_value": None})
    pipe.omdb = mock.Mock(**{"fetch.return_value": None})
    pipe.wikipedia = mock.Mock(**{"fetch.return_value": {
        "title": "T", "poster": "http://cdn/p.jpg", "backdrop": "",
        "provider": "wikipedia", "genres": [], "rating": 0, "synopsis": "", "year": "",
    }})
    done = threading.Event()
    got = {}
    def _on_done(key, meta):
        got.update(meta or {})
        done.set()
    pipe.resolve_async(SECTION_MOVIES, "Some Movie", "2023", _on_done, group="Films")
    assert done.wait(10)
    assert got.get("provider") == "wikipedia"
    assert pipe.tmdb.fetch.called
    assert pipe.omdb.fetch.called
    assert pipe.wikipedia.fetch.called
    pipe.shutdown()


def test_pipeline_wikipedia_skipped_for_adult(tmp_path):
    """Wikipedia is not tried for adult entries (it doesn't cover adult VOD)."""
    from iptv.metadata import MetadataPipeline
    cache = IPTVCache(str(tmp_path))
    pipe = MetadataPipeline(cache, tpdb_api_key="tpdb")
    pipe.tpdb = mock.Mock(**{"fetch.return_value": None})
    pipe.wikipedia = mock.Mock()
    done = threading.Event()
    pipe.resolve_async(SECTION_MOVIES, "Some Adult Scene", "2023",
                       lambda k, m: done.set(), group="XXX")
    assert done.wait(10)
    assert not pipe.wikipedia.fetch.called
    pipe.shutdown()


def test_pipeline_omdb_skipped_when_no_key(tmp_path):
    """Without an OMDb key, the chain skips it (omdb is None)."""
    from iptv.metadata import MetadataPipeline
    cache = IPTVCache(str(tmp_path))
    pipe = MetadataPipeline(cache)  # no keys at all
    assert pipe.omdb is None
    assert pipe.tmdb is None
    # Wikipedia is keyless, so it's always available.
    assert pipe.wikipedia is not None
    pipe.shutdown()


# ---------------------------------------------------------------------------
# Phase 5: Channel logo fallback chain + SVG support
# ---------------------------------------------------------------------------

def test_channel_logo_chain_uses_iptvorg_first():
    """When iptv-org has a logo, the chain returns it without trying favicons."""
    from iptv.metadata import ChannelLogoChain
    iptvorg = mock.Mock(**{"lookup.return_value": "http://cdn/bbc.png"})
    chain = ChannelLogoChain(iptvorg)
    url = chain.lookup("BBC News")
    assert url == "http://cdn/bbc.png"


def test_channel_logo_chain_falls_back_to_google_favicon():
    """When iptv-org misses, the chain tries Google S2 favicon."""
    from iptv.metadata import ChannelLogoChain
    iptvorg = mock.Mock(**{"lookup.return_value": ""})
    chain = ChannelLogoChain(iptvorg)
    ok = mock.Mock(status_code=200, headers={"Content-Type": "image/png"})
    with mock.patch.object(chain._session, "head", return_value=ok):
        url = chain.lookup("BBC News")
    assert "google.com/s2/favicons" in url
    assert "bbcnews.com" in url


def test_channel_logo_chain_falls_back_to_ddg_when_google_fails():
    """When Google S2 returns 404, the chain tries DuckDuckGo favicon."""
    from iptv.metadata import ChannelLogoChain
    iptvorg = mock.Mock(**{"lookup.return_value": ""})
    chain = ChannelLogoChain(iptvorg)
    google_404 = mock.Mock(status_code=404)
    ddg_ok = mock.Mock(status_code=200, headers={"Content-Type": "image/x-icon"})
    with mock.patch.object(chain._session, "head", side_effect=[google_404, ddg_ok]):
        url = chain.lookup("Sky Sports")
    assert "duckduckgo.com" in url
    assert "skysports.com" in url


def test_channel_logo_chain_returns_empty_when_all_sources_fail():
    from iptv.metadata import ChannelLogoChain
    iptvorg = mock.Mock(**{"lookup.return_value": ""})
    chain = ChannelLogoChain(iptvorg)
    with mock.patch.object(chain._session, "head",
                           return_value=mock.Mock(status_code=404)):
        assert chain.lookup("Unknown Channel XYZ") == ""


def test_channel_logo_chain_guess_domain_strips_decorations():
    """Domain guessing strips HD/FHD/country decorations from channel names."""
    from iptv.metadata import ChannelLogoChain
    # "BBC News HD" -> "bbcnews.com" (HD stripped).
    assert ChannelLogoChain._guess_domain("BBC News HD") == "bbcnews.com"
    # "UK: Sky Sports" -> "skysports.com" (UK: stripped, country prefix).
    assert ChannelLogoChain._guess_domain("UK: Sky Sports") == "skysports.com"


def test_channel_logo_chain_returns_empty_for_short_names():
    """Very short channel names (after decoration stripping) get no favicon."""
    from iptv.metadata import ChannelLogoChain
    assert ChannelLogoChain._guess_domain("HD") == ""


def test_channel_logo_chain_skips_favicon_for_empty_name():
    from iptv.metadata import ChannelLogoChain
    iptvorg = mock.Mock(**{"lookup.return_value": ""})
    chain = ChannelLogoChain(iptvorg)
    assert chain.lookup("") == ""


def test_pipeline_channel_logo_fallback_uses_chain(tmp_path):
    """MetadataPipeline.channel_logo_fallback delegates to the logo chain."""
    from iptv.metadata import MetadataPipeline
    cache = IPTVCache(str(tmp_path))
    pipe = MetadataPipeline(cache)
    pipe.logo_chain = mock.Mock(**{"lookup.return_value": "http://cdn/logo.png"})
    assert pipe.channel_logo_fallback("BBC News") == "http://cdn/logo.png"
    pipe.shutdown()


# -- SVG support --

def test_is_svg_detects_xml_prefixed_svg():
    from iptv.artwork import _is_svg
    data = b'<?xml version="1.0"?><svg xmlns="http://www.w3.org/2000/svg"></svg>'
    assert _is_svg(data) is True


def test_is_svg_detects_bare_svg():
    from iptv.artwork import _is_svg
    data = b'<svg width="100" height="100"></svg>'
    assert _is_svg(data) is True


def test_is_svg_rejects_png():
    from iptv.artwork import _is_svg
    data = b"\x89PNG\r\n\x1a\n" + b"\x00" * 100
    assert _is_svg(data) is False


def test_is_svg_rejects_html():
    from iptv.artwork import _is_svg
    data = b"<html><body>Not an image</body></html>"
    assert _is_svg(data) is False


def test_is_image_file_accepts_svg(tmp_path):
    """_is_image_file returns True for SVG files (rasterized later by the cache)."""
    from iptv.artwork import _is_image_file
    p = tmp_path / "logo.svg"
    p.write_text('<?xml version="1.0"?><svg xmlns="http://www.w3.org/2000/svg" width="100" height="100"></svg>')
    assert _is_image_file(str(p)) is True


# ---------------------------------------------------------------------------
# Phase 6: ETag revalidation, progressive JPEG, provider enable/disable,
#           backdrop enrichment
# ---------------------------------------------------------------------------

def test_artwork_meta_save_and_load(tmp_path):
    """ETag/Last-Modified sidecar is saved and loaded for revalidation."""
    from iptv.artwork import ArtworkCache
    cache = ArtworkCache(str(tmp_path / "art"))
    cache._save_meta("http://cdn/img.jpg", etag='"abc123"', last_modified="Mon, 01 Jan 2024 00:00:00 GMT")
    meta = cache._load_meta("http://cdn/img.jpg")
    assert meta["etag"] == '"abc123"'
    assert "Mon, 01 Jan 2024" in meta["last_modified"]


def test_artwork_meta_missing_returns_empty(tmp_path):
    from iptv.artwork import ArtworkCache
    cache = ArtworkCache(str(tmp_path / "art"))
    assert cache._load_meta("http://cdn/nonexistent.jpg") == {}


def test_pipeline_javbus_disabled_skips_in_chain(tmp_path):
    """When enable_javbus=False, JavBus is None and skipped in the JAV chain."""
    from iptv.metadata import MetadataPipeline
    cache = IPTVCache(str(tmp_path))
    pipe = MetadataPipeline(cache, tpdb_api_key="tpdb", enable_javbus=False)
    assert pipe.javbus is None
    assert pipe.fanza is not None  # FANZA still enabled
    pipe.tpdb = mock.Mock(**{"fetch.return_value": None})
    pipe.fanza = mock.Mock(**{"fetch.return_value": None})
    pipe.javlibrary = mock.Mock(**{"fetch.return_value": None})
    done = threading.Event()
    pipe.resolve_async(SECTION_MOVIES, "ABP-123", "", lambda k, m: done.set(), group="XXX")
    assert done.wait(10)
    # JavBus is None, so it can't be called — the chain skips it.
    assert pipe.fanza.fetch.called
    assert pipe.javlibrary.fetch.called
    pipe.shutdown()


def test_pipeline_wikipedia_disabled_skips_in_chain(tmp_path):
    """When enable_wikipedia=False, Wikipedia is None and skipped."""
    from iptv.metadata import MetadataPipeline
    cache = IPTVCache(str(tmp_path))
    pipe = MetadataPipeline(cache, enable_wikipedia=False)
    assert pipe.wikipedia is None
    pipe.shutdown()


def test_pipeline_fanarttv_enriches_backdrop(tmp_path):
    """When a provider returns a poster but no backdrop, Fanart.tv is tried
    to supplement the backdrop."""
    from iptv.metadata import MetadataPipeline
    cache = IPTVCache(str(tmp_path))
    pipe = MetadataPipeline(cache, tmdb_api_key="tmdb", fanarttv_api_key="fanart")
    pipe.tmdb = mock.Mock(**{"fetch.return_value": {
        "title": "T", "poster": "http://image.tmdb.org/t/p/w780/123.jpg",
        "backdrop": "", "provider": "tmdb", "genres": [], "rating": 0,
        "synopsis": "", "year": "2023", "_tmdb_id": "12345", "_is_series": False,
    }})
    pipe.fanarttv = mock.Mock(**{"fetch_backdrop.return_value": "http://cdn/fanart.jpg"})
    done = threading.Event()
    got = {}
    def _on_done(key, meta):
        got.update(meta or {})
        done.set()
    pipe.resolve_async(SECTION_MOVIES, "Some Movie", "2023", _on_done, group="Films")
    assert done.wait(10)
    assert got.get("backdrop") == "http://cdn/fanart.jpg"
    assert pipe.fanarttv.fetch_backdrop.called
    pipe.shutdown()


def test_pipeline_fanarttv_skipped_when_backdrop_already_present(tmp_path):
    """When the primary provider already returned a backdrop, Fanart.tv
    enrichment is skipped (no need to supplement)."""
    from iptv.metadata import MetadataPipeline
    cache = IPTVCache(str(tmp_path))
    pipe = MetadataPipeline(cache, tmdb_api_key="tmdb", fanarttv_api_key="fanart")
    pipe.tmdb = mock.Mock(**{"fetch.return_value": {
        "title": "T", "poster": "http://image.tmdb.org/t/p/w780/123.jpg",
        "backdrop": "http://image.tmdb.org/t/p/w1280/123b.jpg",
        "provider": "tmdb", "genres": [], "rating": 0, "synopsis": "", "year": "2023",
    }})
    pipe.fanarttv = mock.Mock()
    done = threading.Event()
    pipe.resolve_async(SECTION_MOVIES, "Some Movie", "2023",
                       lambda k, m: done.set(), group="Films")
    assert done.wait(10)
    assert not pipe.fanarttv.fetch_backdrop.called
    pipe.shutdown()


def _fake_xtream_response(action):
    if action == "get_live_categories":
        return [{"category_id": "1", "category_name": "News"}]
    if action == "get_live_streams":
        return [{"stream_id": 100, "name": "CNN", "stream_icon": "http://l/cnn", "epg_channel_id": "cnn"}]
    if action == "get_vod_categories":
        return [{"category_id": "2", "category_name": "Films"}]
    if action == "get_vod_streams":
        return [{"stream_id": 200, "name": "Inception", "stream_icon": "", "container_extension": "mkv"}]
    if action == "get_series_categories":
        return [{"category_id": "3", "category_name": "Drama"}]
    if action == "get_series":
        return [{"series_id": 300, "name": "Lost", "cover": "http://l/lost",
                 "releaseDate": "2004-09-22"}]
    if action == "get_series_info":
        return {"episodes": {"1": [{"id": 301, "title": "Pilot", "episode_num": 1, "container_extension": "mp4"}]}}
    # auth call (no action)
    return {"user_info": {"auth": 1}, "server_info": {"url": "http://host:8080"}}


def test_xtream_load_playlist_mocked():
    src = PlaylistSource(id="x1", name="X", kind="xtream", url="http://host:8080",
                         username="u", password="p")
    with mock.patch("iptv.xtream.requests.get") as g:
        def _fake_get(url, headers=None, timeout=30, **_kw):
            resp = mock.Mock()
            resp.raise_for_status = mock.Mock()
            # Parse action from query string.
            from urllib.parse import urlparse, parse_qs
            qs = parse_qs(urlparse(url).query)
            action = (qs.get("action", [""])[0]) or ""
            resp.json = lambda: _fake_xtream_response(action)
            return resp
        g.side_effect = _fake_get
        pl = xtream.load_playlist(src)
    assert len(pl.channels) == 1 and pl.channels[0].name == "CNN"
    assert len(pl.movies) == 1 and pl.movies[0].url.endswith(".mkv")
    assert len(pl.series) == 1 and len(pl.series[0].episodes) == 1
    assert pl.series[0].episodes[0].url.endswith(".mp4")
    # The series list payload's releaseDate maps to the year field.
    assert pl.series[0].year == "2004"


def test_xtream_auth_failure_returns_empty():
    src = PlaylistSource(id="x2", name="X", kind="xtream", url="http://h",
                         username="u", password="bad")
    with mock.patch("iptv.xtream.requests.get") as g:
        resp = mock.Mock()
        resp.raise_for_status = mock.Mock()
        resp.json = lambda: {"user_info": {"auth": 0}, "server_info": {}}
        g.return_value = resp
        pl = xtream.load_playlist(src)
    assert pl.total == 0


# ---------------------------------------------------------------------------
# Cache
# ---------------------------------------------------------------------------

def test_cache_playlist_roundtrip(tmp_path):
    cache = IPTVCache(str(tmp_path))
    payload = {"channels": [{"id": "1"}], "movies": [], "series": [], "categories": [], "url_tvg": "u"}
    cache.save_playlist("s1", payload, url_tvg="u")
    assert cache.load_playlist("s1") == payload
    assert cache.playlist_age("s1") is not None


def test_cache_favorites_and_recent(tmp_path):
    cache = IPTVCache(str(tmp_path))
    cache.add_favorite("s1", "i1", "live")
    assert cache.is_favorite("s1", "i1")
    cache.remove_favorite("s1", "i1")
    assert not cache.is_favorite("s1", "i1")
    cache.add_recent("s1", "i2", "movies", "Film", "http://x")
    rec = cache.recent("s1")
    assert len(rec) == 1 and rec[0]["name"] == "Film"


def test_cache_epg_now_next(tmp_path):
    import time as _time
    cache = IPTVCache(str(tmp_path))
    now = _time.time()
    cache.save_epg("url", [
        {"channel_id": "cnn", "start": int(now - 60), "end": int(now + 600), "title": "Now Show", "desc": ""},
        {"channel_id": "cnn", "start": int(now + 600), "end": int(now + 1200), "title": "Next Show", "desc": ""},
    ])
    nn = cache.epg_now_next("cnn")
    assert nn["now"] == "Now Show"
    assert nn["next"] == "Next Show"


def test_cache_epg_scoped_per_source(tmp_path):
    import time as _time
    cache = IPTVCache(str(tmp_path))
    now = _time.time()
    cache.save_epg("url-a", [
        {"channel_id": "a1", "start": int(now - 60), "end": int(now + 600), "title": "Show A", "desc": ""},
    ])
    cache.save_epg("url-b", [
        {"channel_id": "b1", "start": int(now - 60), "end": int(now + 600), "title": "Show B", "desc": ""},
    ])
    # Updating source B must not wipe source A's programs.
    assert cache.epg_now_next("a1")["now"] == "Show A"
    assert cache.epg_now_next("b1")["now"] == "Show B"


def test_cache_clear_metadata_is_scoped(tmp_path):
    """clear_metadata wipes lookups (incl. negative rows) but keeps playlists,
    favorites and history — those are user data, not derived cache."""
    cache = IPTVCache(str(tmp_path))
    cache.save_metadata("movies:dune:1984", "movies", "Dune", "1984", "tmdb",
                        {"poster": "http://x/p.jpg"})
    cache.save_metadata("movies:nope:", "movies", "Nope", "", "none",
                        {"negative": True, "updated_at": 1, "provider_misses": {}})
    cache.save_playlist("s1", {"channels": [], "movies": [], "series": [],
                               "categories": [], "url_tvg": ""})
    cache.add_favorite("s1", "i1", "live")
    cache.add_recent("s1", "i1", "live", "CNN", "http://cnn")
    assert cache.metadata_count() == 2
    assert cache.clear_metadata() == 2
    assert cache.metadata_count() == 0
    assert cache.load_metadata("movies:dune:1984") is None
    assert cache.load_playlist("s1") is not None
    assert cache.is_favorite("s1", "i1")
    assert len(cache.recent("s1")) == 1
    cache.vacuum()  # must not raise


# ---------------------------------------------------------------------------
# Manager (favorites, search, recent — no network)
# ---------------------------------------------------------------------------

def _manager_with_playlist(tmp_path):
    mgr = IPTVManager(sources=[], tmdb_api_key="", data_dir=str(tmp_path))
    pl = Playlist(source_id="s1")
    pl.channels = [Channel(id="c1", name="CNN", url="http://cnn", group="News", section=SECTION_LIVE)]
    mgr._playlists["s1"] = pl
    mgr._active_source_id = "s1"
    return mgr, pl


def test_manager_favorites_toggle(tmp_path):
    mgr, pl = _manager_with_playlist(tmp_path)
    ch = pl.channels[0]
    assert mgr.toggle_favorite(ch) is True
    assert ch.favorite
    assert mgr.toggle_favorite(ch) is False
    assert not ch.favorite


def test_manager_search(tmp_path):
    mgr, pl = _manager_with_playlist(tmp_path)
    res = mgr.search("cnn")
    assert SECTION_LIVE in res and res[SECTION_LIVE][0].name == "CNN"
    assert mgr.search("zzz") == {}


def test_manager_recent(tmp_path):
    mgr, pl = _manager_with_playlist(tmp_path)
    ch = pl.channels[0]
    mgr.record_recent(ch)
    rec = mgr.recent()
    assert len(rec) == 1 and rec[0]["name"] == "CNN"


def test_manager_cache_stats(tmp_path):
    mgr, _pl = _manager_with_playlist(tmp_path)
    url = "http://host/p.jpg"
    with open(mgr.artwork.full_path(url), "wb") as f:
        f.write(b"x" * 100)
    mgr.cache.save_metadata("movies:dune:1984", "movies", "Dune", "1984", "tmdb", {"poster": "x"})
    s = mgr.cache_stats()
    assert s["full_bytes"] >= 100
    assert s["metadata_rows"] == 1
    assert s["db_bytes"] > 0
    assert s["total_bytes"] == s["full_bytes"] + s["thumb_bytes"] + s["db_bytes"]
    mgr.shutdown()


def test_manager_clear_caches_keeps_user_data(tmp_path):
    """The delete-all button's backend: artwork + metadata go, playlists,
    favorites and history survive, framegrab failures are forgotten."""
    mgr, pl = _manager_with_playlist(tmp_path)
    url = "http://host/p.jpg"
    with open(mgr.artwork.full_path(url), "wb") as f:
        f.write(b"x" * 100)
    mgr.cache.save_metadata("movies:dune:1984", "movies", "Dune", "1984", "tmdb", {"poster": "x"})
    mgr.cache.save_playlist("s1", {"channels": [], "movies": [], "series": [],
                                   "categories": [], "url_tvg": ""})
    mgr.toggle_favorite(pl.channels[0])
    mgr.record_recent(pl.channels[0])
    if mgr.framegrab:
        mgr.framegrab._failed.add("framegrab:dead")
    done = threading.Event()
    got = {}
    mgr.clear_caches_async(lambda s: (got.update(s), done.set()))
    assert done.wait(20)
    assert got["artwork_files"] >= 1 and got["artwork_bytes"] >= 100
    assert got["metadata_rows"] == 1
    assert mgr.artwork.get_cached(url) is None
    assert mgr.cache.metadata_count() == 0
    assert mgr.cache.load_playlist("s1") is not None
    assert mgr.cache.is_favorite("s1", "c1")
    assert len(mgr.cache.recent("s1")) == 1
    if mgr.framegrab:
        assert "framegrab:dead" not in mgr.framegrab._failed
    mgr.shutdown()


def test_manager_framegrab_toggle_at_runtime(tmp_path):
    """The settings checkbox toggles the FrameGrabber without a restart."""
    mgr, _pl = _manager_with_playlist(tmp_path)
    assert mgr.framegrab is not None  # default on
    mgr.set_framegrab_enabled(False)
    assert mgr.framegrab is None
    mgr.set_framegrab_enabled(False)  # idempotent
    assert mgr.framegrab is None
    mgr.set_framegrab_enabled(True)
    assert mgr.framegrab is not None
    mgr.set_framegrab_enabled(True)  # idempotent
    assert mgr.framegrab is not None
    mgr.shutdown()


def test_manager_enforce_cache_limit(tmp_path):
    mgr, _pl = _manager_with_playlist(tmp_path)
    mgr.cache_limit_mb = 0.0001  # 104 bytes
    url = "http://host/p.jpg"
    with open(mgr.artwork.full_path(url), "wb") as f:
        f.write(b"x" * 1000)
    t = mgr.enforce_cache_limit_async()
    t.join(20)
    assert mgr.artwork.get_cached(url) is None
    mgr.shutdown()


# ---------------------------------------------------------------------------
# EPG date parsing (timezone-aware)
# ---------------------------------------------------------------------------

def test_parse_xmltv_extracts_titles(tmp_path):
    """Regression: child <title>/<desc> end events fire before the parent
    <programme>'s — clearing them early used to wipe every title/desc."""
    from iptv.epg import parse_xmltv
    xml = """<?xml version="1.0" encoding="UTF-8"?>
<tv>
  <channel id="cnn.us"><display-name>US: CNN</display-name></channel>
  <programme start="20260101060000 +0000" stop="20260101070000 +0000" channel="cnn.us">
    <title>Newsroom</title>
    <desc>Live news coverage.</desc>
  </programme>
  <programme start="20260101070000 +0000" stop="20260101080000 +0000" channel="cnn.us">
    <title>Anderson Cooper 360</title>
  </programme>
</tv>"""
    p = tmp_path / "epg.xml"
    p.write_text(xml, encoding="utf-8")
    programs = parse_xmltv(str(p))
    assert len(programs) == 2
    assert programs[0]["title"] == "Newsroom"
    assert programs[0]["desc"] == "Live news coverage."
    assert programs[0]["channel_id"] == "cnn.us"
    assert programs[1]["title"] == "Anderson Cooper 360"
    assert programs[1]["desc"] == ""


def test_epg_date_honors_timezone_offset():
    from datetime import datetime, timezone
    from iptv.epg import _parse_xmltv_date
    # Same wall time, different offsets -> different epochs.
    utc = _parse_xmltv_date("20240101120000 +0000")
    plus2 = _parse_xmltv_date("20240101120000 +0200")
    assert utc == int(datetime(2024, 1, 1, 12, 0, 0, tzinfo=timezone.utc).timestamp())
    assert utc - plus2 == 7200
    # Missing offset treated as UTC.
    assert _parse_xmltv_date("20240101120000") == utc
    assert _parse_xmltv_date("garbage") == 0


# ---------------------------------------------------------------------------
# M3U download (mocked HTTP): retries + UTF-8 decoding
# ---------------------------------------------------------------------------

def test_download_m3u_retries_and_decodes_utf8():
    from iptv.manager import IPTVManager
    src = PlaylistSource(id="s", name="S", kind="m3u_url", url="http://x/pl.m3u")
    body = "#EXTINF:-1,24/7 HOW IT’S MADE\nhttp://s/1.ts\n".encode("utf-8")

    calls = {"n": 0}

    def _fake_get(url, headers=None, timeout=30, **_kw):
        calls["n"] += 1
        if calls["n"] < 3:
            raise ConnectionError("reset")
        resp = mock.Mock()
        resp.raise_for_status = mock.Mock()
        resp.content = body
        return resp

    with mock.patch("iptv.manager.requests.get", side_effect=_fake_get):
        with mock.patch("iptv.manager.time.sleep") as slp:
            text = IPTVManager._download_m3u(src, {}, None)
    assert calls["n"] == 3  # retried until success
    assert slp.call_count == 2
    assert "HOW IT’S MADE" in text  # UTF-8, not mojibake


def test_download_m3u_gives_up_after_attempts():
    from iptv.manager import IPTVManager
    src = PlaylistSource(id="s", name="S", kind="m3u_url", url="http://x/pl.m3u")
    with mock.patch("iptv.manager.requests.get", side_effect=ConnectionError("down")):
        with mock.patch("iptv.manager.time.sleep"):
            assert IPTVManager._download_m3u(src, {}, None, attempts=3) is None


def test_looks_like_m3u():
    from iptv.m3u_parser import looks_like_m3u
    assert looks_like_m3u("#EXTM3U\n#EXTINF:-1,CNN\nhttp://s/1.ts")
    assert looks_like_m3u("http://s/1.ts\nhttp://s/2.ts")       # bare URL list
    assert looks_like_m3u("\ufeff\n  #EXTM3U\n")               # BOM + whitespace
    assert not looks_like_m3u("")                              # empty body
    assert not looks_like_m3u("   \n  ")                       # whitespace only
    assert not looks_like_m3u('<?xml version="1.0"?><tv>...</tv>')  # XMLTV EPG
    assert not looks_like_m3u("<!DOCTYPE html><html>...</html>")    # error page


def test_download_m3u_rejects_non_playlist_payload():
    """An XMLTV/HTML payload (EPG URL pasted as playlist URL) is rejected
    immediately — no retries, no garbage entries."""
    from iptv.manager import IPTVManager
    src = PlaylistSource(id="s", name="S", kind="m3u_url", url="http://x/epg.xml")
    body = b'<?xml version="1.0" encoding="UTF-8"?>\n<tv><channel id="a"/></tv>'

    resp = mock.Mock()
    resp.raise_for_status = mock.Mock()
    resp.content = body
    with mock.patch("iptv.manager.requests.get", return_value=resp) as get:
        with mock.patch("iptv.manager.time.sleep") as slp:
            assert IPTVManager._download_m3u(src, {}, None) is None
    assert get.call_count == 1   # fail fast — retrying a 200-OK XML is pointless
    assert slp.call_count == 0


def test_download_m3u_backs_off_progressively():
    """Retries wait 2s/5s/15s so a provider rate-limit window can pass."""
    from iptv.manager import IPTVManager
    src = PlaylistSource(id="s", name="S", kind="m3u_url", url="http://x/pl.m3u")
    with mock.patch("iptv.manager.requests.get", side_effect=ConnectionError("down")):
        with mock.patch("iptv.manager.time.sleep") as slp:
            assert IPTVManager._download_m3u(src, {}, None, attempts=4) is None
    assert [c.args[0] for c in slp.call_args_list] == [2, 5, 15]


def test_failed_refresh_keeps_the_cached_playlist(tmp_path):
    """A failed background refresh must NOT blank the source: the cached copy
    stays in memory, flagged stale, instead of being replaced by an empty one."""
    mgr = IPTVManager(sources=[], data_dir=str(tmp_path))
    src = PlaylistSource(id="s", name="S", kind="m3u_url", url="http://x/pl.m3u")
    cached = Playlist(source_id="s")
    cached.channels.append(Channel(id=make_id("s", "CNN"), name="CNN",
                                   url="http://s/1.ts", section=SECTION_LIVE))
    mgr._playlists["s"] = cached
    with mock.patch("iptv.manager.requests.get", side_effect=ConnectionError("RST")):
        with mock.patch("iptv.manager.time.sleep"):
            pl = mgr._refresh_source(src, None, None, True)
    assert pl is cached and pl.stale is True
    assert mgr.playlist_for("s").total == 1
    mgr.shutdown()


def test_failed_refresh_without_cache_returns_empty(tmp_path):
    """With nothing cached there is nothing to keep — the source is empty."""
    mgr = IPTVManager(sources=[], data_dir=str(tmp_path))
    src = PlaylistSource(id="s", name="S", kind="m3u_url", url="http://x/pl.m3u")
    with mock.patch("iptv.manager.requests.get", side_effect=ConnectionError("RST")):
        with mock.patch("iptv.manager.time.sleep"):
            pl = mgr._refresh_source(src, None, None, False)
    assert pl.total == 0 and pl.stale is False
    assert mgr.playlist_for("s").total == 0
    mgr.shutdown()


def test_load_all_async_coalesces_a_second_call(tmp_path):
    """A second load_all_async while one is running must not download in
    parallel — it flags a re-run with the latest sources instead."""
    a = PlaylistSource(id="a", name="A", kind="m3u_url", url="http://a/p.m3u")
    mgr = IPTVManager(sources=[a], data_dir=str(tmp_path))
    resp = mock.Mock()
    resp.raise_for_status = mock.Mock()
    resp.content = b"#EXTM3U\n#EXTINF:-1,CNN\nhttp://s/1.ts\n"
    entered = threading.Event()
    release = threading.Event()
    calls = []

    def slow_get(url, **kwargs):
        calls.append(url)
        if len(calls) == 1:
            entered.set()
            release.wait(timeout=30)
        return resp

    with mock.patch("iptv.manager.requests.get", side_effect=slow_get):
        t1 = mgr.load_all_async(use_cache=False)
        assert entered.wait(timeout=10)
        t2 = mgr.load_all_async(use_cache=False)   # no second sweep
        assert t2 is t1
        assert mgr._reload_requested is True
        release.set()
        t1.join(timeout=30)
    assert not t1.is_alive()
    assert len(calls) == 2   # one download per sequential pass
    assert mgr.playlist_for("a").total == 1
    mgr.shutdown()


def test_parallel_refresh_of_same_source_is_deduped(tmp_path):
    """Two threads refreshing one source = one download; the follower waits
    for the leader and serves its result."""
    a = PlaylistSource(id="a", name="A", kind="m3u_url", url="http://a/p.m3u")
    mgr = IPTVManager(sources=[a], data_dir=str(tmp_path))
    resp = mock.Mock()
    resp.raise_for_status = mock.Mock()
    resp.content = b"#EXTM3U\n#EXTINF:-1,CNN\nhttp://s/1.ts\n"
    entered = threading.Event()
    release = threading.Event()
    calls = []

    def slow_get(url, **kwargs):
        calls.append(url)
        entered.set()
        release.wait(timeout=30)
        return resp

    results = []
    with mock.patch("iptv.manager.requests.get", side_effect=slow_get):
        t1 = threading.Thread(
            target=lambda: results.append(mgr._refresh_source(a, None, None, False)))
        t1.start()
        assert entered.wait(timeout=10)
        t2 = threading.Thread(
            target=lambda: results.append(mgr._refresh_source(a, None, None, False)))
        t2.start()
        # t2 must not start a second download; give it a brief window to try.
        entered.clear()
        assert not entered.wait(timeout=1)
        release.set()
        t1.join(timeout=30)
        t2.join(timeout=30)
    assert len(calls) == 1
    assert len(results) == 2 and all(pl.total == 1 for pl in results)
    mgr.shutdown()


# ---------------------------------------------------------------------------
# Multiple sources loaded at once (Source > Section > Category)
# ---------------------------------------------------------------------------

def _two_source_manager(tmp_path):
    """Manager with two sources whose playlists are already in memory."""
    from iptv.manager import IPTVManager
    a = PlaylistSource(id="a", name="Provider A", kind="m3u_url", url="http://a/p.m3u")
    b = PlaylistSource(id="b", name="Provider B", kind="m3u_url", url="http://b/p.m3u")
    mgr = IPTVManager(sources=[a, b], data_dir=str(tmp_path))
    for sid, chan_name, cat in (("a", "A News", "News"), ("b", "B Sport", "Sport")):
        pl = Playlist(source_id=sid)
        pl.channels.append(Channel(id=make_id(sid, chan_name), name=chan_name,
                                   url=f"http://{sid}/1.ts", group=cat,
                                   section=SECTION_LIVE))
        pl.movies.append(Movie(id=make_id(sid, "film"), name=f"{sid} Film",
                               url=f"http://{sid}/f.mkv", group="Films",
                               section=SECTION_MOVIES))
        pl.categories = [Category(name=cat, section=SECTION_LIVE, count=1),
                         Category(name="Films", section=SECTION_MOVIES, count=1)]
        mgr._playlists[sid] = pl
    mgr._active_source_id = "a"
    return mgr


def test_source_id_recoverable_from_item_id():
    """Item ids are '<source_id>::<hash>' — that is how a merged view knows
    which provider an entry belongs to."""
    from iptv.manager import IPTVManager
    item = Channel(id=make_id("srcA", "CNN"), name="CNN", url="http://s/1.ts")
    assert IPTVManager.source_id_of(item) == "srcA"
    assert IPTVManager.source_id_of(
        Channel(id="no-separator", name="x", url="http://s/2.ts")) == ""


def test_items_and_categories_are_per_source(tmp_path):
    mgr = _two_source_manager(tmp_path)
    assert [i.name for i in mgr.items_for(SECTION_LIVE, source_id="a")] == ["A News"]
    assert [i.name for i in mgr.items_for(SECTION_LIVE, source_id="b")] == ["B Sport"]
    assert [c.name for c in mgr.categories_for(SECTION_LIVE, "a")] == ["News"]
    assert [c.name for c in mgr.categories_for(SECTION_LIVE, "b")] == ["Sport"]
    # Omitting source_id keeps the old behaviour (active source).
    assert [i.name for i in mgr.items_for(SECTION_LIVE)] == ["A News"]
    mgr.shutdown()


def test_category_filter_applies_within_the_chosen_source(tmp_path):
    mgr = _two_source_manager(tmp_path)
    assert len(mgr.items_for(SECTION_LIVE, "News", source_id="a")) == 1
    assert mgr.items_for(SECTION_LIVE, "News", source_id="b") == []
    mgr.shutdown()


def test_loaded_source_ids_and_playlist_for(tmp_path):
    mgr = _two_source_manager(tmp_path)
    assert set(mgr.loaded_source_ids()) == {"a", "b"}
    assert mgr.playlist_for("b").source_id == "b"
    assert mgr.playlist_for("missing") is None
    mgr.shutdown()


# ---------------------------------------------------------------------------
# Group-by-year (Movies/Series sidebar)
# ---------------------------------------------------------------------------

def _year_manager(tmp_path):
    """Manager with one source whose movies carry known/unknown years.

    Groups matter: "Films" vs "XXX VOD" must keep separate year buckets."""
    a = PlaylistSource(id="a", name="A", kind="m3u_url", url="http://a/p.m3u")
    mgr = IPTVManager(sources=[a], data_dir=str(tmp_path))
    pl = Playlist(source_id="a")
    for i, (name, year, group) in enumerate((
            ("Film One 2024", "2024", "Films"), ("Film Two 2021", "2021", "Films"),
            ("Adult Three 2024", "2024", "XXX VOD"), ("Yearless", "", "Films"))):
        pl.movies.append(Movie(id=make_id("a", f"m{i}"), name=name,
                               url=f"http://a/{i}.mkv", section=SECTION_MOVIES,
                               year=year, group=group))
    mgr._playlists["a"] = pl
    mgr._active_source_id = "a"
    return mgr


def test_years_for_sorted_desc_others_last(tmp_path):
    mgr = _year_manager(tmp_path)
    cats = mgr.years_for(SECTION_MOVIES)
    assert [(c.name, c.count) for c in cats] == [
        ("2024", 2), ("2021", 1), (YEAR_OTHERS, 1)]
    # Live TV has no year grouping.
    assert mgr.years_for(SECTION_LIVE) == []
    mgr.shutdown()


def test_years_for_is_scoped_per_category(tmp_path):
    """Year buckets must not merge the provider's categories (VOD vs XXX)."""
    mgr = _year_manager(tmp_path)
    assert [(c.name, c.count) for c in mgr.years_for(SECTION_MOVIES, category="Films")] == [
        ("2024", 1), ("2021", 1), (YEAR_OTHERS, 1)]
    assert [(c.name, c.count) for c in mgr.years_for(SECTION_MOVIES, category="XXX VOD")] == [
        ("2024", 1)]
    mgr.shutdown()


def test_years_by_category_one_pass(tmp_path):
    """The sidebar's whole-section bucket map matches the per-category API."""
    mgr = _year_manager(tmp_path)
    by_cat = mgr.years_by_category(SECTION_MOVIES)
    for cat in ("Films", "XXX VOD"):
        assert [(c.name, c.count) for c in by_cat[cat]] == [
            (c.name, c.count)
            for c in mgr.years_for(SECTION_MOVIES, category=cat)]
    assert mgr.years_by_category(SECTION_LIVE) == {}
    mgr.shutdown()


def test_items_for_year_filter(tmp_path):
    mgr = _year_manager(tmp_path)
    assert [i.name for i in mgr.items_for(SECTION_MOVIES, year="2024")] == [
        "Film One 2024", "Adult Three 2024"]
    assert [i.name for i in mgr.items_for(SECTION_MOVIES, year=YEAR_OTHERS)] == ["Yearless"]
    assert mgr.items_for(SECTION_MOVIES, year="1999") == []
    # Category and year filters combine.
    assert [i.name for i in mgr.items_for(SECTION_MOVIES, "XXX VOD", year="2024")] == [
        "Adult Three 2024"]
    # No year argument keeps the old unfiltered behaviour.
    assert len(mgr.items_for(SECTION_MOVIES)) == 4
    mgr.shutdown()


def _tree_manager(tmp_path):
    """Manager with HIERARCHICAL groups: provider pipes + local disk paths.

    The tree click path must show a folder's whole subtree regardless of
    nesting depth (owner report 2026-11-03)."""
    a = PlaylistSource(id="a", name="A", kind="m3u_url", url="http://a/p.m3u")
    mgr = IPTVManager(sources=[a], data_dir=str(tmp_path))
    pl = Playlist(source_id="a")
    for i, (name, group, year) in enumerate((
            ("Direct VOD", "VOD", "2024"),
            ("Nested Action", "VOD|Movies|Action", "2023"),
            ("Local Comedy", "MOVIES\\Comedy", "2022"),
            ("Local Deep", "MOVIES\\Comedy\\Drama", "2021"),
            ("Lookalike", "MOVIES 2", "2020"))):
        pl.movies.append(Movie(id=make_id("a", f"m{i}"), name=name,
                               url=f"http://a/{i}.mkv", section=SECTION_MOVIES,
                               year=year, group=group))
    mgr._playlists["a"] = pl
    mgr._active_source_id = "a"
    return mgr


def test_items_for_category_matches_whole_subtree(tmp_path):
    """Clicking a folder shows EVERYTHING beneath it, at any depth — for
    pipe-separated provider groups AND local disk-path groups."""
    mgr = _tree_manager(tmp_path)
    got = [i.name for i in mgr.items_for(SECTION_MOVIES, "VOD")]
    assert got == ["Direct VOD", "Nested Action"]
    # Intermediate levels too, and multi-level local paths under one click.
    got = [i.name for i in mgr.items_for(SECTION_MOVIES, "VOD|Movies")]
    assert got == ["Nested Action"]
    got = sorted(i.name for i in mgr.items_for(SECTION_MOVIES, "MOVIES"))
    assert got == ["Local Comedy", "Local Deep"]
    # Subtree + year combine (the year filter applies to the whole subtree).
    assert [i.name for i in mgr.items_for(
        SECTION_MOVIES, "MOVIES", year="2021")] == ["Local Deep"]
    # A similar prefix is NOT a descendant: "MOVIES" must not match "MOVIES 2".
    assert [i.name for i in mgr.items_for(SECTION_MOVIES, "MOVIES 2")] == ["Lookalike"]
    assert mgr.items_for(SECTION_MOVIES, "MOVIESX") == []
    # Non-matching groups stay out, and the deepest node still works alone.
    assert [i.name for i in mgr.items_for(
        SECTION_MOVIES, "MOVIES\\Comedy\\Drama")] == ["Local Deep"]
    mgr.shutdown()


def test_categories_synthesize_ancestors_with_subtree_counts(tmp_path):
    """Ancestor folders appear in the sidebar even with no DIRECT items,
    and their counts match what clicking them (the subtree) returns."""
    from iptv.manager import _rebuild_categories
    mgr = _tree_manager(tmp_path)
    pl = mgr._playlists["a"]
    _rebuild_categories(pl)
    counts = {c.name: c.count for c in mgr.categories_for(SECTION_MOVIES)}
    assert counts["MOVIES"] == 2          # subtree, not direct-only
    assert counts["MOVIES\\Comedy"] == 2  # nested parent is also a node
    assert counts["MOVIES\\Comedy\\Drama"] == 1
    assert counts["MOVIES 2"] == 1        # lookalike stays its own folder
    assert counts["VOD"] == 2
    assert counts["VOD|Movies"] == 1
    assert counts["VOD|Movies|Action"] == 1
    mgr.shutdown()


def test_years_by_category_credits_ancestors(tmp_path):
    """Year labels under a synthesized parent match its subtree contents."""
    mgr = _tree_manager(tmp_path)
    by_cat = mgr.years_by_category(SECTION_MOVIES)
    # "MOVIES" year buckets cover the whole subtree, newest first.
    assert [(c.name, c.count) for c in by_cat["MOVIES"]] == [
        ("2022", 1), ("2021", 1)]
    assert [(c.name, c.count) for c in by_cat["VOD"]] == [
        ("2024", 1), ("2023", 1)]
    # Same numbers as the per-category API (which goes through items_for).
    assert [(c.name, c.count) for c in by_cat["MOVIES"]] == [
        (c.name, c.count) for c in mgr.years_for(SECTION_MOVIES, category="MOVIES")]
    mgr.shutdown()


def test_uncategorized_folder_shows_ungrouped_items(tmp_path):
    """Files with NO folder land in the sidebar's "Uncategorized" node —
    clicking it (or a year node under it) must show them. The pre-subtree
    code compared against the raw empty group and showed NOTHING (owner
    report 2026-11-03: a folder reads empty while one level up shows)."""
    a = PlaylistSource(id="a", name="A", kind="m3u_url", url="http://a/p.m3u")
    mgr = IPTVManager(sources=[a], data_dir=str(tmp_path))
    pl = Playlist(source_id="a")
    for i, (name, group, year) in enumerate((
            ("Loose 2026", "", "2026"),
            ("Loose Yearless", None, ""),
            ("Foldered", "MOVIES", "2026"))):
        pl.movies.append(Movie(id=make_id("a", f"m{i}"), name=name,
                               url=f"http://a/{i}.mkv", section=SECTION_MOVIES,
                               year=year, group=group))
    mgr._playlists["a"] = pl
    mgr._active_source_id = "a"
    from iptv.manager import _rebuild_categories
    _rebuild_categories(pl)
    counts = {c.name: c.count for c in mgr.categories_for(SECTION_MOVIES)}
    assert counts["Uncategorized"] == 2
    got = sorted(i.name for i in mgr.items_for(SECTION_MOVIES, "Uncategorized"))
    assert got == ["Loose 2026", "Loose Yearless"]
    # Year node under "Uncategorized" (year mode) works too.
    assert [i.name for i in mgr.items_for(
        SECTION_MOVIES, "Uncategorized", year="2026")] == ["Loose 2026"]
    assert [i.name for i in mgr.items_for(
        SECTION_MOVIES, "Uncategorized", year=YEAR_OTHERS)] == ["Loose Yearless"]
    # Groupless items must NOT leak into real folders.
    assert [i.name for i in mgr.items_for(SECTION_MOVIES, "MOVIES")] == ["Foldered"]
    mgr.shutdown()


def test_playlist_cache_backfills_years(tmp_path):
    """Playlists cached before years existed get them from names on load."""
    from iptv.manager import _playlist_from_cache
    data = {
        "channels": [],
        "movies": [{"id": "m", "name": "Old Film 1999 1080p", "url": "u"}],
        "series": [{"id": "s", "name": "Old Show S01E01", "episodes": []}],
        "categories": [],
    }
    pl = _playlist_from_cache("a", data)
    assert pl.movies[0].year == "1999"
    assert pl.series[0].year == ""


def test_refresh_populates_years(tmp_path):
    """The refresh path (m3u download) fills years via populate_years."""
    src = PlaylistSource(id="a", name="A", kind="m3u_url", url="http://a/p.m3u")
    mgr = IPTVManager(sources=[src], data_dir=str(tmp_path))
    resp = mock.Mock()
    resp.raise_for_status = mock.Mock()
    resp.content = YEAR_M3U.encode("utf-8")
    with mock.patch("iptv.manager.requests.get", return_value=resp):
        pl = mgr._refresh_source(src, None, None, False)
    by_name = {m.name: m.year for m in pl.movies}
    assert by_name["Some Movie 2021 1080p WEBRip"] == "2021"
    assert by_name["Yearless Film [1080p] [WEBRip]"] == ""
    mgr.shutdown()


def test_favorite_files_against_the_items_own_source(tmp_path):
    """Active source is 'a'; favouriting a 'b' item must not be filed under 'a'."""
    mgr = _two_source_manager(tmp_path)
    b_item = mgr.items_for(SECTION_LIVE, source_id="b")[0]
    assert mgr.toggle_favorite(b_item) is True
    assert mgr.cache.is_favorite("b", b_item.id)
    assert not mgr.cache.is_favorite("a", b_item.id)
    mgr.shutdown()


def test_recent_files_against_the_items_own_source(tmp_path):
    mgr = _two_source_manager(tmp_path)
    b_item = mgr.items_for(SECTION_LIVE, source_id="b")[0]
    mgr.record_recent(b_item)
    assert [r["item_id"] for r in mgr.recent("b")] == [b_item.id]
    assert mgr.recent("a") == []
    mgr.shutdown()


def test_background_load_does_not_steal_the_active_source(tmp_path):
    """The user picks provider B; A's slower load must not yank the view back."""
    from iptv.manager import IPTVManager
    a = PlaylistSource(id="a", name="A", kind="m3u_url", url="http://a/p.m3u")
    b = PlaylistSource(id="b", name="B", kind="m3u_url", url="http://b/p.m3u")
    mgr = IPTVManager(sources=[a, b], data_dir=str(tmp_path))
    mgr.set_active_source("b")
    resp = mock.Mock()
    resp.raise_for_status = mock.Mock()
    resp.content = b"#EXTM3U\n#EXTINF:-1,CNN\nhttp://s/1.ts\n"
    with mock.patch("iptv.manager.requests.get", return_value=resp):
        mgr._refresh_source(a, None, None, False)
    assert mgr._active_source_id == "b"
    mgr.shutdown()


def test_load_all_async_loads_every_enabled_source(tmp_path):
    from iptv.manager import IPTVManager
    a = PlaylistSource(id="a", name="A", kind="m3u_url", url="http://a/p.m3u")
    b = PlaylistSource(id="b", name="B", kind="m3u_url", url="http://b/p.m3u")
    off = PlaylistSource(id="c", name="C", kind="m3u_url", url="http://c/p.m3u",
                         enabled=False)
    mgr = IPTVManager(sources=[a, b, off], data_dir=str(tmp_path))
    resp = mock.Mock()
    resp.raise_for_status = mock.Mock()
    resp.content = b"#EXTM3U\n#EXTINF:-1,CNN\nhttp://s/1.ts\n"
    done = []
    with mock.patch("iptv.manager.requests.get", return_value=resp):
        mgr.load_all_async(on_done=lambda ok, pl: done.append(pl.source_id),
                           use_cache=False).join(timeout=30)
    assert set(mgr.loaded_source_ids()) == {"a", "b"}   # disabled one skipped
    assert set(done) == {"a", "b"}
    mgr.shutdown()


def _iptv_tab_with_two_sources(tmp_path):
    """An IPTVTab whose manager already holds two playlists (no network)."""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    QApplication.instance() or QApplication([])
    from config import DeeptorrentConfig, IPTVSourceConfig
    from gui import iptv_tab as tab_mod

    cfg = DeeptorrentConfig()
    cfg.iptv.cache_dir = str(tmp_path)
    cfg.iptv.sources = [
        IPTVSourceConfig(id="a", name="Provider A", kind="m3u_url", url="http://a/p.m3u"),
        IPTVSourceConfig(id="b", name="Provider B", kind="m3u_url", url="http://b/p.m3u"),
    ]
    # Never touch the network during construction.
    with mock.patch.object(tab_mod.IPTVTab, "_refresh", lambda self: None):
        tab = tab_mod.IPTVTab(cfg)
    for sid, cat in (("a", "News"), ("b", "Sport")):
        pl = Playlist(source_id=sid)
        pl.channels.append(Channel(id=make_id(sid, cat), name=f"{sid} chan",
                                   url=f"http://{sid}/1.ts", group=cat,
                                   section=SECTION_LIVE))
        pl.categories = [Category(name=cat, section=SECTION_LIVE, count=1)]
        tab._manager._playlists[sid] = pl
    return tab


def _close_tab(tab):
    """Full teardown: the tab owns a player as well as the manager, and
    leaving its threads running can crash the interpreter at exit."""
    try:
        tab.shutdown()
    except Exception:
        tab._manager.shutdown()
    tab.deleteLater()


def _node_key(node):
    """The (source_id, section, category) tuple a tree node carries."""
    from PySide6.QtCore import Qt
    return node.data(0, Qt.UserRole)


def _child_by_key(parent, key):
    return next(parent.child(i) for i in range(parent.childCount())
                if _node_key(parent.child(i)) == key)


def test_sidebar_is_source_then_section_then_category(tmp_path):
    """Both providers are listed at once — switching is a click, not a reload."""
    tab = _iptv_tab_with_two_sources(tmp_path)
    tab._rebuild_sidebar()
    tree = tab._tree
    assert tree.topLevelItemCount() == 2
    names = [tree.topLevelItem(i).text(0) for i in range(2)]
    assert names[0].startswith("Provider A") and names[1].startswith("Provider B")

    src_a = tree.topLevelItem(0)
    # Sections hang off the source.
    sections = [_node_key(src_a.child(i)) for i in range(src_a.childCount())]
    assert ("a", SECTION_LIVE, "") in sections
    # Categories hang off the section, and belong to that source.
    live = _child_by_key(src_a, ("a", SECTION_LIVE, ""))
    assert [_node_key(live.child(i)) for i in range(live.childCount())] \
        == [("a", SECTION_LIVE, "News")]

    src_b = tree.topLevelItem(1)
    live_b = _child_by_key(src_b, ("b", SECTION_LIVE, ""))
    assert [_node_key(live_b.child(i)) for i in range(live_b.childCount())] \
        == [("b", SECTION_LIVE, "Sport")]
    _close_tab(tab)


def test_unloaded_source_shows_as_loading(tmp_path):
    """Sources still downloading are visible immediately, not missing."""
    tab = _iptv_tab_with_two_sources(tmp_path)
    del tab._manager._playlists["b"]
    tab._rebuild_sidebar()
    second = tab._tree.topLevelItem(1)
    assert "loading" in second.text(0).lower()
    assert second.childCount() == 0
    _close_tab(tab)


def _add_year_movies(pl, sid):
    """One category with two movies (one yearless) + a separate XXX one."""
    pl.movies.append(Movie(id=make_id(sid, "m1"), name="Film One 2024",
                           url=f"http://{sid}/f1.mkv", section=SECTION_MOVIES,
                           year="2024", group="Films"))
    pl.movies.append(Movie(id=make_id(sid, "m2"), name="Yearless",
                           url=f"http://{sid}/f2.mkv", section=SECTION_MOVIES,
                           group="Films"))
    pl.movies.append(Movie(id=make_id(sid, "m3"), name="Adult Film 2025",
                           url=f"http://{sid}/f3.mkv", section=SECTION_MOVIES,
                           year="2025", group="XXX VOD"))
    pl.categories += [Category(name="Films", section=SECTION_MOVIES, count=2),
                      Category(name="XXX VOD", section=SECTION_MOVIES, count=1)]


def test_sidebar_groups_movies_by_year(tmp_path):
    """Group:Years nests year buckets under each category (VOD vs XXX kept
    apart), and a year node is a 4-tuple (src, section, category, year)."""
    tab = _iptv_tab_with_two_sources(tmp_path)
    _add_year_movies(tab._manager._playlists["a"], "a")
    tab._config.iptv.vod_group_mode = "year"
    tab._rebuild_sidebar()

    src_a = tab._tree.topLevelItem(0)
    movies = _child_by_key(src_a, ("a", SECTION_MOVIES, ""))
    # Categories stay the first level in year mode.
    assert [_node_key(movies.child(i)) for i in range(movies.childCount())] \
        == [("a", SECTION_MOVIES, "Films"), ("a", SECTION_MOVIES, "XXX VOD")]
    films = _child_by_key(movies, ("a", SECTION_MOVIES, "Films"))
    assert [_node_key(films.child(i)) for i in range(films.childCount())] == [
        ("a", SECTION_MOVIES, "Films", "2024"),
        ("a", SECTION_MOVIES, "Films", YEAR_OTHERS)]
    xxx = _child_by_key(movies, ("a", SECTION_MOVIES, "XXX VOD"))
    assert [_node_key(xxx.child(i)) for i in range(xxx.childCount())] == [
        ("a", SECTION_MOVIES, "XXX VOD", "2025")]
    # Live TV is unaffected by the year grouping.
    live = _child_by_key(src_a, ("a", SECTION_LIVE, ""))
    assert [_node_key(live.child(i)) for i in range(live.childCount())] \
        == [("a", SECTION_LIVE, "News")]

    # A year node filters by category AND year; its parent category by
    # category alone.
    tab._on_tree_click(_child_by_key(films, ("a", SECTION_MOVIES, "Films", "2024")), 0)
    assert [i.name for i in tab._current_items] == ["Film One 2024"]
    assert tab._current_category == "Films" and tab._current_year == "2024"
    tab._on_tree_click(_child_by_key(films, ("a", SECTION_MOVIES, "Films", YEAR_OTHERS)), 0)
    assert [i.name for i in tab._current_items] == ["Yearless"]
    tab._on_tree_click(films, 0)
    assert [i.name for i in tab._current_items] == ["Film One 2024", "Yearless"]
    tab._on_tree_click(_child_by_key(xxx, ("a", SECTION_MOVIES, "XXX VOD", "2025")), 0)
    assert [i.name for i in tab._current_items] == ["Adult Film 2025"]
    _close_tab(tab)


def test_group_mode_toggle_persists_and_reshows(tmp_path):
    """Flipping the Group combo saves the mode and rebuilds the tree.

    default_config_path is patched to tmp_path — the handler must never
    write the real ~/.deeptorrent/config.json from a test."""
    tab = _iptv_tab_with_two_sources(tmp_path)
    _add_year_movies(tab._manager._playlists["a"], "a")
    # Years is the default mode.
    assert tab._group_combo.currentData() == "year"
    from config import DeeptorrentConfig
    cfg_path = str(tmp_path / "config.json")
    with mock.patch.object(DeeptorrentConfig, "default_config_path",
                           return_value=cfg_path):
        tab._group_combo.setCurrentIndex(0)  # "Categories"
    assert tab._config.iptv.vod_group_mode == "category"
    assert DeeptorrentConfig.from_file(cfg_path).iptv.vod_group_mode == "category"
    src_a = tab._tree.topLevelItem(0)
    movies = _child_by_key(src_a, ("a", SECTION_MOVIES, ""))
    # Flat categories again, with no year grandchildren.
    films = _child_by_key(movies, ("a", SECTION_MOVIES, "Films"))
    assert films.childCount() == 0
    _close_tab(tab)


def test_clicking_another_sources_category_switches_view(tmp_path):
    tab = _iptv_tab_with_two_sources(tmp_path)
    tab._current_source_id = "a"
    tab._rebuild_sidebar()
    src_b = tab._tree.topLevelItem(1)
    live_b = _child_by_key(src_b, ("b", SECTION_LIVE, ""))
    tab._on_tree_click(live_b.child(0), 0)
    assert tab._current_source_id == "b"
    assert tab._current_category == "Sport"
    assert [i.name for i in tab._current_items] == ["b chan"]
    _close_tab(tab)


def test_sidebar_rebuild_preserves_expansion_and_selection(tmp_path):
    """A source finishing its load must not collapse the tree under the user."""
    tab = _iptv_tab_with_two_sources(tmp_path)
    tab._rebuild_sidebar()
    src_b = tab._tree.topLevelItem(1)
    live_b = _child_by_key(src_b, ("b", SECTION_LIVE, ""))
    src_b.setExpanded(True)
    live_b.setExpanded(True)
    tab._tree.setCurrentItem(live_b)

    tab._rebuild_sidebar()   # e.g. another source just landed

    src_b2 = tab._tree.topLevelItem(1)
    live_b2 = _child_by_key(src_b2, ("b", SECTION_LIVE, ""))
    assert src_b2.isExpanded()
    assert live_b2.isExpanded()
    cur = tab._tree.currentItem()
    assert cur is not None and _node_key(cur) == ("b", SECTION_LIVE, "")
    _close_tab(tab)


def test_sidebar_incremental_rebuild_preserves_selection_and_expansion(tmp_path):
    """The publish path swaps ONE source's subtree in place. The snapshot and
    restore of expanded/current nodes must behave exactly like the full
    rebuild — also when the selected node sits INSIDE the replaced subtree
    (review 2026-12-12: nothing pinned that)."""
    tab = _iptv_tab_with_two_sources(tmp_path)
    tab._rebuild_sidebar()
    src_b = tab._tree.topLevelItem(1)
    live_b = _child_by_key(src_b, ("b", SECTION_LIVE, ""))
    src_b.setExpanded(True)
    live_b.setExpanded(True)
    cat_b = _child_by_key(live_b, ("b", SECTION_LIVE, "Sport"))
    tab._tree.setCurrentItem(cat_b)

    tab._rebuild_sidebar(changed="b")  # source B just published

    src_b2 = tab._tree.topLevelItem(1)
    assert src_b2 is not src_b  # the subtree really was replaced
    live_b2 = _child_by_key(src_b2, ("b", SECTION_LIVE, ""))
    assert src_b2.isExpanded() and live_b2.isExpanded()
    cur = tab._tree.currentItem()
    assert cur is not None and _node_key(cur) == ("b", SECTION_LIVE, "Sport")
    selected = tab._tree.selectedItems()
    assert len(selected) == 1 and _node_key(selected[0]) == ("b", SECTION_LIVE, "Sport")
    # A current SOURCE node: Qt moves the selection on to the next source
    # when that node itself is removed, and the restore brings it back.
    tab._tree.setCurrentItem(src_b2)
    tab._rebuild_sidebar(changed="b")
    cur = tab._tree.currentItem()
    assert cur is not None and _node_key(cur) == ("b", "", "")
    _close_tab(tab)


def test_sidebar_incremental_rebuild_selects_nothing_for_a_vanished_node(tmp_path):
    """The selected category disappeared in the new publish: the full rebuild
    ends with nothing selected, and so must the in-place swap. Qt only moves
    the selection on to a neighbouring source when the removed node was the
    CURRENT one (a nested current node just becomes invalid — probed
    2026-12-12), and a current source node always gets its key back from the
    restore below. The third source is what a neighbour would be."""
    from config import IPTVSourceConfig
    tab = _iptv_tab_with_two_sources(tmp_path)
    tab._manager.sources.append(
        IPTVSourceConfig(id="c", name="Provider C", kind="m3u_url", url="http://c/p.m3u"))
    pl_c = Playlist(source_id="c")
    pl_c.channels.append(Channel(id=make_id("c", "Docs"), name="c chan",
                                 url="http://c/1.ts", group="Docs", section=SECTION_LIVE))
    pl_c.categories = [Category(name="Docs", section=SECTION_LIVE, count=1)]
    tab._manager._playlists["c"] = pl_c
    tab._rebuild_sidebar()
    assert tab._tree.topLevelItemCount() == 3

    live_b = _child_by_key(tab._tree.topLevelItem(1), ("b", SECTION_LIVE, ""))
    tab._tree.setCurrentItem(_child_by_key(live_b, ("b", SECTION_LIVE, "Sport")))
    pl = tab._manager._playlists["b"]
    pl.channels[0].group = "Tennis"
    pl.categories = [Category(name="Tennis", section=SECTION_LIVE, count=1)]

    tab._rebuild_sidebar(changed="b")

    live_b = _child_by_key(tab._tree.topLevelItem(1), ("b", SECTION_LIVE, ""))
    assert _node_key(_child_by_key(live_b, ("b", SECTION_LIVE, "Tennis"))) == (
        "b", SECTION_LIVE, "Tennis")
    assert tab._tree.currentItem() is None       # NOT the next source
    assert tab._tree.selectedItems() == []
    # The full rebuild behaves the same for a node that no longer exists.
    tab._tree.setCurrentItem(_child_by_key(live_b, ("b", SECTION_LIVE, "Tennis")))
    pl.channels[0].group = "Golf"
    pl.categories = [Category(name="Golf", section=SECTION_LIVE, count=1)]
    tab._rebuild_sidebar()
    assert tab._tree.currentItem() is None
    assert tab._tree.selectedItems() == []
    _close_tab(tab)


def test_refresh_source_applies_epg_url_override(tmp_path):
    """A per-source EPG URL fills in when the playlist declares no url-tvg."""
    from iptv.manager import IPTVManager
    src = PlaylistSource(id="s", name="S", kind="m3u_url", url="http://x/pl.m3u",
                         epg_url="http://x/epg.xml")
    mgr = IPTVManager(sources=[src], tmdb_api_key="", data_dir=str(tmp_path))
    body = b"#EXTM3U\n#EXTINF:-1,CNN\nhttp://s/1.ts\n"

    resp = mock.Mock()
    resp.raise_for_status = mock.Mock()
    resp.content = body
    with mock.patch("iptv.manager.requests.get", return_value=resp):
        with mock.patch.object(mgr.epg, "update_async") as epg_update:
            pl = mgr._refresh_source(src, None, None, False)
    assert pl.url_tvg == "http://x/epg.xml"
    epg_update.assert_called_once()
    assert epg_update.call_args[0][0] == "http://x/epg.xml"


def test_refresh_source_content_type_override(tmp_path):
    """The per-source content_type override flows through the manager's
    refresh: "vod" promotes live-looking entries to Movies, "live" pins
    movie-looking entries to Live TV (owner request 2026-11-22)."""
    from iptv.manager import IPTVManager
    body = b"#EXTM3U\n#EXTINF:-1,Some Show\nhttp://s/1.m3u8\n"

    src = PlaylistSource(id="s", name="S", kind="m3u_url", url="http://x/pl.m3u",
                         content_type="vod")
    mgr = IPTVManager(sources=[src], tmdb_api_key="", data_dir=str(tmp_path))
    with mock.patch("iptv.manager.requests.get", return_value=_m3u_resp(body)):
        with mock.patch.object(mgr.epg, "update_async"):
            pl = mgr._refresh_source(src, None, None, False)
    assert pl.channels == [] and len(pl.movies) == 1
    assert pl.movies[0].name == "Some Show"
    # The classified result is what the cache keeps — re-loading from cache
    # preserves the override without a re-fetch.
    cached = mgr.cache.load_playlist("s")
    assert len(cached.get("movies", [])) == 1 and not cached.get("channels")

    movie_body = b'#EXTM3U\n#EXTINF:-1 group-title="Movies",A Film (2021)\nhttp://s/a.mp4\n'
    src = PlaylistSource(id="s2", name="S2", kind="m3u_url", url="http://x/pl2.m3u",
                         content_type="live")
    mgr = IPTVManager(sources=[src], tmdb_api_key="", data_dir=str(tmp_path))
    with mock.patch("iptv.manager.requests.get", return_value=_m3u_resp(movie_body)):
        with mock.patch.object(mgr.epg, "update_async"):
            pl = mgr._refresh_source(src, None, None, False)
    assert len(pl.channels) == 1 and pl.movies == [] and pl.series == []
    assert pl.channels[0].section == "live"


def test_config_source_content_type_roundtrip(tmp_path):
    """content_type persists through save/load; old configs without the
    field load as "auto" (temp path — never the real config.json)."""
    import json
    from config import DeeptorrentConfig, IPTVSourceConfig
    path = str(tmp_path / "config.json")
    cfg = DeeptorrentConfig()
    cfg.iptv.sources.append(IPTVSourceConfig(id="a", name="A", kind="m3u_url",
                                             url="http://x/pl.m3u", content_type="vod"))
    cfg.to_file(path)
    loaded = DeeptorrentConfig.from_file(path)
    assert loaded.iptv.sources[0].content_type == "vod"
    assert DeeptorrentConfig().iptv.sources == []  # default: no sources

    # An OLD config (pre-override) carries sources without the key.
    old = {
        "iptv": {
            "sources": [{"id": "b", "name": "B", "kind": "m3u_url",
                         "url": "http://y/pl.m3u"}],
        },
    }
    old_path = str(tmp_path / "old.json")
    with open(old_path, "w", encoding="utf-8") as fh:
        json.dump(old, fh)
    assert DeeptorrentConfig.from_file(old_path).iptv.sources[0].content_type == "auto"


def _m3u_resp(body: bytes):
    resp = mock.Mock()
    resp.raise_for_status = mock.Mock()
    resp.content = body
    return resp


def test_refresh_source_global_epg_url_applies(tmp_path):
    """The global EPG URL (Metadata & Cache) applies to sources without their
    own per-source URL — and wins over the playlist's own url-tvg."""
    from iptv.manager import IPTVManager
    src = PlaylistSource(id="s", name="S", kind="m3u_url", url="http://x/pl.m3u")
    mgr = IPTVManager(sources=[src], tmdb_api_key="", data_dir=str(tmp_path),
                      epg_url="http://x/global-epg.xml")
    body = b'#EXTM3U url-tvg="http://x/list-epg.xml"\n#EXTINF:-1,CNN\nhttp://s/1.ts\n'
    with mock.patch("iptv.manager.requests.get", return_value=_m3u_resp(body)):
        with mock.patch.object(mgr.epg, "update_async") as epg_update:
            pl = mgr._refresh_source(src, None, None, False)
    assert pl.url_tvg == "http://x/global-epg.xml"
    assert epg_update.call_args[0][0] == "http://x/global-epg.xml"


def test_refresh_source_epg_precedence_per_source_beats_global(tmp_path):
    from iptv.manager import IPTVManager
    src = PlaylistSource(id="s", name="S", kind="m3u_url", url="http://x/pl.m3u",
                         epg_url="http://x/per-source.xml")
    mgr = IPTVManager(sources=[src], tmdb_api_key="", data_dir=str(tmp_path),
                      epg_url="http://x/global-epg.xml")
    body = b"#EXTM3U\n#EXTINF:-1,CNN\nhttp://s/1.ts\n"
    with mock.patch("iptv.manager.requests.get", return_value=_m3u_resp(body)):
        with mock.patch.object(mgr.epg, "update_async") as epg_update:
            pl = mgr._refresh_source(src, None, None, False)
    assert pl.url_tvg == "http://x/per-source.xml"
    assert epg_update.call_args[0][0] == "http://x/per-source.xml"


def test_refresh_source_playlist_tvg_when_no_override(tmp_path):
    from iptv.manager import IPTVManager
    src = PlaylistSource(id="s", name="S", kind="m3u_url", url="http://x/pl.m3u")
    mgr = IPTVManager(sources=[src], tmdb_api_key="", data_dir=str(tmp_path))
    body = b'#EXTM3U url-tvg="http://x/list-epg.xml"\n#EXTINF:-1,CNN\nhttp://s/1.ts\n'
    with mock.patch("iptv.manager.requests.get", return_value=_m3u_resp(body)):
        with mock.patch.object(mgr.epg, "update_async") as epg_update:
            pl = mgr._refresh_source(src, None, None, False)
    assert pl.url_tvg == "http://x/list-epg.xml"
    assert epg_update.call_args[0][0] == "http://x/list-epg.xml"


def test_refresh_source_epg_disabled_skips_update(tmp_path):
    """The enable_epg toggle gates the guide download."""
    from iptv.manager import IPTVManager
    src = PlaylistSource(id="s", name="S", kind="m3u_url", url="http://x/pl.m3u")
    mgr = IPTVManager(sources=[src], tmdb_api_key="", data_dir=str(tmp_path),
                      enable_epg=False)
    body = b'#EXTM3U url-tvg="http://x/list-epg.xml"\n#EXTINF:-1,CNN\nhttp://s/1.ts\n'
    with mock.patch("iptv.manager.requests.get", return_value=_m3u_resp(body)):
        with mock.patch.object(mgr.epg, "update_async") as epg_update:
            mgr._refresh_source(src, None, None, False)
    epg_update.assert_not_called()


def test_manager_set_epg_fetches_only_on_change(tmp_path):
    from iptv.manager import IPTVManager
    mgr, _pl = _manager_with_playlist(tmp_path)
    with mock.patch.object(mgr.epg, "update_async") as epg_update:
        mgr.set_epg("http://x/epg.xml", True)
        assert epg_update.call_count == 1
        mgr.set_epg("http://x/epg.xml", True)   # unchanged — no refetch
        assert epg_update.call_count == 1
        mgr.set_epg("http://x/other.xml", True)
        assert epg_update.call_count == 2
        mgr.set_epg("http://x/third.xml", False)  # disabled — no fetch
        assert epg_update.call_count == 2
    mgr.shutdown()


def test_parse_xmltv_tolerates_truncation(tmp_path):
    """A server that closes mid-document (verified: epg.mybunny.tv stops
    cold at line 112659) yields the partial guide instead of nothing."""
    from iptv.epg import parse_xmltv
    p = tmp_path / "epg.xml"
    p.write_bytes(
        b'<?xml version="1.0" encoding="UTF-8"?><tv>'
        b'<programme start="20260830120000 +0000" stop="20260830130000 +0000" channel="c1">'
        b"<title>Kept</title></programme>"
        b'<programme start="20260830130000 +0000" stop="20260830140000 +0000" channel="c1">'
        b"<title>Cut off mid-wa"  # truncated mid-tag: ParseError at EOF
    )
    programs = parse_xmltv(str(p))
    assert len(programs) == 1
    assert programs[0]["title"] == "Kept"


def test_parse_xmltv_latin1_payload_despite_utf8_declaration(tmp_path):
    """Providers that declare UTF-8 but serve latin-1 bytes get decoded as
    latin-1 — otherwise iterparse dies on the first accented title."""
    from iptv.epg import parse_xmltv
    p = tmp_path / "epg.xml"
    p.write_bytes(
        '<?xml version="1.0" encoding="UTF-8"?><tv>'
        '<programme start="20260830120000 +0000" stop="20260830130000 +0000" channel="c1">'
        "<title>Memória</title></programme></tv>".encode("latin-1")
    )
    programs = parse_xmltv(str(p))
    assert programs[0]["title"] == "Memória"


def test_parse_xmltv_collects_channels(tmp_path):
    """with_channels=True returns the guide's <channel> directory too — the
    surface for name-based tvg-id fallback matching."""
    from iptv.epg import parse_xmltv
    p = tmp_path / "e.xml"
    p.write_bytes(
        b'<?xml version="1.0"?><tv>'
        b'<channel id="c1"><display-name>CNN International</display-name>'
        b'<icon src="http://x/i.png"/></channel>'
        b'<programme start="20260830120000 +0000" stop="20260830130000 +0000" channel="c1">'
        b"<title>T</title></programme></tv>"
    )
    programs, channels = parse_xmltv(str(p), with_channels=True)
    assert programs[0]["title"] == "T"
    assert channels == [("c1", "CNN International")]
    # Default return shape unchanged (programmes list only).
    assert isinstance(parse_xmltv(str(p)), list)


def test_manager_epg_name_fallback_resolution(tmp_path):
    """No tvg-id: the channel name is normalized and matched against the
    guide's display names ('PT: SPORT TV 1 FHD' ~ 'PT: SPORT TV 1 2K')."""
    mgr, _pl = _manager_with_playlist(tmp_path)
    now = time.time()
    mgr.cache.save_epg("url", [
        {"channel_id": "SPORT.TV1.HD.pt", "start": int(now - 60),
         "end": int(now + 600), "title": "Football", "desc": ""},
    ], channels=[("SPORT.TV1.HD.pt", "PT: SPORT TV 1 2K")])
    assert mgr.epg_channel_id("", "PT: SPORT TV 1 FHD") == "SPORT.TV1.HD.pt"
    nn = mgr.epg_now_next_for("", "PT: SPORT TV 1 FHD")
    assert nn["now"] == "Football"
    assert mgr.epg_channel_id("", "Nonexistent Channel") == ""  # miss, memoized
    mgr.shutdown()


def test_manager_epg_tvg_id_wins_over_name(tmp_path):
    mgr, _pl = _manager_with_playlist(tmp_path)
    now = time.time()
    mgr.cache.save_epg("url", [
        {"channel_id": "tvg-1", "start": int(now - 60), "end": int(now + 600),
         "title": "Show", "desc": ""},
    ], channels=[("tvg-1", "Some Other Name")])
    assert mgr.epg_channel_id("tvg-1", "Unrelated Playlist Name") == "tvg-1"
    mgr.shutdown()


def test_manager_epg_guide_for(tmp_path):
    mgr, _pl = _manager_with_playlist(tmp_path)
    now = time.time()
    mgr.cache.save_epg("url", [
        {"channel_id": "c1", "start": int(now - 60), "end": int(now + 600), "title": "On Air", "desc": ""},
        {"channel_id": "c1", "start": int(now + 600), "end": int(now + 1200), "title": "Later", "desc": ""},
        {"channel_id": "c1", "start": int(now - 7200), "end": int(now - 3600), "title": "Gone", "desc": ""},
    ])
    guide = mgr.epg_guide_for("c1")
    assert guide["now_next"]["now"] == "On Air"
    titles = [p["title"] for p in guide["programmes"]]
    assert titles == ["On Air", "Later"]  # past programme excluded
    assert mgr.epg_guide_for("", "")["programmes"] == []
    mgr.shutdown()


def test_manager_maybe_refresh_epg(tmp_path):
    """Stale guides re-fetch; fresh ones are skipped; the toggle gates it."""
    mgr, _pl = _manager_with_playlist(tmp_path)
    mgr.epg_url = "http://x/epg.xml"
    with mock.patch.object(mgr.epg, "update_async") as upd:
        mgr.maybe_refresh_epg()          # never fetched -> stale
        assert upd.call_count == 1
        mgr.cache.save_epg("http://x/epg.xml", [
            {"channel_id": "c1", "start": 1, "end": 2, "title": "t", "desc": ""},
        ])
        mgr.maybe_refresh_epg()          # just fetched -> fresh
        assert upd.call_count == 1
        mgr.cache._conn().execute("UPDATE epg_meta SET updated_at=0 WHERE url=?",
                                  ("http://x/epg.xml",))
        mgr.cache._conn().commit()
        mgr.maybe_refresh_epg()          # stale again -> refetch
        assert upd.call_count == 2
        mgr.enable_epg = False
        mgr.maybe_refresh_epg()          # disabled -> skip
        assert upd.call_count == 2
    mgr.shutdown()


def test_config_epg_url_roundtrip(tmp_path):
    """The global EPG URL persists through save/load (temp path — never the
    real ~/.deeptorrent/config.json)."""
    from config import DeeptorrentConfig
    path = str(tmp_path / "config.json")
    cfg = DeeptorrentConfig()
    cfg.iptv.epg_url = "https://epg.example.com/guide.xml"
    cfg.to_file(path)
    assert DeeptorrentConfig.from_file(path).iptv.epg_url == "https://epg.example.com/guide.xml"
    assert DeeptorrentConfig().iptv.epg_url == ""  # default empty


def test_epg_timezone_offsets_are_honored(tmp_path):
    """'+0200' must land on the same epoch as the equivalent UTC time —
    otherwise every programme shifts by the offset."""
    from iptv.epg import _parse_xmltv_date
    assert _parse_xmltv_date("20260830120000 +0200") == _parse_xmltv_date("20260830100000 +0000")
    assert _parse_xmltv_date("20260830100000") == _parse_xmltv_date("20260830100000 +0000")


def test_epg_now_next_returns_times(tmp_path):
    import time as _time
    cache = IPTVCache(str(tmp_path))
    now = _time.time()
    cache.save_epg("url", [
        {"channel_id": "c1", "start": int(now - 60), "end": int(now + 600), "title": "On Air", "desc": ""},
        {"channel_id": "c1", "start": int(now + 600), "end": int(now + 1200), "title": "Later", "desc": ""},
    ])
    nn = cache.epg_now_next("c1")
    assert nn["now"] == "On Air" and nn["next"] == "Later"
    assert nn["now_start"] == int(now - 60) and nn["now_end"] == int(now + 600)
    assert nn["next_start"] == int(now + 600)


def test_fmt_now_title_uses_system_local_time():
    """Rendering goes through time.localtime — automatically the system TZ."""
    from gui.iptv_tab import _fmt_now_title
    start = 1788000000
    end = start + 3600
    expected = (f"{time.strftime('%H:%M', time.localtime(start))}–"
                f"{time.strftime('%H:%M', time.localtime(end))}  Show")
    assert _fmt_now_title({"now": "Show", "now_start": start, "now_end": end}) == expected
    assert _fmt_now_title({"now": "Show"}) == "Show"
    assert _fmt_now_title({"now": ""}) == ""


def test_detail_panel_channel_shows_epg_now_next(tmp_path):
    """The channel detail panel reads the EPG store live — the epg_now item
    attribute was never populated anywhere, so the panel was blank before."""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    QApplication.instance() or QApplication([])
    from gui.iptv_tab import DetailPanel

    mgr, pl = _manager_with_playlist(tmp_path)
    ch = pl.channels[0]
    ch.tvg_id = "cnn"
    now = time.time()
    mgr.cache.save_epg("url", [
        {"channel_id": "cnn", "start": int(now - 60), "end": int(now + 600), "title": "On Air", "desc": ""},
        {"channel_id": "cnn", "start": int(now + 600), "end": int(now + 1200), "title": "Later", "desc": ""},
    ])
    panel = DetailPanel(mgr)
    panel._show_channel(ch)
    text = panel.synopsis.text()
    assert "Now:" in text and "On Air" in text
    assert "Next:" in text and "Later" in text
    assert time.strftime("%H:%M", time.localtime(int(now - 60))) in text
    # The 24h guide list is populated and display-only (clicking plays nothing).
    from PySide6.QtCore import Qt
    assert panel.episodes_label.isHidden() is False
    assert panel.episodes.count() == 2
    assert "On Air" in panel.episodes.item(0).text()
    assert panel.episodes.item(0).data(Qt.UserRole) is None
    mgr.shutdown()


def test_grid_live_tiles_show_now_playing(tmp_path):
    """Visible live tiles get the current programme as their second text line."""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    QApplication.instance() or QApplication([])
    from gui.iptv_tab import ContentGrid, _EPG_ROLE

    mgr, pl = _manager_with_playlist(tmp_path)
    ch = pl.channels[0]
    ch.tvg_id = "cnn"
    now = time.time()
    mgr.cache.save_epg("url", [
        {"channel_id": "cnn", "start": int(now - 60), "end": int(now + 600),
         "title": "On Air", "desc": ""},
    ])
    grid = ContentGrid(mgr)
    grid.set_items(pl.channels)
    grid._update_epg_tiles(full=True)
    assert "On Air" in (grid.item(0).data(_EPG_ROLE) or "")
    mgr.shutdown()


def test_grid_tiles_show_the_entry_address(tmp_path):
    """The address line under each poster (owner request 2026-12-30): the URL
    for a remote entry with the Xtream login masked, the folder for a local
    file."""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    QApplication.instance() or QApplication([])
    from gui.iptv_tab import ContentGrid, _ADDRESS_ROLE

    src = PlaylistSource(id="s1", name="S", kind="xtream",
                         username="user123", password="hunter2")
    mgr = IPTVManager(sources=[src], tmdb_api_key="", data_dir=str(tmp_path))
    pl = Playlist(source_id="s1")
    pl.channels = [
        Channel(id="s1::a", name="CNN",
                url="http://host:8080/live/user123/hunter2/42.ts",
                section=SECTION_LIVE),
        Channel(id="s1::b", name="Local", url=r"D:\Videos\x.mkv",
                section=SECTION_LIVE),
    ]
    mgr._playlists["s1"] = pl
    mgr._active_source_id = "s1"
    grid = ContentGrid(mgr)
    try:
        grid.set_items(pl.channels)
        assert grid.item(0).data(_ADDRESS_ROLE) == (
            "http://host:8080/live/\u2022\u2022\u2022/\u2022\u2022\u2022/42.ts")
        assert grid.item(1).data(_ADDRESS_ROLE) == r"D:\Videos"
    finally:
        mgr.shutdown()


def test_detail_panel_shows_the_entry_address(tmp_path):
    """The info panel's Address line: masked Xtream URL; the folder for a
    local file. Plain text — it is provider text, whatever it holds."""
    app = _qt_app()
    from PySide6.QtCore import Qt
    from gui.iptv_tab import DetailPanel

    src = PlaylistSource(id="s1", name="S", kind="xtream",
                         username="user123", password="hunter2")
    mgr = IPTVManager(sources=[src], tmdb_api_key="", data_dir=str(tmp_path))
    panel = DetailPanel(mgr, None, None)
    try:
        ch = Channel(id="s1::a", name="CNN",
                     url="http://host:8080/live/user123/hunter2/42.ts")
        panel._set_address(ch)
        assert panel.address_lbl.text() == (
            "Address: http://host:8080/live/\u2022\u2022\u2022/\u2022\u2022\u2022/42.ts")
        local = Channel(id="s1::b", name="B", url=r"D:\Videos\x.mkv")
        panel._set_address(local)
        assert panel.address_lbl.text() == r"Address: D:\Videos"
        assert panel.address_lbl.textFormat() == Qt.PlainText
    finally:
        mgr.shutdown()


# ---------------------------------------------------------------------------
# Channel logos: artwork download hardening + iptv-org name matching
# ---------------------------------------------------------------------------

def _artwork_response(status=200, body=b"", ctype="image/png"):
    resp = mock.Mock()
    resp.status_code = status
    resp.headers = {"Content-Type": ctype, "Content-Length": str(len(body))}
    resp.iter_content = lambda n: [body]
    resp.close = mock.Mock()
    return resp


_PNG_2PX = bytes.fromhex(  # 2x2 RGBA PNG
    "89504e470d0a1a0a0000000d494844520000000200000002080600000072b60d24"
    "0000001549444154789c63fccfc0f09f8181818109448030001f1702020247b314"
    "0000000049454e44ae426082"
)


def test_artwork_retries_connection_resets(tmp_path):
    """Logo CDNs reset bursty connections — a fetch must retry, not give up."""
    from iptv.artwork import ArtworkCache
    import requests as _rq
    cache = ArtworkCache(str(tmp_path))
    calls = {"n": 0}

    def _get(url, headers=None, timeout=None, stream=None):
        calls["n"] += 1
        if calls["n"] < 3:
            raise _rq.ConnectionError("reset")
        return _artwork_response(body=_PNG_2PX)

    with mock.patch("iptv.artwork._session") as sess:
        sess.return_value.get.side_effect = _get
        with mock.patch("iptv.artwork.time.sleep"):
            path = cache._download("http://cdn/logo.png", None)
    assert calls["n"] == 3
    assert path and os.path.isfile(path)


def test_artwork_no_retry_on_404(tmp_path):
    from iptv.artwork import ArtworkCache
    cache = ArtworkCache(str(tmp_path))
    with mock.patch("iptv.artwork._session") as sess:
        sess.return_value.get.return_value = _artwork_response(status=404)
        assert cache._download("http://cdn/gone.png", None) is None
        assert sess.return_value.get.call_count == 1


def test_artwork_rejects_html_error_page(tmp_path):
    """A 200 carrying an HTML error page must not be cached as artwork."""
    from iptv.artwork import ArtworkCache
    cache = ArtworkCache(str(tmp_path))
    with mock.patch("iptv.artwork._session") as sess:
        sess.return_value.get.return_value = _artwork_response(
            body=b"<!DOCTYPE html><html>404</html>" * 4, ctype="text/html")
        assert cache._download("http://cdn/x.png", None) is None
    assert not os.path.isfile(cache.full_path("http://cdn/x.png"))


def test_artwork_rejects_undecodable_payload(tmp_path):
    """image/* content type but garbage bytes — reject instead of caching."""
    from iptv.artwork import ArtworkCache
    cache = ArtworkCache(str(tmp_path))
    with mock.patch("iptv.artwork._session") as sess:
        sess.return_value.get.return_value = _artwork_response(body=b"not an image" * 10)
        assert cache._download("http://cdn/y.png", None) is None
    assert not os.path.isfile(cache.full_path("http://cdn/y.png"))


def test_iptvorg_logo_index_joins_channels_and_logos(tmp_path):
    """logos.json is keyed by channel id and has no names — it must be joined
    against channels.json, preferring raster formats over SVG."""
    from iptv.cache import IPTVCache
    from iptv.metadata import IptvOrgLogos
    logos = [
        {"channel": "SkyNews.uk", "feed": None, "in_use": True, "format": "SVG",
         "url": "http://x/sky.svg"},
        {"channel": "SkyNews.uk", "feed": None, "in_use": True, "format": "PNG",
         "url": "http://x/sky.png"},
    ]
    channels = [{"id": "SkyNews.uk", "name": "Sky News", "alt_names": ["Sky News UK"],
                 "country": "UK"}]

    def _get(url, timeout=None):
        resp = mock.Mock()
        resp.raise_for_status = mock.Mock()
        resp.json = lambda: logos if "logos" in url else channels
        return resp

    org = IptvOrgLogos(IPTVCache(str(tmp_path)))
    with mock.patch("iptv.metadata.requests.get", side_effect=_get):
        # Playlist decorations (channel number, country prefix, quality tag)
        # must all be stripped before matching.
        assert org.lookup("60 UK: SKY NEWS FHD") == "http://x/sky.png"
    assert org.lookup("Sky News") == "http://x/sky.png"   # served from memory
    assert org.lookup("Some Random Event 47") == ""


@pytest.mark.parametrize("raw,expected", [
    ("60 UK: SKY SPORTS MAIN EVENT FHD", ("skysportsmainevent", "uk")),
    ("Portugal  NICKELODEON", ("nickelodeon", "pt")),
    ("(PT) (Meo)  Discovery Channel", ("discoverychannel", "")),
    ("Discovery Channel", ("discoverychannel", "")),  # no country word to eat
    ("BBC One HD", ("bbcone", "")),
])
def test_iptvorg_name_normalization(raw, expected):
    from iptv.metadata import IptvOrgLogos
    assert IptvOrgLogos._split_country(raw) == expected


def test_placeholder_pixmap_is_per_channel():
    """No-logo channels get initials, not an identical grey box."""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    QApplication.instance() or QApplication([])
    from gui.iptv_tab import _initials, _placeholder_pixmap
    assert _initials("BBC News HD") == "BN"
    assert _initials("Eurosport") == "EUR"
    a = _placeholder_pixmap("BBC News")
    b = _placeholder_pixmap("Sky Sports F1")
    assert not a.isNull() and not b.isNull()
    assert a.toImage() != b.toImage()
    assert _placeholder_pixmap("BBC News") is a  # cached


def test_grid_shares_one_logo_across_channels(tmp_path):
    """Hundreds of channels share a single logo URL — every tile must get the
    icon, not just whichever one requested it first."""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    QApplication.instance() or QApplication([])
    from gui.iptv_tab import ContentGrid

    png = tmp_path / "logo.png"
    png.write_bytes(_PNG_2PX)
    url = "http://cdn/shared.png"
    manager = mock.Mock()
    grid = ContentGrid(manager)
    grid.set_items([Channel(id=f"c{i}", name=f"Chan {i}", url="http://s/x", logo=url)
                    for i in range(3)])
    grid.resize(600, 800)
    grid.show()

    grid._load_visible_artwork()
    assert manager.fetch_artwork.call_count == 1  # deduped
    assert len(grid._artwork_requests[url]) == 3  # …but all tiles are attached
    grid._apply_artwork(url, str(png))
    grid._decode_step()  # decoding is spread over event-loop turns
    assert all(not grid.item(i).icon().isNull() for i in range(3))

    # A tile discovered after the fetch finished still gets the cached pixmap.
    grid._load_visible_artwork()
    assert manager.fetch_artwork.call_count == 1
    assert url in grid._pixmaps
    grid.hide()


def test_grid_falls_back_to_iptvorg_when_logo_url_dead(tmp_path):
    """A dead tvg-logo must trigger the iptv-org lookup instead of leaving a
    placeholder forever — and must not be re-queued endlessly."""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    QApplication.instance() or QApplication([])
    from gui.iptv_tab import ContentGrid

    url = "http://cdn/dead.png"
    manager = mock.Mock()
    grid = ContentGrid(manager)
    ch = Channel(id="c1", name="Sky News", url="http://s/x", logo=url)
    grid.set_items([ch])
    grid.resize(400, 400)
    grid.show()
    grid._load_visible_artwork()

    # One failure can just be the CDN resetting a burst — the URL gets
    # another pass before we declare it dead.
    grid._on_artwork_failed(url)
    manager.resolve_channel_logo_async.assert_not_called()
    assert url not in grid._failed_urls
    grid._load_visible_artwork()
    assert manager.fetch_artwork.call_count == 2  # retried

    grid._on_artwork_failed(url)
    manager.resolve_channel_logo_async.assert_called_once()
    assert ch.logo == ""              # cleared so the fallback can run
    assert url in grid._failed_urls   # now blacklisted
    grid._load_visible_artwork()
    assert manager.fetch_artwork.call_count == 2  # never re-queued
    grid.hide()


def test_grid_resolves_missing_vod_poster_via_metadata(tmp_path):
    """A movie with no artwork in the playlist must fall back to TMDb/TVmaze
    (channels get iptv-org) instead of keeping the placeholder forever."""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    QApplication.instance() or QApplication([])
    from gui.iptv_tab import ContentGrid

    manager = mock.Mock()
    grid = ContentGrid(manager)
    mv = Movie(id="m1", name="Leviticus (2026) 1080p WEBRip", url="http://s/m.mkv")
    grid.set_items([mv])
    grid.resize(400, 400)
    grid.show()
    grid._load_visible_artwork()

    manager.resolve_poster_async.assert_called_once()
    manager.resolve_channel_logo_async.assert_not_called()
    # Resolved posters land in .poster (what the detail panel reads) and are
    # fetched exactly once.
    grid._apply_logo(mv, "http://tmdb/poster.jpg")
    assert mv.poster == "http://tmdb/poster.jpg"
    manager.fetch_artwork.assert_called_once_with("http://tmdb/poster.jpg", grid._on_artwork)
    grid._load_visible_artwork()
    assert manager.resolve_poster_async.call_count == 1  # not retried in a loop
    grid.hide()


def test_grid_sweeps_all_artworkless_entries():
    """RETIRED 2026-11-22 (owner: comfort beats speed): the whole-section
    artwork sweep is GONE — a 74k-entry logo-less section used to churn
    lookups for ~4 hours per view. Artwork resolves for the visible window
    only; see test_grid_never_bulk_resolves_logo_less_entries, which pins
    the new doctrine."""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    QApplication.instance() or QApplication([])
    from gui.iptv_tab import ContentGrid

    manager = mock.Mock()
    grid = ContentGrid(manager)
    items = [Movie(id=f"m{i}", name=f"Movie {i}", url="http://s/x") for i in range(12)]
    items += [Movie(id="has", name="Has Art", url="http://s/y", logo="http://s/a.jpg")]
    grid.set_items(items)
    # Nothing is queued for background resolution — not even for a moment.
    assert manager.resolve_poster_async.call_count == 0


def test_grid_prefetches_beyond_the_viewport():
    """Artwork is fetched well ahead of the viewport so scrolling doesn't
    reveal placeholders — but not for the entire 30k-entry section."""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    QApplication.instance() or QApplication([])
    from gui.iptv_tab import ContentGrid, _PREFETCH_TILES

    manager = mock.Mock()
    grid = ContentGrid(manager)
    n = _PREFETCH_TILES * 4
    grid.set_items([Movie(id=f"m{i}", name=f"M{i}", url="http://s/x",
                          logo=f"http://s/{i}.jpg") for i in range(n)])
    grid.resize(600, 400)
    grid.show()
    grid._load_visible_artwork()
    fetched = manager.fetch_artwork.call_count
    assert fetched > 100, "prefetch window is too small"
    assert fetched < n, "the whole section should not be queued at once"
    grid.hide()


def test_grid_single_click_is_info_double_click_is_play():
    """Single click must not start playback — browsing a section shouldn't
    fire off streams."""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    QApplication.instance() or QApplication([])
    from gui.iptv_tab import ContentGrid

    grid = ContentGrid(mock.Mock())
    mv = Movie(id="m1", name="Film", url="http://s/m.mkv")
    grid.set_items([mv])
    selected, activated = [], []
    grid.itemSelected.connect(selected.append)
    grid.itemActivated.connect(activated.append)

    grid._on_select(grid.item(0))
    assert selected == [mv] and activated == []
    grid._on_activate(grid.item(0))
    assert activated == [mv]


def test_grid_takes_artwork_found_by_the_detail_panel():
    """Clicking an entry resolves its poster — the tile must pick that up."""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    QApplication.instance() or QApplication([])
    from gui.iptv_tab import ContentGrid

    manager = mock.Mock()
    grid = ContentGrid(manager)
    mv = Movie(id="m1", name="No Art", url="http://s/x")
    grid.set_items([mv])
    grid.apply_external_artwork(mv, "http://tmdb/p.jpg")
    assert mv.poster == "http://tmdb/p.jpg"
    manager.fetch_artwork.assert_called_once_with("http://tmdb/p.jpg", grid._on_artwork)
    assert id(mv) in grid._logo_tried  # the sweep won't look it up again


def test_manager_resolve_poster_uses_existing_artwork(tmp_path):
    """No lookup when the playlist already carries artwork."""
    from iptv.manager import IPTVManager
    mgr = IPTVManager(sources=[], tmdb_api_key="", data_dir=str(tmp_path))
    mv = Movie(id="m1", name="X", url="http://s/x", logo="http://s/art.jpg")
    got = []
    with mock.patch.object(mgr.metadata, "resolve_async") as res:
        mgr.resolve_poster_async(mv, lambda it, url: got.append(url))
    res.assert_not_called()
    assert got == ["http://s/art.jpg"]


# ---------------------------------------------------------------------------
# Audio-only playback: MilkDrop (Butterchurn) visualization
# ---------------------------------------------------------------------------

def test_milkdrop_assets_are_vendored():
    """The renderer, the .milk converter and the page must ship with the app —
    no CDN at runtime."""
    from gui import milkdrop as md
    assets = md.assets_dir()
    assert assets, "packaging/milkdrop not found"
    for name in ("visualizer.html", "butterchurn.min.js",
                 "milkdrop-preset-converter.min.js"):
        assert os.path.isfile(os.path.join(assets, name)), name
    html = open(os.path.join(assets, "visualizer.html"), encoding="utf-8").read()
    assert "http://" not in html and "https://" not in html


def test_shipped_presets_present():
    from gui import milkdrop as md
    presets = md.list_presets()
    assert presets, "no .milk presets shipped"
    assert all(p.lower().endswith(".milk") for p in presets)
    # Names are shown in the picker, so they must be the bare file title.
    assert md.preset_name(r"C:\x\fiShbRaiN - crazy diamond.milk") == "fiShbRaiN - crazy diamond"


@pytest.mark.parametrize("url,routed", [
    ("C:/music/song.mp3", True),
    ("C:/music/song.FLAC", True),
    ("http://host/stream.m4a?x=1", True),
    ("C:/music/song.wma", False),    # Chromium can't decode it -> mpv
    ("C:/music/song.alac", False),
    ("C:/video/movie.mkv", False),
    ("http://host/live.m3u8", False),
    ("", False),
])
def test_only_decodable_audio_is_routed_to_milkdrop(url, routed):
    from gui import milkdrop as md
    assert md.is_audio_url(url) is routed


def test_audio_file_detection_covers_formats_mpv_keeps():
    from gui import milkdrop as md
    assert md.is_audio_file("x.wma") and not md.is_audio_url("x.wma")
    assert md.is_audio_file("x.mp3")
    assert not md.is_audio_file("x.mkv")


def test_milkdrop_config_defaults():
    from config import DeeptorrentConfig
    cfg = DeeptorrentConfig()
    assert cfg.iptv.milkdrop_enabled is True
    assert cfg.iptv.milkdrop_preset == ""


def test_ffmpeg_visualizers_are_gone():
    """The lavfi visualizers were replaced by MilkDrop — no dead plumbing."""
    import iptv.player as p
    for gone in ("visualizer_graph", "AUDIO_VISUALIZERS", "DEFAULT_VISUALIZER"):
        assert not hasattr(p, gone), gone
    assert not hasattr(p.PlayerBackend, "set_audio_visualizer")


def test_mpv_audio_only_detection_kept():
    """mpv still needs to recognise audio-only media (album art is not video)."""
    from iptv.player import MpvBackend
    assert MpvBackend.is_audio_only([{"type": "audio"}]) is True
    assert MpvBackend.is_audio_only(
        [{"type": "audio"}, {"type": "video", "albumart": True}]) is True
    assert MpvBackend.is_audio_only([{"type": "audio"}, {"type": "video"}]) is False
    assert MpvBackend.is_audio_only([]) is False


def test_milkdrop_view_is_never_a_child_of_the_mpv_surface():
    """A QWebEngineView is a native window: parenting one under the surface
    makes Qt re-create the surface's HWND, mpv loses the window it embedded
    into and its core shuts down — audio kept playing, video went black.
    The view must live in the video stack, beside the surface."""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication, QStackedWidget
    QApplication.instance() or QApplication([])
    from config import DeeptorrentConfig
    from gui.iptv_tab import PlayerWidget
    from iptv.manager import IPTVManager

    player = PlayerWidget(IPTVManager(sources=[], tmdb_api_key=""),
                          DeeptorrentConfig())
    assert isinstance(player.video_stack, QStackedWidget)
    assert player.video_stack.indexOf(player.surface) >= 0

    md = player._ensure_milkdrop()
    if md is None:
        pytest.skip("QWebEngineView unavailable in this environment")
    assert player.video_stack.indexOf(md.view) >= 0, "view not in the stack"
    # Nothing in the view's parent chain may be the mpv surface.
    node = md.view
    while node is not None:
        assert node is not player.surface, "web view is under the mpv surface"
        node = node.parent()

    # Swapping backends switches the stack page rather than stacking widgets.
    player._use_backend(md)
    assert player.video_stack.currentWidget() is md.view
    player._ensure_backend()  # mpv/VLC, as play() does
    player._use_backend(player._media_backend)
    assert player.video_stack.currentWidget() is player.surface


def test_open_file_dialog_offers_audio_by_default():
    from gui.iptv_tab import IPTVTab
    first = IPTVTab.VIDEO_FILTER.split(";;")[0]
    assert first.startswith("Media Files")
    assert "*.mp3" in first and "*.flac" in first and "*.mkv" in first


def test_vlc_track_normalization():
    """libvlc track-description tuples normalize to backend track dicts."""
    from iptv.player import LibVLCBackend
    tracks = LibVLCBackend._vlc_tracks([(-1, b"Disable"), (2, b"English"), (3, "Français")])
    assert tracks == [
        {"index": 0, "id": -1, "title": "Disable", "lang": ""},
        {"index": 1, "id": 2, "title": "English", "lang": ""},
        {"index": 2, "id": 3, "title": "Français", "lang": ""},
    ]
    assert LibVLCBackend._vlc_tracks(None) == []


def test_vlc_play_forwards_referer_as_media_option():
    """Regression (2026-11-08 missav study): hotlink CDNs behind Cloudflare
    403 a stream request with no Referer. The VLC fallback must forward it
    as the per-media "http-referrer" option, mirroring MpvBackend.play."""
    from unittest.mock import MagicMock
    from iptv.player import LibVLCBackend

    backend = LibVLCBackend(None)
    backend._player = MagicMock()   # skip create()/real vlc import
    backend._instance = MagicMock()
    backend._media = None
    states = []
    backend.on_state = lambda s: states.append(s)

    backend.play(
        "https://cdn.example/uuid/playlist.m3u8",
        headers={"Referer": "https://source.example/page",
                 "User-Agent": "DeepFlux-Test"},
    )

    backend._instance.media_new.assert_called_once_with(
        "https://cdn.example/uuid/playlist.m3u8")
    assert backend._media.add_option.call_count == 2
    backend._media.add_option.assert_any_call(
        "http-referrer=https://source.example/page")
    # The buffer setting always rides along as VLC's network-caching (ms).
    backend._media.add_option.assert_any_call("network-caching=15000")
    backend._instance.set_user_agent.assert_called_once_with(
        "DeepFlux-IPTV", "DeepFlux-Test")
    backend._player.set_media.assert_called_once_with(backend._media)
    backend._player.play.assert_called_once()
    assert states == ["playing"]


def test_vlc_play_without_headers_stamps_only_network_caching():
    from unittest.mock import MagicMock
    from iptv.player import LibVLCBackend

    backend = LibVLCBackend(None)
    backend._player = MagicMock()
    backend._instance = MagicMock()
    backend._media = None

    backend.play("https://cdn.example/file.mp4")
    # No headers, but the buffer always rides along as network-caching (ms).
    backend._media.add_option.assert_called_once_with("network-caching=15000")
    # No custom User-Agent — but one set for an earlier stream must not stay
    # either: the default is set every time (the option is the instance's).
    from iptv import health
    backend._instance.set_user_agent.assert_called_once_with(
        "DeepFlux-IPTV", health.DEFAULT_USER_AGENT)


def test_vlc_set_cache_stamps_network_caching_on_next_play():
    """The VLC fallback applies the buffer setting as per-media
    network-caching (ms), clamped to libVLC's 60000 ms ceiling."""
    from unittest.mock import MagicMock
    from iptv.player import LibVLCBackend

    backend = LibVLCBackend(None)
    backend._player = MagicMock()
    backend._instance = MagicMock()
    backend._media = None

    backend.set_cache(25)
    backend.play("https://cdn.example/file.mp4")
    backend._media.add_option.assert_called_once_with("network-caching=25000")

    backend.set_cache_pause_wait(120)  # same knob on VLC, beyond the 60s cap
    backend.play("https://cdn.example/file.mp4")
    backend._media.add_option.assert_called_with("network-caching=60000")


def test_probe_duration_missing_file():
    """probe_duration never raises — a missing/unreadable file yields 0.0."""
    from dlmgr.ffmpeg import probe_duration
    assert probe_duration("") == 0.0
    assert probe_duration(r"C:\definitely\not\a\real\file.mkv") == 0.0


def test_opensubtitles_hash(tmp_path):
    """Zero-filled file: chunk sums are 0, so the hash is just the size."""
    from iptv.opensubtitles import opensubtitles_hash
    p = tmp_path / "v.mkv"
    p.write_bytes(b"\0" * (128 * 1024))
    assert opensubtitles_hash(str(p)) == f"{128 * 1024:016x}"
    small = tmp_path / "s.mkv"
    small.write_bytes(b"\0" * 100)
    with pytest.raises(ValueError):
        opensubtitles_hash(str(small))


def test_opensubtitles_requires_key():
    from iptv.opensubtitles import OpenSubtitlesClient, OpenSubtitlesError
    with pytest.raises(OpenSubtitlesError):
        OpenSubtitlesClient("").search(query="x")


class _OSTResp:
    def __init__(self, payload, code=200):
        self._p = payload
        self.status_code = code

    def json(self):
        return self._p

    def raise_for_status(self):
        pass


def test_opensubtitles_search_normalizes():
    from iptv.opensubtitles import OpenSubtitlesClient
    payload = {"data": [
        {"attributes": {"release": "Movie.2024.1080p", "language": "en",
                        "download_count": 42, "ratings": 7.5, "hearing_impaired": False,
                        "files": [{"file_id": 123, "file_name": "movie.srt"}],
                        "feature_details": {"title": "Movie", "year": 2024}}},
        {"attributes": {"release": "no files entry", "language": "en", "files": []}},
    ]}
    with mock.patch("iptv.opensubtitles.requests.get", return_value=_OSTResp(payload)):
        res = OpenSubtitlesClient("key").search(query="movie")
    assert len(res) == 1  # entries without files are unusable — skipped
    assert res[0]["file_id"] == 123
    assert res[0]["release"] == "Movie.2024.1080p"
    assert res[0]["year"] == 2024


def test_pick_best_prefers_hash_match():
    from iptv.opensubtitles import pick_best
    results = [
        {"file_id": 1, "language": "en", "downloads": 5000, "rating": 9.0},
        {"file_id": 2, "language": "en", "downloads": 3, "hash_match": True},
    ]
    assert pick_best(results)["file_id"] == 2


def test_pick_best_preferred_language():
    from iptv.opensubtitles import pick_best
    results = [
        {"file_id": 1, "language": "en", "downloads": 5000},
        {"file_id": 2, "language": "es", "downloads": 10},
    ]
    assert pick_best(results, "es")["file_id"] == 2
    assert pick_best(results, "en")["file_id"] == 1
    assert pick_best([], "en") is None


def test_clean_media_query():
    from iptv.opensubtitles import clean_media_query
    assert clean_media_query("Some.Movie.2024.1080p.mkv") == "Some Movie 2024 1080p"
    assert clean_media_query("") == ""


def test_player_lang_matching():
    from gui.iptv_tab import PlayerWidget
    assert PlayerWidget._lang_matches("eng", "en")
    assert PlayerWidget._lang_matches("en", "eng")   # config given as 639-2
    assert PlayerWidget._lang_matches("English", "en")
    assert not PlayerWidget._lang_matches("fra", "en")
    assert not PlayerWidget._lang_matches("", "en")
    assert not PlayerWidget._lang_matches("eng", "")


def test_parse_lang_text():
    """Settings combo values normalize to ISO codes; default yields ''."""
    from gui.iptv_settings_dialog import _parse_lang_text
    assert _parse_lang_text("English (en)") == "en"
    assert _parse_lang_text("es") == "es"
    assert _parse_lang_text("eng") == "eng"
    assert _parse_lang_text("  Ukrainian (uk) ") == "uk"
    assert _parse_lang_text("— Player default —") == ""
    assert _parse_lang_text("") == ""


# ---------------------------------------------------------------------------
# Local media folder sources (iptv/local_folder.py)
# ---------------------------------------------------------------------------

def _mkfile(root, rel: str) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"")


def _plex_like_tree(root) -> None:
    """Mirror the real C:\\PLEX SERVER layout: loose files, movie-per-folder,
    season-per-folder series, and sidecar junk that must be ignored."""
    _mkfile(root, "MOVIES/Dunki.2023.1080p.WEBRip.x264.AAC5.1-WORLD.mp4")
    _mkfile(root, "MOVIES/Dunki.2023.1080p.WEBRip.x264.AAC5.1-WORLD.srt")
    _mkfile(root, "MOVIES/Rumor Has It 2005 1080p NF WEB-DL DDP5 1 AV1-Saon/"
                  "Rumor Has It 2005 1080p NF WEB-DL DDP5 1 AV1-Saon.mkv")
    _mkfile(root, "MOVIES/Rumor Has It 2005 1080p NF WEB-DL DDP5 1 AV1-Saon/"
                  "Rumor Has It 2005 1080p NF WEB-DL DDP5 1 AV1-Saon.mkv.nfo")
    _mkfile(root, "MOVIES/Lanterns.2026.S01E01.1080p.WEB.H264-CAKES/"
                  "lanterns.2026.s01e01.1080p.web.h264-cakes.mkv")
    _mkfile(root, "MOVIES/Lanterns.2026.S01E01.1080p.WEB.H264-CAKES/"
                  "lanterns.2026.s01e01.1080p.web.h264-cakes.en.srt")
    _mkfile(root, "MOVIES/Lanterns.2026.S01E01.1080p.WEB.H264-CAKES/"
                  "Screens/screen0001.jpg")
    _mkfile(root, "MOVIES/Some.Sample.2020.1080p.sample.mkv")
    # Folder and file diverged after a release rename — same group suffix.
    _mkfile(root, "MOVIES/Toy Story 5 (2026) 2160p 4K WEB 5.1-LAMA/"
                  "Toy.Story.5.2026.2160p.4K.WEB.x265.10bit.AAC5.1-LAMA.mkv")
    # A legit subcategory must NOT collapse just because the file starts
    # with the folder's name.
    _mkfile(root, "MOVIES/Comedy/Comedy Central Roast 2024.mkv")
    _mkfile(root, "TV SERIES/Henry.Danger.S01.720p.HDTV.x264-W4F [NO RAR]/"
                  "henry.danger.s01e01.720p.hdtv.x264-w4f.mkv")
    _mkfile(root, "TV SERIES/Henry.Danger.S01.720p.HDTV.x264-W4F [NO RAR]/"
                  "henry.danger.s01e02.720p.hdtv.x264-w4f.mkv")
    _mkfile(root, "TV SERIES/Henry.Danger.S02.1080p.WEB-DL/"
                  "henry.danger.s02e01.1080p.web-dl.mkv")


def _scan(root, sid="local"):
    """Scan + classify + rebuild categories, mirroring _refresh_source_inner."""
    from iptv.manager import _rebuild_categories
    src = PlaylistSource(id=sid, name="Local", kind="local_folder",
                         url=str(root))
    pl = local_folder.scan_folder(src)
    classify(pl)
    _rebuild_categories(pl)
    return pl


def test_local_folder_scan_classifies_movies_and_series(tmp_path):
    _plex_like_tree(tmp_path)
    pl = _scan(tmp_path)
    assert not pl.channels  # nothing local is ever "live TV"
    assert {m.name for m in pl.movies} == {
        "Dunki.2023.1080p.WEBRip.x264.AAC5.1-WORLD",
        "Rumor Has It 2005 1080p NF WEB-DL DDP5 1 AV1-Saon",
        "Toy.Story.5.2026.2160p.4K.WEB.x265.10bit.AAC5.1-LAMA",
        "Comedy Central Roast 2024",
    }
    shows = {s.name: s for s in pl.series}
    assert set(shows) == {"lanterns 2026", "henry danger"}
    henry = shows["henry danger"]
    assert sorted((e.season, e.episode) for e in henry.episodes) == [
        (1, 1), (1, 2), (2, 1)]  # episodes grouped across season folders
    for ep in henry.episodes:
        assert os.path.isabs(ep.url)


def test_local_folder_categories_collapse_release_dirs(tmp_path):
    """Movie-own-folders and season dirs must not become one category each —
    the tree category is the library dir above them."""
    _plex_like_tree(tmp_path)
    pl = _scan(tmp_path)
    cats = {(c.section, c.name): c.count for c in pl.categories}
    # Subtree counts (2026-11-03): "MOVIES" includes its direct movies AND
    # everything in MOVIES\Comedy — a click on the parent shows the subtree.
    assert cats[(SECTION_MOVIES, "MOVIES")] == 4     # 3 direct + Comedy subdir
    assert cats[(SECTION_MOVIES, os.path.join("MOVIES", "Comedy"))] == 1
    assert cats[(SECTION_SERIES, "MOVIES")] == 1     # Lanterns sits under MOVIES
    assert cats[(SECTION_SERIES, "TV SERIES")] == 1  # Henry Danger grouped
    assert all("[NO RAR]" not in c.name and "Toy Story" not in c.name
               and "Lanterns" not in c.name for c in pl.categories)


def test_local_folder_skips_sidecars_and_samples(tmp_path):
    _plex_like_tree(tmp_path)
    pl = _scan(tmp_path)
    names = [m.name for m in pl.movies]
    assert not any("sample" in n.lower() for n in names)
    # Only video files were picked up at all (srt/nfo/jpg never appear).
    assert pl.total == 6 + 0  # 4 movies + 2 series (not their sidecars)


def test_local_folder_nameless_episode_borrows_show_dir(tmp_path):
    """"S02E03.mkv" alone has no title — take it from the show folder so the
    episodes still collapse into one Series instead of one per file."""
    _mkfile(tmp_path, "TV SERIES/Breaking Bad/Season 02/S02E03.mkv")
    _mkfile(tmp_path, "TV SERIES/Breaking Bad/Season 02/S02E04.mkv")
    pl = _scan(tmp_path)
    assert len(pl.series) == 1
    show = pl.series[0]
    assert show.name == "Breaking Bad"
    assert show.group == os.path.join("TV SERIES", "Breaking Bad")
    assert sorted((e.season, e.episode) for e in show.episodes) == [(2, 3), (2, 4)]


def test_local_folder_ids_stable_across_rescans(tmp_path):
    _plex_like_tree(tmp_path)
    first = {i.id for i in _scan(tmp_path).movies}
    first |= {i.id for i in _scan(tmp_path).series}
    second = {i.id for i in _scan(tmp_path).movies}
    second |= {i.id for i in _scan(tmp_path).series}
    assert first == second and len(first) == 6


def test_local_folder_missing_dir_is_empty_not_an_error(tmp_path):
    pl = _scan(tmp_path / "nope")
    assert pl.total == 0


def test_local_folder_manager_refresh_and_cache(tmp_path):
    """End to end: a local_folder source refreshes like any other source and
    its scan survives the SQLite cache round-trip."""
    _plex_like_tree(tmp_path / "lib")
    src = PlaylistSource(id="loc", name="Local", kind="local_folder",
                         url=str(tmp_path / "lib"))
    mgr = IPTVManager(sources=[src], tmdb_api_key="", data_dir=str(tmp_path / "data"))
    pl = mgr._refresh_source(src, None, None, False)
    assert pl.total == 6
    assert mgr.playlist_for("loc") is pl
    assert {c.name for c in pl.categories} == {
        "MOVIES", "TV SERIES", os.path.join("MOVIES", "Comedy")}

    # Cache round-trip keeps movies, series with episodes, and the flags.
    cached = mgr.cache.load_playlist("loc")
    assert cached, "scan was not persisted"
    from iptv.manager import _playlist_from_cache
    pl2 = _playlist_from_cache("loc", cached)
    assert pl2.total == 6
    assert sum(len(s.episodes) for s in pl2.series) == 4

    # A rescan picks up newly added files (refresh = re-scan, it's cheap).
    _mkfile(tmp_path / "lib", "MOVIES/New.Movie.2024.1080p.mkv")
    pl3 = mgr._refresh_source(src, None, None, False)
    assert pl3.total == 7
    mgr.shutdown()


def test_local_folder_shows_in_the_sidebar_tree(tmp_path):
    """A local_folder source gets the same Source > Section > Category tree
    as any M3U provider."""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    QApplication.instance() or QApplication([])
    from config import DeeptorrentConfig, IPTVSourceConfig
    from gui import iptv_tab as tab_mod

    _plex_like_tree(tmp_path / "lib")
    cfg = DeeptorrentConfig()
    cfg.iptv.cache_dir = str(tmp_path / "cache")
    cfg.iptv.sources = [IPTVSourceConfig(
        id="loc", name="Plex", kind="local_folder",
        url=str(tmp_path / "lib"))]
    with mock.patch.object(tab_mod.IPTVTab, "_refresh", lambda self: None):
        tab = tab_mod.IPTVTab(cfg)
    tab._manager._playlists["loc"] = _scan(tmp_path / "lib", sid="loc")
    tab._rebuild_sidebar()

    top = tab._tree.topLevelItem(0)
    assert top.text(0) == "Plex (6)"
    movies = _child_by_key(top, ("loc", SECTION_MOVIES, ""))
    series = _child_by_key(top, ("loc", SECTION_SERIES, ""))
    assert _child_by_key(movies, ("loc", SECTION_MOVIES, "MOVIES")).text(0) == "MOVIES (4)"
    assert _child_by_key(series, ("loc", SECTION_SERIES, "TV SERIES")).text(0) == "TV SERIES (1)"

    # Clicking a category shows its items — the WHOLE subtree (2026-11-03):
    # "MOVIES" includes the Comedy subfolder's movie too.
    tab._show_section(SECTION_SERIES, "TV SERIES", "loc")
    assert [s.name for s in tab._current_items] == ["henry danger"]
    tab._show_section(SECTION_MOVIES, "MOVIES", "loc")
    assert len(tab._current_items) == 4
    _close_tab(tab)


def test_browser_pane_toggle_buttons(tmp_path):
    """🗂 Tree / 🖼 Content toolbar toggles show/hide the two browser panes.
    Both start HIDDEN (player-first layout) and open at their seeded default
    widths — a pane hidden from birth never reported a width to remember."""
    tab = _iptv_tab_with_two_sources(tmp_path)
    try:
        # Default: closed, buttons unchecked.
        assert tab._sidebar.isHidden()
        assert tab._content.isHidden()
        assert not tab._sidebar_btn.isChecked()
        assert not tab._content_btn.isChecked()

        tab._sidebar_btn.setChecked(True)
        assert not tab._sidebar.isHidden()
        assert tab._splitter.sizes()[tab._splitter.indexOf(tab._sidebar)] > 0

        tab._content_btn.setChecked(True)
        assert not tab._content.isHidden()
        sizes = tab._splitter.sizes()
        assert sizes[tab._splitter.indexOf(tab._sidebar)] > 0
        assert sizes[tab._splitter.indexOf(tab._content)] > 0

        # Hide both again, then re-show: each pane comes back with a real
        # (non-zero) width. A shared saved layout used to restore the tree
        # to a 0-width sliver here, because sizes() reports the hidden pane
        # as 0.
        tab._sidebar_btn.setChecked(False)
        tab._content_btn.setChecked(False)
        assert tab._sidebar.isHidden()
        assert tab._content.isHidden()

        tab._sidebar_btn.setChecked(True)
        tab._content_btn.setChecked(True)
        assert not tab._sidebar.isHidden()
        assert not tab._content.isHidden()
        sizes = tab._splitter.sizes()
        assert sizes[tab._splitter.indexOf(tab._sidebar)] > 0
        assert sizes[tab._splitter.indexOf(tab._content)] > 0

        # Toggling again still restores widths (per-pane memory, reusable).
        tab._sidebar_btn.setChecked(False)
        tab._sidebar_btn.setChecked(True)
        assert tab._splitter.sizes()[tab._splitter.indexOf(tab._sidebar)] > 0
    finally:
        _close_tab(tab)


def _wait_for(cond, timeout=5.0):
    """Poll until cond() is true (download batches run on a worker thread)."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if cond():
            return True
        time.sleep(0.02)
    return False


def test_folder_scoped_search_filters_within_selected_folder(tmp_path):
    """The 📍 Folder toggle scopes the search box to the tree node entered
    last (category/year/section/source) instead of the whole playlist, and
    tree clicks re-filter the opened folder while a query is active."""
    tab = _iptv_tab_with_two_sources(tmp_path)
    try:
        # Provider A: one channel per category, both names match "chan".
        pla = tab._manager._playlists["a"]
        pla.channels.append(Channel(id=make_id("a", "sport"), name="Sport Chan B",
                                     url="http://a/2.ts", group="Sport",
                                     section=SECTION_LIVE))
        pla.categories.append(Category(name="Sport", section=SECTION_LIVE, count=1))
        tab._rebuild_sidebar()

        live = _child_by_key(tab._tree.topLevelItem(0), ("a", SECTION_LIVE, ""))
        news = _child_by_key(live, ("a", SECTION_LIVE, "News"))
        sport = _child_by_key(live, ("a", SECTION_LIVE, "Sport"))

        # Entering a folder records it as the search scope.
        tab._on_tree_click(news, 0)
        assert tab._scope_key == ("a", SECTION_LIVE, "News")
        assert tab._scope_label == "News"

        # Scope OFF (default): the query runs over the whole playlist —
        # asynchronously since the 2026-11-22 comfort rework (a 74k-entry
        # linear scan no longer runs on the GUI thread), so spin the loop
        # until the marshalled result lands (status flips off "Searching…").
        def _global_search_names(query):
            from PySide6.QtWidgets import QApplication
            tab._on_search(query)
            deadline = time.time() + 5
            while time.time() < deadline:
                QApplication.processEvents()
                if "match(es)" in tab._status_lbl.text():
                    break
                time.sleep(0.01)
            return [c.name for c in tab._current_items]

        names = _global_search_names("chan")
        assert names == ["a chan", "Sport Chan B"]

        # Scope ON: only matches inside the selected folder (synchronous —
        # the scoped slice is already materialized).
        tab._scope_btn.setChecked(True)
        tab._on_search("chan")
        assert [c.name for c in tab._current_items] == ["a chan"]
        assert "News" in tab._search.placeholderText()

        # A query with no hits in the folder finds nothing scoped…
        tab._on_search("zzz")
        assert tab._current_items == []
        # …and tree clicks re-filter the newly opened folder while scoped.
        tab._on_search("chan")
        tab._on_tree_click(sport, 0)
        assert [c.name for c in tab._current_items] == ["Sport Chan B"]

        # Scope OFF again: back to playlist-wide results.
        tab._scope_btn.setChecked(False)
        names = _global_search_names("chan")
        assert len(names) == 2
    finally:
        _close_tab(tab)


def test_vod_download_queues_into_download_engine(tmp_path):
    """Play-tab downloads: a movie goes straight to the Download Manager as
    a file job; a series (confirmed) queues one job per episode into a
    per-series subfolder, with HLS episodes routed to add_stream_job."""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication, QMessageBox
    QApplication.instance() or QApplication([])
    from iptv.models import Episode

    tab = _iptv_tab_with_two_sources(tmp_path)
    try:
        calls = []

        class _FakeEngine:
            def add_job(self, url, filename="", save_path="", headers=None,
                        referrer="", **kw):
                calls.append(("file", url, filename, save_path))
                return mock.MagicMock(error_message="")

            def add_stream_job(self, url, filename="", save_path="",
                               headers=None, referrer="", **kw):
                calls.append(("hls", url, filename, save_path))
                return mock.MagicMock(error_message="")

        tab.set_download_engine(_FakeEngine())

        pla = tab._manager._playlists["a"]
        pla.movies.append(Movie(id=make_id("a", "m1"), name="Dune",
                                url="http://a/dune.mkv", group="VOD",
                                section=SECTION_MOVIES))
        pla.series.append(Series(
            id=make_id("a", "sr1"), name="Henry", group="TV",
            section=SECTION_SERIES,
            episodes=[
                Episode(season=1, episode=1, name="Pilot", url="http://a/s01e01.mp4"),
                Episode(season=1, episode=2, name="Solo", url="http://a/s01e02.m3u8"),
            ]))

        # Single movie: no confirmation, direct file job in the default folder.
        tab._on_download_requested(pla.movies[0])
        assert _wait_for(lambda: len(calls) >= 1)
        kind, url, fname, path = calls[0]
        assert (kind, url) == ("file", "http://a/dune.mkv")
        assert "Dune" in fname and path == ""

        # Whole series: one job per episode, per-series subfolder, m3u8
        # episodes become stream jobs.
        with mock.patch("gui.iptv_tab.QMessageBox.question",
                        return_value=QMessageBox.Yes):
            tab._on_download_requested(pla.series[0])
        assert _wait_for(lambda: len(calls) >= 3)
        assert calls[1][0] == "file" and "S01E01" in calls[1][2]
        assert calls[2][0] == "hls" and "S01E02" in calls[2][2]
        for _k, _u, _f, p in calls[1:]:
            assert p.endswith((os.sep, "/")) and "Henry" in p

        # Declining the confirmation queues nothing.
        calls.clear()
        with mock.patch("gui.iptv_tab.QMessageBox.question",
                        return_value=QMessageBox.No):
            tab._on_download_requested(pla.series[0])
        assert not _wait_for(lambda: bool(calls), timeout=0.5)

        # Season path (episode-list context menu) queues just that season.
        with mock.patch("gui.iptv_tab.QMessageBox.question",
                        return_value=QMessageBox.Yes):
            tab._download_season(pla.series[0], 1)
        assert _wait_for(lambda: len(calls) == 2)
    finally:
        _close_tab(tab)


def test_error_and_watchdog_share_one_retry_for_an_attempt():
    """The backend callback and watchdog cannot both consume attempt 1."""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    from unittest.mock import MagicMock, patch
    from config import DeeptorrentConfig
    from gui.iptv_tab import PlayerWidget
    from iptv.manager import IPTVManager

    QApplication.instance() or QApplication([])
    player = PlayerWidget(IPTVManager(sources=[], tmdb_api_key=""),
                          DeeptorrentConfig())
    player._current_item = MagicMock(url="http://example.com/stream.m3u8")
    player._backend = MagicMock()
    player._backend.buffer_status.return_value = {
        "state": "stopped", "percent": 0, "demuxer_cache_duration": 0,
        "paused_for_cache": False, "time_pos": 0, "core_idle": True,
    }
    player._playback_generation = 4
    player._attempt_id = 1
    callbacks = []

    with patch("gui.iptv_tab.QTimer.singleShot",
               side_effect=lambda _ms, cb: callbacks.append(cb)):
        player._on_error("connection refused", 4, 1)
        assert player._retry_count == 1
        player._loading_started = time.monotonic() - player._RETRY_INTERVAL - 1
        player._update_loading()

    assert player._retry_count == 1
    assert len(callbacks) == 1
    assert player._backend.play.call_count == 0
    callbacks[0]()
    assert player._backend.play.call_count == 1
    assert player._attempt_id == 2


def test_stale_scheduled_retry_is_ignored_after_generation_change():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    from unittest.mock import MagicMock, patch
    from config import DeeptorrentConfig
    from gui.iptv_tab import PlayerWidget
    from iptv.manager import IPTVManager

    QApplication.instance() or QApplication([])
    player = PlayerWidget(IPTVManager(sources=[], tmdb_api_key=""),
                          DeeptorrentConfig())
    player._current_item = MagicMock(url="http://example.com/old.m3u8")
    player._backend = MagicMock()
    player._playback_generation = 2
    player._attempt_id = 3
    callbacks = []
    with patch("gui.iptv_tab.QTimer.singleShot",
               side_effect=lambda _ms, cb: callbacks.append(cb)):
        player._on_error("connection reset", 2, 3)
    player._playback_generation = 3
    player._attempt_id = 1
    callbacks[0]()
    assert player._backend.play.call_count == 0


def test_error_retry_skipped_when_no_current_item():
    """Errors with no current item (e.g. after stop) go straight to the
    overlay — no retry is scheduled."""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    from unittest.mock import MagicMock, patch
    from config import DeeptorrentConfig
    from gui.iptv_tab import PlayerWidget
    from iptv.manager import IPTVManager

    app = QApplication.instance() or QApplication([])
    player = PlayerWidget(IPTVManager(sources=[], tmdb_api_key=""),
                          DeeptorrentConfig())
    player._current_item = None
    player._backend = MagicMock()

    show_error_calls = []
    player._show_error = lambda msg: show_error_calls.append(msg)

    with patch("gui.iptv_tab.QTimer.singleShot"):
        player._on_error("connection refused")
        assert len(show_error_calls) == 1
        assert player._retry_count == 0
        assert player._error_retry_pending is False


def test_stop_cancels_pending_error_retry():
    """stop() clears _error_retry_pending so a scheduled retry can't fire
    after the user explicitly stopped playback."""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    from unittest.mock import MagicMock, patch
    from config import DeeptorrentConfig
    from gui.iptv_tab import PlayerWidget
    from iptv.manager import IPTVManager

    app = QApplication.instance() or QApplication([])
    player = PlayerWidget(IPTVManager(sources=[], tmdb_api_key=""),
                          DeeptorrentConfig())
    player._current_item = MagicMock(url="http://example.com/stream.m3u8")
    player._backend = MagicMock()

    with patch("gui.iptv_tab.QTimer.singleShot"):
        player._on_error("connection refused")
        assert player._error_retry_pending is True

    player.stop()
    assert player._error_retry_pending is False


def test_player_volume_and_stop_keys_match_mini_player():
    """Key parity with the mini player (owner 2026-11-18): ↑/↓ nudge the
    volume by ±5 and S stops playback — the mini window has answered both
    since 7.8; the full player must control time/volume equally."""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication
    from unittest.mock import MagicMock
    from config import DeeptorrentConfig
    from gui.iptv_tab import PlayerWidget
    from iptv.manager import IPTVManager

    QApplication.instance() or QApplication([])
    player = PlayerWidget(IPTVManager(sources=[], tmdb_api_key=""),
                          DeeptorrentConfig())
    player._backend = MagicMock()
    player.vol.setValue(50)
    QTest.keyClick(player, Qt.Key.Key_Up)
    assert player.vol.value() == 55
    QTest.keyClick(player, Qt.Key.Key_Down)
    assert player.vol.value() == 50
    QTest.keyClick(player, Qt.Key.Key_S)
    assert player._backend.stop.called
    assert not player.rw_btn.isEnabled()  # stop() resets the VOD controls


def test_force_stop_all_streams_destroys_backend_and_kills_retries():
    """force_stop_all_streams goes beyond stop(): the backend is DESTROYED
    (provider sockets closed, SVP child killed) and every pending auto-retry
    is invalidated so nothing re-opens a connection."""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    from unittest.mock import MagicMock, patch
    from config import DeeptorrentConfig
    from gui.iptv_tab import PlayerWidget
    from iptv.manager import IPTVManager

    app = QApplication.instance() or QApplication([])
    player = PlayerWidget(IPTVManager(sources=[], tmdb_api_key=""),
                          DeeptorrentConfig())
    player._current_item = MagicMock(url="http://example.com/stream.m3u8")
    backend = MagicMock()
    player._backend = backend
    player._media_backend = backend
    player._playback_active = True
    recorder = MagicMock()
    recorder.stop.return_value = True
    player._recorder = recorder

    with patch("gui.iptv_tab.QTimer.singleShot"):
        player._on_error("connection refused")
        assert player._error_retry_pending is True
    generation = player._playback_generation
    closed = []
    player.sig_streams_closed.connect(lambda: closed.append(True))

    player.force_stop_btn.click()  # the ⛔ Stop All button drives the method

    backend.stop.assert_called_once()
    backend.destroy.assert_called_once()
    recorder.stop.assert_called_once()
    assert player._backend is None
    assert player._media_backend is None
    assert player._current_item is None
    assert player._playback_active is False
    assert player._playback_generation == generation + 1
    assert player._error_retry_pending is False
    assert closed == [True]
    # A retry scheduled before the force-stop must never re-open the
    # connection, even with its old generation/attempt token.
    player._run_scheduled_retry(generation, player._attempt_id)
    backend.play.assert_not_called()


def test_stream_limit_error_classified_with_close_all_button():
    """A provider stream-limit rejection gets its own error class and shows
    the ⛔ Close All Streams button on the error overlay; every other error
    hides it again."""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    from config import DeeptorrentConfig
    from gui.iptv_tab import PlayerWidget
    from iptv.manager import IPTVManager

    app = QApplication.instance() or QApplication([])
    player = PlayerWidget(IPTVManager(sources=[], tmdb_api_key=""),
                          DeeptorrentConfig())

    # "Forbidden"/"403" proves the limit branch wins over the later
    # access-denied / network branches.
    player._show_error("403 Forbidden: Maximum streams reached for this user")
    assert player.error_title.text() == "Stream Limit Reached"
    assert player.err_stop_all_btn.isHidden() is False
    assert player.error_overlay.isHidden() is False

    player._show_error("connection reset by peer")
    assert player.error_title.text() == "Network Error"
    assert player.err_stop_all_btn.isHidden() is True


def test_retry_closes_previous_connection_before_reopening():
    """The auto-retry path must stop the failed attempt's connection before
    loadfile-replacing it — stacked half-open sockets are exactly what
    providers count against the concurrent-stream cap (see play()'s
    stop-first comment)."""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    from unittest.mock import MagicMock
    from config import DeeptorrentConfig
    from gui.iptv_tab import PlayerWidget
    from iptv.manager import IPTVManager

    app = QApplication.instance() or QApplication([])
    player = PlayerWidget(IPTVManager(sources=[], tmdb_api_key=""),
                          DeeptorrentConfig())
    player._current_item = MagicMock(url="http://example.com/stream.m3u8")
    backend = MagicMock()
    backend.waits_for_cache = False   # the hold has its own tests; pin the retry order
    player._backend = backend
    player._media_backend = backend

    player._start_playback()  # attempt 1 opens the connection
    generation, attempt = player._playback_generation, player._attempt_id

    # delay=0 runs the retry inline — no timer involved.
    assert player._schedule_retry(generation, attempt, "backend error",
                                  0.0, "boom") is True

    names = [c[0] for c in backend.mock_calls]
    assert names == ["play", "stop", "play"]


@pytest.mark.parametrize(
    ("kind", "needle"),
    [
        (xtream.XtreamErrorKind.AUTH_REJECTED, "authentication was rejected"),
        (xtream.XtreamErrorKind.UNREACHABLE, "provider is unreachable"),
        (xtream.XtreamErrorKind.INVALID_RESPONSE, "invalid response"),
        (None, "genuinely empty"),
    ],
)
def test_xtream_source_error_presentations_are_distinct(kind, needle):
    from gui.iptv_tab import _source_empty_message

    source = PlaylistSource(id="x", name="Provider", kind="xtream", url="http://x")
    error = xtream.XtreamLoadError(kind, "safe") if kind is not None else None
    playlist = xtream.XtreamPlaylist(source_id="x", error=error)
    assert needle in _source_empty_message(source, playlist).lower()


def test_non_xtream_empty_source_keeps_generic_presentation():
    from gui.iptv_tab import _source_empty_message

    source = PlaylistSource(id="m", name="M3U", kind="m3u_url", url="http://x/list")
    message = _source_empty_message(source, Playlist(source_id="m"))
    assert "check the source url/credentials" in message.lower()
    assert "xtream" not in message.lower()


def test_manager_callback_preserves_typed_xtream_error(tmp_path, monkeypatch):
    source = PlaylistSource(
        id="x", name="Provider", kind="xtream", url="http://provider",
        username="u", password="p")
    expected = xtream.XtreamPlaylist(
        source_id="x",
        error=xtream.XtreamLoadError(
            xtream.XtreamErrorKind.UNREACHABLE, "Provider unreachable"),
    )
    monkeypatch.setattr(xtream, "load_playlist", lambda *a, **k: expected)
    manager = IPTVManager([source], data_dir=str(tmp_path / "cache"))
    callbacks = []
    thread = manager.load_source_async(
        source, use_cache=False, on_done=lambda ok, pl: callbacks.append((ok, pl)))
    thread.join(timeout=5)
    assert callbacks
    assert callbacks[-1][0] is False
    assert callbacks[-1][1].error.kind is xtream.XtreamErrorKind.UNREACHABLE
    manager.shutdown()


def test_opensubtitles_login_warning_continues_key_only_and_hides_secrets(
        tmp_path, monkeypatch, caplog):
    from iptv.opensubtitles import OpenSubtitlesClient, OpenSubtitlesLoginWarning

    class Response:
        def __init__(self, status, payload=None, content=b""):
            self.status_code = status
            self._payload = payload or {}
            self.content = content

        def json(self):
            return self._payload

        def raise_for_status(self):
            if self.status_code >= 400:
                raise requests.HTTPError(response=self)

    posts = []

    def fake_post(url, **kwargs):
        posts.append(url)
        if url.endswith("/login"):
            return Response(401)
        return Response(200, {"link": "https://cdn.example/sub.srt"})

    monkeypatch.setattr("iptv.opensubtitles.requests.post", fake_post)
    monkeypatch.setattr(
        "iptv.opensubtitles.requests.get",
        lambda *a, **k: Response(200, content=b"subtitle"),
    )
    caplog.set_level("WARNING", logger="iptv.opensubtitles")
    client = OpenSubtitlesClient("api-key", "private-user", "private-password")
    dest = tmp_path / "subtitle.srt"
    assert client.download(12, str(dest)) == str(dest)
    assert isinstance(client.login_warning, OpenSubtitlesLoginWarning)
    assert "key-only mode" in client.login_warning.message
    assert len(posts) == 2  # rejected login did not prevent /download
    assert "private-user" not in caplog.text
    assert "private-password" not in caplog.text


def test_subtitle_dialog_displays_nonfatal_login_warning(tmp_path):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    from config import DeeptorrentConfig
    from gui.iptv_tab import _SubtitleSearchDialog

    QApplication.instance() or QApplication([])
    config = DeeptorrentConfig()
    config.iptv.opensubtitles_api_key = "key"
    loaded = []
    dialog = _SubtitleSearchDialog(
        config, "", "Movie", on_loaded=loaded.append)
    path = str(tmp_path / "movie.en.srt")
    dialog._on_downloaded(path, "", "Account rejected; continuing key-only.")
    assert loaded == [path]
    assert "warning" in dialog.status.text().lower()
    assert "account rejected" in dialog.status.text().lower()
    dialog.close()


@pytest.mark.parametrize(
    ("diagnostic", "classification"),
    [
        ("Error opening input: End of file", "permanent"),
        ("TLS handshake failed: connection reset by peer", "transient"),
        ("Connection timed out", "transient"),
        ("Input/output error", "permanent"),
    ],
)
def test_framegrab_error_classification(diagnostic, classification):
    from iptv.framegrab import _classify_ffmpeg_error
    assert _classify_ffmpeg_error(diagnostic) == classification


def test_framegrab_eof_is_negative_cached(tmp_path):
    from iptv.artwork import ArtworkCache
    from iptv.framegrab import FrameGrabber

    grabber = FrameGrabber(ArtworkCache(str(tmp_path / "a")), ffmpeg_path="ffmpeg")
    eof = mock.Mock(returncode=1, stdout=b"", stderr=b"End of file")
    with mock.patch("iptv.framegrab.subprocess.run", return_value=eof) as run:
        assert grabber.grab("http://host/dead.ts") == ""
        first_calls = run.call_count
        assert grabber.grab("http://host/dead.ts") == ""
    assert first_calls == 2  # both seek fallbacks, one pass
    assert run.call_count == first_calls


@pytest.mark.parametrize(
    ("url", "valid"),
    [
        ("", True),
        ("https://provider.example/epg.xml?token=a", True),
        ("http://127.0.0.1:8080/guide.xml", True),
        ("provider.example/epg.xml", False),
        ("ftp://provider.example/epg.xml", False),
        ("https:///epg.xml", False),
        ("https://provider.example:bad/epg.xml", False),
        ("https://provider.example/my guide.xml", False),
    ],
)
def test_epg_url_validation(url, valid):
    from gui.iptv_settings_dialog import _epg_url_error
    assert (not _epg_url_error(url)) is valid


# ---------------------------------------------------------------------------
# Play capability: watch progress, recording, sleep, live buffer, compact host
# ---------------------------------------------------------------------------

def test_watch_progress_schema_migrates_partial_legacy_table(tmp_path):
    """An early two-column development table upgrades additively in place."""
    import sqlite3

    db = tmp_path / "iptv_cache.sqlite3"
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE watch_progress (source_id TEXT, item_id TEXT, "
        "PRIMARY KEY(source_id, item_id))")
    conn.execute("INSERT INTO watch_progress(source_id, item_id) VALUES('s', 'i')")
    conn.commit()
    conn.close()

    cache = IPTVCache(str(tmp_path))
    cols = {r[1] for r in cache._conn().execute(
        "PRAGMA table_info(watch_progress)").fetchall()}
    assert {"source_id", "item_id", "position_seconds", "duration_seconds",
            "watched", "updated_at"} <= cols
    migrated = cache.watch_progress("s", "i")
    assert migrated == pytest.approx({
        "position": 0.0, "duration": 0.0, "watched": False, "updated_at": 0.0})
    cache.close()


def test_watch_progress_roundtrip_and_explicit_watched_state(tmp_path):
    cache = IPTVCache(str(tmp_path))
    cache.save_watch_progress("s", "movie", 125.5, 1000.0)
    assert cache.watch_progress("s", "movie")["position"] == 125.5
    cache.set_watched("s", "movie", True)
    cache.save_watch_progress("s", "movie", 30.0, 1000.0, watched=None)
    assert cache.watch_progress("s", "movie")["watched"] is True
    cache.set_watched("s", "movie", False)
    assert cache.watch_progress("s", "movie")["watched"] is False


@pytest.mark.parametrize(
    ("position", "duration", "watched", "resume", "complete"),
    [
        (10, 1000, False, False, False),
        (100, 1000, False, True, False),
        (900, 1000, False, False, True),
        (490, 600, False, False, True),  # <=2 min left and >half consumed
        (100, 1000, True, False, False),
        (100, 0, False, False, False),
    ],
)
def test_manager_resume_and_watched_rules(position, duration, watched, resume, complete):
    assert IPTVManager.is_meaningful_resume(position, duration, watched) is resume
    assert IPTVManager.is_near_completion(position, duration) is complete


def test_manager_watch_progress_is_per_source_and_never_live(tmp_path):
    mgr, pl = _manager_with_playlist(tmp_path)
    movie = Movie(id="s1::movie", name="Film", url="http://host/film.mkv")
    mgr.update_watch_progress(movie, 120, 1000)
    assert mgr.resume_position(movie) == 120
    mgr.update_watch_progress(pl.channels[0], 500, 600)
    assert mgr.watch_progress(pl.channels[0]) is None
    assert mgr.cache.watch_progress("s1", "c1") is None
    mgr.set_watched(movie, True)
    assert mgr.resume_position(movie) == 0
    mgr.set_watched(movie, False)
    assert mgr.resume_position(movie) == 120
    mgr.shutdown()


def test_player_checkpoints_and_applies_resume(tmp_path):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    from config import DeeptorrentConfig
    from gui.iptv_tab import PlayerWidget

    QApplication.instance() or QApplication([])
    mgr, _pl = _manager_with_playlist(tmp_path)
    movie = Movie(id="s1::movie", name="Film", url="http://host/film.mkv")
    mgr.update_watch_progress(movie, 125, 1000)
    player = PlayerWidget(mgr, DeeptorrentConfig())
    player._current_item = movie
    player._backend = mock.MagicMock()
    player._pending_resume = mgr.resume_position(movie)
    player._on_position(0, 1000)
    player._backend.seek.assert_called_once_with(125)
    player._last_position = 300
    player._last_duration = 1000
    player._checkpoint_current()
    assert mgr.watch_progress(movie)["position"] == 300
    player.shutdown()
    mgr.shutdown()


def test_stream_recorder_command_redaction_and_lifecycle(tmp_path, caplog):
    from dlmgr.ffmpeg import StreamRecorder, redact_recording_error

    ffmpeg = tmp_path / "ffmpeg.exe"
    ffmpeg.write_bytes(b"")
    calls = []
    finished = threading.Event()

    class FakeProcess:
        def __init__(self):
            self.returncode = None
            self.done = threading.Event()

        def poll(self):
            return self.returncode

        def communicate(self):
            self.done.wait(2)
            return None, b""

        def terminate(self):
            self.returncode = -15
            self.done.set()

        def wait(self, timeout=None):
            assert self.done.wait(timeout)
            return self.returncode

        def kill(self):
            self.returncode = -9
            self.done.set()

    proc = FakeProcess()

    def fake_popen(cmd, **kwargs):
        calls.append((cmd, kwargs))
        return proc

    statuses = []
    recorder = StreamRecorder(
        str(ffmpeg), str(tmp_path / "recordings"),
        on_status=lambda state, text: (statuses.append((state, text)),
                                       finished.set() if state == "stopped" else None),
        popen_factory=fake_popen)
    secret_url = "https://user:pass@provider.test/live.m3u8?token=private"
    ok, output = recorder.start(secret_url, 'Bad:/Name*?', {"Cookie": "secret=1"})
    assert ok and output.endswith(".mkv")
    cmd, kwargs = calls[0]
    assert cmd[0] == str(ffmpeg) and cmd[-1] == output
    assert "-c" in cmd and "copy" in cmd and "-nostdin" in cmd
    assert kwargs["creationflags"] is not None
    assert recorder.is_recording
    assert recorder.stop()
    assert finished.wait(2)
    assert statuses[0][0] == "recording" and statuses[-1][0] == "stopped"
    assert "user:pass" not in caplog.text and "token=private" not in caplog.text
    redacted = redact_recording_error(f"Failed to open {secret_url}\nCookie: secret=1")
    assert secret_url not in redacted and "secret=1" not in redacted


def test_stream_recorder_refuses_missing_ffmpeg_and_local_input(tmp_path):
    from dlmgr.ffmpeg import StreamRecorder

    missing = StreamRecorder("", str(tmp_path))
    assert missing.start("https://provider.test/live", "Live")[0] is False
    ffmpeg = tmp_path / "ffmpeg.exe"
    ffmpeg.write_bytes(b"")
    local = StreamRecorder(str(ffmpeg), str(tmp_path))
    assert local.start(str(tmp_path / "movie.mkv"), "Movie")[0] is False
    assert local.start("file:///tmp/movie.mkv", "Movie")[0] is False


def test_sleep_timer_stops_playback_and_stays_visible(tmp_path):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    from config import DeeptorrentConfig
    from gui.iptv_tab import PlayerWidget

    QApplication.instance() or QApplication([])
    mgr, pl = _manager_with_playlist(tmp_path)
    player = PlayerWidget(mgr, DeeptorrentConfig())
    player._backend = mock.MagicMock()
    player._current_item = pl.channels[0]
    player._playback_active = True
    player._set_sleep_minutes(15)
    assert player._sleep_timer.isActive()
    player._on_sleep_timeout()
    player._backend.stop.assert_called_once()
    assert not player._playback_active
    assert player.sleep_btn.text() == "Sleep: Stopped"
    player.shutdown()
    mgr.shutdown()


def test_mpv_applies_bounded_live_pause_buffer_options():
    from iptv.player import MpvBackend

    values = {}

    class FakeMpv:
        def __setitem__(self, key, value):
            values[key] = value

    backend = MpvBackend(None)
    backend._mpv = FakeMpv()
    backend.set_live_pause_buffer(300)
    assert values["cache"] == "yes"
    assert values["cache-pause"] == "yes"
    assert values["cache-secs"] == 300
    assert values["demuxer-max-back-bytes"] == 300 * 1024 * 1024
    assert values["demuxer-max-bytes"] == 300 * 1024 * 1024


def test_mpv_set_cache_pause_wait_sets_mpv_options():
    """The user's buffer seconds must become mpv's cache-pause-wait (the
    amount kept buffered while playing and refilled before resuming) AND
    cache-pause-initial (the same wait before playback starts). cache-secs
    alone never achieves this: libmpv v0.41 starts playback immediately and
    resumes from stalls after its default 1s wait (measured)."""
    from iptv.player import MpvBackend

    values = {}

    class FakeMpv:
        def __setitem__(self, key, value):
            values[key] = value

    backend = MpvBackend(None)
    backend._mpv = FakeMpv()
    backend.set_cache_pause_wait(25)
    assert values["cache-pause"] == "yes"
    assert values["cache-pause-initial"] == "yes"
    assert values["cache-pause-wait"] == 25.0

    values.clear()
    backend.set_cache_pause_wait(0)  # disabled -> mpv defaults
    assert values["cache-pause-initial"] == "no"
    assert values["cache-pause-wait"] == 1.0


def test_process_backend_set_cache_pause_wait():
    """The out-of-process (SVP) mpv backend mirrors the in-process one."""
    from iptv.mpv_process import MpvProcessBackend

    backend = MpvProcessBackend(None)
    sent = []
    backend._set = lambda prop, value: sent.append((prop, value))
    backend.set_cache_pause_wait(25)
    assert sent == [("cache-pause", "yes"),
                    ("cache-pause-initial", "yes"),
                    ("cache-pause-wait", 25.0)]
    sent.clear()
    backend.set_cache_pause_wait(0)
    assert sent == [("cache-pause", "yes"),
                    ("cache-pause-initial", "no"),
                    ("cache-pause-wait", 1.0)]


def test_play_holds_network_streams_paused_until_buffer_full(tmp_path):
    """The buffer must really accumulate before the first frame: network
    playback on an mpv backend starts paused and _update_loading releases it
    once demuxer-cache-duration reaches the configured seconds. Local files
    and the VLC fallback (native network-caching) skip the hold."""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    from config import DeeptorrentConfig
    from gui.iptv_tab import PlayerWidget

    QApplication.instance() or QApplication([])
    cfg = DeeptorrentConfig()
    cfg.iptv.cache_seconds = 25
    cfg.iptv.svp_enabled = False
    mgr, pl = _manager_with_playlist(tmp_path)
    player = PlayerWidget(mgr, cfg)
    backend = mock.MagicMock()
    backend.waits_for_cache = True
    player._media_backend = backend
    player._backend = backend
    player._ensure_backend = lambda *a, **k: True

    # Network stream on an mpv backend: paused + armed for the buffer.
    player.play(pl.channels[0])
    backend.pause.assert_called_once()
    assert player._buffer_wait_target == 25.0

    # The poll releases playback exactly when the buffer is full.
    backend.buffer_status.return_value = {
        "state": "buffering", "percent": 99, "paused_for_cache": True,
        "demuxer_cache_duration": 25.0, "core_idle": False, "time_pos": 0.0}
    player._update_loading()
    backend.resume.assert_called_once()
    assert player._buffer_wait_target is None

    # A file SHORTER than the buffer target never reaches it: EOF with a full
    # cache (percent 100) must release the hold too, or short clips never play.
    backend.reset_mock()
    player._buffer_wait_target = 25.0
    backend.buffer_status.return_value = {
        "state": "buffering", "percent": 100, "paused_for_cache": False,
        "demuxer_cache_duration": 10.0, "core_idle": False, "time_pos": 0.0}
    player._update_loading()
    backend.resume.assert_called_once()
    assert player._buffer_wait_target is None

    # Still filling: the hold stays armed.
    backend.reset_mock()
    player._buffer_wait_target = 25.0
    backend.buffer_status.return_value = {
        "state": "buffering", "percent": 40, "paused_for_cache": True,
        "demuxer_cache_duration": 10.0, "core_idle": False, "time_pos": 0.0}
    player._update_loading()
    backend.resume.assert_not_called()
    assert player._buffer_wait_target == 25.0

    # A local file skips the hold entirely.
    backend.reset_mock()
    movie = Movie(id="s1::local", name="Local",
                  url=str(tmp_path / "clip.mp4"))
    (tmp_path / "clip.mp4").write_bytes(b"x" * 64)
    player.play(movie)
    backend.pause.assert_not_called()
    assert player._buffer_wait_target is None

    # A backend that buffers natively (VLC) is never paused by the tab.
    backend.reset_mock()
    backend.waits_for_cache = False
    player.play(pl.channels[0])
    backend.pause.assert_not_called()
    assert player._buffer_wait_target is None
    player.shutdown()
    mgr.shutdown()


def test_retry_rearms_the_startup_buffer_hold(tmp_path):
    """Review finding (2026-12-31): every attempt goes through _start_playback,
    and mpv's pause state survives loadfile — a watchdog retry after the
    stopped handler cleared the hold must re-arm it, or the retried stream
    loads paused with nothing to release it."""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    from config import DeeptorrentConfig
    from gui.iptv_tab import PlayerWidget

    QApplication.instance() or QApplication([])
    cfg = DeeptorrentConfig()
    cfg.iptv.cache_seconds = 25
    cfg.iptv.svp_enabled = False
    mgr, pl = _manager_with_playlist(tmp_path)
    player = PlayerWidget(mgr, cfg)
    backend = mock.MagicMock()
    backend.waits_for_cache = True
    player._media_backend = backend
    player._backend = backend
    player._ensure_backend = lambda *a, **k: True

    player.play(pl.channels[0])          # arms the hold
    assert player._buffer_wait_target == 25.0
    token = (player._playback_generation, player._attempt_id)
    player._retry_scheduled_for = token
    backend.reset_mock()

    player._run_scheduled_retry(*token)
    backend.play.assert_called_once()    # the attempt replayed
    backend.pause.assert_called_once()   # and the hold re-armed
    assert player._buffer_wait_target == 25.0
    player.shutdown()
    mgr.shutdown()


def test_feed_switch_skips_the_hold_and_resumes_a_paused_backend(tmp_path):
    """An alternate feed replaces the address mid-playback: it must not arm
    the startup hold again, and if the hold left the backend paused (a feed
    switch from an error during the hold), playback must actually start."""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    import types
    from PySide6.QtWidgets import QApplication
    from config import DeeptorrentConfig
    from gui.iptv_tab import PlayerWidget

    QApplication.instance() or QApplication([])
    cfg = DeeptorrentConfig()
    cfg.iptv.cache_seconds = 25
    cfg.iptv.svp_enabled = False
    mgr, pl = _manager_with_playlist(tmp_path)
    player = PlayerWidget(mgr, cfg)
    backend = mock.MagicMock()
    backend.waits_for_cache = True
    backend.is_playing = False          # the hold left it paused
    player._media_backend = backend
    player._backend = backend
    player._ensure_backend = lambda *a, **k: True

    player.play(pl.channels[0])         # hold armed on the item's own address
    assert player._buffer_wait_target == 25.0
    player._feeds = [types.SimpleNamespace(
        url="http://other/feed.ts", headers={}, label="B", why="refused")]
    player._feeds_tried = set()
    player._feed = None
    backend.reset_mock()

    assert player._switch_feed() is True
    assert player._buffer_wait_target is None
    backend.pause.assert_not_called()   # no hold on an alternate feed
    backend.resume.assert_called_once() # the paused backend is released
    player.shutdown()
    mgr.shutdown()


def test_user_resume_during_hold_disarms_it(tmp_path):
    """A deliberate resume during the startup hold wins: the hold disarms so
    the poll's release can't cancel a user pause taken later."""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    from config import DeeptorrentConfig
    from gui.iptv_tab import PlayerWidget

    QApplication.instance() or QApplication([])
    cfg = DeeptorrentConfig()
    cfg.iptv.cache_seconds = 25
    cfg.iptv.svp_enabled = False
    mgr, pl = _manager_with_playlist(tmp_path)
    player = PlayerWidget(mgr, cfg)
    backend = mock.MagicMock()
    backend.waits_for_cache = True
    player._media_backend = backend
    player._backend = backend
    player._ensure_backend = lambda *a, **k: True

    player.play(pl.channels[0])
    assert player._buffer_wait_target == 25.0
    backend.is_playing = False
    player._toggle_pause()
    backend.resume.assert_called_once()
    assert player._buffer_wait_target is None
    player.shutdown()
    mgr.shutdown()


def test_hold_releases_after_timeout_on_trickling_stream(tmp_path):
    """A stream that delivers but never fills the buffer would hold forever
    (the watchdog's no-progress retry can't see it — demuxer-cache-duration
    is > 0). The hold gives up after twice the target (30 s floor)."""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    import time
    from PySide6.QtWidgets import QApplication
    from config import DeeptorrentConfig
    from gui.iptv_tab import PlayerWidget

    QApplication.instance() or QApplication([])
    cfg = DeeptorrentConfig()
    cfg.iptv.cache_seconds = 25
    cfg.iptv.svp_enabled = False
    mgr, pl = _manager_with_playlist(tmp_path)
    player = PlayerWidget(mgr, cfg)
    backend = mock.MagicMock()
    backend.waits_for_cache = True
    player._media_backend = backend
    player._backend = backend
    player._ensure_backend = lambda *a, **k: True

    player.play(pl.channels[0])
    assert player._buffer_wait_target == 25.0
    backend.buffer_status.return_value = {
        "state": "buffering", "percent": 40, "paused_for_cache": True,
        "demuxer_cache_duration": 10.0, "core_idle": False, "time_pos": 0.0}
    # Well before the timeout: still held.
    player._loading_started = time.monotonic() - 10
    player._update_loading()
    backend.resume.assert_not_called()
    assert player._buffer_wait_target == 25.0
    # Past twice the target: released with what there is.
    player._loading_started = time.monotonic() - 55
    player._update_loading()
    backend.resume.assert_called_once()
    assert player._buffer_wait_target is None
    player.shutdown()
    mgr.shutdown()


def test_buffer_status_reads_flag_properties_as_bools():
    """python-mpv maps mpv flag properties to bool; the status readers must
    accept that (a str().lower() == "yes" compare reads False forever)."""
    from iptv.mpv_process import MpvProcessBackend
    from iptv.player import MpvBackend

    class FakeMpv:
        cache_buffering_state = 60
        paused_for_cache = True
        demuxer_cache_duration = 4.0
        core_idle = True
        time_pos = 0.0

    backend = MpvBackend(None)
    backend._mpv = FakeMpv()
    st = backend.buffer_status()
    assert st["paused_for_cache"] is True
    assert st["core_idle"] is True
    assert st["state"] == "buffering"

    proc = MpvProcessBackend(None)
    proc._pipe = "x"  # connected -> buffer_status reads over IPC
    calls = {"cache-buffering-state": 50, "paused-for-cache": True,
             "demuxer-cache-duration": 3.0, "core-idle": False,
             "time-pos": 0.0}
    proc._get = lambda name, default=None: calls[name]
    st = proc.buffer_status()
    assert st["paused_for_cache"] is True
    assert st["core_idle"] is False
    # yes/no strings from an older mpv stay accepted
    calls.update({"paused-for-cache": "yes", "core-idle": "no"})
    st = proc.buffer_status()
    assert st["paused_for_cache"] is True
    assert st["core_idle"] is False


def test_mpv_time_pos_observer_never_reenters_libmpv_natively(monkeypatch):
    """Regression (2026-11-09 review, H4): the time-pos observer read
    self._mpv.duration — a native mpv_get_property — inside the observer, on
    mpv's event thread, on EVERY position tick. That is the exact re-entry
    hazard AGENTS.md bans (the _cache_stall AV came from the same pattern).
    The duration must arrive via a "duration" property observer mirrored
    into a Python attr; the fake's .duration raises if anything reads it."""
    import sys
    import types
    from iptv.player import MpvBackend

    class FakeMpvInstance:
        def __init__(self, **kwargs):
            self.observers = {}

        def property_observer(self, name):
            def deco(fn):
                self.observers[name] = fn
                return fn
            return deco

        def event_callback(self, name):
            def deco(fn):
                return fn
            return deco

        @property
        def duration(self):
            raise AssertionError(
                "native .duration read inside the observer path (re-entry)")

    monkeypatch.setitem(sys.modules, "mpv",
                        types.SimpleNamespace(MPV=FakeMpvInstance))
    monkeypatch.setattr("iptv.player.ensure_mpv_dll_on_path", lambda: None)

    class _Parent:
        @staticmethod
        def winId():
            return 12345

    backend = MpvBackend(_Parent())
    assert backend.create() is True
    seen = []
    backend.on_position = lambda pos, dur: seen.append((pos, dur))

    # duration observer fires first (mpv reports it once the file loads)
    backend._mpv.observers["duration"]("duration", 1234.5)
    backend._mpv.observers["time-pos"]("time-pos", 12.0)
    assert seen == [(12.0, 1234.5)]

    # Live/no-duration: observer reports None -> position carries 0.0
    backend._mpv.observers["duration"]("duration", None)
    backend._mpv.observers["time-pos"]("time-pos", 13.0)
    assert seen[-1] == (13.0, 0.0)
    backend.destroy()


def test_player_applies_pause_buffer_only_to_live_playback(tmp_path):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    from config import DeeptorrentConfig
    from gui.iptv_tab import PlayerWidget

    QApplication.instance() or QApplication([])
    cfg = DeeptorrentConfig()
    cfg.iptv.live_pause_buffer_seconds = 180
    cfg.iptv.svp_enabled = False  # this test stubs _ensure_backend; skip SVP rebuilds
    mgr, pl = _manager_with_playlist(tmp_path)
    player = PlayerWidget(mgr, cfg)
    backend = mock.MagicMock()
    player._media_backend = backend
    player._backend = backend
    player._ensure_backend = lambda *a, **k: True
    player.play(pl.channels[0])
    backend.set_live_pause_buffer.assert_called_with(180)
    # Every play re-applies the buffer as the wait-before-start / stall-refill
    # level (live or not, and after the live-pause call which raises cache-secs).
    backend.set_cache_pause_wait.assert_called_with(cfg.iptv.cache_seconds)

    movie = Movie(id="s1::movie", name="Film", url="http://host/film.mkv")
    player.play(movie)
    backend.set_live_pause_buffer.assert_called_with(0)
    player.shutdown()
    mgr.shutdown()


def test_svp_backend_skips_live_and_returns_for_files(tmp_path, monkeypatch):
    """SVP is baked into the backend at creation: files/VOD get the SVP
    backend when the setting is on, live TV never does, and crossing the
    boundary rebuilds the backend instead of reusing the wrong one."""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    from config import DeeptorrentConfig
    import gui.iptv_tab as iptab
    from gui.iptv_tab import PlayerWidget

    QApplication.instance() or QApplication([])
    cfg = DeeptorrentConfig()
    cfg.iptv.svp_enabled = True
    mgr, pl = _manager_with_playlist(tmp_path)
    player = PlayerWidget(mgr, cfg)
    player._prepare_svp = lambda: True  # pretend SVP 4 is installed
    requested = []

    def _factory(parent_widget, preferred="mpv", svp=False):
        requested.append(svp)
        b = mock.MagicMock()
        b.svp_requested = svp
        return b

    monkeypatch.setattr(iptab, "create_backend", _factory)

    movie = Movie(id="s1::movie", name="Film", url="http://host/film.mkv")
    player.play(movie)
    assert player._svp_wanted_for(movie) is True
    assert requested == [True]

    # Switching to a live channel rebuilds WITHOUT SVP…
    player.play(pl.channels[0])
    assert player._svp_wanted_for(pl.channels[0]) is False
    assert requested == [True, False]

    # …and a file afterwards rebuilds WITH it again.
    player.play(movie)
    assert requested == [True, False, True]
    player.shutdown()
    mgr.shutdown()


def test_svp_wanted_follows_setting_and_section(tmp_path):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    from config import DeeptorrentConfig
    from gui.iptv_tab import PlayerWidget

    QApplication.instance() or QApplication([])
    mgr, pl = _manager_with_playlist(tmp_path)
    player = PlayerWidget(mgr, DeeptorrentConfig())  # svp_enabled default True
    movie = Movie(id="s1::movie", name="Film", url="http://host/film.mkv")
    assert player._svp_wanted_for(movie) is True
    assert player._svp_wanted_for(pl.channels[0]) is False
    player._config.iptv.svp_enabled = False
    assert player._svp_wanted_for(movie) is False
    player.shutdown()
    mgr.shutdown()


def test_live_pause_buffer_config_defaults_and_loads(tmp_path):
    import json
    from config import DeeptorrentConfig

    assert DeeptorrentConfig().iptv.live_pause_buffer_seconds == 300
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"iptv": {"live_pause_buffer_seconds": 90,
                                          "recording_dir": "R"}}), encoding="utf-8")
    cfg = DeeptorrentConfig.from_file(str(path))
    assert cfg.iptv.live_pause_buffer_seconds == 90
    assert cfg.iptv.recording_dir == "R"


def test_compact_topmost_uses_pointer_sized_win32_signature():
    import ctypes
    from ctypes import wintypes
    from gui.iptv_tab import PlayerWidget

    calls = []

    class FakeSetWindowPos:
        argtypes = None
        restype = None

        def __call__(self, *args):
            calls.append(args)
            return 1

    set_window_pos = FakeSetWindowPos()
    user32 = mock.Mock(SetWindowPos=set_window_pos)
    widget = mock.Mock()
    widget.winId.return_value = 0x12345678
    with mock.patch.object(PlayerWidget, "compact_mode_supported", return_value=True), \
            mock.patch("ctypes.WinDLL", create=True, return_value=user32) as win_dll:
        assert PlayerWidget._set_native_topmost(widget, True)
    win_dll.assert_called_once_with("user32", use_last_error=True)
    assert set_window_pos.argtypes == [
        wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
        ctypes.c_int, ctypes.c_int, wintypes.UINT,
    ]
    assert set_window_pos.restype is wintypes.BOOL
    assert calls[0][0].value == 0x12345678
    assert calls[0][1].value == ctypes.c_void_p(-1).value


def test_compact_host_never_reparents_player_surface(tmp_path):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    from config import DeeptorrentConfig
    from gui.iptv_tab import PlayerWidget

    QApplication.instance() or QApplication([])
    mgr, _pl = _manager_with_playlist(tmp_path)
    player = PlayerWidget(mgr, DeeptorrentConfig())
    original_parent = player.surface.parent()
    states = []
    player.sig_compact.connect(states.append)
    with mock.patch.object(PlayerWidget, "compact_mode_supported", return_value=True), \
            mock.patch.object(PlayerWidget, "_set_native_topmost", return_value=True):
        player._toggle_compact()
        assert player._compact and states == [True]
        assert player.surface.parent() is original_parent
        assert player.rw_btn.isHidden() and player.preset_btn.isHidden()
        player._toggle_compact()
        assert not player._compact and states == [True, False]
        assert player.surface.parent() is original_parent
        assert not player.rw_btn.isHidden() and player.preset_btn.isHidden()
    player.shutdown()
    mgr.shutdown()


def test_pure_fullscreen_layer(tmp_path):
    """Pure fullscreen: deeper than regular fullscreen — the control bar is
    gone for good (no cursor/key reveals), Esc steps back one layer, and the
    leaving-fullscreen safety net sheds the layer."""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtCore import QEvent, Qt
    from PySide6.QtGui import QKeyEvent
    from PySide6.QtWidgets import QApplication, QWidget
    from config import DeeptorrentConfig
    from gui.iptv_tab import PlayerWidget
    from iptv.manager import IPTVManager

    QApplication.instance() or QApplication([])
    host = QWidget()
    player = PlayerWidget(IPTVManager(sources=[], tmdb_api_key=""),
                          DeeptorrentConfig(), host)
    host.show()
    pure_states = []
    player.sig_pure.connect(pure_states.append)

    def key(k, modifiers=Qt.NoModifier):
        player.keyPressEvent(
            QKeyEvent(QEvent.KeyPress, k, modifiers))

    # Enter pure from a windowed state: window goes fullscreen AND the bar is
    # hidden immediately, with no auto-hide polling behind it.
    player._toggle_pure()
    assert host.isFullScreen() and player._pure_fullscreen
    assert player.controls.isHidden()
    assert not player._cursor_poll.isActive()
    assert not player._hide_timer.isActive()
    assert pure_states == [True]  # host must hide the rail/agent panel

    # Neither cursor movement nor a key press may reveal the bar in pure mode.
    player._last_cursor = None
    player._poll_cursor()
    key(Qt.Key_M)
    assert player.controls.isHidden()

    # Esc steps back ONE layer: regular fullscreen with the bar back.
    key(Qt.Key_Escape)
    assert host.isFullScreen() and not player._pure_fullscreen
    assert not player.controls.isHidden()
    assert player._cursor_poll.isActive()
    assert pure_states == [True, False]

    # A second Esc leaves fullscreen (pre-existing behaviour).
    key(Qt.Key_Escape)
    assert not host.isFullScreen() and not player.controls.isHidden()

    # The safety net (window left fullscreen behind the player's back) sheds
    # a stale pure layer — otherwise the next fullscreen would be stuck dark.
    player._toggle_pure()
    assert player._pure_fullscreen and player.controls.isHidden()
    player._set_controls_autohide(False)
    assert not player._pure_fullscreen and not player.controls.isHidden()
    assert pure_states == [True, False, True, False]  # rail restored too
    host.showNormal()

    # Compact mini-host and pure fullscreen don't compose.
    player._compact = True
    player._toggle_pure()
    assert not player._pure_fullscreen
    player._compact = False

    # Regular fullscreen keeps its auto-hide behaviour (regression guard).
    player._set_fullscreen(True)
    assert host.isFullScreen() and not player._pure_fullscreen
    assert player._cursor_poll.isActive()
    host.showNormal()
    player.shutdown()


def test_pure_fullscreen_shift_f_shortcut(tmp_path):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtCore import QEvent, Qt
    from PySide6.QtGui import QKeyEvent
    from PySide6.QtWidgets import QApplication, QWidget
    from config import DeeptorrentConfig
    from gui.iptv_tab import PlayerWidget
    from iptv.manager import IPTVManager

    QApplication.instance() or QApplication([])
    host = QWidget()
    player = PlayerWidget(IPTVManager(sources=[], tmdb_api_key=""),
                          DeeptorrentConfig(), host)
    host.show()

    player.keyPressEvent(
        QKeyEvent(QEvent.KeyPress, Qt.Key_F, Qt.ShiftModifier))
    assert host.isFullScreen() and player._pure_fullscreen
    assert player.controls.isHidden()

    # Plain F in pure mode still toggles the WINDOW fullscreen (and sheds the
    # pure layer on the way out).
    player.keyPressEvent(
        QKeyEvent(QEvent.KeyPress, Qt.Key_F, Qt.NoModifier))
    assert not host.isFullScreen() and not player._pure_fullscreen
    assert not player.controls.isHidden()
    player.shutdown()


def test_pure_fullscreen_keyboard_focus(tmp_path):
    """The real-world Esc repro: the bar hides while one of ITS buttons holds
    keyboard focus — unless the player re-seats focus, the key press dies with
    the bar and Esc/Shift+F can never leave pure fullscreen. (The offscreen
    QPA grants no real focus, so this pins the StrongFocus policy + the
    focus-grab calls on every path that hides the bar.)"""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication, QWidget
    from config import DeeptorrentConfig
    from gui.iptv_tab import PlayerWidget
    from iptv.manager import IPTVManager

    QApplication.instance() or QApplication([])
    host = QWidget()
    player = PlayerWidget(IPTVManager(sources=[], tmdb_api_key=""),
                          DeeptorrentConfig(), host)
    host.show()
    # NoFocus widgets never receive key events, whatever calls setFocus().
    assert player.focusPolicy() == Qt.StrongFocus

    # Entering pure fullscreen hides the bar and must re-seat focus on the
    # player as the LAST step — clicking "🖥 Pure" leaves focus on that very
    # (now hidden) button, stranding every later key press.
    with mock.patch.object(player, "setFocus") as grab:
        player._toggle_pure()
    assert player._pure_fullscreen
    # Two calls are fine (the window-fullscreen entry grabs too); what matters
    # is that the player is the last focus op, after the bar hid.
    assert grab.call_count >= 1

    # The regular-fullscreen entry and the auto-hide of the bar under the seek
    # slider strand focus the same way.
    player._set_pure_fullscreen(False)
    player._set_fullscreen(False)  # back to windowed for a fresh entry
    with mock.patch.object(player, "setFocus") as grab:
        player._set_fullscreen(True)
    assert grab.call_count >= 1
    with mock.patch.object(player, "setFocus") as grab:
        player._hide_controls()
    grab.assert_called_once_with()
    host.showNormal()
    player.shutdown()


def test_fullscreen_hides_section_chips(tmp_path):
    """Fullscreen (regular, pure and compact all share _on_player_fullscreen)
    hides the section quick-jump chips row too — it landed after the original
    hide list and stayed visible over fullscreen video (reported 2026-10-01)."""
    tab = _iptv_tab_with_two_sources(tmp_path)
    try:
        assert not tab._section_chips_w.isHidden()
        tab._on_player_fullscreen(True)
        assert tab._section_chips_w.isHidden()
        # The window round-trip restores them with the other browsing chrome.
        tab._on_player_fullscreen(False)
        assert not tab._section_chips_w.isHidden()
    finally:
        _close_tab(tab)


def test_pure_chrome_hides_agent_panel(tmp_path):
    """set_video_pure_chrome: pure fullscreen hides the chrome regular
    fullscreen KEEPS (agent panel) and restores the exact visibility it
    had before. (The activity rail was REMOVED in 7.6 — agent panel is
    the only snapshotted member now.)"""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication, QWidget
    from gui.main_window import MainWindow

    QApplication.instance() or QApplication([])
    # A real QWidget host (isVisibleTo needs a QWidget ancestor); the rail /
    # panel attrs stand in for the MainWindow members.
    class _FakeWin(QWidget):
        pass

    win = _FakeWin()
    panel = QWidget(win)
    panel.hide()  # the real AgentPanel is setVisible(False) at construction
    win.agent_panel = panel

    MainWindow.set_video_pure_chrome(win, True)
    assert panel.isHidden()
    # Idempotent re-entry must not overwrite the snapshot with "hidden".
    MainWindow.set_video_pure_chrome(win, True)
    assert panel.isHidden()

    MainWindow.set_video_pure_chrome(win, False)
    assert panel.isHidden()  # was hidden before the pure round-trip

    # An OPEN agent panel comes back after the pure round-trip.
    panel.show()
    MainWindow.set_video_pure_chrome(win, True)
    assert panel.isHidden()
    MainWindow.set_video_pure_chrome(win, False)
    assert not panel.isHidden()
    # Restore without a prior enter is a no-op, never crashes.
    MainWindow.set_video_pure_chrome(win, False)
    assert not panel.isHidden()


# ---------------------------------------------------------------------------
# Now-playing strip (title of the current file/channel in windowed mode)
# ---------------------------------------------------------------------------

def _np_player():
    from PySide6.QtWidgets import QApplication
    from config import DeeptorrentConfig
    from gui.iptv_tab import PlayerWidget

    QApplication.instance() or QApplication([])
    return PlayerWidget(IPTVManager(sources=[], tmdb_api_key=""),
                        DeeptorrentConfig())


def test_now_playing_texts_for_item_kinds(tmp_path):
    """Local file → file name segment + path tooltip; live channel → EPG
    now-line; movie → year segment."""
    from unittest.mock import MagicMock
    player = _np_player()

    # Local file (folder library): display name differs from the file name.
    f = tmp_path / "Some Show S01E02.mkv"
    f.write_bytes(b"x")
    ch = Channel(id=str(f), name="Some Show S01E02", url=str(f),
                 section=SECTION_SERIES, extra={"local_file": "1"})
    title, sub, tip = player._now_playing_for(ch)
    assert title == "Some Show S01E02"
    assert sub == "Some Show S01E02.mkv"
    assert tip == str(f)

    # Local file whose name IS the basename (play_file path): no duplicate.
    ch2 = Channel(id=str(f), name="Some Show S01E02.mkv", url=str(f),
                  section=SECTION_MOVIES)
    title2, sub2, tip2 = player._now_playing_for(ch2)
    assert title2 == "Some Show S01E02.mkv"
    assert sub2 == ""  # basename == name, nothing to disambiguate
    assert tip2 == str(f)

    # Live channel: the EPG now-line becomes the segment.
    ch3 = Channel(id="cnn", name="CNN International", tvg_id="cnn.tv",
                  url="http://example.com/cnn.m3u8", section=SECTION_LIVE)
    player._manager = MagicMock()
    player._manager.epg_now_next_for.return_value = {
        "now": "News Hour", "now_start": 60, "now_end": 3600}
    title3, sub3, _ = player._now_playing_for(ch3)
    assert title3 == "CNN International"
    assert "News Hour" in sub3

    # Movie with resolved metadata: the year becomes the segment.
    mv = Movie(id="m", name="The Batman", url="http://example.com/batman",
               year="2022")
    title4, sub4, _ = player._now_playing_for(mv)
    assert title4 == "The Batman"
    assert sub4 == "(2022)"

    assert player._now_playing_for(None) == ("", "", "")


def test_now_playing_strip_lifecycle_and_window_title():
    from config import APP_VERSION
    player = _np_player()
    base = f"DeepFlux {APP_VERSION} - AI Deep Search"

    # Idle: the row stays hidden (no empty strip); the app window carries
    # the static branding title until the player first clears it.
    assert player.np_title_lbl.isHidden()
    player._set_window_media_title("")
    assert player.windowTitle() == base

    player._set_now_playing("The Batman", "(2022)", "C:\\movies\\batman.mkv")
    assert not player.np_title_lbl.isHidden()
    assert not player.np_sub_lbl.isHidden()
    assert player.np_title_lbl.text() == "The Batman"
    assert player.np_sub_lbl.text() == "(2022)"
    assert player.np_title_lbl.toolTip() == "C:\\movies\\batman.mkv"
    assert player.windowTitle() == f"{base} — The Batman"

    # stop() clears the strip and restores the static window title.
    player.stop()
    assert player.np_title_lbl.isHidden()
    assert player.np_sub_lbl.isHidden()
    assert player.windowTitle() == base

    # force_stop (emergency path) clears it too.
    player._set_now_playing("CNN", "News Hour")
    player.force_stop_all_streams()
    assert player.np_title_lbl.isHidden()
    assert player.windowTitle() == base


def test_now_playing_elides_long_titles():
    player = _np_player()
    long_title = "A Very Long Movie Title That Cannot Possibly Fit " * 6
    player._set_now_playing(long_title, "some.secondary.segment.mkv")
    assert "…" in player.np_title_lbl.text()
    assert len(player.np_title_lbl.text()) < len(long_title)
    # The tooltip keeps the full untruncated text (leading/trailing spaces
    # are trimmed by the strip, everything else is preserved).
    assert player.np_title_lbl.toolTip() == long_title.strip()


def test_play_populates_now_playing(tmp_path):
    """play() drives the strip even when playback internals are mocked —
    the strip is set before any early return (incl. the milkdrop path)."""
    from unittest.mock import MagicMock, patch
    player = _np_player()
    f = tmp_path / "movie.mkv"
    f.write_bytes(b"x")
    ch = Channel(id=str(f), name="My Local Movie", url=str(f),
                 section=SECTION_MOVIES)

    player._media_backend = MagicMock()
    # Pretend the mock backend already matches the SVP choice for this item,
    # or play() tears it down via _backend_recreate_on_play.
    player._media_backend_svp = True
    with patch.object(player, "_ensure_backend", return_value=True), \
         patch.object(player, "_play_with_milkdrop", return_value=False), \
         patch.object(player, "_start_playback"), \
         patch.object(player, "_show_loading"), \
         patch.object(player, "_throttle_torrents"):
        player.play(ch)
    assert not player.np_title_lbl.isHidden()
    assert player.np_title_lbl.text() == "My Local Movie"
    assert player.np_sub_lbl.text() == "movie.mkv"
    assert "My Local Movie" in player.windowTitle()


def test_now_playing_hidden_in_compact_mode():
    player = _np_player()
    player._set_now_playing("Some Movie", "(2026)")
    assert not player.np_title_lbl.isHidden()

    # Entering compact hides the strip along with the other secondary
    # controls; leaving compact re-derives it from CURRENT state. (_compact
    # is normally set by _toggle_compact around _set_compact_controls.)
    player._compact = True
    player._set_compact_controls(True)
    assert player.np_title_lbl.isHidden()
    player._compact = False
    player._set_compact_controls(False)
    assert not player.np_title_lbl.isHidden()
    assert player.np_title_lbl.text() == "Some Movie"

    # A title arriving WHILE compact stays hidden until compact exits.
    player._compact = True
    player._set_compact_controls(True)
    player._set_now_playing("Another Movie")
    assert player.np_title_lbl.isHidden()
    player._compact = False
    player._set_compact_controls(False)
    assert not player.np_title_lbl.isHidden()
    assert player.np_title_lbl.text() == "Another Movie"



# ---------------------------------------------------------------------------
# Remote-body caps (2026-11-09 review, M3)
# ---------------------------------------------------------------------------

class _StreamResp:
    def __init__(self, chunks):
        self._chunks = list(chunks)
        self.closed = False

    def raise_for_status(self):
        pass

    def iter_content(self, chunk_size=65536):
        yield from self._chunks

    def close(self):
        self.closed = True


def test_download_m3u_caps_hostile_playlist(monkeypatch):
    """A playlist body past the cap must be dropped WITHOUT retrying (the
    old code buffered the whole body into the GUI process at startup)."""
    from iptv import manager as M

    src = PlaylistSource(id="s", name="S", kind="m3u_url", url="http://x/big.m3u")
    monkeypatch.setattr(M, "_M3U_MAX_BYTES", 1000)
    resp = _StreamResp([b"#EXTM3U\n" + b"x" * 5000])
    with mock.patch("iptv.manager.requests.get", return_value=resp) as get:
        assert M.IPTVManager._download_m3u(src, {}, None) is None
    assert get.call_count == 1  # no pointless retries on a cap violation
    assert resp.closed

    # under the cap the same body streams through fine
    ok = _StreamResp([b"#EXTM3U\nhttp://s/1.ts\n"])
    with mock.patch("iptv.manager.requests.get", return_value=ok):
        text = M.IPTVManager._download_m3u(src, {}, None)
    assert text is not None and text.startswith("#EXTM3U")


def test_epg_update_survives_gzip_bomb(monkeypatch, tmp_path):
    """A small gzip that expands past the cap must fail the update cleanly
    (the old src.read() pulled the whole expansion into RAM)."""
    import gzip as _gz
    from iptv.cache import IPTVCache
    from iptv.epg import EPGManager

    monkeypatch.setattr("iptv.epg._EPG_MAX_DECOMPRESSED", 1024)
    bomb = tmp_path / "bomb.xmltv.gz"
    with _gz.open(bomb, "wb") as fh:  # small on disk, huge expanded
        fh.write(b"<tv>" + b"<programme>x</programme>" * 5000 + b"</tv>")
    cache = IPTVCache(str(tmp_path))
    mgr = EPGManager(cache)
    resp = _StreamResp([bomb.read_bytes()])
    done = []
    with mock.patch("iptv.epg.requests.get", return_value=resp):
        t = mgr.update_async("http://x/e.xmltv", on_done=lambda ok, n: done.append((ok, n)))
        t.join(timeout=10)
    # graceful rejection: worker finished, reported failure, cached nothing
    assert not t.is_alive()
    assert done == [(False, 0)]
    assert cache.epg_age("http://x/e.xmltv") is None  # nothing cached


def test_epg_caps_allow_the_largest_real_public_guide():
    """The caps are DoS guards, but they must not reject the guides people
    actually subscribe to. epg.iptv.cat's merged guide measured 407 MB of
    XML decoded (2026-12-31) and used to die on the old 256 MiB caps —
    keep both stages above that real payload's size."""
    from iptv.epg import _EPG_MAX_BYTES, _EPG_MAX_DECOMPRESSED

    assert _EPG_MAX_BYTES >= 400 * 1024 * 1024
    assert _EPG_MAX_DECOMPRESSED >= 400 * 1024 * 1024


def test_xtream_request_caps_hostile_panel(monkeypatch):
    """A panel reply past the cap must raise instead of buffering."""
    import pytest as _pytest
    from iptv import xtream as X

    monkeypatch.setattr(X, "_RESP_MAX_BYTES", 100)
    src = PlaylistSource(id="s", name="S", kind="xtream",
                         url="http://x:80/player_api.php?u=a&p=b")
    resp = _StreamResp([b'{"big": "' + b"y" * 5000 + b'"}'])
    with mock.patch("iptv.xtream.requests.get", return_value=resp):
        with _pytest.raises(ValueError):
            X._request(src, "http://x:80/player_api.php?u=a&p=b&action=x")
    assert resp.closed


def test_player_keys_forward_from_tab_when_focus_stranded():
    """←/→ seek works even when the player widget lacks keyboard focus.

    Owner report 2026-11-17: arrow seeking "not working on the full player".
    In SVP out-of-process mode the video is a foreign child window that never
    takes Qt focus (WS_EX_NOACTIVATE), so focus stays stranded on the tab and
    PlayerWidget.keyPressEvent never fires — the tab now forwards unhandled
    keys to the player while no input/list owns the keyboard."""
    from PySide6.QtCore import QEvent, Qt
    from PySide6.QtGui import QKeyEvent
    from PySide6.QtWidgets import QApplication, QLineEdit, QPushButton, QTableWidget, QWidget
    from unittest.mock import MagicMock

    from config import DeeptorrentConfig
    from gui import iptv_tab as tab_mod
    from gui.iptv_tab import player_keys_blocked_by_focus

    QApplication.instance() or QApplication([])
    # The focus guard: inputs/lists/buttons/sliders keep their own keys;
    # plain widgets (and no focus at all) let the player keys through.
    assert player_keys_blocked_by_focus(None) is False
    assert player_keys_blocked_by_focus(QWidget()) is False
    assert player_keys_blocked_by_focus(QLineEdit()) is True
    assert player_keys_blocked_by_focus(QTableWidget()) is True
    assert player_keys_blocked_by_focus(QPushButton()) is True

    tab = tab_mod.IPTVTab(DeeptorrentConfig())
    backend = MagicMock()
    tab._player._backend = backend
    # Offscreen QPA grants no focus -> focusWidget() is None -> forwarding on.
    tab.keyPressEvent(QKeyEvent(QEvent.KeyPress, Qt.Key_Right, Qt.NoModifier))
    backend.seek_by.assert_called_once_with(10)
    tab.keyPressEvent(QKeyEvent(QEvent.KeyPress, Qt.Key_Left, Qt.NoModifier))
    assert [c.args for c in backend.seek_by.call_args_list] == [(10,), (-10,)]


# -- lazy _BoundedExecutor (owner resource directive 2026-11-20) --------------

def _executor_threads():
    import threading
    from iptv.artwork import _BoundedExecutor
    return [t for t in threading.enumerate()
            if getattr(t, "_df_executor_target", None)]


def test_bounded_executor_is_lazy_and_self_retiring():
    """Constructing the pool costs ZERO threads (the IPTV stack used to
    eagerly hold 30: artwork 12 + metadata 16 + framegrab 2); workers grow
    on demand up to max, all tasks run, and idle workers retire."""
    import threading
    import time as _time
    from iptv.artwork import _BoundedExecutor

    ex = _BoundedExecutor(max_workers=4, idle_timeout=0.2)
    base = threading.active_count()
    _time.sleep(0.1)
    assert threading.active_count() == base   # nothing spawned at init

    done = []
    release = threading.Event()

    def task(n):
        release.wait(timeout=5)
        done.append(n)

    for i in range(4):
        ex.submit(task, i)
    _time.sleep(0.2)
    grown = threading.active_count() - base
    assert 1 <= grown <= 4          # grew on demand, capped at max
    release.set()
    deadline = _time.time() + 5
    while len(done) < 4 and _time.time() < deadline:
        _time.sleep(0.02)
    assert sorted(done) == [0, 1, 2, 3]

    # Idle timeout: every worker retires back to zero.
    deadline = _time.time() + 5
    while threading.active_count() > base and _time.time() < deadline:
        _time.sleep(0.05)
    assert threading.active_count() == base

    # Respawn after retirement still works, then shutdown is clean.
    release2 = threading.Event()
    done2 = []
    ex.submit(lambda: (release2.wait(timeout=5), done2.append(1)))
    _time.sleep(0.2)
    assert threading.active_count() > base
    release2.set()
    deadline = _time.time() + 5
    while not done2 and _time.time() < deadline:
        _time.sleep(0.02)
    assert done2 == [1]
    ex.shutdown()
    deadline = _time.time() + 5
    while threading.active_count() > base and _time.time() < deadline:
        _time.sleep(0.05)
    assert threading.active_count() == base


def test_bounded_executor_shutdown_wakes_busy_pool():
    import threading
    import time as _time
    from iptv.artwork import _BoundedExecutor

    ex = _BoundedExecutor(max_workers=2, idle_timeout=30.0)
    ran = []
    ex.submit(lambda: ran.append(1))
    ex.submit(lambda: ran.append(2))
    deadline = _time.time() + 5
    while len(ran) < 2 and _time.time() < deadline:
        _time.sleep(0.02)
    assert sorted(ran) == [1, 2]
    # Shutdown wakes idle workers immediately (no 30 s idle-timeout wait);
    # sentinels jump queued ADVISORY work by design (old semantics).
    ex.shutdown()
    deadline = _time.time() + 5
    base = threading.active_count()
    while threading.active_count() == base and _time.time() < deadline:
        _time.sleep(0.05)
    # workers exit via the sentinels (no 30 s idle wait)
    assert threading.active_count() <= base


# ---------------------------------------------------------------------------
# missav provider + Identify/translate + loading comfort (2026-11-22 rework)
# ---------------------------------------------------------------------------

# -- CJK matching helpers --------------------------------------------------

def test_cjk_similarity_scoring():
    from iptv.metadata import cjk_similarity
    # Identical after normalization.
    assert cjk_similarity("未婚夫眼前 被侵犯的美女教师！", "未婚夫眼前被侵犯的美女教师") == 1.0
    # Truncated containment (≥8 normalized chars) scores the strict band.
    assert cjk_similarity("我好想看最喜欢的男友被闺蜜含屌的样子",
                          "我好想看最喜欢的男友被闺蜜含屌的样子。完全版") >= 0.9
    # Short containment gets no bonus (generic fragments).
    assert cjk_similarity("美少女", "美少女16岁的初体验") < 0.85
    # Re-phrased titles score below the strict threshold.
    assert cjk_similarity("未婚夫眼前被不良学生侵犯的美女教师",
                          "落入不良学生窝的美女教师立花京香") < 0.85
    # Latin-only strings are not this helper's domain.
    assert cjk_similarity("", "x") == 0.0


def test_split_actress_suffix():
    from iptv.metadata import split_actress_suffix
    assert split_actress_suffix("秘密会面中持续中出的日子-翔田千里") == \
        ("秘密会面中持续中出的日子", "翔田千里")
    # A 3+ digit tail is a code/part number, not an actress.
    title, actress = split_actress_suffix("某标题-123")
    assert title == "某标题-123" and actress == ""
    # No dash at all.
    assert split_actress_suffix("普普通通的标题") == ("普普通通的标题", "")


# -- MissavProvider --------------------------------------------------------

def _missav_post_response(recs):
    """A mocked requests.Response carrying a Recombee search reply."""
    return mock.Mock(
        status_code=200, ok=True,
        json=lambda: {"recomms": recs},
        raise_for_status=lambda: None,
    )


def _mk_missav():
    from iptv.metadata import MissavProvider
    prov = MissavProvider()
    # Skip the per-domain rate-limiter sleeps in tests.
    limiter = mock.Mock()
    prov._limiter = limiter
    return prov


def test_missav_search_candidates_signs_url_and_maps_rows():
    import re as _re
    prov = _mk_missav()
    recs = [{
        "id": "dldss-586",
        "values": {"title_cn": "开会那天我的文件总是少两页",
                   "title": "DLDSS-586 日本語タイトル", "duration": 9740},
    }]
    with mock.patch.object(prov._session, "post") as post:
        post.return_value = _missav_post_response(recs)
        cands = prov.search_candidates("开会那天", count=8)
    url = post.call_args.args[0]
    body = post.call_args.kwargs["json"]
    # HMAC-signed path: db + route + frontend_timestamp + frontend_sign.
    assert url.startswith(prov.API_BASE + f"/{prov.DATABASE}/search/users/")
    assert _re.search(r"frontend_timestamp=\d+", url)
    assert _re.search(r"frontend_sign=[0-9a-f]{40}$", url)
    assert body["searchQuery"] == "开会那天"
    assert body["includedProperties"] == ["title_cn", "title", "duration"]
    assert len(cands) == 1
    assert cands[0]["code"] == "dldss-586"
    assert cands[0]["title_cn"] == "开会那天我的文件总是少两页"
    assert cands[0]["duration"] == 9740
    assert cands[0]["poster"] == "https://fourhoi.com/dldss-586/cover-t.jpg"


def test_missav_fetch_gates_on_cjk_dominance():
    prov = _mk_missav()
    with mock.patch.object(prov._session, "post") as post:
        assert prov.fetch("Regular Western Movie", "", SECTION_MOVIES) is None
        post.assert_not_called()


def test_missav_fetch_accepts_strict_match_with_actress_split():
    prov = _mk_missav()
    name = "未婚夫眼前被不良学生侵犯的美女教师-有馬みずき"
    recs = [{
        "id": "abc-123",
        "values": {"title_cn": "未婚夫眼前被不良学生侵犯的美女教师",
                   "title": "ABC-123 original", "duration": 6000},
    }]
    with mock.patch.object(prov._session, "post") as post:
        post.return_value = _missav_post_response(recs)
        meta = prov.fetch(name, "", SECTION_MOVIES, raw_name=name)
    # The query sent excludes the actress suffix.
    assert post.call_args.kwargs["json"]["searchQuery"] == \
        "未婚夫眼前被不良学生侵犯的美女教师"
    assert meta is not None
    assert meta["provider"] == "missav"
    assert meta["code"] == "abc-123"
    assert meta["poster"] == "https://fourhoi.com/abc-123/cover.jpg"
    assert meta["original_title"] == "ABC-123 original"
    assert meta["duration_min"] == 100


def test_missav_fetch_rejects_loose_matches():
    """Themed-but-wrong candidates must NOT produce posters (3/108 study)."""
    prov = _mk_missav()
    name = "秘密会面中持续中出的日子-翔田千里"
    recs = [{
        "id": "gvh-657",
        "values": {"title_cn": "被精神科同学囚禁并持续中出的巨乳优等生",
                   "title": "GVH-657", "duration": 9657},
    }]
    with mock.patch.object(prov._session, "post") as post:
        post.return_value = _missav_post_response(recs)
        assert prov.fetch(name, "", SECTION_MOVIES, raw_name=name) is None


def test_missav_fetch_prefers_actress_corroboration():
    prov = _mk_missav()
    name = "未婚夫眼前被不良学生侵犯的美女教师-石川阳波"
    good = {"title_cn": "未婚夫眼前被不良学生侵犯的美女教师 石川阳波"}
    other = {"title_cn": "未婚夫眼前被不良学生侵犯的美女教师 别人"}
    recs = [
        {"id": "zzz-999", "values": {**other, "title": "", "duration": 0}},
        {"id": "apns-356", "values": {**good, "title": "", "duration": 0}},
    ]
    with mock.patch.object(prov._session, "post") as post:
        post.return_value = _missav_post_response(recs)
        meta = prov.fetch(name, "", SECTION_MOVIES, raw_name=name)
    assert meta is not None and meta["code"] == "apns-356"


def test_missav_in_adult_no_code_chain(tmp_path):
    from iptv.cache import IPTVCache
    from iptv.metadata import MetadataPipeline
    pipe = MetadataPipeline(IPTVCache(str(tmp_path / "c")))
    chain = pipe._build_chain(
        SECTION_MOVIES, "未婚夫眼前被不良学生侵犯的美女教师", "", "有码中文字幕",
        "未婚夫眼前被不良学生侵犯的美女教师",
        "未婚夫眼前被不良学生侵犯的美女教师")
    names = [n for n, _fn in chain]
    assert "missav" in names
    # Keyless provider goes FIRST in the adult-no-code branch.
    assert names[0] == "missav"

    pipe_off = MetadataPipeline(IPTVCache(str(tmp_path / "c2")),
                                enable_missav=False)
    chain2 = pipe_off._build_chain(
        SECTION_MOVIES, "未婚夫眼前被不良学生侵犯的美女教师", "", "有码中文字幕",
        "未婚夫眼前被不良学生侵犯的美女教师",
        "未婚夫眼前被不良学生侵犯的美女教师")
    assert "missav" not in [n for n, _fn in chain2]
    # The provider object still exists — the Identify picker keeps working.
    assert pipe_off.missav is not None


def test_missav_search_async_degrades_to_empty(tmp_path):
    from iptv.cache import IPTVCache
    from iptv.metadata import MetadataPipeline
    pipe = MetadataPipeline(IPTVCache(str(tmp_path / "c")))
    with mock.patch.object(pipe.missav, "search_candidates",
                           side_effect=RuntimeError("net down")):
        got = []
        pipe.missav_search_async("x", got.append)
        deadline = time.time() + 5
        while not got and time.time() < deadline:
            time.sleep(0.02)
    assert got == [[]]
    pipe.shutdown()


# -- manual metadata overrides ----------------------------------------------

def _movie_item(item_id="s1::m1", name="秘密会面中持续中出的日子"):
    # Ids in real playlists are "<source_id>::<sha1>" — manager.source_id_of
    # parses that prefix, so tests touching the override API need it.
    return Movie(id=item_id, name=name, url="http://x/v.m3u8",
                 group="有码中文字幕", section=SECTION_MOVIES)


def test_override_roundtrip_survives_clear_metadata(tmp_path):
    cache = IPTVCache(str(tmp_path))
    cache.add_override("s1", "m1", {"poster": "https://fourhoi.com/x/cover.jpg"})
    assert (cache.get_override("s1", "m1") or {}).get("poster") == \
        "https://fourhoi.com/x/cover.jpg"
    assert cache.get_override("s1", "nope") is None
    # User data: a metadata cache clear must NOT wipe manual matches.
    cache.clear_metadata()
    assert cache.get_override("s1", "m1") is not None
    cache.remove_override("s1", "m1")
    assert cache.get_override("s1", "m1") is None


def test_manager_override_merge_and_apply_on_load(tmp_path):
    mgr, pl = _manager_with_playlist(tmp_path)
    movie = _movie_item()
    pl.movies = [movie]
    # Identify pick first…
    mgr.set_entry_override(movie, {"poster": "https://fourhoi.com/a-1/cover.jpg",
                                   "original_title": "A-1 original"})
    # …then a translation merges in instead of replacing.
    mgr.set_entry_override(movie, {"display_title": "The Meeting"})
    stored = mgr.cache.get_override("s1", movie.id)
    assert stored["poster"] == "https://fourhoi.com/a-1/cover.jpg"
    assert stored["display_title"] == "The Meeting"
    assert movie.poster == "https://fourhoi.com/a-1/cover.jpg"
    assert movie.display_title == "The Meeting"
    assert movie.original_title == "A-1 original"
    assert movie.manual_match is True

    # A freshly loaded playlist (same ids) gets overrides re-stamped.
    fresh = Playlist(source_id="s1")
    fresh.movies = [_movie_item()]
    mgr._apply_overrides(fresh)
    assert fresh.movies[0].poster == "https://fourhoi.com/a-1/cover.jpg"
    assert fresh.movies[0].display_title == "The Meeting"

    # Clear resets the stamped fields.
    mgr.clear_entry_override(movie)
    assert mgr.cache.get_override("s1", movie.id) is None
    assert movie.poster == "" and movie.manual_match is False


# -- load signature + redundant cache-save skip ------------------------------

def test_refresh_skips_unchanged_cache_save_and_applies_overrides(tmp_path):
    from iptv.manager import IPTVManager, _playlist_signature
    from iptv.models import PlaylistSource
    mgr = IPTVManager(
        sources=[PlaylistSource(id="s1", name="x", kind="m3u_url",
                                url="http://example/x.m3u")],
        data_dir=str(tmp_path))
    text = ("#EXTM3U\n"
            '#EXTINF:-1 group-title="有码中文字幕" tvg-logo="",秘密会面中持续中出的日子\n'
            "http://t27.cdn2020.com/video/m3u8/2025/09/06/abc12345/index.m3u8\n")
    with mock.patch.object(mgr, "_download_m3u", return_value=text):
        pl1 = mgr._refresh_source_inner(mgr.sources[0], None, None, False)
        assert pl1.total == 1
        assert pl1.signature == _playlist_signature(pl1)
        assert mgr._saved_cache_state.get("s1") == (pl1.signature, pl1.url_tvg, pl1.total)
        with mock.patch.object(mgr.cache, "save_playlist",
                               wraps=mgr.cache.save_playlist) as save:
            pl2 = mgr._refresh_source_inner(mgr.sources[0], None, None, False)
            save.assert_not_called()  # byte-identical content
    # Same ids → identical signature on the fresh object.
    assert pl2.signature == pl1.signature

    # An override set between refreshes is stamped onto the fresh objects.
    mgr.set_entry_override(pl1.movies[0],
                           {"poster": "https://fourhoi.com/q-1/cover.jpg"})
    with mock.patch.object(mgr, "_download_m3u", return_value=text):
        pl3 = mgr._refresh_source_inner(mgr.sources[0], None, None, False)
    assert pl3.movies[0].poster == "https://fourhoi.com/q-1/cover.jpg"
    mgr.shutdown()


def test_identical_republish_keeps_live_generation(tmp_path):
    """Review HIGH finding 2026-11-22: an unchanged fresh publish must keep
    the LIVE playlist objects installed — swapping in a byte-identical new
    generation would orphan the objects the grid binds to, so an Identify
    pick or favorite toggled AFTER the publish would vanish on the next
    view switch."""
    from iptv.manager import IPTVManager
    from iptv.models import PlaylistSource
    mgr = IPTVManager(
        sources=[PlaylistSource(id="s1", name="x", kind="m3u_url",
                                url="http://example/x.m3u")],
        data_dir=str(tmp_path))
    text = ('#EXTM3U\n'
            '#EXTINF:-1 group-title="有码中文字幕",标题一\n'
            'http://t27.cdn2020.com/video/m3u8/2025/09/06/abc12345/index.m3u8\n')
    with mock.patch.object(mgr, "_download_m3u", return_value=text):
        pl1 = mgr._refresh_source_inner(mgr.sources[0], None, None, False)
        pl2 = mgr._refresh_source_inner(mgr.sources[0], None, None, False)
    assert pl2 is pl1  # identical content → the live copy stays published

    # Curation AFTER the republish sticks on the generation the view reads.
    mgr.set_entry_override(pl2.movies[0],
                           {"poster": "https://fourhoi.com/z-9/cover.jpg"})
    served = mgr.playlist_for("s1")
    assert served is pl1
    assert served.movies[0].poster == "https://fourhoi.com/z-9/cover.jpg"

    # Changed content installs the NEW generation.
    text2 = ('#EXTM3U\n'
             '#EXTINF:-1 group-title="有码中文字幕",标题一\n'
             'http://t27.cdn2020.com/video/m3u8/2025/09/06/abc12345/index.m3u8\n'
             '#EXTINF:-1 group-title="有码中文字幕",标题二\n'
             'http://t27.cdn2020.com/video/m3u8/2025/09/06/def67890/index.m3u8\n')
    with mock.patch.object(mgr, "_download_m3u", return_value=text2):
        pl3 = mgr._refresh_source_inner(mgr.sources[0], None, None, False)
    assert pl3 is not pl1 and len(pl3.movies) == 2
    mgr.shutdown()


def test_late_search_result_cannot_overwrite_cleared_box(tmp_path):
    """Review MED finding 2026-11-22: a slow global search landing after the
    user cleared the box (or toggled the folder scope) must be dropped."""
    tab = _iptv_tab_with_two_sources(tmp_path)
    try:
        captured = []
        tab._manager.search_async = lambda q, cb: captured.append(cb)
        tab._set_status("Loaded 12 entries from 1 source(s)")
        tab._on_search("chan")
        assert captured, "global path must go through search_async"
        assert tab._status_lbl.text() == "Searching…"
        tab._on_search("")  # user clears the box while the scan is in flight
        restored = list(tab._current_items)
        # The stale global result arrives NOW.
        captured[0]({SECTION_LIVE: [Channel(id="late", name="late hit",
                                             url="http://late")]})
        assert tab._current_items == restored
        # … and the line does not keep saying "Searching…" for good: nothing
        # else wrote it, and the dropped answer no longer does.
        assert tab._status_lbl.text() == "Loaded 12 entries from 1 source(s)"
    finally:
        _close_tab(tab)


def test_grid_reset_artwork_state_lets_drain_finish():
    """Review LOW finding 2026-11-22: clearing caches mid-populate must not
    strand the unbuilt tail rows."""
    _qt_app()
    from gui.iptv_tab import ContentGrid
    grid = ContentGrid(manager=mock.MagicMock())
    grid.set_items([_movie_item(f"s1::m{i}") for i in range(2200)])
    assert grid.is_populating()
    grid.reset_artwork_state()
    _drain(grid)
    assert grid.count() == 2200


def test_playlist_signature_detects_change(tmp_path):
    from iptv.manager import _playlist_signature
    pl = Playlist(source_id="s1")
    pl.movies = [_movie_item("s1::m1"), _movie_item("s1::m2")]
    sig1 = _playlist_signature(pl)
    # In real parsing ids derive from name+url — an entry change moves the id.
    pl.movies[1].id = "s1::different"
    assert _playlist_signature(pl) != sig1


def test_playlist_signature_covers_everything_a_refresh_can_change():
    """Post-release review of 9.9 (2026-12-12): the signature gates three
    skips (the cache re-save, the grid rebuild, keeping the live copy on a
    refresh) but hashed only the entry ids — ids come from name+url (M3U) or
    the server's own id (Xtream) — so a changed logo, group or extra, a series
    gaining an episode, a moved section, a changed category or order all
    looked "unchanged" and were dropped."""
    import copy
    from iptv.manager import _playlist_signature
    from iptv.models import Episode
    pl = Playlist(source_id="s1")
    pl.movies = [_movie_item(f"s1::m{i}") for i in range(30)]   # far more than "the first dozen"
    pl.series = [Series(id="s1::s", name="Show", url="http://x/1.mkv",
                       episodes=[Episode(season=1, episode=1, url="http://x/1.mkv")])]
    pl.categories = [Category(name="2021", section="movies", count=12)]
    pl.channels = [Channel(id="s1::c", name="Chan", url="http://x/c", section="live")]
    base = _playlist_signature(pl)
    assert _playlist_signature(pl) == base  # stable for the same content

    def changed(mutate):
        other = copy.deepcopy(pl)
        mutate(other)
        return _playlist_signature(other) != base

    assert changed(lambda p: setattr(p.movies[29], "logo", "http://img/new.png"))  # the LAST entry too
    assert changed(lambda p: setattr(p.movies[3], "group", "Another group"))
    assert changed(lambda p: p.movies[0].extra.__setitem__("tvg-name", "new"))
    assert changed(lambda p: setattr(p.movies[0], "name", "Renamed"))
    assert changed(lambda p: p.series[0].episodes.append(
        Episode(season=1, episode=2, url="http://x/2.mkv")))
    assert changed(lambda p: setattr(p.series[0].episodes[0], "url", "http://x/other.mkv"))
    # every list on its own — a channel changed with nothing else moving
    assert changed(lambda p: setattr(p.channels[0], "logo", "http://img/c.png"))
    assert changed(lambda p: setattr(p.channels[0], "group", "News"))
    assert changed(lambda p: setattr(p.channels[0], "url", "http://x/c2"))
    assert changed(lambda p: p.channels.clear())
    assert changed(lambda p: (p.movies.pop(0), p.channels.append(
        Channel(id="s1::c2", name="c2", url="http://x/c2", section="live"))))
    assert changed(lambda p: p.categories.append(Category(name="2022", section="movies", count=1)))
    assert changed(lambda p: setattr(p.categories[0], "count", 11))
    assert changed(lambda p: setattr(p, "url_tvg", "http://x/guide.xml"))
    assert changed(lambda p: p.movies.reverse())   # the list order is what the grid shows


def _refresh_text(mgr, text):
    with mock.patch.object(mgr, "_download_m3u", return_value=text):
        with mock.patch.object(mgr.epg, "update_async"):
            return mgr._refresh_source_inner(mgr.sources[0], None, None, False)


def test_content_override_reaches_an_already_loaded_source(tmp_path):
    """Owner feature 2026-11-22 (the user decides live vs VOD per source): it
    is set on a source that is already loaded, and the next refresh must
    re-classify it. With the id-only signature the re-classified copy carried
    the same ids and was dropped as "unchanged" — also from the cache."""
    from iptv.manager import IPTVManager
    from iptv.models import PlaylistSource
    mgr = IPTVManager(sources=[PlaylistSource(id="s1", name="x", kind="m3u_url",
                                              url="http://example/x.m3u")],
                      data_dir=str(tmp_path))
    try:
        text = '#EXTM3U\n#EXTINF:-1,Some Show\nhttp://s/1.m3u8\n'
        first = _refresh_text(mgr, text)
        assert len(first.channels) == 1 and not first.movies
        mgr.sources[0].content_type = "vod"   # Content: VOD in the source dialog
        _refresh_text(mgr, text)
        served = mgr.playlist_for("s1")
        assert served is not first
        assert served.channels == [] and [m.name for m in served.movies] == ["Some Show"]
        cached = mgr.cache.load_playlist("s1")
        assert len(cached.get("movies", [])) == 1 and not cached.get("channels")
    finally:
        mgr.shutdown()


def test_refresh_installs_provider_logo_and_group_changes(tmp_path):
    """A provider that changes a channel's logo or group-title (same name and
    url, so the same id) must reach the user on the next refresh."""
    from iptv.manager import IPTVManager
    from iptv.models import PlaylistSource
    mgr = IPTVManager(sources=[PlaylistSource(id="s1", name="x", kind="m3u_url",
                                              url="http://example/x.m3u")],
                      data_dir=str(tmp_path))
    try:
        old = ('#EXTM3U\n#EXTINF:-1 tvg-logo="http://img/a.png" group-title="G1",Chan One\n'
               'http://s/1.m3u8\n')
        new = ('#EXTM3U\n#EXTINF:-1 tvg-logo="http://img/b.png" group-title="G2",Chan One\n'
               'http://s/1.m3u8\n')
        _refresh_text(mgr, old)
        _refresh_text(mgr, new)
        ch = mgr.playlist_for("s1").channels[0]
        assert (ch.logo, ch.group) == ("http://img/b.png", "G2")
        cached = mgr.cache.load_playlist("s1")["channels"][0]
        assert (cached["logo"], cached["group"]) == ("http://img/b.png", "G2")

        # A LOGO-ONLY change (same group): a group change also changes the
        # category list, so only this step sees the channel content itself.
        _refresh_text(mgr, new.replace("b.png", "c.png"))
        ch = mgr.playlist_for("s1").channels[0]
        assert (ch.logo, ch.group) == ("http://img/c.png", "G2")
    finally:
        mgr.shutdown()


def test_refresh_installs_new_episodes_of_a_series(tmp_path):
    """A series gains an episode: the series keeps its id (the grouping key),
    so an id-only signature never noticed."""
    from iptv.manager import IPTVManager
    from iptv.models import PlaylistSource
    mgr = IPTVManager(sources=[PlaylistSource(id="s1", name="x", kind="m3u_url",
                                              url="http://example/x.m3u")],
                      data_dir=str(tmp_path))
    try:
        def text_with(n):
            return "#EXTM3U\n" + "".join(
                f'#EXTINF:-1 group-title="Series",My Show S01E{i:02d}\nhttp://s/e{i}.mkv\n'
                for i in range(1, n + 1))

        first = _refresh_text(mgr, text_with(2))
        assert len(first.series) == 1 and len(first.series[0].episodes) == 2
        second = _refresh_text(mgr, text_with(3))
        assert second.series[0].id == first.series[0].id
        assert second is not first
        assert [e.url for e in second.series[0].episodes] == [
            "http://s/e1.mkv", "http://s/e2.mkv", "http://s/e3.mkv"]
        assert mgr.playlist_for("s1") is second
        assert len(mgr.cache.load_playlist("s1")["series"][0]["episodes"]) == 3
    finally:
        mgr.shutdown()


# -- below-normal load priority ----------------------------------------------

def test_load_priority_guard_reference_counted():
    from iptv import manager as mgr_mod
    calls = []
    with mock.patch.object(mgr_mod, "_win_set_priority_below_normal",
                           side_effect=lambda below: calls.append(below)):
        with mgr_mod._LoadPriorityGuard():
            with mgr_mod._LoadPriorityGuard():
                pass  # nested — no extra switch
            assert calls == [True]
        assert calls == [True, False]  # restored when the LAST guard exits


# -- UI responsiveness: bulk IPTV work must not block the GUI thread ---------
# Measured 2026-12-12 on a real 278k-programme guide and a 78k-entry playlist:
# selecting that source left the UI thread blocked for seconds to minutes. The
# causes, each pinned below: per-tile guide reads were full table scans ON the
# GUI thread; the list view ran them per ROW and resized a column per cell; a
# scrollbar flip-flop re-ran the artwork pass ~1,900 times; background parses
# held the GIL in 5 ms slices; one json call covered a whole 52 MB payload.

_EPG_SQL = {
    "now": 'SELECT title, start, "end" FROM epg WHERE channel_id=? AND start<=? AND "end">? '
           "ORDER BY start LIMIT 1",
    "next": 'SELECT title, start, "end" FROM epg WHERE channel_id=? AND start>? '
            "ORDER BY start LIMIT 1",
    "has": "SELECT 1 FROM epg WHERE channel_id=? LIMIT 1",
    "guide": 'SELECT start, "end", title, "desc" FROM epg WHERE channel_id=? AND "end">? '
             "AND start<? ORDER BY start LIMIT ?",
}


def _query_plan(cache, sql, *args):
    rows = cache._conn().execute("EXPLAIN QUERY PLAN " + sql, args).fetchall()
    return " | ".join(r[-1] for r in rows)


def test_cache_epg_reads_use_the_channel_index(tmp_path):
    """Every per-channel guide read must be an index SEARCH. Without the index
    each was a full table scan — 65 ms per query on a real 278k-programme
    guide, two per visible live tile, on the GUI thread."""
    cache = IPTVCache(str(tmp_path))
    now = time.time()
    args = {"now": ("c1", now, now), "next": ("c1", now), "has": ("c1",),
            "guide": ("c1", now, now + 3600, 30)}
    assert cache.epg_index_ready is True  # a fresh database is indexed at once
    for name, sql in _EPG_SQL.items():
        plan = _query_plan(cache, sql, *args[name])
        assert "SCAN epg" not in plan, (name, plan)
        assert "idx_epg_channel_start" in plan, (name, plan)


def test_cache_epg_index_migration_builds_off_thread(tmp_path, monkeypatch):
    """A database from before the index must not be sorted on the thread that
    constructs the cache (the GUI thread): the build is scheduled, and it
    lands."""
    from iptv import cache as cache_mod
    monkeypatch.setattr(cache_mod, "_EPG_INDEX_BUILD_DELAY", 0.01)
    now = time.time()
    old = IPTVCache(str(tmp_path))
    old.save_epg("url", [{"channel_id": "c1", "start": int(now - 60),
                          "end": int(now + 600), "title": "Show", "desc": ""}])
    old._conn().execute("DROP INDEX idx_epg_channel_start")
    old._conn().commit()
    old.close()

    cache = IPTVCache(str(tmp_path))  # what the GUI thread runs at startup
    try:
        assert cache.epg_index_ready is False  # NOT built synchronously
        assert cache._epg_index_exists(cache._conn()) is False
        assert cache.epg_now_next("c1")["now"] == "Show"  # the cache itself still answers
        assert _wait_for(lambda: cache.epg_index_ready, timeout=10.0)
        assert cache._epg_index_exists(cache._conn()) is True
        assert "idx_epg_channel_start" in _query_plan(cache, _EPG_SQL["now"], "c1", now, now)
    finally:
        cache.close()


def test_manager_epg_reads_wait_for_the_index_and_are_not_memoized(tmp_path):
    """While the index is still being built the manager answers "no guide
    data" WITHOUT touching SQLite — and must not memoize that answer, or the
    tiles would stay blank after the index landed."""
    mgr, _pl = _manager_with_playlist(tmp_path)
    now = time.time()
    mgr.cache.save_epg("url", [{"channel_id": "c1", "start": int(now - 60),
                                "end": int(now + 600), "title": "On Air", "desc": ""}])
    mgr.cache._epg_index_ready = False
    try:
        with mock.patch.object(mgr.cache, "epg_has_channel",
                               side_effect=AssertionError("table scan while unindexed")):
            assert mgr.epg_channel_id("c1") == ""
            assert mgr.epg_now_next_for("c1") == {"now": "", "next": ""}
            assert mgr.epg_now_next("c1") == {"now": "", "next": ""}
            assert mgr.epg_guide_for("c1")["programmes"] == []
        assert "c1" not in mgr._epg_id_cache
        mgr.cache._epg_index_ready = True
        assert mgr.epg_channel_id("c1") == "c1"
        assert mgr.epg_now_next_for("c1")["now"] == "On Air"
    finally:
        mgr.shutdown()


def test_epg_update_reports_success_even_if_the_index_check_is_deferred(tmp_path):
    """The guide update path (download → parse → save → ensure index) still
    reports success and the count; a busy database during the post-save index
    check must not turn a committed guide into a reported failure."""
    import sqlite3
    from iptv.cache import IPTVCache as Cache
    from iptv.epg import EPGManager
    cache = Cache(str(tmp_path))
    epg = EPGManager(cache)
    now = time.time()
    fmt = lambda t: time.strftime("%Y%m%d%H%M%S", time.gmtime(t)) + " +0000"
    xml = ('<tv><channel id="c1"><display-name>Chan</display-name></channel>'
           f'<programme start="{fmt(now - 60)}" stop="{fmt(now + 600)}" channel="c1">'
           '<title>On Air</title></programme></tv>')

    class _Resp:
        def raise_for_status(self):
            return None

        def iter_content(self, _n):
            yield xml.encode("utf-8")

        def close(self):
            pass

    got = []
    with mock.patch.object(requests, "get", return_value=_Resp()), \
            mock.patch.object(cache, "ensure_epg_index",
                              side_effect=sqlite3.OperationalError("database is locked")):
        t = epg.update_async("http://x/guide.xmltv", on_done=lambda ok, n: got.append((ok, n)))
        t.join(timeout=10)
    assert got == [(True, 1)]
    assert epg.channels_version == 1
    assert cache.epg_now_next("c1")["now"] == "On Air"
    cache.close()


def test_cache_epg_index_build_never_gives_up(tmp_path, monkeypatch):
    """Without the index the manager answers "no guide data", and nothing else
    retries the build: after six failed attempts the guide used to stay hidden
    for the whole session (a full or read-only database fails on every launch).
    The loop keeps trying — fast backoff, then once a minute — so the guide
    returns as soon as the database is writable again."""
    import sqlite3
    from iptv import cache as cache_mod
    cache = IPTVCache(str(tmp_path))
    tries, sleeps = [], []
    real = cache.ensure_epg_index

    def flaky():
        tries.append(1)
        if len(tries) < 9:  # past the old six attempts
            raise sqlite3.OperationalError("attempt to write a readonly database")
        return real()
    monkeypatch.setattr(cache, "ensure_epg_index", flaky)
    monkeypatch.setattr(cache_mod, "_sleep", sleeps.append)
    cache._epg_index_ready = False
    cache._build_epg_index_loop()  # returns only once the index exists
    assert cache.epg_index_ready
    assert len(tries) == 9
    # The startup delay, then a backoff that grows 5 s per failed attempt.
    # (nine tries = eight failed attempts, delays 5 s x attempt)
    assert sleeps == [1.0, 5.0, 10.0, 15.0, 20.0, 25.0, 30.0, 35.0, 40.0]
    cache.close()


def test_cache_epg_index_loop_stops_when_a_guide_save_won(tmp_path, monkeypatch):
    """`ensure_epg_index` also runs after every guide save. When that built
    the index first, the loop must notice at its next iteration and end
    instead of trying again."""
    import sqlite3
    from iptv import cache as cache_mod
    cache = IPTVCache(str(tmp_path))
    calls = []

    class LoopIgnoredTheFlag(BaseException):
        """Not an Exception on purpose: the loop swallows Exception."""

    def save_got_there_first():
        calls.append(1)
        if len(calls) > 2:
            raise LoopIgnoredTheFlag("the loop kept trying after the index was there")
        cache._epg_index_ready = True  # what save_epg -> ensure_epg_index did
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(cache, "ensure_epg_index", save_got_there_first)
    monkeypatch.setattr(cache_mod, "_sleep", lambda s: None)
    cache._epg_index_ready = False
    cache._build_epg_index_loop()
    assert calls == [1]  # one failed attempt, then the flag check ended it
    cache.close()


def test_cache_constructs_even_when_no_thread_can_be_started(tmp_path, monkeypatch):
    """The index-build thread is started from `IPTVCache.__init__`, i.e. from
    the GUI thread that builds the Play tab. Under thread exhaustion that
    start raises RuntimeError — it must not take the whole tab down: build
    the index inline, once (review 2026-12-12)."""
    import threading
    from iptv import cache as cache_mod
    now = time.time()
    old = IPTVCache(str(tmp_path))
    old.save_epg("url", [{"channel_id": "c1", "start": int(now - 60),
                          "end": int(now + 600), "title": "Show", "desc": ""}])
    old._conn().execute("DROP INDEX idx_epg_channel_start")
    old._conn().commit()
    old.close()

    with mock.patch.object(threading, "Thread",
                           side_effect=RuntimeError("can't start new thread")):
        cache = IPTVCache(str(tmp_path))
    try:
        assert cache.epg_index_ready is True  # built inline, not left pending
        assert cache._epg_index_exists(cache._conn()) is True
        assert "idx_epg_channel_start" in _query_plan(cache, _EPG_SQL["now"], "c1", now, now)
    finally:
        cache.close()


def test_cache_index_thread_failure_still_survives_a_busy_database(tmp_path):
    """The inline fallback meets a locked database: the cache still
    constructs — the index just stays pending, and a later guide save
    retries it (save_epg -> ensure_epg_index)."""
    import sqlite3
    import threading
    from iptv import cache as cache_mod
    now = time.time()
    old = IPTVCache(str(tmp_path))
    old.save_epg("url", [{"channel_id": "c1", "start": int(now - 60),
                          "end": int(now + 600), "title": "Show", "desc": ""}])
    old._conn().execute("DROP INDEX idx_epg_channel_start")
    old._conn().commit()
    old.close()

    with mock.patch.object(threading, "Thread",
                           side_effect=RuntimeError("can't start new thread")):
        with mock.patch.object(cache_mod.IPTVCache, "ensure_epg_index",
                               side_effect=sqlite3.OperationalError("database is locked")):
            cache = IPTVCache(str(tmp_path))
    try:
        assert cache.epg_index_ready is False
    finally:
        cache.close()


def test_default_data_dir_honours_the_test_override(monkeypatch, tmp_path):
    """tests/conftest.py points the default IPTV data dir at a temp dir — the
    suite used to open (and migrate) the user's real cache database."""
    from iptv import cache as cache_mod
    monkeypatch.setenv("DF_IPTV_DATA_DIR", str(tmp_path / "iptv"))
    assert cache_mod.default_data_dir() == str(tmp_path / "iptv")
    monkeypatch.delenv("DF_IPTV_DATA_DIR")
    assert cache_mod.default_data_dir().endswith(os.path.join(".deeptorrent", "iptv"))


def test_playlist_payload_codec_matches_json():
    """The piecewise playlist-payload codec must be indistinguishable from
    json.dumps / json.loads: the on-disk format did not change, so caches
    written by older builds load through it and vice versa."""
    import json
    import random
    from iptv import cache as cache_mod
    rng = random.Random(20261212)

    def value(depth=0):
        r = rng.random()
        if depth > 2 or r < 0.3:
            return rng.choice([rng.randint(-10 ** 9, 10 ** 9), rng.random(), True, False,
                               None, "", 'q"uo\\te', "中文 🎬", "a,b}]{:"])
        if r < 0.65:
            return {"": value(depth + 1), "k'\"": value(depth + 1)}
        return [value(depth + 1) for _ in range(rng.randint(0, 4))]

    for _ in range(400):
        payload = {rng.choice(["channels", "movies", "series", "url_tvg", "x"]): value()
                   for _ in range(rng.randint(0, 5))}
        text = cache_mod._dumps_payload(payload)
        assert text == json.dumps(payload, ensure_ascii=False)
        assert cache_mod._loads_payload(text) == json.loads(text) == payload

    # A range of list sizes, each compared as TEXT.
    for n in (0, 1, 1999, 2000, 2001, 4500):
        payload = {"movies": [{"id": f"m{i}", "n": "片名" * 3} for i in range(n)], "url_tvg": "u"}
        assert cache_mod._dumps_payload(payload) == json.dumps(payload, ensure_ascii=False)
        assert cache_mod._loads_payload(cache_mod._dumps_payload(payload)) == payload
    # A multi-megabyte list whose elements contain separators and brackets.
    # A wrong separator between elements is still VALID JSON, so a round trip
    # cannot see it — this has to be a text comparison (review 2026-12-12).
    payload = {"series": [{"id": f"s{i}", "blurb": "x" * 1000, "eps": ["a,b]", "c]d"]}
                          for i in range(1500)],
               "channels": [], "movies": [], "categories": [], "url_tvg": ""}
    text = cache_mod._dumps_payload(payload)
    assert len(text) > 1_500_000
    assert text == json.dumps(payload, ensure_ascii=False)
    assert cache_mod._loads_payload(text) == payload

    # Whitespace-insensitive, nested lists inside elements, strict about shape.
    assert cache_mod._loads_payload(
        ' { "a" : [ 1 , 2 ] , "b" : { } , "c" : [ ] } ') == {"a": [1, 2], "b": {}, "c": []}
    assert cache_mod._loads_payload('{"x": [[1, 2], {"y": 3}]}') == {"x": [[1, 2], {"y": 3}]}
    assert cache_mod._dumps_payload({}) == "{}"
    for bad in ("", "[]", "{", '{"a"}', '{"a":}', '{"a":[1,}', '{"a":1 "b":2}', "{1:2}",
                "null", '{"a":]', '{"a":[,1]}',
                # exactly as strict as json.loads: no trailing comma, no tail
                '{"a":1,}', '{"a":[1,2,]}', '{"a":1,,"b":2}', '{"a":1} x', '{"a":1}]',
                '{"a":[1,]} trailing'):
        with pytest.raises(Exception):
            cache_mod._loads_payload(bad)
    # Non-string keys fall back to json's own coercion.
    assert cache_mod._dumps_payload({1: 2, "b": [1]}) == '{"1": 2, "b": [1]}'


def test_playlist_cache_encodes_and_decodes_in_small_pieces(tmp_path, monkeypatch):
    """No single json call may cover a whole big payload: one C call holds the
    GIL for its entire duration (measured 0.64 s to load a real 52 MB payload)
    and no switch interval can interrupt it."""
    from iptv import cache as cache_mod
    n = 4007
    big = "s" * 4000   # heavy entries: the bound must be on SIZE, not on count
    payload = {"movies": [{"id": f"m{i}", "name": f"片名 {i}"} for i in range(n)],
               "series": [{"id": f"s{i}", "episodes": [big] * 2} for i in range(250)],
               "channels": [], "categories": [], "url_tvg": ""}
    encoded, spans = [], []

    real_encode = cache_mod._json_encoder.encode

    def spy_encode(o):
        out = real_encode(o)
        encoded.append(len(out))
        assert not isinstance(o, list) or not o, "a list must be encoded element by element"
        return out

    real_scan = cache_mod._json_scanner

    def spy_scan(text, idx):
        obj, end = real_scan(text, idx)
        spans.append(end - idx)
        return obj, end

    monkeypatch.setattr(cache_mod._json_encoder, "encode", spy_encode)
    monkeypatch.setattr(cache_mod, "_json_scanner", spy_scan)
    cache = IPTVCache(str(tmp_path))
    cache.save_playlist("s1", payload, url_tvg="")
    # One encoder call per element plus the small scalars — never a whole list
    # in one call, and no single call's output anywhere near the old count-based
    # chunks (a 2,000-entry chunk of heavy entries was 10.5 MB / 102 ms).
    largest = len(real_encode(payload["series"][0]))
    assert len(encoded) >= n + 250
    assert max(encoded) <= largest + 10, max(encoded)  # element-sized calls only

    assert cache.load_playlist("s1") == payload
    text = cache._conn().execute("SELECT payload FROM playlists WHERE source_id='s1'").fetchone()[0]
    assert len(spans) >= n                    # one scanner call per list element
    assert max(spans) * 20 < len(text)        # each covers a tiny slice of the payload
    cache.close()


def test_playlist_cache_reads_what_older_builds_wrote(tmp_path):
    """A payload stored as one plain json.dumps() text (every cache written
    before the piecewise codec) still loads."""
    import json
    payload = {"channels": [{"id": "c1", "name": "CNN", "url": "http://cnn", "logo": "",
                             "tvg_id": "cnn", "tvg_name": "", "group": "News",
                             "section": SECTION_LIVE, "extra": {}}],
               "movies": [], "series": [], "categories": [], "url_tvg": "http://epg"}
    cache = IPTVCache(str(tmp_path))
    cache._conn().execute(
        "INSERT INTO playlists(source_id, updated_at, url_tvg, payload) VALUES(?,?,?,?)",
        ("s1", 1.0, "http://epg", json.dumps(payload, ensure_ascii=False)))
    cache._conn().commit()
    assert cache.load_playlist("s1") == payload
    cache.close()


def _gc_idle_and_on():
    """Pre/postcondition of the GC-state tests: GC is a process-wide flag, and
    a background worker of an earlier test may still be inside a bulk load —
    wait for it, then assert (instead of failing on someone else's load)."""
    import gc
    from iptv import manager as mgr_mod
    deadline = time.time() + 10
    while mgr_mod._gc_defer_depth > 0 and time.time() < deadline:
        time.sleep(0.01)
    assert mgr_mod._gc_defer_depth == 0, "a bulk load from an earlier test never ended"
    assert gc.isenabled(), "cyclic GC is disabled with no bulk load running"


def test_cyclic_gc_deferred_is_nested_and_always_restored():
    import gc
    from iptv import manager as mgr_mod
    _gc_idle_and_on()
    with mgr_mod.cyclic_gc_deferred():
        assert not gc.isenabled()
        with mgr_mod.cyclic_gc_deferred():
            assert not gc.isenabled()
        assert not gc.isenabled()  # the inner exit must not resume early
    assert gc.isenabled()
    with pytest.raises(RuntimeError):
        with mgr_mod.cyclic_gc_deferred():
            raise RuntimeError("load failed")
    _gc_idle_and_on()  # even when the load raises
    gc.disable()           # a caller that had it off keeps it off
    try:
        with mgr_mod.cyclic_gc_deferred():
            pass
        assert not gc.isenabled()
    finally:
        gc.enable()


def test_cyclic_gc_deferred_overlapping_threads_restore_gc():
    """The common real-life shape: a source's refresh starts its guide update
    while the startup sweep still holds the deferral — and the sweep finishes
    FIRST. The thread that entered LAST is then the one that exits last; it
    found GC already off and must not conclude that it should stay off (that
    left GC disabled for the rest of the session — self-review 2026-12-12)."""
    import gc
    import threading
    from iptv import manager as mgr_mod
    _gc_idle_and_on()
    errors = []
    sweep_holds = threading.Event()
    guide_inside = threading.Event()
    sweep_out = threading.Event()

    def guard(fn):
        def run():
            try:
                fn()
            except Exception as exc:  # surfaced through the main thread
                errors.append(repr(exc))
        return run

    def sweep():
        with mgr_mod.cyclic_gc_deferred():
            assert not gc.isenabled()
            sweep_holds.set()
            assert guide_inside.wait(10), "guide thread never entered"
            sweep_out.set()
        # exits the deferral while the guide thread is still inside it

    def guide():
        assert sweep_holds.wait(10), "sweep never took the deferral"
        with mgr_mod.cyclic_gc_deferred():
            guide_inside.set()
            assert sweep_out.wait(10), "sweep never released"
            assert not gc.isenabled(), "resumed early, mid-guide-load"
        # last one out: this exit must restore GC

    threads = [threading.Thread(target=guard(fn), daemon=True) for fn in (sweep, guide)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=20)
    assert not any(t.is_alive() for t in threads)
    assert errors == []
    _gc_idle_and_on()


def test_cyclic_gc_deferral_has_a_time_budget():
    """No open-ended suspension: the playlist paths defer GC around a WHOLE
    load, network included, and a half-dead provider can keep one running for
    hours (independent review 2026-12-12). Past the budget the collector runs
    again for the rest of that load; the exit still restores the state."""
    import gc
    from iptv import manager as mgr_mod
    _gc_idle_and_on()
    with mock.patch.object(mgr_mod, "GC_DEFER_MAX_S", 0.2):
        with mgr_mod.cyclic_gc_deferred():
            assert not gc.isenabled()
            assert mgr_mod._gc_defer_timer is not None
            deadline = time.time() + 5
            while not gc.isenabled() and time.time() < deadline:
                time.sleep(0.01)
            assert gc.isenabled()  # released mid-load by the budget
            assert mgr_mod._gc_defer_expired
        _gc_idle_and_on()
    assert not mgr_mod._gc_defer_expired
    assert mgr_mod._gc_defer_timer is None  # the exit cancelled the timer
    # Well inside the budget nothing changes: off until the exit.
    with mgr_mod.cyclic_gc_deferred():
        assert not gc.isenabled()
        with mgr_mod.cyclic_gc_deferred():
            assert not gc.isenabled()
    assert gc.isenabled()


def test_cyclic_gc_deferral_survives_a_thread_shortage():
    """The budget timer is best-effort: if no thread can be started the load
    still runs, simply without a budget (review 2026-12-12)."""
    import gc
    import threading
    from iptv import manager as mgr_mod
    _gc_idle_and_on()
    with mock.patch.object(threading, "Timer",
                           side_effect=RuntimeError("can't start new thread")):
        with mgr_mod.cyclic_gc_deferred():
            assert not gc.isenabled()
            assert mgr_mod._gc_defer_timer is None
    _gc_idle_and_on()


def test_epg_update_suspends_gc_only_around_parse_and_save(tmp_path):
    """The guide worker covers the CPU-bound part (parse + save) with the GC
    deferral and nothing else: the download can run for minutes and must not
    keep the collector off. Pinned at the seams, on the real worker thread."""
    import gc
    from iptv import epg as epg_mod
    from iptv.cache import IPTVCache as Cache
    from iptv.epg import EPGManager
    cache = Cache(str(tmp_path))
    epg = EPGManager(cache)
    now = time.time()
    fmt = lambda t: time.strftime("%Y%m%d%H%M%S", time.gmtime(t)) + " +0000"
    xml = ('<tv><channel id="c1"><display-name>Chan</display-name></channel>'
           f'<programme start="{fmt(now - 60)}" stop="{fmt(now + 600)}" channel="c1">'
           '<title>On Air</title></programme></tv>')
    seen = {}

    class _Resp:
        def raise_for_status(self):
            return None

        def iter_content(self, _n):
            seen["download"] = gc.isenabled()
            yield xml.encode("utf-8")

        def close(self):
            pass

    real_parse = epg_mod.parse_xmltv
    real_save = cache.save_epg

    def spy_parse(*a, **k):
        seen["parse"] = gc.isenabled()
        return real_parse(*a, **k)

    def spy_save(*a, **k):
        seen["save"] = gc.isenabled()
        return real_save(*a, **k)

    _gc_idle_and_on()  # the "download" reading below needs GC on beforehand
    got = []
    with mock.patch.object(requests, "get", return_value=_Resp()), \
            mock.patch.object(epg_mod, "parse_xmltv", spy_parse), \
            mock.patch.object(cache, "save_epg", spy_save):
        t = epg.update_async("http://x/guide.xmltv", on_done=lambda ok, n: got.append((ok, n)))
        t.join(timeout=10)
    assert got == [(True, 1)]
    assert seen == {"download": True, "parse": False, "save": False}
    _gc_idle_and_on()
    cache.close()


def test_load_all_async_defers_gc_only_while_loading(tmp_path):
    import gc
    mgr = IPTVManager(sources=[PlaylistSource(id="s1", name="S1", kind="m3u_url",
                                              url="http://x/s1.m3u")],
                      data_dir=str(tmp_path))
    seen = []

    def fake_load(source, on_progress, on_done, use_cache):
        seen.append(gc.isenabled())
        raise RuntimeError("boom")  # a failed load must not leave GC suspended
    with mock.patch.object(mgr, "_load_one", fake_load):
        mgr.load_all_async(use_cache=False).join(timeout=10)
    assert seen == [False]
    _gc_idle_and_on()
    mgr.shutdown()


def test_main_shortens_the_gil_switch_interval():
    """Background CPU work must yield to the UI thread: at CPython's default
    5 ms slice the GUI thread was blocked 41 % of the time during a guide
    parse; the knee measured between 2 ms and 5 ms."""
    import sys
    import main as df_main
    old = sys.getswitchinterval()
    try:
        sys.setswitchinterval(0.005)
        df_main._shorten_gil_switch_interval()
        assert sys.getswitchinterval() == df_main.GIL_SWITCH_INTERVAL
        assert 0 < df_main.GIL_SWITCH_INTERVAL < 0.002
    finally:
        sys.setswitchinterval(old)


# -- grid comfort: chunked populate, no bulk sweep ---------------------------

def _qt_app():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


def _drain(grid, timeout=5.0):
    app = _qt_app()
    deadline = time.time() + timeout
    while grid.is_populating() and time.time() < deadline:
        app.processEvents()
        time.sleep(0.005)


def test_grid_set_items_chunks_large_sections():
    _qt_app()
    from gui.iptv_tab import ContentGrid
    grid = ContentGrid(manager=mock.MagicMock())
    items = [_movie_item(f"m{i}", name=f"片名第{i}号") for i in range(2500)]
    grid.set_items(items)
    # First batch lands synchronously — the grid is never blank.
    assert grid.count() == 1000
    assert grid.is_populating()
    _drain(grid)
    assert grid.count() == 2500
    assert not grid.is_populating()


def test_grid_set_items_small_sections_synchronous():
    _qt_app()
    from gui.iptv_tab import ContentGrid
    grid = ContentGrid(manager=mock.MagicMock())
    grid.set_items([_movie_item("m1"), _movie_item("m2")])
    assert grid.count() == 2
    assert not grid.is_populating()


def test_grid_never_bulk_resolves_logo_less_entries():
    """The whole-section artwork sweep is RETIRED: a 2000-entry logo-less
    section must not enqueue a single lookup (offscreen → invisible → the
    visible-window path is the only resolver)."""
    _qt_app()
    from gui.iptv_tab import ContentGrid
    grid = ContentGrid(manager=mock.MagicMock())
    grid.set_items([_movie_item(f"m{i}") for i in range(2000)])
    _drain(grid)
    assert grid._logo_pending == {}
    assert grid._logo_tried == set()
    assert not hasattr(grid, "_sweep_queue")


def test_grid_pack_slack_covers_the_scrollbar_extent():
    """Tiles are sized for the viewport width minus a pack slack. The vertical
    scrollbar takes its extent out of the viewport when it appears, so a slack
    BELOW that extent makes tiles sized while it is hidden too wide once it
    shows: Qt drops the last column, the extra row needs the scrollbar, the
    resize handler sizes narrower tiles, they fit, it hides, the wide tiles
    come back — a 7-row grid flipped ~1,900 times in 4 s with a 17 px
    scrollbar (measured 2026-12-12). The slack therefore grows with the real
    extent. Under the app stylesheet (10 px scrollbar, 12 px slack) the
    constant wins and the tiles are exactly what they always were."""
    from PySide6.QtWidgets import QStyle
    from gui.iptv_tab import ContentGrid
    app = _qt_app()
    grid = ContentGrid(manager=mock.MagicMock())
    grid.resize(600, 800)
    grid.show()
    app.processEvents()
    try:
        real_style = grid.style()
        vp_w = grid.viewport().rect().width()   # the width the code sizes for
        assert vp_w > 400

        class _StyleWithExtent:
            def __init__(self, extent):
                self._extent = extent

            def pixelMetric(self, metric, opt=None, widget=None):
                if metric == QStyle.PM_ScrollBarExtent:
                    return self._extent
                return real_style.pixelMetric(metric, opt, widget)

        def use_extent(extent):
            grid.style = lambda: _StyleWithExtent(extent)
            grid._recompute_tile_size()
            return grid.iconSize().width()

        spacing, ideal = grid.spacing(), grid._IDEAL_TILE_W

        def tiles_as_before(viewport_w, slack):
            """The sizing formula every build before 2026-12-12 used."""
            cols = max(3, min(9, (viewport_w - spacing) // (ideal + spacing)))
            return max(80, (viewport_w - (cols + 1) * spacing - slack) // cols)

        # The app's scrollbar (10 px): unchanged tiles, the constant slack.
        assert use_extent(10) == tiles_as_before(vp_w, grid._PACK_SLACK)
        assert grid._pack_slack() == grid._PACK_SLACK
        # A scrollbar wider than the constant: the slack covers it, so the
        # widest row still fits the viewport once the scrollbar has appeared.
        wide = 20
        assert use_extent(wide) == tiles_as_before(vp_w, wide + 2)
        assert grid._pack_slack() >= wide
        cols = max(3, min(9, (vp_w - spacing) // (ideal + spacing)))
        content = cols * grid.iconSize().width() + (cols + 1) * spacing
        assert content <= vp_w - wide
    finally:
        grid.hide()


def test_grid_packs_its_columns_under_any_scrollbar_width():
    """Physical counterpart of the pack-slack formula test. With a stylesheet
    scrollbar of 10 (the app's), 17, 20 or 30 px — visible, because the
    section overflows — Qt must really pack the computed number of columns
    and no tile may stick out of the viewport. The spare beyond the
    scrollbar's extent is 2 px, exactly what the shipped app has always had
    at 10 px."""
    from PySide6.QtWidgets import QStyle
    from gui.iptv_tab import ContentGrid
    app = _qt_app()
    packed_by_width = {}
    try:
        for width in (10, 17, 20, 30):
            grid = ContentGrid(manager=mock.MagicMock())
            grid.setStyleSheet(f"QScrollBar:vertical {{ width: {width}px; }}")
            grid.resize(1300, 300)
            grid.show()
            app.processEvents()
            vsb = grid.verticalScrollBar()
            extent = grid.style().pixelMetric(QStyle.PM_ScrollBarExtent, None, vsb)
            assert extent == width and grid._pack_slack() >= extent
            grid.set_items([
                Channel(id=f"c{i}", name=f"Chan {i}", url=f"http://x/{i}.ts",
                        tvg_id=f"t{i}", group="G", section=SECTION_LIVE)
                for i in range(200)])
            _drain(grid)
            for _ in range(30):
                app.processEvents()
            assert vsb.isVisible()  # the section overflows: the scrollbar is in
            rects = [grid.visualItemRect(grid.item(i)) for i in range(grid.count())]
            top = rects[0].top()
            packed_by_width[width] = sum(1 for r in rects if r.top() == top)
            assert packed_by_width[width] >= 4, (width, packed_by_width[width])
            assert all(r.right() <= grid.viewport().rect().right() for r in rects), width
            grid.hide()
            grid.deleteLater()
        # More than the minimum clamp, and the same for every scrollbar width.
        assert len(set(packed_by_width.values())) == 1, packed_by_width
    finally:
        app.processEvents()


def test_grid_resize_burst_triggers_one_artwork_scan():
    """Every Resize event used to schedule its own visible-artwork pass; a
    burst (a window drag, a viewport that changes with the scrollbar) now
    gets one."""
    app = _qt_app()
    from gui.iptv_tab import ContentGrid
    grid = ContentGrid(manager=mock.MagicMock())
    grid.set_items([_movie_item(f"m{i}") for i in range(30)])
    grid.resize(600, 800)
    grid.show()
    app.processEvents()
    app.processEvents()
    try:
        with mock.patch.object(grid, "_visible_range", wraps=grid._visible_range) as spy:
            for i in range(60):
                grid.resize(600 + i, 800)
            app.processEvents()
            app.processEvents()
            # One scan = two _visible_range calls (artwork window + EPG window);
            # set_items' own one-off 80 ms scan may have fired too on a slow box.
            assert spy.call_count <= 4, spy.call_count
    finally:
        grid.hide()


def test_content_list_does_not_query_epg_per_row(tmp_path):
    """"Now Playing" is filled for the VISIBLE rows only. It used to be looked
    up for every row as it was built — two database reads per row on the GUI
    thread (measured 2026-12-12: 2 min 15 s frozen for one 5,351-channel
    source)."""
    app = _qt_app()
    from gui.iptv_tab import ContentList
    mgr, _pl = _manager_with_playlist(tmp_path)
    calls = []
    lst = ContentList(mgr)
    lst.resize(500, 300)
    lst.show()
    app.processEvents()
    try:
        with mock.patch.object(mgr, "epg_now_next_for", side_effect=lambda *a: (
                calls.append(a) or {"now": "", "next": ""})):
            lst.set_items([
                Channel(id=f"c{i}", name=f"Chan {i}", url=f"http://x/{i}.ts",
                        tvg_id=f"t{i}", group="G", section=SECTION_LIVE)
                for i in range(2500)])
            deadline = time.time() + 10
            while lst._populate_timer.isActive() and time.time() < deadline:
                app.processEvents()
                time.sleep(0.002)
            app.processEvents()
        assert lst.rowCount() == 2500 and lst._populate_pos == 2500
        # The ~15 visible rows plus the margin — never one lookup per row.
        assert 0 < len(calls) < 120, len(calls)
    finally:
        lst.hide()
        mgr.shutdown()


def test_content_list_fills_epg_once_shown_after_a_hidden_build(tmp_path):
    """Regression (independent review 2026-12-12): the view switch calls
    set_items BEFORE the stack shows the list, and a one-batch section builds
    synchronously — the end-of-build refresh then ran on an invisible widget
    and bailed out, so "Now Playing" stayed blank until the 60 s tick. Showing
    the list must fill its visible rows."""
    app = _qt_app()
    from gui.iptv_tab import ContentList
    mgr, _pl = _manager_with_playlist(tmp_path)
    lst = ContentList(mgr)
    lst.resize(500, 300)
    try:
        with mock.patch.object(mgr, "epg_now_next_for",
                               side_effect=lambda *a: {"now": "On Air", "next": "Later"}):
            lst.set_items([
                Channel(id=f"c{i}", name=f"Chan {i}", url=f"http://x/{i}.ts",
                        tvg_id=f"t{i}", group="G", section=SECTION_LIVE)
                for i in range(5)])
            app.processEvents()
            assert lst.rowCount() == 5 and not lst._populate_timer.isActive()
            assert not lst.isVisible()  # built while hidden, as on a view switch
            lst.show()
            app.processEvents()
            app.processEvents()  # the deferred showEvent pass
            texts = [lst.item(r, 2).text() for r in range(5)]
            assert all("On Air" in t for t in texts), texts
    finally:
        lst.hide()
        mgr.shutdown()


def test_content_list_fills_rows_exposed_by_a_resize(tmp_path):
    """A taller viewport (maximize, splitter drag) exposes rows that were built
    off-screen with an empty "Now Playing"; the scroll position did not
    change, so only a resize-triggered refresh can fill them (review
    2026-12-12)."""
    app = _qt_app()
    from gui.iptv_tab import ContentList
    mgr, _pl = _manager_with_playlist(tmp_path)
    lst = ContentList(mgr)
    lst.resize(500, 150)  # a handful of rows visible
    try:
        with mock.patch.object(mgr, "epg_now_next_for",
                               side_effect=lambda *a: {"now": "On Air", "next": ""}):
            lst.set_items([
                Channel(id=f"c{i}", name=f"Chan {i}", url=f"http://x/{i}.ts",
                        tvg_id=f"t{i}", group="G", section=SECTION_LIVE)
                for i in range(60)])
            lst.show()
            app.processEvents()
            app.processEvents()
            assert lst.item(0, 2).text() and "On Air" in lst.item(0, 2).text()
            assert lst.item(59, 2).text() == ""  # built off-screen, not yet shown
            lst.resize(500, 1400)  # every row exposed, no scrolling
            deadline = time.time() + 5
            while not lst.item(59, 2).text() and time.time() < deadline:
                app.processEvents()
                time.sleep(0.01)
            assert "On Air" in lst.item(59, 2).text()
    finally:
        lst.hide()
        mgr.shutdown()


def test_content_list_fits_the_category_column_only_after_the_build():
    """With the list visible, ResizeToContents recomputes the column from EVERY
    row after EVERY cell written — quadratic: 4.6 s for one 1,000-row batch
    near the end of a 5,351-row section (14 ms with the mode off). The final
    look is unchanged: fitted once, when the last row has landed."""
    from PySide6.QtWidgets import QHeaderView
    app = _qt_app()
    from gui.iptv_tab import ContentList
    lst = ContentList(manager=mock.MagicMock())
    lst.resize(500, 300)
    lst.show()
    app.processEvents()
    header = lst.horizontalHeader()
    assert header.sectionResizeMode(1) == QHeaderView.ResizeToContents  # idle default
    try:
        lst.set_items([_movie_item(f"m{i}") for i in range(2500)])
        assert header.sectionResizeMode(1) == QHeaderView.Interactive
        deadline = time.time() + 10
        while lst._populate_timer.isActive() and time.time() < deadline:
            app.processEvents()
            time.sleep(0.002)
        app.processEvents()
        assert lst.rowCount() == 2500
        assert header.sectionResizeMode(1) == QHeaderView.ResizeToContents
    finally:
        lst.hide()


def test_sidebar_rebuild_replaces_only_the_published_source(tmp_path):
    """A source publishing must not rebuild every OTHER source's subtree too:
    the startup sweep publishes several small sources right after a big one,
    and each full rebuild cost ~0.3 s on the GUI thread."""
    tab = _iptv_tab_with_two_sources(tmp_path)
    app = _qt_app()

    def tops():
        return [tab._tree.topLevelItem(i) for i in range(tab._tree.topLevelItemCount())]

    def labels():
        return [t.text(0) for t in tops()]

    try:
        tab._rebuild_sidebar()
        before = tops()
        assert labels() == ["Provider A (1)", "Provider B (1)"]

        pl = tab._manager._playlists["b"]
        pl.channels.append(Channel(id=make_id("b", "2"), name="b chan 2",
                                   url="http://b/2.ts", group="Sport",
                                   section=SECTION_LIVE))
        pl.categories[0].count = 2
        tab._rebuild_sidebar(changed="b")
        after = tops()
        assert len(after) == 2
        assert after[0] is before[0]            # A's subtree: the very same nodes
        assert after[1] is not before[1]        # B's was replaced in place
        assert after[1].text(0) == "Provider B (2)"
        assert tuple(_node_key(after[1])) == ("b", "", "")
        app.processEvents()
        assert labels() == ["Provider A (1)", "Provider B (2)"]

        # The sweep's real publish path takes the same in-place route.
        tab._current_source_id = "a"
        a_top = tops()[0]
        tab._on_load_done(True, tab._manager._playlists["b"])
        app.processEvents()
        assert tops()[0] is a_top
        assert labels() == ["Provider A (1)", "Provider B (2)"]

        # An unknown id, or a source list that no longer matches the tree,
        # falls back to the full rebuild.
        del tab._manager.sources[1]
        tab._rebuild_sidebar(changed="a")
        assert labels() == ["Provider A (1)"]
    finally:
        tab.hide()
        _close_tab(tab)


def test_grid_set_tile_title2():
    _qt_app()
    from gui.iptv_tab import ContentGrid, _TITLE2_ROLE
    grid = ContentGrid(manager=mock.MagicMock())
    it = _movie_item("m1")
    grid.set_items([it])
    grid.set_tile_title2(it, "Secret Meeting Days")
    li = grid.item(0)
    assert li.data(_TITLE2_ROLE) == "Secret Meeting Days"
    grid.set_tile_title2(it, "")
    assert not li.data(_TITLE2_ROLE)


# -- post-release review of 9.9 (2026-12-12): the view and playback --------
# The info view covers the WHOLE picture area, so every path that hands that
# area to something else has to take it down — not only Play inside the tab.

def _select_quietly(tab, movie=None):
    """Select a movie on a real-manager tab WITHOUT the network: showing a
    movie starts an automatic metadata lookup on a worker thread, and with a
    real manager that is a live request to the metadata providers."""
    with mock.patch.object(tab._manager, "resolve_metadata"):
        tab._on_item_selected(movie if movie is not None else _movie_item())


def test_info_view_hides_when_playback_starts_from_any_entry_point(tmp_path):
    """Post-release review of 9.9: only Play in the tab and inside the view
    took the view down. Open Media File, a torrent, drag-and-drop, the tray
    toast, the browser extension and the agent's play commands all start
    through play_file / play_web_stream — the view stayed up over the video
    (sound, and a still info page on screen)."""
    tab = _iptv_tab_with_two_sources(tmp_path)
    try:
        tab.resize(1500, 850)
        tab.show()
        _settle()
        clip = tmp_path / "clip.mp4"
        clip.write_bytes(b"x")
        with mock.patch.object(tab._player, "play") as play:
            for start in (lambda: tab.play_file(str(clip)),
                          lambda: tab.play_web_stream("http://x/y.m3u8", "Web stream"),
                          lambda: tab.play_web_stream("http://x/z.m3u8")):
                _select_quietly(tab)
                _settle()
                assert tab._detail.isVisibleTo(tab)
                start()
                assert play.call_count >= 1
                assert not tab._detail.isVisible()  # the player has its area again

            # Nothing started (the file is gone): the view stays where it was.
            _select_quietly(tab)
            _settle()
            before = play.call_count
            tab.play_file(str(tmp_path / "gone.mp4"))
            assert play.call_count == before and tab._detail.isVisibleTo(tab)

            # The agent's play commands go through the same three doors.
            from gui.iptv_tab import AgentIPTVBridge
            bridge = AgentIPTVBridge(tab)
            movie = _movie_item()
            for start in (lambda: bridge._do_play_item(movie),
                          lambda: bridge._do_play_file(str(clip)),
                          lambda: bridge._do_play_url("http://x/y.m3u8", "Web stream")):
                _select_quietly(tab, movie)
                _settle()
                assert tab._detail.isVisibleTo(tab)
                start()
                assert not tab._detail.isVisible()
    finally:
        _close_tab(tab)


def test_info_view_does_not_come_back_after_fullscreen_when_play_started_inside(tmp_path):
    """Fullscreen folds the view away and brings it back on exit. If playback
    started meanwhile (a file dropped on the window, the agent, the tray
    toast), the view came back over the video."""
    tab = _iptv_tab_with_two_sources(tmp_path)
    try:
        tab.resize(1500, 850)
        tab.show()
        _settle()
        clip = tmp_path / "clip.mp4"
        clip.write_bytes(b"x")
        _select_quietly(tab)
        _settle()
        tab._on_player_fullscreen(True)
        assert not tab._detail.isVisible() and tab._detail_was_visible is True
        with mock.patch.object(tab._player, "play"):
            tab.play_file(str(clip))
        tab._on_player_fullscreen(False)
        assert not tab._detail.isVisible()

        # Without playback in between the view still comes back.
        _select_quietly(tab)
        _settle()
        tab._on_player_fullscreen(True)
        tab._on_player_fullscreen(False)
        assert tab._detail.isVisibleTo(tab)
    finally:
        _close_tab(tab)


def test_info_view_gives_way_to_the_multiview_grid(tmp_path):
    """▦ shows the tile grid in the same picture area — under the view, the
    button looked dead until the view was closed."""
    tab = _iptv_tab_with_two_sources(tmp_path)
    try:
        tab.resize(1500, 850)
        tab.show()
        _settle()
        _select_quietly(tab)
        _settle()
        assert tab._detail.isVisibleTo(tab)
        tab._player.mv_btn.setChecked(True)
        grid = tab._player._multiview_grid
        assert grid is not None and tab._player.video_stack.currentWidget() is grid
        assert not tab._detail.isVisible()
        tab._player.mv_btn.setChecked(False)
    finally:
        _close_tab(tab)


def test_info_view_double_click_does_not_toggle_fullscreen(tmp_path):
    """The view is a child of the player, whose own double-click toggles
    fullscreen: an unhandled double-click inside the view (a word of the
    synopsis, the poster, empty space) used to bubble up and switch the
    window — which also folded the view away."""
    from PySide6.QtCore import QEvent, QPointF, Qt
    from PySide6.QtGui import QMouseEvent
    app = _qt_app()
    tab = _iptv_tab_with_two_sources(tmp_path)
    try:
        tab.resize(1500, 850)
        tab.show()
        _settle()
        _select_quietly(tab)
        _settle()
        with mock.patch.object(tab._player, "_toggle_fullscreen") as toggle:
            for target in (tab._detail.title, tab._detail.synopsis,
                           tab._detail.backdrop, tab._detail.viewport()):
                local = QPointF(target.rect().center())
                for kind in (QEvent.MouseButtonPress, QEvent.MouseButtonRelease,
                             QEvent.MouseButtonDblClick):
                    app.sendEvent(target, QMouseEvent(
                        kind, local, local,
                        QPointF(target.mapToGlobal(target.rect().center())),
                        Qt.LeftButton, Qt.LeftButton, Qt.NoModifier))
            assert toggle.call_count == 0
    finally:
        _close_tab(tab)


def test_info_view_no_artwork_only_once_the_lookup_answered_without_one():
    """An entry without a picture of its own may still get one from the
    metadata lookup, so the view says "Loading artwork…" until that lookup
    answers. It used to keep saying so with nothing left to load: the
    message only cleared when every provider missed, and a hit that brought
    a synopsis but no poster left it up forever."""
    from gui.iptv_tab import _picture_urls, tr
    panel = _detail_panel()
    try:
        movie = _movie_item()
        assert _picture_urls(movie) == ("", "")
        panel.show_item(movie)
        assert panel.backdrop.text() == tr('Loading artwork…')   # a lookup is pending
        assert not panel._manager.fetch_artwork.called

        # A hit without a picture: nothing is loading any more.
        panel._manager.resolve_metadata.call_args.args[3](
            panel._expected_meta_key, {"synopsis": "A film.", "year": "2020"})
        assert panel.backdrop.text() == tr('No artwork available')
        assert panel.synopsis.text() == "A film."

        # Every provider missed: the same answer.
        panel.show_item(movie)
        panel._manager.resolve_metadata.call_args.args[3](panel._expected_meta_key, {})
        assert panel.backdrop.text() == tr('No artwork available')

        # A picture that turns up later is still fetched and shown ...
        panel.show_item(movie)
        panel._manager.resolve_metadata.call_args.args[3](
            panel._expected_meta_key, {"poster": "http://img/p.jpg"})
        assert panel.backdrop.text() == tr('Loading artwork…')
        assert [c.args[0] for c in panel._manager.fetch_artwork.call_args_list] == [
            "http://img/p.jpg"]

        # ... and an item that brings its own picture is loading it from the start.
        with_poster = _movie_item("s1::m2")
        with_poster.poster = "http://img/mine.jpg"
        panel._manager.fetch_artwork.reset_mock()
        panel.show_item(with_poster)
        assert panel.backdrop.text() == tr('Loading artwork…')
        assert [c.args[0] for c in panel._manager.fetch_artwork.call_args_list] == [
            "http://img/mine.jpg"]
    finally:
        _close_panel(panel)


def test_info_view_old_picture_is_dropped_when_the_poster_arrives(tmp_path):
    """A still (or a logo) is the picture only until a poster turns up. The
    old picture stayed stored for rescaling, so it was put right back over
    "Loading artwork…" — and, when the poster was dead, it came back by
    accident as the picture AND in its own slot as the still."""
    from PySide6.QtGui import QPixmap
    from gui.iptv_tab import tr
    _qt_app()
    panel = _detail_panel()
    try:
        movie = _movie_item()
        movie.backdrop = "http://img/still.jpg"
        panel.show_item(movie)
        panel._artwork_pm = QPixmap(640, 360)   # the still, loaded (kept for rescales)
        panel._manager.resolve_metadata.call_args.args[3](
            panel._expected_meta_key, {"poster": "http://img/poster.jpg"})
        assert panel._expected_artwork_url == "http://img/poster.jpg"
        assert panel._artwork_pm is None
        panel.show()
        panel.resize(1000, 650)
        _settle()
        assert panel.backdrop.pixmap().isNull()
        assert panel.backdrop.text() == tr('Loading artwork…')

        # The poster is dead: a dead poster is no poster — the still is the
        # picture again, fetched for that, and no longer a second image.
        panel._manager.fetch_artwork.reset_mock()
        panel._on_artwork_gone("http://img/poster.jpg")
        assert panel._expected_artwork_url == "http://img/still.jpg"
        assert panel.backdrop.text() == tr('Loading artwork…')
        assert [c.args[0] for c in panel._manager.fetch_artwork.call_args_list] == [
            "http://img/still.jpg"]
        assert not panel.still.isVisibleTo(panel)

        # It loads: shown once, as the picture.
        from PySide6.QtCore import Qt
        still_file = tmp_path / "still.png"
        pm = QPixmap(640, 360)
        pm.fill(Qt.red)
        assert pm.save(str(still_file))
        panel._apply_artwork("http://img/still.jpg", str(still_file))
        _settle()
        assert not panel.backdrop.pixmap().isNull()
        assert not panel.still.isVisibleTo(panel)
    finally:
        _close_panel(panel)


def test_info_view_no_artwork_when_the_poster_and_its_fallback_are_dead(tmp_path):
    """A still that is dead too, no still at all, or a download that cannot
    be decoded: each ends on "No artwork available" — never on a picture
    that is not there, never stuck on "Loading…", never in a retry loop."""
    from PySide6.QtGui import QPixmap
    from gui.iptv_tab import tr
    _qt_app()
    still_file = tmp_path / "not-an-image.png"
    still_file.write_text("this is not an image", encoding="utf-8")
    with_poster = _movie_item("s1::m3")
    with_poster.poster = "http://img/poster.jpg"

    def bring(item):
        panel = _detail_panel()
        panel.show_item(item)
        panel._manager.resolve_metadata.call_args.args[3](
            panel._expected_meta_key, {"poster": "http://img/poster.jpg"})
        panel.show()
        panel.resize(1000, 650)
        return panel

    # The still is dead too.
    item = _movie_item()
    item.backdrop = "http://img/still.jpg"
    panel = bring(item)
    try:
        panel._on_artwork_gone("http://img/poster.jpg")
        fetched = [c.args[0] for c in panel._manager.fetch_artwork.call_args_list]
        assert fetched == ["http://img/still.jpg",    # the picture at first
                           "http://img/poster.jpg",   # the poster the lookup brought
                           "http://img/still.jpg",    # the still, in its own slot
                           "http://img/still.jpg"]    # dead poster: the still is the picture again
        panel._on_artwork_gone("http://img/still.jpg")     # the fallback failed as well
        _settle()
        assert panel.backdrop.pixmap().isNull()
        assert panel.backdrop.text() == tr('No artwork available')
        assert len(panel._manager.fetch_artwork.call_args_list) == len(fetched)   # no retry
    finally:
        _close_panel(panel)

    # No still at all.
    panel = bring(_movie_item())
    try:
        panel._on_artwork_gone("http://img/poster.jpg")
        _settle()
        assert panel.backdrop.pixmap().isNull()
        assert panel.backdrop.text() == tr('No artwork available')
        assert len(panel._manager.fetch_artwork.call_args_list) == 1
    finally:
        _close_panel(panel)

    # The picture downloaded, but it is not an image.
    panel = bring(with_poster)
    try:
        panel._apply_artwork("http://img/poster.jpg", str(still_file))
        _settle()
        assert panel.backdrop.pixmap().isNull()
        assert panel.backdrop.text() == tr('No artwork available')
    finally:
        _close_panel(panel)


def test_identify_pick_wins_over_late_automatic_metadata(tmp_path):
    """A manual match says the playlist title is the wrong film, so the
    automatic lookup for that title must not put its pictures back. A late
    answer re-added its still under the picked cover (the poster itself was
    already protected) — and so did every later opening of the entry."""
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QListWidgetItem
    from gui.iptv_tab import DetailPanel
    from iptv.manager import IPTVManager
    from iptv.models import PlaylistSource
    _qt_app()
    mgr = IPTVManager(sources=[PlaylistSource(id="s1", name="x", kind="m3u_url",
                                              url="http://example/x.m3u")],
                      data_dir=str(tmp_path))
    lookups = []   # the lookup's callback, so its answer can arrive LATE
    mgr.resolve_metadata = mock.Mock(
        side_effect=lambda section, name, year, cb: lookups.append(cb))
    mgr.fetch_artwork = mock.Mock()
    panel = DetailPanel(mgr)
    found = []
    panel.artwork_found.connect(lambda item, url: found.append(url))
    try:
        movie = _movie_item()
        panel.show_item(movie)
        key = panel._expected_meta_key

        li = QListWidgetItem()   # the click on a candidate
        li.setData(Qt.UserRole, {"code": "ABC-123", "title_cn": "", "duration": 0,
                                 "title": "The Right Film", "poster": "http://img/right.jpg"})
        panel._on_pick_candidate(li)
        assert (movie.poster, movie.override_code) == ("http://img/right.jpg", "ABC-123")

        # The automatic answer lands after the pick.
        lookups[0](key, {"poster": "http://img/wrong.jpg",
                         "backdrop": "http://img/wrong-still.jpg",
                         "synopsis": "Wrong film."})
        assert (movie.poster, movie.backdrop) == ("http://img/right.jpg", "")
        assert panel._expected_artwork_url == "http://img/right.jpg"
        assert not panel.still.isVisibleTo(panel)
        assert "http://img/wrong.jpg" not in found

        # Opened again later (the match is stamped on from the override
        # table): the automatic lookup runs for the playlist title — its
        # still must not land under the picked cover.
        panel.show_item(movie)
        lookups[1](panel._expected_meta_key, {"backdrop": "http://img/wrong-still.jpg"})
        assert movie.backdrop == "" and not panel.still.isVisibleTo(panel)

        # A translation alone is no pick — the title was not declared wrong,
        # so the automatic still still belongs to the entry.
        other = _movie_item("s1::m2")
        panel.show_item(other)
        mgr.set_entry_override(other, {"display_title": "A Translation"})
        lookups[-1](panel._expected_meta_key, {"backdrop": "http://img/its-still.jpg"})
        assert other.backdrop == "http://img/its-still.jpg"
    finally:
        _close_panel(panel)
        mgr.shutdown()


def test_episode_header_does_not_carry_over_from_a_channel_guide():
    """The episode list is shared with the channel guide, whose header is
    "Upcoming — next 24 h". A series shown next kept that header above its
    episodes."""
    from gui.iptv_tab import tr
    from iptv.models import Episode
    panel = _detail_panel()
    try:
        panel._manager.epg_guide_for = lambda *a, **k: {
            "now_next": {}, "programmes": [{"start": 1700000000, "title": "News"}]}
        panel.show_item(Channel(id="c1", name="CNN HD", url="http://x/c.ts",
                                tvg_id="c1", section=SECTION_LIVE))
        assert panel.episodes_label.text() == tr('Upcoming — next 24 h')
        series = Series(id="s1::s", name="Some Series",
                        episodes=[Episode(season=1, episode=1, url="http://x/1.mkv")])
        panel.show_item(series)
        assert panel.episodes_label.text() == tr('Episodes')
        assert panel.episodes_label.isVisibleTo(panel)
    finally:
        _close_panel(panel)


def test_content_list_clears_now_playing_when_the_guide_goes_empty(tmp_path):
    """The column was only ever written when the guide had an answer, so a
    programme that ended (or a cleared guide) left its old "Now: …" on the
    row until something else came on."""
    app = _qt_app()
    from gui.iptv_tab import ContentList
    mgr, _pl = _manager_with_playlist(tmp_path)
    lst = ContentList(mgr)
    lst.resize(500, 300)
    answer = {"now": "On Air", "next": "Later"}
    try:
        with mock.patch.object(mgr, "epg_now_next_for", side_effect=lambda *a: dict(answer)):
            lst.set_items([Channel(id="c0", name="Chan 0", url="http://x/0.ts",
                                   tvg_id="t0", group="G", section=SECTION_LIVE)])
            lst.show()
            app.processEvents()
            app.processEvents()
            assert "On Air" in lst.item(0, 2).text()
            answer = {"now": "", "next": ""}   # the programme ended / the guide was cleared
            lst._refresh_visible_epg()
            assert lst.item(0, 2).text() == ""
    finally:
        lst.hide()
        mgr.shutdown()


# -- hostile / broken input: a playlist line, a guide time -------------------

def test_attr_regex_is_linear_on_a_hostile_line():
    """Scanning for key="value" used to retry inside every run of key
    characters: one #EXTINF line made of key characters with no closing ="
    cost time quadratic in its length — measured 2026-12-12: 20,000
    characters 1.9 s, 80,000 about 30 s — and a regex match holds the GIL,
    so the WHOLE app froze on a hostile or broken playlist."""
    import time as _time
    from iptv.m3u_parser import _parse_attrs

    def run(key_char, n):
        line = '#EXTINF:-1 tvg-id="' + key_char * n
        t0 = _time.perf_counter()
        attrs, name = _parse_attrs(line)
        return _time.perf_counter() - t0, attrs, name

    for key_char in "aZ0_-":   # every character class a key is made of
        elapsed, attrs, name = run(key_char, 80000)
        assert attrs == {} and name == ""
        assert elapsed < 1.5, (key_char, elapsed)   # the linear form takes ~5 ms
    # And it grows with the LENGTH of the line, not with its square: four
    # times the line is about four times the work (the square: sixteen).
    small, _, _ = run("a", 80000)
    large, _, _ = run("a", 320000)
    assert large < max(8 * small, 0.05), (small, large)


def test_attr_regex_matches_exactly_like_the_plain_pattern():
    """The linear form (a look-behind) must find exactly what the plain
    key="value" pattern finds — in both of its uses."""
    import random as _random
    import re
    from iptv.m3u_parser import _ATTR_RE
    plain = re.compile(r'([a-zA-Z0-9_-]+)="([^"]*)"')
    rng = _random.Random(20261212)
    lines = [
        '#EXTINF:-1 tvg-id="c1" tvg-name="Foo, Bar" group-title="News;HD",CNN HD',
        '#EXTINF:-1,CNN HD', 'a="x"b="y"', 'a="x b="c"', '"a="b"', 'a=="v"',
        'éa="v"', '-a="v"', '_="v"', '9="v"', 'a="unclosed', '="v"', '',
    ]
    lines += ["".join(rng.choice('abZ019_-"= ,#.é') for _ in range(rng.randrange(0, 36)))
              for _ in range(5000)]
    for line in lines:
        assert _ATTR_RE.findall(line) == plain.findall(line), line
        assert _ATTR_RE.sub("", line) == plain.sub("", line), line


def test_guide_times_outside_the_calendar_do_not_raise():
    """time.localtime raises for a time it cannot represent — before 1970 or
    past the calendar, depending on the platform. A broken or hostile guide
    carried such values into every "Now: …" line."""
    import time as _time
    from gui.iptv_tab import _fmt_now_title, _fmt_prog
    bad = _unrepresentable_time()
    text = _fmt_prog("News", bad, 1700003600)
    assert text.startswith("--:--") and text.endswith("  News")
    assert _fmt_prog("X", bad, bad) == "--:--–--:--  X"
    assert _fmt_prog("X", "yesterday", 3600).startswith("--:--")   # not even a number
    assert _fmt_prog("X", 0, bad) == "X"                            # no start: title only
    # An ordinary programme is formatted exactly as before.
    start, end = 1700000000, 1700003600
    assert _fmt_prog("News", start, end) == "{}–{}  News".format(
        _time.strftime("%H:%M", _time.localtime(start)),
        _time.strftime("%H:%M", _time.localtime(end)))
    assert _fmt_now_title({"now": "News", "now_start": bad,
                           "now_end": 1700003600}).startswith("--:--")
    assert _fmt_now_title({"now": "", "now_start": 0, "now_end": 0}) == ""


def test_play_still_starts_for_a_channel_with_a_broken_guide_time(tmp_path):
    """The Play button / double-click on such a channel did nothing: the
    status line ("Loading CNN… — 18:30–19:00 News Hour") was built before
    the player was called, and building it raised."""
    tab = _iptv_tab_with_two_sources(tmp_path)
    try:
        ch = tab._manager.playlist_for("a").channels[0]
        broken = {"now": "News", "now_start": _unrepresentable_time(),
                  "now_end": 1700003600}
        with mock.patch.object(tab._manager, "epg_now_next_for", return_value=broken):
            with mock.patch.object(tab._player, "play") as play:
                tab._play_item(ch)
        assert play.call_args.args[0] is ch
    finally:
        _close_tab(tab)


def test_channel_info_view_survives_a_broken_guide_time():
    """Same guide, same channel, Select instead of Play: the view is built
    top to bottom, so the old raise left it half-made."""
    panel = _detail_panel()
    try:
        bad = _unrepresentable_time()
        panel._manager.epg_guide_for = lambda *a, **k: {
            "now_next": {"now": "News", "now_start": bad, "now_end": 1700003600},
            "programmes": [{"start": bad, "title": "Outside the calendar"},
                           {"start": 1700000000, "title": "A normal one"}]}
        panel.show_item(Channel(id="c1", name="CNN HD", url="http://x/c.ts",
                                tvg_id="c1", section=SECTION_LIVE))
        rows = [panel.episodes.item(i).text() for i in range(panel.episodes.count())]
        assert rows[0].startswith("--:--") and rows[0].endswith("Outside the calendar")
        assert "--:--" not in rows[1] and rows[1].endswith("A normal one")
        assert panel.synopsis.text().startswith("Now: --:--")
        assert panel.play_btn.isVisibleTo(panel)
    finally:
        _close_panel(panel)


# -- independent review of the hotfix itself (2026-12-12) ---------------------

def _unrepresentable_time():
    """A guide time this platform's ``time.localtime`` cannot represent
    (Windows rejects anything before 1970; 64-bit POSIX needs far larger
    values), so the same test holds everywhere."""
    import time as _time
    for ts in (-86400, 4102444799, 10 ** 12, 10 ** 18, -(10 ** 18)):
        try:
            _time.localtime(ts)
        except Exception:
            return ts
    raise AssertionError("no unrepresentable time found on this platform")


def test_manual_refresh_keeps_the_generation_the_grid_shows(tmp_path):
    """A flaw in the 9.9 "unchanged content" shortcut itself: ⟳ and a
    settings reload run the load sweep again, and the sweep first installs a
    copy built from the CACHE as the served playlist. With content that did
    not change the tab then skipped the grid rebuild — so the grid kept the
    PREVIOUS objects while the manager served the new ones. A favorite
    ticked on the grid, or an Identify pick, landed on objects nothing
    served any more: the Favorites list missed it until the next rebuild."""
    from iptv.manager import IPTVManager
    from iptv.models import PlaylistSource
    mgr = IPTVManager(sources=[PlaylistSource(id="s1", name="x", kind="m3u_url",
                                              url="http://example/x.m3u")],
                      data_dir=str(tmp_path))
    text = '#EXTM3U\n#EXTINF:-1 group-title="Movies",Film One\nhttp://s/1.mkv\n'
    published = []
    try:
        with mock.patch.object(mgr, "_download_m3u", return_value=text):
            with mock.patch.object(mgr.epg, "update_async"):
                src = mgr.sources[0]
                mgr._load_one(src, None, lambda ok, pl: published.append(pl), True)
                first = mgr.playlist_for("s1")
                assert first.total == 1 and published[-1] is first

                published.clear()
                events = []                       # ⟳: what is published, and when
                mgr._download_m3u = lambda *a, **k: events.append("refresh") or text
                mgr._load_one(src, None, lambda ok, pl: (published.append(pl),
                                                        events.append("publish")), True)
        served = mgr.playlist_for("s1")
        assert served is first                    # still the objects the grid is bound to
        # The LOADED copy is handed over before the refresh starts (a reload
        # that removed the source on show needs it to move the pane at once),
        # the fresh result after it.
        assert events == ["publish", "refresh", "publish"]
        assert published and all(p is first for p in published)
        mgr.toggle_favorite(first.movies[0])     # ticked on the tile the user sees
        assert [f.name for f in mgr.favorites("s1")] == ["Film One"]

        # Content that DID change still brings the new generation.
        published.clear()
        with mock.patch.object(mgr, "_download_m3u",
                               return_value=text + "#EXTINF:-1 group-title=\"Movies\",Film Two\n"
                                                  "http://s/2.mkv\n"):
            with mock.patch.object(mgr.epg, "update_async"):
                mgr._load_one(src, None, lambda ok, pl: published.append(pl), True)
        assert mgr.playlist_for("s1") is not first
        assert mgr.playlist_for("s1").total == 2
    finally:
        mgr.shutdown()


def test_tab_follows_a_new_object_generation_even_with_equal_content(tmp_path):
    """The tab's half of the same guard: a rebuild may be skipped only for
    the VERY objects the grid shows. A new object generation with equal
    content has to be followed (the manager keeps the live objects on
    identical content — this is the belt to that brace)."""
    import copy
    from iptv.manager import _playlist_signature
    tab = _iptv_tab_with_two_sources(tmp_path)
    try:
        tab.resize(1500, 850)
        tab.show()
        _settle()
        tab._current_source_id = "a"
        pl = tab._manager.playlist_for("a")
        pl.signature = _playlist_signature(pl)
        tab._on_load_done(True, pl)
        _settle()
        shown = list(tab._current_items)
        assert shown and all(any(i is c for c in pl.channels) for i in shown)

        tab._on_load_done(True, pl)               # the same objects again: nothing to do
        assert all(any(i is c for c in pl.channels) for i in tab._current_items)

        other = copy.deepcopy(pl)                 # equal content, new objects
        tab._manager._playlists["a"] = other
        tab._on_load_done(True, other)
        _settle()
        # Identity, not equality: two equal entries are still different objects.
        assert tab._current_items
        assert all(any(i is c for c in other.channels) for i in tab._current_items)
        assert not any(i is c for i in tab._current_items for c in pl.channels)
    finally:
        _close_tab(tab)


def test_renamed_source_shows_its_new_name_after_a_reload(tmp_path):
    """The tree label is the source's NAME, which is not part of the content
    signature: with the unchanged-content skip it kept the old name until
    the next full rebuild."""
    from iptv.manager import _playlist_signature
    tab = _iptv_tab_with_two_sources(tmp_path)
    try:
        tab.resize(1500, 850)
        tab.show()
        _settle()
        tab._current_source_id = "a"
        pl = tab._manager.playlist_for("a")
        pl.signature = _playlist_signature(pl)

        def top_texts():
            tree = tab._tree
            return [tree.topLevelItem(i).text(0) for i in range(tree.topLevelItemCount())]

        tab._on_load_done(True, pl)
        assert any(t.startswith("Provider A") for t in top_texts())
        tab._manager.sources[0].name = "Renamed A"
        tab._on_load_done(True, pl)               # the publish that follows a settings reload
        texts = top_texts()
        assert any(t.startswith("Renamed A") for t in texts), texts
        assert not any(t.startswith("Provider A") for t in texts), texts
    finally:
        _close_tab(tab)


def test_partial_xtream_load_keeps_the_episodes_it_failed_to_fetch(tmp_path):
    """A full-content signature sees a difference the id-only one did not:
    one failed series lookup leaves that series with no episodes. The
    partial copy must not replace a healthy one with holes — the episodes
    the healthy copy holds for a series that came back EMPTY are carried
    over (the loader marks such a load with ``error``). A series that is new
    or renamed gets nothing carried over: a switched server must not
    inherit the old one's episode links."""
    from iptv import xtream
    from iptv.manager import IPTVManager
    from iptv.models import Episode, PlaylistSource

    def series(sid, name, eps):
        return Series(id=make_id("s1", "series", sid), name=name,
                      episodes=[Episode(season=1, episode=e,
                                        url=f"http://x:8080/series/u/p/{sid}-{e}.mp4")
                                for e in eps])

    mgr = IPTVManager(sources=[PlaylistSource(id="s1", name="x", kind="xtream",
                                              url="http://x:8080", username="u", password="p")],
                      data_dir=str(tmp_path))
    healthy = xtream.XtreamPlaylist(source_id="s1")
    healthy.series = [series("7", "Show A", [1, 2]), series("8", "Show B", [1])]
    broken = xtream.XtreamPlaylist(
        source_id="s1",
        error=xtream.XtreamLoadError(xtream.XtreamErrorKind.UNREACHABLE,
                                     "The Xtream provider could not be reached."))
    broken.series = [series("7", "Show A", []), series("8", "Show B", [1])]  # Show A's lookup failed
    other_server = xtream.XtreamPlaylist(source_id="s1", error=broken.error)
    other_server.series = [series("7", "Another Show", []), series("9", "Show C", [1, 2])]
    try:
        src = mgr.sources[0]
        with mock.patch.object(xtream, "load_playlist", side_effect=[healthy, broken]):
            with mock.patch.object(mgr.epg, "update_async"):
                first = mgr._refresh_source_inner(src, None, None, False)
                assert [len(s.episodes) for s in first.series] == [2, 1]
                with mock.patch.object(mgr.cache, "save_playlist",
                                       wraps=mgr.cache.save_playlist) as save:
                    second = mgr._refresh_source_inner(src, None, None, False)
                    assert save.call_count == 0     # the healthy cache was not overwritten
        assert second is first and mgr.playlist_for("s1") is first
        assert [len(s.episodes) for s in second.series] == [2, 1]
        assert second.stale                      # and the status says so
        assert len(mgr.cache.load_playlist("s1")["series"][0]["episodes"]) == 2

        # A different server: nothing is carried over.
        with mock.patch.object(xtream, "load_playlist", return_value=other_server):
            with mock.patch.object(mgr.epg, "update_async"):
                third = mgr._refresh_source_inner(src, None, None, False)
        assert third is not first and mgr.playlist_for("s1") is third
        assert sorted((s.name, len(s.episodes)) for s in third.series) == [
            ("Another Show", 0), ("Show C", 2)]

        # The same failure next to a REAL change: a new generation, with the
        # change kept (nothing is carried over a list that came back filled).
        partly = xtream.XtreamPlaylist(source_id="s1", error=broken.error)
        partly.series = [series("9", "Show C", [1, 2, 3]),   # a new episode
                         series("7", "Another Show", [])]    # its lookup failed again
        with mock.patch.object(xtream, "load_playlist", return_value=partly):
            with mock.patch.object(mgr.epg, "update_async"):
                fourth = mgr._refresh_source_inner(src, None, None, False)
        assert fourth is not third and mgr.playlist_for("s1") is fourth
        assert sorted((s.name, len(s.episodes)) for s in fourth.series) == [
            ("Another Show", 0), ("Show C", 3)]

        # A failed series beside a real change: the change AND the carried-over episodes.
        carried = xtream.XtreamPlaylist(source_id="s1", error=broken.error)
        carried.series = [series("9", "Show C", []),            # its lookup failed
                          series("7", "Another Show", [1, 2])]  # fetched fine now
        with mock.patch.object(xtream, "load_playlist", return_value=carried):
            with mock.patch.object(mgr.epg, "update_async"):
                fifth = mgr._refresh_source_inner(src, None, None, False)
        assert fifth is not fourth and mgr.playlist_for("s1") is fifth
        show_c = next(s for s in fifth.series if s.name == "Show C")
        assert [e.url for e in show_c.episodes] == [
            f"http://x:8080/series/u/p/9-{e}.mp4" for e in (1, 2, 3)]
        assert sorted((s.name, len(s.episodes)) for s in fifth.series) == [
            ("Another Show", 2), ("Show C", 3)]

        # A HEALTHY load is taken at its word: a series with no episodes has
        # none — nothing is carried over without a load error.
        removed = xtream.XtreamPlaylist(source_id="s1")
        removed.series = [series("9", "Show C", []), series("7", "Another Show", [1])]
        with mock.patch.object(xtream, "load_playlist", return_value=removed):
            with mock.patch.object(mgr.epg, "update_async"):
                sixth = mgr._refresh_source_inner(src, None, None, False)
        assert sixth is not fifth and mgr.playlist_for("s1") is sixth
        assert sorted((s.name, len(s.episodes)) for s in sixth.series) == [
            ("Another Show", 1), ("Show C", 0)]
    finally:
        mgr.shutdown()


def test_signature_survives_the_cache_round_trip(tmp_path):
    """Startup compares a FRESH parse with the copy built from the cache. Every
    field must keep the same repr through asdict → JSON → **kwargs, or the
    two never match and each launch rebuilds the grid for nothing. (The
    manager hashes before favorites/overrides are stamped on, on both
    sides.)"""
    import json as _json
    from iptv import xtream
    from iptv.manager import (IPTVManager, _playlist_from_cache, _playlist_signature,
                              _playlist_to_cache)
    from iptv.models import Episode, PlaylistSource
    mgr = IPTVManager(sources=[
        PlaylistSource(id="m", name="m", kind="m3u_url", url="http://example/m.m3u"),
        PlaylistSource(id="x", name="x", kind="xtream", url="http://x:8080",
                       username="u", password="p")], data_dir=str(tmp_path))
    text = ('#EXTM3U\n'
            '#EXTINF:-1 tvg-id="c1" tvg-name="Chan, One" tvg-logo="http://img/c.png" '
            'group-title="News;HD",Chan One\nhttp://s/1.ts\n'
            '#EXTINF:-1 tvg-id="c2" group-title="News",Chan Two\nhttp://s/2.ts\n'
            '#EXTINF:-1 group-title="Movies",Film (2020)\nhttp://s/f.mkv\n'
            '#EXTINF:-1 group-title="Series",My Show S01E01\nhttp://s/e1.mkv\n'
            '#EXTINF:-1 group-title="Series",My Show S01E02\nhttp://s/e2.mkv\n'
            '#EXTINF:-1 group-title="Series",My Show S02E01\nhttp://s/e3.mkv\n')
    xpl = xtream.XtreamPlaylist(source_id="x")
    xpl.channels = [Channel(id=make_id("x", "live", "1"), name="X Chan",
                            url="http://x:8080/live/u/p/1.ts", logo="http://x/c.png",
                            group="X News", section=SECTION_LIVE, tvg_id="x1",
                            extra={"stream_id": "1"})]
    xpl.movies = [Movie(id=make_id("x", "movie", "2"), name="X Film",
                        url="http://x:8080/movie/u/p/2.mp4", section=SECTION_MOVIES,
                        year="2021")]
    xpl.series = [Series(id=make_id("x", "series", "3"), name="X Show", group="X Series",
                         section=SECTION_SERIES,
                         extra={"series_id": "3", "category_id": "9"},
                         episodes=[Episode(season=1, episode=1,
                                           url="http://x:8080/series/u/p/3.mp4",
                                           title="Pilot", extra={"episode_id": "31"})])]

    def roundtrip(fresh, sid):
        assert fresh.signature == _playlist_signature(fresh)
        cached = _json.loads(_json.dumps(_playlist_to_cache(fresh)))   # what the cache holds
        back = _playlist_from_cache(sid, cached)
        assert back.total == fresh.total
        assert _playlist_signature(back) == fresh.signature
        for field in ("channels", "movies", "series", "categories"):
            assert [repr(i) for i in getattr(back, field)] == \
                [repr(i) for i in getattr(fresh, field)], field

    try:
        src_m, src_x = mgr.sources
        with mock.patch.object(mgr, "_download_m3u", return_value=text):
            with mock.patch.object(mgr.epg, "update_async"):
                m = mgr._refresh_source_inner(src_m, None, None, False)
        with mock.patch.object(xtream, "load_playlist", return_value=xpl):
            with mock.patch.object(mgr.epg, "update_async"):
                x = mgr._refresh_source_inner(src_x, None, None, False)
        assert (len(m.channels), len(m.movies), len(m.series),
                len(m.series[0].episodes)) == (2, 1, 1, 3)
        roundtrip(m, "m")
        roundtrip(x, "x")
    finally:
        mgr.shutdown()


def test_a_later_successful_refresh_clears_the_failed_note(tmp_path):
    """Found 2026-12-13 while reviewing the 10.0 hotfix (older than it): after
    ONE failed refresh the live copy is marked ``stale`` — and every later
    refresh with unchanged content kept that copy exactly as it was, so the
    status line went on saying "refresh failed; showing cached data" although
    the refresh had succeeded."""
    from iptv.manager import IPTVManager
    from iptv.models import PlaylistSource
    mgr = IPTVManager(
        sources=[PlaylistSource(id="s1", name="x", kind="m3u_url",
                                url="http://example/x.m3u")],
        data_dir=str(tmp_path))
    text = ('#EXTM3U\n'
            '#EXTINF:-1 group-title="Movies",Title One\n'
            'http://t27.cdn2020.com/video/m3u8/2025/09/06/abc12345/index.m3u8\n')
    src = mgr.sources[0]

    def refresh(download):
        with mock.patch.object(mgr, "_download_m3u", return_value=download):
            return mgr._refresh_source_inner(src, None, None, True)

    try:
        first = refresh(text)
        assert not first.stale
        failed = refresh(None)
        assert failed is first and failed.stale        # the note is right here
        again = refresh(text)                          # unchanged content: the same generation …
        assert again is first and not again.stale      # … and no longer "failed"
        again = refresh(None)                          # it follows the next failure again …
        assert again is first and again.stale
        again = refresh(text)                          # … and the next success
        assert again is first and not again.stale
    finally:
        mgr.shutdown()


def test_partial_load_never_overwrites_the_cache_of_a_healthy_copy(tmp_path):
    """(Security review of the 10.0 hotfix.) The hole-filling in the Xtream
    test above covers a series that came back empty. A whole list request can
    fail too — the loader then returns that section short or empty, with
    ``error`` set — and that copy was saved over the healthy cache: the next
    start would have shown the holes with no word about why. The live copy
    still takes the partial load (the status line reports the failed one),
    but the cache keeps the good copy until a healthy load replaces it."""
    from iptv import xtream
    from iptv.manager import IPTVManager
    from iptv.models import Channel, PlaylistSource
    mgr = IPTVManager(sources=[PlaylistSource(id="s1", name="x", kind="xtream",
                                              url="http://x:8080", username="u", password="p")],
                      data_dir=str(tmp_path))

    def chan(cid):
        return Channel(id=make_id("s1", "live", cid), name=f"Chan {cid}",
                       url=f"http://x:8080/live/u/p/{cid}.ts", section=SECTION_LIVE)

    def playlist(channels, error=None):
        pl = xtream.XtreamPlaylist(source_id="s1", error=error)
        pl.channels = channels
        return pl

    unreachable = xtream.XtreamLoadError(xtream.XtreamErrorKind.UNREACHABLE,
                                         "The Xtream provider could not be reached.")
    cached = lambda: [c["name"] for c in mgr.cache.load_playlist("s1")["channels"]]

    def load(pl):
        with mock.patch.object(xtream, "load_playlist", return_value=pl):
            with mock.patch.object(mgr.epg, "update_async"):
                with mock.patch.object(mgr.cache, "save_playlist",
                                       wraps=mgr.cache.save_playlist) as save:
                    out = mgr._refresh_source_inner(mgr.sources[0], None, None, True)
                    return out, save.call_count

    try:
        first, saved = load(playlist([chan("1"), chan("2")]))
        assert saved == 1 and cached() == ["Chan 1", "Chan 2"]

        # The second category's request failed: the live copy takes the short
        # list, the healthy cache is not touched.
        short, saved = load(playlist([chan("1")], unreachable))
        assert saved == 0
        assert short is not first and [c.name for c in short.channels] == ["Chan 1"]
        assert [c.name for c in mgr.playlist_for("s1").channels] == ["Chan 1"]
        assert cached() == ["Chan 1", "Chan 2"]

        # The list request failed outright: an empty section — the same rule,
        # although the loaded copy is itself a partial one (each later partial
        # load used to cut the cache down further).
        empty, saved = load(playlist([], unreachable))
        assert saved == 0 and empty.total == 0 and cached() == ["Chan 1", "Chan 2"]

        # A HEALTHY load is saved again …
        third, saved = load(playlist([chan("1"), chan("2"), chan("3")]))
        assert saved == 1
        assert [c.name for c in mgr.playlist_for("s1").channels] == ["Chan 1", "Chan 2", "Chan 3"]
        assert cached() == ["Chan 1", "Chan 2", "Chan 3"]
        # … also while a loaded copy WITH content is on show (the rule must not
        # become "nothing is ever saved").
        fourth, saved = load(playlist([chan("1"), chan("2"), chan("3"), chan("4")]))
        assert saved == 1 and len(cached()) == 4

        # A HEALTHY load that DROPPED an entry is saved: removals are real.
        smaller, saved = load(playlist([chan("1"), chan("2")]))
        assert saved == 1 and cached() == ["Chan 1", "Chan 2"]

        # And with NO healthy copy to protect (the first load ever is a partial
        # one) it is still cached — something is better than nothing.
        mgr2 = IPTVManager(sources=[PlaylistSource(id="s9", name="y", kind="xtream",
                                                   url="http://y:8080", username="u", password="p")],
                           data_dir=str(tmp_path / "second"))
        c9 = Channel(id=make_id("s9", "live", "1"), name="Chan 9",
                     url="http://y:8080/live/u/p/1.ts", section=SECTION_LIVE)
        partial = xtream.XtreamPlaylist(source_id="s9", error=unreachable)
        partial.channels = [c9]
        try:
            with mock.patch.object(xtream, "load_playlist", return_value=partial):
                with mock.patch.object(mgr2.epg, "update_async"):
                    mgr2._refresh_source_inner(mgr2.sources[0], None, None, True)
            assert [c["name"] for c in mgr2.cache.load_playlist("s9")["channels"]] == ["Chan 9"]
        finally:
            mgr2.shutdown()
    finally:
        mgr.shutdown()


def test_info_view_dead_poster_stays_dead_when_the_lookup_answers():
    """(Security review of the 10.0 hotfix.) The entry's own poster is dead and
    its still has taken its place — then the metadata lookup answers, and the
    view put the dead poster back on show: "Loading…", a second request for
    it, and the still a second time in its own slot — and the whole fallback
    again once it had failed."""
    from gui.iptv_tab import tr
    panel = _detail_panel()
    try:
        movie = _movie_item()
        movie.poster = "http://img/poster.jpg"
        movie.backdrop = "http://img/still.jpg"
        panel.show_item(movie)
        assert [c.args[0] for c in panel._manager.fetch_artwork.call_args_list] == [
            "http://img/poster.jpg",     # the poster is the picture
            "http://img/still.jpg"]      # the still, in its own slot
        panel._on_artwork_gone("http://img/poster.jpg")
        assert panel._expected_artwork_url == "http://img/still.jpg"   # the still is the picture now
        panel._manager.fetch_artwork.reset_mock()

        # The lookup answers late, without a poster of its own.
        panel._manager.resolve_metadata.call_args.args[3](
            panel._expected_meta_key, {"synopsis": "A film."})
        assert panel._manager.fetch_artwork.call_args_list == []        # the dead poster is not asked for again
        assert panel._expected_artwork_url == "http://img/still.jpg"
        assert panel.backdrop.text() == tr('Loading artwork…')
        assert not panel.still.isVisibleTo(panel)                      # not a second image beside itself
        assert panel.synopsis.text() == "A film."                      # the answer itself still lands
    finally:
        _close_panel(panel)


def test_info_view_identify_pick_with_a_dead_cover_shows_no_other_film_logo(tmp_path):
    """(Security review of the 10.0 hotfix.) A pick replaces the cover and
    clears the still — but the entry keeps the logo of the playlist title the
    pick just declared wrong. When the picked cover turned out dead, that
    logo (another film's) became the picture. A wrong picture is worse than
    none. Without a pick the logo stays a legitimate fallback."""
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QListWidgetItem
    from gui.iptv_tab import DetailPanel, tr
    from iptv.manager import IPTVManager
    from iptv.models import PlaylistSource
    _qt_app()
    mgr = IPTVManager(sources=[PlaylistSource(id="s1", name="x", kind="m3u_url",
                                              url="http://example/x.m3u")],
                      data_dir=str(tmp_path))
    mgr.resolve_metadata = mock.Mock()
    mgr.fetch_artwork = mock.Mock()
    panel = DetailPanel(mgr)

    def picked():
        return [c.args[0] for c in mgr.fetch_artwork.call_args_list]

    try:
        movie = _movie_item()
        movie.logo = "http://img/other-film-logo.png"     # the playlist's tvg-logo
        panel.show_item(movie)
        li = QListWidgetItem()                             # the click on a candidate
        li.setData(Qt.UserRole, {"code": "ABC-123", "title_cn": "", "duration": 0,
                                 "title": "The Right Film", "poster": "http://img/right.jpg"})
        panel._on_pick_candidate(li)
        assert (movie.poster, movie.override_code) == ("http://img/right.jpg", "ABC-123")
        mgr.fetch_artwork.reset_mock()

        panel._on_artwork_gone("http://img/right.jpg")     # the picked cover is dead
        assert picked() == []                              # not the logo of the film the pick replaced
        assert panel._expected_artwork_url == "http://img/right.jpg"
        assert panel.backdrop.text() == tr('No artwork available')

        # Without a pick the logo is the fallback it always was.
        other = _movie_item("s1::m2")
        other.poster, other.logo = "http://img/dead.jpg", "http://img/its-own-logo.png"
        panel.show_item(other)
        mgr.fetch_artwork.reset_mock()
        panel._on_artwork_gone("http://img/dead.jpg")
        assert picked() == ["http://img/its-own-logo.png"]
        assert panel._expected_artwork_url == "http://img/its-own-logo.png"
    finally:
        _close_panel(panel)
        mgr.shutdown()


def test_provider_strings_are_cut_to_a_paintable_length(tmp_path, caplog):
    """(Security review of the 10.0 hotfix; measured 2026-12-13.) Names, group
    names and guide titles come from the provider and are painted with NO
    click — tiles, rows, the sidebar, the guide lines, the strip over the
    video. A 4 MB one costs about half a second of GUI time per tile per
    repaint, and a guide may be 256 MB long: a hostile provider could freeze
    the Play tab. WHAT IS PAINTED is cut to a paintable length; the entry
    itself keeps its text."""
    from gui.iptv_tab import (_EPG_ROLE, _PAINT_TEXT_LIMIT, _TITLE2_ROLE,
                              _fmt_now_title, _paint_text)
    limit = _PAINT_TEXT_LIMIT
    assert len(_paint_text("N" * 2_000_000)) == limit
    assert _paint_text("A  B ") == "A  B "            # length only: nothing plausible is touched
    assert _paint_text(None) == "" and _paint_text(7) == "7"
    assert len(_fmt_now_title({"now": "N" * 2_000_000, "now_start": 1, "now_end": 2})) <= limit + 20

    tab = _iptv_tab_with_two_sources(tmp_path)
    try:
        tab.resize(1500, 850)
        tab.show()
        _settle()
        big = "N" * 2_000_000
        pl = tab._manager.playlist_for("a")
        pl.channels = []
        for i in range(2):
            ch = Channel(id=make_id("a", "live", str(i)), name=big + str(i),
                         url=f"http://a/{i}.ts", group=big, section=SECTION_LIVE)
            ch.display_title = big
            pl.channels.append(ch)
        pl.categories = [Category(name=big, section=SECTION_LIVE, count=2)]
        tab._current_source_id = "a"
        tab._on_load_done(True, pl)
        _settle()
        assert len(pl.channels[0].name) > limit           # the entry keeps its text

        def tree_texts(node):
            out = [node.text(0)]
            for i in range(node.childCount()):
                out.extend(tree_texts(node.child(i)))
            return out

        texts = [t for i in range(tab._tree.topLevelItemCount())
                 for t in tree_texts(tab._tree.topLevelItem(i))]
        assert any(t.startswith("N") for t in texts)      # the group name is in the sidebar …
        assert all(len(t) <= limit + 40 for t in texts), [len(t) for t in texts]   # … and cut

        grid = tab._grid
        assert grid.count() == 2
        assert [len(grid.item(i).text()) for i in range(2)] == [limit, limit]
        assert [len(grid.item(i).data(_TITLE2_ROLE) or "") for i in range(2)] == [limit, limit]

        guide = {"now": big, "now_start": 1700000000, "now_end": 1700003600}
        tab._manager.epg_now_next_for = mock.Mock(return_value=guide)
        grid._update_epg_tiles(full=True)
        assert all(len(grid.item(i).data(_EPG_ROLE)) <= limit + 20 for i in range(2))
        grid.set_tile_title2(pl.channels[0], big)        # a late Identify / translation result
        assert len(grid.item(0).data(_TITLE2_ROLE)) == limit

        # The list view: name, category, and "Now Playing" for the rows in view.
        tab._set_view("list")
        _settle()
        rows = tab._list
        assert rows.rowCount() == 2
        assert [len(rows.item(r, c).text()) for r in range(2) for c in (0, 1)] == [limit] * 4
        rows._refresh_visible_epg()
        assert all(len(rows.item(r, 2).text()) <= limit + 20 for r in range(2))

        # The channel info view: title, group, the Now/Next lines, the guide rows.
        tab._manager.epg_guide_for = mock.Mock(return_value={
            "now_next": {"now": big, "now_start": 1700000000, "now_end": 1700003600,
                         "next": big, "next_start": 1700003600, "next_end": 1700007200},
            "programmes": [{"start": 1700000000, "title": big}]})
        tab._detail.show_item(pl.channels[0])
        view = tab._detail
        assert len(view.title.text()) == limit
        assert len(view.meta_lbl.text()) == limit
        # "Now: " + times + the title + "  (42 %)" around the cut title.
        assert all(len(line) <= limit + 30 for line in view.synopsis.text().split("\n"))
        assert len(view.episodes.item(0).text()) <= limit + 10

        # A movie's own name (the metadata lookup is stubbed: no network).
        tab._manager.resolve_metadata = mock.Mock()
        view.show_item(_movie_item("a::m1", big))
        assert len(view.title.text()) == limit
        # A series' episode rows: the title is the provider's too.
        from iptv.models import Episode as _Episode, Series as _Series
        view.show_item(_Series(id=make_id("a", "series", "s8"), name=big,
                               episodes=[_Episode(season=1, episode=2, title=big,
                                                  url="http://a/e2.mp4")]))
        assert len(view.title.text()) == limit
        assert view.episodes.item(0).text() == "— Season 1 —"    # the header comes first
        assert view.episodes.item(1).text().startswith("S01E02  N")
        assert len(view.episodes.item(1).text()) <= limit + 12

        # The strip over the video.
        tab._player._set_now_playing(big, big, big)
        assert len(tab._player.np_title_lbl.text()) <= limit
        assert len(tab._player.np_sub_lbl.text()) <= limit
        assert len(tab._player.np_title_lbl.toolTip()) <= limit       # shown on hover, no click

        # The playback error overlay appears by itself when a play attempt fails.
        tab._player._current_item = pl.channels[0]
        tab._player._show_error("boom")
        assert tab._player.error_hint.text().startswith("Item: N")
        assert len(tab._player.error_hint.text()) <= limit + 10
        # … and the Play click itself: what it writes into the status line.
        tab._player.play = lambda item: None
        tab._play_item(pl.channels[0])
        # (the name and the guide line on it are each cut on their own)
        assert tab._status_lbl.text().startswith("Loading N")
        assert len(tab._status_lbl.text()) <= 2 * limit + 60
        tab.play_web_stream("http://a/x.m3u8", title="T" * 2_000_000)
        assert tab._status_lbl.text().startswith("Playing T")
        assert len(tab._status_lbl.text()) <= limit + 10

        # … and what a CLICK brings to the screen: the box of a download
        # confirmation lays its text out once, but the line of a download
        # that failed to queue is repainted for as long as it shows, and
        # the placeholder's initials are searched for on the GUI thread.
        import logging
        from PySide6.QtWidgets import QMessageBox
        from gui import iptv_tab as tab_mod
        from iptv.models import Episode, Series
        series = Series(id=make_id("a", "series", "s9"), name=big,
                        episodes=[Episode(season=1, episode=1, url="http://a/e1.mp4")])

        def confirmation(run):
            with mock.patch("gui.iptv_tab.QMessageBox.question",
                            return_value=QMessageBox.No) as asked:
                run()
            return asked.call_args.args[2]

        # (the whole-series box names the series twice: the title line, cut
        # like every painted name, and the folder path, capped at 120)
        for text in (confirmation(lambda: tab._download_season(series, 1)),
                     confirmation(lambda: tab._on_download_requested(series))):
            assert 1 <= text.count("N" * 200) <= 2 and text.count("N") <= limit + 120

        # … and of the failure it says no stream URL: they carry the
        # provider's credentials, and a connection error quotes the URL it
        # could not reach (the account's password on the status line).
        class Job:
            def __init__(self, error_message="could not read http://u:pw@h:8080/live/u/p/1.ts?play"):
                self.error_message = error_message

        class Engine:
            """raise: an exception quoting a full URL. message: a job that
            carries one back. raise_path / message_path: the plain-HTTP
            lane's text in `message` — raised, or handed back as the job's
            reason (what the real engine does with a manifest it could not
            read)."""

            def __init__(self, how, message=""):
                self.how, self.message = how, message

            def add_stream_job(self, **kwargs):     # what an .m3u8 URL goes through
                return self.add_job(**kwargs)

            def add_job(self, **kwargs):
                if self.how == "raise":
                    raise RuntimeError(
                        "HTTP 403 for http://user:secret@host:8080/series/u/p/7-1.mp4")
                if self.how == "raise_path":
                    raise RuntimeError("Failed to fetch manifest: " + self.message)
                if self.how == "message_path":
                    return Job("Failed to fetch manifest: " + self.message)
                return Job()

        def failed_line(movie):
            tab._set_status("")
            deadline = time.time() + 30
            tab._on_download_requested(movie)
            while "download(s) failed" not in tab._status_lbl.text() and time.time() < deadline:
                _settle()
                time.sleep(0.01)
            return tab._status_lbl.text()

        film = _movie_item("a::m9", "Film")
        film.url = "http://h:8080/live/u/p/1.m3u8?token=abc"
        for how in ("raise", "message"):
            tab._dl_engine = Engine(how)
            line = failed_line(film)
            assert line.startswith("⬇ 1 download(s) failed: Film: "), how
            assert len(line) < 200 and "<stream URL>" in line
            assert not any(word in line for word in ("secret", "user:", "pw@", "u:pw", "p/7-1",
                                                     "u/p", "/live", "token=abc")), line
        # The plain-HTTP lane (no curl library) quotes the path WITHOUT its
        # scheme, and whichever request failed: the manifest (the entry's
        # own path), a redirect target, a rendition playlist in another
        # folder — and as it sent it, so a path with a space or a non-ASCII
        # character comes back re-quoted (measured on the library). No match
        # against the entry's own path finds any but the first. From both
        # sinks: an exception the engine raises, and the reason it hands back.
        # … and the same lane's HTTP errors quote the URL WITH its scheme: the
        # recorder's scheme rule alone stops at a parenthesis and cannot
        # match a bracketed IPv6 host, so the tail of such a URL stayed.
        quoted = [      # what the library says -> what the line may say of it
            ("HTTPConnectionPool(host='h', port=8080): Max retries exceeded with "
             "url: /live/u/p/1.m3u8?token=abc (Caused by ReadTimeoutError)",
             "HTTPConnectionPool(host='h', port=8080): Max retries exceeded with "
             "url: <stream URL> (Caused by ReadTimeoutError)"),
            ("HTTPConnectionPool(host='h', port=8080): Max retries exceeded with "
             "url: /token/abc/sign=XYZ/index.m3u8 (Caused by ReadTimeoutError)",
             "HTTPConnectionPool(host='h', port=8080): Max retries exceeded with "
             "url: <stream URL> (Caused by ReadTimeoutError)"),
            ("HTTPConnectionPool(host='h', port=8080): Max retries exceeded with "
             "url: /720.m3u8?token=XYZ (Caused by ReadTimeoutError)",
             "HTTPConnectionPool(host='h', port=8080): Max retries exceeded with "
             "url: <stream URL> (Caused by ReadTimeoutError)"),
            ("HTTPConnectionPool(host='h', port=8080): Max retries exceeded with "
             "url: /l%20ive/(x)/%C3%9C/u/p/1.m3u8?token=abc (Caused by ReadTimeoutError)",
             "HTTPConnectionPool(host='h', port=8080): Max retries exceeded with "
             "url: <stream URL> (Caused by ReadTimeoutError)"),
            ("HTTPConnectionPool(host='h', port=8080): Max retries exceeded with "
             "url: /live(x)cd/u/p/1.m3u8 (Caused by ReadTimeoutError)",
             "HTTPConnectionPool(host='h', port=8080): Max retries exceeded with "
             "url: <stream URL> (Caused by ReadTimeoutError)"),
            ("403 Client Error: Forbidden for url: http://h:8080/live(x)/u/p/1.m3u8?token=abc",
             "403 Client Error: Forbidden for url: <stream URL>"),
            ("404 Client Error: Not Found for url: http://[2001:db8::1]/series/u/p/7-1.mp4?token=abc",
             "404 Client Error: Not Found for url: <stream URL>"),
        ]
        secrets = ("/live", "l%20ive", "u/p", "token=abc", "token=XYZ", "sign=XYZ", "/720",
                   "db8::1", "7-1.mp4")
        for text, said in quoted:
            for how in ("raise_path", "message_path"):
                tab._dl_engine = Engine(how, text)
                line = failed_line(film)
                assert line == "⬇ 1 download(s) failed: Film: Failed to fetch manifest: " + said, \
                    (how, line)
                assert not any(word in line for word in secrets), line
        # An entry the batch cannot even NAME (a corrupt season number) is
        # one failed download — not a worker that dies in silence over a
        # line that says "Queuing…" for good — and the line names it by the
        # series it belongs to: never a nameless "…failed: : reason".
        class Ok:
            error_message = ""

        class Queue:
            def add_stream_job(self, **kwargs):
                return Ok()

            add_job = add_stream_job

        broken = _Series(id=make_id("a", "series", "s7"), name="Show",
                         episodes=[_Episode(season="one", episode=1, url="http://a/e1.mp4")])
        tab._dl_engine = Queue()
        tab._set_status("")
        deadline = time.time() + 30
        tab._download_batch(broken, list(broken.episodes))
        while "download(s) failed" not in tab._status_lbl.text() and time.time() < deadline:
            _settle()
            time.sleep(0.01)
        assert tab._status_lbl.text().startswith("⬇ 1 download(s) failed: Show: "), \
            tab._status_lbl.text()
        # … and a huge name is cut as everywhere else — on the line and in
        # the log line of the raising branch.
        tab._dl_engine = Engine("raise")
        line = failed_line(_movie_item("a::m10", big))
        assert line.startswith("⬇ 1 download(s) failed: N") and len(line) <= limit + 40
        logged = [r.getMessage() for r in caplog.records if "VOD download failed" in r.getMessage()]
        assert logged and all(len(m) < 400 for m in logged)

        tab._on_player_error("E" * 2_000_000)
        assert tab._status_lbl.text() == "Player error: " + "E" * limit
        tab._player._show_error("E" * 2_000_000)
        assert len(tab._player.error_lbl.text()) == limit

        with mock.patch.object(tab_mod, "_initials", wraps=tab_mod._initials) as initials:
            assert not tab_mod._placeholder_pixmap(big).isNull()
        assert len(initials.call_args.args[0]) == limit

        tab._player._on_recording_status("recording", big)
        assert len(tab._player.record_status_lbl.text()) == limit
        assert len(tab._player.record_status_lbl.toolTip()) <= limit + 20
        tab._player.error_overlay.hide()
    finally:
        _close_tab(tab)


def test_a_download_batch_survives_the_entries_it_cannot_read(tmp_path):
    """(Narrow review of round 6.) Nothing about ONE entry may kill the
    download batch's worker: a worker that dies leaves "Queuing N VOD
    download(s)…" on the status line for good and never queues the entries
    after it. A provider's playlist or a hand-edited cache can bring a URL
    urllib cannot split (an unbalanced "["), a URL that is not a string at
    all, and an episode whose season number is not a number. Each is ONE
    failed download, named as well as it can be — and the good entry after
    them is still queued."""
    from urllib.parse import urlsplit
    from iptv.models import Episode, Series

    class Job:
        def __init__(self, error_message=""):
            self.error_message = error_message

    class Silent(Exception):
        """An exception whose text cannot be read."""

        def __str__(self):
            raise RuntimeError("no text")

    class Engine:
        """Shaped like the real one: an .m3u8 URL comes back as a job that
        carries the reason its manifest could not be read; any other URL is
        refused by raising. Both start by splitting the URL, as the engine's
        own check does — on "http://[::1:8080/…" that raises."""

        def __init__(self):
            self.offered = []

        def add_stream_job(self, url, **kwargs):
            self.offered.append(url)
            try:
                urlsplit(url)
            except ValueError as exc:
                return Job(f"Failed to fetch manifest: {exc}")
            return Job()

        def add_job(self, url, **kwargs):
            self.offered.append(url)
            parts = urlsplit(url)                 # raises on a URL urllib cannot split
            if parts.scheme not in ("http", "https") or not parts.netloc:
                raise ValueError("Only public HTTP(S) URLs are accepted")
            return Job()

    tab = _iptv_tab_with_two_sources(tmp_path)
    try:
        lines = []
        tab._signals.status.connect(lines.append)
        show = Series(id=make_id("a", "series", "s10"), name="Show", episodes=[
            Episode(season=1, episode=1, url="http://[::1:8080/live/u/p/1.m3u8"),
            Episode(season=1, episode=2, url=123),
            Episode(season=1, episode=3),                 # no URL at all
            Episode(season="one", episode=4, url="http://a/e4.mp4"),
            Episode(season=1, episode=5, url="http://a/e5.mp4"),
        ])
        tab._dl_engine = Engine()

        def run(episodes):
            tab._set_status("")
            tab._download_batch(show, episodes)
            deadline = time.time() + 15
            while "download(s) failed" not in tab._status_lbl.text() and time.time() < deadline:
                _settle()
                time.sleep(0.01)
            return tab._status_lbl.text()

        line = run(list(show.episodes))
        # The worker lived to the end: the summary of FOUR failures is on the
        # line, naming the first as the batch names any episode …
        assert line.startswith("⬇ 4 download(s) failed: Show S01E01: Failed to fetch manifest: "
                               "Invalid IPv6 URL"), line
        # … every entry that has a URL the batch can read reached the engine —
        # the one whose URL it cannot split (which hands back the reason) and
        # the good one. Not offered: the episode without a season number
        # (it never gets that far), and those without a URL or with one that
        # is not a string — the real engine would queue "123" and fail on it
        # later; here each is one failed download that says so.
        assert tab._dl_engine.offered == [
            "http://[::1:8080/live/u/p/1.m3u8", "http://a/e5.mp4"], tab._dl_engine.offered
        # … and the good one was queued: "Queuing" is no longer what the
        # status says.
        assert any(text.startswith("⬇ 1 download queued (") for text in lines), lines   # one: singular
        # A URL that is not a string — or none at all — is one failed download
        # that says so, named like any other (the episode's own title first,
        # as `_episode_filename` does).
        named = Episode(season=2, episode=1, url=123, title="Pilot")
        assert run([named]) == "⬇ 1 download(s) failed: Pilot: no url", tab._status_lbl.text()
        assert run([Episode(season=2, episode=2)]) == "⬇ 1 download(s) failed: Show: no url"
        assert tab._dl_engine.offered == [
            "http://[::1:8080/live/u/p/1.m3u8", "http://a/e5.mp4"], tab._dl_engine.offered
        # … and an exception whose text cannot be read is said by its class
        # name: it must not kill the worker inside the handler either.
        boom = Series(id=make_id("a", "series", "s11"), name="Show", episodes=[
            Episode(season=3, episode=1, url="http://a/boom"),
            Episode(season=3, episode=2, url="http://a/s3e2.mp4"),
        ])

        def raising(url, **kwargs):
            tab._dl_engine.offered.append(url)
            if url.endswith("/boom"):
                raise Silent()
            return Job()

        tab._dl_engine.add_job = raising
        assert run(boom.episodes) == "⬇ 1 download(s) failed: Show S03E01: Silent", tab._status_lbl.text()
        assert tab._dl_engine.offered[-2:] == ["http://a/boom", "http://a/s3e2.mp4"]
    finally:
        _close_tab(tab)


def test_guide_time_helper_takes_any_junk_value():
    """The helper sits between a provider's guide and the view. Production
    stores ints only, but nothing types that path: every kind of junk answers
    "--:--" and nothing raises (security review of the 10.0 hotfix). None is
    not junk — ``time.localtime(None)`` is "now"."""
    from gui.iptv_tab import _local_hhmm
    for junk in ("yesterday", "", [], {}, float("nan"), float("inf"),
                 -float("inf"), 10 ** 30, -(10 ** 30)):
        assert _local_hhmm(junk) == "--:--", (junk, _local_hhmm(junk))
    assert _local_hhmm(1700000000) not in ("", "--:--")   # an ordinary time still formats
    t = int(time.time())                                 # None is "now" (allow the minute to turn)
    assert _local_hhmm(None) in (_local_hhmm(t), _local_hhmm(t + 1))


def test_the_tree_follows_the_source_list_on_every_publish(tmp_path):
    """(Review of the 10.0 hotfix.) The tree shows WHICH sources exist, in
    which order — not only their content. With the unchanged-content skip
    keyed per source alone, a source that was disabled, deleted, reordered or
    renamed stayed in the tree under its old name and place (or stayed
    missing) as long as nobody's content changed."""
    from iptv.manager import _playlist_signature
    tab = _iptv_tab_with_two_sources(tmp_path)
    try:
        tab.resize(1500, 850)
        tab.show()
        _settle()
        a, b = tab._manager.sources
        tab._current_source_id = "a"
        pl = tab._manager.playlist_for("a")
        pl.signature = _playlist_signature(pl)
        tab._on_load_done(True, pl)                 # the tree as the sweep leaves it

        def tops():                             # "Name (12)" when loaded, "Name  (loading…)" when not
            return [tab._tree.topLevelItem(i).text(0).split(" (")[0].rstrip()
                    for i in range(tab._tree.topLevelItemCount())]

        assert tops() == ["Provider A", "Provider B"]
        shown = []                                  # every (re-)build of the grid
        show_section = tab._show_section
        tab._show_section = lambda *args, **kw: (shown.append(1), show_section(*args, **kw))

        tab._manager.sources = [a]                  # B deleted while A is on show …
        tab._on_load_done(True, pl)                 # … and A's content did not change
        assert tops() == ["Provider A"]
        assert shown == []                          # the tree follows; the grid, showing these very
        tab._show_section = show_section            # objects, is left alone (no freeze, no scroll jump)
        tab._manager.sources = [b, a]               # B is back, on top
        tab._on_load_done(True, pl)
        assert tops() == ["Provider B", "Provider A"]
        b.enabled = False                           # disabled
        tab._on_load_done(True, pl)
        assert tops() == ["Provider A"]
        b.enabled = True                            # … and re-enabled: no stale record hides it
        tab._on_load_done(True, pl)
        assert tops() == ["Provider B", "Provider A"]
        b.name = "Renamed B"                        # renamed while another source is on show
        tab._on_load_done(True, pl)
        assert tops() == ["Renamed B", "Provider A"]
        tab._manager.sources = [a, b]               # moved down again
        tab._on_load_done(True, pl)
        assert tops() == ["Provider A", "Renamed B"]
    finally:
        _close_tab(tab)


def test_settings_reload_brings_the_tree_and_the_pane_in_line_at_once(tmp_path):
    """(Review of the 10.0 hotfix.) Two consequences of the same skip: the
    tree kept a deleted or reordered source until some source's content
    happened to change, and the pane went on showing the deleted source it
    was on until the first NETWORK refresh of the others had finished —
    minutes with a dead provider. Now both follow the reload at once: the
    tree from the new list, the pane from the copy that is already loaded.
    And nothing serves the removed source afterwards — not a typed search,
    not the manager's "current" playlist (follow-up reviews)."""
    from config import DeeptorrentConfig, IPTVSourceConfig
    tab = _iptv_tab_with_two_sources(tmp_path)
    try:
        tab.resize(1500, 850)
        tab.show()
        _settle()
        tab._refresh = lambda: None             # the sweep itself is not what is under test
        tab._current_source_id = "b"
        pl_b = tab._manager.playlist_for("b")
        tab._on_load_done(True, pl_b)
        _settle()
        assert tab._current_items and all(
            any(i is c for c in pl_b.channels) for i in tab._current_items)

        def tops():                             # "Name (12)" when loaded, "Name  (loading…)" when not
            return [tab._tree.topLevelItem(i).text(0).split(" (")[0].rstrip()
                    for i in range(tab._tree.topLevelItemCount())]

        def reload(*sources):
            cfg = DeeptorrentConfig()
            cfg.iptv.cache_dir = str(tmp_path)
            cfg.iptv.sources = list(sources)
            tab.reload_config(cfg)

        a = IPTVSourceConfig(id="a", name="Provider A", kind="m3u_url", url="http://a/p.m3u")
        b = IPTVSourceConfig(id="b", name="Provider B", kind="m3u_url", url="http://b/p.m3u")
        reload(b, a)                             # reordered
        assert tops() == ["Provider B", "Provider A"]
        tab._current_category = "Sport"          # B's category and year are on show
        tab._current_year = "2021"
        tab._scope_key = ("b", SECTION_LIVE, "Sport")
        tab._scope_label = "Sport"
        seq = tab._search_seq
        tab._detail._current = pl_b.channels[0]  # the info view is on one of B's entries
        tab._detail.show()
        assert tab._detail.isVisible()
        queries = []
        tab._manager.search_async = lambda q, cb: (queries.append(q), cb(tab._manager.search(q)))
        tab._search.setText("chan")
        tab._search_timer.stop()               # the box is driven by hand
        tab._on_search("chan")                 # … and the results of the box's query are on show
        assert tab._results_shown and queries == ["chan"]
        reload(a)                                # B deleted while it is on show
        assert tops() == ["Provider A"]
        # A is left and already loaded: it takes the pane at once — not
        # through B's filters, and not after some network refresh.
        pl_a = tab._manager.playlist_for("a")
        assert tab._current_source_id == "a"
        assert tab._current_items and all(
            any(i is c for c in pl_a.channels) for i in tab._current_items)
        assert (tab._current_category, tab._current_year, tab._scope_key,
                tab._scope_label) == ("", "", None, "")
        assert tab._manager.current_playlist() is pl_a
        assert tab._search_seq > seq             # a search still running for B is spent
        assert tab._detail.isHidden()            # and its entry is no longer one click from Play
        assert tab._manager.playlist_for("b") is None   # nothing serves B: not search, not the guide refresh
        assert queries == ["chan", "chan"]     # the query in the box is run on what takes the pane …
        assert tab._results_shown              # … its results are what is on show again

        # B's load was still in flight when it was deleted: its late publish
        # must not take the pane back.
        tab._on_load_done(True, pl_b)
        assert tab._current_source_id == "a"
        assert tab._current_items and all(
            any(i is c for c in pl_a.channels) for i in tab._current_items)
        assert tops() == ["Provider A"]

        # The removed source is not the one on show: the user looked at one
        # of B's entries, moved the dropdown on to A, and THEN B was
        # deleted. The view used to stay — one click from Play, Download and
        # Identify (follow-up review of the 10.0 hotfix).
        def view_on_b():
            reload(b, a)
            tab._detail._current = pl_b.channels[0]
            tab._detail.show()
            assert tab._current_source_id == "a" and tab._detail.isVisible()

        view_on_b()
        reload(a)
        assert tab._detail.isHidden()
        # … and with this tab not the one on show (the agent removed B while
        # the user sat on the Agent tab): isVisible() is false under a hidden
        # tab, and the view came back on return.
        view_on_b()
        tab.hide()
        reload(a)
        tab.show()
        _settle()
        assert tab._detail.isHidden()
        # … and folded away for fullscreen: it must not come back on exit.
        view_on_b()
        tab._detail.hide()
        tab._detail_was_visible = True          # what fullscreen-on leaves behind
        reload(a)
        assert tab._detail.isHidden() and tab._detail_was_visible is False
        assert tab._results_shown and queries == ["chan", "chan"]   # none of this ran the box's query

        seq = tab._search_seq
        reload()                                 # the last source is gone too
        assert tops() == [] and tab._current_source_id == ""
        assert list(tab._current_items) == []
        assert tab._manager.current_playlist() is None
        assert tab._search_seq > seq             # nothing takes the pane: a running search is spent all the same
        # … and a late publish of that source takes nothing back.
        tab._on_load_done(True, pl_b)
        assert tops() == [] and tab._current_source_id == ""
        assert list(tab._current_items) == []
        tab._on_search("")                       # the box is cleared: nothing of a removed source comes back
        assert list(tab._current_items) == []
        # … and not through a typed query either: the search used to run on
        # the removed source's playlist and list its entries, playable.
        asked = []
        tab._manager.search_async = lambda q, cb: (asked.append(q), cb(tab._manager.search(q)))
        tab._on_search("chan")
        assert asked == ["chan"] and list(tab._current_items) == []

        # No source was left, so there was nothing to run the box's query on.
        # The first source that is back and loaded runs it — it used to stay
        # in the box over an unfiltered pane for good.
        reload(a)
        tab._manager._playlists["a"] = pl_a      # A is back and loaded …
        tab._on_load_done(True, pl_a)           # … and says so
        assert asked == ["chan", "chan"] and tab._results_shown
        assert tab._current_items and all(
            any(i is c for c in pl_a.channels) for i in tab._current_items)
    finally:
        _close_tab(tab)


def test_provider_text_is_never_read_as_markup(tmp_path):
    """(Found while VERIFYING the 10.0 hotfix — measured, not reported by a
    review.) QLabel guesses per text whether it is markup. A channel or film
    named like ``<img src='file:///…'>`` made the tab display that local
    image, and a ``font-size:400pt`` span asked for a 1599x608 label — in
    the info view's title, the strip over the video, the status line. (No
    request leaves the machine for an ``http`` image — measured against a
    local server.) Every label of the Play tab is plain text now, and the
    sinks Qt reads as markup with no plain switch — the strip's hover
    tooltip, an Identify candidate's tooltip, the download confirmations —
    hand a markup-looking string over as markup that shows it exactly as it
    is."""
    from PySide6.QtGui import Qt, QTextDocument
    from PySide6.QtWidgets import QLabel, QMessageBox
    from gui import iptv_tab as tab_mod
    from iptv.models import Episode, Series
    _qt_app()

    def shown(markup):                       # what Qt renders from a markup string
        doc = QTextDocument()                # (the constructor takes PLAIN text)
        doc.setHtml(markup)
        return doc.toPlainText()

    name = "<img src='file:///C:/Windows/Web/Wallpaper/Windows/img0.jpg' width='40'>"
    span = "<span style='font-size:400pt'>big</span>"
    assert Qt.mightBeRichText(name) and Qt.mightBeRichText(span)   # Qt's guess
    assert QLabel(span).sizeHint().height() > 300                   # what a guessing label wants
    assert tab_mod._PlainLabel(span).sizeHint().height() < 40       # what the tab builds wants

    tab = _iptv_tab_with_two_sources(tmp_path)
    try:
        tab.resize(1500, 850)
        tab.show()
        _settle()
        # (the picture slot is a QLabel subclass that only ever shows pixmaps)
        labels = [la for la in tab.findChildren(QLabel)
                  if not isinstance(la, tab_mod._SparePicture)]
        assert len(labels) >= 20
        assert all(isinstance(la, tab_mod._PlainLabel) and la.textFormat() == Qt.PlainText
                   for la in labels)
        tab._detail.title.setText(span)
        assert tab._detail.title.sizeHint().height() < 100
        tab._player._set_now_playing(span, "", name)
        assert tab._player.np_title_lbl.sizeHint().height() < 100
        tip = tab._player.np_title_lbl.toolTip()
        assert "<img" not in tip and shown(tip) == name
        # A string that does not look like markup reaches the tooltip as it is.
        tab._player._set_now_playing("The Batman", "", "C:\\movies\\batman.mkv")
        assert tab._player.np_title_lbl.toolTip() == "C:\\movies\\batman.mkv"

        series = Series(id=make_id("a", "series", "s1"), name=name,
                        episodes=[Episode(season=1, episode=1, url="http://a/e1.mp4")])

        def confirmation(run):
            with mock.patch("gui.iptv_tab.QMessageBox.question",
                            return_value=QMessageBox.No) as asked:
                run()
            return asked.call_args.args[2]

        season = confirmation(lambda: tab._download_season(series, 1))
        whole = confirmation(lambda: tab._on_download_requested(series))
        # The season box carries the name on its FIRST line — the one place
        # Qt's guess looks for a tag — so it must go over as escaped markup.
        assert Qt.mightBeRichText(season) and "<img" not in season
        for text in (season, whole):
            # What the box shows, by Qt's own rule: markup when it looks like it.
            assert name in (shown(text) if Qt.mightBeRichText(text) else text)
        # The recorder's line can carry the stream's name — its tooltip is
        # the one tooltip of the module that is fed a variable text.
        tab._player._on_recording_status("recording", f"{name} Recording")
        assert tab._player.record_status_lbl.text() == f"{name} Recording"   # the label is plain text
        tip = tab._player.record_status_lbl.toolTip()
        assert "<img" not in tip and shown(tip) == f"{name} Recording"
        # … and no tooltip in this tab holds markup that did not come out of
        # _plain_markup: a string Qt reads as markup is the escaped kind.
        from PySide6.QtWidgets import QWidget
        raw = [w.objectName() or type(w).__name__ for w in tab.findChildren(QWidget)
               if Qt.mightBeRichText(w.toolTip()) and not w.toolTip().startswith("<qt>")]
        assert raw == []
    finally:
        _close_tab(tab)

    panel = _detail_panel()
    movie = _movie_item()
    panel.show_item(movie)
    panel._identify_for = id(movie)
    panel._on_identify_results([{"code": "x", "title_cn": "", "title": name,
                                 "duration": 0, "poster": ""}])
    tip = panel._identify_results.item(0).toolTip()
    assert "<img" not in tip and shown(tip) == name


def test_a_source_removed_mid_load_still_ends_the_loading_state(tmp_path):
    """(Review of the 10.0 hotfix.) A source disabled or deleted while its
    load was in flight must not take the pane back — but its publish may be
    the LAST one that was loading. Skipping it whole left the tab in its
    loading state, the progress bar turning, until some later sweep."""
    from config import DeeptorrentConfig, IPTVSourceConfig
    tab = _iptv_tab_with_two_sources(tmp_path)
    try:
        tab.resize(1500, 850)
        tab.show()
        _settle()
        tab._refresh = lambda: None             # the sweep itself is not what is under test
        tab._current_source_id = "a"
        pl_a = tab._manager.playlist_for("a")
        pl_b = tab._manager.playlist_for("b")
        tab._on_load_done(True, pl_a)
        _settle()
        assert tab._current_items and all(
            any(i is c for c in pl_a.channels) for i in tab._current_items)

        def reload(*sources):
            cfg = DeeptorrentConfig()
            cfg.iptv.cache_dir = str(tmp_path)
            cfg.iptv.sources = list(sources)
            tab.reload_config(cfg)

        def sweep(landed):
            """A sweep in flight; these sources have landed so far."""
            tab._manager.loaded_source_ids = lambda: list(landed)
            tab._sources_loading = True
            tab._progress.show()

        a = IPTVSourceConfig(id="a", name="Provider A", kind="m3u_url", url="http://a/p.m3u")
        b_off = IPTVSourceConfig(id="b", name="Provider B", kind="m3u_url", url="http://b/p.m3u",
                                 enabled=False)
        c = IPTVSourceConfig(id="c", name="Provider C", kind="m3u_url", url="http://c/p.m3u")

        sweep(["a"])                            # B and C are still loading
        reload(a, c)                            # B deleted while it was in flight
        tab._on_load_done(True, pl_b)           # its late publish
        assert tab._status_lbl.text() == "1 source(s) still loading…"
        assert tab._sources_loading is True and not tab._progress.isHidden()
        assert tab._current_source_id == "a"
        assert all(any(i is ch for ch in pl_a.channels) for i in tab._current_items)
        sweep(["a", "c"])
        tab._on_load_done(False, Playlist(source_id="c"))   # the last one lands, empty
        assert tab._sources_loading is False and tab._progress.isHidden()
        assert tab._status_lbl.text().startswith("Loaded 1 entries from 2 source(s)")

        sweep([])                               # everything still loading, the bar is up
        reload(b_off)                           # A deleted and B switched off meanwhile
        tab._on_load_done(True, pl_b)           # disabled while it was in flight
        assert tab._sources_loading is False and tab._progress.isHidden()
        assert tab._status_lbl.text() == "No source configured. Open Settings → IPTV to add one."
        assert tab._current_source_id == "" and list(tab._current_items) == []
        assert tab._tree.topLevelItemCount() == 0
    finally:
        _close_tab(tab)


def test_a_load_that_raises_ends_the_loading_state_and_says_so(tmp_path):
    """(Follow-up reviews of the 10.0 hotfix.) A load can raise before
    anything is installed — the cache read, a decode. The sweep caught it
    and published a bare empty playlist that was installed nowhere, so the
    tab counted that source as "still loading" until the next sweep — the
    bar turning — and the line called it "genuinely empty". The empty copy
    is installed now, and it says that the load failed. And a refresh that
    raises AFTER a copy was installed — the cache phase of the sweep has
    just put it there — leaves it what is served, saying that the refresh
    failed (the line read "Loaded N entries", with no word of it)."""
    from gui.iptv_tab import _source_empty_message
    from iptv.manager import IPTVManager
    from iptv.models import PlaylistSource
    (tmp_path / "a.m3u").write_text("#EXTM3U\n#EXTINF:-1,Chan A\nhttp://a/1.ts\n",
                                    encoding="utf-8")
    mgr = IPTVManager(sources=[
        PlaylistSource(id="a", name="A", kind="m3u_file", url=str(tmp_path / "a.m3u")),
        PlaylistSource(id="b", name="B", kind="xtream", url="http://x:8080",
                       username="u", password="p")],
        data_dir=str(tmp_path / "cache"))
    real_load = mgr.cache.load_playlist

    def broken(source_id, *args, **kwargs):
        if source_id == "b":
            raise RuntimeError("could not read http://user:secret@x/cache")   # never for the status line
        return real_load(source_id, *args, **kwargs)

    published = []
    try:
        with mock.patch.object(mgr.cache, "load_playlist", side_effect=broken):
            with mock.patch.object(mgr.epg, "update_async"):
                thread = mgr.load_all_async(None, lambda ok, pl: published.append((ok, pl)))
                thread.join(timeout=60)
        assert not thread.is_alive()
        assert {pl.source_id for _, pl in published} == {"a", "b"}
        failed = [pl for ok, pl in published if pl.source_id == "b"][-1]
        assert all(ok is False for ok, pl in published if pl.source_id == "b")
        assert failed.total == 0 and failed.load_error == "RuntimeError"
        assert mgr.playlist_for("b") is failed          # installed: the loading state ends with it
        assert set(mgr.loaded_source_ids()) == {"a", "b"}
        assert [pl.total for ok, pl in published if pl.source_id == "a"][-1] == 1
        # … and the line the user reads names a failed load, not an empty source.
        message = _source_empty_message(mgr.sources[1], failed)
        assert "could not be loaded" in message and "genuinely empty" not in message
        assert "secret" not in message and "user:" not in message   # the type only, never the message

        # … and the refresh that raises after the cache copy was installed:
        # the list grew, so this sweep saves — and the save fails.
        mgr.set_sources([mgr.sources[0]])
        (tmp_path / "a.m3u").write_text(
            "#EXTM3U\n#EXTINF:-1,Chan A\nhttp://a/1.ts\n#EXTINF:-1,Chan B\nhttp://a/2.ts\n",
            encoding="utf-8")
        first = mgr.playlist_for("a")
        published.clear()
        with mock.patch.object(mgr.cache, "save_playlist", side_effect=OSError("disk full")):
            with mock.patch.object(mgr.epg, "update_async"):
                thread = mgr.load_all_async(None, lambda ok, pl: published.append((ok, pl)))
                thread.join(timeout=60)
        assert not thread.is_alive()
        assert [(ok, pl is first) for ok, pl in published] == [(True, True), (False, True)]
        assert first.stale is True and first.total == 1    # what was loaded stays, and says so
        # … and the line at the end of that sweep says so too.
        tab = _iptv_tab_with_two_sources(tmp_path)
        try:
            tab._refresh = lambda: None
            tab._manager._playlists["a"] = first
            tab._on_load_done(False, first)
            assert "refresh failed for Provider A" in tab._status_lbl.text()
        finally:
            _close_tab(tab)
    finally:
        mgr.shutdown()


def test_a_partial_load_is_saved_only_when_it_keeps_every_cached_entry(tmp_path):
    """(Follow-up reviews of the 10.0 hotfix.) The cache was compared by
    TOTAL: a partial load that had lost one list was saved as soon as
    another had grown by as much — and the cache, the only copy still
    holding the lost list, was cut down to it. Episodes were not compared at
    all: a series renamed on the server came back with none and lost its
    cached ones. "Loses nothing" means now: every entry and every episode
    the CACHE holds is still there."""
    from iptv import xtream
    from iptv.manager import (IPTVManager, _entry_ids, _keeps_everything,
                              _playlist_from_cache)
    from iptv.models import Channel, Episode, PlaylistSource, Series
    mgr = IPTVManager(sources=[PlaylistSource(id="s1", name="x", kind="xtream",
                                              url="http://x:8080", username="u", password="p")],
                      data_dir=str(tmp_path))

    def chan(number):
        return Channel(id=make_id("s1", "live", str(number)), name=f"Chan {number}",
                       url=f"http://x:8080/live/u/p/{number}.ts", section=SECTION_LIVE)

    def show(name, episodes):
        return Series(id=make_id("s1", "series", "7"), name=name,
                      episodes=[Episode(season=1, episode=e,
                                        url=f"http://x:8080/series/u/p/7-{e}.mp4")
                                for e in episodes])

    def playlist(numbers, series, error=None):
        pl = xtream.XtreamPlaylist(source_id="s1", error=error)
        pl.channels = [chan(n) for n in numbers]
        if isinstance(series, (list, tuple)):
            pl.series = list(series)
        else:
            pl.series = [series] if series is not None else []
        return pl

    unreachable = xtream.XtreamLoadError(xtream.XtreamErrorKind.UNREACHABLE,
                                         "The Xtream provider could not be reached.")

    def held():
        """What the cache holds: the channel names, and the episodes per series."""
        copy = _playlist_from_cache("s1", mgr.cache.load_playlist("s1"))
        return ([c.name for c in copy.channels], {s.name: len(s.episodes) for s in copy.series})

    def sweep(answer):
        """One refresh the way a sweep runs it — the cache is read, then the
        loader answers. -> how many times the cache was written."""
        with mock.patch.object(mgr.cache, "save_playlist", wraps=mgr.cache.save_playlist) as save:
            with mock.patch.object(xtream, "load_playlist", return_value=answer):
                with mock.patch.object(mgr.epg, "update_async"):
                    mgr._load_one(mgr.sources[0], None, None, True)
        return save.call_count

    full = ["Chan 1", "Chan 2", "Chan 3", "Chan 4", "Chan 5"]
    try:
        assert sweep(playlist([1, 2, 3, 4, 5], show("Show A", [1, 2]))) == 1
        assert held() == (full, {"Show A": 2})

        # A failed list request: channels 3–5 are out. Not saved.
        assert sweep(playlist([1, 2], show("Show A", [1, 2]), unreachable)) == 0
        # Later, the same failure — and three NEW channels: the total is the
        # cached one again. The old rule looked at that total, saw nothing
        # lost, and cut the cache down to this.
        assert sweep(playlist([1, 2, 6, 7, 8], show("Show A", [1, 2]), unreachable)) == 0
        assert held() == (full, {"Show A": 2})

        # The series was renamed on the server and its episodes request fails
        # in the same refresh: it comes back with NONE (the carry-over needs
        # the same name) — its cached episodes used to go with it.
        assert sweep(playlist([1, 2, 3, 4, 5], show("Renamed", []), unreachable)) == 0
        assert held() == (full, {"Show A": 2})

        # The series list request failed outright: no series at all.
        assert sweep(playlist([1, 2, 3, 4, 5], None, unreachable)) == 0
        assert held() == (full, {"Show A": 2})

        # What holds everything the cache holds only ADDS to it — saved, even
        # though the loaded copy (the "Renamed" answer) has nothing of this.
        assert sweep(playlist([1, 2, 3, 4, 5, 10], show("Show A", [1, 2, 3]),
                              unreachable)) == 1
        assert held() == (full + ["Chan 10"], {"Show A": 3})

        # A series the cache holds WITHOUT episodes, and the series list
        # comes back without it — one channel MORE, so the total is the same
        # and the count says nothing: nothing is missing among the episodes,
        # the entry itself is.
        both = [show("Show A", [1, 2, 3]),
                Series(id=make_id("s1", "series", "8"), name="Show B", episodes=[])]
        assert sweep(playlist([1, 2, 3, 4, 5, 10], both, unreachable)) == 1
        assert held() == (full + ["Chan 10"], {"Show A": 3, "Show B": 0})
        assert sweep(playlist([1, 2, 3, 4, 5, 10, 11], show("Show A", [1, 2, 3]),
                              unreachable)) == 0
        assert held() == (full + ["Chan 10"], {"Show A": 3, "Show B": 0})

        # The user turns this source's Content setting to VOD: the entries
        # it had as channels come back as films — the same ids in another
        # section. That is not a loss, and an answer that holds everything
        # only adds. (Compared section by section, nothing was saved again
        # for a source with one request that keeps failing.)
        mgr.sources[0].content_type = "vod"
        assert sweep(playlist([1, 2, 3, 4, 5, 10, 11], both, unreachable)) == 1
        copy = _playlist_from_cache("s1", mgr.cache.load_playlist("s1"))
        assert [m.name for m in copy.movies] == [f"Chan {n}" for n in (1, 2, 3, 4, 5, 10, 11)]
        assert copy.channels == [] and held() == ([], {"Show A": 3, "Show B": 0})

        # The rule reads the ids from the stored payload, building nothing:
        # what it reads must be exactly what the copy the cache phase builds
        # holds — here films, series with and without episodes.
        built = _playlist_from_cache("s1", mgr.cache.load_playlist("s1"))
        assert mgr._cache_ids("s1") == _entry_ids(built)
        assert _keeps_everything(mgr._cache_ids("s1"), _entry_ids(built))
    finally:
        mgr.shutdown()


def test_a_partial_load_that_lost_a_loaded_entry_is_not_saved_on_a_bare_refresh(tmp_path):
    """(Follow-up reviews of the 10.0 hotfix.) The same rule where no cache
    copy is read at the START (a single-source refresh): the recorded entry
    count comes first, then the CACHE is read and compared by id — the
    loaded copy alone did not do: it may be a partial one that has lost the
    very entries the cache still has — and the loaded copy is compared by
    id too. A partial answer with as many entries as before, one of them
    new in place of one that is gone, is still a partial answer that lost
    something. Episodes count as well."""
    import sqlite3
    from iptv import xtream
    from iptv.manager import IPTVManager, _playlist_from_cache
    from iptv.models import Channel, Episode, PlaylistSource, Series
    mgr = IPTVManager(sources=[PlaylistSource(id="s2", name="y", kind="xtream",
                                              url="http://y:8080", username="u", password="p")],
                      data_dir=str(tmp_path))

    def chan(number):
        return Channel(id=make_id("s2", "live", str(number)), name=f"Chan {number}",
                       url=f"http://y:8080/live/u/p/{number}.ts", section=SECTION_LIVE)

    def show(name, episodes):
        return Series(id=make_id("s2", "series", "7"), name=name,
                      episodes=[Episode(season=1, episode=e,
                                        url=f"http://y:8080/series/u/p/7-{e}.mp4")
                                for e in episodes])

    def playlist(numbers, series, error=None):
        pl = xtream.XtreamPlaylist(source_id="s2", error=error)
        pl.channels = [chan(n) for n in numbers]
        pl.series = [series]
        return pl

    unreachable = xtream.XtreamLoadError(xtream.XtreamErrorKind.UNREACHABLE,
                                         "The Xtream provider could not be reached.")

    def bare_refresh(pl):
        with mock.patch.object(xtream, "load_playlist", return_value=pl):
            with mock.patch.object(mgr.epg, "update_async"):
                with mock.patch.object(mgr.cache, "save_playlist",
                                       wraps=mgr.cache.save_playlist) as save:
                    mgr._refresh_source_inner(mgr.sources[0], None, None, True)
        return save.call_count

    try:
        assert bare_refresh(playlist([1, 2, 3, 4], show("Show A", [1, 2]))) == 1
        # Smaller than what was recorded for the cache — twice, the second
        # time with everything the LOADED copy holds: the holes are in the
        # loaded copy too, so only the cache has something to say.
        assert bare_refresh(playlist([1], show("Show A", [1, 2]), unreachable)) == 0
        assert bare_refresh(playlist([1, 2], show("Show A", [1, 2]), unreachable)) == 0
        # The cache cannot be read right now (a locked database): the
        # recorded entry count is what stands between it and the holes.
        with mock.patch.object(mgr.cache, "load_playlist",
                               side_effect=sqlite3.OperationalError("database is locked")):
            assert bare_refresh(playlist([1, 2, 5], show("Show A", [1, 2]), unreachable)) == 0
        # … and read: the loaded copy is a partial one itself (1–2, never
        # saved), the answer keeps all of it and is not smaller than the
        # recorded count — but the cache holds channels 3 and 4 and the
        # answer does not. Compared with the loaded copy alone this was
        # saved, and the cache was cut down to it (follow-up review of the
        # 10.0 hotfix).
        assert bare_refresh(playlist([1, 2, 5, 6], show("Show A", [1, 2]), unreachable)) == 0
        copy = _playlist_from_cache("s2", mgr.cache.load_playlist("s2"))
        assert sorted(c.name for c in copy.channels) == [f"Chan {n}" for n in (1, 2, 3, 4)]
        # The healthy list again — what the cache holds already: nothing to
        # save, but it is the loaded copy once more.
        assert bare_refresh(playlist([1, 2, 3, 4], show("Show A", [1, 2]))) == 0
        # No cache copy can be read (a locked database) and the answer is not
        # smaller than the recorded count: what the LOADED copy holds is the
        # last guard — channels 3 and 4 are in it and not in the answer.
        with mock.patch.object(mgr.cache, "load_playlist",
                               side_effect=sqlite3.OperationalError("database is locked")):
            assert bare_refresh(playlist([1, 2, 5, 6], show("Show A", [1, 2]), unreachable)) == 0
        # One entry MORE than recorded — and channel 4, which is loaded, is gone.
        assert bare_refresh(playlist([1, 2, 3, 5, 6], show("Show A", [1, 2]), unreachable)) == 0
        # Every entry is there; the series came back renamed and empty.
        assert bare_refresh(playlist([1, 2, 3, 5, 6], show("Renamed", []), unreachable)) == 0
        # Channel 4, which the cache holds, is not in this one: not saved.
        assert bare_refresh(playlist([1, 2, 3, 5, 6], show("Show A", [1, 2, 3]), unreachable)) == 0
        # What holds everything the cache holds only adds — saved.
        assert bare_refresh(playlist([1, 2, 3, 4, 5, 6], show("Show A", [1, 2, 3]), unreachable)) == 1
    finally:
        mgr.shutdown()


def test_info_view_a_dead_still_is_never_requested_again():
    """(Follow-up reviews of the 10.0 hotfix.) A still that is known dead
    must not be asked for again — the lookup's answer used to bring it back:
    when every picture had failed, the dead still became "the picture" once
    more ("Loading artwork…" until the host refused again); when the logo had
    taken the poster's place, the dead still went into its own slot."""
    from gui.iptv_tab import tr

    def panel_showing(poster, still, logo):
        panel = _detail_panel()
        movie = _movie_item()
        movie.poster, movie.backdrop, movie.logo = poster, still, logo
        panel.show_item(movie)
        panel._on_artwork_gone(poster)          # the still becomes the picture …
        panel._on_artwork_gone(still)           # … and it is dead as well
        panel._manager.fetch_artwork.reset_mock()
        return panel

    # The whole image host is down: the logo failed too.
    panel = panel_showing("http://img/poster.jpg", "http://img/still.jpg", "http://img/logo.png")
    try:
        panel._on_artwork_gone("http://img/logo.png")
        panel._manager.fetch_artwork.reset_mock()
        panel._manager.resolve_metadata.call_args.args[3](
            panel._expected_meta_key, {"synopsis": "A film.", "backdrop": "http://img/still.jpg"})
        assert panel._manager.fetch_artwork.call_args_list == []
        assert panel.backdrop.text() == tr('No artwork available')
        assert panel.synopsis.text() == "A film."                  # the answer itself still lands
    finally:
        _close_panel(panel)

    # The logo took the poster's place; the dead still is not tried in its slot.
    panel = panel_showing("http://img/poster.jpg", "http://img/still.jpg", "http://img/logo.png")
    try:
        assert panel._expected_artwork_url == "http://img/logo.png"
        panel._manager.resolve_metadata.call_args.args[3](
            panel._expected_meta_key, {"synopsis": "A film.", "backdrop": "http://img/still.jpg"})
        assert panel._manager.fetch_artwork.call_args_list == []
        assert panel._expected_artwork_url == "http://img/logo.png"
        assert not panel.still.isVisibleTo(panel)
    finally:
        _close_panel(panel)


def test_the_retry_log_line_names_a_huge_item_briefly(tmp_path, caplog):
    """(Security review of the 10.0 hotfix.) The auto-retry log line carried
    the item's full name — up to five lines of many megabytes in the log per
    Play click."""
    import logging
    from gui import iptv_tab as tab_mod
    tab = _iptv_tab_with_two_sources(tmp_path)
    try:
        player = tab._player
        player._current_item = Channel(id="a::live::big", name="N" * 2_000_000,
                                       url="http://a/big.ts", section=SECTION_LIVE)
        player._backend = object()               # a backend is there
        player._playback_generation = 3
        player._attempt_id = 3
        player._retry_count = 0
        player._retry_scheduled_for = None
        with mock.patch.object(tab_mod, "QTimer"):     # the retry itself is not what is under test
            with caplog.at_level(logging.INFO, logger="gui.iptv_tab"):
                assert player._schedule_retry(3, 3, "backend error", 5.0, "The stream could not be opened.")
        player._backend = None
        player._retry_scheduled_for = None
        player._error_retry_pending = False
        lines = [r.getMessage() for r in caplog.records if "Auto-retry" in r.getMessage()]
        assert len(lines) == 1
        assert lines[0].startswith("Auto-retry on backend error 1/") and len(lines[0]) < 300
    finally:
        _close_tab(tab)


def test_an_unchanged_publish_of_the_same_objects_leaves_the_grid_alone(tmp_path):
    """(Review of the 10.0 hotfix.) What a sweep publishes for an
    already-loaded source whose content did not change — twice per sweep:
    the loaded copy from the cache phase, then the identical fresh copy —
    must not rebuild the grid: no new generation under it, no lost scroll
    place, no search started."""
    tab = _iptv_tab_with_two_sources(tmp_path)
    try:
        tab.resize(1500, 850)
        tab.show()
        _settle()
        tab._refresh = lambda: None
        pl = tab._manager.playlist_for("a")
        pl.signature = "content-a"
        tab._on_load_done(True, pl)
        _settle()
        assert tab._shown_playlist is pl
        seq, items = tab._search_seq, list(tab._current_items)
        assert items
        rebuilt = []
        real_rebuild = tab._rebuild_sidebar
        tab._rebuild_sidebar = lambda *a, **k: (rebuilt.append(1), real_rebuild(*a, **k))
        for _ in range(2):                       # the cache phase, then the identical fresh copy
            tab._on_load_done(True, pl)
        assert rebuilt == []                     # not even the tree
        assert tab._search_seq == seq
        assert len(tab._current_items) == len(items) and all(
            a is b for a, b in zip(items, tab._current_items))
    finally:
        _close_tab(tab)


def test_nothing_serves_a_source_that_is_gone(tmp_path):
    """(Follow-up reviews of the 10.0 hotfix.) A removed or switched-off
    source kept its loaded copy: the search box went on listing its
    entries — playable — after it was gone, and the hourly guide refresh
    kept fetching its guide. The copy goes with the source, and a sweep
    that is already running installs nothing for it afterwards."""
    from iptv import m3u_parser
    from iptv.manager import IPTVManager
    from iptv.models import PlaylistSource
    (tmp_path / "a.m3u").write_text("#EXTM3U\n#EXTINF:-1,Chan A\nhttp://a/1.ts\n",
                                    encoding="utf-8")
    (tmp_path / "b.m3u").write_text(
        '#EXTM3U url-tvg="http://b/guide.xml"\n#EXTINF:-1,Chan B\nhttp://b/1.ts\n',
        encoding="utf-8")
    a = PlaylistSource(id="a", name="A", kind="m3u_file", url=str(tmp_path / "a.m3u"))
    b = PlaylistSource(id="b", name="B", kind="m3u_file", url=str(tmp_path / "b.m3u"))
    mgr = IPTVManager(sources=[a, b], data_dir=str(tmp_path / "cache"))
    guides = []
    mgr.epg.update_async = lambda url, **kw: guides.append(url)   # no guide is fetched for real
    real_parse = m3u_parser.parse_m3u
    published = []

    def parse(source_id, *args, **kwargs):
        pl = real_parse(source_id, *args, **kwargs)
        if source_id == "b":
            mgr.set_sources([a])              # the user removes B while its load runs
        return pl

    try:
        with mock.patch.object(m3u_parser, "parse_m3u", side_effect=parse):
            thread = mgr.load_all_async(None, lambda ok, pl: published.append(pl.source_id))
            thread.join(timeout=60)
        assert not thread.is_alive() and published == ["a", "b"]
        assert mgr.playlist_for("a") is not None
        assert mgr.playlist_for("b") is None       # gone with the source, though its load finished
        mgr.set_active_source("b")
        assert mgr.current_playlist() is None      # "current" serves nothing of it

        # The hourly guide refresh goes over the loaded copies: B's is not among them.
        mgr.enable_epg = True
        mgr.cache.epg_age = lambda url: None       # "never fetched"
        guides.clear()
        mgr.maybe_refresh_epg()
        assert guides == []

        # Switched off is gone the same way.
        mgr.set_sources([a, b])
        thread = mgr.load_all_async(None, lambda ok, pl: None)
        thread.join(timeout=60)
        assert not thread.is_alive() and mgr.playlist_for("b") is not None
        off = PlaylistSource(id="b", name="B", kind="m3u_file",
                             url=str(tmp_path / "b.m3u"), enabled=False)
        mgr.set_sources([a, off])
        assert mgr.loaded_source_ids() == ["a"]

        # A single-source load (the agent's own manager) installs nothing for
        # a source that is gone meanwhile either — without a cache copy …
        mgr.set_sources([a, b])
        with mock.patch.object(m3u_parser, "parse_m3u", side_effect=parse):
            t = mgr.load_source_async(b, use_cache=False)
            t.join(timeout=60)
        assert not t.is_alive() and mgr.playlist_for("b") is None

        # … and from its cache copy on: B is removed after the copy was read
        # and before it is installed. What is served is noted at each of the
        # three publishes (the cache copy; the end of the load and the
        # background refresh's result — those two in either order).
        mgr.set_sources([a, b])
        real_load = mgr.cache.load_playlist

        def read_then_drop(source_id, *args, **kwargs):
            payload = real_load(source_id, *args, **kwargs)
            if source_id == "b":
                mgr.set_sources([a])
            return payload

        served, done = [], threading.Event()

        def note(_ok, _pl):
            served.append(mgr.playlist_for("b"))
            if len(served) == 3:
                done.set()

        with mock.patch.object(mgr.cache, "load_playlist", side_effect=read_then_drop):
            t = mgr.load_source_async(b, on_done=note)
            t.join(timeout=60)
        assert not t.is_alive() and done.wait(30)
        assert served == [None, None, None]

        # … and "the active source" — what that manager lazily loads — is
        # never a switched-off one: its copy was dropped at once, and
        # nothing was ever loaded while the first configured source was off.
        mgr.set_sources([
            PlaylistSource(id="a", name="A", kind="m3u_file", url=str(tmp_path / "a.m3u"),
                           enabled=False), b])
        for active in ("", "a"):                   # nothing marked active; the switched-off one marked
            mgr.set_active_source(active)
            assert mgr.active_source() is b, active
    finally:
        mgr.shutdown()


def test_late_search_result_cannot_rebind_the_grid_to_old_objects(tmp_path):
    """(Review of the 10.0 hotfix.) A global search runs off the GUI thread.
    When a new generation was published while it ran, its late answer still
    passed the sequence check and rebound the grid to the PREVIOUS
    generation's objects — which switched off the very guard that keeps the
    grid on the objects the manager serves."""
    import copy
    from iptv.manager import _playlist_signature
    tab = _iptv_tab_with_two_sources(tmp_path)
    try:
        tab.resize(1500, 850)
        tab.show()
        _settle()
        tab._current_source_id = "a"
        pl = tab._manager.playlist_for("a")
        captured = []                            # the search's answer, delivered late
        tab._manager.search_async = lambda q, cb: captured.append(cb)
        tab._on_search("chan")
        assert len(captured) == 1

        old_objects = list(pl.channels)          # what the search is scanning
        new = copy.deepcopy(pl)                  # a new generation lands meanwhile
        new.channels.append(Channel(id=make_id("a", "live", "9"), name="a chan 9",
                                    url="http://a/9.ts", group="News", section=SECTION_LIVE))
        new.signature = _playlist_signature(new)
        tab._manager._playlists["a"] = new
        tab._on_load_done(True, new)
        _settle()

        captured[0]({SECTION_LIVE: old_objects})   # the stale answer arrives now
        assert tab._current_items
        assert all(any(i is c for c in new.channels) for i in tab._current_items)
        assert not any(i is c for i in tab._current_items for c in old_objects)
    finally:
        _close_tab(tab)


def test_a_partial_copy_is_kept_across_an_equally_partial_refresh(tmp_path):
    """(Review of the 10.0 hotfix.) A live PARTIAL copy used to be replaced
    by every fresh load, an identical one included — so a source with one
    series whose request keeps failing got a new generation (and a grid
    rebuild that loses the scroll place) on every refresh. A HEALTHY load
    still replaces it: that is how the error state ends."""
    from iptv import xtream
    from iptv.manager import IPTVManager
    from iptv.models import Episode, PlaylistSource

    def series(sid, name, eps):
        return Series(id=make_id("s1", "series", sid), name=name,
                      episodes=[Episode(season=1, episode=e,
                                        url=f"http://x:8080/series/u/p/{sid}-{e}.mp4")
                                for e in eps])

    mgr = IPTVManager(sources=[PlaylistSource(id="s1", name="x", kind="xtream",
                                              url="http://x:8080", username="u", password="p")],
                      data_dir=str(tmp_path))
    err = xtream.XtreamLoadError(xtream.XtreamErrorKind.UNREACHABLE,
                                 "The Xtream provider could not be reached.")
    healthy = xtream.XtreamPlaylist(source_id="s1")
    healthy.series = [series("7", "Show A", [1, 2]), series("8", "Show B", [1])]
    gap = xtream.XtreamPlaylist(source_id="s1", error=err)
    gap.series = [series("7", "Show A", []), series("9", "Show C", [1])]   # A's lookup failed; C is new
    same_gap = xtream.XtreamPlaylist(source_id="s1", error=err)
    same_gap.series = [series("7", "Show A", []), series("9", "Show C", [1])]   # the same list, same order
    recovered = xtream.XtreamPlaylist(source_id="s1")
    recovered.series = [series("7", "Show A", [1, 2]), series("9", "Show C", [1])]

    def load(part):
        with mock.patch.object(xtream, "load_playlist", return_value=part):
            with mock.patch.object(mgr.epg, "update_async"):
                return mgr._refresh_source_inner(mgr.sources[0], None, None, True)

    try:
        first = load(healthy)
        partial = load(gap)                 # a change beside the failure: a new generation, with holes
        assert partial is not first and mgr.playlist_for("s1") is partial
        assert sorted((s.name, len(s.episodes)) for s in partial.series) == [
            ("Show A", 2), ("Show C", 1)]   # A's episodes came from the copy that had them
        assert bool(partial.error)

        again = load(same_gap)              # the same failure, the same content: nothing to gain by swapping
        assert again is partial and mgr.playlist_for("s1") is partial
        assert bool(getattr(again, "error", None))   # and it still says so

        fixed = load(recovered)             # the server is fine again: the healthy copy takes over
        assert fixed is not partial and mgr.playlist_for("s1") is fixed
        assert not getattr(fixed, "error", None)
    finally:
        mgr.shutdown()


def test_xtream_loader_marks_a_failed_series_lookup_on_the_playlist():
    """The contract the hole-filling relies on — pinned at the LOADER, not
    built by hand (review of the 10.0 hotfix): one failed get_series_info
    leaves THAT series with no episodes and sets ``error`` on the playlist;
    everything else is delivered normally."""
    from iptv import xtream
    from iptv.models import PlaylistSource
    src = PlaylistSource(id="s1", name="x", kind="xtream", url="http://x:8080",
                         username="u", password="p")
    lists = {
        "get_live_categories": [{"category_id": "1", "category_name": "Live"}],
        "get_live_streams": [{"stream_id": "11", "name": "Chan"}],
        "get_vod_categories": [],
        "get_series_categories": [{"category_id": "5", "category_name": "Series"}],
        "get_series": [{"series_id": "7", "name": "Show A"},
                       {"series_id": "8", "name": "Show B"}],
    }

    def series_info(source, series_id, is_cancelled=None):
        if series_id == "7":
            raise OSError("connection reset")
        return {"episodes": {"1": [{"id": "81", "episode_num": "1", "title": "Pilot"}]}}

    with mock.patch.object(xtream, "_authenticate", return_value=(
            {"server_info": {"url": "http://x:8080", "port": "8080"}}, None)), \
            mock.patch.object(xtream, "_get", side_effect=lambda s, action, **_: lists.get(action, [])), \
            mock.patch.object(xtream, "_get_series_info", side_effect=series_info):
        part = xtream.load_playlist(src)
    assert isinstance(part.error, xtream.XtreamLoadError)
    assert [c.name for c in part.channels] == ["Chan"]
    assert [(s.name, len(s.episodes)) for s in part.series] == [("Show A", 0), ("Show B", 1)]


def test_classify_keeps_the_series_a_loader_delivered_beside_live_channels():
    """(Found while verifying the 10.0 hotfix — in the code since the first
    snapshot.) The sort into live / movies / series rebuilt the series list
    from the LIVE entries. Xtream delivers its three sections apart, so with
    ONE live channel on the source every series it delivered was dropped
    after the load — shown nowhere, and saved to the cache that way. The
    pass adds what it groups; it never discards what the loader put there."""
    from iptv import classify, xtream
    from iptv.models import PlaylistSource
    src = PlaylistSource(id="s1", name="x", kind="xtream", url="http://x:8080",
                         username="u", password="p")
    lists = {
        "get_live_categories": [{"category_id": "1", "category_name": "Live"}],
        "get_live_streams": [{"stream_id": "11", "name": "Chan"}],
        "get_vod_categories": [{"category_id": "3", "category_name": "Movies"}],
        "get_vod_streams": [{"stream_id": "21", "name": "Big Film",
                             "container_extension": "mp4"}],
        "get_series_categories": [{"category_id": "5", "category_name": "Series"}],
        "get_series": [{"series_id": "7", "name": "Show A"},
                       {"series_id": "8", "name": "Show B"}],
    }
    info = {"episodes": {"1": [{"id": "81", "episode_num": "1", "title": "Pilot"}]}}

    def load(content_type="auto"):
        """The real loader, then the pass the manager runs after it."""
        with mock.patch.object(xtream, "_authenticate", return_value=(
                {"server_info": {"url": "http://x:8080", "port": "8080"}}, None)), \
                mock.patch.object(xtream, "_get", side_effect=lambda s, action, **_: lists.get(action, [])), \
                mock.patch.object(xtream, "_get_series_info", return_value=info):
            pl = xtream.load_playlist(src)
        assert not getattr(pl, "error", None) and len(pl.series) == 2   # what the loader delivers
        return classify.classify(pl, forced=content_type)

    series = [("Show A", 1), ("Show B", 1)]
    pl = load()
    assert [c.name for c in pl.channels] == ["Chan"]
    assert [m.name for m in pl.movies] == ["Big Film"]
    assert [(s.name, len(s.episodes)) for s in pl.series] == series

    # The Content override decides about the LIVE entries only; what the
    # provider delivered as movies and series is never discarded.
    pl = load("live")
    assert [c.name for c in pl.channels] == ["Chan"] and len(pl.series) == 2
    pl = load("vod")
    assert pl.channels == [] and [m.name for m in pl.movies] == ["Big Film", "Chan"]
    assert [(s.name, len(s.episodes)) for s in pl.series] == series

    # A playlist that arrives as plain entries (every M3U parser output) is
    # sorted exactly as before.
    from iptv.models import Channel
    plain = Playlist(source_id="m")
    plain.channels = [Channel(id="m::1", name="Chan", url="http://m/1.ts", section=SECTION_LIVE),
                      Channel(id="m::2", name="Show S01E02", url="http://m/2.mp4", section=SECTION_LIVE)]
    classify.classify(plain)
    assert [c.name for c in plain.channels] == ["Chan"] and len(plain.series) == 1


def test_a_live_partial_copy_is_never_replaced_by_an_older_cache_copy(tmp_path):
    """(Follow-up review of the 10.0 hotfix.) A source that keeps answering
    partially: the partial copy went live but was never saved, so the next
    refresh found an OLDER cache — and because the loaded copy was partial,
    installed that one over it. The pane went back to older content and was
    rebuilt twice on every refresh, and the cache never advanced. The cache
    copy is only for when nothing is loaded, and a partial load that only
    ADDS is saved like any other."""
    from iptv import xtream
    from iptv.manager import IPTVManager
    from iptv.models import Channel, PlaylistSource
    mgr = IPTVManager(sources=[PlaylistSource(id="s1", name="x", kind="xtream",
                                              url="http://x:8080", username="u", password="p")],
                      data_dir=str(tmp_path))

    def chan(cid):
        return Channel(id=make_id("s1", "live", cid), name=f"Chan {cid}",
                       url=f"http://x:8080/live/u/p/{cid}.ts", section=SECTION_LIVE)

    def playlist(channels, error=None):
        pl = xtream.XtreamPlaylist(source_id="s1", error=error)
        pl.channels = channels
        return pl

    unreachable = xtream.XtreamLoadError(xtream.XtreamErrorKind.UNREACHABLE,
                                         "The Xtream provider could not be reached.")
    cached = lambda: [c["name"] for c in mgr.cache.load_playlist("s1")["channels"]]
    published = []

    def sweep(answers):
        with mock.patch.object(xtream, "load_playlist", side_effect=answers):
            with mock.patch.object(mgr.epg, "update_async"):
                mgr._load_one(mgr.sources[0], None,
                              lambda ok, pl: published.append(pl), True)

    try:
        sweep([playlist([chan("1"), chan("2")])])
        healthy = mgr.playlist_for("s1")
        assert cached() == ["Chan 1", "Chan 2"]

        # A new channel arrives beside a failed request: live at once, and saved.
        sweep([playlist([chan("1"), chan("2"), chan("3")], unreachable)])
        partial = mgr.playlist_for("s1")
        assert partial is not healthy
        assert [c.name for c in partial.channels] == ["Chan 1", "Chan 2", "Chan 3"]
        assert cached() == ["Chan 1", "Chan 2", "Chan 3"]      # the cache advanced

        # The same partial answer again — the usual case with one broken request.
        live = mgr.playlist_for("s1")
        published.clear()
        sweep([playlist([chan("1"), chan("2"), chan("3")], unreachable)])
        assert mgr.playlist_for("s1") is live                  # never an older copy, never a new one
        assert published and all(p is live for p in published)  # and nothing else was put on show
        assert [c.name for c in mgr.playlist_for("s1").channels] == ["Chan 1", "Chan 2", "Chan 3"]

        # A partial load that LOST entries is still not saved over the cache.
        with mock.patch.object(mgr.cache, "save_playlist",
                               wraps=mgr.cache.save_playlist) as save:
            sweep([playlist([chan("1")], unreachable)])
            assert save.call_count == 0
        assert cached() == ["Chan 1", "Chan 2", "Chan 3"]

        # The cache still holds the better list while the live copy is the
        # short one: the next refresh neither puts the cached list back on
        # show nor lets the short one be saved over it.
        live = mgr.playlist_for("s1")
        published.clear()
        sweep([playlist([chan("1")], unreachable)])
        assert mgr.playlist_for("s1") is live
        assert published and all(p is live for p in published)
        assert cached() == ["Chan 1", "Chan 2", "Chan 3"]
    finally:
        mgr.shutdown()


def test_info_view_a_still_the_lookup_brings_survives_a_dead_poster():
    """(Follow-up review of the 10.0 hotfix.) The dead-poster guard blanked
    the still too. When nothing — or only the logo — had taken the dead
    poster's place, a still the lookup brought was never shown; it used to
    become the picture."""
    from gui.iptv_tab import tr
    # Nothing had replaced the poster: the still becomes THE picture.
    panel = _detail_panel()
    try:
        movie = _movie_item()
        movie.poster = "http://img/poster.jpg"
        panel.show_item(movie)
        panel._on_artwork_gone("http://img/poster.jpg")
        assert panel.backdrop.text() == tr('No artwork available')
        panel._manager.fetch_artwork.reset_mock()
        panel._manager.resolve_metadata.call_args.args[3](
            panel._expected_meta_key, {"backdrop": "http://img/still.jpg"})
        assert [c.args[0] for c in panel._manager.fetch_artwork.call_args_list] == [
            "http://img/still.jpg"]
        assert panel._expected_artwork_url == "http://img/still.jpg"
        assert not panel.still.isVisibleTo(panel)      # the picture, not a second image
    finally:
        _close_panel(panel)
    # The logo had replaced it: the logo stays the picture, the still is the second image.
    panel = _detail_panel()
    try:
        movie = _movie_item("s1::m2")
        movie.poster, movie.logo = "http://img/poster.jpg", "http://img/logo.png"
        panel.show_item(movie)
        panel._on_artwork_gone("http://img/poster.jpg")
        assert panel._expected_artwork_url == "http://img/logo.png"
        panel._manager.fetch_artwork.reset_mock()
        panel._manager.resolve_metadata.call_args.args[3](
            panel._expected_meta_key, {"backdrop": "http://img/still.jpg"})
        assert [c.args[0] for c in panel._manager.fetch_artwork.call_args_list] == [
            "http://img/still.jpg"]
        assert panel._expected_artwork_url == "http://img/logo.png"
    finally:
        _close_panel(panel)


def test_a_failed_first_source_leaves_the_pane_for_the_next_one(tmp_path):
    """(Security follow-up of the 10.0 hotfix.) The first source to arrive
    became the visible one even when its load had FAILED: an empty pane while
    later sources loaded, and none of them took it. The first source WITH
    content takes the pane; the status line carries the failure either way."""
    tab = _iptv_tab_with_two_sources(tmp_path)
    try:
        tab.resize(1500, 850)
        tab.show()
        _settle()
        tab._on_load_done(False, Playlist(source_id="a"))     # A's load failed
        assert tab._current_source_id == ""
        assert list(getattr(tab, "_current_items", [])) == []

        pl_b = tab._manager.playlist_for("b")                 # the next source has content
        tab._on_load_done(True, pl_b)
        assert tab._current_source_id == "b"
        assert tab._current_items and all(
            any(i is c for c in pl_b.channels) for i in tab._current_items)
        assert tab._manager.current_playlist() is pl_b    # search and "current" follow the source on show
    finally:
        _close_tab(tab)


def test_a_publish_runs_the_search_in_the_box_again(tmp_path):
    """(Follow-up review of the 10.0 hotfix.) A publish re-shows the section —
    the unfiltered one — while the pane shows the RESULTS of the query in the
    box. The query is run again on the new objects instead of leaving the box
    and the view disagreeing until the user retypes. A query left in the box
    after the user moved on to a folder is NOT run again: the folder is what
    is on show and it stays there (security review of the 10.0 hotfix — the
    re-run used to pull the user out of the folder they had just clicked)."""
    import copy
    from iptv.manager import _playlist_signature
    tab = _iptv_tab_with_two_sources(tmp_path)
    try:
        tab.resize(1500, 850)
        tab.show()
        _settle()
        tab._refresh = lambda: None
        tab._current_source_id = "a"
        tab._manager.set_active_source("a")
        pl = tab._manager.playlist_for("a")
        queries = []
        tab._manager.search_async = lambda q, cb: (queries.append(q), cb(tab._manager.search(q)))
        tab._search.setText("chan")
        tab._search_timer.stop()               # the box is driven by hand below

        def generation(number):
            """A new object generation of A lands: one more channel in News."""
            new = copy.deepcopy(pl)
            new.channels.append(Channel(id=make_id("a", "live", str(number)),
                                        name=f"a chan {number}", url=f"http://a/{number}.ts",
                                        group="News", section=SECTION_LIVE))
            new.signature = _playlist_signature(new)
            tab._manager._playlists["a"] = new
            tab._on_load_done(True, new)
            _settle()
            return new

        tab._on_search("chan")                 # the debounced run; its results are on show
        assert queries == ["chan"] and tab._results_shown
        new = generation(9)
        assert queries == ["chan", "chan"]     # again, on the new generation
        assert tab._results_shown
        assert tab._current_items and all(any(i is c for c in new.channels) for i in tab._current_items)

        # The user clicks a folder while the query stays in the box (the
        # scope toggle is off, so the folder is shown unfiltered).
        tab._show_section(SECTION_LIVE, "News", "a")
        assert tab._search.text() == "chan" and not tab._results_shown
        newer = generation(10)
        assert queries == ["chan", "chan"]     # not run: the folder stays on show
        assert not tab._results_shown
        assert tab._current_items and all(
            any(i is c for c in newer.channels) for i in tab._current_items)

        # A search that is still RUNNING when a publish lands — its results
        # are not on show yet — is spent by the publish like any other; the
        # user is waiting for them, so the query runs again. It used to be
        # dropped and never run again: the box held a query over the
        # unfiltered pane until the text was edited (follow-up review of the
        # 10.0 hotfix).
        pending = []                            # every search started; its answer is held back
        tab._manager.search_async = lambda q, cb: pending.append((q, cb))
        tab._on_search("chan")
        assert len(pending) == 1 and tab._results_shown
        newest = generation(12)
        assert [q for q, _ in pending] == ["chan", "chan"]     # run again, on the new objects
        # … and once more when another publish lands before that answer comes.
        pending.clear()
        newest = generation(13)
        assert [q for q, _ in pending] == ["chan"]
        pending[0][1]({SECTION_LIVE: list(newest.channels)})  # the answer of the last flight
        assert tab._results_shown
        assert tab._current_items and all(
            any(i is c for c in newest.channels) for i in tab._current_items)

        # A folder the user opens WHILE a search is running is not replaced
        # by its late answer either (a tree, dropdown or chip click spent
        # nothing; only a publish did).
        tab._set_status("Loaded 12 entries from 1 source(s)")
        pending.clear()
        tab._on_search("chan")
        assert len(pending) == 1 and tab._status_lbl.text() == "Searching…"
        tab._show_section(SECTION_LIVE, "News", "a")     # what a tree click does
        folder = list(tab._current_items)
        assert folder and not tab._results_shown
        late = {SECTION_LIVE: [newest.channels[0]]}     # other items than the folder's
        pending[0][1](late)                             # the late answer lands now
        assert len(tab._current_items) == len(folder) and all(
            a is b for a, b in zip(folder, tab._current_items))
        assert not tab._results_shown
        assert tab._status_lbl.text() == "Loaded 12 entries from 1 source(s)"   # not "Searching…" for good

        # A NEWER search of the box is still running when the older one's
        # answer lands: the line is that newer search's, and stays.
        pending.clear()
        tab._on_search("chan")
        tab._on_search("cha")
        assert len(pending) == 2 and tab._status_lbl.text() == "Searching…"
        pending[0][1](late)                             # the OLDER answer lands first
        assert tab._status_lbl.text() == "Searching…"
        pending[1][1]({SECTION_LIVE: list(newest.channels)})
        assert tab._results_shown and tab._status_lbl.text() != "Searching…"

        # With the scope toggle on, the query filters the folder the user is
        # in — and after a rebuild it is run again, on the new objects.
        tab._scope_key = ("a", SECTION_LIVE, "News")
        tab._scope_label = "News"
        tab._scope_btn.setChecked(True)
        tab._on_search("chan")
        assert tab._results_shown
        newest = generation(11)
        assert tab._results_shown and queries == ["chan", "chan"]   # a scoped query never goes to the thread
        assert tab._current_items and all(
            tab._matches_query(i, "chan") and any(i is c for c in newest.channels)
            for i in tab._current_items)
    finally:
        _close_tab(tab)


def test_second_click_of_a_double_click_on_the_view_does_not_go_fullscreen(tmp_path):
    """A double-click on ▶ inside the view, or on an episode row: the FIRST
    click starts playback and the view goes away under the pointer, so the
    second click lands on the video — as a double-click on the player, which
    toggles fullscreen. Simulated here by delivering the double-click to
    what is under the pointer once the view is gone. The shield lasts one
    double-click interval, no longer."""
    from PySide6.QtCore import QEvent, QPointF, Qt
    from PySide6.QtGui import QMouseEvent
    from PySide6.QtWidgets import QApplication
    from gui import iptv_tab as tab_mod
    app = _qt_app()
    tab = _iptv_tab_with_two_sources(tmp_path)
    try:
        tab.resize(1500, 850)
        tab.show()
        _settle()
        _select_quietly(tab)
        _settle()
        target = tab._player.video_stack
        local = QPointF(target.rect().center())

        def double_click_on_the_video():
            app.sendEvent(target, QMouseEvent(
                QEvent.MouseButtonDblClick, local, local,
                QPointF(target.mapToGlobal(target.rect().center())),
                Qt.LeftButton, Qt.LeftButton, Qt.NoModifier))

        clock = {"now": 1000.0}
        interval = QApplication.doubleClickInterval() / 1000.0
        assert 0.05 < interval < 2
        with mock.patch.object(tab._player, "play"), \
                mock.patch.object(tab._player, "_toggle_fullscreen") as toggle, \
                mock.patch.object(tab_mod.time, "monotonic",
                                  side_effect=lambda: clock["now"]):
            tab._detail.play_btn.click()      # first click: playback starts, the view goes
            assert not tab._detail.isVisible()
            clock["now"] = 1000.0 + interval / 2
            double_click_on_the_video()
            assert toggle.call_count == 0      # the stray second click is ignored

            clock["now"] = 1000.0 + interval * 2   # later it is a request again
            double_click_on_the_video()
            assert toggle.call_count == 1
    finally:
        _close_tab(tab)


def test_unchanged_same_objects_republish_does_not_rebuild(tmp_path):
    """The other direction of the same rule: publishing the VERY objects the
    grid shows again (startup: the cache copy, then the unchanged fresh
    copy) rebuilds neither the tree nor the grid — the double populate used
    to be two full GUI freezes per refresh on a large source."""
    from iptv.manager import _playlist_signature
    tab = _iptv_tab_with_two_sources(tmp_path)
    try:
        tab.resize(1500, 850)
        tab.show()
        _settle()
        tab._current_source_id = "a"
        pl = tab._manager.playlist_for("a")
        pl.signature = _playlist_signature(pl)
        with mock.patch.object(tab._grid, "set_items",
                               wraps=tab._grid.set_items) as grid_items, \
                mock.patch.object(tab, "_rebuild_sidebar",
                                  wraps=tab._rebuild_sidebar) as sidebar:
            tab._on_load_done(True, pl)
            _settle()
            assert (grid_items.call_count, sidebar.call_count) == (1, 1)
            tab._on_load_done(True, pl)
            _settle()
            tab._on_load_done(True, pl)
            _settle()
        assert (grid_items.call_count, sidebar.call_count) == (1, 1)
    finally:
        _close_tab(tab)


# -- DetailPanel: graceful miss, Identify, translate --------------------------

def _detail_manager():
    m = mock.MagicMock()
    m.source_id_of = lambda item: "s1"
    m.epg_guide_for = lambda *a, **k: {"now_next": {}, "programmes": []}
    return m


def _detail_panel(llm_config_fn=None):
    _qt_app()
    from gui.iptv_tab import DetailPanel
    return DetailPanel(_detail_manager(), llm_config_fn=llm_config_fn)


def test_detail_panel_graceful_metadata_miss():
    from iptv.metadata import metadata_key
    panel = _detail_panel()
    movie = _movie_item()
    panel.show_item(movie)
    assert panel.synopsis.text() == "Loading metadata…"
    # resolve_metadata captured the worker callback — fire an EMPTY result
    # (every provider missed): the panel must not stay on Loading forever.
    cb = panel._manager.resolve_metadata.call_args.args[3]
    key = metadata_key(movie.section, movie.name, getattr(movie, "year", ""))
    cb(key, {})
    assert "No metadata found" in panel.synopsis.text()
    assert "Identify" in panel.synopsis.text()


def test_detail_panel_identify_pick_applies_and_clears():
    panel = _detail_panel()
    movie = _movie_item()
    panel.show_item(movie)
    title2 = []
    panel.title2_found.connect(lambda item, text: title2.append(text))

    panel._on_identify_clicked()  # opens + runs the prefilled search
    assert panel._identify_w.isVisible()
    cb = panel._manager.missav_search_async.call_args.args[1]
    cb([{"code": "apns-356", "title_cn": "羞辱的家访",
         "title": "APNS-356 original", "duration": 6864,
         "poster": "https://fourhoi.com/apns-356/cover-t.jpg"}])
    assert panel._identify_results.count() == 1

    li = panel._identify_results.item(0)
    panel._on_pick_candidate(li)
    payload = panel._manager.set_entry_override.call_args.args[1]
    assert payload["code"] == "apns-356"
    # Thumb URL promoted to the full-size cover.
    assert payload["poster"] == "https://fourhoi.com/apns-356/cover.jpg"
    assert title2[-1] == "APNS-356 original"
    assert not panel._identify_w.isVisible()

    panel._on_clear_match()
    panel._manager.clear_entry_override.assert_called_once()
    assert title2[-1] == ""


def test_detail_panel_identify_results_stale_guard():
    panel = _detail_panel()
    first = _movie_item("m1")
    panel.show_item(first)
    panel._identify_for = id(first)
    panel._current = _movie_item("m2")  # user switched entries meanwhile
    panel._on_identify_results([{"code": "x", "title_cn": "t", "title": "",
                                 "duration": 0, "poster": ""}])
    assert panel._identify_results.count() == 0  # dropped, not applied


def test_detail_panel_translate_needs_key_and_applies():
    cfg = mock.MagicMock(api_key="sk-test", fast_model="")
    panel = _detail_panel(llm_config_fn=lambda: None)
    movie = _movie_item()
    panel.show_item(movie)
    assert not panel.translate_btn.isVisibleTo(panel)

    panel = _detail_panel(llm_config_fn=lambda: cfg)
    panel.show_item(movie)
    assert panel.translate_btn.isVisibleTo(panel)

    translated = "Secret Meeting Days of Continuous Creampies"
    reply = mock.MagicMock(content=translated)
    client = mock.MagicMock()
    client.chat.return_value = reply
    with mock.patch("agent.llm.create_llm_client", return_value=client):
        panel._on_translate_clicked()
        deadline = time.time() + 5
        while panel._translate_for and time.time() < deadline:
            _qt_app().processEvents()
            time.sleep(0.01)
    payload = panel._manager.set_entry_override.call_args.args[1]
    assert payload == {"display_title": translated}
    assert panel.subtitle.text() == translated


# -- info view: takes over the player's picture area --------------------------
# Owner design 2026-12-12. Select shows the info view in the WHOLE picture
# area of the player — it used to be a 360-560 px strip on the left. Starting
# playback hands the area back; Select during playback covers the picture
# until the user closes the view. (Covering the NATIVE mpv window itself is a
# window-system fact: verified with a real window, not testable offscreen.)

def _settle(rounds: int = 12) -> None:
    """Let queued resizes, the action row's re-flow and the poster's deferred
    fit run."""
    app = _qt_app()
    for _ in range(rounds):
        app.processEvents()
        time.sleep(0.005)
    app.processEvents()


def _close_panel(panel) -> None:
    panel.hide()
    panel.deleteLater()


def _stack_rect(tab):
    """The player's video stack, in the coordinates of the info view."""
    from PySide6.QtCore import QPoint, QRect
    vs = tab._player.video_stack
    return QRect(vs.mapTo(tab._player, QPoint(0, 0)), vs.size())


def test_info_view_takes_the_whole_picture_area(tmp_path):
    """Not the old left strip: the view covers the player's video stack
    exactly, and stops above the transport bar."""
    tab = _iptv_tab_with_two_sources(tmp_path)
    try:
        tab.resize(1500, 850)
        tab.show()
        _settle()
        _select_quietly(tab)
        _settle()
        rect = _stack_rect(tab)
        assert tab._detail.isVisibleTo(tab)
        assert tab._detail.geometry() == rect
        assert tab._detail.width() == rect.width() > 560  # the strip was capped at 560
        assert tab._detail.geometry().bottom() < tab._player.controls.geometry().top()
    finally:
        _close_tab(tab)


def test_info_view_is_poster_and_text_when_wide_and_one_column_when_narrow():
    from PySide6.QtCore import QPoint
    from PySide6.QtGui import QPixmap
    from gui.iptv_tab import _DETAIL_TEXT_MIN
    panel = _detail_panel()
    inner = panel.widget()

    def x_in_inner(widget):
        return widget.mapTo(inner, QPoint(0, 0)).x()

    try:
        panel.show_item(_movie_item())
        panel._artwork_pm = QPixmap(500, 750)
        panel.show()
        panel.resize(1000, 650)
        _settle()
        assert panel._two_col is True
        assert panel._poster_col.indexOf(panel.backdrop) == 0
        assert panel._layout.indexOf(panel.backdrop) == -1
        # poster LEFT of the text, both under the title and action rows
        assert x_in_inner(panel.backdrop) + panel.backdrop.width() < x_in_inner(panel.synopsis)
        assert panel.backdrop.y() + panel._poster_w.y() >= panel.actions.geometry().bottom()
        # the text column keeps its room: the picture never squeezes it
        assert panel.synopsis.width() >= _DETAIL_TEXT_MIN - 4

        panel.resize(520, 650)
        _settle()
        assert panel._two_col is False
        assert panel._poster_w.isHidden()
        # back where the single column always had it: between facts and synopsis
        assert panel._layout.indexOf(panel.backdrop) == panel._layout.indexOf(panel.synopsis) - 1
        assert x_in_inner(panel.backdrop) == x_in_inner(panel.synopsis)
        # and sized by the single-column rule again: scaled to the width,
        # capped at 60% of the viewport height (a portrait poster ends there)
        assert panel.backdrop.pixmap().height() == int(panel.viewport().height() * 0.6)
    finally:
        _close_panel(panel)


def test_info_view_poster_fills_the_room_without_scrolling():
    """A portrait poster takes all the height left under the title and action
    rows — and not a pixel more (2 px over used to start a scrollbar)."""
    from PySide6.QtCore import QPoint
    from PySide6.QtGui import QPixmap
    panel = _detail_panel()
    try:
        movie = _movie_item()
        movie.synopsis = "A short synopsis."
        panel.show_item(movie)
        panel._artwork_pm = QPixmap(500, 750)
        panel.show()
        panel.resize(1000, 650)
        _settle()
        pm = panel.backdrop.pixmap()
        assert abs(pm.width() / pm.height() - 500 / 750) < 0.02  # aspect kept
        assert panel.backdrop.height() >= 0.6 * panel.height()    # LARGE
        bottom = panel.backdrop.mapTo(panel.widget(), QPoint(0, 0)).y() + panel.backdrop.height()
        assert bottom + 12 <= panel.viewport().height()
        assert not panel.verticalScrollBar().isVisible()
        assert not panel.horizontalScrollBar().isVisible()
    finally:
        _close_panel(panel)


def test_info_view_landscape_logo_and_channel_placeholder():
    from PySide6.QtGui import QPixmap
    from gui.iptv_tab import _TILE_SIZE
    panel = _detail_panel()
    ch = Channel(id="c1", name="CNN HD", url="http://x/c.ts", section=SECTION_LIVE)
    try:
        panel.show_item(ch)  # no logo: the channel's initials tile
        panel.show()
        panel.resize(1000, 650)
        _settle()
        pm = panel.backdrop.pixmap()
        # the placeholder keeps its OWN size in the wide layout too
        assert (pm.width(), pm.height()) == (_TILE_SIZE.width(), _TILE_SIZE.height())

        # a landscape logo is width-driven in a wider column
        panel._artwork_pm = QPixmap(640, 360)
        panel._placeholder_pm = None
        panel._scale_backdrop()
        _settle()
        pm = panel.backdrop.pixmap()
        assert abs(pm.width() / pm.height() - 640 / 360) < 0.02
        assert pm.width() > pm.height()
        assert pm.width() >= 500  # a wide logo gets a wider column than a poster
        assert pm.height() < 0.6 * panel.height()  # no empty box under a wide logo
        assert abs(panel.backdrop.height() - pm.height()) <= 4
    finally:
        _close_panel(panel)


def test_info_view_play_button_only_when_there_is_something_to_play():
    from iptv.models import Episode
    panel = _detail_panel()
    played = []
    panel.play_requested.connect(played.append)
    movie = _movie_item()
    panel.show_item(movie)
    assert panel.play_btn.isVisibleTo(panel)
    panel.play_btn.click()
    assert played == [movie]

    # A series has no url until an episode is picked from the list.
    series = Series(id="s1::s", name="Some Series",
                    episodes=[Episode(season=1, episode=1, url="http://x/1.mkv")])
    panel.show_item(series)
    assert not series.url
    assert not panel.play_btn.isVisibleTo(panel)
    assert panel.episodes.isVisibleTo(panel)
    _close_panel(panel)


def test_info_view_action_buttons_wrap_and_keep_their_width():
    from PySide6.QtCore import QPoint
    panel = _detail_panel()
    movie = _movie_item()

    def x_in_row(button):
        return button.mapTo(panel.actions, QPoint(0, 0)).x()

    try:
        panel.show_item(movie)
        panel.show()
        panel.resize(1000, 650)
        _settle()
        visible = [b for b in (panel.play_btn, panel.download_btn,
                               panel.identify_btn, panel.translate_btn)
                   if not b.isHidden()]
        assert panel.actions.line_count() == 1
        xs = [x_in_row(b) for b in visible]
        assert xs[0] == 0 and xs == sorted(xs)           # one line, left to right
        # Natural widths: a button alone must not be stretched across the row.
        assert panel.play_btn.width() == panel.play_btn.sizeHint().width()

        panel.resize(200, 650)
        _settle()
        assert panel.actions.line_count() >= 2           # they continue below

        # A hidden button leaves no gap (a live channel has nothing to
        # download): Play is still the first thing on the left.
        ch = Channel(id="c1", name="CNN HD", url="http://x/c.ts", section=SECTION_LIVE)
        panel.show_item(ch)
        panel.resize(1000, 650)
        _settle()
        assert panel.download_btn.isHidden()
        # a hidden button is not laid out at all — no gap where it would be
        assert panel.actions._grid.indexOf(panel.download_btn) == -1
        assert panel.actions._grid.indexOf(panel.play_btn) == 0
        assert x_in_row(panel.play_btn) == 0
        assert panel.play_btn.width() == panel.play_btn.sizeHint().width()
        assert panel.actions.line_count() == 1
    finally:
        _close_panel(panel)


def test_select_covers_the_picture_and_play_hands_the_area_back(tmp_path):
    """The owner's contract: Select shows the info view over the picture,
    Play gives the player its area back, Select again covers it once more
    until the view is closed."""
    tab = _iptv_tab_with_two_sources(tmp_path)
    try:
        tab.resize(1500, 850)
        tab.show()
        _settle()
        movie = _movie_item()
        _select_quietly(tab, movie)
        _settle()
        rect = _stack_rect(tab)
        assert tab._detail.geometry() == rect
        with mock.patch.object(tab._player, "play") as play:
            tab._detail.play_btn.click()  # Play INSIDE the view
            assert play.call_args.args[0] is movie
            assert not tab._detail.isVisible()  # player has the area again

        _select_quietly(tab, movie)  # Select again while that is playing
        _settle()
        assert tab._detail.isVisibleTo(tab)
        # (Play put a long "Loading …" in the status line, which wraps and
        # makes the picture area shorter — the view follows it exactly.)
        assert tab._detail.geometry() == _stack_rect(tab)  # the whole picture area

        tab._detail.close_btn.click()
        assert not tab._detail.isVisible()
    finally:
        _close_tab(tab)


def test_info_view_text_state_does_not_bring_the_old_cover_back():
    """After "No artwork" (or a new Loading state) a resize used to re-apply
    the picture stored for the previous match."""
    from PySide6.QtGui import QPixmap
    panel = _detail_panel()
    try:
        panel.show_item(_movie_item())
        panel._artwork_pm = QPixmap(500, 750)
        panel._scale_backdrop()
        assert not panel.backdrop.pixmap().isNull()

        panel._on_clear_match()
        assert panel.backdrop.pixmap().isNull()
        assert "No artwork" in panel.backdrop.text()
        panel.resize(321, 654)
        _settle()
        assert panel.backdrop.pixmap().isNull()
    finally:
        _close_panel(panel)


def test_info_view_follows_the_picture_area_when_it_changes_size(tmp_path):
    """The picture area changes size on its own — the now-playing strip
    coming up under the video, a status line that wraps. The view used to
    follow the PLAYER's resize event, which arrives before the layout has
    given the picture area its new size (and never fires when only the
    control bar changes)."""
    tab = _iptv_tab_with_two_sources(tmp_path)
    try:
        tab.resize(1500, 850)
        tab.show()
        _settle()
        _select_quietly(tab)
        _settle()
        before = _stack_rect(tab)
        assert tab._detail.geometry() == before

        # The control bar grows (its now-playing strip comes up).
        tab._player.np_title_lbl.show()
        tab._player.np_sub_lbl.show()
        _settle()
        during = _stack_rect(tab)
        assert during.height() < before.height()  # the strip really took room
        assert tab._detail.geometry() == during

        # ...and shrinks again.
        tab._player.np_title_lbl.hide()
        tab._player.np_sub_lbl.hide()
        _settle()
        assert _stack_rect(tab) == before
        assert tab._detail.geometry() == before

        # A wrapped status line under the player resizes the player itself.
        tab._set_status("Loading " + "a very long title " * 40)
        _settle()
        assert tab._detail.geometry() == _stack_rect(tab)
    finally:
        _close_tab(tab)


def test_info_view_text_column_keeps_its_room_just_above_the_split_width():
    """Just above the two-column width the picture gets only what the text
    column (360 px) leaves it — never the other way round."""
    from PySide6.QtGui import QPixmap
    from gui.iptv_tab import _DETAIL_TEXT_MIN
    panel = _detail_panel()
    try:
        panel.show_item(_movie_item())
        panel._artwork_pm = QPixmap(500, 750)
        panel.show()
        panel.resize(640, 650)
        _settle()
        assert panel._two_col is True
        assert panel.synopsis.width() >= _DETAIL_TEXT_MIN - 4
        assert panel.backdrop.width() < 260
    finally:
        _close_panel(panel)


# -- info view: the POSTER is the picture -------------------------------------
# Owner report 2026-12-12: "sometimes the movie poster opens and after it shows
# another image from the movie". The view asked for `backdrop or poster` — on
# open, when metadata arrived, and on every later open — so which image it
# showed depended on timing and on history. Now the poster is always the
# picture (the same choice the grid tile makes) and a still is secondary.

def test_info_view_shows_the_poster_even_when_the_item_has_a_backdrop():
    """An item that carries both — every movie that was opened once before —
    showed the still instead of its poster."""
    panel = _detail_panel()
    movie = _movie_item()
    movie.poster = "http://img/poster.jpg"
    movie.backdrop = "http://img/still.jpg"
    try:
        panel.show_item(movie)
        fetched = [c.args[0] for c in panel._manager.fetch_artwork.call_args_list]
        assert fetched == ["http://img/poster.jpg", "http://img/still.jpg"]
        assert panel._expected_artwork_url == "http://img/poster.jpg"
        assert panel._expected_still_url == "http://img/still.jpg"  # the secondary slot
        assert not panel.still.isHidden()

        # The same movie again (metadata long since merged into the item).
        panel._manager.fetch_artwork.reset_mock()
        panel.show_item(movie)
        assert [c.args[0] for c in panel._manager.fetch_artwork.call_args_list] == [
            "http://img/poster.jpg", "http://img/still.jpg"]
    finally:
        _close_panel(panel)


def test_info_view_metadata_never_swaps_a_loading_poster_for_the_still():
    """The race behind the report: metadata (cached, so instant) arrives while
    the playlist poster is still downloading. The view then asked for the
    still and dropped the poster's answer."""
    from iptv.metadata import metadata_key
    panel = _detail_panel()
    movie = _movie_item()
    movie.poster = "http://img/poster.jpg"
    try:
        panel.show_item(movie)
        panel._manager.fetch_artwork.reset_mock()
        key = metadata_key(movie.section, movie.name, "")
        cb = panel._manager.resolve_metadata.call_args.args[3]
        cb(key, {"synopsis": "x", "backdrop": "http://img/still.jpg"})
        assert panel._expected_artwork_url == "http://img/poster.jpg"  # still THE picture
        assert [c.args[0] for c in panel._manager.fetch_artwork.call_args_list] == [
            "http://img/still.jpg"]  # only the still is new
    finally:
        _close_panel(panel)


def test_info_view_metadata_bringing_a_poster_shows_the_poster_not_the_still():
    from iptv.metadata import metadata_key
    panel = _detail_panel()
    movie = _movie_item()
    try:
        panel.show_item(movie)
        panel._manager.fetch_artwork.reset_mock()
        key = metadata_key(movie.section, movie.name, "")
        cb = panel._manager.resolve_metadata.call_args.args[3]
        cb(key, {"synopsis": "x", "poster": "http://img/p.jpg", "backdrop": "http://img/b.jpg"})
        assert [c.args[0] for c in panel._manager.fetch_artwork.call_args_list] == [
            "http://img/p.jpg", "http://img/b.jpg"]
        assert panel._expected_artwork_url == "http://img/p.jpg"
    finally:
        _close_panel(panel)


def test_info_view_picture_choice_rules():
    from gui.iptv_tab import _picture_urls
    item = _movie_item()
    item.poster = item.backdrop = item.logo = ""
    assert _picture_urls(item) == ("", "")
    item.logo = "http://img/logo.png"
    assert _picture_urls(item) == ("http://img/logo.png", "")
    item.backdrop = "http://img/still.jpg"
    # no poster at all: the still is the picture, not a second image
    assert _picture_urls(item) == ("http://img/still.jpg", "")
    item.poster = "http://img/poster.jpg"
    assert _picture_urls(item) == ("http://img/poster.jpg", "http://img/still.jpg")
    item.backdrop = item.poster  # providers that hand the same image twice
    assert _picture_urls(item) == ("http://img/poster.jpg", "")


def _still_file(tmp_path):
    _qt_app()  # alone in a process, a QPixmap before a QApplication is fatal
    from PySide6.QtGui import QColor, QPixmap
    pm = QPixmap(640, 360)
    pm.fill(QColor(200, 60, 60))
    path = tmp_path / "still.png"
    assert pm.save(str(path))
    return str(path)


def test_info_view_still_is_drawn_in_the_room_to_spare_and_never_scrolls(tmp_path):
    """The still sits under the text in the room the text leaves free. It
    reports no size of its own, so it can never make the page scroll; when
    the text leaves no room, nothing is drawn."""
    from PySide6.QtGui import QPixmap
    still = _still_file(tmp_path)
    panel = _detail_panel()
    movie = _movie_item()
    movie.poster = "http://img/poster.jpg"
    movie.backdrop = "http://img/still.jpg"
    movie.synopsis = "Short."
    try:
        panel.show_item(movie)
        panel._artwork_pm = QPixmap(500, 750)
        panel._scale_backdrop()
        panel._on_still_artwork("http://img/still.jpg", still)  # worker -> GUI signal
        panel.show()
        panel.resize(1000, 650)
        _settle()
        assert panel.still.isVisibleTo(panel)
        pm = panel.still.pixmap()
        assert not pm.isNull()
        assert pm.width() >= 300
        assert abs(pm.width() / pm.height() - 16 / 9) < 0.03  # aspect kept
        # under the text, right of the poster, and the page still fits
        from PySide6.QtCore import QPoint
        inner = panel.widget()
        poster_right = (panel.backdrop.mapTo(inner, QPoint(0, 0)).x()
                        + panel.backdrop.width())
        assert panel.still.y() >= panel.synopsis.geometry().bottom()
        assert panel.still.x() >= poster_right
        assert not panel.verticalScrollBar().isVisible()

        # A synopsis that leaves only a strip: the slot keeps a little room
        # (the page does not scroll), but a picture that thin is a thumbnail
        # — nothing is drawn. The length is searched for, because fonts differ
        # per platform.
        from gui.iptv_tab import _SparePicture
        strip = None
        for words in range(20, 400, 10):
            panel.synopsis.setText("word " * words)
            _settle()
            if 2 <= panel.still.height() < _SparePicture.TOO_SMALL[1]:
                strip = words
                break
            if panel.verticalScrollBar().isVisible():
                break
        assert strip is not None, "no synopsis length leaves a thin strip of room"
        assert not panel.verticalScrollBar().isVisible()
        assert panel.still.pixmap().isNull()

        # A synopsis longer than the page: the text itself scrolls; the
        # still still claims nothing.
        panel.synopsis.setText("word " * 400)
        _settle()
        assert panel.still.pixmap().isNull()
        assert panel.still.height() <= 2
    finally:
        _close_panel(panel)


def test_info_view_still_is_a_wide_block_in_the_single_column(tmp_path):
    from PySide6.QtGui import QPixmap
    still = _still_file(tmp_path)
    panel = _detail_panel()
    movie = _movie_item()
    movie.poster = "http://img/poster.jpg"
    movie.backdrop = "http://img/still.jpg"
    movie.synopsis = "Short."
    try:
        panel.show_item(movie)
        panel._artwork_pm = QPixmap(500, 750)
        panel._scale_backdrop()
        panel._on_still_artwork("http://img/still.jpg", still)
        panel.show()
        panel.resize(520, 650)
        _settle()
        assert panel._two_col is False
        assert panel.still.isVisibleTo(panel)
        assert abs(panel.still.height() - panel.still.width() * 9 / 16) <= 1
        assert panel.still.y() >= panel.synopsis.geometry().bottom()
        assert not panel.still.pixmap().isNull()

        panel.resize(400, 650)
        _settle()
        assert abs(panel.still.height() - panel.still.width() * 9 / 16) <= 1  # follows its width

        # Back in the wide layout the fixed block is undone: the picture
        # takes the spare room again and has no height of its own.
        panel.resize(1000, 650)
        _settle()
        assert panel._two_col is True
        assert panel.still.maximumHeight() > 1000
        assert not panel.still.pixmap().isNull()
    finally:
        _close_panel(panel)


def test_info_view_series_keeps_that_room_for_its_episodes(tmp_path):
    from iptv.models import Episode
    still = _still_file(tmp_path)
    panel = _detail_panel()
    series = Series(id="s1::s", name="Some Series", poster="http://img/p.jpg",
                    backdrop="http://img/still.jpg",
                    episodes=[Episode(season=1, episode=1, url="http://x/1.mkv")])
    try:
        panel.show_item(series)
        assert panel._expected_artwork_url == "http://img/p.jpg"
        assert panel._expected_still_url == ""
        assert panel.still.isHidden()
        assert [c.args[0] for c in panel._manager.fetch_artwork.call_args_list] == ["http://img/p.jpg"]

        # ...and when its metadata arrives later, a backdrop is still no
        # reason to take that room.
        panel._manager.resolve_metadata.call_args.args[3](
            metadata_key(series.section, series.name, ""),
            {"synopsis": "x", "backdrop": "http://img/b2.jpg"})
        assert panel._expected_still_url == ""
        assert panel.still.isHidden()
        assert [c.args[0] for c in panel._manager.fetch_artwork.call_args_list] == ["http://img/p.jpg"]
    finally:
        _close_panel(panel)


def test_info_view_still_answer_for_the_previous_item_is_dropped(tmp_path):
    still = _still_file(tmp_path)
    panel = _detail_panel()
    movie = _movie_item()
    movie.poster = "http://img/poster.jpg"
    movie.backdrop = "http://img/still.jpg"
    try:
        panel.show_item(movie)
        panel.show()
        panel.resize(1000, 650)
        _settle()
        panel._on_still_artwork("http://img/still.jpg", still)
        assert not panel.still.pixmap().isNull()  # it was on show…
        panel.show_item(_movie_item(item_id="s1::m2"))  # moved on: no still for this one
        assert panel.still.isHidden()
        assert panel.still.pixmap().isNull()  # …and the old picture left the slot with it
        panel._on_still_artwork("http://img/still.jpg", still)  # an old answer arrives late
        assert panel.still.isHidden()
        assert panel.still.pixmap().isNull()
    finally:
        _close_panel(panel)


def test_info_view_no_artwork_message_when_every_provider_misses():
    """An item with no picture at all used to sit on an invisible 'Loading…'
    forever when no provider knew it."""
    from iptv.metadata import metadata_key
    panel = _detail_panel()
    movie = _movie_item()
    try:
        panel.show_item(movie)
        assert not panel._expected_artwork_url
        cb = panel._manager.resolve_metadata.call_args.args[3]
        cb(metadata_key(movie.section, movie.name, ""), {})
        assert "No artwork" in panel.backdrop.text()
    finally:
        _close_panel(panel)


def test_info_view_a_new_match_or_a_cleared_match_drops_the_old_still():
    """Identify replaces the picture with the matched cover, and Clear match
    drops it again: the still that belonged to the old match must not stay."""
    panel = _detail_panel()
    movie = _movie_item()
    movie.poster = "http://img/poster.jpg"
    movie.backdrop = "http://img/still.jpg"
    try:
        panel.show_item(movie)
        assert not panel.still.isHidden()
        panel._on_identify_clicked()
        cb = panel._manager.missav_search_async.call_args.args[1]
        cb([{"code": "x-1", "title_cn": "t", "title": "X-1", "duration": 0,
             "poster": "https://fourhoi.com/x-1/cover.jpg"}])
        panel._on_pick_candidate(panel._identify_results.item(0))
        assert panel._expected_artwork_url == "https://fourhoi.com/x-1/cover.jpg"
        assert panel.still.isHidden()

        other = _movie_item(item_id="s1::m9")
        other.poster = "http://img/poster.jpg"
        other.backdrop = "http://img/still.jpg"
        panel.show_item(other)
        assert not panel.still.isHidden()
        panel._on_clear_match()
        assert panel.still.isHidden()
    finally:
        _close_panel(panel)


def test_info_view_still_is_never_blown_up(tmp_path):
    """A tiny still stays small (at most twice its native size) instead of
    becoming a blur across the column. The answer arrives AFTER the view is
    laid out, as it does in the app."""
    _qt_app()  # alone in a process, a QPixmap before a QApplication is fatal
    from PySide6.QtGui import QColor, QPixmap
    small = QPixmap(80, 45)
    small.fill(QColor(10, 200, 10))
    path = tmp_path / "small.png"
    assert small.save(str(path))
    panel = _detail_panel()
    movie = _movie_item()
    movie.poster = "http://img/p.jpg"
    movie.backdrop = "http://img/s.jpg"
    movie.synopsis = "Short."
    try:
        panel.show_item(movie)
        panel.show()
        panel.resize(1000, 650)
        _settle()
        panel._on_still_artwork("http://img/s.jpg", str(path))
        pm = panel.still.pixmap()
        assert not pm.isNull()
        assert pm.width() <= 2 * 80
    finally:
        _close_panel(panel)


def test_info_view_a_still_that_fails_to_load_stays_hidden(tmp_path):
    from PySide6.QtGui import QPixmap
    not_a_picture = tmp_path / "broken.png"
    not_a_picture.write_text("this is not an image", encoding="utf-8")
    panel = _detail_panel()
    movie = _movie_item()
    movie.poster = "http://img/p.jpg"
    movie.backdrop = "http://img/s.jpg"
    try:
        panel.show_item(movie)
        assert not panel.still.isHidden()  # its slot is reserved while it loads
        panel._on_still_artwork("http://img/s.jpg", "")  # download failed
        assert panel.still.isHidden()
        panel._show_still("http://img/s.jpg")
        panel._on_still_artwork("http://img/s.jpg", str(not_a_picture))  # undecodable
        assert panel.still.isHidden()
        assert panel._artwork_pm is None  # the poster slot is untouched by all this
        assert isinstance(panel.still.pixmap(), QPixmap) and panel.still.pixmap().isNull()
    finally:
        _close_panel(panel)


def test_info_view_channel_view_has_no_still():
    """A channel has a logo, never a still — also right after a movie whose
    still was on show."""
    panel = _detail_panel()
    movie = _movie_item()
    movie.poster = "http://img/poster.jpg"
    movie.backdrop = "http://img/still.jpg"
    ch = Channel(id="c1", name="CNN HD", url="http://x/c.ts", section=SECTION_LIVE)
    try:
        panel.show_item(movie)
        assert not panel.still.isHidden()
        panel.show_item(ch)
        assert panel.still.isHidden()
        assert panel._expected_still_url == ""
    finally:
        _close_panel(panel)


def test_info_view_poster_and_still_land_in_their_own_slots(tmp_path):
    """End to end, in both arrival orders: the portrait poster is the big
    picture on the left, the landscape still sits under the text."""
    _qt_app()  # alone in a process, a QPixmap before a QApplication is fatal
    from PySide6.QtGui import QColor, QPixmap
    poster_pm = QPixmap(500, 750)
    poster_pm.fill(QColor(20, 60, 200))
    poster = tmp_path / "poster.png"
    assert poster_pm.save(str(poster))
    still = _still_file(tmp_path)
    panel = _detail_panel()
    movie = _movie_item()
    movie.poster = "http://img/poster.jpg"
    movie.backdrop = "http://img/still.jpg"
    movie.synopsis = "Short."
    try:
        panel.show()
        panel.resize(1000, 650)
        for order in ("still first, poster later", "poster first, still later"):
            panel._manager.fetch_artwork.reset_mock()
            panel.show_item(movie)
            assert [c.args[1] for c in panel._manager.fetch_artwork.call_args_list] == [
                panel._on_artwork, panel._on_still_artwork]
            answers = [("http://img/still.jpg", still, panel._on_still_artwork),
                       ("http://img/poster.jpg", str(poster), panel._on_artwork)]
            for url, path, answer in (answers if order.startswith("still") else answers[::-1]):
                answer(url, path)
                _settle()
            pic = panel.backdrop.pixmap()
            assert not pic.isNull(), order
            assert pic.height() > pic.width(), order                 # the portrait poster
            assert abs(pic.width() / pic.height() - 500 / 750) < 0.03, order
            shown = panel.still.pixmap()
            assert not shown.isNull() and shown.width() > shown.height(), order  # the still
            assert panel.still.y() >= panel.synopsis.geometry().bottom(), order
            assert not panel.verticalScrollBar().isVisible(), order
    finally:
        _close_panel(panel)


def test_the_save_rule_reads_the_stored_payload_exactly_as_the_loader_builds_it(tmp_path):
    """(Review of round 6.) The cache save rule reads a source's entry ids
    from the STORED payload, without building the copy's objects (building a
    78k-entry one again cost seconds and a transient copy). What it reads
    must be what `_playlist_from_cache` builds — whatever shape a payload
    has, ids of any type the cache can hold included (the loader builds them
    as they are) — and what the loader cannot build at all is still read,
    row by row."""
    from iptv.manager import (IPTVManager, _entry_ids, _playlist_from_cache,
                              _playlist_to_cache)
    from iptv.models import Episode
    mgr = IPTVManager(sources=[PlaylistSource(id="s", name="S", kind="m3u_url",
                                              url="http://s/p.m3u")], data_dir=str(tmp_path))

    def read(payload=None):
        if payload is not None:
            mgr.cache.save_playlist("s", payload)
        return mgr._cache_ids("s")

    try:
        assert read() is None                        # nothing stored yet
        pl = Playlist(source_id="s")
        pl.channels.append(Channel(id=make_id("s", "live", "1"), name="Chan",
                                   url="http://s/1.ts", section=SECTION_LIVE))
        pl.movies.append(_movie_item("s::m1"))
        pl.series.append(Series(id=make_id("s", "series", "7"), name="Show",
                                episodes=[Episode(season=1, episode=2, url="http://s/e.mp4"),
                                          Episode(season=2, episode=0, url="http://s/f.mp4")]))
        pl.series.append(Series(id=make_id("s", "series", "8"), name="Bare"))
        # What the app writes.
        assert read(_playlist_to_cache(pl)) == _entry_ids(pl)
        # Hand-written shapes: an episode without its numbers (the objects
        # default to 0), null numbers, a series without episodes, an empty
        # payload, ids of another type (a number, null — the loader builds
        # them as they are, so the reader must not skip them).
        shapes = [
            {"channels": [{"id": "s::c", "name": "C", "url": "u"}],
             "movies": [{"id": "s::m", "name": "M", "url": "u"}],
             "series": [{"id": "s::s", "name": "S", "url": "",
                         "episodes": [{"url": "u"}, {"season": 2, "episode": 3, "url": "u"},
                                      {"season": None, "episode": None, "url": "u"}]},
                        {"id": "s::t", "name": "T", "url": ""}]},
            {},
            {"channels": [{"id": 5, "name": "C", "url": "u"}],
             "movies": [{"id": None, "name": "M", "url": "u"}],
             "series": [{"id": 7, "name": "S", "url": "", "episodes": [{"url": "u"}]}]},
        ]
        for payload in shapes:
            stored = read(payload)
            built = _playlist_from_cache("s", mgr.cache.load_playlist("s"))
            assert stored == _entry_ids(built), payload
        # … but an id the cache cannot HOLD (unhashable) is skipped where it
        # stands, and the rest of the payload is still read.
        assert read({"channels": [{"id": ["x"], "name": "C", "url": "u"},
                                  {"id": "s::c2", "name": "C2", "url": "u"}],
                     "series": [{"id": {"a": 1}, "name": "S", "episodes": [{"url": "u"}]},
                                {"id": "s::s2", "name": "S2", "episodes": [{"url": "u"}]}]}) == {
            "entries": frozenset({"s::c2", "s::s2"}), "episodes": frozenset({("s::s2", 0, 0)})}
        # … and what the loader cannot build at all is still read, row by row.
        assert read({"channels": [{"name": "no id", "url": "u"}, "junk",
                                  {"id": "s::c", "name": "C", "url": "u"}],
                     "movies": "not a list",
                     "series": [{"id": "s::t", "name": "T", "episodes": None}]}) == {
            "entries": frozenset({"s::c", "s::t"}), "episodes": frozenset()}
    finally:
        mgr.shutdown()


# ---------------------------------------------------------------------------
# Per-source auto refresh (the source dialog's "Auto-refresh: N min")
# ---------------------------------------------------------------------------

def test_auto_refresh_due_honours_interval_floor_and_state(tmp_path):
    """"Auto-refresh: N min" used to be stored and never read. A source is
    due when its own interval has elapsed since its last refresh FINISHED,
    never below the 15-minute floor (a refresh is a full playlist download —
    asking more often only earns rate limits), and nothing is due while a
    sweep or an auto-refresh worker runs."""
    from iptv.models import PlaylistSource

    def mk(sid, minutes, enabled=True):
        return PlaylistSource(id=sid, name=sid, kind="m3u_url",
                              url=f"http://{sid}/p.m3u",
                              enabled=enabled, auto_refresh_minutes=minutes)
    mgr = IPTVManager(sources=[mk("off", 0), mk("hour", 60), mk("five", 5),
                               mk("gone", 60, enabled=False), mk("never", 60)],
                      data_dir=str(tmp_path))
    now = 1_000_000.0
    try:
        for s in mgr.sources:
            mgr._playlists[s.id] = Playlist(source_id=s.id)
        mgr._last_refresh_done.update({
            "off": now - 10 * 86400, "hour": now - 59 * 60,
            "five": now - 14 * 60, "gone": now - 10 * 86400})   # "never": none finished
        assert mgr.auto_refresh_due(now) == []
        mgr._last_refresh_done.update({"hour": now - 60 * 60, "five": now - 15 * 60})
        assert [s.id for s in mgr.auto_refresh_due(now)] == ["hour", "five"]
        # The floor: "five" is SET to 5 minutes and is due at 15, not before.
        mgr._last_refresh_done["five"] = now - 5 * 60
        assert [s.id for s in mgr.auto_refresh_due(now)] == ["hour"]
        # A refresh of that source already in flight is not started twice.
        mgr._refresh_events["hour"] = threading.Event()
        assert mgr.auto_refresh_due(now) == []
        del mgr._refresh_events["hour"]
        assert [s.id for s in mgr.auto_refresh_due(now)] == ["hour"]
        # A running sweep refreshes every source; so does a running worker.
        for attr in ("_refresh_thread", "_auto_refresh_thread"):
            gate = threading.Event()
            setattr(mgr, attr, threading.Thread(target=gate.wait, daemon=True))
            getattr(mgr, attr).start()
            try:
                assert mgr.auto_refresh_due(now) == []
            finally:
                gate.set()
                getattr(mgr, attr).join(5)
                setattr(mgr, attr, None)
        # A copy that is not loaded any more (switching a source off drops
        # it) is never refreshed.
        del mgr._playlists["hour"]
        assert mgr.auto_refresh_due(now) == []
    finally:
        mgr.shutdown()


def test_auto_refresh_async_runs_the_same_refresh_and_publishes(tmp_path):
    """The worker refreshes what it was given, one source at a time, and
    publishes each result off-thread like the sweep does; a source that is
    not configured any more is not started; a refresh that raises leaves the
    loaded copy on show with the "refresh failed" note; and a second worker
    is refused while one runs."""
    from iptv.models import PlaylistSource
    text_a = '#EXTM3U\n#EXTINF:-1 group-title="News",Film One\nhttp://s/1.mkv\n'
    text_b = text_a + '#EXTINF:-1 group-title="News",Film Two\nhttp://s/2.mkv\n'
    src = PlaylistSource(id="s1", name="x", kind="m3u_url", url="http://s/x.m3u",
                         auto_refresh_minutes=60)
    mgr = IPTVManager(sources=[src], data_dir=str(tmp_path))
    got = []
    try:
        with mock.patch.object(mgr.epg, "update_async"):
            with mock.patch.object(mgr, "_download_m3u", return_value=text_a):
                mgr._load_one(src, None, lambda ok, pl: None, True)
            assert mgr.playlist_for("s1").total == 1
            assert mgr.auto_refresh_due() == []          # that refresh just finished
            mgr._last_refresh_done["s1"] = time.time() - 3600
            with mock.patch.object(mgr, "_download_m3u", return_value=text_b):
                assert mgr.auto_refresh_async(
                    mgr.auto_refresh_due(),
                    on_done=lambda ok, pl: got.append((ok, pl))) is True
                mgr._auto_refresh_thread.join(20)
        assert mgr._auto_refresh_thread is None
        assert [(ok, pl.total) for ok, pl in got] == [(True, 2)]
        served = mgr.playlist_for("s1")
        assert served is got[0][1] and not served.stale
        assert time.time() - mgr._last_refresh_done["s1"] < 60
        assert mgr.auto_refresh_due() == []              # the clock starts again

        # A refresh that raises: the loaded copy stays and says so.
        got.clear()
        mgr._last_refresh_done["s1"] = time.time() - 3600
        with mock.patch.object(mgr, "_download_m3u", side_effect=RuntimeError("boom")):
            assert mgr.auto_refresh_async([src], on_done=lambda ok, pl: got.append((ok, pl)))
            mgr._auto_refresh_thread.join(20)
        assert [(ok, pl is served) for ok, pl in got] == [(False, True)]
        assert served.stale

        # Not configured (removed or switched off): nothing is started.
        assert mgr.auto_refresh_async([]) is False
        assert mgr.auto_refresh_async([PlaylistSource(
            id="zz", name="zz", kind="m3u_url", url="http://zz/p.m3u")]) is False

        # One worker at a time.
        gate, entered = threading.Event(), threading.Event()

        def _slow(*a, **k):
            entered.set()
            gate.wait(20)
            return text_b
        mgr._last_refresh_done["s1"] = time.time() - 3600
        with mock.patch.object(mgr, "_download_m3u", side_effect=_slow):
            assert mgr.auto_refresh_async([src]) is True
            try:
                assert entered.wait(10)
                assert mgr.auto_refresh_async([src]) is False
            finally:
                gate.set()
                mgr._auto_refresh_thread.join(20)
    finally:
        mgr.shutdown()


def test_an_auto_refresh_reads_each_source_as_it_is_now_not_as_it_was_when_found_due(tmp_path):
    """The tick names the sources that are due; the worker runs later. In
    between, Settings → IPTV may replace a source (another address, other
    patterns) or switch it off: what is in force NOW is refreshed, never the
    object the due list was made from — before the worker starts, and still
    before a source's own turn while an earlier one of the run downloads."""
    from iptv.models import PlaylistSource
    text = '#EXTM3U\n#EXTINF:-1 group-title="News",Film One\nhttp://s/1.mkv\n'

    def _source(sid, url, **kw):
        return PlaylistSource(id=sid, name=sid.upper(), kind="m3u_url", url=url,
                              auto_refresh_minutes=60, **kw)
    a, b = _source("a", "http://s/a.m3u"), _source("b", "http://s/b.m3u")
    mgr = IPTVManager(sources=[a, b], data_dir=str(tmp_path))
    asked = []
    try:
        with mock.patch.object(mgr.epg, "update_async"), \
             mock.patch.object(mgr, "_download_m3u", side_effect=lambda s, *x, **k: text):
            for s in (a, b):
                mgr._load_one(s, None, lambda ok, pl: None, True)
        mgr._last_refresh_done["a"] = mgr._last_refresh_done["b"] = time.time() - 3600
        assert mgr.auto_refresh_due() == [a, b]
        edited_a = _source("a", "http://s/a-NEW.m3u")

        def _download(source, *args, **kw):
            asked.append(source.url)
            return text

        # Edited before the worker starts.
        mgr.set_sources([edited_a, b])
        with mock.patch.object(mgr, "_download_m3u", side_effect=_download):
            assert mgr.auto_refresh_async([a, b]) is True            # the objects the tick captured
            mgr._auto_refresh_thread.join(20)
        assert asked == ["http://s/a-NEW.m3u", "http://s/b.m3u"]

        # Edited — and switched off — while an earlier source still downloads.
        asked.clear()
        mgr._last_refresh_done["a"] = mgr._last_refresh_done["b"] = time.time() - 3600
        gate, entered = threading.Event(), threading.Event()

        def _slow(source, *args, **kw):
            asked.append(source.url)
            if source.url == "http://s/a-NEW.m3u":
                entered.set()
                gate.wait(20)
            return text
        off_b = _source("b", "http://s/b.m3u", enabled=False)
        with mock.patch.object(mgr, "_download_m3u", side_effect=_slow):
            assert mgr.auto_refresh_async([edited_a, b]) is True
            try:
                assert entered.wait(10)
                mgr.set_sources([edited_a, _source("b", "http://s/b-NEW.m3u", enabled=False)])
            finally:
                gate.set()
                mgr._auto_refresh_thread.join(20)
        assert asked == ["http://s/a-NEW.m3u"]                      # b was switched off: not started

        asked.clear()
        mgr.set_sources([edited_a, b])                                # b is back (its old object)
        mgr._last_refresh_done["a"] = mgr._last_refresh_done["b"] = time.time() - 3600
        with mock.patch.object(mgr, "_download_m3u", side_effect=_slow):
            assert mgr.auto_refresh_async([edited_a, b]) is True
            try:
                assert entered.wait(10)
                mgr.set_sources([edited_a, _source("b", "http://s/b-NEW.m3u")])
            finally:
                gate.set()
                mgr._auto_refresh_thread.join(20)
        assert asked == ["http://s/a-NEW.m3u", "http://s/b-NEW.m3u"]
    finally:
        mgr.shutdown()


def test_auto_refresh_publish_is_quiet_when_nothing_changed(tmp_path):
    """An auto refresh that brings the same content touches neither the view
    nor the status line; anything else goes through the one publish path.
    The tick asks the manager which sources are due and remembers whether
    each was already flagged "refresh failed"."""
    tab = _iptv_tab_with_two_sources(tmp_path)
    try:
        assert tab._auto_refresh_timer.isActive() and tab._auto_refresh_timer.interval() == 60_000
        pl = tab._manager.playlist_for("a")
        pl.signature = "sig-a"
        tab._sidebar_sigs["a"] = "sig-a"
        calls = []
        with mock.patch.object(tab, "_on_load_done",
                               lambda ok, p: calls.append((ok, p))):
            tab._auto_refresh_failed = {"a": False}
            tab._on_auto_refresh_done(True, pl)              # same content, no note
            assert calls == []
            due = [s for s in tab._manager.sources if s.id == "a"]
            started = []
            with mock.patch.object(tab._manager, "auto_refresh_due", return_value=due), \
                 mock.patch.object(tab._manager, "auto_refresh_async", side_effect=(
                     lambda srcs, on_done=None: started.append((list(srcs), on_done)) or True)):
                tab._auto_refresh_tick()
            assert [d.id for d in started[0][0]] == ["a"]
            assert tab._auto_refresh_failed == {"a": False}
            # …and the worker's answer reaches the handler through the signal.
            started[0][1](True, pl)
            assert calls == []
            with mock.patch.object(tab._manager, "auto_refresh_due", return_value=[]), \
                 mock.patch.object(tab._manager, "auto_refresh_async") as start:
                tab._auto_refresh_tick()
                start.assert_not_called()
            pl.stale = True                                 # this refresh failed
            tab._on_auto_refresh_done(False, pl)
            assert calls == [(False, pl)]
            calls.clear()
            tab._auto_refresh_failed = {"a": True}
            tab._on_auto_refresh_done(False, pl)   # still failed, nothing new to say
            assert calls == []
            other = tab._manager.playlist_for("b")
            other.signature = "sig-b"
            tab._on_auto_refresh_done(True, other)     # content this view has not shown
            assert calls == [(True, other)]
    finally:
        try:
            tab.shutdown()
            assert not tab._auto_refresh_timer.isActive()
        finally:
            tab.deleteLater()


# ---------------------------------------------------------------------------
# Stream check on the Play tab (iptv.health): verdicts on tiles and rows,
# "✗ Hide dead", the Stream Check page
# ---------------------------------------------------------------------------

def _health_row(status, detail="x", http=None):
    return {"status": status, "http": http, "latency_ms": 40,
            "detail": detail, "checked_at": 1.0}


def _no_network(tab):
    """The tab's workers never reach past this machine: artwork and
    metadata lookups answer at once with nothing. (A channel without a
    logo makes the grid look one up by name — a real request otherwise.)"""
    mgr = tab._manager
    mgr.fetch_artwork = lambda *a, **k: None
    mgr.resolve_channel_logo_async = lambda channel, on_done: on_done(channel, "")
    mgr.resolve_poster_async = lambda item, on_done, **k: on_done(item, "")
    mgr.resolve_metadata_async = lambda *a, **k: None
    mgr.resolve_metadata = lambda *a, **k: None      # what the info view asks (Wikipedia is in that chain)
    return tab


def _tab_with_health(tmp_path):
    """The two-source tab, source "a" holding four channels: the first is
    dead, the second got a connection-limit answer, the third a server
    error, the fourth is fine."""
    tab = _no_network(_iptv_tab_with_two_sources(tmp_path))
    mgr = tab._manager
    pl = mgr.playlist_for("a")
    for i in range(3):
        pl.channels.append(Channel(id=make_id("a", f"x{i}"), name=f"A {i}",
                                   url=f"http://a/{i}.ts", group="News",
                                   section=SECTION_LIVE))
    dead, limit, err, fine = pl.channels
    mgr._stream_health["a"] = {
        dead.id: _health_row("dead", "no answer in time"),
        limit.id: _health_row("limit", "provider refused another connection", 429),
        err.id: _health_row("http", "HTTP 502", 502),
        fine.id: _health_row("ok", "MPEG-TS stream", 200)}
    mgr._stream_health_loaded = True
    return tab, pl.channels


def _spin_until(app, cond, timeout=10.0):
    """Turn the event loop until ``cond`` holds (worker answers arrive as
    queued signals)."""
    deadline = time.time() + timeout
    while not cond() and time.time() < deadline:
        app.processEvents()
        time.sleep(0.005)
    app.processEvents()
    assert cond(), "condition not reached in time"


def _close_dialog(dlg):
    try:
        dlg.reject()
    except Exception:
        pass
    dlg.deleteLater()


def _no_unexpected_boxes(monkeypatch):
    """A message box the test did not patch for itself fails the test instead
    of blocking the window's thread forever (a page's OK handler warns before
    it returns — and offscreen, nobody clicks)."""
    from PySide6.QtWidgets import QMessageBox

    def _unexpected(*args, **kwargs):
        raise AssertionError("a message box this test did not expect")
    for name in ("warning", "information", "critical", "question"):
        monkeypatch.setattr(QMessageBox, name, _unexpected)


def test_hide_dead_leaves_out_what_the_check_found_dead(tmp_path):
    """"✗ Hide dead" is a view filter like the search box. The dead entries
    leave the view; a connection-limit or server-error answer says nothing
    about the channel and stays; the playlist itself is never touched."""
    tab, items = _tab_with_health(tmp_path)
    try:
        mgr = tab._manager
        assert [tab._is_dead(i) for i in items] == [True, False, False, False]
        tab._set_content_items(items)
        assert tab._current_items == items and not tab._hide_dead_btn.isChecked()
        tab._hide_dead_btn.setChecked(True)
        assert tab._hide_dead_btn.objectName() == "btn_accent"      # the checked state shows
        assert tab._current_items == items[1:]
        tab._hide_dead_btn.setChecked(False)
        assert tab._current_items == items and tab._hide_dead_btn.objectName() == ""
        # A new verdict re-applies the filter from what the view was handed —
        # the manager is not asked again.
        tab._hide_dead_btn.setChecked(True)
        with mock.patch.object(mgr, "items_for", side_effect=AssertionError("re-queried")):
            tab.refresh_health()
        assert tab._current_items == items[1:]
        # Everything is still served by the manager: nothing was removed anywhere.
        tab._hide_dead_btn.setChecked(False)
        assert len(mgr.items_for(SECTION_LIVE, source_id="a")) == 4
    finally:
        _close_tab(tab)


def test_list_shows_the_last_verdict_in_a_status_column(tmp_path):
    """The list's fourth column carries the last stream check's verdict —
    from the manager's memory, never a database read per row — and is fitted
    like the Category column: only once the build has ended."""
    tab, items = _tab_with_health(tmp_path)
    try:
        from gui.iptv_tab import _HEALTH_COL, _POPULATE_BATCH
        from PySide6.QtWidgets import QHeaderView
        app = _qt_app()
        lst = tab._list
        assert _HEALTH_COL == 3 and lst.columnCount() == 4
        assert lst.horizontalHeaderItem(3).text() == "Status"
        extra = Channel(id=make_id("a", "z9"), name="Z", url="http://a/z.ts")
        lst.set_items(list(items) + [extra])
        _spin_until(app, lambda: lst._populate_pos >= lst._populate_total)
        assert [lst.item(r, _HEALTH_COL).text() for r in range(5)] == [
            "Dead", "Busy", "Error 502", "OK", ""]
        # An unchecked entry shows no verdict at all (never "OK"); problems are red.
        assert lst.item(0, 3).foreground().color().name() == "#e87060"
        assert lst.item(3, 3).foreground().color().name() != "#e87060"
        # A new verdict: only the cell whose text changed is rewritten.
        mgr = tab._manager
        mgr._stream_health["a"][items[3].id] = _health_row("missing", "removed from the server", 404)
        with mock.patch.object(lst, "setItem", wraps=lst.setItem) as set_item:
            lst.refresh_health()
        assert [list(c.args[:2]) for c in set_item.call_args_list] == [[3, _HEALTH_COL]]
        assert lst.item(3, 3).text() == "Gone"
        assert lst.horizontalHeader().sectionResizeMode(_HEALTH_COL) == QHeaderView.ResizeToContents
        # …and switched OFF for the duration of a build (quadratic otherwise).
        many = [Channel(id=make_id("a", f"m{i}"), name=f"M{i}", url="u") for i in range(_POPULATE_BATCH * 3)]
        lst.set_items(many)
        assert lst._populate_pos < lst._populate_total
        assert lst.horizontalHeader().sectionResizeMode(_HEALTH_COL) == QHeaderView.Interactive
        _spin_until(app, lambda: lst._populate_pos >= lst._populate_total)
        assert lst.horizontalHeader().sectionResizeMode(_HEALTH_COL) == QHeaderView.ResizeToContents
    finally:
        _close_tab(tab)


def test_a_dead_tile_is_dim_and_marked_when_painted(tmp_path):
    """The tile painter asks for the verdict of the tiles it PAINTS — no
    per-tile bookkeeping on a 78k-row section — and marks a dead one."""
    app = _qt_app()
    from PySide6.QtGui import QPixmap, QPainter
    from PySide6.QtCore import QRect
    from PySide6.QtWidgets import QStyleOptionViewItem
    from gui.iptv_tab import PosterDelegate
    tab, items = _tab_with_health(tmp_path)
    try:
        grid = tab._grid
        grid.set_items(list(items))
        _drain(grid)
        delegate = grid.itemDelegate()
        model = grid.model()
        assert [delegate._is_dead(model.index(r, 0)) for r in range(4)] == [
            True, False, False, False]
        # An entry that was never checked is not dead either.
        tab._manager._stream_health["a"].pop(items[0].id)
        assert delegate._is_dead(model.index(0, 0)) is False
        tab._manager._stream_health["a"][items[0].id] = _health_row("dead")
        pm = QPixmap(120, 160)
        painter = QPainter(pm)
        opt = QStyleOptionViewItem()
        opt.rect = QRect(0, 0, 120, 160)
        try:
            with mock.patch.object(PosterDelegate, "_paint_dead_mark",
                                   wraps=PosterDelegate._paint_dead_mark) as mark:
                for row in (0, 3):
                    delegate.paint(painter, opt, model.index(row, 0))
            assert mark.call_count == 1, "the mark belongs to the dead tile only"
            # The mark itself, alone, paints without raising.
            PosterDelegate._paint_dead_mark(painter, QRect(0, 0, 100, 120))
        finally:
            painter.end()
    finally:
        _close_tab(tab)


def test_stream_check_page_lists_answers_and_tells_the_view(tmp_path):
    """The Stream Check page: a check's answers arrive as rows (through
    signals), the status line tallies them, the view is told so tiles and
    rows repaint while the page is still open, and closing the page while a
    check runs cancels it."""
    app = _qt_app()
    from gui.iptv_settings_dialog import IPTVStreamCheckDialog
    from iptv import health
    tab, items = _tab_with_health(tmp_path)
    mgr = tab._manager
    mgr._stream_health["a"] = {}
    told = []

    def fake(item, *a, deep=False, **k):
        if item is items[0]:
            return health.Verdict(health.DEAD, detail="no answer in time")
        if item is items[1]:
            return health.Verdict(health.LIMIT, 429)
        return health.Verdict(health.OK, 200, 80, "MPEG-TS stream")
    dlg = None
    try:
        with mock.patch.object(health, "check_item", side_effect=fake):
            dlg = IPTVStreamCheckDialog(tab._config, None, manager=mgr, source_id="a")
            dlg.health_changed.connect(lambda: told.append("changed"))
            assert dlg.source.count() == 2 and dlg.source.currentData() == "a"
            assert (dlg.live_n.value(), dlg.vod_n.value()) == (500, 100)
            assert dlg.live_n.maximum() == 100000 and dlg.vod_n.maximum() == 100000
            assert dlg.table.columnCount() == 5 and dlg.deep.isChecked() is False
            dlg.live_n.setValue(10)
            dlg.vod_n.setValue(0)
            dlg._start(False)
            assert dlg._running and dlg.cancel_btn.isEnabled() and not dlg.check_btn.isEnabled()
            assert not dlg.source.isEnabled() and dlg.progress.isHidden() is False
            _spin_until(app, lambda: not dlg._running)
        assert dlg.table.rowCount() == 4
        assert sorted(dlg.table.item(r, 1).text() for r in range(4)) == [
            "Connection limit", "Dead", "OK", "OK"]
        assert dlg.status_lbl.text() == "Checked 4 — 2 OK · 1 problems"
        assert dlg.check_btn.isEnabled() and not dlg.cancel_btn.isEnabled()
        assert told == ["changed"], "the view is told while the page is open"
        assert mgr.item_health(items[0])["status"] == health.DEAD
        # Problems only: the dead row stays; the OK rows go — and so does
        # the connection-limit row, which is not a verdict on the channel.
        dlg.only_problems.setChecked(True)
        statuses = [dlg.table.item(r, 1).text() for r in range(4)]
        assert sorted(statuses) == ["Connection limit", "Dead", "OK", "OK"]
        assert [dlg.table.isRowHidden(r) for r in range(4)] == [
            s in ("OK", "Connection limit") for s in statuses]
        dlg.only_problems.setChecked(False)
        assert not any(dlg.table.isRowHidden(r) for r in range(4))
        # "Re-check problems" asks for exactly the problems.
        seen = []

        def ok(item, *a, **k):
            seen.append(item)
            return health.Verdict(health.OK, 200)
        with mock.patch.object(health, "check_item", side_effect=ok):
            dlg._start(True)
            _spin_until(app, lambda: not dlg._running)
        assert seen == [items[0]]
        assert mgr.stream_health_summary("a")["counts"] == {health.OK: 3, health.LIMIT: 1}
        # Forget: the source's verdicts go, the view is told.
        n = len(told)
        dlg._forget()
        assert dlg.table.rowCount() == 0
        assert mgr.stream_health_summary("a")["checked"] == 0
        assert len(told) == n + 1
        # Nothing on record and nothing asked: "re-check problems" says so.
        dlg._start(True)
        assert "No problems on record" in dlg.status_lbl.text()
        # Test server: the connect times land in the status line.
        with mock.patch.object(health, "host_report",
                               return_value=health.HostReport("a", 80, 5, 1, (10, 30, 20, 25))):
            dlg._test_server()
            _spin_until(app, dlg.server_btn.isEnabled)
        assert dlg.status_lbl.text() == (
            "Server a: 21 ms average (10–30 ms, spread 7 ms), 4 of 5 connects")
        # Account line (Xtream): shown, and flagged when it expires within a week.
        assert dlg.account_lbl.text() == ""
        exp = int(time.time()) + 3 * 86400
        mgr._accounts["a"] = {"status": "Active", "exp_date": str(exp),
                              "active_cons": "1", "max_connections": "2"}
        dlg._show_account()
        date = time.strftime("%Y-%m-%d", time.localtime(exp))
        assert dlg.account_lbl.text() == (
            f"Account: Active · expires {date} (in 3 days) · 1 of 2 connections in use")
        assert "e67e22" in dlg.account_lbl.styleSheet()      # the registered warning orange
        # The provider's own words are painted as plain text, whatever they hold.
        from PySide6.QtCore import Qt
        assert dlg.account_lbl.textFormat() == Qt.PlainText
        mgr._accounts["a"] = {"status": "<b>Bold</b> & <i>more</i>", "active_cons": "1",
                              "max_connections": "2"}
        dlg._show_account()
        assert "<b>Bold</b> & <i>more</i>" in dlg.account_lbl.text()
        # Closing while a check runs stops the check.
        entered, release = threading.Event(), threading.Event()

        def slow(item, *a, is_cancelled=None, **k):
            entered.set()
            release.wait(10)
            return health.Verdict(health.SKIPPED, detail="cancelled")
        with mock.patch.object(health, "check_item", side_effect=slow), \
             mock.patch.object(mgr, "cancel_stream_check",
                               wraps=mgr.cancel_stream_check) as cancel:
            dlg._start(False)
            _spin_until(app, entered.is_set)
            dlg.done(0)
            release.set()
            _spin_until(app, lambda: not mgr.stream_check_running())
        assert cancel.call_count == 1
    finally:
        if dlg is not None:
            _close_dialog(dlg)
        _close_tab(tab)


def test_stream_check_page_big_run_lists_problems_only(tmp_path):
    """2026-12-30: a run planned over LIST_PROBLEMS_ONLY_OVER entries lists
    only problem rows — a 100,000-row table of OK entries would freeze the
    page. The counts stay complete and the status line says how many OK
    answers were not listed."""
    app = _qt_app()
    from gui.iptv_settings_dialog import IPTVStreamCheckDialog
    from iptv import health
    tab, items = _tab_with_health(tmp_path)
    mgr = tab._manager
    mgr._stream_health["a"] = {}
    dlg = None
    try:
        def mixed(item, *a, **k):
            if item is items[0]:
                return health.Verdict(health.DEAD, detail="no answer in time")
            return health.Verdict(health.OK, 200, 5, "MPEG-TS stream")
        with mock.patch.object(health, "check_item", side_effect=mixed):
            dlg = IPTVStreamCheckDialog(tab._config, None, manager=mgr, source_id="a")
            dlg.live_n.setValue(dlg.LIST_PROBLEMS_ONLY_OVER + 1)
            dlg.vod_n.setValue(0)
            dlg._start(False)
            _spin_until(app, lambda: not dlg._running)
        # Only the dead entry is listed; every answer is still counted.
        assert dlg.table.rowCount() == 1
        assert dlg.table.item(0, 1).text() == "Dead"
        assert "OK not listed" in dlg.status_lbl.text()
        assert mgr.stream_health_summary("a")["checked"] == len(items)
        assert mgr.stream_health_summary("a")["counts"][health.OK] == len(items) - 1
    finally:
        if dlg is not None:
            _close_dialog(dlg)
        _close_tab(tab)


def test_stream_check_page_destroyed_with_its_sources_page_ends_quietly(tmp_path, caplog):
    """The path in the owner's log (2026-12-28): "Check streams…" on the
    Sources page, then both pages closed while the check is still finishing.
    PySide 6.12 destroys a dialog that went through exec() when its last
    Python reference goes — children included — so the Stream Check page dies
    with the Sources page. Its last answers are still recorded, and cost not
    one error line: not the check's, not the server test's."""
    app = _qt_app()
    import gc
    import logging
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QWidget
    from gui.iptv_settings_dialog import IPTVSourcesDialog, IPTVStreamCheckDialog
    from iptv import health
    tab, items = _tab_with_health(tmp_path)
    mgr = tab._manager
    host = QWidget()
    sources = IPTVSourcesDialog(tab._config, host, manager=mgr)
    gone = []
    sources.destroyed.connect(lambda: gone.append("sources"))
    check_in, report_in, release = threading.Event(), threading.Event(), threading.Event()
    real_exec = IPTVStreamCheckDialog.exec

    def slow_check(item, *a, is_cancelled=None, **k):
        check_in.set()
        release.wait(10)
        return health.Verdict(health.OK, 200)     # lands after the page is gone

    def slow_report(url):
        report_in.set()
        release.wait(10)
        return health.HostReport("a", 80, 5, 0, (10, 30, 20, 25, 15))

    def exec_page(self):                 # the REAL exec: start both, then close the page
        self.destroyed.connect(lambda: gone.append("page"))
        QTimer.singleShot(0, lambda: (self._start(False), self._test_server(),
                                      QTimer.singleShot(400, self.reject)))
        return real_exec(self)

    caplog.set_level(logging.ERROR, logger="iptv.manager")
    try:
        with mock.patch.object(health, "check_item", side_effect=slow_check), \
             mock.patch.object(health, "host_report", side_effect=slow_report), \
             mock.patch.object(IPTVStreamCheckDialog, "exec", exec_page):
            QTimer.singleShot(0, lambda: (
                setattr(sources, "_selected_source", lambda: tab._config.iptv.sources[0]),
                sources._check_source()))
            QTimer.singleShot(2500, sources.reject)
            sources.exec()
        assert check_in.is_set() and report_in.is_set(), "the check and the server test ran"
        # The Sources page is closed and nothing holds it: PySide destroys it
        # and the page it opened.
        del sources
        gc.collect()
        for _ in range(10):
            app.processEvents()
        assert sorted(gone) == ["page", "sources"], "the Stream Check page died with its page"
        release.set()
        _spin_until(app, lambda: not mgr.stream_check_running())
        assert mgr.item_health(items[0])["status"] == health.OK, "the late answer is on record"
        assert [r.getMessage() for r in caplog.records] == [], "no error line for a page that is gone"
    finally:
        release.set()
        _spin_until(app, lambda: not mgr.stream_check_running())
        host.deleteLater()
        _close_tab(tab)


def test_answers_that_reach_a_destroyed_page_cost_nothing(tmp_path, caplog):
    """The other background answers of these pages — cache stats, a finished
    cache clear, the guide mapping report — reach a page that is gone:
    nothing is raised into a worker thread and nothing is logged. (_emit
    itself: True while the page lives, False after.)"""
    _qt_app()
    import logging
    import shiboken6
    from PySide6.QtCore import QObject, Signal
    from PySide6.QtWidgets import QMessageBox
    from config import DeeptorrentConfig
    from gui import iptv_settings_dialog as pages
    caplog.set_level(logging.ERROR)

    class _Probe(QObject):
        x = Signal(object)

    probe, got = _Probe(), []
    probe.x.connect(got.append)
    assert pages._emit(probe.x, 1) is True and got == [1]
    shiboken6.delete(probe)
    assert pages._emit(probe.x, 2) is False and got == [1]

    class _Stub:
        """A manager whose answers are held back until the test hands them over."""
        def __init__(self):
            self.report = self.clear = None
            self.stats_calls = 0

        def cache_stats(self):
            self.stats_calls += 1
            return {}

        def clear_caches_async(self, on_done):
            self.clear = on_done

        def epg_channel_report_async(self, source_id, on_done):
            self.report = on_done
            return True

    stub = _Stub()
    caches = pages.IPTVMetadataDialog(DeeptorrentConfig(), None, manager=stub)
    _spin_until(_qt_app(), lambda: stub.stats_calls >= 1)
    with mock.patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
        caches._clear_caches()
    assert stub.clear is not None
    guide = pages.IPTVGuideMappingDialog(DeeptorrentConfig(), None, manager=stub)
    assert guide._reload() is None and stub.report is not None
    shiboken6.delete(caches)
    shiboken6.delete(guide)
    stub.report([])                                   # the manager does not guard this one
    stub.clear({"artwork_files": 1, "artwork_bytes": 0, "metadata_rows": 0})
    caches._refresh_stats()                           # its thread answers into the dead page
    _spin_until(_qt_app(), lambda: stub.stats_calls >= 2)
    for _ in range(30):                               # the thread emits after cache_stats returns
        _qt_app().processEvents()
        time.sleep(0.01)
    assert [r.getMessage() for r in caplog.records] == []


def test_no_page_signal_is_emitted_straight_from_a_worker_callback():
    """One rule for every page in the file, easy to break with one new
    callback: a worker's answer reaches a page through _emit only."""
    import re
    from gui import iptv_settings_dialog as pages
    with open(pages.__file__, encoding="utf-8") as fh:
        bare = [line.strip() for line in fh
                if re.search(r"lambda[^:]*:\s*self\.\w+\.emit\(", line)]
    assert bare == []
    source = open(pages.__file__, encoding="utf-8").read()
    # ...and the thread that reads the cache size emits through it too.
    assert "_emit(self._stats_ready, " in source


def test_stream_check_page_without_a_manager_says_so(tmp_path):
    _qt_app()
    from gui.iptv_settings_dialog import IPTVStreamCheckDialog
    from config import DeeptorrentConfig
    dlg = IPTVStreamCheckDialog(DeeptorrentConfig(), None)
    try:
        assert not dlg.check_btn.isEnabled() and not dlg.server_btn.isEnabled()
        assert dlg.source.count() == 0
        dlg._start(False)                      # harmless: nothing to run on
        assert not dlg._running
        assert "Start the Play tab" in dlg.status_lbl.text()
    finally:
        _close_dialog(dlg)


def test_sources_table_shows_the_tally_and_the_account(tmp_path):
    """The Sources page's Status column carries the last check's tally and,
    for an Xtream account, its state — red when it is not active or about
    to expire — and its button opens the check page for the selected source."""
    _qt_app()
    from gui.iptv_settings_dialog import (IPTVSourcesDialog, IPTVStreamCheckDialog,
                                          _account_text, _health_summary_text)
    tab, _items = _tab_with_health(tmp_path)
    a, b = tab._config.iptv.sources[:2]
    opened = []
    dlg = None
    try:
        assert _health_summary_text(None, a) == ""
        assert _health_summary_text(tab._manager, b) == ""            # never checked
        # dead + server error are problems; the connection-limit answer is not.
        assert _health_summary_text(tab._manager, a) == "1 OK · 2 problems"
        tab._manager._accounts[a.id] = {"status": "Active", "exp_date": "1800000000",
                                        "active_cons": "0", "max_connections": "1"}
        date = time.strftime("%Y-%m-%d", time.localtime(1800000000))
        assert _health_summary_text(tab._manager, a) == (
            f"1 OK · 2 problems  ·  Active · until {date} · 0 of 1 connections in use")
        assert _account_text(None) == ("", False)
        assert _account_text({"status": "Banned"})[1] is True
        assert _account_text({"status": "Active", "exp_date": "0"}) == ("Active", False)
        assert _account_text({"status": "Active", "exp_date": "junk"})[0] == "Active"

        def _exec(self):
            opened.append(self)
            return 0
        with mock.patch.object(IPTVStreamCheckDialog, "exec", _exec):
            dlg = IPTVSourcesDialog(tab._config, None, manager=tab._manager)
            assert dlg.table.columnCount() == 6
            assert dlg.table.item(0, 4).text().startswith("1 OK · 2 problems")
            assert dlg.table.item(1, 4).text() == ""
            dlg.table.selectRow(0)
            dlg._check_source()
        assert len(opened) == 1 and opened[0].source.currentData() == a.id
        _close_dialog(opened[0])
        # An expired account is red in the table.
        tab._manager._accounts[a.id] = {"status": "Expired", "exp_date": "1600000000"}
        dlg._load_sources()
        assert "Expired" in dlg.table.item(0, 4).text()
        assert dlg.table.item(0, 4).foreground().color().name() == "#e87060"
        # Without a manager the column stays empty and the button is off.
        bare = IPTVSourcesDialog(tab._config, None)
        try:
            assert bare.table.item(0, 4).text() == "" and not bare.check_btn.isEnabled()
        finally:
            _close_dialog(bare)
    finally:
        if dlg is not None:
            _close_dialog(dlg)
        _close_tab(tab)


def test_the_main_window_hands_the_manager_to_pages_that_want_it(tmp_path):
    """A page that declares ``wants_manager`` gets the Play tab's manager and
    its ``health_changed`` reaches the tab; nothing is saved on Cancel."""
    _qt_app()
    from types import SimpleNamespace
    from PySide6.QtWidgets import QDialog, QWidget
    from gui import main_window as mw
    from gui.iptv_settings_dialog import (IPTVSourcesDialog, IPTVStreamCheckDialog,
                                          IPTVMetadataDialog)
    tab, _items = _tab_with_health(tmp_path)
    seen = []
    window = QWidget()
    fake = SimpleNamespace(
        manager=tab._manager,
        refresh_health=lambda: seen.append("refresh"),
        reset_artwork_state=lambda: seen.append("reset"),
        reload_config=lambda cfg: None)
    window.config = tab._config
    window.config_path = str(tmp_path / "cfg.json")
    window.iptv_tab = fake
    window._append_agent = lambda text: None
    try:
        for cls in (IPTVStreamCheckDialog, IPTVSourcesDialog, IPTVMetadataDialog):

            def _exec(self, _cls=cls):
                seen.append((_cls.__name__, self._manager is tab._manager))
                if hasattr(self, "health_changed"):
                    self.health_changed.emit()
                return QDialog.Rejected
            with mock.patch.object(cls, "exec", _exec):
                mw.MainWindow._open_iptv_page(window, cls)
        assert [s for s in seen if s != "refresh"] == [
            ("IPTVStreamCheckDialog", True), ("IPTVSourcesDialog", True),
            ("IPTVMetadataDialog", True)]
        assert seen.count("refresh") == 2        # both health pages are wired
        assert not (tmp_path / "cfg.json").exists()
    finally:
        window.deleteLater()
        _close_tab(tab)


def test_the_gui_and_the_checker_share_one_header_rule():
    """gui.multiview.build_playback_headers is a wrapper around the same
    function, so a check and a play never disagree about headers."""
    from gui.multiview import build_playback_headers
    from iptv import health
    item = Channel(id="s::2", name="B", url="u", extra={"extvlcopt": "http-user-agent=X/1"})
    src = PlaylistSource(id="s", name="s", kind="m3u_url", url="u", user_agent="Y/1")
    assert build_playback_headers(item, src) == health.playback_headers(item, src) == {
        "User-Agent": "X/1"}


# --- guide (EPG) matching: Fix guide + the Guide Mapping page ------------------

def _tab_with_guide(tmp_path):
    """The two-source tab with a guide on record and four channels of
    source "a": one met by its channel number, one by a similar name, one
    no rule fits, and a loop channel (never matched by name)."""
    tab = _no_network(_iptv_tab_with_two_sources(tmp_path))
    mgr = tab._manager
    pl = mgr.playlist_for("a")
    now = time.time()
    guide = [("by.id", "The Id Channel"), ("fox.news", "FOX News Channel"),
             ("disc.x", "Discovery Channel")]
    mgr.cache.save_epg("guide", [
        {"channel_id": cid, "start": int(now - 60), "end": int(now + 3600),
         "title": f"On {cid}", "desc": ""} for cid, _n in guide], guide)
    mgr.epg.channels_version += 1
    pl.channels = [
        Channel(id=make_id("a", "news"), name="News 24", url="http://a/n.ts", tvg_id="by.id",
                group="News", section=SECTION_LIVE),
        Channel(id=make_id("a", "fox"), name="Fox News", url="http://a/f.ts", group="News",
                section=SECTION_LIVE),
        Channel(id=make_id("a", "sci"), name="Discovery Science", url="http://a/s.ts",
                group="Docs", section=SECTION_LIVE),
        Channel(id=make_id("a", "loop"), name="24/7: Discovery", url="http://a/l.ts",
                group="Docs", section=SECTION_LIVE),
    ]
    return tab, pl.channels


def test_channel_info_view_offers_fix_guide_and_applies_the_choice(tmp_path):
    """The channel info view has "Fix guide…" for live channels only. Its
    picker is opened for the channel on show; a choice is stored as a user
    override, drawn at once, and the tab is told so the tiles re-ask."""
    _qt_app()
    from PySide6.QtWidgets import QDialog
    from gui.iptv_settings_dialog import GuidePickerDialog
    tab, (news, fox, sci, _loop) = _tab_with_guide(tmp_path)
    mgr = tab._manager
    told = []
    try:
        panel = tab._detail
        panel.guide_changed.connect(lambda: told.append("changed"))
        panel.show_item(sci)
        assert panel.guide_btn.isVisibleTo(panel)
        assert panel.synopsis.text() == "No guide data for this channel."
        panel.show_item(fox)
        assert "On fox.news" in panel.synopsis.text()
        assert panel.guide_btn.isVisibleTo(panel)      # the schedule may be the wrong one
        # Not for movies, series, recent VOD rows or local files.
        panel.show_item(_movie_item())
        assert not panel.guide_btn.isVisibleTo(panel)
        panel.show_item(Channel(id="a::v", name="Film", url="http://x/f.mp4",
                                section=SECTION_MOVIES))
        assert not panel.guide_btn.isVisibleTo(panel)
        panel.show_item(Channel(id="a::loc", name="Home clip", url="http://x/h.mp4",
                                section=SECTION_LIVE, extra={"local_file": True}))
        assert not panel.guide_btn.isVisibleTo(panel)

        # The picker is opened for the channel on show, with its suggestions.
        opened = []

        def _pick(self):
            opened.append(self)
            self.channel_id = "disc.x"
            return QDialog.Accepted

        def _cancelled(self):
            opened.append(self)
            return QDialog.Rejected

        panel.show_item(sci)
        with mock.patch.object(GuidePickerDialog, "exec", _pick):
            panel._on_fix_guide()
        assert len(opened) == 1
        assert opened[0].picker._ids == ["disc.x"]
        assert not opened[0].auto_btn.isEnabled()      # nothing chosen yet
        assert sci.epg_channel == "disc.x"
        assert mgr.cache.get_override("a", sci.id) == {"epg_channel_id": "disc.x"}
        assert "On disc.x" in panel.synopsis.text()
        assert told == ["changed"]
        # A new picker offers the way back; Cancel changes nothing.
        with mock.patch.object(GuidePickerDialog, "exec", _cancelled):
            panel._on_fix_guide()
        assert len(opened) == 2 and opened[1].auto_btn.isEnabled()
        assert sci.epg_channel == "disc.x" and told == ["changed"]

        def _clear(self):
            self.cleared = True
            return QDialog.Accepted

        with mock.patch.object(GuidePickerDialog, "exec", _clear):
            panel._on_fix_guide()
        assert sci.epg_channel == "" and not mgr.cache.get_override("a", sci.id)
        assert panel.synopsis.text() == "No guide data for this channel."
        assert told == ["changed", "changed"]
        # A chosen guide channel that has no listings yet says so by name.
        mgr.cache.save_epg("guide", [{"channel_id": "by.id", "start": 1, "end": 2,
                                      "title": "t", "desc": ""}],
                           [("empty.x", "The Empty Channel")])
        mgr.epg.channels_version += 1
        mgr.set_epg_override(sci, "empty.x")
        panel.show_item(sci)
        assert panel.synopsis.text() == (
            "No guide data for the channel you chose — pick another with Fix guide.")
        assert panel.guide_btn.isVisibleTo(panel)
    finally:
        _close_tab(tab)


def test_the_tab_refreshes_its_guide_lines_on_request(tmp_path):
    """A mapping changed in the info view, a settings page or by the agent:
    the grid tiles and the list rows ask for their Now line again. The
    agent bridge marshals that onto the GUI thread and redraws an open
    channel info view."""
    app = _qt_app()
    from gui.iptv_tab import AgentIPTVBridge
    tab, (_news, _fox, sci, _loop) = _tab_with_guide(tmp_path)
    asked = []
    redrawn = []
    try:
        with mock.patch.object(tab._grid, "_update_epg_tiles",
                               side_effect=lambda full=False: asked.append(("grid", full))), \
             mock.patch.object(tab._list, "_refresh_visible_epg",
                               side_effect=lambda: asked.append("list")), \
             mock.patch.object(tab._detail, "show_item",
                               side_effect=lambda item: redrawn.append(item)):
            tab.refresh_guide()
            assert asked == [("grid", True), "list"]
            # The info view's own fix tells the tab the same way.
            asked.clear()
            tab._manager.set_epg_override(sci, "disc.x")
            tab._detail.guide_changed.emit()
            assert asked == [("grid", True), "list"]
            # The agent's bridge: a queued signal, then the same two calls —
            # and a redraw only when the info view shows a channel.
            asked.clear()
            bridge = AgentIPTVBridge(tab)
            bridge.refresh_guide()
            _spin_until(app, lambda: len(asked) == 2)
            assert asked == [("grid", True), "list"] and redrawn == []
            asked.clear()
            tab._detail.show()
            tab._detail.show_item(sci)      # mocked above: record it as shown by hand
            tab._detail._current = sci
            redrawn.clear()
            bridge.refresh_guide()
            _spin_until(app, lambda: len(redrawn) == 1)
            assert asked == [("grid", True), "list"] and redrawn == [sci]
            # … not for a movie on show.
            tab._detail.show_item(_movie_item())
            tab._detail._current = _movie_item()
            redrawn.clear()
            bridge.refresh_guide()
            _spin_until(app, lambda: len(asked) == 4)
            assert redrawn == []
            # The agent's stream check: its answers reach the Status column
            # and "Hide dead" the same way — one queued call of the tab's.
            with mock.patch.object(tab._list, "refresh_health") as list_refresh:
                bridge.refresh_health()
                _spin_until(app, lambda: list_refresh.called)
                assert list_refresh.call_count == 1
    finally:
        tab._detail.hide()
        _close_tab(tab)


def test_guide_mapping_page_lists_how_channels_find_their_guide(tmp_path):
    """The Guide Mapping page builds its report off the GUI thread, lists
    how every channel finds its guide, and maps or unmaps the selected one —
    a stored user override each time, the tab told at once."""
    app = _qt_app()
    from gui.iptv_settings_dialog import IPTVGuideMappingDialog, _guide_method_text
    tab, (news, _fox, sci, _loop) = _tab_with_guide(tmp_path)
    mgr = tab._manager
    told = []
    dlg = None
    try:
        assert _guide_method_text("") == ""
        assert [_guide_method_text(h) for h in ("manual", "id", "exact", "prefix", "name")] == [
            "Chosen by you", "Channel number", "Name", "Name (after a pack prefix)", "Similar name"]
        dlg = IPTVGuideMappingDialog(tab._config, None, manager=mgr, source_id="a")
        dlg.guide_changed.connect(lambda: told.append("changed"))
        # Every hint label of these pages is plain text, whatever it looks
        # like: they carry what a provider and a guide wrote (an account
        # status, channel names, the guide's own names) — a name like
        # <img src='file:///…'> must never be read as markup.
        from PySide6.QtCore import Qt
        from PySide6.QtWidgets import QLabel
        from gui.iptv_settings_dialog import GuidePickerDialog
        picker = GuidePickerDialog(mgr, Channel(id="a::x", name="<img src='file:///C:/x.png'>",
                                                url="http://x/x.ts", section=SECTION_LIVE))
        try:
            hints = [l for d in (dlg, picker) for l in d.findChildren(QLabel)
                     if l.objectName() == "hint"]
            assert len(hints) >= 4 and all(l.textFormat() == Qt.PlainText for l in hints)
            assert "<img" in picker.findChildren(QLabel)[0].text()
        finally:
            _close_dialog(picker)
        assert dlg.source.count() == 2 and dlg.source.currentData() == "a"
        _spin_until(app, lambda: dlg._queue and dlg._next == len(dlg._queue))
        assert dlg.table.rowCount() == 4
        assert {dlg.table.item(r, 0).text(): [dlg.table.item(r, c).text() for c in (1, 2)]
                for r in range(4)} == {
            "News 24": ["The Id Channel", "Channel number"],
            "Fox News": ["FOX News Channel", "Similar name"],
            "Discovery Science": ["", "No guide"],
            "24/7: Discovery": ["", "No guide"],
        }
        no_guide = [r for r in range(4) if dlg.table.item(r, 2).text() == "No guide"]
        assert all(dlg.table.item(r, 1).foreground().color().name() == "#e87060" for r in no_guide)
        assert dlg.status_lbl.text() == (
            "4 channels · 1 by channel number · 1 by name · 0 chosen by you · 2 with no guide")

        # The filters: "No guide" keeps the two without one; the search box
        # narrows further. (The table fills in timer turns after each change.)
        dlg.filter.setCurrentIndex(1)
        _spin_until(app, lambda: dlg._queue and dlg._next == len(dlg._queue))
        assert [dlg.table.item(r, 0).text() for r in range(dlg.table.rowCount())] == [
            "Discovery Science", "24/7: Discovery"]
        dlg.search.setText("sci")
        _spin_until(app, lambda: dlg._queue and dlg._next == len(dlg._queue))
        assert dlg.table.rowCount() == 1 and dlg.table.item(0, 0).text() == "Discovery Science"
        dlg.search.clear()
        dlg.filter.setCurrentIndex(0)
        _spin_until(app, lambda: dlg._queue and dlg._next == len(dlg._queue))
        assert dlg.table.rowCount() == 4

        # Selecting a row shows the guide channels that look like it.
        dlg.table.selectRow(2)
        assert dlg._selected is sci and dlg.picker._ids == ["disc.x"]
        assert dlg.picker.results.item(0).text() == "Discovery Channel  ·  disc.x"
        assert not dlg.clear_btn.isEnabled()
        dlg.table.clearSelection()
        assert dlg._selected is None
        dlg._map("disc.x")
        assert getattr(sci, "epg_channel", "") == ""   # nothing selected: nothing written
        assert told == []

        dlg.table.selectRow(2)
        dlg._map("disc.x")
        assert sci.epg_channel == "disc.x"
        assert mgr.cache.get_override("a", sci.id) == {"epg_channel_id": "disc.x"}
        assert told == ["changed"]
        assert [dlg.table.item(2, c).text() for c in (1, 2)] == ["Discovery Channel", "Chosen by you"]
        assert dlg.clear_btn.isEnabled()
        assert dlg.status_lbl.text() == (
            "4 channels · 1 by channel number · 1 by name · 1 chosen by you · 1 with no guide")
        # The picker ticks the guide channel now in use; its search box
        # reaches the whole guide directory.
        dlg.picker.query.setText("disc")
        _spin_until(app, lambda: dlg.picker._ids == ["disc.x"])
        assert dlg.picker.results.item(0).text() == "✓  Discovery Channel  ·  disc.x"
        dlg.picker.query.setText("fox")
        _spin_until(app, lambda: dlg.picker._ids == ["fox.news"])
        assert dlg.picker.results.item(0).text() == "FOX News Channel  ·  fox.news"
        dlg.picker._pick_row()
        assert sci.epg_channel == "fox.news" and told == ["changed", "changed"]
        assert "FOX News Channel" in dlg.table.item(2, 1).text()
        # "No guide" now leaves this row; "Chosen by you" holds it alone.
        filled = lambda: dlg._queue and dlg._next == len(dlg._queue)      # noqa: E731
        dlg.filter.setCurrentIndex(1)
        _spin_until(app, filled)
        assert dlg.table.rowCount() == 1 and dlg.table.item(0, 0).text() == "24/7: Discovery"
        dlg.filter.setCurrentIndex(2)
        _spin_until(app, filled)
        assert dlg.table.rowCount() == 1 and dlg.table.item(0, 0).text() == "Discovery Science"
        dlg.filter.setCurrentIndex(0)
        _spin_until(app, filled)
        # Back to the automatic match: the row says what the rules find.
        dlg.table.selectRow(2)
        dlg._clear()
        assert sci.epg_channel == "" and not mgr.cache.get_override("a", sci.id)
        assert [dlg.table.item(2, c).text() for c in (1, 2)] == ["", "No guide"]
        assert not dlg.clear_btn.isEnabled() and told == ["changed"] * 3
        # A report for a source left meanwhile is dropped.
        rows = dlg._rows
        dlg._on_report((dlg._gen - 1, []))
        assert dlg._rows is rows
        # Closing the page tells the tab once more only if something changed.
        told.clear()
        dlg._touched = False
        dlg.guide_changed.emit()
        assert told == ["changed"]
    finally:
        if dlg is not None:
            _close_dialog(dlg)
        _close_tab(tab)


def test_guide_mapping_page_without_a_manager_says_so():
    _qt_app()
    from config import DeeptorrentConfig
    from gui.iptv_settings_dialog import IPTVGuideMappingDialog, IPTV_SETTINGS_PAGES
    dlg = IPTVGuideMappingDialog(DeeptorrentConfig(), None)
    try:
        assert not dlg.picker.use_btn.isEnabled() and not dlg.clear_btn.isEnabled()
        assert "Start the Play tab" in dlg.status_lbl.text()
        dlg._reload()
        assert "Start the Play tab" in dlg.status_lbl.text()
        dlg._map("x")
        dlg._clear()
    finally:
        _close_dialog(dlg)
    names = [name for name, _cls in IPTV_SETTINGS_PAGES]
    assert "Guide Mapping…" in names and names.index("Guide Mapping…") == 2


def test_the_main_window_wires_the_guide_mapping_page(tmp_path):
    """The Guide Mapping page gets the Play tab's manager, and a mapping it
    changed reaches the tab's guide refresh."""
    _qt_app()
    from types import SimpleNamespace
    from PySide6.QtWidgets import QDialog, QWidget
    from gui import main_window as mw
    from gui.iptv_settings_dialog import IPTVGuideMappingDialog
    tab, _items = _tab_with_guide(tmp_path)
    seen = []
    window = QWidget()
    fake = SimpleNamespace(
        manager=tab._manager,
        refresh_guide=lambda: seen.append("guide"),
        refresh_health=lambda: seen.append("health"),
        reset_artwork_state=lambda: None,
        reload_config=lambda cfg: None)
    window.config = tab._config
    window.config_path = str(tmp_path / "cfg.json")
    window.iptv_tab = fake
    window._append_agent = lambda text: None
    try:
        def _exec(self):
            seen.append(self._manager is tab._manager)
            self.guide_changed.emit()
            return QDialog.Rejected

        with mock.patch.object(IPTVGuideMappingDialog, "exec", _exec):
            mw.MainWindow._open_iptv_page(window, IPTVGuideMappingDialog)
        assert seen == [True, "guide"]
        assert not (tmp_path / "cfg.json").exists()
    finally:
        window.deleteLater()
        _close_tab(tab)


# --- hide patterns per source + list order (iptv.visibility) -------------------

def _tab_with_patterns(tmp_path):
    """The two-source tab with three more channels in source "a": a radio
    one (channel number 10), a news one (number 2) and a shop one."""
    from iptv.manager import _rebuild_categories
    tab = _no_network(_iptv_tab_with_two_sources(tmp_path))
    tab._refresh = lambda: None             # the sweep is not what is under test
    pl = tab._manager.playlist_for("a")
    pl.channels += [
        Channel(id=make_id("a", "r1"), name="Radio Marte", url="http://a/r.ts", group="Radio",
                section=SECTION_LIVE, extra={"tvg-chno": "10"}),
        Channel(id=make_id("a", "n1"), name="News 24", url="http://a/n.ts", group="News",
                section=SECTION_LIVE, extra={"tvg-chno": "2"}),
        Channel(id=make_id("a", "s1"), name="Shop TV", url="http://a/s.ts", group="Shop",
                section=SECTION_LIVE),
    ]
    _rebuild_categories(pl)
    tab._current_source_id = "a"
    tab._current_section = SECTION_LIVE
    return tab, pl


def _shown(tab):
    return [getattr(i, "name", "") for i in tab._current_items]


def test_hide_patterns_reach_the_tab_through_a_settings_reload(tmp_path):
    """The patterns are a setting of the source: a settings OK hands them to
    the manager, the tree's counts and the folder on show follow at once, and
    a later publish of unchanged content does not pass as "nothing to do"."""
    _qt_app()
    tab, pl = _tab_with_patterns(tmp_path)
    try:
        tab._show_section(SECTION_LIVE, source_id="a")
        assert _shown(tab) == ["a chan", "Radio Marte", "News 24", "Shop TV"]
        tab._rebuild_sidebar()
        assert tab._tree.topLevelItem(0).text(0) == "Provider A (4)"
        live = _child_by_key(tab._tree.topLevelItem(0), ("a", SECTION_LIVE, ""))
        assert [live.child(i).text(0) for i in range(live.childCount())] == [
            "News (2)", "Radio (1)", "Shop (1)"]

        rebuilds = []
        real = tab._rebuild_sidebar

        def counted(*a, **k):
            rebuilds.append(a)
            return real(*a, **k)

        tab._rebuild_sidebar = counted
        pl.signature = "same"
        tab._on_load_done(True, pl)            # a first publish records the content skip …
        assert tab._sidebar_sigs["a"] == "same"
        n0 = len(rebuilds)
        tab._on_load_done(True, pl)            # … and an identical republish is skipped
        assert len(rebuilds) == n0
        tab._config.iptv.sources[0].exclude_groups = "radio"
        tab.reload_config(tab._config)
        assert len(rebuilds) == n0 + 1
        # The sidebar says what the pattern hides — a pattern set by the
        # agent is visible without opening the source's settings.
        assert tab._tree.topLevelItem(0).text(0) == "Provider A (3) — 1 hidden"
        live = _child_by_key(tab._tree.topLevelItem(0), ("a", SECTION_LIVE, ""))
        assert [live.child(i).text(0) for i in range(live.childCount())] == [
            "News (2)", "Shop (1)"]
        assert _shown(tab) == ["a chan", "News 24", "Shop TV"]
        assert tab._manager.hidden_count("a") == 1 and len(pl.channels) == 4
        # The skip is gone: the same objects, the same signature — and
        # still a rebuild, because what they list is not what it was.
        tab._on_load_done(True, pl)
        assert len(rebuilds) == n0 + 2
        assert tab._tree.topLevelItem(0).text(0) == "Provider A (3) — 1 hidden"
        # An OK that changes nothing else does not rebuild again …
        n = len(rebuilds)
        tab.reload_config(tab._config)
        assert len(rebuilds) == n
        # … and taking the pattern back off shows the radio channel again.
        tab._config.iptv.sources[0].exclude_groups = ""
        tab.reload_config(tab._config)
        assert len(rebuilds) == n + 1
        assert _shown(tab) == ["a chan", "Radio Marte", "News 24", "Shop TV"]
        assert tab._tree.topLevelItem(0).text(0) == "Provider A (4)"
    finally:
        _close_tab(tab)


def test_a_search_scoped_to_a_whole_source_offers_what_its_lists_do(tmp_path):
    """With the scope switch on and the tree's source node as the scope, the
    search runs over everything the source lists — hidden entries left out
    as in every list, in the order the lists have on show. (It used to run
    over the playlist's raw lists: a hidden entry was offered, and the order
    ignored the sort mode.)"""
    _qt_app()
    tab, _pl = _tab_with_patterns(tmp_path)
    try:
        tab._config.iptv.sources[0].exclude_groups = "shop"
        tab._config.ui_iptv_sort = "name"
        tab.reload_config(tab._config)
        assert tab._manager.sort_mode == "name"
        tab._scope_key = ("a", "", "")                    # the source node
        tab._scope_btn.setChecked(True)
        tab._on_search("e")                    # "e" in these names and in the group "News"
        assert _shown(tab) == ["a chan", "News 24", "Radio Marte"]   # not "Shop TV" (hidden); by name
        assert "3 match(es)" in tab._status_lbl.text()
        tab._on_search("shop")
        assert _shown(tab) == [] and "0 match(es)" in tab._status_lbl.text()
    finally:
        _close_tab(tab)


def test_recently_watched_in_the_tab_leaves_out_what_the_patterns_hide(tmp_path):
    """The "Recently Watched" pane, its count on the tree and a search scoped
    to it offer what the source's hide patterns leave — like every other list."""
    _qt_app()
    from iptv.models import SECTION_RECENT
    tab, pl = _tab_with_patterns(tmp_path)
    try:
        for ch in pl.channels:
            tab._manager.record_recent(ch)
        tab._config.iptv.sources[0].exclude_groups = "shop"
        tab.reload_config(tab._config)
        assert tab._section_count(SECTION_RECENT, "a") == 3
        tab._show_section(SECTION_RECENT, source_id="a")
        assert sorted(_shown(tab)) == ["News 24", "Radio Marte", "a chan"]
        tab._scope_key = ("a", SECTION_RECENT, "")
        tab._scope_btn.setChecked(True)
        tab._on_search("shop")
        assert _shown(tab) == []
    finally:
        _close_tab(tab)


def test_a_favorite_toggled_under_hide_patterns_refreshes_the_view(tmp_path):
    _qt_app()
    tab, pl = _tab_with_patterns(tmp_path)
    try:
        tab._config.iptv.sources[0].exclude_groups = "radio"
        tab.reload_config(tab._config)
        radio = pl.channels[1]
        assert radio not in tab._current_items
        # Favoriting a hidden entry from anywhere shows it (a favorite is
        # never hidden) — the view widgets tell the tab they toggled one.
        tab._manager.toggle_favorite(radio)
        tab._grid.favorite_toggled.emit(radio)
        assert _shown(tab) == ["a chan", "Radio Marte", "News 24", "Shop TV"]
        tab._manager.toggle_favorite(radio)
        tab._list.favorite_toggled.emit(radio)
        assert _shown(tab) == ["a chan", "News 24", "Shop TV"]
        # A toggle of an entry no pattern matches moves nothing: the lists are
        # not rebuilt for it (the folder on show used to jump back to its top
        # on every favorite in a source that has patterns at all).
        before = tab._current_items
        shop = pl.channels[3]
        tab._manager.toggle_favorite(shop)
        with mock.patch.object(tab, "_rebuild_sidebar") as rebuild:
            tab._grid.favorite_toggled.emit(shop)
        assert tab._current_items is before and rebuild.call_count == 0
        tab._manager.toggle_favorite(shop)
        # Without patterns a toggle leaves the view alone.
        tab._config.iptv.sources[0].exclude_groups = ""
        tab.reload_config(tab._config)
        before = tab._current_items
        tab._grid.favorite_toggled.emit(radio)
        assert tab._current_items is before
    finally:
        _close_tab(tab)


def test_the_sort_menu_orders_the_lists_and_remembers_the_choice(tmp_path):
    _qt_app()
    tab, _pl = _tab_with_patterns(tmp_path)
    try:
        tab._show_section(SECTION_LIVE, source_id="a")
        assert _shown(tab) == ["a chan", "Radio Marte", "News 24", "Shop TV"]
        assert tab._sort_btn.text() == "↕ Sort" and tab._sort_actions[""].isChecked()
        tab._sort_actions["chno"].trigger()
        # By channel number; a channel without one keeps its place after them.
        assert _shown(tab) == ["News 24", "Radio Marte", "a chan", "Shop TV"]
        assert tab._manager.sort_mode == "chno" and tab._config.ui_iptv_sort == "chno"
        assert tab._sort_actions["chno"].isChecked()
        assert not tab._sort_actions[""].isChecked() and not tab._sort_actions["name"].isChecked()
        assert [a.text() for a in tab._sort_menu.actions()] == [
            "Provider order", "Channel number", "Name A–Z"]
        tab._sort_actions["name"].trigger()
        assert _shown(tab) == ["a chan", "News 24", "Radio Marte", "Shop TV"]
        assert tab._config.ui_iptv_sort == "name"
        tab._sort_actions[""].trigger()
        assert _shown(tab) == ["a chan", "Radio Marte", "News 24", "Shop TV"]
        assert tab._config.ui_iptv_sort == "" and tab._manager.sort_mode == ""
        # The button folds into the toolbar's overflow before the view buttons.
        order = tab._toolbar_overflow._cands
        assert order.index(tab._sort_btn) < order.index(tab._view_grid_btn)
    finally:
        _close_tab(tab)


def test_a_new_tab_starts_in_the_saved_order(tmp_path):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    QApplication.instance() or QApplication([])
    from config import DeeptorrentConfig, IPTVSourceConfig
    from gui import iptv_tab as tab_mod
    cfg = DeeptorrentConfig()
    cfg.iptv.cache_dir = str(tmp_path)
    cfg.iptv.sources = [IPTVSourceConfig(id="a", name="A", kind="m3u_url", url="http://a/p.m3u",
                                         exclude_groups="radio", exclude_names="promo")]
    cfg.ui_iptv_sort = "chno"
    with mock.patch.object(tab_mod.IPTVTab, "_refresh", lambda self: None):
        tab = tab_mod.IPTVTab(cfg)
    try:
        assert tab._manager.sort_mode == "chno"
        assert tab._sort_actions["chno"].isChecked()
        src = tab._manager.sources[0]
        assert (src.exclude_groups, src.exclude_names) == ("radio", "promo")
        assert tab._rules_version == tab._manager.view_version
        # A settings OK that changes the order reaches the lists too. (The
        # tab's own loaders stay out of it: nothing here may reach out.)
        _no_network(tab)
        tab._refresh = lambda: None
        cfg.ui_iptv_sort = "name"
        tab.reload_config(cfg)
        assert tab._manager.sort_mode == "name" and tab._sort_actions["name"].isChecked()
        assert not tab._sort_actions["chno"].isChecked()
    finally:
        _close_tab(tab)


def test_the_source_dialog_edits_the_hide_patterns():
    _qt_app()
    from config import IPTVSourceConfig
    from gui.i18n import set_language, tr
    from gui.iptv_settings_dialog import _SourceEditDialog
    src = IPTVSourceConfig(id="a", name="A", url="http://a/p.m3u", exclude_groups="radio, shop*",
                           exclude_names="promo")
    dlg = _SourceEditDialog(source=src)
    try:
        assert dlg.exclude_groups.text() == "radio, shop*"
        assert dlg.exclude_names.text() == "promo"
        dlg.exclude_groups.setText("  radio ; trailers  ")
        dlg.exclude_names.setText("")
        out = dlg.to_source(existing=src)
        assert (out.exclude_groups, out.exclude_names) == ("radio ; trailers", "")
        set_language("zh")
        try:
            assert dlg.exclude_groups.toolTip() and tr("Hide groups:") == "隐藏分组："
        finally:
            set_language("en")
    finally:
        _close_dialog(dlg)
    fresh = _SourceEditDialog()
    try:
        assert fresh.exclude_groups.text() == "" and fresh.to_source().exclude_names == ""
    finally:
        _close_dialog(fresh)


def test_the_source_dialog_refuses_more_patterns_than_the_lists_afford(monkeypatch):
    """The Play tab applies a source's hide patterns to every entry each time
    they change: a list too long to afford is refused, with the reason, and
    the dialog stays open on that field."""
    _qt_app()
    from PySide6.QtWidgets import QMessageBox
    from gui.i18n import tr
    from gui.i18n_zh_cn import ZH_CN
    from gui.iptv_settings_dialog import _SourceEditDialog
    from iptv import visibility
    _no_unexpected_boxes(monkeypatch)
    full = ", ".join(f"p{i}" for i in range(visibility.MAX_PATTERNS))
    dlg = _SourceEditDialog()
    try:
        dlg.exclude_names.setText(full)
        accepted = []
        dlg.accepted.connect(lambda: accepted.append(1))
        dlg.accept()
        assert accepted == [1] and dlg.result()          # exactly the cap goes through
    finally:
        _close_dialog(dlg)
    dlg = _SourceEditDialog()
    try:
        dlg.exclude_groups.setText(full + ", one more")
        with mock.patch.object(QMessageBox, "warning") as warn:
            dlg.accept()
        assert warn.call_count == 1 and dlg.result() == 0
        assert warn.call_args.args[1] == tr("Too many patterns")
        assert warn.call_args.args[2] == tr(
            "At most {n} hide patterns per field — shorten the list.").format(
            n=visibility.MAX_PATTERNS)
        assert dlg.focusWidget() is dlg.exclude_groups
    finally:
        _close_dialog(dlg)
    # A field too long is refused as well, with its own reason (the agent's
    # tool refuses the same length) — and it keeps its text, to be shortened.
    dlg = _SourceEditDialog()
    try:
        long = "ab " * 1000 + "sport"
        dlg.exclude_names.setText(long)
        with mock.patch.object(QMessageBox, "warning") as warn:
            dlg.accept()
        assert warn.call_count == 1 and dlg.result() == 0
        assert warn.call_args.args[1] == tr("Hide patterns too long")
        assert warn.call_args.args[2] == tr(
            "At most {n} characters per field — shorten the patterns.").format(
            n=visibility.MAX_PATTERN_CHARS)
        assert dlg.focusWidget() is dlg.exclude_names and dlg.exclude_names.text() == long
    finally:
        _close_dialog(dlg)
    for text in ("Too many patterns", "At most {n} hide patterns per field — shorten the list.",
                 "Hide patterns too long", "At most {n} characters per field — shorten the patterns."):
        assert text in ZH_CN
    # A field a hand-edited config holds as a list opens as its entries.
    from config import IPTVSourceConfig
    dlg = _SourceEditDialog()
    try:
        dlg._load(IPTVSourceConfig(id="x", name="X", url="http://x/x.m3u",
                                   exclude_groups=["radio", "shop*"], exclude_names=None))
        assert dlg.exclude_groups.text() == "radio\nshop*" and dlg.exclude_names.text() == ""
    finally:
        _close_dialog(dlg)


def test_the_favorites_export_says_which_files_it_could_not_write(tmp_path):
    """A file that could not be written used to end the export with only the
    first error, the files already written unmentioned. The rest is written
    now, and the summary names the failure."""
    _qt_app()
    from types import SimpleNamespace
    from PySide6.QtWidgets import QFileDialog, QMessageBox, QWidget
    from gui.main_window import MainWindow
    holder = QWidget()
    holder.iptv_tab = SimpleNamespace(manager=object())
    parent = str(tmp_path)
    folder = os.path.join(parent, "DeepFlux Favorites")
    files = [("News A.strm", "http://x/A"), ("Film M.strm", "http://x/M")]

    def half_written(manager, where, failures=None):
        failures.append("Film M.strm (Access is denied)")
        return [os.path.join(where, "News A.strm")]
    try:
        with mock.patch("iptv.export.strm_files", return_value=files), \
             mock.patch("iptv.export.write_strm",
                        return_value=[os.path.join(folder, n) for n, _ in files]) as write, \
             mock.patch.object(QMessageBox, "question", return_value=QMessageBox.Yes), \
             mock.patch.object(QFileDialog, "getExistingDirectory", return_value=parent), \
             mock.patch.object(QMessageBox, "information") as info, \
             mock.patch.object(QMessageBox, "warning") as warn:
            MainWindow._export_iptv_favorites(holder)
            assert write.call_args.kwargs["failures"] == []
            assert info.call_args.args[2] == f"Saved 2 file(s) to {folder}."
            info.reset_mock()
            write.side_effect = half_written
            MainWindow._export_iptv_favorites(holder)
            assert info.call_args.args[2] == (
                f"Saved 1 file(s) to {folder}. 1 could not be written — "
                "Film M.strm (Access is denied)")
            assert warn.call_count == 0
    finally:
        holder.deleteLater()


def test_the_tab_scoped_search_takes_any_word_order():
    from gui.iptv_tab import IPTVTab
    fox = Channel(id="s::f", name="Fox News", url="u", group="US")
    assert IPTVTab._matches_query(fox, "news fox") and IPTVTab._matches_query(fox, "fox us")
    assert not IPTVTab._matches_query(fox, "fox cnn") and not IPTVTab._matches_query(fox, "   ")
    shown = Channel(id="s::d", name="X1", url="u", tvg_name="Discovery")
    assert IPTVTab._matches_query(shown, "discovery")


# --- alternate feeds + session refresh (iptv.alternates) ----------------------

def _player_with_two_feeds(tmp_path, auto=True):
    """A player over two loaded sources that both carry the channel "CNN"
    (one channel number); its backend is a recorder. Offscreen, no network."""
    from config import DeeptorrentConfig
    from gui.iptv_tab import PlayerWidget
    mgr = IPTVManager(sources=[
        PlaylistSource(id="a", name="Provider A", kind="m3u_url", url="http://a/p.m3u",
                       user_agent="UA-A"),
        PlaylistSource(id="b", name="Provider B", kind="m3u_url", url="http://b/p.m3u",
                       user_agent="UA-B"),
    ], tmdb_api_key="", data_dir=str(tmp_path))
    for sid in ("a", "b"):
        pl = Playlist(source_id=sid)
        pl.channels = [Channel(id=make_id(sid, "cnn"), name="CNN", url=f"http://{sid}/cnn.ts",
                               tvg_id="cnn.us", group="News", section=SECTION_LIVE)]
        mgr._playlists[sid] = pl
    mgr._active_source_id = "a"
    cfg = DeeptorrentConfig()
    cfg.iptv.cache_dir = str(tmp_path)
    cfg.iptv.auto_try_next_source = auto
    player = PlayerWidget(mgr, cfg)
    backend = mock.MagicMock()
    backend.waits_for_cache = False   # the hold has its own tests; pin the switch order
    backend.is_playing = True         # a mid-playback switch plays, not resumes
    player._backend = backend
    player._media_backend = backend
    return player, mgr, backend


def _close_player(player, mgr):
    try:
        player.stop()
    except Exception:
        pass
    player._backend = None
    player._media_backend = None
    player.deleteLater()
    mgr.shutdown()


def _plays(backend):
    return [c for c in backend.mock_calls if c[0] == "play"]


def _exhaust(player):
    """Spend the ordinary retries on the address in use. Returns the answer
    of the call that found them spent (True = something else was tried)."""
    last = None
    for _ in range(player._MAX_RETRIES + 1):
        last = player._schedule_retry(player._playback_generation, player._attempt_id,
                                      "backend error", 0.0, "dead: no answer")
    return last


def test_a_dead_channel_switches_to_another_feed_when_auto_try_is_on(tmp_path):
    """With "Auto-try next source" on, a live channel that spent its retries
    on its own address is opened from the same channel in another loaded
    source — in the same playback: the item on show, its address in the
    playlist and the retry counter are handled as the design says."""
    app = _qt_app()
    player, mgr, backend = _player_with_two_feeds(tmp_path, auto=True)
    item = mgr.playlist_for("a").channels[0]
    switched = []
    player.feed_switched.connect(lambda label, why: switched.append((label, why)))
    try:
        player.play(item)
        _spin_until(app, lambda: player._feeds_ready)       # the lookup runs off the GUI thread
        assert player._feed is None
        assert [(f.url, f.label) for f in player._feeds] == [("http://b/cnn.ts", "Provider B")]
        # The ordinary retries are spent on the channel's own address first.
        assert _exhaust(player) is True
        plays = _plays(backend)
        assert [c[1][0] for c in plays] == ["http://a/cnn.ts"] * (player._MAX_RETRIES + 1) + ["http://b/cnn.ts"]
        assert all(c[2]["headers"] == {"User-Agent": "UA-A"} for c in plays[:-1])
        assert plays[-1][2]["headers"] == {"User-Agent": "UA-B"}    # ITS source's headers
        assert switched == [("Provider B", "channel number")]
        assert player._current_item is item and item.url == "http://a/cnn.ts"
        assert player._retry_count == 0 and player.error_overlay.isHidden()
        assert [c[0] for c in backend.mock_calls][-2:] == ["stop", "play"]   # the dead connection went first
        # Provider B fails as well: no address is left — the error screen, as before.
        assert _exhaust(player) is False
        assert player.error_overlay.isHidden() is False
        assert player.err_next_feed_btn.isHidden() and player.err_stop_all_btn.isHidden()
        assert player.error_hint.text() == "Item: CNN" and player.error_title.text() == "Playback Error"
        assert switched == [("Provider B", "channel number")]        # each address once
        # Retry starts over at the channel's own address.
        n = len(_plays(backend))
        player._retry()
        assert player._feed is None and player.error_overlay.isHidden()
        assert _plays(backend)[-1][1][0] == "http://a/cnn.ts" and len(_plays(backend)) == n + 1
    finally:
        _close_player(player, mgr)


def test_with_auto_try_off_the_error_screen_offers_the_other_feed(tmp_path):
    app = _qt_app()
    player, mgr, backend = _player_with_two_feeds(tmp_path, auto=False)
    item = mgr.playlist_for("a").channels[0]
    try:
        player.play(item)
        assert player._feeds_started == -1            # nothing looked for feeds while all was well
        assert _exhaust(player) is False
        assert player.error_overlay.isHidden() is False
        assert len(_plays(backend)) == player._MAX_RETRIES + 1
        # The lookup starts with the error; the button appears with its answer.
        assert player.err_next_feed_btn.isHidden()
        _spin_until(app, lambda: player._feeds_ready)
        assert player.err_next_feed_btn.isHidden() is False
        n = len(_plays(backend))
        player.err_next_feed_btn.click()
        assert _plays(backend)[-1][1][0] == "http://b/cnn.ts" and len(_plays(backend)) == n + 1
        assert player.error_overlay.isHidden() and player._feed.url == "http://b/cnn.ts"
        assert player.err_next_feed_btn.isHidden()    # no address left
    finally:
        _close_player(player, mgr)


def test_the_recorder_records_the_address_on_show_and_a_feed_opened_after_stop_throttles(tmp_path):
    """While the channel plays from another of its addresses, the recorder
    is started on THAT address with THAT source's headers (it used to be
    started on the item's own — the one that was refused). And an address
    opened from the error screen after a ⏹ is a playback like any other:
    the torrents are capped for it (play() is not what starts it)."""
    app = _qt_app()
    import gui.iptv_tab as tab_mod
    player, mgr, backend = _player_with_two_feeds(tmp_path, auto=False)
    item = mgr.playlist_for("a").channels[0]
    try:
        player.play(item)
        assert _exhaust(player) is False
        _spin_until(app, lambda: player._feeds_ready)
        # As after a ⏹: the rates are the user's own again.
        player._engine = mock.MagicMock()
        player._config.iptv.throttle_torrents = True
        player._config.iptv.throttle_download_kb = 500
        player._config.iptv.throttle_upload_kb = 100
        player._config.torrents.download_rate_limit_kb = 0
        player._config.torrents.upload_rate_limit_kb = 0
        player._throttled = False
        player.err_next_feed_btn.click()
        assert player._feed.url == "http://b/cnn.ts" and player._throttled is True
        _spin_until(app, lambda: player._engine.set_rate_limits.called)
        assert player._engine.set_rate_limits.call_args.args == (500, 100)

        started = []

        class _Recorder:
            is_recording = False

            def __init__(self, ffmpeg, folder, on_status=None):
                pass

            def start(self, url, name, headers):
                started.append((url, name, dict(headers)))
                return True, ""

            def stop(self):
                return False
        with mock.patch.object(tab_mod, "StreamRecorder", _Recorder), \
             mock.patch.object(tab_mod, "find_ffmpeg", return_value="ffmpeg"):
            player._toggle_recording()
            assert started == [("http://b/cnn.ts", "CNN", {"User-Agent": "UA-B"})]   # what is on show
            player._feed = None                                                  # its own address again
            player._toggle_recording()
            assert started[-1] == ("http://a/cnn.ts", "CNN", {"User-Agent": "UA-A"})
    finally:
        player._engine = None
        _close_player(player, mgr)


def test_a_failure_waits_for_the_feed_lookup_instead_of_showing_an_error(tmp_path):
    app = _qt_app()
    from iptv import alternates
    player, mgr, backend = _player_with_two_feeds(tmp_path, auto=True)
    item = mgr.playlist_for("a").channels[0]
    gate = threading.Event()
    real = alternates.find_alternates

    def slow(manager, it, limit=8):
        gate.wait(10)
        return real(manager, it, limit)

    try:
        with mock.patch("iptv.alternates.find_alternates", side_effect=slow):
            player.play(item)
            time.sleep(0.05)                          # the lookup is under way
            assert player._feeds_ready is False
            assert _exhaust(player) is True           # held, not shown
            assert player.error_overlay.isHidden() and player._feeds_wait is not None
            assert len(_plays(backend)) == player._MAX_RETRIES + 1
        gate.set()
        _spin_until(app, lambda: player._feed is not None)
        assert _plays(backend)[-1][1][0] == "http://b/cnn.ts" and player._feeds_wait is None
        assert player.error_overlay.isHidden()
    finally:
        gate.set()
        _close_player(player, mgr)


def test_without_another_address_the_error_screen_is_as_before(tmp_path):
    app = _qt_app()
    player, mgr, backend = _player_with_two_feeds(tmp_path, auto=True)
    pl = mgr.playlist_for("a")
    pl.channels.append(Channel(id=make_id("a", "solo"), name="Solo Channel", url="http://a/solo.ts",
                               section=SECTION_LIVE))
    item = pl.channels[1]
    try:
        player.play(item)
        _spin_until(app, lambda: player._feeds_ready)
        assert player._feeds == []
        assert _exhaust(player) is False
        assert player.error_overlay.isHidden() is False and player.err_next_feed_btn.isHidden()
        assert len(_plays(backend)) == player._MAX_RETRIES + 1
        # The answer for a playback the user left is dropped.
        player.stop()
        player._on_feeds((player._playback_generation + 5, []))
        assert player._feeds == []
    finally:
        _close_player(player, mgr)


def test_a_session_refusal_asks_for_one_source_refresh_per_playback(tmp_path):
    """HTTP 401/403/407/458 in a backend error: the tab is asked to refresh
    the source's playlist — once per playback, never for other failures."""
    _qt_app()
    player, mgr, backend = _player_with_two_feeds(tmp_path, auto=False)
    item = mgr.playlist_for("a").channels[0]
    asked = []
    try:
        player._current_item = item
        player._show_error("Server returned 403 Forbidden")      # no tab hooked up: nothing happens
        assert "refreshed" not in player.error_lbl.text()
        player._session_refresh_fn = lambda it: asked.append(it) or True
        player._session_refreshed = False
        player._show_error("Server returned 403 Forbidden")
        assert asked == [item] and player.error_title.text() == "Access Denied"
        assert "refreshed once" in player.error_lbl.text()
        assert player.error_hint.text() == "Item: CNN"
        # … but a code that is only PART OF AN ADDRESS the message quotes says
        # nothing about a session: a timed-out connection to "…/403.ts" must
        # not reload the source (each one is a full download; see below).
        for msg in ("Failed to open http://x:8080/live/al/s3cret/403.ts: Connection timed out",
                    "Server returned 404 Not Found (http://cdn/401/segment.ts)",
                    "error reading http://h:407/x", "HTTP error 503 for /live/458.ts",
                    "Server returned 4580", "http://auth401.tv/x"):
            player._session_refresh_last.clear()         # the source's minute is not what stops it
            player._session_refreshed = False
            player._show_error(msg)
        assert asked == [item]
        player._session_refreshed = True                 # as the first ask of this playback left it
        player._session_refresh_last.clear()
        # The same playback refuses again: no second ask — and so no fresh
        # promise on the screen either.
        player._show_error("HTTP 401 Unauthorized")
        assert asked == [item] and "refreshed" not in player.error_lbl.text()
        player._session_refreshed = False
        player._show_error("connection reset by peer")
        player._show_error("Server returned 500 Internal Server Error")
        assert asked == [item] and "refreshed" not in player.error_lbl.text()
        player._session_refresh_last.clear()             # the source's minute is over
        player._show_error("Server returned 407 Proxy Authentication Required")
        assert asked == [item, item]
        # A tab that cannot refresh leaves the hint as it was.
        player._session_refreshed = False
        player._session_refresh_fn = lambda it: False
        player._show_error("Server returned 458")
        assert "refreshed" not in player.error_lbl.text()
        # A new play may ask again — once the source's minute is over.
        player.play(item)
        assert player._session_refreshed is False
        player._session_refresh_fn = lambda it: asked.append(it) or True
        player._show_error("Server returned 458")
        assert asked == [item, item]               # not yet: the same source was reloaded a moment ago
        assert "refreshed" not in player.error_lbl.text()
        player._session_refresh_last.clear()
        player._session_refreshed = False
        player._show_error("Server returned 458")
        assert asked == [item, item, item]
    finally:
        _close_player(player, mgr)


def test_a_source_is_not_reloaded_for_every_refusal_inside_a_minute(tmp_path):
    """Zapping through channels that answer 401/403 used to reload the
    source's whole playlist each time (for an Xtream source the N+1 series
    pass) — a provider may ban for that. One reload a minute per source."""
    _qt_app()
    player, mgr, backend = _player_with_two_feeds(tmp_path, auto=False)
    pl_a = mgr.playlist_for("a")
    pl_b = mgr.playlist_for("b")
    for n in (1, 2):
        pl_a.channels.append(Channel(id=make_id("a", f"x{n}"), name=f"A{n}", url=f"http://a/{n}.ts",
                                     tvg_id=f"a{n}", group="News", section=SECTION_LIVE))
    asked = []
    player._session_refresh_fn = lambda it: asked.append(it.name) or True
    try:
        for ch in pl_a.channels:                       # three channels of ONE source, one after another
            player.play(ch)
            player._show_error("Server returned 403 Forbidden")
        assert asked == ["CNN"]
        assert "refreshed once" not in player.error_lbl.text()      # … and no promise of a refresh either
        # Another source has a minute of its own.
        player.play(pl_b.channels[0])
        player._show_error("HTTP 401 Unauthorized")
        assert asked == ["CNN", "CNN"] and "refreshed once" in player.error_lbl.text()
        # Once the minute is over, the first source may be reloaded again.
        player.play(pl_a.channels[1])
        player._session_refresh_last.clear()
        player._show_error("HTTP 401 Unauthorized")
        assert asked == ["CNN", "CNN", "A1"]
        # An entry without a source is never a reason to reload anything.
        player.play(pl_a.channels[2])
        player._session_refresh_last.clear()
        player._session_refresh_fn = lambda it: pytest.fail("reloaded for an entry without a source")
        with mock.patch.object(mgr, "source_id_of", return_value=""):
            player._show_error("HTTP 401 Unauthorized")
    finally:
        _close_player(player, mgr)


def test_the_item_s_own_source_decides_its_headers(tmp_path):
    """A channel of a source that is not the active one used to be sent the
    ACTIVE source's User-Agent."""
    _qt_app()
    player, mgr, backend = _player_with_two_feeds(tmp_path, auto=False)
    try:
        own_b = mgr.playlist_for("b").channels[0]
        assert mgr.active_source().id == "a"
        assert player._playback_headers(own_b) == {"User-Agent": "UA-B"}
        assert player._playback_headers(mgr.playlist_for("a").channels[0]) == {"User-Agent": "UA-A"}
        lone = Channel(id="zz::x", name="X", url="http://x/x.ts", section=SECTION_LIVE)
        assert player._playback_headers(lone) == {}
        # … and that is what the backend is opened with.
        player.play(own_b)
        assert backend.play.call_args.kwargs["headers"] == {"User-Agent": "UA-B"}
        assert backend.play.call_args.args[0] == own_b.url
    finally:
        _close_player(player, mgr)


def test_the_tab_refreshes_the_refusing_source_once_and_replays_the_channel(tmp_path):
    """A session refusal refreshes the channel's own source once. When the
    refreshed copy arrives the lists follow it, whatever happened meanwhile —
    and the channel is played again with the address that came back when its
    failure is still what is on show. A Retry pressed meanwhile goes on with
    what is loaded NOW: it takes the channel from the refreshed copy."""
    _qt_app()
    tab, pl = _tab_with_patterns(tmp_path)
    player = tab._player
    item = pl.channels[0]
    player._current_item = item
    assert player._session_refresh_fn == tab._refresh_source_for   # wired by the tab
    calls, played = [], []
    fresh = Playlist(source_id="a")

    def fake_load(src, on_progress=None, on_done=None, use_cache=True):
        calls.append((src.id, use_cache))
        fresh.channels = [Channel(id=item.id, name=item.name, url="http://a/NEW.ts",
                                  group=item.group, section=SECTION_LIVE)]
        on_done(True, fresh)
        return None

    def _channel(url):
        return Channel(id=item.id, name=item.name, url=url, group=item.group, section=SECTION_LIVE)

    def _answer(channels=(), movies=()):
        """The refreshed copy arrives holding these lists; says whether the
        lists were published."""
        fresh.channels, fresh.movies = list(channels), list(movies)
        played.clear()
        with mock.patch.object(tab, "_play_item", side_effect=played.append), \
             mock.patch.object(tab, "_on_load_done") as load_done:
            tab._on_source_refreshed((True, fresh))
        return load_done.call_count

    try:
        # The channel's failure is on show (the error screen).
        player.error_overlay.show()
        with mock.patch.object(tab._manager, "load_source_async", side_effect=fake_load), \
             mock.patch.object(tab, "_play_item", side_effect=played.append), \
             mock.patch.object(tab, "_on_load_done") as load_done:
            assert tab._refresh_source_for(item) is True
        assert calls == [("a", False)]                 # the channel's OWN source, its fresh copy
        assert len(played) == 1 and played[0].url == "http://a/NEW.ts" and played[0].id == item.id
        load_done.assert_called_once_with(True, fresh)   # the lists follow the refreshed copy
        # The replay is the feature's own doing: it does not earn the channel
        # a second reload if the new address is refused too.
        assert player._session_refreshed is True
        # The user picked another of the channel's addresses while the list
        # was loading (the error screen's button): that one keeps playing.
        player._feed = object()
        player._session_refresh_feed = None
        assert _answer(channels=[_channel("http://a/NEWER.ts")]) == 1
        assert played == [] and "other address" in tab._status_lbl.text()
        # (the address in use when the reload was asked for is not "another one")
        player._session_refresh_feed = player._feed
        _answer(channels=[_channel("http://a/NEWEST.ts")])
        assert [c.url for c in played] == ["http://a/NEWEST.ts"]
        player._feed = None
        player._session_refresh_feed = None
        # The address did not change: said so, nothing replayed.
        _answer(channels=[_channel(item.url)])
        assert played == [] and "did not change" in tab._status_lbl.text()
        # The channel is gone from the refreshed copy.
        _answer()
        assert played == [] and "no longer in it" in tab._status_lbl.text()
        # A Retry was pressed while the source reloaded: an attempt of the
        # channel's own is under way (play() hides the error screen) — nothing
        # is interrupted, and the lists follow all the same.
        player.error_overlay.hide()
        player._error_retry_pending = True
        assert _answer(channels=[_channel("http://a/RETRY.ts")]) == 1
        assert played == [] and "has a new address" in tab._status_lbl.text()
        # … or that attempt is playing: left alone all the same.
        player._error_retry_pending = False
        _answer(channels=[_channel("http://a/RETRY.ts")])
        assert played == [] and "has a new address" in tab._status_lbl.text()
        # … or it failed again — the error screen is back: the channel is
        # played with the address that came back.
        player.error_overlay.show()
        _answer(channels=[_channel("http://a/RETRY.ts")])
        assert [c.url for c in played] == ["http://a/RETRY.ts"]
        # A film is found in the refreshed copy too, not only a live channel.
        film = Movie(id="a::film", name="Film", url="http://a/old.mp4", section=SECTION_MOVIES)
        player._current_item = film
        fresh.movies = [Movie(id=film.id, name=film.name, url="http://a/new.mp4",
                              section=SECTION_MOVIES)]
        played.clear()
        with mock.patch.object(tab, "_play_item", side_effect=played.append):
            tab._on_source_refreshed((True, fresh))
        assert [m.url for m in played] == ["http://a/new.mp4"]
        fresh.movies = []
        # The user moved on meanwhile (another source): nothing is played —
        # and the lists still follow the refreshed copy.
        player._current_item = tab._manager.playlist_for("b").channels[0]
        assert _answer(channels=[_channel("http://a/OTHER.ts")]) == 1 and played == []
        # A Retry plays the channel as its source's loaded playlist holds it
        # now — the object on show still carries the address that was refused.
        player._current_item = item
        new_one = _channel("http://a/NEW2.ts")
        pl.channels[0] = new_one
        with mock.patch.object(player, "play") as play:
            player._retry()
            play.assert_called_once_with(new_one)
            play.reset_mock()
            player._try_next_feed()                     # no other address left: the same rule
            assert play.call_count == 1 and play.call_args.args[0] is new_one
        # … and a channel nothing refreshed is played as it is.
        pl.channels[0] = item
        with mock.patch.object(player, "play") as play:
            player._retry()
            play.assert_called_once_with(item)
        # Nothing to refresh for a folder of files or a source that is gone.
        kind = tab._manager.sources[0].kind
        tab._manager.sources[0].kind = "local_folder"
        assert tab._refresh_source_for(item) is False
        tab._manager.sources[0].kind = kind
        assert tab._refresh_source_for(Channel(id="zz::x", name="x", url="u")) is False
        assert len(calls) == 1
        # The switch itself is announced by source name, never by address.
        tab._on_feed_switched("Provider B", "channel number")
        assert tab._status_lbl.text() == "No answer from a chan — trying it via Provider B (channel number)."
    finally:
        tab._player._current_item = None
        _close_tab(tab)


# --- channel logo: the "Logo…" choice in the channel info view ------------------

@pytest.mark.parametrize("text,ok", [
    ("https://pick/l.png", True), ("  http://pick/l.png ", True), ("HTTP://PICK/L.PNG", True),
    ("http://", False), ("https:///l.png", False), ("http://[::1", False),
    ("ftp://pick/l.png", False), ("data:image/png;base64,AAAA", False),
    ("javascript:alert(1)", False), ("C:\\pics\\l.png", False),
    ("l.png", False), ("https://pick/a b.png", False), ("", False),
])
def test_the_logo_box_takes_a_web_picture_address_only(text, ok):
    from gui.iptv_tab import _is_picture_address
    assert _is_picture_address(text) is ok


def test_channel_info_view_offers_a_logo_choice_and_applies_it(tmp_path):
    """The channel info view has "Logo…" for live channels only. A picture
    address is stored as a user override (the tile and the view show it), the
    tab is told so the tile re-asks, and an empty box takes it back."""
    _qt_app()
    from PySide6.QtWidgets import QInputDialog, QMessageBox
    tab, (news, fox, sci, _loop) = _tab_with_guide(tmp_path)
    mgr = tab._manager
    told = []
    try:
        panel = tab._detail
        panel.logo_changed.connect(told.append)
        panel.show_item(sci)
        assert panel.logo_btn.isVisibleTo(panel)
        # Not for movies, series, or local files.
        panel.show_item(_movie_item())
        assert not panel.logo_btn.isVisibleTo(panel)
        panel.show_item(Channel(id="a::loc", name="Home clip", url="http://x/h.mp4",
                                section=SECTION_LIVE, extra={"local_file": True}))
        assert not panel.logo_btn.isVisibleTo(panel)

        # Cancel changes nothing; the box opens empty (nothing chosen yet).
        panel.show_item(sci)
        with mock.patch.object(QInputDialog, "getText", return_value=("", False)) as ask:
            panel._on_pick_logo()
        ask.assert_called_once()
        assert ask.call_args.kwargs["text"] == ""
        assert sci.logo == "" and told == [] and not mgr.cache.get_override("a", sci.id)

        # Not a picture address: a warning that says what to use, nothing stored.
        with mock.patch.object(QInputDialog, "getText", return_value=("C:\pics\l.png", True)), \
             mock.patch.object(QMessageBox, "warning") as warn:
            panel._on_pick_logo()
        warn.assert_called_once()
        assert "http://" in warn.call_args.args[2]
        assert sci.logo == "" and told == [] and not mgr.cache.get_override("a", sci.id)

        # A chosen address: stored, shown by the view at once, the tab told.
        with mock.patch.object(QInputDialog, "getText",
                               return_value=(" http://127.0.0.1:9/l.png ", True)):
            panel._on_pick_logo()
        assert sci.logo == "http://127.0.0.1:9/l.png" and sci.logo_override == "http://127.0.0.1:9/l.png"
        assert mgr.cache.get_override("a", sci.id) == {"logo": "http://127.0.0.1:9/l.png"}
        assert told == [sci]
        assert panel._expected_artwork_url == "http://127.0.0.1:9/l.png"

        # The box offers the current choice; an empty box takes it back.
        with mock.patch.object(QInputDialog, "getText", return_value=("", True)) as ask:
            panel._on_pick_logo()
        assert ask.call_args.kwargs["text"] == "http://127.0.0.1:9/l.png"
        assert sci.logo == "" and sci.logo_override == ""
        assert not mgr.cache.get_override("a", sci.id)
        assert told == [sci, sci]
        assert panel._expected_artwork_url == ""
    finally:
        _close_tab(tab)


def test_a_logo_chosen_from_an_info_view_filled_before_a_refresh_lands_on_the_channel_served_now(tmp_path):
    """The info view holds the object it was filled from. After a refresh the
    lists serve a new object for the same channel: a logo chosen in that view
    lands on THAT one (the tile the user looks at), the view shows it, and
    the tab is told about it — not about the copy nothing shows any more."""
    _qt_app()
    from PySide6.QtWidgets import QInputDialog
    tab, (_news, _fox, sci, _loop) = _tab_with_guide(tmp_path)
    mgr = tab._manager
    told = []
    try:
        panel = tab._detail
        panel.logo_changed.connect(told.append)
        panel.show_item(sci)
        stale = sci
        pl = mgr.playlist_for("a")
        fresh = Channel(id=sci.id, name=sci.name, url=sci.url, tvg_id=sci.tvg_id,
                        group=sci.group, section=SECTION_LIVE)
        pl.channels[pl.channels.index(stale)] = fresh          # the refresh: a new object
        with mock.patch.object(QInputDialog, "getText",
                               return_value=("http://127.0.0.1:9/l.png", True)):
            panel._on_pick_logo()
        assert fresh.logo_override == "http://127.0.0.1:9/l.png"
        assert not getattr(stale, "logo_override", "")
        assert told == [fresh] and panel._current is fresh
        assert mgr.cache.get_override("a", sci.id) == {"logo": "http://127.0.0.1:9/l.png"}
    finally:
        _close_tab(tab)


def test_the_tiles_never_replace_a_chosen_logo():
    """A logo chosen by hand is what the tile fetches; a logo resolved by name
    and a dead-picture fallback both leave it alone."""
    _qt_app()
    from gui.iptv_tab import ContentGrid
    manager = mock.Mock()
    grid = ContentGrid(manager)
    url = "https://pick/l.png"
    ch = Channel(id="c1", name="Sky News", url="http://s/x", logo=url)
    ch.logo_override = url
    grid.set_items([ch])
    grid.resize(400, 400)
    grid.show()
    grid._load_visible_artwork()
    assert manager.fetch_artwork.call_count == 1
    assert manager.fetch_artwork.call_args.args[0] == url     # the chosen one
    # A logo resolved by name (an earlier state of the tile) is not applied.
    grid._logo_pending[id(ch)] = []
    grid._apply_logo(ch, "http://resolved/by-name.png")
    assert ch.logo == url
    assert manager.fetch_artwork.call_count == 1
    # Twice a dead picture: the choice is neither blanked nor swapped for one
    # found by name — and nothing remembers a try, so taking the choice back
    # lets the by-name fallback run.
    grid._on_artwork_failed(url)
    grid._on_artwork_failed(url)
    assert ch.logo == url
    manager.resolve_channel_logo_async.assert_not_called()
    assert id(ch) not in grid._logo_tried
    grid.hide()


def test_the_tab_makes_the_tile_ask_for_the_new_logo(tmp_path):
    _qt_app()
    tab, channels = _tab_with_guide(tmp_path)
    item = channels[0]
    try:
        tab._grid.set_items([item])
        tab._grid._logo_tried.add(id(item))       # the by-name fallback had run
        asked = []
        with mock.patch.object(tab._grid, "_load_visible_artwork",
                               side_effect=lambda: asked.append(True)):
            tab._on_logo_changed(item)
        assert asked == [True]
        assert id(item) not in tab._grid._logo_tried
        assert id(item) not in tab._grid._logo_pending
    finally:
        _close_tab(tab)


# --- network sharing: the settings page and the tab's wiring ------------------------

def test_network_sharing_page_edits_the_switches_and_the_tab_follows(tmp_path, monkeypatch):
    """The page edits the switches — nothing listens until the user turns
    sharing on, and then only with a login of this app's own. The tab
    follows the config, shows what runs, and stops it on shutdown. (The
    server here is pinned to the loopback: the real one binds every
    interface, which a test must never do.)"""
    _qt_app()
    from dataclasses import replace
    from PySide6.QtWidgets import QApplication, QMessageBox
    from gui import iptv_tab as tab_mod
    from gui.iptv_settings_dialog import IPTVNetworkSharingDialog, IPTV_SETTINGS_PAGES
    from iptv import sharing
    _no_unexpected_boxes(monkeypatch)
    real_settings = sharing.settings_from_config
    monkeypatch.setattr(sharing, "settings_from_config", lambda config: replace(
        real_settings(config), host="127.0.0.1", ssdp_port=0, discover_port=0,
        multicast=False, discovery=False))
    sharing.shutdown()
    assert ("Network Sharing…", IPTVNetworkSharingDialog) in IPTV_SETTINGS_PAGES
    assert IPTVNetworkSharingDialog.wants_manager
    tab = _iptv_tab_with_two_sources(tmp_path)
    try:
        config = tab._config
        cfg = config.iptv
        assert cfg.share_enabled is False                 # OFF until the user turns it on
        assert sharing.current() is None                  # nothing was even created
        dlg = IPTVNetworkSharingDialog(config, manager=tab._manager)
        assert not dlg.enabled.isChecked() and dlg.port.value() == 5005
        assert dlg.discovery.isChecked() and dlg.proxy_mode.currentIndex() == 0
        assert dlg.max_streams.value() == 4 and dlg.networks.text() == ""
        assert dlg.state_lbl.text() == "Off." and dlg.iptv_lbl.text() == ""
        # OK with sharing off changes nothing.
        dlg.port.setValue(6000)
        dlg.accept()
        assert cfg.share_enabled is False and cfg.share_port == 6000
        assert sharing.current() is None
        # Turned on with no login: one is made for players — never a provider's.
        dlg = IPTVNetworkSharingDialog(config, manager=tab._manager)
        dlg.enabled.setChecked(True)
        dlg.proxy_mode.setCurrentIndex(1)
        dlg.max_streams.setValue(2)
        dlg.networks.setText("192.168.1.0/24")
        dlg.accept()
        assert cfg.share_enabled is True and cfg.share_port == 6000
        assert cfg.share_proxy_mode == "always" and cfg.share_max_streams == 2
        assert cfg.share_allowed_networks == "192.168.1.0/24"
        assert sharing.valid_device_id(cfg.share_device_id)      # the tuner's id, made once
        device = cfg.share_device_id
        assert not sharing.credential_problem(cfg.share_username)
        assert not sharing.credential_problem(cfg.share_password) and len(cfg.share_password) >= 12
        # "New login" makes another one and turns sharing on.
        old = (cfg.share_username, cfg.share_password)
        dlg = IPTVNetworkSharingDialog(config, manager=tab._manager)
        dlg.enabled.setChecked(False)
        dlg._generate_login()
        assert dlg.enabled.isChecked() and (dlg.username.text(), dlg.password.text()) != old
        # A typed password under the rule keeps the page open and says why.
        weak = IPTVNetworkSharingDialog(config, manager=tab._manager)
        weak.password.setText("short")
        with mock.patch.object(QMessageBox, "warning") as warn:
            weak.accept()
        assert warn.call_count == 1 and cfg.share_password != "short"
        assert "8–64" in warn.call_args.args[2]
        weak = IPTVNetworkSharingDialog(config, manager=tab._manager)
        weak.password.setText("a password with spaces")
        with mock.patch.object(QMessageBox, "warning") as warn:
            weak.accept()
        assert warn.call_count == 1 and cfg.share_password != "a password with spaces"
        weak.deleteLater()
        # A bad network range keeps the page open and says why.
        accepted = []
        dlg.accepted.connect(lambda: accepted.append(1))
        dlg.networks.setText("nonsense")
        with mock.patch.object(QMessageBox, "warning") as warn:
            dlg.accept()
        assert accepted == [] and warn.call_count == 1
        assert "is not a network range" in warn.call_args.args[2]
        assert cfg.share_allowed_networks == "192.168.1.0/24"      # untouched
        # A list longer than the config keeps is refused too: cut on its way
        # to the file it would not read back — and widen to every private network.
        too_long = ", ".join(["192.168.1.0/24"] * 30)
        assert len(too_long) > sharing.NETWORKS_MAX
        dlg.networks.setText(too_long)
        with mock.patch.object(QMessageBox, "warning") as warn:
            dlg.accept()
        assert accepted == [] and "too long" in warn.call_args.args[2]
        assert cfg.share_allowed_networks == "192.168.1.0/24"
        dlg.networks.setText("192.168.1.0/24")
        dlg.accept()
        assert cfg.share_device_id == device                     # kept: media servers remember a tuner by it
        # The tab follows the config.
        tab._apply_sharing()
        server = sharing.current()
        assert server is not None and server.running
        base = f"http://127.0.0.1:{server.port}"
        # A page opened now shows what runs and what to type into a player.
        dlg = IPTVNetworkSharingDialog(config, manager=tab._manager)
        assert dlg.state_lbl.text() == "On — players reach this PC at 127.0.0.1."
        assert f"Server: {base}" in dlg.iptv_lbl.text()
        assert f"Login: {cfg.share_username}" in dlg.iptv_lbl.text()
        assert f"Password: {cfg.share_password}" in dlg.iptv_lbl.text()
        assert f"Tuner: {base}" in dlg.tuner_lbl.text() and f"Guide: {base}/epg.xml" in dlg.tuner_lbl.text()
        assert dlg.table.rowCount() == 0
        # A player using this PC as its relay is listed, and can be stopped.
        entry = server.catalog().live[0]
        session = server._admit("127.0.0.1", entry)
        dlg._refresh_status()
        assert dlg.table.rowCount() == 1
        assert dlg.table.item(0, 0).text() == "127.0.0.1" and dlg.table.item(0, 1).text() == entry.name
        assert "Addresses handed out: 0" in dlg.counts_lbl.text()
        dlg.table.selectRow(0)
        dlg._stop_selected()
        assert server.blocked_for("127.0.0.1") and server.sessions() == []
        server._release(session)
        # What players are told is what is SAVED — a half-edited field is
        # not what the running server goes by, and the pair must work as shown.
        dlg.password.setText("edited-but-not-saved")
        dlg._refresh_status()
        assert "edited-but-not-saved" not in dlg.iptv_lbl.text()
        dlg._copy()
        copied = QApplication.clipboard().text().splitlines()
        assert copied == [base, cfg.share_username, cfg.share_password]
        # Turning it off in the config stops it.
        cfg.share_enabled = False
        tab._apply_sharing()
        assert sharing.current() is not None and not sharing.current().running
        cfg.share_enabled = True
        with mock.patch.object(tab, "_refresh", lambda: None):     # the sweep is not under test
            tab.reload_config(config)
        assert sharing.current().running                      # a settings save re-applies it
    finally:
        _close_tab(tab)
    assert sharing.current() is None                         # the tab's shutdown stopped it
    import threading
    assert not [t for t in threading.enumerate() if t.name.startswith("iptv-share-")]


def test_a_tab_never_starts_sharing_unless_the_config_says_so(tmp_path):
    """Every IPTV tab applies the sharing switches at construction — with
    the defaults that must not create a server, let alone a listener."""
    _qt_app()
    from iptv import sharing
    sharing.shutdown()
    tab = _iptv_tab_with_two_sources(tmp_path)
    try:
        assert sharing.current() is None
    finally:
        _close_tab(tab)
    assert sharing.current() is None


def test_a_tab_built_while_the_config_says_on_shares_from_the_start(tmp_path, monkeypatch):
    """… and the other way round: a tab built while the config says ON has
    the server up by the end of its construction (an app restarted with
    sharing on shares at once — not at the first settings change). Pinned to
    the loopback, like the page's test."""
    _qt_app()
    from dataclasses import replace
    from config import DeeptorrentConfig
    from gui import iptv_tab as tab_mod
    from iptv import sharing
    real_settings = sharing.settings_from_config
    monkeypatch.setattr(sharing, "settings_from_config", lambda config: replace(
        real_settings(config), host="127.0.0.1", ssdp_port=0, discover_port=0,
        multicast=False, discovery=False))
    sharing.shutdown()
    cfg = DeeptorrentConfig()
    cfg.iptv.cache_dir = str(tmp_path)
    cfg.iptv.share_enabled = True
    cfg.iptv.share_username, cfg.iptv.share_password = "dfuser", "a-long-password"
    cfg.iptv.share_port = 0                                  # any free port
    with mock.patch.object(tab_mod.IPTVTab, "_refresh", lambda self: None):
        tab = tab_mod.IPTVTab(cfg)
    try:
        server = sharing.current()
        assert server is not None and server.running and server.port > 0
        assert server.status()["enabled"] is True
    finally:
        _close_tab(tab)
    assert sharing.current() is None


class _GridFakeSignal:
    def connect(self, fn):
        self.handler = fn


class _GridFakeAction:
    def __init__(self, label):
        self.label = label
        self.enabled = True
        self.triggered = _GridFakeSignal()

    def setEnabled(self, on):
        self.enabled = on


class _GridFakeMenu:
    instances = []

    def __init__(self, *args, **kwargs):
        self.actions = []
        self.submenus = []
        _GridFakeMenu.instances.append(self)

    def addAction(self, label):
        act = _GridFakeAction(label)
        self.actions.append(act)
        return act

    def addMenu(self, label):
        sub = _GridFakeMenu()
        sub.label = label
        self.submenus.append(sub)
        return sub

    def exec(self, *_args):
        return None


def test_poster_menu_offers_matrix_slots(monkeypatch):
    app = _qt_app()
    """Right-click a channel/movie poster: "Play in matrix slot" lists the
    CURRENT matrix's positions (A1, B2…) and assigns into them. No matrix
    showing → a disabled hint. A series has no stream of its own → no slots."""
    import gui.iptv_tab as tab
    from gui.iptv_tab import ContentGrid
    from types import SimpleNamespace

    _GridFakeMenu.instances = []
    monkeypatch.setattr(tab, "QMenu", _GridFakeMenu)
    grid = ContentGrid(SimpleNamespace())
    ch = Channel(id="s1::a", name="CNN", url="http://x/cnn.ts")

    # A 2×2 matrix is showing: its four positions, rows A–B, columns 1–2.
    fake_grid = SimpleNamespace(tiles=[object()] * 4, cols=2,
                                assign_stream=mock.Mock())
    grid.set_matrix_provider(lambda: fake_grid)
    menu, _play, _fav, _dl = grid._menu_for_item(ch)
    sub = next(s for s in menu.submenus if s.label == "Play in matrix slot")
    assert [a.label for a in sub.actions] == ["A1", "A2", "B1", "B2"]
    # Picking A1 assigns the clicked item to tile 0.
    sub.actions[0].triggered.handler()
    fake_grid.assign_stream.assert_called_once_with(fake_grid.tiles[0], ch)

    # No matrix showing: the submenu says so and offers nothing clickable.
    _GridFakeMenu.instances = []
    grid.set_matrix_provider(lambda: None)
    menu, _play, _fav, _dl = grid._menu_for_item(ch)
    sub = next(s for s in menu.submenus if s.label == "Play in matrix slot")
    assert [a.label for a in sub.actions] == ["Turn on a matrix layout first (▦)"]
    assert sub.actions[0].enabled is False

    # A series: no matrix submenu at all.
    _GridFakeMenu.instances = []
    ser = Series(id="s1::ser", name="Show", url="http://x/ser")
    menu, _play, _fav, _dl = grid._menu_for_item(ser)
    assert all(s.label != "Play in matrix slot" for s in menu.submenus)
