"""item_address — the address an IPTV entry shows: the containing folder for
a local file, the URL for a remote one, Xtream logins masked. Qt-free."""

from iptv.models import Channel, Movie, PlaylistSource, item_address


def _src(kind="m3u_url", **kw):
    return PlaylistSource(id="s", name="S", kind=kind, **kw)


def test_remote_url_is_shown_as_is():
    ch = Channel(id="s::a", name="A", url="http://cdn.example/live/1.ts")
    assert item_address(ch, _src()) == "http://cdn.example/live/1.ts"
    # No source known: the URL is the address, nothing breaks.
    assert item_address(ch, None) == "http://cdn.example/live/1.ts"


def test_local_folder_shows_the_folder():
    ch = Channel(id="s::a", name="A", url=r"D:\Videos\Movies\x.mkv")
    assert item_address(ch, _src(kind="local_folder", url=r"D:\Videos")) == r"D:\Videos\Movies"
    # A file sitting directly in the root: the root is the folder.
    root_file = Channel(id="s::b", name="B", url=r"D:\Videos\y.mkv")
    assert item_address(root_file, _src(kind="local_folder", url=r"D:\Videos")) == r"D:\Videos"


def test_a_local_path_anywhere_shows_its_folder():
    # An m3u list can carry a local path — it is a folder address, not a URL.
    mv = Movie(id="s::m", name="M", url=r"\\server\share\film.mp4")
    assert item_address(mv, _src(kind="m3u_file", url="C:/lists/a.m3u")) == r"\\server\share"


def test_xtream_credentials_are_masked():
    src = _src(kind="xtream", username="user123", password="hunter2")
    ch = Channel(id="s::a", name="A",
                 url="http://host:8080/live/user123/hunter2/42.ts")
    assert item_address(ch, src) == "http://host:8080/live/\u2022\u2022\u2022/\u2022\u2022\u2022/42.ts"
    # Only the username is stored: only it is masked.
    assert item_address(ch, _src(kind="xtream", username="user123", password="")) == \
        "http://host:8080/live/\u2022\u2022\u2022/hunter2/42.ts"
    # Nothing stored on the source: the address is shown as it is.
    assert item_address(ch, _src(kind="xtream")) == \
        "http://host:8080/live/user123/hunter2/42.ts"


def test_no_address_is_no_line():
    ch = Channel(id="s::a", name="A", url="")
    assert item_address(ch, _src()) == ""
