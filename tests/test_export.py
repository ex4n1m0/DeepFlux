"""Lineup and favorites exports (iptv.export): what the Play tab lists as one
M3U playlist, and one .strm file per favorite.

Qt-free and offline. The rules pinned here: an export follows the lists
(their order, without what a source's hide patterns remove), a name can
never break out of the playlist or out of the folder it is written to, and
two favorites that share a name never overwrite each other.
"""
from __future__ import annotations

import os
from unittest import mock

import pytest

from iptv import export
from iptv.manager import IPTVManager
from iptv.models import (Channel, Episode, Movie, Playlist, PlaylistSource,
                         Series, make_id)


@pytest.fixture(autouse=True)
def _offline():
    with mock.patch("requests.Session.request", side_effect=OSError("offline")), \
         mock.patch("requests.get", side_effect=OSError("offline")):
        yield


@pytest.fixture
def make_mgr(tmp_path):
    made = []

    def _make(*sources):
        mgr = IPTVManager(sources=list(sources), tmdb_api_key="", data_dir=str(tmp_path))
        made.append(mgr)
        return mgr
    yield _make
    for m in made:
        m.shutdown()


def _source(sid, **kw):
    kw.setdefault("name", sid.upper())
    return PlaylistSource(id=sid, **kw)


def _load(mgr, source, channels=(), movies=(), series=()):
    """Install a loaded playlist with REAL entry ids (``<source>::<hash>``)."""
    pl = Playlist(source_id=source.id)
    for row in channels:
        fields = {k: v for k, v in row.items() if k != "name"}
        pl.channels.append(Channel(id=make_id(source.id, row["name"]), name=row["name"], **fields))
    for row in movies:
        fields = {k: v for k, v in row.items() if k != "name"}
        pl.movies.append(Movie(id=make_id(source.id, row["name"]), **fields, name=row["name"]))
    for row in series:
        fields = {k: v for k, v in row.items() if k != "name"}
        pl.series.append(Series(id=make_id(source.id, row["name"]), **fields, name=row["name"]))
    mgr._playlists[source.id] = pl
    mgr._active_source_id = source.id
    return pl


# -- file names ----------------------------------------------------------------------

def test_a_file_name_loses_what_a_name_cannot_hold():
    assert export.safe_name('a<b>:c"d/e\\f|g?h*i') == "abcdefghi"
    assert export.safe_name("News\x00\x1f24\n") == "News24"
    assert export.safe_name("  News 24...  ") == "News 24"
    # No way out of the folder, whichever separator the name carries — and no
    # dot-name either (leading dots go the way of trailing ones).
    assert export.safe_name("../../etc/passwd") == "etcpasswd"
    assert export.safe_name(r"..\..\evil") == "evil"
    assert export.safe_name(".hidden") == "hidden"
    assert export.safe_name("") == "Untitled"
    assert export.safe_name(None) == "Untitled"
    assert export.safe_name("///") == "Untitled"
    assert export.safe_name(" . ") == "Untitled"


def test_a_file_name_avoids_the_devices_and_stays_short():
    assert export.safe_name("CON") == "_CON"
    assert export.safe_name("con.txt") == "_con.txt"
    assert export.safe_name("COM1") == "_COM1"
    assert export.safe_name("LPT9.log") == "_LPT9.log"
    assert export.safe_name("COM0") == "COM0"          # not a device
    assert export.safe_name("CONSOLE") == "CONSOLE"
    long = export.safe_name("n" * 500)
    assert 0 < len(long) <= export.NAME_MAX
    assert export.safe_name("ab " + "x" * 300).startswith("ab x")
    # Cut inside the bound, and never left ending on a dot or a space.
    assert export.safe_name("ab " * 200) == ("ab " * 40).strip()
    # Windows names COM¹, COM² and COM³ (and LPT¹…) as devices as well.
    assert export.safe_name("COM¹") == "_COM¹"
    assert export.safe_name("lpt².log") == "_lpt².log"
    assert export.safe_name("LPT³.strm") == "_LPT³.strm"
    assert export.safe_name("COM⁴") == "COM⁴"              # ⁴ and up are no devices
    assert export.safe_name("COM¹0") == "COM¹0"            # … nor with a digit behind


# -- the lineup ----------------------------------------------------------------------

def test_the_lineup_lists_the_visible_entries_in_their_order(make_mgr):
    s1 = _source("s1", exclude_groups="Radio")
    s2 = _source("s2", kind="xtream", user_agent="Player/1", referer="http://r/")
    off = _source("off", enabled=False)
    mgr = make_mgr(s1, s2, off)
    _load(mgr, s1, channels=[
        {"name": "News A", "url": "http://x/A", "tvg_id": "a.tv", "tvg_name": "A name",
         "logo": "http://l/a.png", "group": "News"},
        {"name": "Radio B", "url": "http://x/B", "group": "Radio"},       # hidden by the pattern
    ], movies=[{"name": "Film M", "url": "http://x/M", "group": "VOD|Movies"}])
    _load(mgr, s2, channels=[{"name": "Chan C", "url": "http://x/C", "group": "News",
                              "extra": {"extvlcopt": ["http-user-agent=Own/2"]}}])
    # A disabled source is not exported even when something is loaded for it.
    _load(mgr, off, channels=[{"name": "Off", "url": "http://x/O"}])
    assert export.m3u_text(mgr) == "\n".join([
        "#EXTM3U",
        '#EXTINF:-1 group-title="News" tvg-logo="http://l/a.png" tvg-id="a.tv" tvg-name="A name",News A',
        "http://x/A",
        '#EXTINF:-1 group-title="VOD|Movies" tvg-logo="",Film M',
        "http://x/M",
        '#EXTINF:-1 group-title="News" tvg-logo="",Chan C',
        "#EXTVLCOPT:http-user-agent=Own/2",        # the entry's own beats the source's
        "#EXTVLCOPT:http-referrer=http://r/",
        "http://x/C",
    ]) + "\n"


def test_the_lineup_follows_the_chosen_order_and_one_source_only(make_mgr):
    s1, s2 = _source("s1"), _source("s2")
    mgr = make_mgr(s1, s2)
    _load(mgr, s1, channels=[{"name": "Chan 12", "url": "http://x/B", "extra": {"tvg-chno": "12"}},
                             {"name": "Chan 5", "url": "http://x/A", "extra": {"tvg-chno": "5"}}])
    _load(mgr, s2, channels=[{"name": "Zed", "url": "http://x/Z"}])
    assert mgr.set_sort_mode("chno") is True
    lines = export.m3u_text(mgr, source_id="s1").splitlines()
    assert [line for line in lines if line.startswith("http")] == ["http://x/A", "http://x/B"]
    assert "Zed" not in export.m3u_text(mgr, source_id="s1")
    # A source nothing is loaded for contributes nothing.
    assert export.m3u_text(mgr, source_id="nope") == "#EXTM3U\n"


def test_a_name_cannot_break_the_playlist_and_an_entry_without_an_address_is_skipped(make_mgr):
    s1 = _source("s1")
    mgr = make_mgr(s1)
    _load(mgr, s1, channels=[
        {"name": 'Evil"\r\nhttp://x/INJECTED', "url": "http://x/E", "group": 'G"\nH'},
        {"name": "No address", "url": ""},
    ])
    assert export.m3u_text(mgr).splitlines() == [
        "#EXTM3U",
        "#EXTINF:-1 group-title=\"G' H\" tvg-logo=\"\",Evil' http://x/INJECTED",
        "http://x/E",
    ]


# -- favorites -----------------------------------------------------------------------

def _favorites(mgr, s1):
    return _load(mgr, s1,
                 channels=[{"name": "News A", "url": "http://x/A", "favorite": True},
                           {"name": "Skip Me", "url": "http://x/S"}],
                 movies=[{"name": "Film M", "url": "http://x/M", "favorite": True}],
                 series=[{"name": "Show", "favorite": True, "episodes": [
                     Episode(season=1, episode=1, title="Pilot", url="http://x/E1"),
                     Episode(season=1, episode=2, url="http://x/E2"),
                     Episode(season=1, episode=3, title="No address", url="")]},
                     {"name": "Not Loved", "episodes": [
                         Episode(season=1, episode=1, url="http://x/N1")]}])


def test_favorites_become_files_and_a_series_a_folder(make_mgr):
    mgr = make_mgr(_source("s1"))
    _favorites(mgr, mgr.sources[0])
    assert export.strm_files(mgr) == [
        ("News A.strm", "http://x/A"),
        ("Film M.strm", "http://x/M"),
        ("Show/S01E01 - Pilot.strm", "http://x/E1"),
        ("Show/S01E02.strm", "http://x/E2"),
    ]


def test_equal_names_never_overwrite_each_other_and_files_stay_inside_the_folder(make_mgr, tmp_path):
    s1, s2 = _source("s1"), _source("s2")
    mgr = make_mgr(s1, s2)
    _load(mgr, s1, channels=[{"name": "News", "url": "http://x/1", "favorite": True},
                             {"name": r"..\..\evil", "url": "http://x/e", "favorite": True}])
    _load(mgr, s2, channels=[{"name": "news", "url": "http://x/2", "favorite": True}])
    files = export.strm_files(mgr)
    assert [rel for rel, _ in files] == ["News.strm", "evil.strm", "news (2).strm"]
    assert export.strm_files(mgr, source_id="s2") == [("news.strm", "http://x/2")]

    out = tmp_path / "chosen" / "DeepFlux Favorites"
    written = export.write_strm(mgr, str(out))
    assert sorted(os.path.relpath(p, out).replace("\\", "/") for p in written) == [
        "News.strm", "evil.strm", "news (2).strm"]
    assert (out / "News.strm").read_bytes() == b"http://x/1\n"
    assert (out / "news (2).strm").read_bytes() == b"http://x/2\n"
    assert sorted(os.listdir(out)) == ["News.strm", "evil.strm", "news (2).strm"]
    assert sorted(os.listdir(tmp_path / "chosen")) == ["DeepFlux Favorites"]


def test_series_files_are_written_into_their_folder(make_mgr, tmp_path):
    mgr = make_mgr(_source("s1"))
    _favorites(mgr, mgr.sources[0])
    out = tmp_path / "out"
    written = export.write_strm(mgr, str(out))
    assert sorted(os.path.relpath(p, out).replace("\\", "/") for p in written) == [
        "Film M.strm", "News A.strm", "Show/S01E01 - Pilot.strm", "Show/S01E02.strm"]
    assert (out / "Show" / "S01E02.strm").read_text(encoding="utf-8") == "http://x/E2\n"
    assert not (out / "Not Loved").exists()


def test_long_titles_are_shortened_to_fit_the_path_instead_of_stopping_the_export(make_mgr, tmp_path):
    """A series title and an episode title of the full 120 characters do not
    fit under one folder (Windows stops at 260 characters): that used to stop
    the export half-way. The names are shortened from the file back and
    every file is written, with its own address."""
    s1 = _source("s1")
    mgr = make_mgr(s1)
    episodes = [Episode(season=1, episode=n, title=f"Part {last} " + "e" * export.NAME_MAX,
                        url=f"http://x/{n}.mp4") for n, last in enumerate("xyz", 1)]
    _load(mgr, s1, series=[{"name": "Series " + "t" * export.NAME_MAX, "favorite": True,
                            "episodes": episodes}])
    out = tmp_path / "deep" / "folder" / "names"
    written = export.write_strm(mgr, str(out), s1.id)
    assert len(written) == 3 and len(set(written)) == 3
    assert all(len(p) <= export.PATH_MAX for p in written)
    assert sorted(open(p, encoding="utf-8").read() for p in written) == [
        f"http://x/{n}.mp4\n" for n in (1, 2, 3)]
    names = sorted(os.path.basename(p) for p in written)
    # The file names are cut from the back: their beginning — the episode
    # number — and their extension are what is left.
    assert [n[:9] for n in names] == ["S01E01 - ", "S01E02 - ", "S01E03 - "]
    assert all(n.endswith(".strm") and 17 <= len(n) < 20 for n in names)
    # The series' folder is still the series' (shortened too), and each file sits in it.
    assert len({os.path.dirname(p) for p in written}) == 1
    assert os.path.basename(os.path.dirname(written[0])).startswith("Series tttt")


def test_a_long_name_is_cut_to_fit_and_keeps_its_extension():
    """The path is brought under the limit by shortening the name from the
    back, by exactly as much as needed — and what is left is still a
    ``.strm`` file (the first cut of this dropped the extension's dot:
    ``Titlestrm``). A name gives no more than down to a dozen characters;
    under a folder too deep for any name the write then fails and is
    reported."""
    deep = "C:\\" + "f" * 150
    used = set()
    path = export._fit_under(deep, "a" * 100 + ".strm", used)
    assert len(path) == export.PATH_MAX
    stem, ext = os.path.basename(path).rsplit(".", 1)
    assert ext == "strm" and stem == "a" * (export.PATH_MAX - len(deep) - 1 - len(".strm"))
    assert used == {path.lower()}
    # An ordinary name is untouched.
    assert export._fit_under(deep, "ab.strm", set()) == os.path.join(deep, "ab.strm")
    # A folder too deep for any name: the name stops at its dozen characters.
    too_deep = "C:\\" + "h" * 240
    path = export._fit_under(too_deep, "a" * 100 + ".strm", set())
    assert os.path.basename(path) == "a" * 12 + ".strm" and len(path) > export.PATH_MAX


def test_two_names_cut_to_the_same_beginning_never_overwrite_each_other(make_mgr, tmp_path):
    """Two favorites whose names differ only at the end: cutting both to the
    same length makes them the same file name — the second one is counted
    up, and each keeps its own address."""
    s1 = _source("s1")
    mgr = make_mgr(s1)
    _load(mgr, s1, channels=[{"name": "N" * 118 + last, "url": f"http://x/{last}", "favorite": True}
                             for last in "xy"])
    out = tmp_path / ("d" * 100)
    written = export.write_strm(mgr, str(out), s1.id)
    assert len(written) == 2 and len(set(written)) == 2
    assert all(len(p) <= export.PATH_MAX for p in written)
    first, second = (os.path.basename(p) for p in written)
    assert first == "N" * (len(first) - len(".strm")) + ".strm"       # the cut one
    assert second == first[:-len(".strm")][:-4] + " (2).strm"         # … and the next one
    assert sorted(open(p, encoding="utf-8").read() for p in written) == ["http://x/x\n", "http://x/y\n"]


def test_a_file_that_cannot_be_written_is_reported_and_the_rest_is_written(make_mgr, tmp_path):
    """A favorite whose file cannot be written must neither stop the export
    half-way nor pass silently: the others are written and the caller is
    told which file failed — or, when the caller did not ask to be told, the
    error is raised once the rest is written. A failure names the file,
    never the address."""
    s1 = _source("s1")
    mgr = make_mgr(s1)
    _favorites(mgr, s1)
    out = tmp_path / "blocked"
    out.mkdir()
    (out / "Show").write_text("a file where the series' folder must go", encoding="utf-8")
    failures = []
    written = export.write_strm(mgr, str(out), s1.id, failures=failures)
    assert sorted(os.path.basename(p) for p in written) == ["Film M.strm", "News A.strm"]
    assert (out / "News A.strm").read_bytes() == b"http://x/A\n"
    assert len(failures) == 2                             # both episodes of that series
    assert failures[0].startswith("S01E01 - Pilot.strm (") and failures[0].endswith(")")
    assert failures[1].startswith("S01E02.strm (") and "http://" not in "".join(failures)

    out2 = tmp_path / "blocked2"
    out2.mkdir()
    (out2 / "Show").write_text("in the way", encoding="utf-8")
    with pytest.raises(OSError) as caught:
        export.write_strm(mgr, str(out2), s1.id)
    assert "S01E01 - Pilot.strm (" in str(caught.value)
    assert (out2 / "News A.strm").is_file() and (out2 / "Film M.strm").is_file()
