"""IPTV Settings — split into small, focused pages (the old single dialog
overflowed small windows):

- :class:`IPTVSourcesDialog`   — playlist sources table (add/edit/remove)
- :class:`IPTVMetadataDialog`  — TMDb key, artwork cache, EPG
- :class:`IPTVSubtitlesDialog` — OpenSubtitles account + preferred languages
- :class:`IPTVPlaybackDialog`  — backend, hwdec, buffer, overscan, throttling

Every page lives on a scrollable canvas so nothing clips off-screen on small
windows. Dark cyberpunk theme via ``_SHARED_STYLE``.
"""
from __future__ import annotations

import logging
import os
import threading
import time
import uuid
from typing import Optional
from urllib.parse import urlsplit

from PySide6.QtCore import Qt, Signal, QTimer
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from config import DeeptorrentConfig, IPTVSourceConfig
from gui.milkdrop import list_presets, preset_name
from gui.window_sizing import roomy
from gui.i18n import tr
from gui.fonts import scale_qss
from iptv import epg_match as iptv_epg_match
from iptv import health as iptv_health
from iptv.visibility import pattern_text

logger = logging.getLogger(__name__)

# Preferred-language dropdowns: the most common track languages, with a free-
# text editable combo for anything not listed. Stored value is the ISO code.
_PREF_LANGS = [
    ("en", "English"), ("es", "Spanish"), ("fr", "French"), ("de", "German"),
    ("it", "Italian"), ("pt", "Portuguese"), ("ru", "Russian"), ("ar", "Arabic"),
    ("zh", "Chinese"), ("ja", "Japanese"), ("ko", "Korean"), ("hi", "Hindi"),
]


def _epg_url_error(value: str) -> str:
    """Return a user-facing validation error, or empty for a valid/blank URL."""
    value = (value or "").strip()
    if not value:
        return ""
    try:
        parsed = urlsplit(value)
        # Accessing port also catches malformed values such as host:abc.
        _port = parsed.port
    except ValueError:
        return "EPG URL is malformed."
    if parsed.scheme.lower() not in ("http", "https"):
        return "EPG URL must start with http:// or https://."
    if not parsed.hostname:
        return "EPG URL must include a valid host name."
    if any(ch.isspace() for ch in value):
        return "EPG URL cannot contain spaces."
    return ""


def _parse_lang_text(text: str) -> str:
    """'English (en)' / 'en' / 'eng' → normalized ISO code ('' = default)."""
    text = text.strip()
    if not text or text.startswith("—"):
        return ""
    import re
    m = re.search(r"\(([a-zA-Z]{2,3})\)\s*$", text)
    return (m.group(1) if m else text).lower()


def _lang_combo() -> QComboBox:
    """Editable combo: popular languages in the dropdown, type your own."""
    combo = QComboBox()
    combo.setEditable(True)
    combo.addItem(tr('— Player default —'), "")
    for code, name in _PREF_LANGS:
        combo.addItem(f"{name} ({code})", code)
    return combo


def _set_lang_combo(combo: QComboBox, code: str) -> None:
    idx = combo.findData(code)
    if idx >= 0:
        combo.setCurrentIndex(idx)
    else:
        combo.setCurrentText(code)  # custom code typed previously


_SHARED_STYLE = """
    QDialog { background-color: #05070c; color: #ffffff; }
    QLabel { color: #ffffff; }
    QGroupBox { color: #ffffff; border: 1px solid #1a2a4a; border-radius: 6px; margin-top: 12px; padding-top: 12px; }
    QGroupBox::title { color: #ffffff; subcontrol-origin: margin; left: 10px; padding: 0 5px; font-weight: 600; }
    QLineEdit, QSpinBox, QDoubleSpinBox, QComboBox { background-color: #080b12; color: #ffffff; border: 1px solid #1a2a4a; padding: 2px 8px; border-radius: 3px; }
    QLineEdit:focus, QSpinBox:focus, QDoubleSpinBox:focus, QComboBox:focus { border: 1px solid #2a7abf; }
    QCheckBox { color: #ffffff; }
    QCheckBox::indicator { border: 1px solid #1a2a4a; border-radius: 3px; width: 16px; height: 16px; }
    QCheckBox::indicator:checked { background-color: #2a7abf; border-color: #2a7abf; }
    QPushButton { background-color: #0b1120; color: #ffffff; border: 1px solid #1a2a4a; padding: 2px 10px; border-radius: 3px; }
    QPushButton:hover { background-color: #1a2a4a; border: 1px solid #2a7abf; color: #ffffff; }
    QTableWidget { background-color: #080b12; color: #ffffff; gridline-color: #1a2a4a; border: 1px solid #1a2a4a; border-radius: 6px; }
    QScrollArea { background-color: transparent; border: none; }
    QLabel#hint { color: #ffffff; font-size: 17px; }
"""


def _make_hint(text: str) -> QLabel:
    """Word-wrapped hint label — long single-line hints used to stretch the
    dialog far wider than the screen-friendly size. Plain text, always:
    QLabel GUESSES per text whether it is markup, and these labels carry
    what a provider wrote (an account status, channel names, the guide's
    own names) — a name like <img src='file:///…'> would display that local
    image (measured 2026-12-13, see _PlainLabel in gui/iptv_tab.py)."""
    hint = QLabel(text)
    hint.setTextFormat(Qt.PlainText)
    hint.setObjectName("hint")
    hint.setWordWrap(True)
    return hint


def _emit(signal, *args) -> bool:
    """Hand a worker thread's answer to a page. False — and nothing logged —
    when the page is gone by then.

    Why it can be gone while its work still runs (measured on PySide 6.12.0):
    a dialog that went through exec() is destroyed the moment its last Python
    reference goes, and every dialog it parented goes with it. Closing the
    Sources page therefore destroys the Stream Check page it opened
    ("Check streams…") while that page's cancelled check is still finishing.
    The manager records those verdicts all the same; only the page's own
    copy of them is lost. Every worker callback of these pages goes through
    here — a bare ``self._x.emit(...)`` in one raises "Signal source has
    been deleted" (an error line per answer, in the owner's log 2026-12-28)."""
    try:
        signal.emit(*args)
        return True
    except RuntimeError:        # "Signal source has been deleted"
        return False


class _SettingsPage(QDialog):
    """One small settings page on a scrollable canvas — content never clips
    off-screen no matter how small the window gets."""

    def __init__(self, config: DeeptorrentConfig, title: str,
                 parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.config = config
        self.setWindowTitle(title)
        self.setMinimumWidth(480)
        roomy(self)
        self.setStyleSheet(scale_qss(_SHARED_STYLE))

        outer = QVBoxLayout(self)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        outer.addWidget(scroll, 1)
        body = QWidget()
        self.body = QVBoxLayout(body)
        scroll.setWidget(body)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        outer.addWidget(buttons)


class _SourceEditDialog(QDialog):
    """Add/edit a single IPTV source."""

    def __init__(self, source: Optional[IPTVSourceConfig] = None, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Edit IPTV Source" if source else "Add IPTV Source")
        self.setMinimumWidth(520)
        self.setStyleSheet(scale_qss(_SHARED_STYLE))
        self._build_ui()
        if source:
            self._load(source)

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)

        form = QFormLayout()

        self.name = QLineEdit()
        form.addRow(tr('Display name:'), self.name)

        self.kind = QComboBox()
        self.kind.addItems(["M3U URL", "Local M3U file", "Xtream Codes API",
                            "Media folder (local)"])
        self.kind.setItemData(0, "m3u_url")
        self.kind.setItemData(1, "m3u_file")
        self.kind.setItemData(2, "xtream")
        self.kind.setItemData(3, "local_folder")
        self.kind.currentIndexChanged.connect(self._on_kind_changed)
        form.addRow(tr('Type:'), self.kind)

        self.url = QLineEdit()
        self.url.setPlaceholderText("http://provider/playlist.m3u8")
        form.addRow(tr('URL / file path:'), self.url)

        self.browse_btn = QPushButton(tr('Browse…'))
        self.browse_btn.clicked.connect(self._browse_file)
        form.addRow("", self.browse_btn)

        self.user_agent = QLineEdit()
        form.addRow(tr('User-Agent:'), self.user_agent)

        self.referer = QLineEdit()
        form.addRow(tr('Referer:'), self.referer)

        self.username = QLineEdit()
        form.addRow(tr('Xtream username:'), self.username)

        self.password = QLineEdit()
        self.password.setEchoMode(QLineEdit.Password)
        form.addRow(tr('Xtream password:'), self.password)

        self.epg_url = QLineEdit()
        self.epg_url.setPlaceholderText("http://provider/epg.xml (optional)")
        form.addRow(tr('EPG URL:'), self.epg_url)

        # Content override (owner request 2026-11-22): force the whole
        # playlist into Live TV or VOD when the classifier's heuristics
        # guess wrong; "Auto" keeps the detected behavior. Applies to every
        # kind (even media folders — explicit user intent wins).
        self.content_type = QComboBox()
        self.content_type.addItem(tr('Auto (detected)'), "auto")
        self.content_type.addItem(tr('Live TV'), "live")
        self.content_type.addItem(tr('VOD'), "vod")
        form.addRow(tr('Content:'), self.content_type)

        self.auto_refresh = QSpinBox()
        self.auto_refresh.setRange(0, 10080)
        self.auto_refresh.setSuffix(" min")
        self.auto_refresh.setToolTip(tr(
            'Refresh this source by itself every N minutes (15 or more). '
            '0 = only when you press refresh.'))
        form.addRow(tr('Auto-refresh:'), self.auto_refresh)

        # Hide patterns — a view rule (iptv.visibility): entries whose group
        # or name matches are left out of the Play tab's lists, counts and
        # search. Nothing is removed from the playlist itself, and a
        # favorite stays visible.
        self.exclude_groups = QLineEdit()
        self.exclude_groups.setPlaceholderText("radio, shop*, VOD|Trailers")
        self.exclude_groups.setToolTip(tr(
            'Groups to leave out of the Play tab for this source. Separate several '
            'with commas or semicolons; each is matched as part of the group name '
            '(case does not matter), * and ? are wildcards. Favorites stay visible.'))
        form.addRow(tr('Hide groups:'), self.exclude_groups)
        self.exclude_names = QLineEdit()
        self.exclude_names.setPlaceholderText("event, *promo*")
        self.exclude_names.setToolTip(tr(
            'Names to leave out of the Play tab for this source, the same way as '
            'the groups. Favorites stay visible.'))
        form.addRow(tr('Hide names:'), self.exclude_names)

        self.enabled = QCheckBox(tr('Enabled'))
        self.enabled.setChecked(True)
        form.addRow("", self.enabled)

        layout.addLayout(form)

        layout.addWidget(_make_hint("Xtream credentials are stored locally and never logged."))

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        self._on_kind_changed(0)

    def _on_kind_changed(self, _idx: int) -> None:
        kind = self.kind.currentData()
        is_file = kind == "m3u_file"
        is_folder = kind == "local_folder"
        is_xtream = kind == "xtream"
        self.browse_btn.setVisible(is_file or is_folder)
        self.url.setPlaceholderText(
            "Server URL (http://host:port)" if is_xtream
            else ("Path to .m3u file" if is_file
                  else ("Path to media folder (e.g. C:\\Media)" if is_folder
                        else "http://provider/playlist.m3u8"))
        )
        # Xtream-only fields.
        self.username.setVisible(is_xtream)
        self.password.setVisible(is_xtream)
        # Headers most relevant for URL sources; EPG is meaningless for a
        # folder of local files.
        for w in (self.user_agent, self.referer):
            w.setVisible(not is_file and not is_folder)
        self.epg_url.setVisible(not is_folder)

    def _browse_file(self) -> None:
        if self.kind.currentData() == "local_folder":
            path = QFileDialog.getExistingDirectory(self, "Select media folder")
        else:
            path, _ = QFileDialog.getOpenFileName(self, "Select M3U file", "", "M3U playlists (*.m3u *.m3u8);;All files (*)")
        if path:
            self.url.setText(path)

    def _load(self, s: IPTVSourceConfig) -> None:
        self.name.setText(s.name)
        kind_map = {"m3u_url": 0, "m3u_file": 1, "xtream": 2, "local_folder": 3}
        self.kind.setCurrentIndex(kind_map.get(s.kind, 0))
        self.url.setText(s.url)
        self.user_agent.setText(s.user_agent)
        self.referer.setText(s.referer)
        self.username.setText(s.username)
        self.password.setText(s.password)
        self.auto_refresh.setValue(s.auto_refresh_minutes)
        self.epg_url.setText(getattr(s, "epg_url", ""))
        self.exclude_groups.setText(pattern_text(getattr(s, "exclude_groups", "")))
        self.exclude_names.setText(pattern_text(getattr(s, "exclude_names", "")))
        ct_map = {"auto": 0, "live": 1, "vod": 2}
        self.content_type.setCurrentIndex(
            ct_map.get(getattr(s, "content_type", "auto"), 0))
        self.enabled.setChecked(s.enabled)

    def accept(self) -> None:
        if self.kind.currentData() != "local_folder":
            error = _epg_url_error(self.epg_url.text())
            if error:
                QMessageBox.warning(self, tr('Invalid EPG URL'), error)
                self.epg_url.setFocus()
                return
        # The Play tab applies the hide patterns to every entry each time
        # they change: their number is capped, and so is the length of a
        # field (the agent's tool refuses the same two).
        from iptv.visibility import MAX_PATTERNS, MAX_PATTERN_CHARS, pattern_text, parse_patterns
        for widget in (self.exclude_groups, self.exclude_names):
            text = widget.text()
            if len(text) > MAX_PATTERN_CHARS:
                QMessageBox.warning(self, tr('Hide patterns too long'), tr(
                    'At most {n} characters per field — shorten the patterns.').format(
                    n=MAX_PATTERN_CHARS))
                widget.setFocus()
                return
            if len(parse_patterns(text)) > MAX_PATTERNS:
                QMessageBox.warning(self, tr('Too many patterns'), tr(
                    'At most {n} hide patterns per field — shorten the list.').format(
                    n=MAX_PATTERNS))
                widget.setFocus()
                return
        super().accept()

    def to_source(self, existing: Optional[IPTVSourceConfig] = None) -> IPTVSourceConfig:
        sid = existing.id if existing else str(uuid.uuid4())
        return IPTVSourceConfig(
            id=sid,
            name=self.name.text().strip() or "Untitled",
            kind=self.kind.currentData(),
            url=self.url.text().strip(),
            user_agent=self.user_agent.text().strip(),
            referer=self.referer.text().strip(),
            username=self.username.text().strip(),
            password=self.password.text(),
            auto_refresh_minutes=self.auto_refresh.value(),
            epg_url=self.epg_url.text().strip(),
            content_type=self.content_type.currentData() or "auto",
            exclude_groups=self.exclude_groups.text().strip(),
            exclude_names=self.exclude_names.text().strip(),
            enabled=self.enabled.isChecked(),
        )


class IPTVSourcesDialog(_SettingsPage):
    """Playlist sources table (add/edit/remove). Mutations apply to
    config.iptv.sources immediately; OK/Cancel only decides whether the
    caller persists to disk.

    With the running manager it also shows each source's last stream-check
    tally and account (Xtream), and "Check streams…" opens the check page
    for the selected source."""

    wants_manager = True
    # Forwarded from the Stream Check page opened by "Check streams…".
    health_changed = Signal()

    def __init__(self, config: DeeptorrentConfig, parent: Optional[QWidget] = None,
                 manager=None) -> None:
        super().__init__(config, "IPTV — Playlist Sources", parent)
        self._manager = manager

        src_group = QGroupBox(tr('Playlist Sources'))
        sl = QVBoxLayout(src_group)

        self.table = QTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels(
            [tr('Name'), tr('Type'), tr('URL / Server'), tr('Auto-refresh'), tr('Status'), tr('Enabled')])
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        sl.addWidget(self.table)

        btns = QHBoxLayout()
        add_btn = QPushButton(tr('+ Add'))
        add_btn.setObjectName("btn_accent")
        add_btn.clicked.connect(self._add_source)
        btns.addWidget(add_btn)
        edit_btn = QPushButton(tr('Edit'))
        edit_btn.clicked.connect(self._edit_source)
        btns.addWidget(edit_btn)
        del_btn = QPushButton(tr('Remove'))
        del_btn.clicked.connect(self._remove_source)
        btns.addWidget(del_btn)
        self.check_btn = QPushButton(tr('Check streams…'))
        self.check_btn.setToolTip(tr('Find dead streams in the selected source.'))
        self.check_btn.clicked.connect(self._check_source)
        self.check_btn.setEnabled(manager is not None)
        btns.addWidget(self.check_btn)
        btns.addStretch()
        sl.addLayout(btns)
        self.body.addWidget(src_group)
        self._load_sources()
        # The base page sized itself before this table existed — refit now.
        roomy(self)

    def _load_sources(self) -> None:
        self.table.setRowCount(len(self.config.iptv.sources))
        for r, s in enumerate(self.config.iptv.sources):
            self.table.setItem(r, 0, QTableWidgetItem(s.name))
            self.table.setItem(r, 1, QTableWidgetItem(s.kind))
            self.table.setItem(r, 2, QTableWidgetItem(s.url))
            self.table.setItem(r, 3, QTableWidgetItem(f"{s.auto_refresh_minutes} min"))
            status = QTableWidgetItem(_health_summary_text(self._manager, s))
            account, warn = (_account_text(self._manager.account_status(s.id))
                             if self._manager is not None else ("", False))
            if warn:
                status.setForeground(QColor(232, 112, 96))
            self.table.setItem(r, 4, status)
            self.table.setItem(r, 5, QTableWidgetItem("Yes" if s.enabled else "No"))

    def _check_source(self) -> None:
        s = self._selected_source()
        if s is None:
            return
        page = IPTVStreamCheckDialog(self.config, self, manager=self._manager,
                                     source_id=s.id)
        page.health_changed.connect(self.health_changed)
        page.exec()
        self._load_sources()

    def _selected_source(self) -> Optional[IPTVSourceConfig]:
        r = self.table.currentRow()
        if r < 0 or r >= len(self.config.iptv.sources):
            return None
        return self.config.iptv.sources[r]

    def _add_source(self) -> None:
        dlg = _SourceEditDialog(parent=self)
        if dlg.exec() == QDialog.Accepted:
            self.config.iptv.sources.append(dlg.to_source())
            self._load_sources()

    def _edit_source(self) -> None:
        s = self._selected_source()
        if s is None:
            return
        dlg = _SourceEditDialog(source=s, parent=self)
        if dlg.exec() == QDialog.Accepted:
            idx = self.table.currentRow()
            self.config.iptv.sources[idx] = dlg.to_source(existing=s)
            self._load_sources()

    def _remove_source(self) -> None:
        s = self._selected_source()
        if s is None:
            return
        if QMessageBox.question(self, tr('Remove source'), f"Remove '{s.name}'?") == QMessageBox.Yes:
            del self.config.iptv.sources[self.table.currentRow()]
            self._load_sources()


class IPTVMetadataDialog(_SettingsPage):
    """Disk cache, EPG toggle. TMDb key lives in Settings → AI & API Keys.

    When the running IPTVManager is passed in, the page also shows the live
    disk usage and offers a "delete all" for the derived caches (artwork
    files + metadata lookups). Playlists, EPG, favorites and watch history
    are NOT touched — only data that re-downloads on demand."""

    cache_cleared = Signal()        # a clear finished — grids must reset tiles
    _stats_ready = Signal(dict)     # worker thread -> GUI
    _clear_done = Signal(dict)      # worker thread -> GUI

    def __init__(self, config: DeeptorrentConfig, parent: Optional[QWidget] = None,
                 manager=None) -> None:
        super().__init__(config, "IPTV — Metadata & Cache", parent)
        self._manager = manager

        cache_group = QGroupBox(tr('Cache'))
        cl = QFormLayout(cache_group)
        self.cache_dir = QLineEdit()
        self.cache_dir.setPlaceholderText(tr('Default: ~/.deeptorrent/iptv'))
        cl.addRow(tr('Cache location:'), self.cache_dir)
        browse = QPushButton(tr('Browse…'))
        browse.clicked.connect(self._browse_cache_dir)
        cl.addRow("", browse)
        self.cache_limit = QSpinBox()
        self.cache_limit.setRange(50, 51200)
        self.cache_limit.setSuffix(" MB")
        self.cache_limit.setToolTip(
            "Disk cap for cached covers/artwork. When the cache grows past\n"
            "this, the least-recently-viewed images are evicted first.")
        cl.addRow(tr('Cache size limit:'), self.cache_limit)
        self.framegrab = QCheckBox(tr('Frame-grab poster fallback'))
        self.framegrab.setToolTip(
            "When no metadata provider finds a poster for a movie/series,\n"
            "grab a frame from the stream itself with FFmpeg (100% coverage).\n"
            "Only ever runs for tiles currently on screen — each grab opens\n"
            "a video connection to your provider, so off-screen entries are\n"
            "never grabbed.")
        cl.addRow("", self.framegrab)
        self.enable_epg = QCheckBox(tr('Enable EPG (XMLTV) when available'))
        cl.addRow("", self.enable_epg)
        self.epg_url = QLineEdit()
        self.epg_url.setPlaceholderText("https://provider/epg.xml")
        self.epg_url.setToolTip(
            "XMLTV guide URL applied to every source that doesn't have its\n"
            "own per-source EPG URL. Precedence: per-source > this > the\n"
            "playlist's own url-tvg. Programme times are stored with their\n"
            "UTC offsets, so the guide always shows correctly in your\n"
            "system's timezone.")
        cl.addRow(tr('EPG URL (all sources):'), self.epg_url)
        self.xtream_series_concurrency = QSpinBox()
        self.xtream_series_concurrency.setRange(1, 6)
        self.xtream_series_concurrency.setToolTip(
            "Maximum simultaneous Xtream get_series_info requests. A low value\n"
            "reduces provider rate limiting; changes apply on the next refresh.")
        cl.addRow(tr('Xtream series requests:'), self.xtream_series_concurrency)
        self.body.addWidget(cache_group)

        if manager is not None:
            usage_group = QGroupBox(tr('Disk Usage'))
            ul = QVBoxLayout(usage_group)
            self.usage_label = _make_hint("Calculating…")
            ul.addWidget(self.usage_label)
            self.clear_btn = QPushButton(tr('Delete All Cached Artwork && Metadata…'))
            self.clear_btn.setToolTip(
                "Deletes every cached cover, logo and metadata lookup.\n"
                "Playlists, favorites and watch history are kept; artwork\n"
                "and metadata simply re-download as you browse.")
            self.clear_btn.clicked.connect(self._clear_caches)
            ul.addWidget(self.clear_btn)
            self.body.addWidget(usage_group)
            self._stats_ready.connect(self._show_stats)
            self._clear_done.connect(self._on_clear_done)
            self._refresh_stats()

        self.cache_dir.setText(self.config.iptv.cache_dir)
        self.cache_limit.setValue(self.config.iptv.cache_limit_mb)
        self.framegrab.setChecked(self.config.iptv.framegrab_posters)
        self.enable_epg.setChecked(self.config.iptv.enable_epg)
        self.epg_url.setText(self.config.iptv.epg_url)
        self.xtream_series_concurrency.setValue(
            self.config.iptv.xtream_series_concurrency)

    @staticmethod
    def _fmt_mb(n: float) -> str:
        return f"{n / (1024 * 1024):,.1f} MB" if n < 1024 ** 3 else f"{n / 1024 ** 3:,.2f} GB"

    def _refresh_stats(self) -> None:
        def _work() -> None:
            try:
                _emit(self._stats_ready, self._manager.cache_stats())
            except Exception:
                logger.exception("cache stats failed")
        threading.Thread(target=_work, daemon=True).start()

    def _show_stats(self, s: dict) -> None:
        self._last_stats = s
        self.usage_label.setText(
            f"Artwork: {self._fmt_mb(s.get('full_bytes', 0) + s.get('thumb_bytes', 0))} "
            f"({s.get('full_files', 0):,} images)\n"
            f"Metadata: {s.get('metadata_rows', 0):,} lookups "
            f"(database {self._fmt_mb(s.get('db_bytes', 0))} incl. playlists/EPG)\n"
            f"Total: {self._fmt_mb(s.get('total_bytes', 0))} "
            f"(limit {self._fmt_mb(self.config.iptv.cache_limit_mb * 1024 * 1024)})")

    def _clear_caches(self) -> None:
        s = getattr(self, "_last_stats", None) or {}
        total = self._fmt_mb(s.get("total_bytes", 0)) if s else "the cached data"
        if QMessageBox.question(
                self, tr('Delete caches'),
                f"Delete all cached artwork and metadata ({total})?\n\n"
                "Covers, logos and metadata re-download as you browse.\n"
                "Playlists, EPG, favorites and watch history are kept.",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
            return
        self.clear_btn.setEnabled(False)
        self.clear_btn.setText(tr('Deleting…'))
        self._manager.clear_caches_async(lambda summary: _emit(self._clear_done, summary))

    def _on_clear_done(self, summary: dict) -> None:
        self.clear_btn.setEnabled(True)
        self.clear_btn.setText(tr('Delete All Cached Artwork && Metadata…'))
        freed = summary.get("artwork_bytes", 0)
        QMessageBox.information(
            self, tr('Caches deleted'),
            f"Freed {self._fmt_mb(freed)} of artwork "
            f"({summary.get('artwork_files', 0):,} files) and "
            f"{summary.get('metadata_rows', 0):,} metadata lookups.")
        self.cache_cleared.emit()
        self._refresh_stats()

    def _browse_cache_dir(self) -> None:
        d = QFileDialog.getExistingDirectory(self, "Choose cache directory")
        if d:
            self.cache_dir.setText(d)

    def accept(self) -> None:
        epg_error = _epg_url_error(self.epg_url.text())
        if epg_error:
            QMessageBox.warning(self, tr('Invalid EPG URL'), epg_error)
            self.epg_url.setFocus()
            return
        # Validate the cache directory before saving: it must be creatable
        # and writable, or the IPTV cache will fail at runtime.
        cache_dir = self.cache_dir.text().strip()
        if cache_dir:
            try:
                os.makedirs(cache_dir, exist_ok=True)
                probe = os.path.join(cache_dir, ".deeptorrent_write_test")
                with open(probe, "w") as f:
                    f.write("ok")
                os.unlink(probe)
            except OSError as exc:
                QMessageBox.warning(self, tr('Invalid cache location'),
                                    f"Cannot use this cache directory:\n{exc}")
                return
        self.config.iptv.cache_dir = cache_dir
        self.config.iptv.cache_limit_mb = self.cache_limit.value()
        self.config.iptv.framegrab_posters = self.framegrab.isChecked()
        self.config.iptv.enable_epg = self.enable_epg.isChecked()
        self.config.iptv.epg_url = self.epg_url.text().strip()
        self.config.iptv.xtream_series_concurrency = \
            self.xtream_series_concurrency.value()
        if self._manager is not None:
            # Apply the (possibly lowered) cap to the running app right away.
            self._manager.cache_limit_mb = self.cache_limit.value()
            self._manager.enforce_cache_limit_async()
            self._manager.set_framegrab_enabled(self.framegrab.isChecked())
            self._manager.xtream_series_concurrency = \
                self.xtream_series_concurrency.value()
            # Fetches the guide immediately when the URL changed.
            self._manager.set_epg(self.config.iptv.epg_url, self.enable_epg.isChecked())
        super().accept()


class IPTVSubtitlesDialog(_SettingsPage):
    """Preferred audio/subtitle languages. OpenSubtitles keys live in Settings → AI & API Keys."""

    def __init__(self, config: DeeptorrentConfig, parent: Optional[QWidget] = None) -> None:
        super().__init__(config, "IPTV — Subtitles & Languages", parent)

        lang_group = QGroupBox(tr('Preferred Languages'))
        ll = QFormLayout(lang_group)
        self.pref_audio_lang = _lang_combo()
        ll.addRow(tr('Audio language:'), self.pref_audio_lang)
        self.pref_sub_lang = _lang_combo()
        ll.addRow(tr('Subtitle language:'), self.pref_sub_lang)
        ll.addRow("", _make_hint(
            "When a file has multiple tracks, the one in this language is selected "
            "automatically on playback. Also the default language for subtitle searches "
            "(CC menu and the agent). Pick from the list or type any ISO code (e.g. uk, vie)."))
        self.body.addWidget(lang_group)

        _set_lang_combo(self.pref_audio_lang, self.config.iptv.preferred_audio_lang)
        _set_lang_combo(self.pref_sub_lang, self.config.iptv.preferred_sub_lang)

    def accept(self) -> None:
        self.config.iptv.preferred_audio_lang = _parse_lang_text(self.pref_audio_lang.currentText())
        self.config.iptv.preferred_sub_lang = _parse_lang_text(self.pref_sub_lang.currentText())
        super().accept()


class IPTVPlaybackDialog(_SettingsPage):
    """Player backend, decoding, buffering, torrent throttling."""

    def __init__(self, config: DeeptorrentConfig, parent: Optional[QWidget] = None) -> None:
        super().__init__(config, "IPTV — Playback", parent)

        play_group = QGroupBox(tr('Playback'))
        pl = QFormLayout(play_group)
        self.player = QComboBox()
        self.player.addItems(["mpv (libmpv)", "libVLC"])
        self.player.setItemData(0, "mpv")
        self.player.setItemData(1, "vlc")
        pl.addRow(tr('Preferred player:'), self.player)

        self.hwdec = QComboBox()
        self.hwdec.addItems(["auto-safe (recommended)", "auto", "no (software)"])
        self.hwdec.setItemData(0, "auto-safe")
        self.hwdec.setItemData(1, "auto")
        self.hwdec.setItemData(2, "no")
        pl.addRow(tr('Hardware decoding:'), self.hwdec)

        self.cache = QSpinBox()
        self.cache.setRange(1, 120)
        self.cache.setSuffix(" s")
        self.cache.setToolTip(tr(
            "How many seconds of the stream to buffer before playback starts,"
            " and to keep buffered while it plays. A slow stream that stutters"
            " every couple of seconds usually improves a lot here."))
        pl.addRow(tr('Startup buffer:'), self.cache)

        self.live_pause_buffer = QSpinBox()
        self.live_pause_buffer.setRange(0, 3600)
        self.live_pause_buffer.setSingleStep(30)
        self.live_pause_buffer.setSuffix(" s")
        self.live_pause_buffer.setSpecialValueText("Disabled")
        self.live_pause_buffer.setToolTip(
            "mpv only: keeps a bounded volatile cache so a live channel can be\n"
            "paused and briefly rewound. This is not durable timeshift; the\n"
            "buffer is lost on stop and high-bitrate channels retain less time."
        )
        pl.addRow(tr('Live bounded pause buffer:'), self.live_pause_buffer)

        self.recording_dir = QLineEdit()
        self.recording_dir.setPlaceholderText(tr('Default: ~/Videos/DeepFlux Recordings'))
        self.recording_dir.setToolTip(
            "Folder for explicit live/network stream recordings. Recordings\n"
            "use FFmpeg stream copy and unique, sanitized .mkv filenames."
        )
        pl.addRow(tr('Recording folder:'), self.recording_dir)
        recording_browse = QPushButton(tr('Browse…'))
        recording_browse.clicked.connect(self._browse_recording_dir)
        pl.addRow("", recording_browse)

        self.overscan = QDoubleSpinBox()
        self.overscan.setRange(0.0, 5.0)
        self.overscan.setSingleStep(0.1)
        self.overscan.setSuffix(" %")
        self.overscan.setToolTip(
            "Zooms the video slightly so dirty edge rows in broadcast streams are\n"
            "pushed off-screen instead of showing as a faint bright line at the\n"
            "frame edge (0.5% ≈ 5 px per side at 1080p). mpv backend only."
        )
        pl.addRow(tr('Video overscan:'), self.overscan)

        self.audio_delay = QDoubleSpinBox()
        self.audio_delay.setRange(-1.0, 1.0)
        self.audio_delay.setSingleStep(0.05)
        self.audio_delay.setDecimals(2)
        self.audio_delay.setSuffix(" s")
        self.audio_delay.setToolTip(
            "Audio sync offset — shifts the audio track relative to the\n"
            "video. Positive values delay the audio (play it later) to\n"
            "compensate for video-path latency such as SVP 4 motion\n"
            "interpolation, whose frame synthesis renders behind the audio\n"
            "clock. Adjusted live from the player's audio menu or the +/-\n"
            "keys; this is the default applied on every playback."
        )
        pl.addRow(tr('Audio sync offset:'), self.audio_delay)

        self.interpolation = QCheckBox(tr('Smooth motion (frame interpolation)'))
        self.interpolation.setToolTip(
            "Blends frames to smooth out fps/refresh-rate mismatch judder.\n"
            "Small GPU cost; mpv backend only.\n"
            "Note: this is NOT TV-style motion smoothing — it never creates\n"
            "new frames, and has no visible effect when the video fps divides\n"
            "the refresh rate (e.g. 24 fps movies on a 120 Hz display).\n"
            "Files and VOD only — live TV always plays without it."
        )
        pl.addRow("", self.interpolation)

        self.svp = QCheckBox(tr('SVP motion interpolation (soap-opera effect)'))
        self.svp.setToolTip(
            "True motion interpolation — synthesizes intermediate frames, so\n"
            "24 fps movies move like high-frame-rate video (verified here:\n"
            "23.976 -> 119.88 fps).\n\n"
            "Requires your own SVP 4 install (svp-team.com, 30-day trial);\n"
            "nothing is bundled. On by default whenever SVP 4 is found —\n"
            "untick to disable. Playback then runs in SVP's mpv player,\n"
            "embedded in this window. Costs GPU; takes effect on the next\n"
            "file you play. Local files and VOD only — live TV always\n"
            "plays without SVP."
        )
        from iptv import svp as _svp
        _inst = _svp.find_install()
        if _inst is None or not _inst.mpv_exe:
            self.svp.setEnabled(False)
            if _inst is None:
                self.svp.setText(tr('SVP motion interpolation (SVP 4 not installed)'))
                self.svp.setToolTip(
                    "No SVP 4 installation was found on this machine.\n"
                    "Install SVP 4 (30-day trial at svp-team.com) to enable\n"
                    "true motion interpolation, then reopen this dialog."
                )
            else:
                # SVP is there but the user skipped the mpv component, which
                # is the player we embed.
                self.svp.setText(tr('SVP motion interpolation (SVP mpv component missing)'))
                self.svp.setToolTip(
                    "SVP 4 is installed but its mpv player component is not.\n"
                    "Re-run the SVP installer and include the mpv package\n"
                    "(\"[VPS_64] mpv video player\"), then reopen this dialog."
                )
        pl.addRow("", self.svp)

        self.milkdrop = QCheckBox(tr('MilkDrop visualizer for audio files'))
        self.milkdrop.setToolTip(
            tr("Plays audio files with a MilkDrop (Butterchurn) visualization\n"
               "instead of a black screen. Presets are .milk files — drop more\n"
               "into the MilkDrop folder or %USERPROFILE%\\.deeptorrent\\presets.")
        )
        pl.addRow("", self.milkdrop)

        self.preset = QComboBox()
        for path in list_presets():
            self.preset.addItem(preset_name(path), os.path.basename(path))
        if self.preset.count() == 0:
            self.preset.addItem(tr('(no .milk presets found)'), "")
        self.preset.setToolTip(tr('Which MilkDrop preset to start with.'))
        pl.addRow(tr('MilkDrop preset:'), self.preset)

        self.auto_next = QCheckBox(tr('Auto-try next source on dead stream'))
        self.auto_next.setToolTip(tr(
            'When a live channel still does not answer after the retries, the same '
            'channel from another of your sources (or another listing of it) is tried '
            'automatically. Switched off, the error screen offers a button for it instead.'))
        pl.addRow("", self.auto_next)
        self.body.addWidget(play_group)

        throttle_group = QGroupBox(tr('Torrent Throttling While Playing'))
        tl = QFormLayout(throttle_group)
        self.throttle = QCheckBox(tr('Limit torrent speed while playing'))
        self.throttle.setToolTip(tr("Caps torrent download/upload while a stream plays so the video doesn't starve."))
        tl.addRow("", self.throttle)
        self.throttle_dl = QSpinBox()
        self.throttle_dl.setRange(0, 1000000)
        self.throttle_dl.setSuffix(" KB/s")
        tl.addRow(tr('Torrent download cap:'), self.throttle_dl)
        self.throttle_ul = QSpinBox()
        self.throttle_ul.setRange(0, 1000000)
        self.throttle_ul.setSuffix(" KB/s")
        tl.addRow(tr('Torrent upload cap:'), self.throttle_ul)
        self.body.addWidget(throttle_group)

        idx = max(0, self.player.findData(self.config.iptv.preferred_player))
        self.player.setCurrentIndex(idx)
        hidx = max(0, self.hwdec.findData(self.config.iptv.hwdec))
        self.hwdec.setCurrentIndex(hidx if hidx >= 0 else 0)
        self.cache.setValue(self.config.iptv.cache_seconds)
        self.live_pause_buffer.setValue(self.config.iptv.live_pause_buffer_seconds)
        self.recording_dir.setText(self.config.iptv.recording_dir)
        self.overscan.setValue(self.config.iptv.overscan_pct)
        self.audio_delay.setValue(self.config.iptv.audio_delay)
        self.interpolation.setChecked(self.config.iptv.interpolation)
        self.svp.setChecked(self.config.iptv.svp_enabled and self.svp.isEnabled())
        self.milkdrop.setChecked(self.config.iptv.milkdrop_enabled)
        pidx = self.preset.findData(self.config.iptv.milkdrop_preset)
        self.preset.setCurrentIndex(pidx if pidx >= 0 else 0)
        self.auto_next.setChecked(self.config.iptv.auto_try_next_source)
        self.throttle.setChecked(self.config.iptv.throttle_torrents)
        self.throttle_dl.setValue(self.config.iptv.throttle_download_kb)
        self.throttle_ul.setValue(self.config.iptv.throttle_upload_kb)

    def _browse_recording_dir(self) -> None:
        directory = QFileDialog.getExistingDirectory(self, "Choose recording folder")
        if directory:
            self.recording_dir.setText(directory)

    def accept(self) -> None:
        recording_dir = self.recording_dir.text().strip()
        if recording_dir:
            try:
                os.makedirs(recording_dir, exist_ok=True)
            except OSError as exc:
                QMessageBox.warning(
                    self, tr('Invalid recording folder'),
                    f"Cannot use this recording folder:\n{exc}")
                return
        self.config.iptv.preferred_player = self.player.currentData()
        self.config.iptv.hwdec = self.hwdec.currentData()
        self.config.iptv.cache_seconds = self.cache.value()
        self.config.iptv.live_pause_buffer_seconds = self.live_pause_buffer.value()
        self.config.iptv.recording_dir = recording_dir
        self.config.iptv.overscan_pct = self.overscan.value()
        self.config.iptv.audio_delay = self.audio_delay.value()
        self.config.iptv.interpolation = self.interpolation.isChecked()
        # A greyed-out (SVP missing) box can only stay off; a disabled box
        # still reports its checked state, so gate it explicitly.
        self.config.iptv.svp_enabled = self.svp.isEnabled() and self.svp.isChecked()
        self.config.iptv.milkdrop_enabled = self.milkdrop.isChecked()
        self.config.iptv.milkdrop_preset = self.preset.currentData() or ""
        self.config.iptv.auto_try_next_source = self.auto_next.isChecked()
        self.config.iptv.throttle_torrents = self.throttle.isChecked()
        self.config.iptv.throttle_download_kb = self.throttle_dl.value()
        self.config.iptv.throttle_upload_kb = self.throttle_ul.value()
        super().accept()


# (menu label, dialog class) — the Settings menu's Play zone and the Play
# tab's gear picker are both built from this list. Labels stay ENGLISH here on
# purpose:
# this module is imported during `gui/__init__` (via main_window), long before
# the UI language is set — consumers translate with gui.i18n.tr at render time.
def _health_summary_text(manager, s: IPTVSourceConfig) -> str:
    """The Sources table's Status cell: the last check's tally and, for an
    Xtream source, what the account says (expiry, connections)."""
    if manager is None:
        return ""
    parts = []
    try:
        summary = manager.stream_health_summary(s.id)
        counts = summary["counts"]
        if summary["checked"]:
            ok = counts.get(iptv_health.OK, 0)
            problems = sum(n for k, n in counts.items() if k in iptv_health.PROBLEM_STATUSES)
            tally = tr('{ok} OK') if not problems else tr('{ok} OK · {problems} problems')
            parts.append(tally.format(ok=ok, problems=problems))
        account, _warn = _account_text(manager.account_status(s.id))
        if account:
            parts.append(account)
    except Exception:
        logger.debug("health summary failed", exc_info=True)
    return "  ·  ".join(parts)


def _account_text(account) -> tuple:
    """(text, warn) for an Xtream account: status, expiry and the connections
    in use. ``warn`` is True when it is not active or expires within a week."""
    if not account:
        return "", False
    bits = []
    status = str(account.get("status") or "")
    warn = status.lower() not in ("", "active", "1", "enabled")
    if status:
        bits.append(status if not warn or status.lower() != "expired" else tr("Expired"))
    expires = iptv_health.account_expiry_text(account)
    days = iptv_health.account_days_left(account)
    if expires:
        if days is not None and days <= 7:
            warn = True
            bits.append(tr('expires {date} (in {days} days)').format(date=expires, days=max(days, 0)))
        else:
            bits.append(tr('until {date}').format(date=expires))
    used, limit = account.get("active_cons"), account.get("max_connections")
    if used not in (None, "") and limit not in (None, ""):
        bits.append(tr('{used} of {limit} connections in use').format(used=used, limit=limit))
    return " · ".join(bits), warn


class IPTVStreamCheckDialog(_SettingsPage):
    """Find dead streams before pressing Play.

    Checks a sample of one source's channels and movies (iptv.health, run by
    the manager on its own workers) and lists what came back. Every answer
    reaches this page through a signal; nothing touches a widget off the
    GUI thread."""

    wants_manager = True
    # A run this big lists problems only: a 100,000-row table of OK entries
    # would freeze the page — and hide what the run is FOR.
    LIST_PROBLEMS_ONLY_OVER = 1000
    health_changed = Signal()      # verdicts changed — tiles and rows repaint
    _result = Signal(object)       # worker -> GUI: (item, Verdict)
    _done = Signal(object)         # worker -> GUI: summary dict
    _server = Signal(object)       # worker -> GUI: host report dict

    def __init__(self, config: DeeptorrentConfig, parent: Optional[QWidget] = None,
                 manager=None, source_id: str = "") -> None:
        super().__init__(config, "IPTV — Stream Check", parent)
        self._manager = manager
        self._touched = False
        self._running = False
        self._counts: dict = {}
        self._total = 0
        self._row_problem: list = []     # per results row: is the verdict a problem?
        self._list_problems_only = False  # huge run: OK rows never enter the table
        self._unlisted_ok = 0

        box = QGroupBox(tr('Stream Check'))
        bl = QVBoxLayout(box)
        form = QFormLayout()
        self.source = QComboBox()
        for s in config.iptv.sources:
            self.source.addItem(s.name, s.id)
        self.source.currentIndexChanged.connect(self._show_account)
        form.addRow(tr('Source:'), self.source)
        self.account_lbl = _make_hint("")
        form.addRow("", self.account_lbl)
        row1 = QHBoxLayout()
        self.live_n = QSpinBox()
        self.live_n.setRange(0, 100000)
        self.live_n.setValue(500)
        self.live_n.setSuffix(" " + tr('entries'))
        row1.addWidget(_make_hint(tr('Live channels to check:')))
        row1.addWidget(self.live_n)
        self.vod_n = QSpinBox()
        self.vod_n.setRange(0, 100000)
        self.vod_n.setValue(100)
        self.vod_n.setSuffix(" " + tr('entries'))
        row1.addWidget(_make_hint(tr('Movies to check:')))
        row1.addWidget(self.vod_n)
        row1.addStretch()
        bl.addLayout(row1)
        self.deep = QCheckBox(tr('Thorough — also follow HLS playlists to the first segment (slower)'))
        bl.addWidget(self.deep)
        bl.addWidget(_make_hint(tr(
            "Each check opens a stream for a moment, reads a little and closes it. "
            "A provider that caps connections may answer “Busy” while you are "
            "watching — that is not a verdict on the channel. Streams inside your "
            "own network are contacted only for playlists that came from there.")))

        btns = QHBoxLayout()
        self.check_btn = QPushButton(tr('Check streams'))
        self.check_btn.setObjectName("btn_accent")
        self.check_btn.clicked.connect(lambda: self._start(False))
        btns.addWidget(self.check_btn)
        self.recheck_btn = QPushButton(tr('Re-check problems'))
        self.recheck_btn.setToolTip(tr('Check only the entries the last check found a problem with.'))
        self.recheck_btn.clicked.connect(lambda: self._start(True))
        btns.addWidget(self.recheck_btn)
        self.cancel_btn = QPushButton(tr('Cancel'))
        self.cancel_btn.setEnabled(False)
        self.cancel_btn.clicked.connect(self._cancel)
        btns.addWidget(self.cancel_btn)
        self.forget_btn = QPushButton(tr('Forget results'))
        self.forget_btn.setToolTip(tr('Clears the verdicts of this source.'))
        self.forget_btn.clicked.connect(self._forget)
        btns.addWidget(self.forget_btn)
        self.server_btn = QPushButton(tr('Test server'))
        self.server_btn.setToolTip(tr('Connects to the source’s server a few times and times it.'))
        self.server_btn.clicked.connect(self._test_server)
        btns.addWidget(self.server_btn)
        btns.addStretch()
        bl.addLayout(btns)
        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.progress.hide()
        bl.addWidget(self.progress)
        self.status_lbl = _make_hint("")
        bl.addWidget(self.status_lbl)
        self.body.addWidget(box)

        res = QGroupBox(tr('Results'))
        rl = QVBoxLayout(res)
        flt = QHBoxLayout()
        self.only_problems = QCheckBox(tr('Problems only'))
        self.only_problems.toggled.connect(self._apply_filter)
        flt.addWidget(self.only_problems)
        self.copy_btn = QPushButton(tr('Copy list'))
        self.copy_btn.clicked.connect(self._copy_list)
        flt.addWidget(self.copy_btn)
        flt.addStretch()
        rl.addLayout(flt)
        self.table = QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(
            [tr('Name'), tr('Status'), tr('Detail'), tr('ms'), tr('Checked')])
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.verticalHeader().setDefaultSectionSize(20)
        rl.addWidget(self.table)
        self.body.addWidget(res)

        self._result.connect(self._on_result)
        self._done.connect(self._on_done)
        self._server.connect(self._on_server)
        if self._manager is None:
            self.check_btn.setEnabled(False)
            self.recheck_btn.setEnabled(False)
            self.forget_btn.setEnabled(False)
            self.server_btn.setEnabled(False)
            self.status_lbl.setText(tr('Start the Play tab first — the check runs on its playlist.'))
        idx = self.source.findData(source_id) if source_id else -1
        if idx >= 0:
            self.source.setCurrentIndex(idx)
        self._show_account()
        roomy(self)

    # -- run -----------------------------------------------------------------
    def _source_id(self) -> str:
        return str(self.source.currentData() or "")

    def _show_account(self) -> None:
        account, warn = _account_text(
            self._manager.account_status(self._source_id()) if self._manager else None)
        self.account_lbl.setText(tr('Account: {text}').format(text=account) if account else "")
        self.account_lbl.setStyleSheet(
            "color: #e67e22; font-weight: bold;" if warn else "")   # the registered warning orange

    def _start(self, only_problems: bool) -> None:
        if self._manager is None or self._running:
            return
        sid = self._source_id()
        if self._manager.playlist_for(sid) is None:
            self.status_lbl.setText(tr('This source has not loaded yet — wait for the Play tab to finish.'))
            return
        self.table.setRowCount(0)
        self._row_problem = []
        self._counts = {}
        self._total = 0
        self._list_problems_only = (
            not only_problems
            and self.live_n.value() + self.vod_n.value() > self.LIST_PROBLEMS_ONLY_OVER)
        self._unlisted_ok = 0
        started = self._manager.check_streams_async(
            sid, live_limit=self.live_n.value(), vod_limit=self.vod_n.value(),
            deep=self.deep.isChecked(), only_problems=only_problems,
            on_result=lambda item, v: _emit(self._result, (item, v)),
            on_done=lambda summary: _emit(self._done, summary))
        if started:
            self._running = True
            self._set_running(True)
            return
        if self._manager.stream_check_running():
            self.status_lbl.setText(tr('A check is already running.'))
        elif only_problems:
            self.status_lbl.setText(tr('No problems on record — run a check first.'))
        else:
            self.status_lbl.setText(tr('Nothing to check.'))

    def _set_running(self, on: bool) -> None:
        self.cancel_btn.setEnabled(on)
        self.check_btn.setEnabled(not on and self._manager is not None)
        self.recheck_btn.setEnabled(not on and self._manager is not None)
        self.source.setEnabled(not on)
        self.progress.setVisible(on)
        if on:
            self.progress.setRange(0, 0)    # busy indicator until the first answer
            self.status_lbl.setText(tr('Checking…'))

    def _cancel(self) -> None:
        if self._manager is not None:
            self._manager.cancel_stream_check()

    def _on_result(self, pair) -> None:
        from gui.iptv_tab import _paint_text
        item, verdict = pair
        self._touched = True
        self._counts[verdict.status] = self._counts.get(verdict.status, 0) + 1
        checked = sum(self._counts.values())
        # Huge run: the counts stay complete, but OK rows never enter the
        # table — it would hold a hundred thousand of them.
        if self._list_problems_only and not verdict.is_problem:
            self._unlisted_ok += 1
            self._say_counts(checked)
            return
        r = self.table.rowCount()
        self.table.insertRow(r)
        self._row_problem.append(verdict.is_problem)
        name = getattr(item, "name", "") or getattr(item, "display_name", "") or ""
        cells = (_paint_text(name), tr(verdict.label), _paint_text(verdict.detail),
                 str(verdict.latency_ms) if verdict.latency_ms else "",
                 time.strftime("%H:%M", time.localtime()))
        for c, text in enumerate(cells):
            cell = QTableWidgetItem(text)
            if c == 1 and verdict.is_problem:
                cell.setForeground(QColor(232, 112, 96))
            self.table.setItem(r, c, cell)
        if self.only_problems.isChecked() and not verdict.is_problem:
            self.table.setRowHidden(r, True)
        self.table.scrollToBottom()
        self._say_counts(checked)

    def _say_counts(self, checked: int) -> None:
        ok = self._counts.get(iptv_health.OK, 0)
        problems = sum(n for k, n in self._counts.items() if k in iptv_health.PROBLEM_STATUSES)
        self.status_lbl.setText(tr('Checked {checked} — {ok} OK · {problems} problems').format(
            checked=checked, ok=ok, problems=problems))

    def _on_done(self, summary: dict) -> None:
        self._running = False
        self._set_running(False)
        total = max(1, int(summary.get("total") or 0))
        checked = sum(self._counts.values())
        # Busy indicator while running (the sample size is the manager's to
        # know); the finished bar shows how much of the run was answered.
        self.progress.setRange(0, total)
        self.progress.setValue(min(checked, total))
        self._say_counts(checked)
        if summary.get("unchecked"):
            self.status_lbl.setText(self.status_lbl.text() + " — " + tr(
                '{n} not checked (cancelled)').format(n=summary["unchecked"]))
        if self._unlisted_ok:
            self.status_lbl.setText(self.status_lbl.text() + " — " + tr(
                '{n} OK not listed (only problems are listed)').format(n=self._unlisted_ok))
        self.health_changed.emit()

    def _forget(self) -> None:
        if self._manager is None:
            return
        self._manager.clear_stream_health(self._source_id())
        self.table.setRowCount(0)
        self._row_problem = []
        self._counts = {}
        self._list_problems_only = False
        self._unlisted_ok = 0
        self.progress.setValue(0)
        self.status_lbl.setText(tr('Results forgotten.'))
        self._touched = True
        self.health_changed.emit()

    def _test_server(self) -> None:
        if self._manager is None:
            return
        sid = self._source_id()
        if not self._manager.host_report_async(sid, on_done=lambda r: _emit(self._server, r)):
            self.status_lbl.setText(tr('This source has no server to test (a file or a folder).'))
            return
        self.server_btn.setEnabled(False)
        self.status_lbl.setText(tr('Testing server…'))

    def _on_server(self, report: dict) -> None:
        self.server_btn.setEnabled(True)
        if not report.get("attempts"):
            self.status_lbl.setText(tr('The server has no address to test.'))
        elif report.get("reachable"):
            self.status_lbl.setText(tr(
                'Server {host}: {avg} ms average ({min}–{max} ms, spread {jitter} ms), '
                '{ok} of {n} connects').format(
                host=report["host"], avg=report["avg_ms"], min=report["min_ms"],
                max=report["max_ms"], jitter=report["jitter_ms"] or 0,
                ok=report["attempts"] - report["failures"],
                n=report["attempts"]))
        else:
            self.status_lbl.setText(tr(
                'Server {host}: no answer ({n} of {n} connects failed)').format(
                host=report["host"], n=report["attempts"]))
        self._show_account()

    # -- results table ---------------------------------------------------------
    def _apply_filter(self, on: bool) -> None:
        """Problems only: every row that is not a problem goes — an OK row
        and a connection-limit row alike (the limit says nothing about the
        channel)."""
        for r in range(self.table.rowCount()):
            problem = r < len(self._row_problem) and self._row_problem[r]
            self.table.setRowHidden(r, bool(on) and not problem)

    def _copy_list(self) -> None:
        lines = []
        for r in range(self.table.rowCount()):
            if self.table.rowHidden(r) or self.table.item(r, 0) is None:
                continue
            name, status, detail = (self.table.item(r, c).text() for c in range(3))
            lines.append(f"{name[:200]} — {status}" + (f" — {detail}" if detail else ""))
        QApplication.clipboard().setText("\n".join(lines))

    def done(self, result: int) -> None:  # noqa: N802
        # Closing the page while a check runs stops it; whatever it found
        # already is on record and the view is told once, here.
        if self._running:
            self._cancel()
            self._running = False
        if self._touched:
            self.health_changed.emit()
        super().done(result)


def _guide_method_text(how: str) -> str:
    """The Guide Mapping page's “Found by” column: how a channel reached its
    guide channel ('' when it has none)."""
    return {
        iptv_epg_match.METHOD_MANUAL: tr('Chosen by you'),
        iptv_epg_match.METHOD_ID: tr('Channel number'),
        iptv_epg_match.METHOD_EXACT: tr('Name'),
        iptv_epg_match.METHOD_PREFIX: tr('Name (after a pack prefix)'),
        iptv_epg_match.METHOD_NAME: tr('Similar name'),
    }.get(how or "", "")


class GuidePicker(QWidget):
    """Search the guide's channel directory and pick a channel.

    Shared by the Guide Mapping page and the channel info view's “Fix guide…”.
    An empty search box lists the guide channels that look like the one
    being fixed; anything typed lists every guide channel whose name
    contains every word typed. The search runs on the in-memory index, so
    it answers as you type (debounced for the largest guides)."""

    picked = Signal(str)        # a guide channel id was chosen
    SEARCH_DEBOUNCE_MS = 200

    def __init__(self, manager, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._manager = manager
        self._channel_name = ""
        self._current_id = ""
        self._ids: list = []            # guide channel id per results row
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(4)
        self.query = QLineEdit()
        self.query.setPlaceholderText(tr('Search the guide… (part of a channel name)'))
        self.query.textChanged.connect(self._search_later)
        lay.addWidget(self.query)
        self.results = QListWidget()
        self.results.itemDoubleClicked.connect(lambda _item: self._pick_row())
        lay.addWidget(self.results, 1)
        self.use_btn = QPushButton(tr('Use this guide channel'))
        self.use_btn.clicked.connect(self._pick_row)
        lay.addWidget(self.use_btn)
        self.hint = _make_hint("")
        lay.addWidget(self.hint)
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(self.SEARCH_DEBOUNCE_MS)
        self._timer.timeout.connect(self._refresh)
        self._refresh()

    def set_channel(self, name: str, current_id: str = "") -> None:
        """Show the suggestions for the channel about to be fixed, with its
        current guide channel ticked."""
        self._channel_name = name or ""
        self._current_id = current_id or ""
        self._timer.stop()
        self.query.clear()
        self._refresh()

    def _search_later(self, _text: str) -> None:
        self._timer.start()

    def _refresh(self) -> None:
        from gui.iptv_tab import _paint_text
        self._ids = []
        self.results.clear()
        if self._manager is None:
            self.hint.setText("")
            return
        text = self.query.text().strip()
        try:
            if text:
                rows = self._manager.epg_guide_search(text, limit=60)
                self.hint.setText(tr('{n} guide channels found').format(n=len(rows)))
            elif self._channel_name:
                rows = self._manager.epg_candidates(self._channel_name, limit=12)
                self.hint.setText(tr('Suggestions for “{name}” — or type to search the whole guide.').format(
                    name=_paint_text(self._channel_name)))
            else:
                rows = []
                self.hint.setText(tr('Select a channel to see suggestions — or type to search the guide.'))
        except Exception:
            logger.debug("guide search failed", exc_info=True)
            rows = []
            self.hint.setText(tr('The guide could not be searched.'))
        for cid, name in rows:
            self._ids.append(cid)
            # The id tells apart same-named channels of different countries.
            label = _paint_text(name) if name else _paint_text(cid)
            if name and cid and name != cid:
                label = f"{label}  ·  {_paint_text(cid)}"
            if cid and cid == self._current_id:
                label = "✓  " + label
            self.results.addItem(QListWidgetItem(label))
        if self.results.count():
            self.results.setCurrentRow(0)

    def _pick_row(self) -> None:
        r = self.results.currentRow()
        if 0 <= r < len(self._ids) and self._ids[r]:
            self.picked.emit(self._ids[r])


class GuidePickerDialog(QDialog):
    """The channel info view's “Fix guide…”: pick the guide channel a
    playlist channel shows the schedule of, or go back to the automatic
    match. The caller applies ``channel_id`` / ``cleared``."""

    def __init__(self, manager, channel, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.channel_id = ""       # accepted: the guide channel id to map to
        self.cleared = False       # accepted: back to the automatic match
        self.setWindowTitle(tr('Fix guide'))
        self.setMinimumSize(560, 520)
        self.setStyleSheet(scale_qss(_SHARED_STYLE))
        from gui.iptv_tab import _paint_text
        name = getattr(channel, "display_name", "") or getattr(channel, "name", "") or ""
        current = ""
        if manager is not None:
            try:
                current = manager.epg_channel_id(
                    getattr(channel, "tvg_id", ""), getattr(channel, "name", ""), channel)
            except Exception:
                logger.debug("guide lookup failed", exc_info=True)
        lay = QVBoxLayout(self)
        lay.addWidget(_make_hint(tr('Pick the guide channel whose schedule “{name}” shows.').format(
            name=_paint_text(name))))
        self.picker = GuidePicker(manager, self)
        self.picker.set_channel(getattr(channel, "name", ""), str(current or ""))
        self.picker.picked.connect(self._use)
        lay.addWidget(self.picker, 1)
        row = QHBoxLayout()
        self.auto_btn = QPushButton(tr('Use the automatic match'))
        self.auto_btn.setToolTip(tr(
            'Forgets the guide channel chosen for this channel: the schedule is '
            'matched by channel number or name again.'))
        self.auto_btn.clicked.connect(self._clear)
        # Only meaningful while a choice is on record.
        self.auto_btn.setEnabled(manager is not None and bool(getattr(channel, "epg_channel", "")))
        row.addWidget(self.auto_btn)
        close_btn = QPushButton(tr('Close'))
        close_btn.clicked.connect(self.reject)
        row.addWidget(close_btn)
        row.addStretch()
        lay.addLayout(row)

    def _use(self, channel_id: str) -> None:
        self.channel_id = channel_id
        self.accept()

    def _clear(self) -> None:
        self.cleared = True
        self.accept()


class IPTVGuideMappingDialog(_SettingsPage):
    """How every channel of a source finds its guide — and where to fix the
    ones that find the wrong one or none at all.

    The report is built off the GUI thread (one guide lookup per channel)
    and arrives through a signal; the table fills in chunks, so a long
    channel list never freezes the page. A mapping made here is a user
    override: it survives refreshes and cache clears."""

    wants_manager = True
    guide_changed = Signal()       # a mapping changed — tiles repaint their Now line
    _report = Signal(object)       # worker -> GUI: (generation, [(channel, guide id, how)])

    ROW_CAP = 3000                 # rows the table fills with at most …
    ROWS_PER_TURN = 400            # … this many per timer turn

    def __init__(self, config: DeeptorrentConfig, parent: Optional[QWidget] = None,
                 manager=None, source_id: str = "") -> None:
        super().__init__(config, "IPTV — Guide Mapping", parent)
        self._manager = manager
        self._rows: list = []       # (channel, guide channel id, how) — the report
        self._queue: list = []      # the rows that pass the filter, up to ROW_CAP
        self._more = 0              # rows beyond the cap
        self._next = 0              # next _queue row to fill
        self._fill_gen = 0
        self._gen = 0               # which report request is current
        self._row_of: dict = {}     # channel id -> table row
        self._selected = None       # the channel being fixed
        self._touched = False

        box = QGroupBox(tr('Guide Mapping'))
        bl = QVBoxLayout(box)
        form = QFormLayout()
        self.source = QComboBox()
        for s in config.iptv.sources:
            self.source.addItem(s.name, s.id)
        self.source.currentIndexChanged.connect(self._reload)
        form.addRow(tr('Source:'), self.source)
        bl.addLayout(form)
        bl.addWidget(_make_hint(tr(
            'A channel finds its guide by its channel number, then by its name. '
            'A name is only used when exactly one guide channel fits. Pick a '
            'channel here to see how it was found — and choose another guide '
            'channel when the schedule is wrong or missing.')))
        flt = QHBoxLayout()
        self.filter = QComboBox()
        self.filter.addItem(tr('All channels'), "all")
        self.filter.addItem(tr('No guide'), "none")
        self.filter.addItem(tr('Chosen by you'), "manual")
        self.filter.addItem(tr('Found by name'), "name")
        self.filter.currentIndexChanged.connect(self._refill)
        flt.addWidget(self.filter)
        self.search = QLineEdit()
        self.search.setPlaceholderText(tr('Channel name contains…'))
        self.search.textChanged.connect(self._refill)
        flt.addWidget(self.search, 1)
        bl.addLayout(flt)
        self.table = QTableWidget(0, 3)
        self.table.setHorizontalHeaderLabels(
            [tr('Channel'), tr('Guide channel'), tr('Found by')])
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.verticalHeader().setDefaultSectionSize(20)
        self.table.itemSelectionChanged.connect(self._on_select)
        bl.addWidget(self.table)
        self.status_lbl = _make_hint("")
        bl.addWidget(self.status_lbl)
        self.body.addWidget(box)

        fix = QGroupBox(tr('Fix the selected channel'))
        fl = QVBoxLayout(fix)
        self.picker = GuidePicker(manager, self)
        self.picker.picked.connect(self._map)
        fl.addWidget(self.picker)
        frow = QHBoxLayout()
        self.clear_btn = QPushButton(tr('Use the automatic match'))
        self.clear_btn.setToolTip(tr(
            'Forgets the guide channel chosen for this channel: the schedule is '
            'matched by channel number or name again.'))
        self.clear_btn.clicked.connect(self._clear)
        self.clear_btn.setEnabled(False)
        frow.addWidget(self.clear_btn)
        frow.addStretch()
        fl.addLayout(frow)
        self.body.addWidget(fix)

        self._report.connect(self._on_report)
        if self._manager is None:
            self.picker.use_btn.setEnabled(False)
        idx = self.source.findData(source_id) if source_id else -1
        if idx >= 0:
            # Positioned silently: _reload below is the one report request.
            self.source.blockSignals(True)
            self.source.setCurrentIndex(idx)
            self.source.blockSignals(False)
        self._reload()
        roomy(self)

    # -- helpers -----------------------------------------------------------------
    def _source_id(self) -> str:
        return str(self.source.currentData() or "")

    def _channel_name(self, ch) -> str:
        return getattr(ch, "display_name", "") or getattr(ch, "name", "") or ""

    def _guide_name(self, cid: str) -> str:
        if not cid or self._manager is None:
            return cid
        try:
            return str(self._manager.epg_guide_name(cid) or cid)
        except Exception:
            return cid

    def _passes(self, how: str, ch) -> bool:
        f = self.filter.currentData()
        if f == "none" and how:
            return False
        if f == "manual" and how != iptv_epg_match.METHOD_MANUAL:
            return False
        if f == "name" and how not in (iptv_epg_match.METHOD_EXACT, iptv_epg_match.METHOD_PREFIX,
                                       iptv_epg_match.METHOD_NAME):
            return False
        q = self.search.text().strip().lower()
        return not q or q in self._channel_name(ch).lower()

    # -- the report --------------------------------------------------------------
    def _reload(self) -> None:
        self._gen += 1
        gen = self._gen
        self._rows = []
        self._selected = None
        self._refill()
        self.picker.set_channel("")
        self.clear_btn.setEnabled(False)
        if self._manager is None:
            self.status_lbl.setText(tr('Start the Play tab first — the mapping works on its loaded playlist.'))
            return
        started = self._manager.epg_channel_report_async(
            self._source_id(), on_done=lambda rows: _emit(self._report, (gen, rows)))
        if not started:
            self.status_lbl.setText(tr('This source has not loaded yet — wait for the Play tab to finish.'))

    def _on_report(self, pair) -> None:
        gen, rows = pair
        if gen != self._gen:
            return      # the user moved to another source meanwhile
        self._rows = rows
        self._refill()

    # -- the table ---------------------------------------------------------------
    def _refill(self) -> None:
        self._fill_gen += 1
        self.table.setUpdatesEnabled(False)
        self.table.clearContents()
        self.table.setRowCount(0)
        self._row_of = {}
        wanted = [r for r in self._rows if self._passes(r[2], r[0])]
        self._queue = wanted[:self.ROW_CAP]
        self._more = len(wanted) - len(self._queue)
        self._next = 0
        if self._queue:
            self.table.setRowCount(len(self._queue))
            gen = self._fill_gen
            QTimer.singleShot(0, lambda: self._fill_step(gen))
        else:
            self.table.setUpdatesEnabled(True)
        self._say_counts()

    def _fill_step(self, gen: int) -> None:
        # Only the newest fill runs: a newer filter or a closed page stops
        # this chain (the newer one owns the update switch from here on).
        if gen != self._fill_gen:
            return
        end = min(self._next + self.ROWS_PER_TURN, len(self._queue))
        for r in range(self._next, end):
            ch, cid, how = self._queue[r]
            self._write_row(r, ch, cid, how)
            self._row_of[getattr(ch, "id", "")] = r
        self._next = end
        if end < len(self._queue):
            QTimer.singleShot(0, lambda: self._fill_step(gen))
        else:
            self.table.setUpdatesEnabled(True)

    def _write_row(self, r: int, ch, cid: str, how: str) -> None:
        from gui.iptv_tab import _paint_text
        cells = (_paint_text(self._channel_name(ch)), _paint_text(self._guide_name(cid)),
                 _guide_method_text(how) or tr('No guide'))
        for c, text in enumerate(cells):
            cell = QTableWidgetItem(text)
            if not how and c >= 1:
                cell.setForeground(QColor(232, 112, 96))
            self.table.setItem(r, c, cell)

    def _say_counts(self) -> None:
        n = len(self._rows)
        if not n:
            return      # "not loaded yet" and the like stay on show
        by: dict = {}
        for _ch, _cid, how in self._rows:
            if how:
                by[how] = by.get(how, 0) + 1
        text = tr('{n} channels · {id} by channel number · {name} by name · {manual} chosen by you · {none} with no guide').format(
            n=n, id=by.get(iptv_epg_match.METHOD_ID, 0),
            name=sum(by.get(k, 0) for k in (iptv_epg_match.METHOD_EXACT, iptv_epg_match.METHOD_PREFIX,
                                            iptv_epg_match.METHOD_NAME)),
            manual=by.get(iptv_epg_match.METHOD_MANUAL, 0),
            none=n - sum(by.values()))
        if self._more > 0:
            text += " — " + tr('showing {shown}; type in the search box to narrow.').format(
                shown=len(self._queue))
        self.status_lbl.setText(text)

    def _on_select(self) -> None:
        rows = self.table.selectionModel().selectedRows() if self.table.selectionModel() else []
        self._selected = None
        self.clear_btn.setEnabled(False)
        if not rows:
            return
        r = rows[0].row()
        if r >= self._next:
            return      # not filled yet
        ch, cid, how = self._queue[r]
        self._selected = ch
        self.picker.set_channel(self._channel_name(ch), cid)
        self.clear_btn.setEnabled(how == iptv_epg_match.METHOD_MANUAL)

    # -- changing a mapping --------------------------------------------------------
    def _live(self, ch):
        """The current copy of a report row's channel: a playlist refreshed
        while the page is open replaces its entries, and the mapping must
        land on the copy the Play tab shows."""
        if self._manager is None:
            return ch
        pl = self._manager.playlist_for(self._source_id())
        cid = getattr(ch, "id", "")
        if pl is not None and cid:
            for c in pl.channels:
                if getattr(c, "id", "") == cid:
                    return c
        return ch

    def _map(self, guide_cid: str) -> None:
        if self._selected is None or self._manager is None or not guide_cid:
            return
        ch = self._live(self._selected)
        self._manager.set_epg_override(ch, guide_cid)
        self._after_change(ch, guide_cid, iptv_epg_match.METHOD_MANUAL)

    def _clear(self) -> None:
        if self._selected is None or self._manager is None:
            return
        ch = self._live(self._selected)
        if not getattr(ch, "epg_channel", ""):
            return
        self._manager.clear_epg_override(ch)
        how = self._manager.epg_match_method(ch)
        cid = (self._manager.epg_channel_id(getattr(ch, "tvg_id", ""),
                                            getattr(ch, "name", ""), ch)
               if how else "")
        self._after_change(ch, cid, how)

    def _after_change(self, ch, cid: str, how: str) -> None:
        # The report keeps its rows; this channel's row is replaced in place
        # (and hidden when it no longer passes the filter).
        key = getattr(ch, "id", "")
        for i, (c, _cid, _how) in enumerate(self._rows):
            if getattr(c, "id", "") == key:
                self._rows[i] = (c, cid, how)
                break
        self._selected = ch
        r = self._row_of.get(key)
        if r is not None and r < self.table.rowCount():
            self._queue[r] = (self._queue[r][0], cid, how)
            if self._passes(how, ch):
                self._write_row(r, self._queue[r][0], cid, how)
                self.table.setRowHidden(r, False)
            else:
                self.table.setRowHidden(r, True)
        self.picker.set_channel(self._channel_name(ch), cid)
        self.clear_btn.setEnabled(how == iptv_epg_match.METHOD_MANUAL)
        self._touched = True
        self._say_counts()
        self.guide_changed.emit()

    def done(self, result: int) -> None:  # noqa: N802
        # A table fill still in chunks stops here (its timer turns would
        # land on a closed page); the Play tab is told once about the maps.
        self._fill_gen += 1
        self.table.setUpdatesEnabled(True)
        if self._touched:
            self.guide_changed.emit()
        super().done(result)


class IPTVNetworkSharingDialog(_SettingsPage):
    """Let the players on the local network use the Play tab's lists — a TV,
    Kodi, Plex/Jellyfin/Emby, any Xtream Codes app (iptv/sharing.py).

    OFF by default. The page edits the switches; the server follows on OK
    (the Play tab's reload_config applies it). The status and the list of
    streams sent through this PC come from the RUNNING server, read here on
    a timer — never from a worker thread."""

    wants_manager = True

    def __init__(self, config: DeeptorrentConfig, parent: Optional[QWidget] = None,
                 manager=None, source_id: str = "") -> None:
        super().__init__(config, "IPTV — Network Sharing", parent)
        self._manager = manager
        cfg = config.iptv
        self._timer = QTimer(self)
        self._timer.setInterval(2000)
        self._timer.timeout.connect(self._refresh_status)

        box = QGroupBox(tr('Network Sharing'))
        bl = QVBoxLayout(box)
        self.enabled = QCheckBox(tr('Share the Play tab’s lists with players on this network'))
        self.enabled.setChecked(bool(getattr(cfg, "share_enabled", False)))
        bl.addWidget(self.enabled)
        bl.addWidget(_make_hint(tr(
            "Other devices on this network can then see the channel list and play it. "
            "It stays on wherever this PC goes — turn it off before joining a network "
            "you do not trust.")))
        form = QFormLayout()
        self.port = QSpinBox()
        self.port.setRange(1024, 65535)
        self.port.setValue(int(getattr(cfg, "share_port", 5005) or 5005))
        form.addRow(tr('Port:'), self.port)
        creds = QHBoxLayout()
        self.username = QLineEdit(str(getattr(cfg, "share_username", "") or ""))
        self.username.setMaximumWidth(140)
        self.password = QLineEdit(str(getattr(cfg, "share_password", "") or ""))
        self.password.setEchoMode(QLineEdit.Password)
        self.new_login = QPushButton(tr('New login'))
        self.new_login.setToolTip(tr('Makes a new login for players. Players set up with the old one must be set up again.'))
        self.new_login.clicked.connect(self._generate_login)
        creds.addWidget(self.username)
        creds.addWidget(self.password)
        creds.addWidget(self.new_login)
        form.addRow(tr('Login for players:'), creds)
        self.discovery = QCheckBox(tr('Answer discovery'))
        self.discovery.setToolTip(tr('Plex, Jellyfin, Emby and Kodi find this PC by themselves.'))
        self.discovery.setChecked(bool(getattr(cfg, "share_discovery", True)))
        form.addRow("", self.discovery)
        self.proxy_mode = QComboBox()
        self._modes = ["auto", "always", "never"]
        self.proxy_mode.addItems([
            tr('Send through this PC only what a TV cannot play by itself'),
            tr('Send everything through this PC'),
            tr('Only hand out addresses — nothing flows through this PC')])
        mode = str(getattr(cfg, "share_proxy_mode", "auto") or "auto")
        self.proxy_mode.setCurrentIndex(self._modes.index(mode) if mode in self._modes else 0)
        form.addRow(tr('Streams:'), self.proxy_mode)
        form.addRow("", _make_hint(tr(
            "An address handed to a player is the provider’s own — for a paid list it "
            "includes that login. A stream sent through this PC keeps it here; its "
            "video then flows through this PC.")))
        self.max_streams = QSpinBox()
        self.max_streams.setRange(1, 32)
        self.max_streams.setValue(int(getattr(cfg, "share_max_streams", 4) or 4))
        self.max_streams.setSuffix(" " + tr('streams'))
        form.addRow(tr('At most through this PC at once:'), self.max_streams)
        self.networks = QLineEdit(str(getattr(cfg, "share_allowed_networks", "") or ""))
        self.networks.setPlaceholderText(tr('private networks only'))
        form.addRow(tr('Accept players from:'), self.networks)
        form.addRow("", _make_hint(tr(
            "Leave empty for home and office networks only. Enter ranges such as "
            "192.168.1.0/24, separated by commas, or any.")))
        bl.addLayout(form)
        self.body.addWidget(box)

        status = QGroupBox(tr('Status'))
        sl = QVBoxLayout(status)
        self.state_lbl = _make_hint("")
        self.state_lbl.setWordWrap(True)
        sl.addWidget(self.state_lbl)
        self.iptv_lbl = _make_hint("")
        self.iptv_lbl.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.tuner_lbl = _make_hint("")
        self.tuner_lbl.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.copy_btn = QPushButton(tr('Copy'))
        self.copy_btn.setToolTip(tr('Copies the address and login for an IPTV app.'))
        self.copy_btn.clicked.connect(self._copy)
        sl.addWidget(self.iptv_lbl)
        sl.addWidget(self.tuner_lbl)
        sl.addWidget(self.copy_btn)
        sl.addWidget(_make_hint(tr(
            "Windows may ask the first time — allow DeepFlux on private networks.")))
        sl.addWidget(_make_hint(tr('Streams sent through this PC:')))
        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels([tr('Player'), tr('Channel'), tr('Since'), tr('Sent')])
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.verticalHeader().setDefaultSectionSize(20)
        self.table.setMinimumHeight(96)
        sl.addWidget(self.table)
        self.stop_btn = QPushButton(tr('Stop stream'))
        self.stop_btn.setToolTip(tr('Stops the selected stream. That player is refused for a minute.'))
        self.stop_btn.clicked.connect(self._stop_selected)
        sl.addWidget(self.stop_btn)
        self.counts_lbl = _make_hint("")
        sl.addWidget(self.counts_lbl)
        self.body.addWidget(status)
        self._last_copy = ("", "", "")
        if self._manager is None:
            self.state_lbl.setText(tr('Start the Play tab first — sharing runs on its playlist.'))
        self._refresh_status()
        roomy(self)

    # -- editing -----------------------------------------------------------------
    def _generate_login(self) -> None:
        from iptv import sharing as iptv_sharing
        username, password = iptv_sharing.generate_credentials()
        self.username.setText(username)
        self.password.setText(password)
        self.enabled.setChecked(True)

    def accept(self) -> None:
        from iptv import sharing as iptv_sharing
        cfg = self.config.iptv
        username = self.username.text().strip()
        password = self.password.text().strip()
        on = self.enabled.isChecked()
        if on and not (username and password):
            username, password = iptv_sharing.generate_credentials()
        if on and (iptv_sharing.credential_problem(username)
                   or iptv_sharing.credential_problem(password, iptv_sharing.PASSWORD_MIN)):
            QMessageBox.warning(self, tr('Network Sharing'), tr(
                'The login needs 3–64 characters and the password 8–64, using letters, '
                'digits and - . _ ~ only — or press “New login”.'))
            return
        networks = self.networks.text().strip()
        if on and networks:
            # No longer than the config keeps: a list cut on its way to the
            # file would not read back — and the server then takes every
            # private network, wider than what was meant.
            if len(networks) > iptv_sharing.NETWORKS_MAX:
                QMessageBox.warning(self, tr('Network Sharing'), tr(
                    'The list of networks is too long — use fewer or shorter ranges.'))
                self.networks.setFocus()
                return
            try:
                iptv_sharing.parse_networks(networks)
            except ValueError:
                QMessageBox.warning(self, tr('Network Sharing'), tr(
                    '“{text}” is not a network range. Use a form like 192.168.1.0/24, '
                    'separated by commas, or any.').format(text=networks[:60]))
                return
        cfg.share_enabled = on
        cfg.share_port = int(self.port.value())
        cfg.share_username = username
        cfg.share_password = password
        cfg.share_discovery = self.discovery.isChecked()
        cfg.share_proxy_mode = self._modes[max(0, self.proxy_mode.currentIndex())]
        cfg.share_max_streams = int(self.max_streams.value())
        cfg.share_allowed_networks = networks
        # The tuner's id on the network: made once, then kept (media servers
        # remember a tuner by it). Never made from the password.
        if not iptv_sharing.valid_device_id(cfg.share_device_id):
            cfg.share_device_id = iptv_sharing.make_device_id()
        self._timer.stop()
        super().accept()

    # -- the running server ------------------------------------------------------
    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        self._timer.start()
        self._refresh_status()

    def hideEvent(self, event) -> None:  # noqa: N802
        super().hideEvent(event)
        self._timer.stop()

    def _refresh_status(self) -> None:
        from iptv import sharing as iptv_sharing
        server = iptv_sharing.current()
        state = server.status() if server is not None else {}
        if not state.get("running"):
            error = str(state.get("error") or "")
            if error == "port":
                text = tr('The port {port} is in use by another program — pick another port.').format(
                    port=state.get("port", ""))
            elif error == "credentials":
                text = tr('Turned on, but the login is incomplete — press “New login”.')
            else:
                text = tr('Off.')
            self.state_lbl.setText(text)
            self.iptv_lbl.setText("")
            self.tuner_lbl.setText("")
            self.table.setRowCount(0)
            self.counts_lbl.setText("")
            return
        addresses = list(state.get("addresses") or []) or ["127.0.0.1"]
        port = state.get("port", 0)
        lines = [tr('On — players reach this PC at {address}.').format(address=addresses[0])]
        for extra in addresses[1:]:
            lines.append(tr('Also at {address}.').format(address=extra))
        if state.get("ssdp"):
            lines.append(tr('Discovery does not answer: port {port} is in use.').format(port=1900))
        if state.get("hdhr"):
            lines.append(tr('Discovery does not answer: port {port} is in use.').format(port=65001))
        self.state_lbl.setText(" ".join(lines))
        base = f"http://{addresses[0]}:{port}"
        # What the running server goes by is what was SAVED (it follows the
        # config) — never a half-edited field: the pair must work as shown.
        login = str(getattr(self.config.iptv, "share_username", "") or "")
        secret = str(getattr(self.config.iptv, "share_password", "") or "")
        self.iptv_lbl.setText(
            tr('On an IPTV app (Xtream Codes):') + "\n"
            + tr('Server: {url}').format(url=base) + "\n"
            + tr('Login: {text}').format(text=login) + "\n"
            + tr('Password: {text}').format(text=secret))
        self.tuner_lbl.setText(
            tr('On a media server (Plex, Jellyfin, Emby):') + "\n"
            + tr('Tuner: {url}').format(url=base) + "\n"
            + tr('Guide: {url}').format(url=base + "/epg.xml"))
        self._last_copy = (base, login, secret)
        rows = server.sessions()
        selected = self._selected_stream()
        self.table.setRowCount(len(rows))
        for row, stream in enumerate(rows):
            values = (stream["ip"], stream["name"],
                      time.strftime("%H:%M:%S", time.localtime(stream["started"])),
                      tr('{n} MB').format(n=f"{stream['bytes'] / 1048576:.1f}"))
            for col, value in enumerate(values):
                item = QTableWidgetItem(str(value))
                if col == 1:
                    item.setData(Qt.UserRole, (stream["ip"], stream["sid"]))
                self.table.setItem(row, col, item)
            if selected == (stream["ip"], stream["sid"]):
                self.table.selectRow(row)
        self.counts_lbl.setText(tr('Addresses handed out: {n} · Refused: {n2}').format(
            n=state.get("handouts", 0), n2=state.get("refused", 0)))

    def _selected_stream(self):
        row = self.table.currentRow()
        item = self.table.item(row, 1) if row >= 0 else None
        return item.data(Qt.UserRole) if item is not None else None

    def _stop_selected(self) -> None:
        from iptv import sharing as iptv_sharing
        chosen = self._selected_stream()
        server = iptv_sharing.current()
        if chosen and server is not None:
            server.kill(chosen[0], chosen[1])
        self._refresh_status()

    def _copy(self) -> None:
        base, username, password = self._last_copy
        if base:
            QApplication.clipboard().setText(
                f"{base}\n{username}\n{password}")


IPTV_SETTINGS_PAGES = [
    ("IPTV Playlist Sources…", IPTVSourcesDialog),
    ("Stream Check…", IPTVStreamCheckDialog),
    ("Guide Mapping…", IPTVGuideMappingDialog),
    ("Network Sharing…", IPTVNetworkSharingDialog),
    ("Artwork, Metadata && Cache…", IPTVMetadataDialog),
    ("Subtitles && Languages…", IPTVSubtitlesDialog),
    ("Playback && Video Settings…", IPTVPlaybackDialog),
]
