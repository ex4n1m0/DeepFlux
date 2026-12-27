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
