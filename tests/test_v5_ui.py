"""v5/v7.6 UI surface: menu-bar tab icons, agent quick-ask panel, taskbar
progress.

The v5 left activity rail was REMOVED in 7.6 (owner decision 2026-11-07) —
its tab icons live in the menu bar left of File. All offscreen; the icon
helpers are MainWindow methods bound onto a bare host (the real
MainWindow is too heavy to build here). Qt is bootstrapped the same way
the other GUI tests do it (a module-scoped QApplication — no pytest-qt).
"""
import os

import pytest

pytest.importorskip("PySide6")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QTabWidget, QWidget  # noqa: E402

from gui.main_window import MainWindow, _TAB_ICONS  # noqa: E402
from gui.agent_panel import AgentPanel  # noqa: E402
from gui.win_taskbar import TaskbarProgress  # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    from PySide6.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


def _tabs(parent) -> QTabWidget:
    tabs = QTabWidget(parent)
    tabs.addTab(QWidget(), "Agent")
    tabs.addTab(QWidget(), "Browse")
    tabs.addTab(QWidget(), "Download")
    tabs.addTab(QWidget(), "Play")
    tabs.addTab(QWidget(), "Command")
    tabs.addTab(QWidget(), "Room")
    tabs.addTab(QWidget(), "System Health")   # last = far-right icon chip
    return tabs


def _icon_host(qapp):
    """Bare host carrying the two v7.6 icon helpers (bound from the real
    MainWindow) + a QTabWidget shaped like production."""
    import types
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QToolButton
    host = QWidget()
    host.main_tabs = _tabs(host)
    host._tab_icon_actions = []
    host._download_tab_action = None
    for i in range(host.main_tabs.count()):
        act = QToolButton(host)
        act.setCheckable(True)
        act.setToolButtonStyle(Qt.ToolButtonIconOnly)
        host._tab_icon_actions.append(act)
        if host.main_tabs.tabText(i) == "Download":
            host._download_tab_action = act
    for name in ("_sync_tab_icon_actions", "_set_download_badge"):
        setattr(host, name, types.MethodType(getattr(MainWindow, name), host))
    host._sync_tab_icon_actions()
    return host


def test_tab_icons_map_covers_all_pages(qapp):
    assert set(_TAB_ICONS) == {"Agent", "Browse", "Download", "Play",
                               "Command", "Room", "System Health"}


def test_tab_icon_sync_follows_current_tab(qapp):
    host = _icon_host(qapp)
    checked = [a.isChecked() for a in host._tab_icon_actions]
    assert checked[0] is True and sum(checked) == 1
    host.main_tabs.setCurrentIndex(3)  # Play
    host._sync_tab_icon_actions()
    checked = [a.isChecked() for a in host._tab_icon_actions]
    assert checked[3] is True and sum(checked) == 1


def test_tab_icon_sync_tolerates_empty_host(qapp):
    # Fires during _build_ui's insertTab calls before the icons exist.
    import types
    bare = QWidget()
    bare._sync_tab_icon_actions = types.MethodType(
        MainWindow._sync_tab_icon_actions, bare)
    bare._sync_tab_icon_actions()  # must not raise


def test_download_badge_sets_and_clears(qapp):
    from PySide6.QtCore import Qt
    host = _icon_host(qapp)
    host._set_download_badge(3)
    assert host._download_tab_action.text() == "3"
    assert (host._download_tab_action.toolButtonStyle()
            == Qt.ToolButtonTextBesideIcon)
    host._set_download_badge(0)
    assert host._download_tab_action.text() == ""
    assert (host._download_tab_action.toolButtonStyle()
            == Qt.ToolButtonIconOnly)


def test_tab_icon_pixmap_paints_all_kinds(qapp):
    from gui.main_window import _tab_icon_pixmap
    for kind in list(_TAB_ICONS.values()) + ["generic", "unknown-page"]:
        pm = _tab_icon_pixmap(kind)
        assert not pm.isNull() and pm.width() == 32  # 16px @ 2x DPR


def test_agent_panel_submit_signal(qapp):
    panel = AgentPanel()
    received = []
    panel.submit_requested.connect(received.append)
    panel.input.setText("what is downloading?")
    panel._submit()
    assert received == ["what is downloading?"]
    assert panel.input.text() == ""  # cleared after submit


def test_agent_event_tool_end_does_not_jump_tabs(qapp):
    # Owner request 2026-11-17: the agent queuing a download must not switch
    # the main tab — the user stays on the Agent tab; the event line reports
    # the queued job. _on_agent_event used to jump to the Torrents tab.
    import types
    from unittest.mock import MagicMock
    host = QWidget()
    host.main_tabs = MagicMock()
    host._torrents_tab = MagicMock()
    host._append_event = MagicMock()
    host._append_debug = MagicMock()
    host._TOOL_LABELS = {}  # instance attr in MainWindow.__init__
    host.config = MagicMock()
    host.config.ui_agent_debug = False
    handler = types.MethodType(MainWindow._on_agent_event, host)
    handler({"type": "tool_end", "tool": "add_download",
             "result": {"success": True, "job_id": "abc"}})
    host.main_tabs.setCurrentWidget.assert_not_called()
    host._append_event.assert_called()


def test_agent_panel_mirrors_and_trims(qapp):
    from gui.agent_panel import _MAX_BLOCKS
    panel = AgentPanel()
    for i in range(80):
        panel.append_exchange("agent", f"block {i}")
    # Hard cap keeps the tail bounded, not the full history.
    assert panel._blocks <= _MAX_BLOCKS
    assert "block 79" in panel._view.toPlainText()
    # The oldest blocks were trimmed away.
    assert "block 0\n" not in panel._view.toPlainText()
    panel.set_busy(True)
    assert panel._busy_lbl.text() != ""
    panel.set_busy(False)
    assert panel._busy_lbl.text() == ""


def test_taskbar_progress_inert_offscreen():
    # Offscreen has no HWND; the helper must construct + no-op without raising.
    tb = TaskbarProgress(0)
    tb.set_progress(10, 100)
    tb.set_indeterminate()
    tb.clear()
    tb.release()  # idempotent no-op on an inert instance


def test_taskbar_com_abi_pins():
    """Source pins (2026-11-09 review, M9): the original wrapper passed
    uuid.UUID to ctypes.byref (TypeError — the feature silently never worked)
    and used vtable slots 11/12 (RegisterTab/UnregisterTab) for the progress
    calls. Pin the real GUID construction and the frozen ITaskbarList3 slots."""
    import ctypes
    import uuid
    import gui.win_taskbar as wt

    assert wt._SET_PROGRESS_VALUE == 9
    assert wt._SET_PROGRESS_STATE == 10
    assert wt._HR_INIT == 3
    assert wt._RELEASE == 2

    for spec in ("{56FDF344-FD6D-11d0-958A-006097C9A090}",
                 "{EA1AFB91-9E28-4B86-90E9-9E9F8A5EEFAF}"):
        g = wt._guid(spec)
        assert isinstance(g, ctypes.Structure)
        # bytes_le IS the in-memory GUID layout — CoCreateInstance reads these
        assert ctypes.string_at(ctypes.byref(g), 16) == uuid.UUID(spec).bytes_le


def _hub_entries():
    calls = []
    return [
        {"category": "AI & API Keys", "title": "AI Agent Key",
         "description": "LLM provider key", "open": lambda: calls.append("ai")},
        {"category": "Downloads & Sources", "title": "Jackett Indexer Settings",
         "description": "Service URL and key", "open": lambda: calls.append("jkt")},
        {"category": "Play", "title": "IPTV Playlist Sources",
         "description": "M3U/Xtream playlists", "open": lambda: calls.append("iptv")},
    ], calls


def test_settings_hub_groups_and_opens(qapp):
    from gui.settings_hub import SettingsHub
    entries, calls = _hub_entries()
    hub = SettingsHub(entries)
    # 3 entry rows + 3 category headers
    assert hub._list.count() == 6
    # First selectable row preselected; Open fires the right callback.
    hub._open_selected()
    assert calls == ["ai"]


def test_settings_hub_search_filters(qapp):
    from gui.settings_hub import SettingsHub
    entries, calls = _hub_entries()
    hub = SettingsHub(entries)
    hub._populate("jackett")
    texts = [hub._list.item(i).text() for i in range(hub._list.count())]
    assert texts == ["Downloads & Sources", "Jackett Indexer Settings"]
    hub._open_selected()
    assert calls == ["jkt"]
    hub._populate("")
    assert hub._list.count() == 6


def test_win_taskbar_module_imports_on_posix():
    """The 2026-11-10 CI incident: win_taskbar's _GUID used wintypes at
    module level, which only exists under `if _WIN32:` — the Linux build
    crashed AT IMPORT (NameError) in the offscreen boot smoke. Import the
    module fresh under a faked POSIX platform in a subprocess."""
    import subprocess
    import sys
    code = ("import sys; sys.platform = 'linux'; "
            "sys.modules['ctypes.WinDLL'] = None; "
            "import gui.win_taskbar")
    r = subprocess.run([sys.executable, "-c", code],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[-500:]


# -- Play menu exports: the warning comes before anything is chosen or written --

def _export_host(qapp, manager):
    """A bare host carrying the two Play-menu export methods (bound from the
    real MainWindow) and the Play tab's manager."""
    import types
    host = QWidget()
    host.iptv_tab = types.SimpleNamespace(manager=manager)
    for name in ("_export_iptv_lineup", "_export_iptv_favorites"):
        setattr(host, name, types.MethodType(getattr(MainWindow, name), host))
    return host


def _manager(tmp_path, name, *channels):
    from iptv.manager import IPTVManager
    from iptv.models import PlaylistSource
    mgr = IPTVManager(sources=[PlaylistSource(id="s1", name="S1")], tmdb_api_key="",
                      data_dir=str(tmp_path / name))
    if channels:
        from iptv.models import Playlist
        pl = Playlist(source_id="s1")
        pl.channels = list(channels)
        mgr._playlists["s1"] = pl
    return mgr


def _boxes(calls, answer, saved, folder):
    """Every box the exports can open, patched into a recorded call."""
    import contextlib
    from unittest import mock
    from PySide6.QtWidgets import QFileDialog, QMessageBox
    stack = contextlib.ExitStack()
    for patcher in (
            mock.patch.object(QMessageBox, "information",
                              side_effect=lambda *a: calls.append(("info", a[2]))),
            mock.patch.object(QMessageBox, "question",
                              side_effect=lambda *a: calls.append(("ask", a[2])) or answer),
            mock.patch.object(QMessageBox, "warning",
                              side_effect=lambda *a: calls.append(("warn", a[2]))),
            mock.patch.object(QFileDialog, "getSaveFileName",
                              side_effect=lambda *a, **k: calls.append(("save", "")) or (saved, "")),
            mock.patch.object(QFileDialog, "getExistingDirectory",
                              side_effect=lambda *a, **k: calls.append(("folder", "")) or folder)):
        stack.enter_context(patcher)
    return stack


def test_export_lineup_warns_first_and_writes_only_what_was_agreed(qapp, tmp_path):
    """Both files carry the providers' stream addresses, so the order is
    fixed: nothing to export → a note and no boxes; something to export →
    the warning, and only a Yes opens the file box; No or Cancel writes
    nothing."""
    from PySide6.QtWidgets import QMessageBox
    from iptv.models import Channel, make_id
    loaded = _manager(tmp_path, "loaded", Channel(id=make_id("s1", "News 24"), name="News 24",
                                                  url="http://x/n.ts", favorite=True))
    empty = _manager(tmp_path, "empty")
    try:
        host = _export_host(qapp, empty)
        calls = []
        with _boxes(calls, QMessageBox.No, "", ""):
            host._export_iptv_lineup()
            host._export_iptv_favorites()
        assert [kind for kind, _ in calls] == ["info", "info"]
        assert "no source is loaded" in calls[0][1] and "favorites first" in calls[1][1]

        host = _export_host(qapp, loaded)
        target = tmp_path / "lineup.m3u"
        # Warned, answers No: no file box, nothing written.
        calls = []
        with _boxes(calls, QMessageBox.No, str(target), str(tmp_path)):
            host._export_iptv_lineup()
            host._export_iptv_favorites()
        assert [kind for kind, _ in calls] == ["ask", "ask"]
        assert "username and password" in calls[0][1] and ".strm" in calls[1][1]
        assert not target.exists() and not (tmp_path / "DeepFlux Favorites").exists()
        # Yes, then Cancel in the file box / the folder box: nothing written.
        calls = []
        with _boxes(calls, QMessageBox.Yes, "", ""):
            host._export_iptv_lineup()
            host._export_iptv_favorites()
        assert [kind for kind, _ in calls] == ["ask", "save", "ask", "folder"]
        assert not target.exists() and not (tmp_path / "DeepFlux Favorites").exists()

        calls = []
        with _boxes(calls, QMessageBox.Yes, str(target), str(tmp_path)):
            host._export_iptv_lineup()
            host._export_iptv_favorites()
        assert [kind for kind, _ in calls] == ["ask", "save", "info", "ask", "folder", "info"]
        assert target.read_text(encoding="utf-8") == (
            '#EXTM3U\n#EXTINF:-1 group-title="" tvg-logo="",News 24\nhttp://x/n.ts\n')
        assert "Saved 1 entries" in calls[2][1]
        assert sorted(os.listdir(tmp_path / "DeepFlux Favorites")) == ["News 24.strm"]
        written = tmp_path / "DeepFlux Favorites" / "News 24.strm"
        assert written.read_text(encoding="utf-8") == "http://x/n.ts\n"
        assert "Saved 1 file(s)" in calls[5][1]

        # A place that cannot be written to is reported, not raised.
        calls = []
        blocked = tmp_path / "lineup.m3u"          # a FILE now stands where the folders go
        with _boxes(calls, QMessageBox.Yes, str(blocked / "out.m3u"), str(blocked / "sub")):
            host._export_iptv_lineup()
            host._export_iptv_favorites()
        assert [kind for kind, _ in calls] == ["ask", "save", "warn", "ask", "folder", "warn"]
        assert "could not be written" in calls[2][1] and "could not be written" in calls[5][1]
        assert sorted(os.listdir(tmp_path)) == ["DeepFlux Favorites", "empty", "lineup.m3u",
                                                "loaded"]
    finally:
        loaded.shutdown()
        empty.shutdown()


# ---------------------------------------------------------------------------
# Torrent sub-tabs (2026-12-30): completed torrents that are seeding live on
# their own "Seeding" sub-tab; the default "Downloading" tab only carries
# ongoing downloads. These tests bind the render methods onto a bare host —
# the same pattern as the rest of this file (no real MainWindow).
# ---------------------------------------------------------------------------

def test_torrent_buckets_split_seeds_from_ongoing():
    from gui.main_window import _split_torrent_buckets
    torrents = [
        {"info_hash": "a", "state": "seeding", "progress": 1.0},
        {"info_hash": "b", "state": "finished", "progress": 1.0},
        {"info_hash": "c", "state": "downloading", "progress": 0.42},
        {"info_hash": "d", "state": "downloading_metadata", "progress": 0.0},
        {"info_hash": "e", "state": "downloading", "progress": 0.999},
    ]
    downloading, seeding = _split_torrent_buckets(torrents)
    assert [t["info_hash"] for t in seeding] == ["a", "b"]
    assert [t["info_hash"] for t in downloading] == ["c", "d", "e"]


def _torrent_host(qapp):
    import types
    from unittest.mock import MagicMock
    from PySide6.QtWidgets import QTableWidget

    host = QWidget()
    host.main_tabs = MagicMock()
    host._torrents_tab = host                    # guard: Download tab "visible"
    host.main_tabs.currentWidget.return_value = host
    host.torrent_table = QTableWidget()
    host.torrent_table.setColumnCount(10)
    host.seeding_table = QTableWidget()
    host.seeding_table.setColumnCount(9)
    host.torrent_tabs = MagicMock()
    host.torrent_tabs.currentWidget.return_value = host.torrent_table
    host._pending_buckets = {}
    host._torrent_sizer = MagicMock()
    host._seeding_sizer = MagicMock()
    host._selected_hash = None
    host._update_status_bar = MagicMock()
    host._notify_completed_torrents = MagicMock()
    host.VIDEO_EXTS = MainWindow.VIDEO_EXTS  # class attr lives on MainWindow
    for name in ("_render_torrents", "_render_pending_bucket",
                 "_render_torrent_bucket", "_on_torrent_subtab_changed",
                 "_active_torrent_table", "_is_video_file",
                 "_get_selected_info_hashes", "_get_selected_info_hash",
                 "_torrent_row_by_hash", "_torrent_context_menu",
                 "_set_super_seeding_selected", "_set_upload_limit_selected",
                 "_move_torrent_selected"):
        setattr(host, name, types.MethodType(getattr(MainWindow, name), host))
    return host


def _torrent_row(info_hash, name, progress, **extra):
    row = {
        "info_hash": info_hash, "name": name, "state": "downloading",
        "progress": progress, "download_rate": 0, "upload_rate": 0,
        "num_seeds": 0, "num_peers": 0, "total_size": 0, "eta": None,
        "ratio": 0.0, "all_time_upload": 0, "seeding_time": 0,
        "paused": False, "super_seeding": False, "upload_limit": 0,
    }
    row.update(extra)
    return row


def test_render_torrents_routes_buckets_and_subtab_switch(qapp):
    host = _torrent_host(qapp)
    seed = _torrent_row("s1", "Completed Movie", 1.0, state="seeding",
                        ratio=1.5, all_time_upload=3 * 1024 ** 2, seeding_time=3661)
    ongoing = _torrent_row("d1", "Ongoing Movie", 0.5)
    host._render_torrents([seed, ongoing])

    # Default sub-tab: only the ongoing download is painted.
    assert host.torrent_table.rowCount() == 1
    assert host.torrent_table.item(0, 0).text() == "Ongoing Movie"
    assert host.torrent_table.item(0, 1).text() == "downloading"
    # The hidden seeding table renders lazily — nothing painted yet.
    assert host.seeding_table.rowCount() == 0
    # Status bar + toasts saw the FULL list.
    status_args = host._update_status_bar.call_args[0][0]
    assert {t["info_hash"] for t in status_args} == {"s1", "d1"}

    # Switch to the Seeding sub-tab: it paints immediately from the bucket.
    host.torrent_tabs.currentWidget.return_value = host.seeding_table
    host._on_torrent_subtab_changed(1)
    assert host.seeding_table.rowCount() == 1
    assert host.seeding_table.item(0, 0).text() == "Completed Movie"
    assert host.seeding_table.item(0, 1).text() == "seeding"
    assert host.seeding_table.item(0, 6).text() == "1.50"     # ratio
    assert host.seeding_table.item(0, 7).text() == "3.0 MB"   # uploaded
    assert host.seeding_table.item(0, 8).text() == "1h 01m"   # seed time


def test_render_torrents_stays_quiet_while_download_tab_hidden(qapp):
    host = _torrent_host(qapp)
    # The Download tab is not the current widget → no table painting at all.
    other = QWidget()
    host.main_tabs.currentWidget.return_value = other
    host._render_torrents([_torrent_row("d1", "Ongoing Movie", 0.5)])
    assert host.torrent_table.rowCount() == 0
    assert host.seeding_table.rowCount() == 0
    host._update_status_bar.assert_called_once()
    host._notify_completed_torrents.assert_called_once()


def test_torrent_buckets_route_on_state_not_rounded_progress():
    from gui.main_window import _split_torrent_buckets
    torrents = [
        # 99.996% rounds to 1.0 in the status dict, but the state still says
        # "downloading" — it must NOT flicker onto the Seeding tab.
        {"info_hash": "f", "state": "downloading", "progress": 1.0},
        {"info_hash": "g", "state": "seeding", "progress": 1.0},
    ]
    downloading, seeding = _split_torrent_buckets(torrents)
    assert [t["info_hash"] for t in downloading] == ["f"]
    assert [t["info_hash"] for t in seeding] == ["g"]


def test_selection_resolves_from_active_subtab_table(qapp):
    from PySide6.QtWidgets import QTableWidgetItem
    from PySide6.QtCore import Qt
    host = _torrent_host(qapp)
    host.torrent_table.setRowCount(1)
    host.torrent_table.setItem(0, 0, QTableWidgetItem("A"))
    host.torrent_table.item(0, 0).setData(Qt.UserRole, "hash-downloading")
    host.torrent_table.selectRow(0)
    host.seeding_table.setRowCount(1)
    host.seeding_table.setItem(0, 0, QTableWidgetItem("B"))
    host.seeding_table.item(0, 0).setData(Qt.UserRole, "hash-seeding")
    host.seeding_table.selectRow(0)
    # Both tables hold a selection; only the ACTIVE sub-tab's one counts.
    host.torrent_tabs.currentWidget.return_value = host.seeding_table
    assert host._get_selected_info_hashes() == ["hash-seeding"]
    host.torrent_tabs.currentWidget.return_value = host.torrent_table
    assert host._get_selected_info_hashes() == ["hash-downloading"]


class _FakeSignal:
    def connect(self, fn):
        self.handler = fn


class _FakeAction:
    def __init__(self, label):
        self.label = label
        self.checkable = False
        self.checked = None
        self.tooltip = None
        self.triggered = _FakeSignal()

    def setCheckable(self, value):
        self.checkable = value

    def setChecked(self, value):
        self.checked = value

    def setToolTip(self, value):
        self.tooltip = value


class _FakeMenu:
    instances = []

    def __init__(self, *args, **kwargs):
        self.actions = []
        self.submenus = []
        _FakeMenu.instances.append(self)

    def addAction(self, label):
        act = _FakeAction(label)
        self.actions.append(act)
        return act

    def addMenu(self, label):
        sub = _FakeMenu()
        sub.label = label
        self.submenus.append(sub)
        return sub

    def addSeparator(self):
        self.actions.append(None)

    def setStyleSheet(self, _style):
        pass

    def exec(self, *_args):
        return None


def test_context_menu_gates_super_seeding_and_limits(qapp, monkeypatch):
    import gui.main_window as mw
    from PySide6.QtCore import QPoint, Qt
    from PySide6.QtWidgets import QTableWidgetItem

    _FakeMenu.instances = []
    monkeypatch.setattr(mw, "QMenu", _FakeMenu)
    host = _torrent_host(qapp)
    seed = _torrent_row("s1", "Completed Movie", 1.0, state="seeding",
                        super_seeding=True, upload_limit=100 * 1024)
    ongoing = _torrent_row("d1", "Ongoing Movie", 0.5)
    host._pending_buckets = {host.torrent_table: [ongoing],
                             host.seeding_table: [seed]}

    # Completed torrent, seeding sub-tab active with its row selected: the
    # super-seeding action shows (checked, from the row), the upload-limit
    # submenu check-mark matches the current 100 KB/s, and streaming is gone.
    host.torrent_tabs.currentWidget.return_value = host.seeding_table
    host.seeding_table.setRowCount(1)
    host.seeding_table.setItem(0, 0, QTableWidgetItem("Completed Movie"))
    host.seeding_table.item(0, 0).setData(Qt.UserRole, "s1")
    host.seeding_table.selectRow(0)
    host._torrent_context_menu(QPoint(0, 0), host.seeding_table)
    menu = _FakeMenu.instances[0]  # the root menu, not its submenus
    labels = [a.label for a in menu.actions if a is not None]
    assert "Super seeding mode" in labels
    super_act = next(a for a in menu.actions
                     if a is not None and a.label == "Super seeding mode")
    assert super_act.checkable and super_act.checked is True
    upload_menu = next(s for s in menu.submenus if s.label == "Upload limit")
    checked = [a.label for a in upload_menu.actions if a is not None and a.checked]
    assert checked == ["100 KB/s"]
    assert "Stream while downloading" not in labels

    # Ongoing torrent: no super-seeding entry, streaming stays offered.
    _FakeMenu.instances = []
    host.torrent_tabs.currentWidget.return_value = host.torrent_table
    host.torrent_table.setRowCount(1)
    host.torrent_table.setItem(0, 0, QTableWidgetItem("Ongoing Movie"))
    host.torrent_table.item(0, 0).setData(Qt.UserRole, "d1")
    host.torrent_table.selectRow(0)
    host._torrent_context_menu(QPoint(0, 0), host.torrent_table)
    menu = _FakeMenu.instances[0]
    labels = [a.label for a in menu.actions if a is not None]
    assert "Super seeding mode" not in labels
    assert "Stream while downloading" in labels
    assert "Change destination folder…" in labels


def test_move_torrent_selected_moves_each_selected_hash(qapp, monkeypatch):
    import gui.main_window as mw
    from unittest.mock import MagicMock
    from engine.torrent_engine import EngineCommandError
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QTableWidgetItem

    class _FakeFileDialog:
        def __init__(self, folder):
            self.folder = folder

        def getExistingDirectory(self, parent, title, start):
            assert start == "E:/"  # the dialog opens at the first torrent's folder
            return self.folder

    folder = "D:/fast"
    monkeypatch.setattr(mw, "QFileDialog", _FakeFileDialog(folder))

    host = _torrent_host(qapp)
    host.engine = MagicMock()
    host.engine.move_torrent.side_effect = [
        {"success": True, "pending": True},
        EngineCommandError("already contains a file"),
    ]
    host.config = MagicMock()
    host.config.default_save_path = "C:/default"
    host._append_error = MagicMock()
    host._append_event = MagicMock()
    host._refresh = MagicMock()
    rows = [_torrent_row("d1", "One", 0.5, save_path="E:/"),
            _torrent_row("d2", "Two", 0.3)]
    host._pending_buckets = {host.torrent_table: rows}
    host.torrent_table.setRowCount(2)
    for i, h in enumerate(("d1", "d2")):
        host.torrent_table.setItem(i, 0, QTableWidgetItem("x"))
        host.torrent_table.item(i, 0).setData(Qt.UserRole, h)
    # selectRow() clears the previous selection — select both rows through
    # the selection model, the way an extended multi-click does.
    sel = host.torrent_table.selectionModel()
    from PySide6.QtCore import QItemSelectionModel
    for row in (0, 1):
        sel.select(host.torrent_table.model().index(row, 0),
                   QItemSelectionModel.SelectionFlag.Select
                   | QItemSelectionModel.SelectionFlag.Rows)

    host._move_torrent_selected()

    assert host.engine.move_torrent.call_count == 2
    host.engine.move_torrent.assert_any_call("d1", folder)
    host.engine.move_torrent.assert_any_call("d2", folder)
    # One refused, one moving → the event names the single success.
    host._append_error.assert_called_once()
    event = host._append_event.call_args[0][0]
    assert "1 torrent" in event and folder in event and "…" in event
    host._refresh.assert_called_once()


def test_move_torrent_selected_cancel_picks_nothing(qapp, monkeypatch):
    import gui.main_window as mw
    from unittest.mock import MagicMock
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QTableWidgetItem

    class _CancelledDialog:
        @staticmethod
        def getExistingDirectory(parent, title, start):
            return ""

    monkeypatch.setattr(mw, "QFileDialog", _CancelledDialog)
    host = _torrent_host(qapp)
    host.engine = MagicMock()
    host.config = MagicMock()
    host.config.default_save_path = "C:/default"
    host._append_event = MagicMock()
    host._refresh = MagicMock()
    host._pending_buckets = {host.torrent_table: [_torrent_row("d1", "One", 0.5)]}
    host.torrent_table.setRowCount(1)
    host.torrent_table.setItem(0, 0, QTableWidgetItem("x"))
    host.torrent_table.item(0, 0).setData(Qt.UserRole, "d1")
    host.torrent_table.selectRow(0)

    host._move_torrent_selected()

    host.engine.move_torrent.assert_not_called()
    host._append_event.assert_not_called()


def test_render_torrents_shows_moving_state_and_tooltip(qapp):
    host = _torrent_host(qapp)
    moving = _torrent_row("d1", "Slow Disk Movie", 0.5,
                          moving=True, save_path="D:/fast")
    host._render_torrents([moving])
    assert host.torrent_table.item(0, 1).text() == "moving"
    assert "D:/fast" in host.torrent_table.item(0, 1).toolTip()


def test_super_seeding_handler_toggles_selected(qapp):
    from unittest.mock import MagicMock
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QTableWidgetItem
    host = _torrent_host(qapp)
    host.engine = MagicMock()
    host._append_error = MagicMock()
    host._append_event = MagicMock()
    host._refresh = MagicMock()
    seed = _torrent_row("s1", "Completed Movie", 1.0, state="seeding",
                        super_seeding=False)
    host._pending_buckets = {host.torrent_table: [], host.seeding_table: [seed]}
    host.torrent_tabs.currentWidget.return_value = host.seeding_table
    host.seeding_table.setRowCount(1)
    host.seeding_table.setItem(0, 0, QTableWidgetItem("Completed Movie"))
    host.seeding_table.item(0, 0).setData(Qt.UserRole, "s1")
    host.seeding_table.selectRow(0)
    host._set_super_seeding_selected()
    host.engine.set_super_seeding.assert_called_once_with("s1", True)
    host._append_event.assert_called_once()
    host._refresh.assert_called_once()


def test_upload_limit_handler_preset_and_custom_dialog(qapp, monkeypatch):
    import gui.main_window as mw
    from unittest.mock import MagicMock
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QTableWidgetItem
    host = _torrent_host(qapp)
    host.engine = MagicMock()
    host._append_error = MagicMock()
    host._refresh = MagicMock()
    seed = _torrent_row("s1", "Completed Movie", 1.0, state="seeding",
                        upload_limit=250 * 1024)
    host._pending_buckets = {host.torrent_table: [], host.seeding_table: [seed]}
    host.torrent_tabs.currentWidget.return_value = host.seeding_table
    host.seeding_table.setRowCount(1)
    host.seeding_table.setItem(0, 0, QTableWidgetItem("Completed Movie"))
    host.seeding_table.item(0, 0).setData(Qt.UserRole, "s1")
    host.seeding_table.selectRow(0)

    host._set_upload_limit_selected(500)
    host.engine.set_torrent_upload_limit.assert_called_once_with("s1", 500)

    # Custom…: the dialog defaults to the current limit; cancel writes nothing.
    class _CancelledDialog:
        @staticmethod
        def getInt(*args, **kwargs):
            assert args[3] == 250  # the dialog opens at the current 250 KB/s
            return 0, False

    monkeypatch.setattr(mw, "QInputDialog", _CancelledDialog)
    host._set_upload_limit_selected(None)
    assert host.engine.set_torrent_upload_limit.call_count == 1

    # Accepted value is applied.
    class _AcceptedDialog:
        @staticmethod
        def getInt(*args, **kwargs):
            return 77, True

    monkeypatch.setattr(mw, "QInputDialog", _AcceptedDialog)
    host._set_upload_limit_selected(None)
    host.engine.set_torrent_upload_limit.assert_called_with("s1", 77)




def test_incomplete_torrents_restore_without_asking(qapp):
    """2026-12-30 (owner): no "resume your downloads?" prompt on startup —
    torrents from the last session always come back."""
    import tempfile
    import types
    from unittest.mock import MagicMock
    from engine.state import TorrentStateManager

    host = QWidget()
    host._state_manager = TorrentStateManager(tempfile.mkdtemp())
    host._state_manager.save_state([
        {"info_hash": "h1", "name": "One", "save_path": "/tmp", "category": "Other",
         "progress": 0.5, "state": "downloading", "paused": False,
         "magnet_uri": "magnet:?xt=urn:btih:aaaa"},
    ])
    host.config = MagicMock()
    host.config.torrents.restore_completed = True
    host.engine = MagicMock()
    host.engine.add_magnet.return_value = "h1"
    host._append_agent = MagicMock()
    host._refresh = MagicMock()
    host._restore_torrents = types.MethodType(MainWindow._restore_torrents, host)
    handler = types.MethodType(MainWindow._check_incomplete_torrents, host)
    handler()
    # Restored straight away — no dialog, and the state cleared afterwards.
    host.engine.add_magnet.assert_called_once()
    host._append_agent.assert_called_once()
    host._refresh.assert_called_once()
    assert host._state_manager.load_state() == []
