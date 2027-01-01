"""Unit tests for the TorrentEngine."""

import os
import tempfile
import time
from unittest.mock import MagicMock

import libtorrent as lt
import pytest

from engine import TorrentEngine


@pytest.fixture
def engine():
    with TorrentEngine() as eng:
        yield eng


def test_session_created(engine):
    assert engine.list_torrents() == []


def test_add_magnet_and_list(engine):
    # Big Buck Bunny magnet link (public domain)
    magnet = (
        "magnet:?xt=urn:btih:dd8255ecdc7ca55fb0bbf81323d87062ec9b3ee0"
        "&dn=Big+Buck+Bunny&tr=udp%3A%2F%2Ftracker.example.com%3A80"
    )
    with tempfile.TemporaryDirectory() as tmpdir:
        info_hash = engine.add_magnet(magnet, tmpdir, "Movies")
        assert isinstance(info_hash, str)
        assert len(info_hash) == 40

        torrents = engine.list_torrents()
        assert len(torrents) == 1
        assert torrents[0]["info_hash"] == info_hash
        assert torrents[0]["category"] == "Movies"
        assert torrents[0]["save_path"] == tmpdir


def test_pause_resume(engine):
    magnet = (
        "magnet:?xt=urn:btih:dd8255ecdc7ca55fb0bbf81323d87062ec9b3ee0"
        "&dn=Big+Buck+Bunny&tr=udp%3A%2F%2Ftracker.example.com%3A80"
    )
    with tempfile.TemporaryDirectory() as tmpdir:
        info_hash = engine.add_magnet(magnet, tmpdir, "Movies")
        assert engine.pause(info_hash) is True
        time.sleep(0.2)
        status = engine.get_torrent_status(info_hash)
        assert status["paused"] is True

        assert engine.resume(info_hash) is True
        time.sleep(0.2)
        status = engine.get_torrent_status(info_hash)
        assert status["paused"] is False


def test_remove(engine):
    magnet = (
        "magnet:?xt=urn:btih:dd8255ecdc7ca55fb0bbf81323d87062ec9b3ee0"
        "&dn=Big+Buck+Bunny&tr=udp%3A%2F%2Ftracker.example.com%3A80"
    )
    with tempfile.TemporaryDirectory() as tmpdir:
        info_hash = engine.add_magnet(magnet, tmpdir, "Movies")
        assert engine.remove(info_hash) is True
        assert engine.list_torrents() == []


def test_set_file_priority_needs_metadata(engine):
    magnet = (
        "magnet:?xt=urn:btih:dd8255ecdc7ca55fb0bbf81323d87062ec9b3ee0"
        "&dn=Big+Buck+Bunny&tr=udp%3A%2F%2Ftracker.example.com%3A80"
    )
    with tempfile.TemporaryDirectory() as tmpdir:
        info_hash = engine.add_magnet(magnet, tmpdir, "Movies")
        # Metadata not available yet, so this should fail
        with pytest.raises(Exception):
            engine.set_file_priority(info_hash, 0, 0)


def test_add_tracker_and_swarm_stats(engine):
    magnet = (
        "magnet:?xt=urn:btih:dd8255ecdc7ca55fb0bbf81323d87062ec9b3ee0"
        "&dn=Big+Buck+Bunny&tr=udp%3A%2F%2Ftracker.example.com%3A80"
    )
    with tempfile.TemporaryDirectory() as tmpdir:
        info_hash = engine.add_magnet(magnet, tmpdir, "Movies")
        assert engine.add_tracker(info_hash, "http://tracker.openbittorrent.com:80/announce") is True
        time.sleep(0.2)
        stats = engine.get_swarm_stats(info_hash)
        assert stats["info_hash"] == info_hash
        assert "trackers" in stats
        assert "peers" in stats
        assert "dht_nodes" in stats
        assert "piece_availability_histogram" in stats


def test_duplicate_magnet_rejected(engine):
    magnet = (
        "magnet:?xt=urn:btih:dd8255ecdc7ca55fb0bbf81323d87062ec9b3ee0"
        "&dn=Big+Buck+Bunny&tr=udp%3A%2F%2Ftracker.example.com%3A80"
    )
    with tempfile.TemporaryDirectory() as tmpdir:
        engine.add_magnet(magnet, tmpdir, "Movies")
        with pytest.raises(Exception, match="already in the list"):
            engine.add_magnet(magnet, tmpdir, "TV")
        # The existing record is untouched (category not overwritten).
        assert engine.list_torrents()[0]["category"] == "Movies"


def test_add_magnet_paused(engine):
    magnet = (
        "magnet:?xt=urn:btih:dd8255ecdc7ca55fb0bbf81323d87062ec9b3ee0"
        "&dn=Big+Buck+Bunny&tr=udp%3A%2F%2Ftracker.example.com%3A80"
    )
    with tempfile.TemporaryDirectory() as tmpdir:
        info_hash = engine.add_magnet(magnet, tmpdir, "Movies", paused=True)
        time.sleep(0.2)
        assert engine.get_torrent_status(info_hash)["paused"] is True


def test_status_includes_eta(engine):
    magnet = (
        "magnet:?xt=urn:btih:dd8255ecdc7ca55fb0bbf81323d87062ec9b3ee0"
        "&dn=Big+Buck+Bunny&tr=udp%3A%2F%2Ftracker.example.com%3A80"
    )
    with tempfile.TemporaryDirectory() as tmpdir:
        info_hash = engine.add_magnet(magnet, tmpdir, "Movies")
        status = engine.get_torrent_status(info_hash)
        assert "eta" in status  # None until downloading


def test_stream_helpers_need_metadata(engine):
    magnet = (
        "magnet:?xt=urn:btih:dd8255ecdc7ca55fb0bbf81323d87062ec9b3ee0"
        "&dn=Big+Buck+Bunny&tr=udp%3A%2F%2Ftracker.example.com%3A80"
    )
    with tempfile.TemporaryDirectory() as tmpdir:
        info_hash = engine.add_magnet(magnet, tmpdir, "Movies")
        # Metadata not available yet: prefix is empty, window is a no-op.
        assert engine.get_file_prefix(info_hash, 0) == (0, 0)
        assert engine.set_stream_window(info_hash, 0, 1 << 20) is False


def test_super_seeding_flag_roundtrip(engine):
    magnet = (
        "magnet:?xt=urn:btih:dd8255ecdc7ca55fb0bbf81323d87062ec9b3ee0"
        "&dn=Big+Buck+Bunny&tr=udp%3A%2F%2Ftracker.example.com%3A80"
    )
    with tempfile.TemporaryDirectory() as tmpdir:
        info_hash = engine.add_magnet(magnet, tmpdir, "Movies", paused=True)
        assert engine.get_torrent_status(info_hash)["super_seeding"] is False
        assert engine.set_super_seeding(info_hash, True) is True
        assert engine.get_torrent_status(info_hash)["super_seeding"] is True
        assert engine.set_super_seeding(info_hash, False) is True
        assert engine.get_torrent_status(info_hash)["super_seeding"] is False


def test_per_torrent_upload_limit_roundtrip(engine):
    magnet = (
        "magnet:?xt=urn:btih:dd8255ecdc7ca55fb0bbf81323d87062ec9b3ee0"
        "&dn=Big+Buck+Bunny&tr=udp%3A%2F%2Ftracker.example.com%3A80"
    )
    with tempfile.TemporaryDirectory() as tmpdir:
        info_hash = engine.add_magnet(magnet, tmpdir, "Movies", paused=True)
        # Never set: libtorrent reports -1; the status dict normalizes to 0.
        assert engine.get_torrent_status(info_hash)["upload_limit"] == 0
        assert engine.set_torrent_upload_limit(info_hash, 50) is True
        assert engine.get_torrent_status(info_hash)["upload_limit"] == 50 * 1024
        # 0 = back to unlimited.
        assert engine.set_torrent_upload_limit(info_hash, 0) is True
        assert engine.get_torrent_status(info_hash)["upload_limit"] == 0


def test_resume_data_roundtrip():
    magnet = (
        "magnet:?xt=urn:btih:dd8255ecdc7ca55fb0bbf81323d87062ec9b3ee0"
        "&dn=Big+Buck+Bunny&tr=udp%3A%2F%2Ftracker.example.com%3A80"
    )
    with tempfile.TemporaryDirectory() as tmpdir:
        with TorrentEngine() as eng:
            info_hash = eng.add_magnet(magnet, tmpdir, "Movies")
            # The seeding controls ride the resume data — set them before the
            # export so the restart below proves they survive it.
            eng.set_super_seeding(info_hash, True)
            eng.set_torrent_upload_limit(info_hash, 250)
            blobs = eng.export_resume_data(timeout=5)
        assert info_hash in blobs
        with TorrentEngine() as eng2:
            restored = eng2.add_magnet(magnet, tmpdir, "Movies", resume=blobs[info_hash])
            assert restored == info_hash
            status = eng2.get_torrent_status(info_hash)
            assert status["super_seeding"] is True
            assert status["upload_limit"] == 250 * 1024
            # Corrupt resume data falls back to a normal add.
            other = magnet.replace("dd8255", "dd8256")[:-1] + "a"
            assert eng2.add_magnet(other, tmpdir, "TV", resume=b"junk")


def test_state_manager_resume_files(tmp_path):
    from engine.state import TorrentStateManager
    sm = TorrentStateManager(str(tmp_path))
    sm.save_resume_data({"abc123": b"\x01\x02", "def456": b"\x03"})
    assert sm.load_resume_data("abc123") == b"\x01\x02"
    assert sm.load_resume_data("missing") is None
    # Stale entries are pruned on next save.
    sm.save_resume_data({"abc123": b"\x09"})
    assert sm.load_resume_data("def456") is None
    sm.remove_resume_data("abc123")
    assert sm.load_resume_data("abc123") is None


def test_queue_settings_apply_and_session_stats():
    """Queue settings are accepted and aggregate stats are returned."""
    with TorrentEngine(
        max_downloading_torrents=4,
        max_seeding_torrents=3,
        max_active_torrents=5,
        seed_ratio_limit=2.0,
        seed_time_limit_minutes=120,
    ) as eng:
        magnet = (
            "magnet:?xt=urn:btih:dd8255ecdc7ca55fb0bbf81323d87062ec9b3ee0"
            "&dn=Big+Buck+Bunny&tr=udp%3A%2F%2Ftracker.example.com%3A80"
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            info_hash = eng.add_magnet(magnet, tmpdir, "Movies")
            stats = eng.get_session_stats()
            assert stats["total"] == 1
            assert "counts" in stats
            assert "dht_nodes" in stats
            status = eng.get_torrent_status(info_hash)
            assert "queue_position" in status
            assert "ratio" in status
            assert "is_queued" in status
            assert "seeding_time" in status
            # set_queue_settings should not raise.
            eng.set_queue_settings(
                max_downloading_torrents=2,
                max_seeding_torrents=2,
                max_active_torrents=3,
            )


def test_state_manager_persists_magnet_and_backup(tmp_path):
    from engine.state import TorrentStateManager
    sm = TorrentStateManager(str(tmp_path))
    torrents = [
        {
            "info_hash": "abc123",
            "name": "Test",
            "save_path": str(tmp_path),
            "category": "Movies",
            "progress": 0.5,
            "state": "downloading",
            "paused": False,
            "magnet_uri": "magnet:?xt=urn:btih:abc123",
        }
    ]
    sm.save_state(torrents)
    sm.store_magnet_uri("abc123", "magnet:?xt=urn:btih:abc123")
    loaded = sm.load_state()
    assert len(loaded) == 1
    assert loaded[0]["magnet_uri"] == "magnet:?xt=urn:btih:abc123"
    assert (tmp_path / "torrents_state.json").is_file()
    assert sm.get_stored_magnet_uri("abc123") == "magnet:?xt=urn:btih:abc123"
    # A second save creates the .bak copy; fallback loads it if main is removed.
    sm.save_state(torrents)
    assert (tmp_path / "torrents_state.json.bak").is_file()
    (tmp_path / "torrents_state.json").unlink()
    loaded = sm.load_state()
    assert len(loaded) == 1


def test_organize_torrent_uses_libtorrent_storage_operations(tmp_path):
    engine = TorrentEngine.__new__(TorrentEngine)
    record = MagicMock()
    record.handle.status.return_value.progress = 1.0
    record.handle.torrent_file.return_value.files.return_value.num_files.return_value = 2
    engine._get_record = MagicMock(return_value=record)
    destination = str(tmp_path / "TV")

    result = engine._organize_torrent(
        "a" * 40, destination, "TV", [{"file_id": 1, "new_path": "Show/episode.mkv"}],
    )

    assert result["success"] is True
    assert record.category == "TV"
    record.handle.rename_file.assert_called_once_with(1, "Show/episode.mkv")
    record.handle.move_storage.assert_called_once_with(destination)


def test_organize_torrent_requires_completion(tmp_path):
    engine = TorrentEngine.__new__(TorrentEngine)
    record = MagicMock()
    record.handle.status.return_value.progress = 0.9
    engine._get_record = MagicMock(return_value=record)

    with pytest.raises(Exception, match="complete"):
        engine._organize_torrent("a" * 40, str(tmp_path / "Movies"), "Movies", [])

    record.handle.move_storage.assert_not_called()


def test_move_torrent_moves_while_incomplete_with_fail_if_exist(tmp_path):
    """Moving to another folder must NOT require completion (the organize
    gate is for the rename+move flow) — a slow-disk download needs to move
    out while still going, and fail_if_exist keeps existing files safe."""
    import libtorrent as lt

    engine = TorrentEngine.__new__(TorrentEngine)
    engine._session = MagicMock()
    engine._session.wait_for_alert.return_value = None  # no alert in the window
    record = MagicMock()
    record.handle.status.return_value.save_path = str(tmp_path / "old")
    engine._get_record = MagicMock(return_value=record)
    destination = str(tmp_path / "new")

    result = engine._move_torrent("a" * 40, destination)

    record.handle.move_storage.assert_called_once_with(
        destination, lt.move_flags_t.fail_if_exist)
    assert result["success"] is True
    assert result["pending"] is True  # move-complete alert has not landed yet


def _move_alert_handle(info_hash):
    """A fake alert .handle whose info_hashes() v1 equals the given hash."""
    handle = MagicMock()
    handle.info_hashes.return_value.v1 = info_hash
    return handle


def test_move_torrent_conflict_alert_surfaces_as_error(tmp_path, monkeypatch):
    import libtorrent as lt

    class _FakeFailedAlert:
        handle = None
        file_path = lambda self=None: "/dest/data.bin"  # noqa: E731 (real attr is a method)

    monkeypatch.setattr(lt, "storage_moved_failed_alert", _FakeFailedAlert)

    engine = TorrentEngine.__new__(TorrentEngine)
    engine._session = MagicMock()
    engine._session.wait_for_alert.return_value = object()
    alert = _FakeFailedAlert()
    alert.handle = _move_alert_handle("a" * 40)
    engine._session.pop_alerts.return_value = [alert]
    record = MagicMock()
    record.handle.status.return_value.save_path = str(tmp_path / "old")
    engine._get_record = MagicMock(return_value=record)

    with pytest.raises(Exception, match="already contains a file.*data.bin"):
        engine._move_torrent("a" * 40, str(tmp_path / "taken"))


def test_move_torrent_moved_alert_returns_done(tmp_path, monkeypatch):
    import libtorrent as lt

    class _FakeMovedAlert:
        handle = None
        path = ""  # the real alert carries the destination as a str

    monkeypatch.setattr(lt, "storage_moved_alert", _FakeMovedAlert)

    engine = TorrentEngine.__new__(TorrentEngine)
    engine._session = MagicMock()
    engine._session.wait_for_alert.return_value = object()
    destination = str(tmp_path / "new")
    alert = _FakeMovedAlert()
    alert.handle = _move_alert_handle("a" * 40)
    alert.path = destination
    engine._session.pop_alerts.return_value = [alert]
    record = MagicMock()
    record.handle.status.return_value.save_path = str(tmp_path / "old")
    engine._get_record = MagicMock(return_value=record)

    result = engine._move_torrent("a" * 40, destination)
    assert result["success"] is True and result["pending"] is False


def test_move_torrent_skips_other_torrents_move_alerts(tmp_path, monkeypatch):
    """A parallel (or earlier) move's alert for a DIFFERENT torrent must not
    satisfy this torrent's conflict window — it would misreport a refused
    move as done (2026-12-31, real-session probe)."""
    import libtorrent as lt

    class _FakeMovedAlert:
        handle = None
        path = ""

    monkeypatch.setattr(lt, "storage_moved_alert", _FakeMovedAlert)

    engine = TorrentEngine.__new__(TorrentEngine)
    engine._session = MagicMock()
    engine._session.wait_for_alert.return_value = object()
    alert = _FakeMovedAlert()
    alert.handle = _move_alert_handle("b" * 40)  # another torrent
    alert.path = str(tmp_path / "new")
    engine._session.pop_alerts.return_value = [alert]
    record = MagicMock()
    record.handle.status.return_value.save_path = str(tmp_path / "old")
    engine._get_record = MagicMock(return_value=record)

    result = engine._move_torrent("a" * 40, str(tmp_path / "new"))
    assert result["pending"] is True


def test_move_torrent_skips_same_torrents_stale_move_alert(tmp_path, monkeypatch):
    """A leftover SUCCESS alert from an EARLIER move of the SAME torrent
    (to a different destination) must not satisfy the new move's window —
    it would misreport a refused move as done (2026-12-31, real-session
    probe: move A pending, then a conflicting move B read A's alert)."""
    import libtorrent as lt

    class _FakeMovedAlert:
        handle = None
        path = ""

    monkeypatch.setattr(lt, "storage_moved_alert", _FakeMovedAlert)

    engine = TorrentEngine.__new__(TorrentEngine)
    engine._session = MagicMock()
    engine._session.wait_for_alert.return_value = object()
    alert = _FakeMovedAlert()
    alert.handle = _move_alert_handle("a" * 40)  # same torrent…
    alert.path = str(tmp_path / "previous")      # …but an older destination
    engine._session.pop_alerts.return_value = [alert]
    record = MagicMock()
    record.handle.status.return_value.save_path = str(tmp_path / "old")
    engine._get_record = MagicMock(return_value=record)

    result = engine._move_torrent("a" * 40, str(tmp_path / "new"))
    assert result["pending"] is True


def test_move_torrent_same_folder_is_a_noop(tmp_path):
    engine = TorrentEngine.__new__(TorrentEngine)
    record = MagicMock()
    record.handle.status.return_value.save_path = str(tmp_path)
    engine._get_record = MagicMock(return_value=record)

    result = engine._move_torrent("a" * 40, str(tmp_path))

    record.handle.move_storage.assert_not_called()
    assert result["success"] is True and result["pending"] is False


def test_move_torrent_rejects_empty_destination():
    engine = TorrentEngine.__new__(TorrentEngine)
    record = MagicMock()
    engine._get_record = MagicMock(return_value=record)

    with pytest.raises(Exception, match="Destination is required"):
        engine._move_torrent("a" * 40, "   ")


def test_v2_only_torrents_get_distinct_keys():
    """V2-only torrents carry an all-zero v1 sha1 — keying on v1 collapsed
    them all onto one hash (false 'already in the list' + colliding state
    files). They must get distinct v2-prefixed keys (2026-09-15 review)."""
    from engine.torrent_engine import _hash_str

    class _Hashes:
        def __init__(self, v1, v2):
            self.v1 = v1
            self.v2 = v2

    class _Obj:
        def __init__(self, v1, v2):
            self._h = _Hashes(v1, v2)

        def info_hashes(self):
            return self._h

    a = _Obj("0" * 40, "aa" * 32)
    b = _Obj("0" * 40, "bb" * 32)
    regular = _Obj("ab" * 20, "cc" * 32)
    assert _hash_str(a) != _hash_str(b)
    assert _hash_str(a).startswith("v2:")
    assert _hash_str(regular) == "ab" * 20
