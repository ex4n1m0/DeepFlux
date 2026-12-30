"""IPTV tab widget for DeepFlux.

Layout:
    +----------------------------------------------------------+
    | toolbar: [source▾] [Refresh] [search.....] [grid|list] ⚙ |
    +----------+-----------------------------+-----------------+
    | sidebar  | content (grid/list)         | player pane     |
    | Live TV  |  artwork grid / list view   |  embedded video |
    |  > News  |                             |  controls       |
    | Movies   |                             |                 |
    | Series   |                             |                 |
    | Favorites|                             |                 |
    | Recent   |                             |                 |
    +----------+-----------------------------+-----------------+
    | status bar: progress / messages                           |
    +----------------------------------------------------------+

All network/parse work runs through :class:`iptv.manager.IPTVManager` on
background threads; results are marshalled back to the GUI thread via Qt
signals. Lists/grids are virtualized (QListWidget in icon mode / QTableWidget)
and artwork is lazy-loaded so 50k+ entries stay responsive.
"""
from __future__ import annotations

import html
import logging
import os
import re
import sys
import threading
import time
import zlib
from collections import OrderedDict, deque
from typing import Any, Callable, Dict, List, Optional, Tuple

from PySide6.QtCore import (Qt, QPoint, QTimer, QUrl, Signal, QObject, QSize,
                            QRect, QEvent)
from PySide6.QtGui import (QColor, QCursor, QDesktopServices, QFont, QFontMetrics,
                           QPainter, QPen, QPixmap, QIcon)
# mightBeRichText lives in QtGui's flavour of the Qt namespace (QtCore's,
# imported above, does not have it — measured 2026-12-13).
from PySide6.QtGui import Qt as _QtText
from PySide6.QtWidgets import (
    QAbstractButton,
    QAbstractItemView,
    QAbstractSlider,
    QApplication,
    QComboBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QDialog,
    QInputDialog,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSlider,
    QSplitter,
    QStackedWidget,
    QStyle,
    QStyledItemDelegate,
    QTableWidget,
    QTableWidgetItem,
    QTextEdit,
    QToolTip,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from config import APP_VERSION, DeeptorrentConfig, IPTVSourceConfig
from iptv.artwork import PRIORITY_PREFETCH, PRIORITY_VISIBLE
from iptv.manager import IPTVManager, entry_in
from iptv.metadata import (
    cjk_fraction,
    extract_year,
    metadata_key,
    split_actress_suffix,
)
from iptv.models import (
    SECTION_FAVORITES,
    SECTION_LIVE,
    SECTION_MOVIES,
    SECTION_RECENT,
    SECTION_SERIES,
    Channel,
    Series,
    item_address,
)
from iptv.player import PlayerBackend, create_backend
from gui.multiview import (
    DEFAULT_LAYOUT, MULTIVIEW_LAYOUTS, MultiViewGrid, build_playback_headers,
)
from dlmgr.ffmpeg import (
    StreamRecorder, find_ffmpeg, is_network_stream_url, redact_recording_error,
)
from iptv import health as iptv_health
from iptv import visibility as iptv_visibility
from gui.responsive import OverflowRow, ResponsiveRow, shrink_label
from gui.window_sizing import roomy
from gui.i18n import tr
from gui.fonts import scale_qss, text_color

logger = logging.getLogger(__name__)

# QWIDGETSIZE_MAX (0x00FFFFFF) is not exposed by PySide6.
_MAX_WIDGET_SIZE = 16777215

# Maximum items shown per sidebar leaf node. When a category or year bucket
# has more than this, the sidebar adds numbered bulk children (1–500, 501–1000,
# …) so the metadata scraper never processes tens of thousands of entries at
# once. Parent nodes with bulk children expand/collapse instead of showing all
# items directly.
BULK_SIZE = 500


def _safe_folder_name(name: str) -> str:
    """Folder-safe form of a title (series download subfolders)."""
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name or "").strip(" .")
    return (cleaned[:120] or "Series")


def _episode_filename(series_name: str, ep: Any) -> str:
    """'Show S01E05 — Episode Title' — series-prefixed so episodes sort and
    stay together in the download folder; the engine adds the extension (from
    the URL for direct files, .mp4 for HLS/DASH remuxes)."""
    tag = f"S{int(getattr(ep, 'season', 0) or 0):02d}E{int(getattr(ep, 'episode', 0) or 0):02d}"
    title = (getattr(ep, "title", "") or getattr(ep, "name", "") or "").strip()
    title = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", title)[:80].strip(" .")
    base = _safe_folder_name(series_name)
    return f"{base} {tag} — {title}" if title else f"{base} {tag}"


def _source_empty_message(source: Any, playlist: Any) -> str:
    """Describe an empty source without guessing for non-Xtream loaders."""
    name = getattr(source, "name", "") or getattr(playlist, "source_id", "source")
    failed = getattr(playlist, "load_error", "")
    if failed:
        # The load itself raised (IPTVManager.load_all_async): neither an
        # empty source nor a provider that answered.
        return f"{name}: could not be loaded ({_clip_text(failed, 60)}) — see the log."
    if getattr(source, "kind", "") != "xtream":
        return ("No entries loaded. Check the source URL/credentials in "
                "Settings → IPTV.")
    error = getattr(playlist, "error", None)
    kind = getattr(getattr(error, "kind", None), "value", "")
    if kind == "auth_rejected":
        return (f"{name}: Xtream authentication was rejected. Check the "
                "username, password, and subscription status.")
    if kind == "unreachable":
        return (f"{name}: Xtream provider is unreachable. Check the server "
                "URL, network connection, and provider status.")
    if kind == "invalid_response":
        return (f"{name}: Xtream provider returned an invalid response. "
                "Verify that the URL points to an Xtream Codes API server.")
    return (f"{name}: Xtream connection succeeded, but the source is "
            "genuinely empty (no channels, movies, or series were returned).")


# ---------------------------------------------------------------------------
# Qt signal bridge: worker threads -> GUI thread
# ---------------------------------------------------------------------------

def _toggle_accent(btn: QPushButton, on: bool) -> None:
    """Show a checkable button's state — global QSS has no :checked rule."""
    btn.setObjectName("btn_accent" if on else "")
    btn.style().polish(btn)


def player_keys_blocked_by_focus(widget) -> bool:
    """True when the focused widget legitimately owns its arrows/space.

    Player keys (←/→ seek, Space, F…) live in PlayerWidget.keyPressEvent and
    only fire when the PLAYER holds keyboard focus. In SVP out-of-process
    mode the video is a foreign child window that never takes Qt focus
    (WS_EX_NOACTIVATE — clicks on the video leave focus wherever it was), so
    the tab forwards unhandled keys to the player — except while the user is
    typing in an input or navigating a list/grid/button/slider, which keep
    their own key behavior."""
    if widget is None:
        return False
    return isinstance(widget, (
        QLineEdit, QTextEdit, QPlainTextEdit, QComboBox, QAbstractItemView,
        QAbstractButton, QAbstractSlider,
    ))


class _IPTVSignals(QObject):
    progress = Signal(int, object)        # (count, total_or_None)
    load_done = Signal(bool, object)      # (ok, Playlist)
    artwork_ready = Signal(str, str)      # (url, local_path)
    metadata_ready = Signal(str, dict)    # (key, metadata)
    search_done = Signal(object)          # (results dict) — search_async marshal
    status = Signal(str)
    player_state = Signal(str)
    player_position = Signal(float, float)
    player_error = Signal(str)
    auto_refresh_done = Signal(bool, object)   # (ok, Playlist) — per-source auto refresh
    source_refreshed = Signal(object)  # (ok, Playlist) — a session refusal refreshed the source


# ---------------------------------------------------------------------------
# Player widget — embeds a backend (mpv/vlc) and draws auto-hiding controls
# ---------------------------------------------------------------------------

class PlayerWidget(QWidget):
    """Embedded video area with a control bar that auto-hides in fullscreen.

    The embedded mpv/VLC native window covers the video surface and swallows
    mouse events, so hover-based auto-hide is unreliable — once hidden there
    is no hover event to bring the controls back. Instead, a timer polls the
    global cursor position (QCursor.pos() reads it at OS level, unaffected
    by the native window) and reveals the bar on any movement."""

    # Backend callbacks fire on libmpv/libVLC event threads — touching Qt
    # widgets from there is undefined behavior, so they only emit these
    # signals; Qt queues delivery to the GUI thread automatically.
    sig_state = Signal(str)
    sig_position = Signal(float, float)
    sig_tracks = Signal()
    sig_error = Signal(str)
    # Internal error delivery carries the playback generation/attempt active
    # when the backend reported it.  The public sig_error stays string-only for
    # existing IPTVTab/agent consumers.
    sig_attempt_error = Signal(str, int, int)
    sig_retry = Signal(int, int)  # (attempt, max_retries) — auto-retry fired
    sig_playback_started = Signal()  # real playback detected (not just loadfile)
    sig_recording_status = Signal(str, str)  # worker-safe recorder status
    sig_compact = Signal(bool)  # compact always-on-top host; never reparents surface
    sig_streams_closed = Signal()  # force-stop released every provider stream
    sig_feeds = Signal(object)  # (generation, alternates) — worker -> GUI (iptv.alternates)
    feed_switched = Signal(str, str)  # (source label, how it is the same channel)

    # Seconds the rewind/forward buttons (and ←/→ keys) jump.
    SKIP_SECONDS = 10
    # True on entering fullscreen — the host tab hides its chrome so only the
    # player is visible. (The video widget can't be reparented to its own
    # window: that would recreate the native winId mpv/VLC embeds into.)
    sig_fullscreen = Signal(bool)
    # True while the PURE fullscreen layer is on — the main window hides the
    # chrome regular fullscreen keeps (activity rail, agent panel) so pure is
    # video-ONLY. Emitted on every actual layer change.
    sig_pure = Signal(bool)

    def __init__(self, manager: IPTVManager, config: DeeptorrentConfig, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.sig_state.connect(self._on_state)
        self.sig_position.connect(self._on_position)
        self.sig_attempt_error.connect(self._on_error)
        self.sig_tracks.connect(self._apply_preferred_languages)
        self.sig_recording_status.connect(self._on_recording_status)
        self._langs_applied_url = ""
        self._manager = manager
        self._config = config
        self._engine: Any = None          # TorrentEngine, set via set_engine()
        self._throttled = False
        self._saved_limits = (0, 0)
        self._backend: Optional[PlayerBackend] = None   # currently active
        self._media_backend: Optional[PlayerBackend] = None  # mpv/VLC
        self._media_backend_svp = False   # SVP wanted for the item the backend was built for
        self._backend_recreate_on_play = False  # SVP toggle pending (see apply_config)
        self._milkdrop: Optional[Any] = None            # Butterchurn (audio)
        self._current_item: Any = None
        # Now-playing strip state (title + dim secondary segment + full-text
        # tooltip); empty title hides the row — see _set_now_playing.
        self._np_title = ""
        self._np_sub = ""
        # A generation identifies a user play/stop lifecycle; attempt_id
        # identifies each backend.play within it.  At most one retry may claim
        # an attempt, whether the claimant is the loading watchdog or the
        # backend error callback.
        self._playback_generation = 0
        self._attempt_id = 0
        self._retry_count = 0
        self._retry_scheduled_for: Optional[tuple[int, int]] = None
        self._error_retry_pending = False  # compatibility/readability mirror
        # Alternate addresses of the channel on show (iptv.alternates). The
        # lookup runs off the GUI thread; ``_feed`` is the address in use
        # (None = the item's own) — a per-playback override that is never
        # written into the item, so the playlist and its cache keep what
        # they hold. Only live channels have alternates.
        self._feed: Optional[Any] = None
        self._feeds: List[Any] = []            # alternates not tried yet, best first
        self._feeds_ready = False              # the lookup answered for this playback
        self._feeds_started = -1               # generation the lookup was started for
        self._feeds_tried: set = set()         # addresses opened in this playback
        self._feeds_wait: Optional[tuple] = None   # a failure waiting for the answer
        self._final_error = ""                 # what to show when no address is left
        # A session refusal (HTTP 401/403/407/458): the tab may refresh the
        # source's playlist once per playback and replay the channel.
        self._session_refreshed = False
        self._session_refresh_fn: Optional[Callable[[Any], bool]] = None
        self._session_refresh_last: Dict[str, float] = {}   # source id -> when it was last reloaded this way
        self._session_refresh_feed: Any = None              # the address in use when that was asked for
        self.sig_feeds.connect(self._on_feeds)
        self._last_position = 0.0
        self._last_duration = 0.0
        self._pending_resume = 0.0
        self._resume_applied = False
        self._watched_marked = False
        self._playback_active = False
        self._recorder: Optional[StreamRecorder] = None
        self._sleep_deadline = 0.0
        self._compact = False
        self._compact_geometry = None
        self._compact_minimum_size: Optional[QSize] = None
        self._compact_control_visibility: Dict[QWidget, bool] = {}
        self._multiview_grid: Optional[MultiViewGrid] = None
        # Active multiview layout ("4x4"/"2x2"/"1x2"/"2x1"); a stale config
        # value falls back to the default here, never at grid-build time.
        self._multiview_layout: str = (
            config.iptv.multiview_layout
            if config.iptv.multiview_layout in MULTIVIEW_LAYOUTS
            else DEFAULT_LAYOUT)
        self._build_ui()
        # Fullscreen key handling (Esc/F/Space/…) lives in keyPressEvent, and
        # in pure fullscreen every other focusable widget is hidden — without
        # an explicit policy the window keeps focus and every key press dies
        # before it reaches the player.
        self.setFocusPolicy(Qt.StrongFocus)
        self._checkpoint_timer = QTimer(self)
        self._checkpoint_timer.setInterval(15_000)
        self._checkpoint_timer.timeout.connect(self._checkpoint_current)
        self._checkpoint_timer.start()
        self._sleep_timer = QTimer(self)
        self._sleep_timer.setSingleShot(True)
        self._sleep_timer.timeout.connect(self._on_sleep_timeout)
        self._sleep_tick = QTimer(self)
        self._sleep_tick.setInterval(1_000)
        self._sleep_tick.timeout.connect(self._update_sleep_label)
        self._aspect_modes = ["auto", "16:9", "4:3", "2.35:1"]
        self._aspect_idx = 0
        # Fullscreen auto-hide state (see class docstring for why polling).
        self._cursor_poll = QTimer(self)
        self._cursor_poll.setInterval(150)
        self._cursor_poll.timeout.connect(self._poll_cursor)
        self._hide_timer = QTimer(self)
        self._hide_timer.setSingleShot(True)
        self._hide_timer.setInterval(2500)
        self._hide_timer.timeout.connect(self._hide_controls)
        self._last_cursor = None
        self._controls_hidden = False
        # Pure fullscreen layer (Shift+F): window fullscreen with the control
        # bar gone for good — no cursor polling, no reveal on key press.
        self._pure_fullscreen = False

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        # Video surface (the backend embeds into this widget via winId()).
        self.surface = QFrame()
        self.surface.setStyleSheet("background-color: #000000;")
        self.surface.setMinimumHeight(220)
        self.surface.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        # The MilkDrop web view becomes a second page here rather than a child
        # of the surface: a native child would make Qt re-create the surface's
        # window handle and kill the embedded mpv instance.
        self.video_stack = QStackedWidget()
        self.video_stack.addWidget(self.surface)
        layout.addWidget(self.video_stack, 1)

        # Control bar (auto-hiding). ResponsiveRow + a floor at the compact
        # width: the full-fat button row demands ~950px and must not lock
        # the window wide — below it the buttons compact (see _refit_controls).
        self.controls = ResponsiveRow(min_width=580)
        self.controls.setStyleSheet("background-color: rgba(5,7,12,0.85);")
        controls_layout = QVBoxLayout(self.controls)
        controls_layout.setContentsMargins(8, 4, 8, 4)
        controls_layout.setSpacing(3)
        # Now-playing strip — FIRST row of the control panel, directly under
        # the video: title (white, semibold) + a dim secondary segment (file
        # name / EPG now-line / year). Riding the existing panel buys the
        # styling, the fullscreen auto-hide reveal and the pure-mode collapse
        # for free; compact PiP hides it via _set_compact_controls. Hidden
        # while idle so the panel carries no empty strip. QLabel does not
        # elide — _elide_now_playing re-fits the text on every resize.
        np_row = QHBoxLayout()
        np_row.setSpacing(10)
        self.np_title_lbl = _PlainLabel("")
        self.np_title_lbl.setStyleSheet(scale_qss(
            "color: #ffffff; font-size: 19px; font-weight: 600;"))
        np_row.addWidget(self.np_title_lbl)
        self.np_sub_lbl = _PlainLabel("")
        self.np_sub_lbl.setStyleSheet(scale_qss("color: #ffffff; font-size: 17px;"))
        np_row.addWidget(self.np_sub_lbl)
        np_row.addStretch(1)
        self.np_title_lbl.hide()
        self.np_sub_lbl.hide()
        controls_layout.addLayout(np_row)
        ctrl = QHBoxLayout()
        tools = QHBoxLayout()
        controls_layout.addLayout(ctrl)

        # Rewind/forward start disabled: meaningless for live streams and
        # before anything is loaded — _on_position enables them for VOD.
        self.rw_btn = QPushButton(tr('⏪'))
        self.rw_btn.setToolTip(f"Back {self.SKIP_SECONDS}s (←)")
        self.rw_btn.setEnabled(False)
        self.rw_btn.clicked.connect(lambda: self._skip(-self.SKIP_SECONDS))
        ctrl.addWidget(self.rw_btn)

        self.play_btn = QPushButton(tr('⏸'))
        self.play_btn.setToolTip(tr('Play/Pause (Space)'))
        self.play_btn.clicked.connect(self._toggle_pause)
        ctrl.addWidget(self.play_btn)

        self.stop_btn = QPushButton(tr('⏹'))
        self.stop_btn.setToolTip(f"{tr('Stop')} (S)")
        self.stop_btn.clicked.connect(self.stop)
        ctrl.addWidget(self.stop_btn)

        self.ff_btn = QPushButton(tr('⏩'))
        self.ff_btn.setToolTip(f"Forward {self.SKIP_SECONDS}s (→)")
        self.ff_btn.setEnabled(False)
        self.ff_btn.clicked.connect(lambda: self._skip(self.SKIP_SECONDS))
        ctrl.addWidget(self.ff_btn)

        self.seek = QSlider(Qt.Horizontal)
        self.seek.setToolTip(tr('Seek'))
        self.seek.sliderReleased.connect(self._on_seek)
        ctrl.addWidget(self.seek, 1)

        self.time_lbl = _PlainLabel(tr('00:00 / 00:00'))
        self.time_lbl.setStyleSheet(scale_qss("color: #ffffff;"))
        ctrl.addWidget(self.time_lbl)

        self.mute_btn = QPushButton("🔇" if self._config.iptv.muted else "🔊")
        self.mute_btn.setToolTip(tr('Mute (M)'))
        self.mute_btn.clicked.connect(self._toggle_mute)
        ctrl.addWidget(self.mute_btn)

        self.vol = QSlider(Qt.Horizontal)
        self.vol.setMaximumWidth(90)
        self.vol.setMaximum(100)
        self.vol.setValue(max(0, min(100, self._config.iptv.volume)))
        self.vol.valueChanged.connect(self._on_volume)
        ctrl.addWidget(self.vol)

        # Label shows the CURRENT aspect mode — an icon-only "⛶" here was
        # indistinguishable from the "⛶ Full" fullscreen button next row.
        self.aspect_btn = QPushButton(tr('Auto'))
        self.aspect_btn.setToolTip(tr('Aspect ratio — click to cycle (A)'))
        self.aspect_btn.clicked.connect(self._cycle_aspect)
        ctrl.addWidget(self.aspect_btn)

        self.audio_btn = QPushButton(tr('🎧'))
        self.audio_btn.setToolTip(tr('Audio track (# cycles)'))
        self.audio_btn.clicked.connect(lambda: self._show_track_menu("audio"))
        ctrl.addWidget(self.audio_btn)

        self.subs_btn = QPushButton(tr('CC'))
        self.subs_btn.setToolTip(tr('Subtitles (J cycles)'))
        self.subs_btn.clicked.connect(lambda: self._show_track_menu("sub"))
        ctrl.addWidget(self.subs_btn)

        # Only meaningful while the MilkDrop visualizer is on screen.
        self.preset_btn = QPushButton(tr('✨ Visual'))
        self.preset_btn.setToolTip(tr('MilkDrop visualizer preset (music playback)'))
        self.preset_btn.clicked.connect(self._show_preset_menu)
        self.preset_btn.hide()
        ctrl.addWidget(self.preset_btn)

        self.record_btn = QPushButton(tr('Start Recording'))
        self.record_btn.setToolTip(
            tr('Record the currently playing network stream with FFmpeg'))
        self.record_btn.clicked.connect(self._toggle_recording)
        tools.addWidget(self.record_btn)

        self.record_status_lbl = _PlainLabel("")
        self.record_status_lbl.setStyleSheet(scale_qss("color: #e67e22; font-size: 17px;"))
        self.record_status_lbl.setMaximumWidth(180)
        shrink_label(self.record_status_lbl)  # live text must not grow the window min
        self.record_status_lbl.hide()
        tools.addWidget(self.record_status_lbl, 1)

        self.sleep_btn = QPushButton(tr('Sleep: Off'))
        self.sleep_btn.setToolTip(tr('Stop playback after a chosen time'))
        self.sleep_btn.clicked.connect(self._show_sleep_menu)
        tools.addWidget(self.sleep_btn)

        # Emergency control for provider connection caps: stop() idles the
        # backend but a stale socket can still be counted against the limit
        # — this closes every playback connection at once (see the method).
        self.force_stop_btn = QPushButton(tr('⛔ Stop All'))
        self.force_stop_btn.setToolTip(tr(
            'Close every stream connection to your IPTV providers at once '
            '(player, grid tile, recording). Use this when the provider '
            'says you have reached the maximum number of streams.'))
        self.force_stop_btn.clicked.connect(self.force_stop_all_streams)
        tools.addWidget(self.force_stop_btn)

        self.compact_btn = QPushButton(tr('Compact'))
        self.compact_btn.setToolTip(
            tr('Compact always-on-top host mode (keeps the native player surface in place)'))
        self.compact_btn.clicked.connect(self._toggle_compact)
        tools.addWidget(self.compact_btn)

        # 7.8: switch the whole visible surface to the lightweight mini
        # player (playback stops; engines/downloads keep running hidden).
        self.mini_btn = QPushButton(tr('◱ Mini'))
        self.mini_btn.setToolTip(tr(
            'Switch to the mini player — playback stops, downloads keep '
            'running; the ⤢ button in the mini player brings the full app back'))
        self.mini_btn.clicked.connect(self._on_mini_requested)
        tools.addWidget(self.mini_btn)

        self.mv_btn = QPushButton()
        self.mv_btn.setCheckable(True)
        self.mv_btn.toggled.connect(self._on_multiview_toggled)
        self._refresh_multiview_btn()  # label/tooltip for the active layout
        tools.addWidget(self.mv_btn)

        self.pure_btn = QPushButton(tr('🖥 Pure'))
        self.pure_btn.setToolTip(
            tr('Pure fullscreen — hide all controls, video only (Shift+F)'))
        self.pure_btn.clicked.connect(self._toggle_pure)
        tools.addWidget(self.pure_btn)

        self.fs_btn = QPushButton(tr('⛶ Full'))
        self.fs_btn.setToolTip(tr('Fullscreen (F or double-click)'))
        self.fs_btn.clicked.connect(self._toggle_fullscreen)
        ctrl.addWidget(self.fs_btn)
        controls_layout.addLayout(tools)

        # Narrow-window compaction (see _refit_controls): the transport row
        # otherwise demands ~950px of button minimums and locks the whole
        # window wide. These are the emoji-only buttons — a capped width plus
        # tighter padding still leaves the glyph visible. Aspect/Visual carry
        # short text labels instead, so they get their own (wider) caps.
        self._ctrl_layout = ctrl
        self._tools_row = tools
        self._narrow_emoji_btns = (
            self.rw_btn, self.play_btn, self.stop_btn, self.ff_btn,
            self.mute_btn, self.audio_btn, self.subs_btn,
        )
        self._narrow_controls = False
        self._ctrl_wide_min = 0
        # Secondary tools overflow into a "⋯" menu when the pane is narrow.
        # (record/sleep AND pure are excluded: compact PiP mode hides them
        # itself, and OverflowRow must be the only thing managing its
        # candidates' visibility — pure in the list re-showed a dead Pure
        # button inside compact's mini chrome; 2026-11-09 review. mini_btn
        # hides FIRST — compact/full-app both stay reachable longest.)
        self._tools_overflow = OverflowRow(
            self.controls, (self.mini_btn, self.mv_btn, self.compact_btn),
            self, layout=tools)

        layout.addWidget(self.controls)

        # Error overlay (hidden by default).
        self.error_overlay = QWidget(self.surface)
        self.error_overlay.setStyleSheet("background-color: rgba(5,7,12,0.95);")
        el = QVBoxLayout(self.error_overlay)
        el.setSpacing(12)
        self.error_icon = _PlainLabel(tr('⚠'))
        self.error_icon.setStyleSheet(scale_qss("color: #e67e22; font-size: 72px; font-weight: bold;"))
        self.error_icon.setAlignment(Qt.AlignCenter)
        el.addWidget(self.error_icon)
        self.error_title = _PlainLabel(tr('Stream Unavailable'))
        self.error_title.setStyleSheet(scale_qss("color: #ff6b6b; font-size: 27px; font-weight: bold;"))
        self.error_title.setAlignment(Qt.AlignCenter)
        el.addWidget(self.error_title)
        self.error_lbl = _PlainLabel("")
        self.error_lbl.setStyleSheet(scale_qss("color: #ffffff; font-size: 20px;"))
        self.error_lbl.setAlignment(Qt.AlignCenter)
        self.error_lbl.setWordWrap(True)
        el.addWidget(self.error_lbl)
        self.error_hint = _PlainLabel("")
        self.error_hint.setStyleSheet(scale_qss("color: #ffffff; font-size: 18px;"))
        self.error_hint.setAlignment(Qt.AlignCenter)
        self.error_hint.setWordWrap(True)
        el.addWidget(self.error_hint)
        self.retry_btn = QPushButton(tr('↻ Retry'))
        self.retry_btn.setToolTip(tr('Try opening this stream again'))
        self.retry_btn.setStyleSheet(scale_qss(
            "QPushButton { background-color: #2a7abf; color: white; "
            "border: none; border-radius: 6px; padding: 8px 24px; "
            "font-size: 21px; font-weight: bold; }\n"
            "QPushButton:hover { background-color: #e67e22; }")
        )
        self.retry_btn.clicked.connect(self._retry)
        # Shown only for stream-LIMIT errors (_show_error classifies) — the
        # fix for a "maximum streams" rejection is closing stale connections,
        # and the button that does it belongs right next to Retry.
        self.err_stop_all_btn = QPushButton(tr('⛔ Close All Streams'))
        self.err_stop_all_btn.setToolTip(tr(
            'Close every stream connection to your IPTV providers, then '
            'pick the channel again'))
        self.err_stop_all_btn.setStyleSheet(scale_qss(
            "QPushButton { background-color: #8a3e3e; color: white; "
            "border: none; border-radius: 6px; padding: 8px 24px; "
            "font-size: 21px; font-weight: bold; }\n"
            "QPushButton:hover { background-color: #e67e22; }")
        )
        self.err_stop_all_btn.clicked.connect(self.force_stop_all_streams)
        self.err_stop_all_btn.hide()
        # Shown when the channel has another address to try (iptv.alternates):
        # the same channel from another loaded source, or a second listing.
        self.err_next_feed_btn = QPushButton(tr('⇄ Try another feed'))
        self.err_next_feed_btn.setToolTip(tr(
            'Open the same channel from another of your sources (or another '
            'listing of it). Shown when one is available.'))
        self.err_next_feed_btn.setStyleSheet(scale_qss(
            "QPushButton { background-color: #2a7abf; color: white; "
            "border: none; border-radius: 6px; padding: 8px 24px; "
            "font-size: 21px; font-weight: bold; }\n"
            "QPushButton:hover { background-color: #e67e22; }")
        )
        self.err_next_feed_btn.clicked.connect(self._try_next_feed)
        self.err_next_feed_btn.hide()
        err_buttons = QHBoxLayout()
        err_buttons.addStretch(1)
        err_buttons.addWidget(self.retry_btn)
        err_buttons.addWidget(self.err_next_feed_btn)
        err_buttons.addWidget(self.err_stop_all_btn)
        err_buttons.addStretch(1)
        el.addLayout(err_buttons)
        self.error_overlay.hide()

        # Loading / buffering overlay (shown until the first frame is ready).
        # raise_() is called on show so it sits above the native mpv/VLC HWND.
        self.loading_overlay = QWidget(self.surface)
        self.loading_overlay.setStyleSheet("background-color: rgba(5,7,12,0.94);")
        ll = QVBoxLayout(self.loading_overlay)
        self.loading_lbl = _PlainLabel(tr('Opening stream…'))
        self.loading_lbl.setStyleSheet(scale_qss(
            "color: #ffffff; font-size: 30px; font-weight: bold;"))
        self.loading_lbl.setAlignment(Qt.AlignCenter)
        ll.addWidget(self.loading_lbl)
        self.loading_progress = QProgressBar()
        self.loading_progress.setMaximumWidth(320)
        self.loading_progress.setMinimumHeight(22)
        self.loading_progress.setTextVisible(True)
        self.loading_progress.setAlignment(Qt.AlignCenter)
        self.loading_progress.setStyleSheet(scale_qss(
            "QProgressBar { color: #ffffff; background-color: #1a2a4a; "
            "border: 1px solid #2a7abf; border-radius: 6px; text-align: center; "
            "font-size: 18px; }\n"
            "QProgressBar::chunk { background-color: #2a7abf; border-radius: 5px; }")
        )
        ll.addWidget(self.loading_progress, 0, Qt.AlignCenter)
        self.loading_detail = _PlainLabel("")
        self.loading_detail.setStyleSheet(scale_qss("color: #ffffff; font-size: 20px;"))
        self.loading_detail.setAlignment(Qt.AlignCenter)
        ll.addWidget(self.loading_detail)
        self.loading_overlay.hide()

        self._loading_timer = QTimer(self)
        self._loading_timer.setInterval(250)
        self._loading_timer.timeout.connect(self._update_loading)
        self._loading_started = 0.0

        # Mid-playback stall badge: once the startup overlay is gone, a
        # cache starvation pause still needs a visible cue (and feeds the
        # adaptive cache ramp below).
        self.buffer_badge = _PlainLabel(tr('⏳ Buffering…'), self.surface)
        self.buffer_badge.setAlignment(Qt.AlignCenter)
        self.buffer_badge.setStyleSheet(scale_qss(
            "background-color: rgba(5,7,12,0.82); color: #e67e22; "
            "border-radius: 12px; padding: 6px 18px; font-size: 20px; "
            "font-weight: bold;"))
        self.buffer_badge.hide()
        self._stall_count = 0
        self._adaptive_cache_secs = 0
        # Startup-buffer hold: while set, playback stays paused until the
        # backend reports this many seconds buffered (see _update_loading).
        self._buffer_wait_target: Optional[float] = None

        # Pure-fullscreen entry cue: with the control bar gone for good, a
        # brief overlay is the only thing telling the user how to get back.
        self.pure_hint = _PlainLabel("", self.surface)
        self.pure_hint.setAlignment(Qt.AlignCenter)
        self.pure_hint.setStyleSheet(scale_qss(
            "background-color: rgba(5,7,12,0.82); color: #ffffff; "
            "border-radius: 12px; padding: 6px 18px; font-size: 20px;"))
        self.pure_hint.hide()

    # -- backend lifecycle ---------------------------------------------------
    def _svp_wanted_for(self, item: Any) -> bool:
        """Whether the backend for ``item`` should be the SVP one.

        True only when the setting is on AND the item is not a live
        channel — live TV always plays on the plain backend (decision
        2026-09-13): SVP's frame synthesis is for film-cadence files, and
        live needs the leanest decode path providers allow.
        """
        return bool(self._config.iptv.svp_enabled) and not self._manager.is_live_item(item)

    def _ensure_backend(self, want_svp: Optional[bool] = None) -> bool:
        """Create the media backend (mpv/VLC). MilkDrop is a second, lazily
        created backend that takes over for audio files — see
        :meth:`_play_with_milkdrop`."""
        if self._media_backend is None:
            if want_svp is None:
                want_svp = self._svp_wanted_for(self._current_item)
            svp_on = bool(want_svp) and self._prepare_svp()
            mb = create_backend(self.surface, preferred=self._config.iptv.preferred_player,
                                svp=svp_on)
            if mb is None:
                hint = ""
                if sys.platform == "linux":
                    try:
                        from PySide6.QtGui import QGuiApplication
                        if QGuiApplication.platformName() not in ("xcb", "offscreen", "minimal"):
                            hint = (" Video embedding needs X11/XWayland — launch with"
                                    " QT_QPA_PLATFORM=xcb.")
                    except Exception:
                        pass
                self._show_error("No playback backend available. See Settings → IPTV." + hint)
                return False
            # Snapshot the WANTED state (setting on + this item class), not
            # whether the backend honors it, so a VLC backend or a missing
            # SVP doesn't retrigger the recreate flag every time apply_config
            # runs while SVP is enabled.
            self._media_backend_svp = bool(want_svp)
            self._wire_backend(mb)
            mb.set_hwdec(self._config.iptv.hwdec)
            mb.set_cache(self._config.iptv.cache_seconds)
            mb.set_overscan(self._config.iptv.overscan_pct)
            mb.set_interpolation(self._config.iptv.interpolation)
            mb.set_audio_delay(self._config.iptv.audio_delay)
            self._media_backend = mb
        if self._backend is None:
            self._backend = self._media_backend
        return True

    def _prepare_svp(self) -> bool:
        """Arm SVP 4 motion interpolation for the next mpv backend creation.

        Returns False (playback simply goes on without SVP) when the setting
        is off, no SVP 4 install is found, or the Manager won't start. SVP's
        mpv options are baked in at creation, so this only runs from
        :meth:`_ensure_backend`."""
        if not self._config.iptv.svp_enabled:
            return False
        from iptv import svp
        inst = svp.find_install()
        if inst is None:
            logger.warning("SVP enabled in settings but no SVP 4 install found")
            return False
        svp.prepare_environment(inst)
        # The manager (re)start polls (kill wait + boot wait) — run it off
        # the GUI thread; SVP attaches mid-playback once it's up, which is
        # its normal late-discovery behavior.
        threading.Thread(target=svp.ensure_manager, args=(inst,), daemon=True).start()
        return True

    def _teardown_media_backend(self) -> None:
        """Destroy the mpv/VLC backend so the next play() re-creates it.

        Needed for settings that are baked into mpv at creation (SVP mode);
        deferred to the next play() so a toggle never kills active playback."""
        mb, self._media_backend = self._media_backend, None
        if self._backend is mb:
            self._backend = None
        if mb is not None:
            try:
                mb.stop()
                mb.destroy()
            except Exception:
                logger.debug("media backend teardown failed", exc_info=True)

    def _wire_backend(self, backend: PlayerBackend) -> None:
        backend.on_state = self.sig_state.emit
        backend.on_position = self.sig_position.emit
        backend.on_error = self._emit_backend_error
        backend.on_tracks = lambda _t: self.sig_tracks.emit()
        # Apply the persisted audio state to the fresh backend.
        backend.set_volume(self.vol.value())
        if self._config.iptv.muted:
            backend.set_mute(True)

    def _ensure_milkdrop(self) -> Optional[Any]:
        """The Butterchurn backend, created on first use (it costs a
        QWebEngineView, so audio-less sessions never pay for it)."""
        if self._milkdrop is None:
            from gui.milkdrop import MilkdropBackend
            md = MilkdropBackend(self)
            if not md.create():
                return None
            self._wire_backend(md)
            self.video_stack.addWidget(md.view)  # sibling, never a child
            self._milkdrop = md
        return self._milkdrop

    def _use_backend(self, backend: Any) -> None:
        """Switch the active backend, showing its page and stopping the other."""
        if backend is None:
            # Nothing to switch to — still leave the video surface up rather
            # than a stale visualizer.
            self.video_stack.setCurrentWidget(self.surface)
            self.preset_btn.setVisible(False)
            return
        if self._backend is backend:
            return
        other = self._backend
        if other is not None:
            try:
                other.stop()
            except Exception:
                logger.debug("stopping previous backend failed", exc_info=True)
        on_milkdrop = self._milkdrop is not None and backend is self._milkdrop
        if on_milkdrop and self._milkdrop.view is not None:
            self.video_stack.setCurrentWidget(self._milkdrop.view)
        else:
            self.video_stack.setCurrentWidget(self.surface)
        self.preset_btn.setVisible(on_milkdrop)
        self._backend = backend

    # -- multiview grid --------------------------------------------------------
    def _refresh_multiview_btn(self) -> None:
        """Point the ▦ button's label/tooltip at the active layout."""
        rows, cols, label = MULTIVIEW_LAYOUTS[self._multiview_layout]
        self.mv_btn.setText(tr(label))
        self.mv_btn.setToolTip(
            f"Multiview grid: up to {rows * cols} tiles "
            f"(local files + one IPTV stream), each with its own audio — "
            f"switch layout (4×4 / 2×2 / dual split) from the bar under "
            f"the grid")

    def _ensure_multiview(self) -> MultiViewGrid:
        """The tile grid in the ACTIVE layout (4×4 / 2×2 / dual split),
        created on first use as another video_stack page (sibling of the
        surface — never a child of it, see _build_ui)."""
        if self._multiview_grid is None:
            grid = MultiViewGrid(self._manager, self._config,
                                 layout=self._multiview_layout)
            grid.sig_promote_requested.connect(self._promote_from_grid)
            grid.sig_layout_requested.connect(self._set_multiview_layout)
            self.video_stack.addWidget(grid)
            self._multiview_grid = grid
        return self._multiview_grid

    def _matrix_grid_showing(self) -> Optional[MultiViewGrid]:
        """The multiview grid while it is the video stack's current page —
        None otherwise. A hidden leftover grid must not take assignments
        (they would land where nobody sees them)."""
        grid = self._multiview_grid
        if grid is not None and self.video_stack.currentWidget() is grid:
            return grid
        return None

    def _on_multiview_toggled(self, on: bool) -> None:
        _toggle_accent(self.mv_btn, on)
        if on:
            self.video_stack.setCurrentWidget(self._ensure_multiview())
        else:
            self._set_multiview(False, force=True)

    def _set_multiview(self, on: bool, force: bool = False) -> None:
        if on:
            self.video_stack.setCurrentWidget(self._ensure_multiview())
            self.mv_btn.blockSignals(True)
            self.mv_btn.setChecked(True)
            self.mv_btn.blockSignals(False)
            _toggle_accent(self.mv_btn, True)
            return
        grid = self._multiview_grid
        if grid is None:
            return
        showing = self.video_stack.currentWidget() is grid
        if force or showing:
            grid.shutdown()
        if showing:
            self.video_stack.setCurrentWidget(self.surface)
        self.mv_btn.blockSignals(True)
        self.mv_btn.setChecked(False)
        self.mv_btn.blockSignals(False)
        _toggle_accent(self.mv_btn, False)

    def _set_multiview_layout(self, name: str) -> None:
        """Switch the multiview layout live (the combo in the bar under the
        grid).

        With a grid showing, this tears it down and rebuilds a fresh one in
        the new shape — every tile stops (same semantics as every other
        multiview exit path) and the old page leaves the video stack, since
        tile surfaces must never be reparented. With no grid up (or only a
        hidden leftover page), the old widget is dropped and the choice is
        remembered for the next toggle. The layout persists in
        ``iptv.multiview_layout``; the ▦ button keeps its checked state —
        the user is still in multiview, just in a different shape."""
        if name not in MULTIVIEW_LAYOUTS or name == self._multiview_layout:
            return
        self._multiview_layout = name
        self._config.iptv.multiview_layout = name
        self._refresh_multiview_btn()
        old = self._multiview_grid
        if old is None:
            return
        showing = self.video_stack.currentWidget() is old
        # dispose (not shutdown+deleteLater): the widget — and with it the
        # tile surfaces' native HWNDs — must not die while a slow mpv
        # terminate() is still running on a destroy thread.
        old.dispose()
        self.video_stack.removeWidget(old)
        self._multiview_grid = None
        if showing:
            self.video_stack.setCurrentWidget(self._ensure_multiview())

    def _promote_from_grid(self, channel: Any) -> None:
        """A tile asked for the full player: leave grid mode (stopping all
        tiles) and play the item in the main PlayerWidget."""
        self._set_multiview(False, force=True)
        self.play(channel)

    def _play_with_milkdrop(self, item: Any) -> bool:
        """Route audio files to the Butterchurn visualizer.

        Returns False for anything it can't take (video, streams, formats
        Chromium can't decode) so the caller falls back to mpv."""
        from gui import milkdrop as md
        if not self._config.iptv.milkdrop_enabled:
            return False
        url = getattr(item, "url", "")
        if not md.is_audio_url(url):
            return False
        backend = self._ensure_milkdrop()
        if backend is None:
            return False
        # Chromium refuses some files only once it tries to decode them;
        # when that happens, replay through mpv instead.
        backend.on_unsupported = lambda: self.play(item, allow_milkdrop=False)
        self._use_backend(backend)
        backend.set_preset(self._selected_preset(), blend=0.0)
        backend.play(url)
        self._manager.record_recent(item)
        self.play_btn.setText(tr('⏸'))
        self._hide_loading()
        return True

    def _show_preset_menu(self) -> None:
        """Switch MilkDrop preset on the fly (blended, like MilkDrop does)."""
        from gui import milkdrop as md
        if self._milkdrop is None:
            return
        presets = md.list_presets()
        menu = QMenu(self)
        current = self._milkdrop.current_preset()
        for path in presets:
            act = menu.addAction(md.preset_name(path))
            act.setCheckable(True)
            act.setChecked(path == current)
            act.triggered.connect(lambda _c=False, p=path: self._pick_preset(p))
        if not presets:
            menu.addAction(tr('No .milk presets found')).setEnabled(False)
        menu.addSeparator()
        menu.addAction(tr('Open presets folder…')).triggered.connect(self._open_preset_folder)
        menu.exec(self.preset_btn.mapToGlobal(self.preset_btn.rect().bottomLeft()))

    def _pick_preset(self, path: str) -> None:
        if self._milkdrop is not None:
            self._milkdrop.set_preset(path, blend=2.0)
        self._config.iptv.milkdrop_preset = os.path.basename(path)

    def _open_preset_folder(self) -> None:
        """Reveal the user preset folder (created on demand) in Explorer."""
        from gui import milkdrop as md
        target = md.user_preset_dir()
        os.makedirs(target, exist_ok=True)
        shipped = md.shipped_preset_dir()
        readme = os.path.join(target, "README.txt")
        if not os.path.exists(readme):
            with open(readme, "w", encoding="utf-8") as fh:
                fh.write("Drop MilkDrop .milk preset files here — they show up in the\n"
                         "player's preset menu (the spiral button) after a restart.\n"
                         "Presets shipped with DeepFlux live in:\n  " + shipped + "\n"
                         "More presets: https://milkdrop.org\n")
        QDesktopServices.openUrl(QUrl.fromLocalFile(target))

    def _selected_preset(self) -> str:
        """Path of the configured .milk preset (or the first available one)."""
        from gui import milkdrop as md
        presets = md.list_presets()
        if not presets:
            return ""
        want = self._config.iptv.milkdrop_preset
        for p in presets:
            if os.path.basename(p) == want:
                return p
        return presets[0]

    # -- torrent throttling while streaming -----------------------------------
    def set_engine(self, engine: Any) -> None:
        """Give the player access to the torrent engine for QoS throttling."""
        self._engine = engine

    @staticmethod
    def _effective_limit(current_kb: int, cap_kb: int) -> int:
        """Only ever LOWER a limit; 0 (unlimited) is treated as infinite."""
        if cap_kb <= 0:
            return current_kb
        if current_kb <= 0:
            return cap_kb
        return min(current_kb, cap_kb)

    def _throttle_torrents(self) -> None:
        """Cap torrent rates while streaming so the video doesn't starve."""
        if self._throttled or self._engine is None or not self._config.iptv.throttle_torrents:
            return
        self._saved_limits = (
            self._config.torrents.download_rate_limit_kb,
            self._config.torrents.upload_rate_limit_kb,
        )
        dl = self._effective_limit(self._saved_limits[0], self._config.iptv.throttle_download_kb)
        ul = self._effective_limit(self._saved_limits[1], self._config.iptv.throttle_upload_kb)
        if (dl, ul) == self._saved_limits:
            return  # already at or below the caps — nothing to do
        self._throttled = True
        logger.info("IPTV playing — throttling torrents to %d/%d KB/s", dl, ul)

        def _work() -> None:
            try:
                self._engine.set_rate_limits(dl, ul)
            except Exception:
                logger.debug("throttle failed", exc_info=True)

        threading.Thread(target=_work, daemon=True).start()

    def _restore_torrent_rates(self) -> None:
        """Restore the user's torrent rate limits after playback stops."""
        if not self._throttled or self._engine is None:
            return
        self._throttled = False
        dl, ul = self._saved_limits
        logger.info("IPTV stopped — restoring torrent limits to %d/%d KB/s", dl, ul)

        def _work() -> None:
            try:
                self._engine.set_rate_limits(dl, ul)
            except Exception:
                logger.debug("restore limits failed", exc_info=True)

        threading.Thread(target=_work, daemon=True).start()

    # -- playback ------------------------------------------------------------
    # Auto-retry: re-hit the server every _RETRY_INTERVAL seconds if the stream
    # hasn't started, up to _MAX_RETRIES times. IPTV servers often need several
    # connection attempts (load balancing, connection limits, transient drops)
    # — this automates the "click Play a few times until it works" pattern.
    _RETRY_INTERVAL = 10  # seconds between stuck-loading retry attempts
    _ERROR_RETRY_INTERVAL = 1.0  # seconds between error retry attempts
    _MAX_RETRIES = 5      # total attempts before giving up
    # Seconds between two session refusals that may reload the SAME source.
    SESSION_REFRESH_COOLDOWN = 60.0

    def play(self, item: Any, allow_milkdrop: bool = True) -> None:
        # Background music yields to real media (owner 2026-11-18): the
        # agent-tab track stops the moment anything starts here.
        try:
            from gui.agent_music import stop_agent_music
            stop_agent_music()
        except Exception:
            pass
        # Starting playback in the main player means leaving multiview mode —
        # the tiles' decoders/connections are freed for the new stream.
        if self._multiview_grid is not None:
            self._set_multiview(False, force=True)
        # Persist the outgoing VOD/episode before any backend stop callback can
        # race with the item switch. Live channels are ignored by the manager.
        if self._current_item is not None:
            self._checkpoint_current()
            if item is not self._current_item:
                self._stop_recording()
        # SVP is baked into the backend at creation — rebuild when crossing
        # the live/non-live boundary so live TV never runs the SVP backend
        # and files get it back afterwards.
        if (self._media_backend is not None
                and self._svp_wanted_for(item) != self._media_backend_svp):
            self._backend_recreate_on_play = True
        if self._backend_recreate_on_play:
            self._backend_recreate_on_play = False
            self._teardown_media_backend()
        if not self._ensure_backend(want_svp=self._svp_wanted_for(item)):
            return
        self._throttle_torrents()
        # Invalidate every callback/timer belonging to the previous item before
        # touching its backend connection.
        self._playback_generation += 1
        self._attempt_id = 0
        self._retry_count = 0
        self._retry_scheduled_for = None
        self._error_retry_pending = False
        # Explicitly stop the previous stream before opening a new one.
        # Without this, mpv/VLC replaces the file internally but the old
        # HTTP/TCP connection to the IPTV provider lingers — providers
        # count these as concurrent connections and reject new ones with
        # "connection limit reached" after a few rapid channel switches.
        # The stop must happen BEFORE the new URL is loaded so the old
        # socket is torn down first.
        if self._current_item is not None and self._backend is not None:
            try:
                self._backend.stop()
            except Exception:
                logger.debug("stop before new play failed", exc_info=True)
        self._current_item = item
        self._last_position = 0.0
        self._last_duration = 0.0
        # Alternate feeds start over with every new play: the item's own
        # address first (iptv.alternates).
        self._feed = None
        self._feeds = []
        self._feeds_ready = False
        self._feeds_wait = None
        self._feeds_tried = {getattr(item, "url", "") or ""}
        self._session_refreshed = False
        self.err_next_feed_btn.hide()
        if self._config.iptv.auto_try_next_source and self._feeds_may_apply(item):
            self._lookup_feeds()       # ready before the retries run out, usually
        self._pending_resume = self._manager.resume_position(item)
        self._resume_applied = False
        self._watched_marked = False
        self._playback_active = True
        self._langs_applied_url = ""  # new file — re-apply preferred languages
        self._reset_stall_state()
        # Now-playing strip + OS window title: set BEFORE the milkdrop
        # early-return so audio-only files (visualizer path) get it too.
        self._set_now_playing(*self._now_playing_for(item))
        self.error_overlay.hide()
        if allow_milkdrop and self._play_with_milkdrop(item):
            return
        self._use_backend(self._media_backend)
        self._show_loading()
        # Live TV runs on mpv's default audio-clock sync: display-resample
        # (+interpolation) assumes a seekable, steadily-timestamped source,
        # and on live streams it makes playback stall and restart.
        is_live = self._manager.is_live_item(item)
        self._backend.set_smooth_video(not is_live)
        # Re-apply the ordinary startup target first, then opt live playback
        # into mpv's bounded volatile back-buffer. Other backends no-op safely.
        self._backend.set_cache(self._config.iptv.cache_seconds)
        self._backend.set_live_pause_buffer(
            self._config.iptv.live_pause_buffer_seconds if is_live else 0)
        # The user's buffer seconds become the wait-before-start / stall-refill
        # level (mpv cache-pause-wait + cache-pause-initial; VLC network-caching).
        # Without this, playback starts with an empty cache and resumes from a
        # stall after ~1 buffered second — the stutter the buffer setting
        # exists to prevent.
        self._backend.set_cache_pause_wait(self._config.iptv.cache_seconds)
        # The startup-buffer hold itself is armed in _start_playback: every
        # attempt (first load, retries) goes through there, and mpv's pause
        # state survives loadfile, so re-arming there is what keeps retried
        # streams from loading paused with no hold to release them.
        self._start_playback()
        self._manager.record_recent(item)
        self.play_btn.setText(tr('⏸'))
        # VLC has no track-list observer — poll once shortly after load.
        QTimer.singleShot(2500, self._apply_preferred_languages)

    # -- now-playing strip ----------------------------------------------------
    def _now_playing_for(self, item: Any) -> tuple[str, str, str]:
        """(title, secondary, tooltip) for the now-playing strip.

        The title is the human name; the dim secondary segment carries what
        disambiguates it — the EPG "now" line for live channels, the year for
        movies whose metadata resolved, the raw file name when it differs
        from the display name (folder libraries clean titles). The tooltip
        keeps the text unelided (and the full path for local files) so
        elision never hides information for good — cut, like everything
        painted, at `_PAINT_TEXT_LIMIT`."""
        if item is None:
            return "", "", ""
        name = getattr(item, "display_name", "") or getattr(item, "name", "") or ""
        url = getattr(item, "url", "") or ""
        extra = getattr(item, "extra", None) or {}
        sub = ""
        tooltip = name
        is_local = bool(extra.get("local_file")) or bool(
            url and "://" not in url and os.path.exists(url))
        if hasattr(item, "tvg_id") and not is_local:
            try:
                now = _fmt_now_title(self._manager.epg_now_next_for(
                    getattr(item, "tvg_id", ""), name, item))
            except Exception:
                now = ""  # defensive: mocked/broken managers in tests
            if now:
                sub = now
        if not sub:
            year = str(getattr(item, "year", "") or "").strip()
            if year:
                sub = f"({year})"
        if not sub:
            ep_title = getattr(item, "title", "")
            if ep_title and ep_title != name:
                sub = ep_title
        if is_local and url:
            base = os.path.basename(url)
            if base and base != name:
                sub = f"{sub} · {base}" if sub else base
            tooltip = url
        return name, sub, tooltip

    def _set_now_playing(self, title: str, sub: str = "",
                         tooltip: str = "") -> None:
        """Update the strip; an empty title hides the row entirely."""
        self._np_title = _paint_text(title).strip()
        self._np_sub = _paint_text(sub).strip()
        has = bool(self._np_title)
        # Compact PiP keeps its minimal chrome — never re-show the row there.
        visible = has and not self._compact
        tip = _plain_markup(_paint_text(tooltip).strip() or self._np_title)
        self.np_title_lbl.setVisible(visible)
        self.np_sub_lbl.setVisible(visible and bool(self._np_sub))
        if has:
            self.np_title_lbl.setToolTip(tip)
            self.np_sub_lbl.setToolTip(tip)
            self._elide_now_playing()
        self._set_window_media_title(self._np_title)

    def _elide_now_playing(self) -> None:
        """Re-elide both labels to the control panel's width.

        The panel is a ResponsiveRow with a 580px floor — the labels must
        live strictly inside it and never widen the window."""
        if not self._np_title:
            return
        width = max(160, self.controls.width() - 28)
        fm_sub = self.np_sub_lbl.fontMetrics()
        if self._np_sub:
            sub_w = min(fm_sub.horizontalAdvance(self._np_sub), int(width * 0.4))
            self.np_sub_lbl.setText(fm_sub.elidedText(
                self._np_sub, Qt.ElideRight, max(40, sub_w)))
        else:
            sub_w = 0
            self.np_sub_lbl.setText("")
        fm_title = self.np_title_lbl.fontMetrics()
        avail = max(60, width - sub_w - (12 if sub_w else 0))
        self.np_title_lbl.setText(fm_title.elidedText(
            self._np_title, Qt.ElideRight, avail))

    def _set_window_media_title(self, text: str) -> None:
        """Mirror the playing title into the OS window title.

        The only placement that works outside the window: taskbar hover,
        alt-tab and taskbar thumbnails show what's playing even while the
        app is minimized. Empty text restores the static branding title."""
        win = self.window()
        if win is None:
            return
        try:
            base = f"DeepFlux {APP_VERSION} - {tr('AI Deep Search')}"
            win.setWindowTitle(f"{base} — {text}" if text else base)
        except Exception:
            logger.debug("window title update failed", exc_info=True)

    def _playback_headers(self, item: Any) -> Dict[str, str]:
        """The headers of the item's OWN source — not whichever source is
        active (a channel of another source used to be sent that one's)."""
        from iptv import alternates
        try:
            src = alternates.source_of(self._manager, item)
        except Exception:
            src = None
        return build_playback_headers(item, src)

    def _arm_buffer_hold(self, url: str) -> None:
        """Arm the startup-buffer hold for the address about to play.

        Network streams on an mpv backend start paused and stay so until
        _update_loading sees the configured seconds buffered (mpv's own
        cache-pause-initial races the first frame with a real video output —
        measured). Local files fill their cache in an instant, and the VLC
        fallback waits natively via network-caching, so both just clear the
        hold. Called from _start_playback so retried attempts re-arm."""
        if (getattr(self._backend, "waits_for_cache", False)
                and url.startswith(("http://", "https://"))):
            self._backend.pause()
            self._buffer_wait_target = float(self._config.iptv.cache_seconds)
        else:
            self._buffer_wait_target = None

    def _start_playback(self, generation: Optional[int] = None) -> None:
        """Start one uniquely numbered backend attempt for this generation."""
        if generation is not None and generation != self._playback_generation:
            return
        item = self._current_item
        if item is None or self._backend is None:
            return
        self._attempt_id += 1
        self._retry_scheduled_for = None
        self._error_retry_pending = False
        self._loading_started = time.monotonic()
        feed = self._feed
        url = feed.url if feed is not None else getattr(item, "url", "")
        self._backend.play(
            url,
            headers=feed.headers if feed is not None else self._playback_headers(item))
        if feed is None:
            # The item's own address: (re-)arm the startup hold. Every attempt
            # (first load, loading-watchdog retries) goes through here, and
            # mpv's pause state survives loadfile — a retry must re-arm after
            # the stopped handler cleared the previous hold.
            self._arm_buffer_hold(url)
        else:
            # An alternate feed replaces the address mid-playback: the startup
            # hold is over. If the hold left the backend paused (a feed switch
            # from an error during the hold), playback must actually start.
            self._buffer_wait_target = None
            try:
                if self._backend is not None and not self._backend.is_playing:
                    self._backend.resume()
            except Exception:
                logger.debug("feed-switch resume failed", exc_info=True)
        # Seat keyboard focus on the player so ←/→/Space/F work immediately —
        # in SVP out-of-process mode the video child window never takes Qt
        # focus, so nothing else would put it here (owner report 2026-11-17:
        # arrow seeking "not working on the full player").
        self.setFocus()

    def _fresh_current(self) -> Any:
        """The channel on show as its source's loaded playlist holds it NOW
        (``IPTVManager.fresh_copy``). After a session refusal refreshed the
        source, that is the entry with the address that came back — the
        object on show still carries the one that was refused."""
        item = self._current_item
        if item is None or not getattr(item, "id", ""):
            return item
        try:
            return self._manager.fresh_copy(item) or item
        except Exception:
            return item                # defensive: mocked managers in tests

    def _retry(self) -> None:
        if self._current_item:
            self.play(self._fresh_current())

    def _toggle_pause(self) -> None:
        if self._backend is None:
            return
        if self._backend.is_playing:
            self._backend.pause()
            self.play_btn.setText(tr('▶'))
        else:
            self._backend.resume()
            # A deliberate resume during the startup hold wins: disarm it so
            # the poll's release can't cancel a user pause taken later.
            self._buffer_wait_target = None
            self.play_btn.setText(tr('⏸'))

    def stop(self) -> None:
        self._checkpoint_current()
        self._stop_recording()
        self._playback_active = False
        self._cancel_sleep_timer()
        self._playback_generation += 1  # invalidate queued errors/retries
        self._retry_scheduled_for = None
        self._error_retry_pending = False
        self._retry_count = 0
        if self._backend is not None:
            self._backend.stop()
        self._hide_loading()
        self._restore_torrent_rates()
        self.play_btn.setText(tr('▶'))
        self.seek.setValue(0)
        self.rw_btn.setEnabled(False)
        self.ff_btn.setEnabled(False)
        self.time_lbl.setText(tr('00:00 / 00:00'))
        self._set_now_playing("", "")  # strip row + window title back to idle

    def force_stop_all_streams(self) -> None:
        """Emergency stop: close EVERY IPTV provider connection now.

        ``stop`` only idles the backend core — a wedged demuxer or the SVP
        out-of-process mpv.exe child can keep the provider socket open, and
        providers that cap concurrent streams keep counting it. This mirrors
        what ``shutdown`` does: stop the recorder, tear the multiview grid
        down, then STOP + DESTROY the media backend (killing the SVP child
        and its sockets). ``_ensure_backend`` rebuilds it on the next play.
        Deliberately never touches download-manager VOD jobs.
        """
        self._checkpoint_current()
        self._stop_recording()
        self._playback_active = False
        self._cancel_sleep_timer()
        self._playback_generation += 1  # invalidate queued errors/retries
        self._retry_scheduled_for = None
        self._error_retry_pending = False
        self._retry_count = 0
        self._current_item = None
        if self._multiview_grid is not None:
            self._set_multiview(False, force=True)
        if self._backend is not None and self._backend is not self._media_backend:
            try:
                self._backend.stop()  # e.g. the local MilkDrop visualizer
            except Exception:
                logger.debug("stopping non-media backend failed", exc_info=True)
        self._teardown_media_backend()
        self._reset_stall_state()
        self.buffer_badge.hide()
        self._hide_loading()
        self.error_overlay.hide()
        self._restore_torrent_rates()
        self.play_btn.setText(tr('▶'))
        self.seek.setValue(0)
        self.rw_btn.setEnabled(False)
        self.ff_btn.setEnabled(False)
        self.time_lbl.setText(tr('00:00 / 00:00'))
        self._set_now_playing("", "")  # strip row + window title back to idle
        self.sig_streams_closed.emit()

    def _checkpoint_current(self) -> None:
        item = self._current_item
        if item is None:
            return
        self._manager.update_watch_progress(
            item, self._last_position, self._last_duration)

    # -- explicit network-stream recording ---------------------------------
    def _toggle_recording(self) -> None:
        if self._recorder is not None and self._recorder.is_recording:
            self._stop_recording()
            return
        item = self._current_item
        # The address actually on show — another source's, when the playback
        # switched feeds (the item's own may be the one that was refused).
        feed = self._feed
        url = feed.url if feed is not None else getattr(item, "url", "")
        if not self._playback_active or not is_network_stream_url(url):
            self._on_recording_status(
                "error", "Play a network stream before starting a recording.")
            return
        ffmpeg = find_ffmpeg(self._config.download.ffmpeg_path)
        self._recorder = StreamRecorder(
            ffmpeg,
            self._config.iptv.recording_dir,
            on_status=self.sig_recording_status.emit,
        )
        name = getattr(item, "name", "") or getattr(item, "display_name", "")
        ok, detail = self._recorder.start(
            url, name or "IPTV Recording",
            feed.headers if feed is not None else self._playback_headers(item))
        if not ok:
            self._on_recording_status("error", detail)

    def _stop_recording(self) -> None:
        if self._recorder is not None and self._recorder.stop():
            self.record_btn.setEnabled(False)
            self.record_status_lbl.setText(tr('Stopping recording…'))
            self.record_status_lbl.show()

    def _on_recording_status(self, state: str, message: str) -> None:
        if state == "recording":
            self.record_btn.setText(tr('Stop Recording'))
            self.record_btn.setEnabled(True)
            colour = "#ff6b6b"
        elif state == "error":
            self.record_btn.setText(tr('Start Recording'))
            self.record_btn.setEnabled(True)
            colour = "#ff6b6b"
        else:
            self.record_btn.setText(tr('Start Recording'))
            self.record_btn.setEnabled(True)
            colour = "#7fd1b9"
        self.record_status_lbl.setStyleSheet(scale_qss(f"color: {colour}; font-size: 17px;"))
        # The text can carry the stream's name: cut like every painted
        # provider string, and handed to the tooltip as markup that cannot
        # be anything but what it says.
        message = _paint_text(message)
        self.record_status_lbl.setText(message)
        self.record_status_lbl.setToolTip(_plain_markup(message))
        self.record_status_lbl.setVisible(bool(message))

    # -- sleep timer ---------------------------------------------------------
    def _show_sleep_menu(self) -> None:
        menu = QMenu(self)
        for minutes in (15, 30, 45, 60, 90, 120):
            menu.addAction(f"Stop in {minutes} minutes").triggered.connect(
                lambda _checked=False, m=minutes: self._set_sleep_minutes(m))
        menu.addSeparator()
        cancel = menu.addAction(tr('Cancel sleep timer'))
        cancel.setEnabled(self._sleep_timer.isActive())
        cancel.triggered.connect(self._cancel_sleep_timer)
        menu.exec(self.sleep_btn.mapToGlobal(self.sleep_btn.rect().bottomLeft()))

    def _set_sleep_minutes(self, minutes: int) -> None:
        seconds = max(1, int(minutes) * 60)
        self._sleep_deadline = time.monotonic() + seconds
        self._sleep_timer.start(seconds * 1000)
        self._sleep_tick.start()
        self._update_sleep_label()

    def _update_sleep_label(self) -> None:
        if not self._sleep_timer.isActive() or not self._sleep_deadline:
            return
        remaining = max(0, int(self._sleep_deadline - time.monotonic() + 0.999))
        self.sleep_btn.setText(
            f"Sleep: {remaining // 60:02d}:{remaining % 60:02d}")

    def _cancel_sleep_timer(self) -> None:
        self._sleep_timer.stop()
        self._sleep_tick.stop()
        self._sleep_deadline = 0.0
        self.sleep_btn.setText(tr('Sleep: Off'))

    def _on_sleep_timeout(self) -> None:
        self._sleep_tick.stop()
        self._sleep_deadline = 0.0
        self.stop()
        self.sleep_btn.setText(tr('Sleep: Stopped'))
        self.sleep_btn.setToolTip(tr('Sleep timer expired and stopped playback'))

    # -- safe compact host (PiP alternative) --------------------------------
    @staticmethod
    def compact_mode_supported() -> bool:
        """Only Windows offers a no-reparent topmost API used by this mode.

        Qt window-flag changes may recreate native child surfaces on other
        platforms, so true PiP is deliberately deferred there rather than
        risking the mpv/VLC HWND/XID.
        """
        return sys.platform == "win32"

    @staticmethod
    def _set_native_topmost(widget: QWidget, on: bool) -> bool:
        if not PlayerWidget.compact_mode_supported():
            return False
        try:
            import ctypes
            from ctypes import wintypes
            set_window_pos = ctypes.WinDLL("user32", use_last_error=True).SetWindowPos
            set_window_pos.argtypes = [
                wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
                ctypes.c_int, ctypes.c_int, wintypes.UINT,
            ]
            set_window_pos.restype = wintypes.BOOL
            hwnd = wintypes.HWND(int(widget.winId()))
            insert_after = wintypes.HWND(-1 if on else -2)  # HWND_TOPMOST / HWND_NOTOPMOST
            ok = bool(set_window_pos(
                hwnd, insert_after, 0, 0, 0, 0, 0x0001 | 0x0002))
            if not ok:
                logger.debug("compact topmost mode failed: winerror=%s", ctypes.get_last_error())
            return ok
        except Exception:
            logger.debug("compact topmost mode unavailable", exc_info=True)
            return False

    def _set_compact_controls(self, on: bool) -> None:
        secondary = (
            self.rw_btn, self.ff_btn, self.vol, self.aspect_btn,
            self.audio_btn, self.subs_btn, self.preset_btn, self.record_btn,
            self.record_status_lbl, self.sleep_btn, self.force_stop_btn,
            self.fs_btn, self.pure_btn,
            self.np_title_lbl, self.np_sub_lbl,
        )
        if on:
            self._compact_control_visibility = {
                widget: not widget.isHidden() for widget in secondary
            }
            for widget in secondary:
                widget.hide()
        else:
            for widget, visible in self._compact_control_visibility.items():
                widget.setVisible(visible)
            self._compact_control_visibility.clear()
            # A different item may have started while compact kept the strip
            # hidden — re-derive its visibility from the current state.
            self.np_title_lbl.setVisible(bool(self._np_title))
            self.np_sub_lbl.setVisible(bool(self._np_title and self._np_sub))

    # -- narrow-window compaction --------------------------------------------
    # The transport row's buttons carry the app-wide 18px font + padding, so
    # their minimums sum to ~950px and used to lock the whole window wide.
    # Below that width the emoji-only buttons get a capped width + tighter
    # padding (glyph still visible) and the redundant "⛶ Full" button hides
    # (the ⛶ button, F key and double-click all do fullscreen too).
    def _refit_controls(self) -> None:
        if self._ctrl_wide_min == 0 and not self._narrow_controls:
            self._ctrl_wide_min = self._ctrl_layout.minimumSize().width()
        if self._ctrl_wide_min == 0:
            return
        self._set_narrow_controls(self.width() < self._ctrl_wide_min)

    def _set_narrow_controls(self, narrow: bool) -> None:
        if narrow == self._narrow_controls:
            return
        self._narrow_controls = narrow
        if narrow:
            self.controls.setStyleSheet(
                "background-color: rgba(5,7,12,0.85);"
                "QPushButton { padding: 2px 4px; }")
            for btn in self._narrow_emoji_btns:
                btn.setMaximumWidth(46)
            self.aspect_btn.setMaximumWidth(72)   # "2.35:1" must stay readable
            self.preset_btn.setMaximumWidth(88)   # "✨ Visual"
            self.fs_btn.hide()
        else:
            self.controls.setStyleSheet(
                "background-color: rgba(5,7,12,0.85);")
            for btn in self._narrow_emoji_btns:
                btn.setMaximumWidth(_MAX_WIDGET_SIZE)
            self.aspect_btn.setMaximumWidth(_MAX_WIDGET_SIZE)
            self.preset_btn.setMaximumWidth(_MAX_WIDGET_SIZE)
            self.fs_btn.show()

    def set_mini_callback(self, cb) -> None:
        """7.8: MainWindow.morph_to_mini, fired by the ◱ Mini toolbar button."""
        self._mini_cb = cb

    def _on_mini_requested(self) -> None:
        cb = getattr(self, "_mini_cb", None)
        if cb is not None:
            cb()

    def _toggle_compact(self) -> None:
        on = not self._compact
        if on and not self.compact_mode_supported():
            self.compact_btn.setToolTip(
                "Compact mode is deferred on this platform because changing Qt\n"
                "window flags can recreate the native mpv/VLC surface.")
            QToolTip.showText(
                self.compact_btn.mapToGlobal(self.compact_btn.rect().topLeft()),
                self.compact_btn.toolTip(), self.compact_btn)
            return
        win = self.window()
        if on:
            self._compact_geometry = win.saveGeometry()
            self._compact_minimum_size = win.minimumSize()
            if not self._set_native_topmost(win, True):
                return
            self._compact = True
            self._set_compact_controls(True)
            self.sig_compact.emit(True)
            win.setMinimumSize(480, 320)
            win.resize(640, 420)
            self.compact_btn.setText(tr('Exit Compact'))
        else:
            self._set_native_topmost(win, False)
            self._compact = False
            self._set_compact_controls(False)
            self.sig_compact.emit(False)
            if self._compact_minimum_size is not None:
                win.setMinimumSize(self._compact_minimum_size)
            if self._compact_geometry is not None:
                win.restoreGeometry(self._compact_geometry)
            self.compact_btn.setText(tr('Compact'))

    def _on_seek(self) -> None:
        if self._backend is not None:
            self._backend.seek(self.seek.value())

    def _skip(self, delta: float) -> None:
        if self._backend is not None:
            self._backend.seek_by(delta)

    def _on_volume(self, v: int) -> None:
        self._config.iptv.volume = v  # persisted with the config on close
        if self._backend is not None:
            self._backend.set_volume(v)

    def _toggle_mute(self) -> None:
        if self._backend is not None:
            mute = self.mute_btn.text() == "🔊"  # showing 🔊 = currently unmuted
            self._backend.set_mute(mute)
            self.mute_btn.setText("🔇" if mute else "🔊")
            self._config.iptv.muted = mute  # persisted with the config on close

    def _cycle_aspect(self) -> None:
        if self._backend is None:
            return
        self._aspect_idx = (self._aspect_idx + 1) % len(self._aspect_modes)
        mode = self._aspect_modes[self._aspect_idx]
        self._backend.set_aspect(mode)
        self.aspect_btn.setText("Auto" if mode == "auto" else mode)

    # -- audio / subtitle tracks ---------------------------------------------
    @staticmethod
    def _track_label(t: dict) -> str:
        bits = [b for b in (t.get("title") or "", t.get("lang") or "") if b]
        return f"Track {t['id']}" + (f" — {' · '.join(bits)}" if bits else "")

    def _show_track_menu(self, kind: str) -> None:
        """Popup listing audio/subtitle tracks with the active one checked."""
        if self._backend is None:
            return
        if kind == "audio":
            tracks = self._backend.audio_tracks()
            current = self._backend.current_audio_track()
            btn = self.audio_btn
            entries = [("Auto", "auto")] + [(self._track_label(t), t["id"]) for t in tracks]
        else:
            tracks = self._backend.subtitle_tracks()
            current = self._backend.current_subtitle_track()
            btn = self.subs_btn
            entries = [("Off", "no")] + [(self._track_label(t), t["id"]) for t in tracks]
        menu = QMenu(self)
        if not tracks:
            menu.addAction(tr('No tracks available')).setEnabled(False)
        for label, tid in entries:
            act = menu.addAction(label)
            act.setCheckable(True)
            act.setChecked(str(current) == str(tid))
            act.triggered.connect(lambda _checked=False, t=tid, k=kind: self._set_track(k, t))
        if kind == "audio":
            menu.addSeparator()
            self._add_audio_sync_submenu(menu)
        if kind == "sub":
            menu.addSeparator()
            find_act = menu.addAction(tr('Find subtitles online…'))
            find_act.setEnabled(self._current_item is not None)
            find_act.triggered.connect(self._find_subtitles_online)
        menu.exec(btn.mapToGlobal(btn.rect().bottomLeft()))

    # -- audio sync (offset) -------------------------------------------------
    # SVP 4 motion interpolation adds latency to the video path (frames are
    # synthesized behind the audio clock), so the audio runs ahead of the
    # picture. A positive audio-delay shifts the audio later to realign it.
    _AUDIO_DELAY_STEP = 0.05   # seconds per +/- key nudge
    _AUDIO_DELAY_RANGE = 1.0   # clamp to +/- 1s
    _AUDIO_DELAY_PRESETS = (-0.500, -0.300, -0.200, -0.100, 0.0,
                            0.100, 0.200, 0.300, 0.500)

    @staticmethod
    def _fmt_delay(seconds: float) -> str:
        return f"{seconds:+.2f}s"

    def _current_audio_delay(self) -> float:
        """The effective audio delay: the live backend value if a backend
        exists, otherwise the persisted config default."""
        if self._backend is not None:
            try:
                return self._backend.audio_delay()
            except Exception:
                pass
        return float(self._config.iptv.audio_delay)

    def _add_audio_sync_submenu(self, parent_menu: QMenu) -> None:
        sub = QMenu(tr('Audio sync'), parent_menu)
        sub.setToolTip(
            "Shift audio timing to compensate for video-path latency (e.g.\n"
            "SVP 4 motion interpolation, which renders frames behind the\n"
            "audio clock). Positive = audio plays later. Also: +/- keys."
        )
        cur = self._current_audio_delay()
        for secs in self._AUDIO_DELAY_PRESETS:
            act = sub.addAction(self._fmt_delay(secs))
            act.setCheckable(True)
            act.setChecked(abs(cur - secs) < 0.005)
            act.triggered.connect(lambda _c=False, s=secs: self._apply_audio_delay(s))
        sub.addSeparator()
        back_act = sub.addAction(tr('− 0.05s'))
        back_act.triggered.connect(lambda: self._nudge_audio_delay(-self._AUDIO_DELAY_STEP))
        fwd_act = sub.addAction(tr('+ 0.05s'))
        fwd_act.triggered.connect(lambda: self._nudge_audio_delay(self._AUDIO_DELAY_STEP))
        sub.addSeparator()
        reset_act = sub.addAction(tr('Reset (0.00s)'))
        reset_act.triggered.connect(lambda: self._apply_audio_delay(0.0))
        parent_menu.addMenu(sub)

    def _nudge_audio_delay(self, delta: float) -> None:
        if self._backend is None:
            return
        new = max(-self._AUDIO_DELAY_RANGE, min(self._AUDIO_DELAY_RANGE,
                self._current_audio_delay() + delta))
        self._apply_audio_delay(new)

    def _apply_audio_delay(self, seconds: float) -> None:
        if self._backend is None:
            return
        seconds = max(-self._AUDIO_DELAY_RANGE, min(self._AUDIO_DELAY_RANGE, float(seconds)))
        self._backend.set_audio_delay(seconds)
        # Persist so the offset survives restarts and applies to the next file.
        self._config.iptv.audio_delay = seconds
        self._show_audio_delay_osd(seconds)

    def _show_audio_delay_osd(self, seconds: float) -> None:
        QToolTip.showText(
            self.audio_btn.mapToGlobal(self.audio_btn.rect().topLeft()),
            f"Audio delay: {self._fmt_delay(seconds)}",
            self.audio_btn,
        )

    def _find_subtitles_online(self) -> None:
        """Open the OpenSubtitles search dialog for the current video."""
        if self._backend is None or self._current_item is None:
            return
        url = getattr(self._current_item, "url", "")
        name = getattr(self._current_item, "name", "") or os.path.basename(url)
        file_path = url if os.path.isfile(url) else ""
        from iptv.opensubtitles import clean_media_query
        dlg = _SubtitleSearchDialog(
            self._config, file_path, clean_media_query(file_path or name),
            on_loaded=self._backend.add_subtitle_file, parent=self)
        dlg.exec()

    def _set_track(self, kind: str, track_id: Any) -> None:
        if self._backend is None:
            return
        if kind == "audio":
            self._backend.set_audio_track(track_id)
        else:
            self._backend.set_subtitle_track(track_id)

    # -- preferred languages ---------------------------------------------------
    # ISO 639-1 ↔ 639-2 aliases for the common cases mpv/VLC report.
    _LANG_ALIASES = {
        "en": "eng", "fr": "fra", "de": "deu", "es": "spa", "it": "ita",
        "pt": "por", "ru": "rus", "ar": "ara", "zh": "zho", "ja": "jpn",
        "ko": "kor", "nl": "nld", "pl": "pol", "sv": "swe", "tr": "tur",
        "ro": "ron", "cs": "ces", "el": "ell", "he": "heb", "hi": "hin",
    }

    @classmethod
    def _lang_matches(cls, track_lang: str, pref: str) -> bool:
        t, p = (track_lang or "").strip().lower(), (pref or "").strip().lower()
        if not t or not p:
            return False
        variants = {p, cls._LANG_ALIASES.get(p, "")}
        variants |= {k for k, v in cls._LANG_ALIASES.items() if v == p}
        return any(t == v or t.startswith(v) for v in variants if v)

    def _apply_preferred_languages(self) -> None:
        """Auto-select the configured audio/subtitle languages once per loaded
        file — tracks appear asynchronously after playback starts (mpv's
        track-list observer / a one-shot timer on VLC)."""
        if self._backend is None or self._current_item is None:
            return
        url = getattr(self._current_item, "url", "")
        if self._langs_applied_url == url:
            return
        audio = self._backend.audio_tracks()
        subs = self._backend.subtitle_tracks()
        if not audio and not subs:
            return  # tracks not loaded yet — observer/timer will retry
        self._langs_applied_url = url
        cfg = self._config.iptv
        if cfg.preferred_audio_lang:
            for t in audio:
                if self._lang_matches(t.get("lang", ""), cfg.preferred_audio_lang):
                    self._backend.set_audio_track(t["id"])
                    break
        if cfg.preferred_sub_lang:
            for t in subs:
                if self._lang_matches(t.get("lang", ""), cfg.preferred_sub_lang):
                    self._backend.set_subtitle_track(t["id"])
                    break

    def _toggle_fullscreen(self) -> None:
        self._set_fullscreen(not self.window().isFullScreen())

    def _set_fullscreen(self, on: bool) -> None:
        win = self.window()
        if on == win.isFullScreen():
            # Already there — a redundant "enter" still sheds a stale pure
            # layer so ⛶/F always land on the regular fullscreen look.
            if on and self._pure_fullscreen:
                self._set_pure_fullscreen(False)
            return
        if on:
            win.showFullScreen()
        else:
            win.showNormal()
        self.sig_fullscreen.emit(on)
        self._set_controls_autohide(on)
        if on:
            # Hiding the tab panes (sig_fullscreen above) can strand keyboard
            # focus on a now-hidden widget — take it back so Esc/F keep working.
            self.setFocus()

    # -- pure fullscreen (Shift+F) --------------------------------------------
    # A second, deeper fullscreen layered on top of the regular one: the
    # window is fullscreen AND the control bar is gone for good — no cursor
    # polling, no reveal on key press, just the video. Keyboard shortcuts
    # still work; Esc or Shift+F drops the layer, returning to the regular
    # fullscreen with its auto-hiding bar.
    def _toggle_pure(self) -> None:
        if self._compact:
            return  # compact mini-host and pure fullscreen don't compose
        self._set_pure_fullscreen(not self._pure_fullscreen)

    def _set_pure_fullscreen(self, on: bool) -> None:
        if on == self._pure_fullscreen:
            return
        if on:
            # Set the flag first: it guards the autohide startup that
            # _set_fullscreen would otherwise run.
            self._pure_fullscreen = True
            if not self.window().isFullScreen():
                self._set_fullscreen(True)
            self._cursor_poll.stop()
            self._hide_timer.stop()
            self._controls_hidden = True
            self.controls.hide()
            self.window().setCursor(Qt.BlankCursor)
            self.sig_pure.emit(True)
            self._flash_pure_hint()
            # LAST focus op of the entry path: hiding the bar strands focus, and
            # with the whole screen video-only the player is the only place a
            # key press (Esc/Shift+F to leave) can still land.
            self.setFocus()
        else:
            self._pure_fullscreen = False
            self._show_controls()
            self._set_controls_autohide(self.window().isFullScreen())
            self.sig_pure.emit(False)

    def _flash_pure_hint(self) -> None:
        """Brief cue on entering pure fullscreen — the only visible UI left."""
        self.pure_hint.setText(
            tr('Pure fullscreen — press Esc or Shift+F for the controls'))
        self.pure_hint.adjustSize()
        self.pure_hint.move(
            max(0, (self.surface.width() - self.pure_hint.width()) // 2),
            max(0, self.surface.height() - self.pure_hint.height() - 24))
        self.pure_hint.show()
        self.pure_hint.raise_()
        QTimer.singleShot(3000, self.pure_hint.hide)

    # -- fullscreen control auto-hide -----------------------------------------
    def _set_controls_autohide(self, on: bool) -> None:
        if on and self._pure_fullscreen:
            # Pure fullscreen keeps the bar hidden — no polling, no reveals.
            return
        if on:
            self._last_cursor = QCursor.pos()
            self._cursor_poll.start()
            self._hide_timer.start()  # hide after the initial idle grace
        else:
            # Leaving fullscreen (any path, incl. MainWindow.changeEvent's
            # sync_fullscreen_chrome safety net) sheds the pure layer too —
            # and must tell the host to bring the activity rail back, for
            # the paths where the changeEvent round-trip never happens.
            if self._pure_fullscreen:
                self._pure_fullscreen = False
                self.sig_pure.emit(False)
            self._cursor_poll.stop()
            self._hide_timer.stop()
            self._show_controls()

    def _poll_cursor(self) -> None:
        if self._pure_fullscreen:
            return
        pos = QCursor.pos()
        if pos != self._last_cursor:
            self._last_cursor = pos
            self._show_controls()
            self._hide_timer.start()  # restart the countdown after movement

    def _show_controls(self) -> None:
        if self._controls_hidden and not self._pure_fullscreen:
            self._controls_hidden = False
            self.controls.show()
            self.window().unsetCursor()

    def _hide_controls(self) -> None:
        # Only in fullscreen; never mid-drag on the seek slider or while the
        # pointer sits on the bar itself.
        if (not self.window().isFullScreen() or self._pure_fullscreen
                or self.seek.isSliderDown() or self.controls.underMouse()):
            return
        self._controls_hidden = True
        self.controls.hide()
        self.window().setCursor(Qt.BlankCursor)
        # The bar can hide while the seek slider holds focus — re-seat keyboard
        # focus on the player or the next Esc/F press is lost with the bar.
        self.setFocus()

    # -- backend callbacks (delivered on the GUI thread via the signals) ----
    def _emit_backend_error(self, msg: str) -> None:
        """Tag an off-thread backend error before queueing it to Qt."""
        generation = self._playback_generation
        attempt = self._attempt_id
        self.sig_attempt_error.emit(msg, generation, attempt)
        self.sig_error.emit(msg)

    def _on_state(self, state: str) -> None:
        if state == "stopped":
            # Skip teardown if an error-retry is pending — the failed attempt
            # emits "stopped", but _error_retry will re-show loading and
            # re-hit the server in a moment.
            if not self._error_retry_pending:
                self._buffer_wait_target = None
                self._checkpoint_current()
                self._playback_active = False
                self._stop_recording()
                self._hide_loading()
                self.buffer_badge.hide()
                self.play_btn.setText(tr('▶'))
                self._restore_torrent_rates()
        elif state == "playing":
            # NOTE: mpv emits "playing" on loadfile, before the stream is
            # actually open. Do NOT reset _retry_count here — that would kill
            # the auto-retry loop. The counter is reset in _update_loading
            # when real playback (time-pos advancing) is confirmed.
            self._playback_active = True
            self.play_btn.setText(tr('⏸'))
        elif state == "buffering":
            # The overlay is already shown by play(); keep the pause icon so
            # the user can hit space to pause once playback starts.
            self.play_btn.setText(tr('⏸'))
            # A stall after the startup overlay is gone is a mid-playback
            # rebuffer — surface it with the badge (never a full overlay,
            # which would blank the frozen last frame).
            if self._playback_active and not self.loading_overlay.isVisible():
                self._on_midplayback_stall()
        elif state == "playing":
            self.buffer_badge.hide()

    def _on_position(self, pos: float, dur: float) -> None:
        self._last_position = max(0.0, float(pos or 0.0))
        self._last_duration = max(0.0, float(dur or 0.0))
        is_live = self._manager.is_live_item(self._current_item)

        # Apply a persisted resume once the backend reports a real duration.
        # Live channels never produce a pending resume in the manager.
        if (not is_live and not self._resume_applied and dur > 0
                and self._pending_resume > 0):
            self._resume_applied = True
            if self._manager.is_meaningful_resume(self._pending_resume, dur):
                if self._backend is not None:
                    self._backend.seek(self._pending_resume)
                QToolTip.showText(
                    self.time_lbl.mapToGlobal(self.time_lbl.rect().topLeft()),
                    f"Resumed at {_fmt_time(self._pending_resume)}", self.time_lbl)

        # Mark watched as soon as the near-completion rule is crossed, rather
        # than waiting for a clean EOF that a flaky network stream may omit.
        if (not is_live and not self._watched_marked
                and self._manager.is_near_completion(pos, dur)):
            self._manager.update_watch_progress(self._current_item, pos, dur)
            self._watched_marked = True

        # Cap slider range to duration for VOD; live streams report 0 duration
        # (seeking is meaningless there, so the slider is disabled).
        if dur > 0 and not is_live:
            self.seek.setEnabled(True)
            self.rw_btn.setEnabled(True)
            self.ff_btn.setEnabled(True)
            self.seek.setMaximum(int(dur))
            # Don't fight the user while they're dragging the slider.
            if not self.seek.isSliderDown():
                self.seek.blockSignals(True)
                self.seek.setValue(int(pos))
                self.seek.blockSignals(False)
        else:
            self.seek.setEnabled(False)
            self.rw_btn.setEnabled(False)
            self.ff_btn.setEnabled(False)
        self.time_lbl.setText(f"{_fmt_time(pos)} / {_fmt_time(dur)}")

    def _on_error(self, msg: str, generation: Optional[int] = None,
                  attempt: Optional[int] = None) -> None:
        """Retry a backend failure once for the attempt that emitted it.

        ``generation``/``attempt`` are attached on the backend thread.  Direct
        calls (including compatibility tests) default to the current attempt.
        """
        generation = self._playback_generation if generation is None else generation
        attempt = self._attempt_id if attempt is None else attempt
        if generation != self._playback_generation or attempt != self._attempt_id:
            logger.debug("Ignoring stale playback error for generation %s attempt %s",
                         generation, attempt)
            return
        self._schedule_retry(
            generation, attempt, "backend error", self._ERROR_RETRY_INTERVAL,
            msg or "The stream could not be opened.")

    def _schedule_retry(self, generation: int, attempt: int, reason: str,
                        delay: float, final_error: str) -> bool:
        """Atomically claim one attempt for retry.

        Both the watchdog and backend errors pass through here, so whichever
        arrives first consumes the retry and the other becomes a no-op.
        """
        if (generation != self._playback_generation
                or attempt != self._attempt_id):
            return False
        token = (generation, attempt)
        if self._retry_scheduled_for == token:
            return False
        if self._current_item is None or self._backend is None:
            self._show_error(final_error)
            return False
        if self._retry_count >= self._MAX_RETRIES:
            self._retry_scheduled_for = None
            self._error_retry_pending = False
            if (self._config.iptv.auto_try_next_source
                    and self._feeds_may_apply(self._current_item)):
                if not self._feeds_ready:
                    # The lookup is still running: this failure waits for its
                    # answer instead of showing an error that may not be due.
                    self._feeds_wait = token
                    self._final_error = final_error
                    self._error_retry_pending = True
                    self._lookup_feeds()
                    return True
                if self._switch_feed():
                    return True
            self._show_error(final_error)
            return False

        self._retry_scheduled_for = token
        self._error_retry_pending = True
        self._retry_count += 1
        logger.info("Auto-retry on %s %d/%d for item %s", reason,
                    self._retry_count, self._MAX_RETRIES,
                    _clip_text(getattr(self._current_item, "name", "") or "<unnamed>", 200))
        self.sig_retry.emit(self._retry_count, self._MAX_RETRIES)
        if delay <= 0:
            self._run_scheduled_retry(generation, attempt)
        else:
            QTimer.singleShot(
                int(delay * 1000),
                lambda g=generation, a=attempt: self._run_scheduled_retry(g, a),
            )
        return True

    def _run_scheduled_retry(self, generation: int, attempt: int) -> None:
        """Run a retry only if its generation and failed attempt are current."""
        token = (generation, attempt)
        if (self._retry_scheduled_for != token
                or generation != self._playback_generation
                or attempt != self._attempt_id):
            return
        self._retry_scheduled_for = None
        self._error_retry_pending = False
        if self._current_item is None or self._backend is None:
            return
        # Close the failed attempt's connection before opening the next one:
        # loadfile-replace alone lets a half-open socket linger, and providers
        # count it toward the concurrent-stream limit (same reason play()
        # stops first — see the comment there).
        try:
            self._backend.stop()
        except Exception:
            logger.debug("stop before retry failed", exc_info=True)
        self._show_loading()
        self._start_playback(generation)

    def _error_retry(self) -> None:
        """Compatibility entry point for an already-scheduled current retry."""
        token = self._retry_scheduled_for
        if token is not None:
            self._run_scheduled_retry(*token)

    # -- alternate feeds (iptv.alternates) --------------------------------------
    def _feeds_may_apply(self, item: Any) -> bool:
        """Alternates exist for live channels only (a film from another
        source is a different file)."""
        try:
            return item is not None and bool(self._manager.is_live_item(item))
        except Exception:
            return False      # defensive: mocked managers in tests

    def _lookup_feeds(self) -> None:
        """Find the channel's other addresses off the GUI thread (it walks
        every loaded playlist); the answer lands in ``_on_feeds``."""
        if (self._feeds_ready or self._current_item is None
                or self._feeds_started == self._playback_generation):
            return
        item, generation = self._current_item, self._playback_generation
        self._feeds_started = generation

        def _work() -> None:
            try:
                from iptv import alternates
                feeds = alternates.find_alternates(self._manager, item)
            except Exception:
                logger.debug("alternate feed lookup failed", exc_info=True)
                feeds = []
            self.sig_feeds.emit((generation, feeds))

        threading.Thread(target=_work, daemon=True, name="iptv-alt-feeds").start()

    def _on_feeds(self, payload: tuple) -> None:
        generation, feeds = payload
        if generation != self._playback_generation:
            return                       # the user moved on meanwhile
        self._feeds = [f for f in feeds if getattr(f, "url", "") not in self._feeds_tried]
        self._feeds_ready = True
        self.err_next_feed_btn.setVisible(bool(self._feeds) and not self.error_overlay.isHidden())
        if self._feeds_wait == (generation, self._attempt_id):
            # A failure put its error on hold for this answer.
            self._feeds_wait = None
            self._error_retry_pending = False
            if not self._switch_feed():
                self._show_error(self._final_error)

    def _switch_feed(self) -> bool:
        """Open the channel's next other address in this playback. False when
        none is left. The item on show stays the same — only the address
        the backend opens changes."""
        if self._current_item is None or self._backend is None:
            return False
        while self._feeds:
            feed = self._feeds.pop(0)
            if getattr(feed, "url", "") in self._feeds_tried:
                continue
            self._feeds_tried.add(feed.url)
            self._feed = feed
            self._retry_count = 0
            self._retry_scheduled_for = None
            self._error_retry_pending = False
            try:
                # The failed attempt's connection goes first (see
                # _run_scheduled_retry: providers count it toward the limit).
                self._backend.stop()
            except Exception:
                logger.debug("stop before an alternate feed failed", exc_info=True)
            self.error_overlay.hide()
            self._show_loading()
            # An address opened from here is a playback like any other: after
            # a ⏹ (rates restored) the button on the error screen starts one
            # without going through play(), so the torrents are capped here.
            self._throttle_torrents()
            self._start_playback(self._playback_generation)
            self.feed_switched.emit(feed.label, feed.why)
            self.err_next_feed_btn.setVisible(bool(self._feeds))
            return True
        self.err_next_feed_btn.hide()
        return False

    def _try_next_feed(self) -> None:
        """The error overlay's button: the channel's next other address."""
        if self._current_item is None:
            return
        if self._switch_feed():
            return
        self.play(self._fresh_current())   # none left: its own address once more, as loaded now

    def _session_refresh_due(self, item: Any) -> bool:
        """At most one reload of a source a minute, however many of its
        channels answer with a refusal in between: zapping through dead ones
        must not mean a full reload each time (for an Xtream source that is
        the whole N+1 series pass, and a provider may ban for it)."""
        try:
            sid = self._manager.source_id_of(item)
        except Exception:
            return False
        if not sid:
            return False
        return (time.monotonic() - self._session_refresh_last.get(sid, 0.0)
                >= self.SESSION_REFRESH_COOLDOWN)

    def _show_error(self, msg: str) -> None:
        self._hide_loading()
        # Classify the error so the overlay can show a helpful hint.
        msg_lower = (msg or "").lower()
        # Stream-limit errors get their own class (and the Close All Streams
        # button) — checked FIRST because "connection limit" would otherwise
        # fall into the generic Network Error branch below.
        limit_hit = any(k in msg_lower for k in (
            "maximum streams", "max streams", "stream limit",
            "connection limit", "maximum connections", "too many clients",
            "too many sessions", "too many streams", "limit reached",
            "maximum concurrent"))
        if limit_hit:
            title, hint = "Stream Limit Reached", \
                "Your provider is still counting old stream connections. " \
                "Close all streams, wait a few seconds, then pick the " \
                "channel again."
        elif any(k in msg_lower for k in ("timeout", "timed out", "not responding")):
            title, hint = "Server Not Responding", \
                "The stream didn't respond in time. The server may be overloaded or down. Try again in a moment."
        elif any(k in msg_lower for k in ("404", "not found", "no such")):
            title, hint = "Stream Not Found", \
                "This channel or movie may have been removed from the provider. Try refreshing the playlist."
        elif any(k in msg_lower for k in ("403", "forbidden", "unauthorized", "auth", "denied")):
            title, hint = "Access Denied", \
                "The server refused the connection. Your subscription may have expired or the source needs new credentials."
        elif any(k in msg_lower for k in ("dns", "resolve", "host")):
            title, hint = "Connection Failed", \
                "Couldn't reach the server. Check your internet connection or the source URL in Settings."
        elif any(k in msg_lower for k in ("network", "connection", "reset", "refused", "unreachable")):
            title, hint = "Network Error", \
                "The connection was interrupted. This is usually temporary — retry, or try another source."
        else:
            title, hint = "Playback Error", \
                _paint_text(msg) or "The stream could not be opened. Try again or pick another item."
        self.err_stop_all_btn.setVisible(limit_hit)
        # Nothing retries from here on; and the channel's other addresses are
        # one click away as soon as the lookup has answered (it starts now
        # if the setting had no reason to look before).
        self._error_retry_pending = False
        self.err_next_feed_btn.setVisible(bool(self._feeds))
        if not self._feeds_ready and self._feeds_may_apply(self._current_item):
            self._lookup_feeds()
        # A session refusal (the provider would not let this address in):
        # the tab refreshes the source's playlist once per playback and
        # replays the channel with the address that comes back.
        if (_SESSION_ERROR_RE.search(msg_lower) and not self._session_refreshed
                and self._current_item is not None
                and self._session_refresh_due(self._current_item)):
            self._session_refreshed = True
            fn = self._session_refresh_fn
            if callable(fn) and fn(self._current_item):
                try:
                    sid = self._manager.source_id_of(self._current_item)
                except Exception:
                    sid = ""
                if sid:
                    self._session_refresh_last[sid] = time.monotonic()
                self._session_refresh_feed = self._feed
                hint = hint.rstrip(".") + ". " + tr(
                    "This source's playlist is refreshed once — the channel is "
                    "then played again with its new address.")
        self.error_title.setText(title)
        self.error_lbl.setText(hint)
        item_name = getattr(self._current_item, "name", "") or \
            getattr(self._current_item, "display_name", "") if self._current_item else ""
        # The overlay appears by itself when a play attempt fails: the name
        # is a provider string, painted on a word-wrapped label.
        self.error_hint.setText(
            f"Item: {_paint_text(item_name)}" if item_name else "")
        self.error_overlay.resize(self.surface.size())
        self.error_overlay.show()
        self.error_overlay.raise_()  # above the native mpv/VLC window

    # -- loading / buffering overlay ----------------------------------------
    def _show_loading(self) -> None:
        """Show the loading overlay and start polling the backend for status."""
        self.loading_lbl.setText(tr('Opening stream…'))
        self.loading_detail.setText("")
        self.loading_progress.setRange(0, 0)
        self.loading_progress.setTextVisible(False)
        self.loading_overlay.resize(self.surface.size())
        self.loading_overlay.show()
        self.loading_overlay.raise_()  # above the native mpv/VLC window
        self._loading_started = time.monotonic()
        self._loading_timer.start()

    def _hide_loading(self) -> None:
        """Hide the overlay and stop polling."""
        self._loading_timer.stop()
        self.loading_overlay.hide()

    # -- mid-playback stall badge / adaptive cache ----------------------------
    def _on_midplayback_stall(self) -> None:
        """A cache-starvation pause hit after playback had started.

        Shows the badge, and from the second stall in the same playback
        ramps mpv's forward cache (cache-secs) up so bursts of repeated
        stalls grow the buffer instead of pausing the video each time.
        Live channels with a pause/rewind buffer are skipped: their
        cache-secs already tracks the (larger) live-pause setting, and a
        small ramp value would shrink it.
        """
        self._stall_count += 1
        detail = "waiting for data"
        base = int(self._config.iptv.cache_seconds)
        is_live = self._manager.is_live_item(self._current_item)
        has_live_pause = (is_live
                          and int(self._config.iptv.live_pause_buffer_seconds) > 0)
        if self._stall_count >= 2 and base >= 2 and not has_live_pause:
            target = min(base * min(self._stall_count, 4), 240)
            if target > self._adaptive_cache_secs:
                self._adaptive_cache_secs = target
                if self._backend is not None:
                    # 3 MiB/s covers ~24 Mbit/s streams without being byte-
                    # capped below the requested seconds.
                    self._backend.set_cache(target, max_bytes=target * 3 * 1024 * 1024)
                detail = f"raised buffer to {target}s"
        self.buffer_badge.setText(f"⏳ Buffering… {detail}")
        self._layout_buffer_badge()
        self.buffer_badge.show()
        self.buffer_badge.raise_()  # above the native mpv/VLC window

    def _layout_buffer_badge(self) -> None:
        """Center the stall badge near the top of the video surface."""
        self.buffer_badge.adjustSize()
        w = self.surface.width()
        self.buffer_badge.move(max(0, (w - self.buffer_badge.width()) // 2), 12)

    def _reset_stall_state(self) -> None:
        """Forget stall history / adaptive cache for a new playback."""
        self._stall_count = 0
        self._adaptive_cache_secs = 0
        self.buffer_badge.hide()

    def _update_loading(self) -> None:
        """Poll the backend and update the overlay text/progress.

        Tries to show realistic stages: stream open / network handshake /
        cache fill, then hides once playback has actually started. The label
        colour shifts blue → yellow → red as time passes with no progress so
        the user can tell a stuck stream from a slow one.

        Auto-retry: if no cache progress has been made after _RETRY_INTERVAL
        seconds, re-hit the server (call backend.play again). This repeats up
        to _MAX_RETRIES times — IPTV servers often need several attempts.
        """
        if self._backend is None:
            self._hide_loading()
            return
        elapsed = time.monotonic() - self._loading_started
        status = self._backend.buffer_status()
        state = status.get("state") or ""
        pct = status.get("percent", -1)
        pfc = bool(status.get("paused_for_cache"))
        tpos = float(status.get("time_pos") or 0.0)
        dcd = float(status.get("demuxer_cache_duration") or 0.0)
        core_idle = bool(status.get("core_idle"))

        # Startup-buffer hold: the stream is loaded paused; release it the
        # moment the configured seconds are actually buffered ahead. A file
        # shorter than the target hits EOF with the cache full — mpv reports
        # cache-buffering-state 100 then, so that releases the hold too. A
        # trickling stream (data flows, but the buffer never fills) would
        # hold forever — the watchdog's no-progress retry can't see it
        # (demuxer-cache-duration > 0) — so the hold also gives up after
        # twice the target (30 s floor) and lets playback start with what
        # there is.
        if (self._buffer_wait_target is not None and not core_idle
                and (dcd >= self._buffer_wait_target or pct == 100
                     or elapsed > max(30.0, self._buffer_wait_target * 2))):
            self._buffer_wait_target = None
            try:
                self._backend.resume()
            except Exception:
                logger.debug("buffer-hold resume failed", exc_info=True)

        # Once we have actual playback time and the player isn't stalled for
        # cache, the stream is really playing. This is the reliable check —
        # the backend's "playing" state fires on loadfile, before the stream
        # is actually open, so we can't use sig_state for this.
        if (tpos > 0.0 or state == "playing") and not pfc and not core_idle:
            self._retry_count = 0  # real playback — reset for later failures
            self._retry_scheduled_for = None
            self._error_retry_pending = False
            self._hide_loading()
            self.sig_playback_started.emit()
            return

        # Live streams sometimes report time-pos == 0 for a few moments even
        # though the cache is full and playing. Give up after a short grace.
        if (pct == 100 and not pfc and not core_idle and dcd > 0.0
                and elapsed > 5.0):
            self._retry_count = 0
            self._retry_scheduled_for = None
            self._error_retry_pending = False
            self._hide_loading()
            self.sig_playback_started.emit()
            return

        no_progress = (pct == 0 or pct < 0) and not dcd

        # Auto-retry: re-hit the server every _RETRY_INTERVAL seconds if there
        # has been zero cache progress. This is the automated equivalent of
        # the user clicking Play again — many IPTV servers need 2-3 attempts.
        if no_progress and elapsed > self._RETRY_INTERVAL:
            generation, attempt = self._playback_generation, self._attempt_id
            handled = self._schedule_retry(
                generation, attempt, "loading watchdog", 0,
                "timeout: stream not responding after "
                f"{self._MAX_RETRIES} retries",
            )
            if handled:
                # _start_playback reset the attempt clock.  Return so this tick
                # cannot continue rendering status from the failed attempt.
                return
            if not self.loading_overlay.isVisible():
                return

        if pct >= 0:
            self.loading_progress.setRange(0, 100)
            self.loading_progress.setValue(pct)
            self.loading_progress.setTextVisible(True)
        else:
            # No per-cache percentage yet: keep the bar as a busy indicator.
            self.loading_progress.setRange(0, 0)
            self.loading_progress.setTextVisible(False)

        # Colour cue: blue (normal) → yellow (slow, >8s) → red (stuck, >20s).
        if elapsed > 20 and no_progress:
            colour = "#ff6b6b"  # red — likely stuck
        elif elapsed > 8 and no_progress:
            colour = "#e67e22"  # orange — slow
        else:
            colour = "#2a7abf"  # blue — normal

        # Choose a stage label that matches what's actually happening.
        if self._retry_count > 0 and no_progress:
            label = f"Retrying… attempt {self._retry_count}/{self._MAX_RETRIES}"
            detail = "reconnecting to server"
        elif state == "stopped" or core_idle:
            label = "Opening stream…"
            detail = ""
        elif pct == 0 or (pct < 0 and not dcd):
            label = "Handshaking…"
            detail = "negotiating stream"
        elif pfc or (0 < pct < 100):
            if pfc:
                label = "Buffering…"
                detail = f"{dcd:.1f}s buffered" if dcd else ""
            else:
                label = "Buffering…"
                detail = f"{pct}%"
        else:
            # mpv reports full cache but hasn't produced a frame yet.
            label = "Starting playback…"
            detail = ""

        self.loading_lbl.setStyleSheet(scale_qss(
            f"color: {colour}; font-size: 30px; font-weight: bold;"))
        self.loading_lbl.setText(f"{label}  {int(elapsed)}s")
        self.loading_detail.setText(detail)

    # -- settings live-apply -------------------------------------------------
    def apply_config(self) -> None:
        """Re-apply player settings (buffer, hwdec, overscan, interpolation) to a live backend."""
        if self._svp_wanted_for(self._current_item) != self._media_backend_svp:
            # SVP mode is baked into mpv at creation (IPC pipe + copy-back
            # hwdec) — rebuild the backend when the next file plays.
            self._backend_recreate_on_play = True
        if self._media_backend is not None:
            # Re-applying the base cache drops any adaptive ramp from
            # mid-playback stalls — restart it from the configured value.
            self._adaptive_cache_secs = 0
            self._media_backend.set_cache(self._config.iptv.cache_seconds)
            self._media_backend.set_live_pause_buffer(
                self._config.iptv.live_pause_buffer_seconds
                if self._manager.is_live_item(self._current_item) else 0)
            self._media_backend.set_cache_pause_wait(
                self._config.iptv.cache_seconds)
            if self._buffer_wait_target is not None:
                # A mid-wait settings change re-arms the hold at the new value.
                self._buffer_wait_target = float(self._config.iptv.cache_seconds)
            self._media_backend.set_hwdec(self._config.iptv.hwdec)
            self._media_backend.set_overscan(self._config.iptv.overscan_pct)
            self._media_backend.set_interpolation(self._config.iptv.interpolation)
            self._media_backend.set_audio_delay(self._config.iptv.audio_delay)
        if self._milkdrop is not None:
            self._milkdrop.set_preset(self._selected_preset())
        if self._backend is not None:
            # Preferred languages changed? Re-run selection on the live file.
            self._langs_applied_url = ""
            self._apply_preferred_languages()

    def shield_next_double_click(self) -> None:
        """Ignore double-clicks for one double-click interval: the info view
        (a child of this widget) just went away under the pointer because a
        click inside it started playback, and the second click of a
        double-click lands on the video instead. That is not a request for
        fullscreen."""
        self._dblclick_shield_until = (
            time.monotonic() + QApplication.doubleClickInterval() / 1000.0)

    def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802
        if time.monotonic() < getattr(self, "_dblclick_shield_until", 0.0):
            return
        self._toggle_fullscreen()

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._refit_controls()
        self._elide_now_playing()
        # Keep the overlays covering the video surface after resizes, and on
        # top of the native mpv/VLC window (raise_ — native HWND z-order).
        if self.error_overlay.isVisible():
            self.error_overlay.resize(self.surface.size())
            self.error_overlay.raise_()
        if self.loading_overlay.isVisible():
            self.loading_overlay.resize(self.surface.size())
            self.loading_overlay.raise_()
        if self.buffer_badge.isVisible():
            self._layout_buffer_badge()
            self.buffer_badge.raise_()

    def keyPressEvent(self, event) -> None:  # noqa: N802
        # Any key press in fullscreen reveals the controls briefly — except
        # in pure fullscreen, where the bar stays gone by design.
        if self.window().isFullScreen() and not self._pure_fullscreen:
            self._show_controls()
            self._hide_timer.start()
        k = event.key()
        if k == Qt.Key_Space:
            self._toggle_pause()
        elif k == Qt.Key_Left:
            self._skip(-self.SKIP_SECONDS)
        elif k == Qt.Key_Right:
            self._skip(self.SKIP_SECONDS)
        elif k == Qt.Key_F and event.modifiers() & Qt.ShiftModifier:
            self._toggle_pure()
        elif k == Qt.Key_F:
            self._toggle_fullscreen()
        elif k == Qt.Key_M:
            self._toggle_mute()
        elif k == Qt.Key_Up:
            # Volume nudge — key parity with the mini player (owner
            # 2026-11-18): both surfaces answer ↑/↓ with ±5 volume.
            self.vol.setValue(min(100, self.vol.value() + 5))
        elif k == Qt.Key_Down:
            self.vol.setValue(max(0, self.vol.value() - 5))
        elif k == Qt.Key_S:
            self.stop()
        elif k == Qt.Key_A:
            self._cycle_aspect()
        elif k == Qt.Key_J:
            if self._backend is not None:
                self._backend.cycle_subtitle_track()
        elif k == Qt.Key_NumberSign:
            if self._backend is not None:
                self._backend.cycle_audio_track()
        elif k in (Qt.Key_Plus, Qt.Key_Equal):
            # "+" nudges audio delay later; "=" shares the physical key on
            # US layouts (no shift) so it works without Shift too.
            self._nudge_audio_delay(self._AUDIO_DELAY_STEP)
        elif k == Qt.Key_Minus:
            self._nudge_audio_delay(-self._AUDIO_DELAY_STEP)
        elif k == Qt.Key_Escape and self.window().isFullScreen():
            if self._pure_fullscreen:
                self._set_pure_fullscreen(False)  # step back one layer
            else:
                self._set_fullscreen(False)
        else:
            super().keyPressEvent(event)

    def shutdown(self) -> None:
        if self._multiview_grid is not None:
            self._multiview_grid.shutdown()
        self._checkpoint_timer.stop()
        self._checkpoint_current()
        self._cancel_sleep_timer()
        if self._recorder is not None:
            self._recorder.shutdown()
        if self._compact:
            self._toggle_compact()
        if self._backend is not None:
            if self._backend is self._media_backend:
                self._media_backend = None  # destroyed below — no double stop
            self._backend.stop()
            self._backend.destroy()
            self._backend = None
        if self._media_backend is not None:
            # audio→MilkDrop path: play() creates the mpv media backend
            # FIRST, then hands _backend to Butterchurn — the idle mpv core
            # then survived shutdown undestroyed (exit-time crash noise
            # with a live libmpv handle; 2026-11-09 review). Mirror
            # force_stop_all_streams: tear the media backend down too.
            self._teardown_media_backend()
        self._playback_active = False
        self._set_window_media_title("")  # restore the static branding title


# ---------------------------------------------------------------------------
# OpenSubtitles search dialog
# ---------------------------------------------------------------------------

class _SubtitleSearchDialog(QDialog):
    """Search OpenSubtitles for the current video and load the chosen file.

    Local files are matched by movie hash first (exact), with the editable
    title query as fallback; network streams search by title only. Network
    I/O runs on worker threads; results arrive via Qt signals."""

    results_ready = Signal(object)        # list[dict] or Exception
    download_done = Signal(str, str, str) # (saved path, error, login warning)

    _LANGS = ["en", "es", "fr", "de", "it", "pt", "ro", "ru", "ar",
              "zh", "ja", "ko", "nl", "pl", "sv", "tr", "all"]

    def __init__(self, config: DeeptorrentConfig, file_path: str, query_hint: str,
                 on_loaded: Any = None, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._config = config
        self._file_path = file_path
        self._on_loaded = on_loaded
        self._results: List[dict] = []
        self.setWindowTitle(tr('Find Subtitles — OpenSubtitles'))
        self.setMinimumSize(520, 340)
        roomy(self)
        self.setStyleSheet(scale_qss(
            "QDialog { background-color: #05070c; color: #ffffff; }"
            "QLabel { color: #ffffff; }"
            "QLineEdit, QComboBox { background-color: #080b12; color: #ffffff; border: 1px solid #1a2a4a; padding: 3px 8px; border-radius: 3px; }"
            "QTableWidget { background-color: #080b12; color: #ffffff; gridline-color: #1a2a4a; border: 1px solid #1a2a4a; border-radius: 6px; }"
            "QPushButton { background-color: #0b1120; color: #ffffff; border: 1px solid #1a2a4a; padding: 3px 12px; border-radius: 3px; }"
            "QPushButton:hover { border-color: #2a7abf; color: #ffffff; }"
            "QLabel#hint { color: #ffffff; font-size: 17px; }")
        )
        self._build_ui(query_hint)
        self.results_ready.connect(self._on_results)
        self.download_done.connect(self._on_downloaded)

    def _build_ui(self, query_hint: str) -> None:
        layout = QVBoxLayout(self)

        top = QHBoxLayout()
        self.query = QLineEdit(query_hint)
        top.addWidget(self.query, 1)
        self.lang = QComboBox()
        self.lang.addItems(self._LANGS)
        # Default to the user's preferred subtitle language when configured.
        pref = (self._config.iptv.preferred_sub_lang or "").strip().lower()[:2]
        idx = self._LANGS.index(pref) if pref in self._LANGS else 0
        self.lang.setCurrentIndex(idx)
        top.addWidget(self.lang)
        self.search_btn = QPushButton(tr('Search'))
        self.search_btn.clicked.connect(self._search)
        top.addWidget(self.search_btn)
        layout.addLayout(top)

        if self._file_path:
            hint = _PlainLabel(tr('Local file — matched by hash first, title query as fallback.'))
        else:
            hint = _PlainLabel(tr('Network stream — title search only.'))
        hint.setObjectName("hint")
        layout.addWidget(hint)

        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels([tr('Release'), tr('Lang'), tr('Downloads'), tr('Rating')])
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.doubleClicked.connect(lambda _i: self._download_selected())
        layout.addWidget(self.table, 1)

        self.status = _PlainLabel("")
        self.status.setObjectName("hint")
        layout.addWidget(self.status)

        bottom = QHBoxLayout()
        self.dl_btn = QPushButton(tr('Download && Load'))
        self.dl_btn.clicked.connect(self._download_selected)
        bottom.addWidget(self.dl_btn)
        bottom.addStretch()
        close_btn = QPushButton(tr('Close'))
        close_btn.clicked.connect(self.reject)
        bottom.addWidget(close_btn)
        layout.addLayout(bottom)

        if not self._config.iptv.opensubtitles_api_key:
            self.status.setText(
                "No OpenSubtitles API key — add one in Settings → AI & API Keys → "
                "OpenSubtitles Key… (free consumer key at opensubtitles.com).")
            self.search_btn.setEnabled(False)
            self.dl_btn.setEnabled(False)

    # -- search ---------------------------------------------------------------
    def _search(self) -> None:
        from iptv.opensubtitles import OpenSubtitlesClient
        cfg = self._config.iptv
        client = OpenSubtitlesClient(cfg.opensubtitles_api_key,
                                     cfg.opensubtitles_username,
                                     cfg.opensubtitles_password)
        query = self.query.text().strip()
        languages = self.lang.currentText()
        file_path = self._file_path
        self.status.setText(tr('Searching…'))
        self.search_btn.setEnabled(False)

        def _work() -> None:
            try:
                self.results_ready.emit(client.search(
                    query=query, file_path=file_path, languages=languages))
            except Exception as exc:
                self.results_ready.emit(exc)

        threading.Thread(target=_work, daemon=True).start()

    def _on_results(self, results: object) -> None:
        self.search_btn.setEnabled(True)
        if isinstance(results, Exception):
            self.status.setText(str(results))
            return
        self._results = list(results)
        self.table.setRowCount(len(self._results))
        for r, e in enumerate(self._results):
            hi = " (HI)" if e.get("hearing_impaired") else ""
            self.table.setItem(r, 0, QTableWidgetItem(str(e.get("release", "")) + hi))
            self.table.setItem(r, 1, QTableWidgetItem(str(e.get("language", ""))))
            self.table.setItem(r, 2, QTableWidgetItem(str(e.get("downloads", 0))))
            self.table.setItem(r, 3, QTableWidgetItem(f"{e.get('rating', 0.0):.1f}"))
        self.status.setText(f"{len(self._results)} result(s) — double-click or Download & Load.")

    # -- download -------------------------------------------------------------
    def _download_selected(self) -> None:
        row = self.table.currentRow()
        if row < 0 or row >= len(self._results):
            self.status.setText(tr('Select a subtitle first.'))
            return
        entry = self._results[row]
        file_id = entry.get("file_id")
        if not file_id:
            return
        dest = self._dest_path(entry)
        from iptv.opensubtitles import OpenSubtitlesClient
        cfg = self._config.iptv
        client = OpenSubtitlesClient(cfg.opensubtitles_api_key,
                                     cfg.opensubtitles_username,
                                     cfg.opensubtitles_password)
        self.status.setText(tr('Downloading…'))
        self.dl_btn.setEnabled(False)

        def _work() -> None:
            try:
                path = client.download(int(file_id), dest)
                warning = client.login_warning.message if client.login_warning else ""
                self.download_done.emit(path, "", warning)
            except Exception as exc:
                warning = client.login_warning.message if client.login_warning else ""
                self.download_done.emit("", str(exc), warning)

        threading.Thread(target=_work, daemon=True).start()

    def _dest_path(self, entry: dict) -> str:
        from iptv.opensubtitles import subtitle_dest_path
        return subtitle_dest_path(self._file_path, self.query.text(),
                                  entry.get("language", ""))

    def _on_downloaded(self, path: str, error: str, login_warning: str = "") -> None:
        self.dl_btn.setEnabled(True)
        if error:
            self.status.setText(
                f"{login_warning} {error}".strip() if login_warning else error)
            return
        if self._on_loaded is not None:
            self._on_loaded(path)
        loaded = f"Loaded: {os.path.basename(path)}"
        if login_warning:
            # Keep the dialog open so the non-fatal account problem is visible;
            # the subtitle itself has still loaded using key-only mode.
            self.status.setText(f"{loaded}. Warning: {login_warning}")
            return
        self.status.setText(loaded)
        self.accept()


def _fmt_time(s: float) -> str:
    if s <= 0:
        return "00:00"
    s = int(s)
    h, r = divmod(s, 3600)
    m, s = divmod(r, 60)
    return f"{h:02d}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


# ---------------------------------------------------------------------------
# Content grid (icon mode) + list view, stacked
# ---------------------------------------------------------------------------

_PLACEHOLDER_CACHE: "OrderedDict[str, QPixmap]" = OrderedDict()
_TILE_SIZE = QSize(240, 320)
# A 240x320 pixmap costs ~308 KB of RAM, and every decorated tile holds one:
# per-name initials for a 16k-entry section would be ~335 MB. So icons only
# exist for tiles near the viewport (see ContentGrid._release_far_icons) and
# both caches are bounded.
_MAX_PLACEHOLDERS = 400
_MAX_CACHED_PIXMAPS = 800
_NEUTRAL: Optional[QPixmap] = None
_ROW_ROLE = Qt.UserRole + 1
_EPG_ROLE = Qt.UserRole + 2  # per-tile "now playing" text (live channels)
_TITLE2_ROLE = Qt.UserRole + 3  # dim second line: canonical/translated title
_ADDRESS_ROLE = Qt.UserRole + 4  # dim line under the poster: folder or URL

# Stream check verdicts (iptv.health) on the tiles and rows. These say the
# entry itself does not work — "✗ Hide dead" leaves them out and a tile
# shows them dimmed with a mark. A server error or a connection limit is
# usually about the moment, not the channel: those stay on show untouched.
_DEAD_STATUSES = frozenset({
    iptv_health.DEAD, iptv_health.MISSING, iptv_health.BLOCKED,
    iptv_health.EMPTY, iptv_health.AUTH})
_HEALTH_COL = 3                   # the list view's Status column
# A session refusal in a backend error: the provider would not let this
# ADDRESS in (credentials or token expired, a moved server). The playlist
# refreshed once usually carries a working address — see
# PlayerWidget._show_error and IPTVTab._refresh_source_for. The code counts
# only as the STATUS of an answer ("HTTP 403", "Server returned 401",
# "403 Forbidden") — never as a number that merely sits in an address the
# message quotes ("…/403.ts", ":8080/401/…"), which says nothing about a
# session. (``msg_lower`` is what is searched.)
_SESSION_ERROR_RE = re.compile(
    r"\b(?:server returned|http(?: error)?|status|error|code)\s*[:=]?\s*(401|403|407|458)\b"
    r"|\b(401|403|407|458)\s+(?:unauthorized|forbidden|proxy)")


def _is_picture_address(url: str) -> bool:
    """What the “Logo…” box accepts: an http(s) address with a host, and no
    whitespace inside. Nothing else — the tiles load logos over the network
    (a picture on this computer would never reach them), and no other scheme
    belongs in a lineup."""
    url = (url or "").strip()
    if not url or any(ch.isspace() for ch in url):
        return False
    if not url.lower().startswith(("http://", "https://")):
        return False
    from urllib.parse import urlsplit
    try:
        return bool(urlsplit(url).hostname)
    except ValueError:
        return False
_STATUS_SHORT = {
    "ok": "OK", "empty": "No data", "blocked": "Blocked", "auth": "Denied",
    "limit": "Busy", "missing": "Gone", "http": "Error", "dead": "Dead",
}


def _health_text(row: Optional[dict]) -> str:
    """The Status column's text for one verdict ("—" = not checked)."""
    if not row:
        return ""
    status = str(row.get("status") or "")
    if status in (iptv_health.OK, iptv_health.DEAD, iptv_health.EMPTY,
                  iptv_health.BLOCKED, iptv_health.AUTH, iptv_health.MISSING):
        return _STATUS_SHORT.get(status, status)
    if status == iptv_health.LIMIT:
        return _STATUS_SHORT["limit"]
    if status == iptv_health.HTTP:
        http = row.get("http")
        return f"Error {http}" if http else _STATUS_SHORT["http"]
    return ""

# Tiles fetched ahead of/behind the viewport so scrolling rarely shows a
# placeholder, and the ceiling on outstanding prefetch downloads that keeps a
# fast scroll from starving the tiles actually on screen. 120 (was 250) per
# the 2026-11-22 comfort rework — owner: comfort beats raw fill speed.
_PREFETCH_TILES = 120
_MAX_PENDING_ARTWORK = 800
# Icons are dropped this far outside the prefetch window (hysteresis: tiles
# aren't cleared the moment they leave it, so a small scroll doesn't churn).
_RELEASE_MARGIN = 120
# Pixmap decodes per event-loop turn (~1.5 ms each).
_DECODE_BATCH = 12
# Grid rows built per event-loop turn in set_items. Building 74k QListWidget
# rows in one synchronous loop froze the GUI for 1-3 s (measured 2026-11-22
# on the 74,761-entry xxx.m3u); ~1000 rows ≈ 20-40 ms per turn keeps the UI
# responsive while the viewport fills from the very first batch. Sections
# smaller than one batch populate fully and synchronously (tests rely on it).
_POPULATE_BATCH = 1000


def _neutral_pixmap() -> QPixmap:
    """The shared 'nothing loaded here' tile — one instance for the whole app."""
    global _NEUTRAL
    if _NEUTRAL is None:
        pm = QPixmap(_TILE_SIZE)
        pm.fill(QColor(12, 14, 22))
        _NEUTRAL = pm
    return _NEUTRAL


def _initials(name: str) -> str:
    """Up to 3 characters standing in for a channel name ("BBC News HD" -> BBC)."""
    words = [w for w in re.findall(r"[0-9A-Za-z]+", name or "")
             if w.upper() not in ("HD", "FHD", "UHD", "SD", "4K", "TV", "VIP")]
    if not words:
        words = re.findall(r"[0-9A-Za-z]+", name or "")
    if not words:
        return ""
    if len(words) == 1:
        return words[0][:3].upper()
    return "".join(w[0] for w in words[:3]).upper()


def _placeholder_pixmap(name: str = "") -> QPixmap:
    """Tile used until (or instead of) a real logo.

    A flat grey box reads as "broken", so channels without artwork get their
    initials on a colour derived from the name — distinct per channel and
    stable across restarts."""
    text = _initials(_paint_text(name))     # a provider string, on the GUI thread
    pm = _PLACEHOLDER_CACHE.get(text)
    if pm is not None:
        _PLACEHOLDER_CACHE.move_to_end(text)
        return pm
    pm = QPixmap(_TILE_SIZE)
    hue = (zlib.crc32(text.encode("utf-8")) % 360) if text else 210
    pm.fill(QColor.fromHsv(hue, 70, 95))
    if text:
        painter = QPainter(pm)
        painter.setRenderHint(QPainter.Antialiasing)
        font = painter.font()
        font.setBold(True)
        font.setPointSize(60 if len(text) < 3 else 44)
        painter.setFont(font)
        painter.setPen(QColor(232, 236, 244))
        painter.drawText(pm.rect(), Qt.AlignCenter, text)
        painter.end()
    _PLACEHOLDER_CACHE[text] = pm
    while len(_PLACEHOLDER_CACHE) > _MAX_PLACEHOLDERS:
        _PLACEHOLDER_CACHE.popitem(last=False)
    return pm


# ---------------------------------------------------------------------------
# Poster delegate — paints the artwork, title, and Select/Play buttons that
# overlay the top of every tile. Select highlights when the tile is selected;
# Play triggers activation. Both are hit-tested in ContentGrid.mousePressEvent.
# ---------------------------------------------------------------------------

_BTN_MARGIN = 6
_BTN_GAP = 6
_TEXT_LINES = 2


class PosterDelegate(QStyledItemDelegate):
    """Custom icon-mode painter with overlaid Select/Play buttons."""

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)

    # -- geometry helpers (shared with ContentGrid for hit-testing) ----------
    @staticmethod
    def tile_layout(rect: QRect, icon_sz: QSize) -> tuple:
        """(icon_rect, text_rect) within an item ``rect`` for icon ``icon_sz``."""
        icon_rect = QRect(rect.left(), rect.top(),
                          min(icon_sz.width(), rect.width()), icon_sz.height())
        text_rect = QRect(rect.left(), icon_rect.bottom() + 2,
                          rect.width(), rect.height() - icon_rect.height() - 2)
        return icon_rect, text_rect

    @staticmethod
    def button_rects(icon_rect: QRect) -> tuple:
        """(select_rect, play_rect) overlaid at the top of the poster."""
        btn_h = max(20, min(30, icon_rect.height() // 6))
        w = (icon_rect.width() - 2 * _BTN_MARGIN - _BTN_GAP) // 2
        if w < 24:
            # Very narrow tiles: stack the two buttons vertically instead.
            w = icon_rect.width() - 2 * _BTN_MARGIN
            y = icon_rect.top() + _BTN_MARGIN
            select = QRect(icon_rect.left() + _BTN_MARGIN, y, w, btn_h)
            play = QRect(icon_rect.left() + _BTN_MARGIN,
                         select.bottom() + _BTN_GAP, w, btn_h)
            return select, play
        y = icon_rect.top() + _BTN_MARGIN
        select = QRect(icon_rect.left() + _BTN_MARGIN, y, w, btn_h)
        play = QRect(select.right() + _BTN_GAP, y, w, btn_h)
        return select, play

    def sizeHint(self, option, index) -> QSize:  # noqa: N802
        icon_sz = option.decorationSize
        fm = QFontMetrics(option.font)
        lines = _TEXT_LINES + (1 if index.data(_ADDRESS_ROLE) else 0)
        text_h = fm.height() * lines + 4
        return QSize(icon_sz.width(), icon_sz.height() + text_h)

    # -- painting -----------------------------------------------------------
    def paint(self, painter: QPainter, option, index) -> None:  # noqa: N802
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing, True)
        rect = option.rect
        icon_sz = option.decorationSize
        icon_rect, text_rect = self.tile_layout(rect, icon_sz)

        selected = bool(option.state & QStyle.State_Selected)
        hovered = bool(option.state & QStyle.State_MouseOver)

        # Selection background behind the whole tile.
        if selected:
            painter.fillRect(rect, QColor(42, 122, 191, 60))
        elif hovered:
            painter.fillRect(rect, QColor(255, 255, 255, 18))

        # Poster / logo artwork, aspect-kept and centred in the icon rect.
        icon = index.data(Qt.DecorationRole)
        if icon is not None and not icon.isNull():
            mode = QIcon.Selected if selected else QIcon.Normal
            icon.paint(painter, icon_rect, Qt.AlignCenter, mode, QIcon.Off)
        else:
            painter.fillRect(icon_rect, QColor(12, 14, 22))
            painter.setPen(QColor(120, 130, 150))
            painter.drawText(icon_rect, Qt.AlignCenter, "—")

        # Title text (wrapped, clipped to the text area). Tiles with a second
        # line — live EPG "now playing" OR the canonical/translated title of a
        # matched VOD entry — get a fixed two-line layout instead: name on
        # line 1, the second line dimmed — one line each, elided. A tile with
        # an address (all of them) adds a third dim line under the poster:
        # the folder for a local file, the URL for a remote one (owner request
        # 2026-12-30) — the middle line stays for EPG/title2 when there is one.
        text = index.data(Qt.DisplayRole) or ""
        epg = index.data(_EPG_ROLE) or ""
        title2 = index.data(_TITLE2_ROLE) or ""
        addr = index.data(_ADDRESS_ROLE) or ""
        # Selected titles follow the app-wide text theme; unselected stays the
        # deliberate dim grey (painted secondary, like the EPG line below).
        # A tile whose stream the last check found dead is dimmer still and
        # carries a mark — looked up for the tiles being PAINTED only, so a
        # 78k-row section costs nothing extra.
        dead = self._is_dead(index)
        painter.setPen(text_color() if selected
                       else QColor(128, 138, 150) if dead
                       else QColor(200, 211, 224))
        if epg or title2 or addr:
            fm = QFontMetrics(option.font)
            line_h = fm.height()
            title_rect = QRect(text_rect.left(), text_rect.top(),
                               text_rect.width(), line_h)
            mid_rect = QRect(text_rect.left(), title_rect.bottom() + 2,
                             text_rect.width(), line_h)
            addr_rect = QRect(text_rect.left(), mid_rect.bottom() + 2,
                              text_rect.width(), line_h)
            painter.drawText(title_rect, Qt.AlignHCenter | Qt.AlignTop,
                             fm.elidedText(text, Qt.ElideRight, text_rect.width()))
            painter.setPen(QColor(138, 154, 176))
            if epg or title2:
                painter.drawText(mid_rect, Qt.AlignHCenter | Qt.AlignTop,
                                 fm.elidedText(epg or title2, Qt.ElideRight, text_rect.width()))
            if addr:
                # The address is the dimmest line: smaller than the name, and
                # never louder than the secondary line above it.
                f = QFont(option.font)
                f.setPointSizeF(max(1.0, f.pointSizeF() * 0.85))
                painter.setFont(f)
                painter.setPen(QColor(112, 125, 145))
                painter.drawText(addr_rect, Qt.AlignHCenter | Qt.AlignTop,
                                 QFontMetrics(f).elidedText(addr, Qt.ElideRight, text_rect.width()))
        else:
            painter.drawText(text_rect,
                             Qt.AlignTop | Qt.AlignHCenter | Qt.TextWordWrap, text)

        # Overlay buttons — always visible so a single click on Play starts
        # playback without first having to select the tile.
        playing = self._is_playing(index)
        loading = self._is_loading(index)
        self._paint_buttons(painter, icon_rect, selected, hovered, playing,
                            loading)
        if dead:
            self._paint_dead_mark(painter, icon_rect)
        painter.restore()

    def _is_dead(self, index) -> bool:
        """True when the last stream check found this entry's stream dead."""
        grid = self.parent()
        it = index.data(Qt.UserRole)
        if grid is None or it is None:
            return False
        try:
            row = grid._manager.item_health(it)
        except Exception:
            return False
        return bool(row) and row.get("status") in _DEAD_STATUSES

    @staticmethod
    def _paint_dead_mark(painter: QPainter, icon_rect: QRect) -> None:
        """A small red ✗ in the poster's bottom corner."""
        d = max(14, min(22, icon_rect.height() // 12))
        r = QRect(icon_rect.right() - d - 5, icon_rect.bottom() - d - 5, d, d)
        painter.setPen(QPen(QColor(0, 0, 0, 120), 1))
        painter.setBrush(QColor(176, 46, 46, 225))
        painter.drawEllipse(r)
        painter.setPen(QColor(255, 255, 255))
        f = painter.font()
        f.setBold(True)
        f.setPointSize(max(8, d // 2))
        painter.setFont(f)
        painter.drawText(r, Qt.AlignCenter, "✗")

    def _is_playing(self, index) -> bool:
        """True if the item at ``index`` is the one currently playing."""
        grid = self.parent()
        if grid is not None:
            it = index.data(Qt.UserRole)
            return it is not None and id(it) == getattr(grid, "_playing_id", None)
        return False

    def _is_loading(self, index) -> bool:
        """True if the item at ``index`` is currently loading (stream opening)."""
        grid = self.parent()
        if grid is not None:
            it = index.data(Qt.UserRole)
            return it is not None and id(it) == getattr(grid, "_loading_id", None)
        return False

    def _paint_buttons(self, painter: QPainter, icon_rect: QRect,
                       selected: bool, hovered: bool, playing: bool,
                       loading: bool = False) -> None:
        select_rect, play_rect = self.button_rects(icon_rect)
        # Select: filled accent when selected, otherwise a translucent chip that
        # becomes opaque on hover. Hover always brightens it.
        if selected:
            bg = QColor(42, 122, 191, 255 if hovered else 220)
            self._round_rect(painter, select_rect, bg, QColor(255, 255, 255),
                             "Select")
        else:
            bg = QColor(5, 7, 12, 220 if hovered else 160)
            self._round_rect(painter, select_rect, bg, text_color(),
                             "Select")
        # Play button states (priority: loading > playing > hover > normal):
        #   loading  → pulsing orange/white with "Loading…" or "Retry 2/5" text
        #   playing  → solid orange with "▶ Playing"
        #   hovered  → accent blue with "▶ Play"
        #   normal   → dark translucent chip with "▶ Play"
        if loading:
            grid = self.parent()
            pulse = getattr(grid, "_pulse_on", False) if grid is not None else False
            retries = getattr(grid, "_retry_count", 0) if grid is not None else 0
            max_retries = getattr(grid, "_MAX_RETRIES", 5) if grid is not None else 5
            if pulse:
                bg = QColor(230, 126, 34, 255)
                fg = QColor(255, 255, 255)
            else:
                bg = QColor(230, 126, 34, 140)
                fg = QColor(255, 235, 200)
            if retries > 0:
                label = f"⟳ Retry {retries}/{max_retries}"
            else:
                label = "⟳ Loading…"
            self._round_rect(painter, play_rect, bg, fg, label)
        elif playing:
            bg = QColor(230, 126, 34, 240 if hovered else 210)
            self._round_rect(painter, play_rect, bg, QColor(255, 255, 255),
                             "▶ Playing")
        elif hovered:
            self._round_rect(painter, play_rect, QColor(42, 122, 191, 240),
                             QColor(255, 255, 255), "▶ Play")
        else:
            bg = QColor(5, 7, 12, 200 if selected else 160)
            self._round_rect(painter, play_rect, bg, text_color(),
                             "▶ Play")

    @staticmethod
    def _round_rect(painter: QPainter, r: QRect, bg: QColor,
                    fg: QColor, label: str) -> None:
        painter.setPen(QPen(QColor(0, 0, 0, 90), 1))
        painter.setBrush(bg)
        painter.drawRoundedRect(r, 5, 5)
        painter.setPen(fg)
        f = painter.font()
        f.setBold(True)
        f.setPointSize(max(8, r.height() // 3))
        painter.setFont(f)
        painter.drawText(r, Qt.AlignCenter, label)


class ContentGrid(QListWidget):
    """Virtualized icon-mode grid with lazy artwork loading.

    Artwork is only fetched for items currently visible in the viewport
    (plus a small prefetch margin), so a 50k-entry section never queues
    50k image downloads. Several items can share one logo URL — the
    pending map is URL -> list of items so all of them get updated."""

    itemActivated = Signal(object)  # double click / context Play -> play it
    itemSelected = Signal(object)   # single click -> show the info panel
    download_requested = Signal(object)  # context Download -> VOD download
    favorite_toggled = Signal(object)    # context Favorites -> the tab re-checks its view rules
    # (built, total) rows while a chunked set_items populates — feeds the
    # tab's "Building grid i/N" progress stage.
    grid_progress = Signal(int, int)
    sig_artwork = Signal(str, object)  # (url, path) — marshals worker -> GUI
    sig_artwork_failed = Signal(str)   # (url) — fetch gave up, worker -> GUI
    sig_logo = Signal(object, str)     # (item, url) — async channel-logo result

    def __init__(self, manager: IPTVManager, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._manager = manager
        self._matrix_provider: Any = None  # set by the tab — poster menu slots
        self.setViewMode(QListWidget.IconMode)
        # Tile size is recomputed from the viewport (dynamic 3–9 columns, 3
        # rows visible) — see _recompute_tile_size. Start from a sane default
        # so sizeHint is valid before the first resize.
        self._tile_size = QSize(240, 320)
        self.setIconSize(self._tile_size)
        self.setResizeMode(QListWidget.Adjust)
        self.setMovement(QListWidget.Static)
        self.setUniformItemSizes(True)
        self.setWordWrap(True)
        self.setTextElideMode(Qt.ElideRight)
        self.setSpacing(8)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        # Custom delegate paints the poster + overlaid Select/Play buttons.
        self.setItemDelegate(PosterDelegate(self))
        # Hover tracking drives the button overlay (State_MouseOver in paint).
        self.setMouseTracking(True)
        self.viewport().setMouseTracking(True)
        self.itemDoubleClicked.connect(self._on_activate)
        self.itemClicked.connect(self._on_select)
        self.sig_artwork.connect(self._apply_artwork)
        self.sig_artwork_failed.connect(lambda u: self._on_artwork_failed(u))
        self.sig_logo.connect(self._apply_logo)
        self.verticalScrollBar().valueChanged.connect(lambda _v: self._scan_timer.start())
        self._items: List[Any] = []
        self._playing_id: Optional[int] = None  # id(item) currently playing
        self._artwork_requests: Dict[str, List[QListWidgetItem]] = {}
        self._requested_urls: set = set()
        # Loaded artwork, kept per URL: hundreds of channels share a single
        # logo URL (58 for one logo in a typical playlist), and tiles that
        # scroll in after the fetch completed must still get the icon.
        self._pixmaps: "OrderedDict[str, QPixmap]" = OrderedDict()
        self._decorated: set = set()  # rows currently holding a real/initials icon
        self._failed_urls: set = set()       # gave up — don't re-queue
        self._fail_counts: Dict[str, int] = {}  # url -> consecutive failures
        self._logo_pending: Dict[int, List[QListWidgetItem]] = {}  # id(item) -> tiles
        self._logo_tried: set = set()        # id(item) -> artwork lookup attempted
        self._tiles_by_item: Dict[int, QListWidgetItem] = {}
        # Chunked row population: a 74k-row synchronous build froze the GUI
        # for seconds (see _POPULATE_BATCH). The timer drains the remainder
        # one batch per event-loop turn.
        self._populate_timer = QTimer(self)
        self._populate_timer.setInterval(0)
        self._populate_timer.timeout.connect(self._populate_step)
        self._populate_pos = 0
        self._populate_total = 0
        # Scrolling fires continuously; coalesce the (wider) prefetch scans.
        self._scan_timer = QTimer(self)
        self._scan_timer.setSingleShot(True)
        self._scan_timer.setInterval(60)
        self._scan_timer.timeout.connect(self._load_visible_artwork)
        # Resizing fires in bursts (window drags, and a viewport that changes
        # when the scrollbar appears). One deferred scan per burst instead of
        # one per Resize event — each scan is a full visible-window pass.
        self._resize_scan_timer = QTimer(self)
        self._resize_scan_timer.setSingleShot(True)
        self._resize_scan_timer.setInterval(0)
        self._resize_scan_timer.timeout.connect(self._load_visible_artwork)
        # Pixmap decoding is spread over event-loop turns (see _apply_artwork).
        self._decode_queue: deque = deque()
        self._decode_timer = QTimer(self)
        self._decode_timer.setInterval(0)
        self._decode_timer.timeout.connect(self._decode_step)
        # Live-tile "now playing" line: refreshed for visible tiles every
        # minute (programmes roll over as time passes even if nothing else
        # changes).
        self._epg_timer = QTimer(self)
        self._epg_timer.setInterval(60_000)
        self._epg_timer.timeout.connect(lambda: self._update_epg_tiles(full=True))
        self._epg_timer.start()
        # Loading pulse: repaints the loading tile's Play button so it blinks
        # orange/white while the stream is being opened.
        self._loading_id: Optional[int] = None
        self._pulse_on = False
        self._pulse_timer = QTimer(self)
        self._pulse_timer.setInterval(500)
        self._pulse_timer.timeout.connect(self._pulse_step)
        # Retry count is pushed here by IPTVTab (via sig_retry) so the
        # PosterDelegate can show "Retry 2/5" on the tile's Play button.
        self._retry_count = 0
        self._MAX_RETRIES = 5

    def set_items(self, items: List[Any]) -> None:
        """Reset the grid to ``items``, building rows in event-loop batches.

        The first batch (≥ the viewport) is built synchronously so the grid
        is never blank; the rest drains via a 0-ms timer so a 74k-entry
        section never freezes the UI thread (owner directive 2026-11-22:
        comfort beats speed). Sections of ≤ _POPULATE_BATCH rows complete in
        this call — tests rely on that.

        The whole-section artwork sweep is GONE (2026-11-22): lookups fire
        only for the visible window + prefetch margin (_load_visible_artwork)
        and for tiles the user opens in the detail panel. A 74k-entry
        logo-less section used to enqueue every entry at 5 lookups/s — a
        ~4-hour background churn (network + SQLite) after every view switch,
        hammering providers that can never match these titles anyway.
        """
        self._items = items
        # Source lookup for the per-tile address line: resolved ONCE here,
        # not once per row (a 74k-entry section must not scan the source
        # list 74k times). A Mock manager (tests) has no real list.
        sources = getattr(self._manager, "sources", None)
        self._sources_by_id = ({s.id: s for s in sources}
                               if isinstance(sources, (list, tuple)) else {})
        self._populate_timer.stop()
        self._decode_timer.stop()
        self._decode_queue.clear()
        self._artwork_requests.clear()
        self._requested_urls.clear()
        self._pixmaps.clear()
        self._failed_urls.clear()
        self._fail_counts.clear()
        self._logo_pending.clear()
        self._logo_tried.clear()
        self._tiles_by_item.clear()
        self._decorated.clear()
        self.clear()
        self.scrollToTop()
        self._populate_pos = 0
        self._populate_total = len(items)
        self.grid_progress.emit(0, self._populate_total)
        if items:
            self._populate_step()  # first batch right now — viewport fills at once
            if self._populate_pos < self._populate_total:
                self._populate_timer.start()
        # Item geometry isn't valid until the layout pass after the widget is
        # shown — defer slightly so the first visible batch loads immediately.
        QTimer.singleShot(80, self._load_visible_artwork)

    def _populate_step(self) -> None:
        """Build the next _POPULATE_BATCH rows (one event-loop turn)."""
        end = min(self._populate_pos + _POPULATE_BATCH, self._populate_total)
        neutral = QIcon(_neutral_pixmap())
        items = self._items
        for row in range(self._populate_pos, end):
            it = items[row]
            name = getattr(it, "name", "") or getattr(it, "display_name", "")
            li = QListWidgetItem(_paint_text(name))
            # Shared placeholder: a per-name one here would cost ~300 MB on a
            # 16k-entry section. Real icons are attached near the viewport.
            li.setIcon(neutral)
            li.setData(Qt.UserRole, it)
            # The name elides to one line on tiles that show an address —
            # the full name survives in the tooltip.
            li.setToolTip(_paint_text(name))
            li.setData(_ROW_ROLE, row)  # QListWidget.row() is a linear scan
            self.addItem(li)
            self._tiles_by_item[id(it)] = li
            # Dim second line when a canonical/translated title is known
            # (manual Identify match, AI translation, or provider metadata).
            t2 = (getattr(it, "display_title", "")
                  or getattr(it, "original_title", ""))
            if t2:
                li.setData(_TITLE2_ROLE, _paint_text(t2))
            # Where the entry comes from, under the poster (owner request
            # 2026-12-30): the folder for a local file, the URL for a remote
            # one — an Xtream login masked.
            src = self._sources_by_id.get(self._manager.source_id_of(it))
            addr = item_address(it, src)
            if addr:
                li.setData(_ADDRESS_ROLE, _paint_text(addr))
        self._populate_pos = end
        self.grid_progress.emit(end, self._populate_total)
        if end >= self._populate_total:
            self._populate_timer.stop()
            # Rows the visible scan was waiting for now exist.
            self._load_visible_artwork()

    def set_tile_title2(self, item: Any, text: str) -> None:
        """Live-update a tile's dim second line (Identify/translate result)."""
        li = self._tiles_by_item.get(id(item))
        if li is None:
            return
        li.setData(_TITLE2_ROLE, _paint_text(text))
        self.viewport().update()

    def is_populating(self) -> bool:
        """True while the chunked row build is still draining."""
        return self._populate_timer.isActive()

    def reset_artwork_state(self) -> None:
        """Forget every in-memory artwork memo after an external cache clear.

        Without this the grid keeps serving pixmaps decoded from files that no
        longer exist, and its "already tried" sets stop tiles from ever
        re-resolving. Items keep their artwork URLs (still valid — they just
        re-download); artwork-less tiles re-resolve via the visible window.
        The chunked populate keeps DRAINING (review LOW finding, 2026-11-22):
        stopping it here would leave the tail rows unbuilt until the next
        set_items — clearing icons does not need to cancel row creation."""
        self._decode_timer.stop()
        self._decode_queue.clear()
        self._artwork_requests.clear()
        self._requested_urls.clear()
        self._pixmaps.clear()
        self._failed_urls.clear()
        self._fail_counts.clear()
        self._logo_pending.clear()
        self._logo_tried.clear()
        self._decorated.clear()
        neutral = QIcon(_neutral_pixmap())
        for row in range(self.count()):
            li = self.item(row)
            if li is not None:
                li.setIcon(neutral)
        QTimer.singleShot(0, self._load_visible_artwork)

    def set_playing_item(self, item: Any) -> None:
        """Mark ``item`` as the one currently playing so its Play button turns
        orange. Repaints the old + new tiles. Also stops the loading pulse —
        playback has started (or failed), the blink is no longer needed."""
        self.set_loading_item(None)
        old_id = self._playing_id
        new_id = id(item) if item is not None else None
        if old_id == new_id:
            return
        self._playing_id = new_id
        # Repaint the tile that was playing (revert to normal) and the new one.
        for tid in (old_id, new_id):
            if tid is None:
                continue
            li = self._tiles_by_item.get(tid)
            if li is not None:
                self.update(self.indexFromItem(li))

    def set_loading_item(self, item: Any) -> None:
        """Mark ``item`` as loading — its Play button pulses orange/white so
        the user sees the tile is active while the stream opens. Pass None to
        stop the pulse (playback started, errored, or was cancelled)."""
        new_id = id(item) if item is not None else None
        old_id = self._loading_id
        if new_id == old_id:
            return
        self._loading_id = new_id
        if new_id is not None:
            self._pulse_on = True
            self._pulse_timer.start()
        else:
            self._pulse_timer.stop()
            self._pulse_on = False
            self._retry_count = 0  # reset for next item
        # Repaint old + new tiles.
        for tid in (old_id, new_id):
            if tid is None:
                continue
            li = self._tiles_by_item.get(tid)
            if li is not None:
                self.update(self.indexFromItem(li))

    def set_retry_count(self, attempt: int, max_retries: int) -> None:
        """Update the retry count shown on the loading tile's Play button
        (e.g. ``Retry 2/5``). Repaints the loading tile so the new count is
        visible immediately, not on the next pulse tick."""
        self._retry_count = attempt
        self._MAX_RETRIES = max_retries
        if self._loading_id is not None:
            li = self._tiles_by_item.get(self._loading_id)
            if li is not None:
                self.update(self.indexFromItem(li))

    def _pulse_step(self) -> None:
        """Toggle the pulse state and repaint the loading tile."""
        if self._loading_id is None:
            self._pulse_timer.stop()
            return
        self._pulse_on = not self._pulse_on
        li = self._tiles_by_item.get(self._loading_id)
        if li is not None:
            self.update(self.indexFromItem(li))

    # -- artwork resolution (visible-window driven since the 2026-11-22
    #    comfort rework — the whole-section background sweep is retired) ----
    def _resolve_missing_artwork(self, li: QListWidgetItem,
                                 framegrab: bool = False) -> bool:
        """Kick off the artwork lookup for one artwork-less tile.

        Returns True when a lookup was actually started. Called only for
        tiles in/near the viewport or opened in the detail panel.

        ``framegrab`` enables the FFmpeg last resort and is only ever set for
        tiles on screen: it opens a video connection to the user's provider,
        so bulk paths (tens of thousands of entries) must not."""
        it = li.data(Qt.UserRole)
        if it is None:
            return False
        if getattr(it, "logo", "") or getattr(it, "poster", ""):
            return False  # artwork arrived from somewhere else meanwhile
        if id(it) in self._logo_pending:
            self._logo_pending[id(it)].append(li)
            return False
        if id(it) in self._logo_tried:
            return False
        self._logo_tried.add(id(it))
        self._logo_pending[id(it)] = [li]
        # Channels resolve against the local iptv-org index; movies/series go
        # out to TMDb/TVmaze. Both run off the GUI thread.
        if isinstance(it, Channel):
            self._manager.resolve_channel_logo_async(it, self._on_logo_resolved)
        else:
            self._manager.resolve_poster_async(it, self._on_logo_resolved,
                                               allow_framegrab=framegrab)
        return True

    def apply_external_artwork(self, item: Any, url: str) -> None:
        """Artwork discovered outside the grid (detail-panel metadata).

        Without this the tile keeps its placeholder until the section is
        rebuilt, even though clicking the entry just found its poster."""
        li = self._tiles_by_item.get(id(item))
        if li is None or not url or url in self._failed_urls:
            return
        self._logo_tried.add(id(item))
        self._logo_pending.setdefault(id(item), []).append(li)
        self._apply_logo(item, url)

    def reset_tile_artwork(self, item: Any) -> None:
        """Drop a tile's matched icon (cleared manual match) and make the
        item eligible for auto-resolution again."""
        li = self._tiles_by_item.get(id(item))
        if li is not None:
            li.setIcon(QIcon(_neutral_pixmap()))
            row = li.data(_ROW_ROLE)
            if row is not None:
                self._decorated.discard(row)
        self._logo_tried.discard(id(item))
        self._logo_pending.pop(id(item), None)
        self.viewport().update()

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        # Geometry is only valid once visible — size the tiles then load artwork.
        # The synchronous pass handles the common case; the deferred pass catches
        # the post-layout geometry (a child widget's viewport can still be empty
        # when showEvent first fires inside a not-yet-laid-out parent).
        self._recompute_tile_size()
        QTimer.singleShot(0, self._recompute_tile_size)
        QTimer.singleShot(0, self._load_visible_artwork)

    # -- dynamic tile sizing -------------------------------------------------
    # Column count adapts to the viewport: how many ~240px (native poster
    # width) tiles fit, clamped to [3, 9]. Below 3 the tiles get uselessly
    # wide; above 9 they get uselessly small (and the artwork detail is lost).
    _MIN_COLS = 3
    _MAX_COLS = 9
    _IDEAL_TILE_W = _TILE_SIZE.width()
    # QListWidget needs a few px beyond N*(w+spacing)+spacing to pack the
    # Nth column — a zero-slack exact fill drops the last column at exact
    # boundaries (measured: 4 computed, 3 packed at ~1200px). The slack
    # leaves an invisible ≤12px right-edge gap instead.
    _PACK_SLACK = 12
    _TARGET_ROWS = 3

    def _pack_slack(self) -> int:
        """Width QListWidget may need beyond N*(w+spacing)+spacing to pack the
        Nth column: the constant above, or the vertical scrollbar's extent
        plus the same 2 px margin — whichever is larger.

        The scrollbar takes its extent out of the viewport the moment it
        appears. With a slack smaller than that extent, tiles sized while it
        is hidden are too wide once it shows: Qt drops the last column, the
        extra row makes the scrollbar necessary, the resize handler sizes
        narrower tiles, they fit in fewer rows, the scrollbar hides, the wide
        tiles come back… A 7-row grid flipped ~1,900 times in 4 s with the
        platform-default 17 px scrollbar (measured 2026-12-12). The shipped
        app never hit that — its stylesheet scrollbar is 10 px, under the
        12 px slack — so the tiles there stay exactly as they were; this only
        keeps the grid stable on a scrollbar wider than the constant."""
        extent = self.style().pixelMetric(
            QStyle.PM_ScrollBarExtent, None, self.verticalScrollBar())
        return max(self._PACK_SLACK, int(extent) + 2)

    def _recompute_tile_size(self) -> None:
        """Fit posters to the viewport: a dynamic column count (3–9) fills
        the width exactly, 3 rows stay always visible, and tiles stretch to
        whatever space that leaves — no right-edge or bottom gap. Posters
        shrink when the window shrinks; floors keep them usable.

        icon_w is the exact fill width for the chosen column count minus a
        small pack slack, so QListWidget packs exactly that many columns.
        When the viewport is short, icon_h is capped and the portrait poster
        is centred inside the wider tile (the delegate paints it aspect-kept
        with AlignCenter)."""
        vp = self.viewport().rect()
        if vp.isEmpty():
            return
        spacing = self.spacing()
        fm = self.fontMetrics()
        text_h = fm.height() * _TEXT_LINES + 6
        vp_w = vp.width()
        slack = self._pack_slack()
        # Columns: how many ideal-width tiles fit, clamped. Tiles then
        # stretch to fill the width exactly for the chosen count.
        cols = (vp_w - spacing) // (self._IDEAL_TILE_W + spacing)
        cols = max(self._MIN_COLS, min(self._MAX_COLS, cols))
        icon_w = (vp_w - (cols + 1) * spacing - slack) // cols
        icon_w = max(80, icon_w)
        # Height at perfect portrait aspect (240x320) from this width.
        icon_h_from_w = int(icon_w * 320 / 240)
        # Height available for 3 rows.
        row_h = (vp.height() - (self._TARGET_ROWS + 1) * spacing) // self._TARGET_ROWS
        icon_h_max = max(96, row_h - text_h)
        # Cap the icon height so 3 rows always fit; the poster stays portrait
        # and is centred by the delegate inside the wider tile.
        icon_h = min(icon_h_from_w, icon_h_max)
        new_size = QSize(icon_w, icon_h)
        if new_size != self._tile_size:
            self._tile_size = new_size
            self.setIconSize(new_size)
            # setIconSize + uniform sizes + Adjust resize mode relayout the
            # grid from the delegate sizeHint automatically.

    def _row_at(self, y: int) -> int:
        """Row index at viewport height ``y``, or -1.

        Probes a few x positions: icon mode leaves gaps between tiles, and a
        single probe that lands in one returns an invalid index."""
        vp = self.viewport().rect()
        for frac in (0.5, 0.15, 0.85, 0.32, 0.68):
            idx = self.indexAt(QPoint(int(vp.left() + vp.width() * frac), y))
            if idx.isValid():
                return idx.row()
        return -1

    def _visible_range(self) -> tuple:
        """(first, last) row index in the viewport — O(1), not a full scan."""
        vp = self.viewport().rect()
        first = self._row_at(vp.top() + 2)
        last = self._row_at(vp.bottom() - 2)
        if first < 0 and last < 0:
            # Nothing probed cleanly — approximate from the scroll position so
            # a scrolled-down grid doesn't prefetch from the top of the list.
            sb = self.verticalScrollBar()
            span = sb.maximum() + sb.pageStep()
            first = int(self.count() * sb.value() / span) if span > 0 else 0
        if first < 0:
            first = max(0, last - 60)
        if last < 0:
            last = min(self.count() - 1, first + 60)
        return first, max(first, last)

    def _update_epg_tiles(self, full: bool = False) -> None:
        """Stamp the current programme onto visible live-channel tiles.

        ``full=False`` (scroll path) only fills tiles missing EPG text; the
        minute timer's full pass refreshes everything in view as programmes
        roll over. Channel-id resolution is memoized in the manager; now/next
        is two tiny SQLite reads per tile."""
        if not self.count():
            return
        first, last = self._visible_range()
        lo = max(0, first - 9)
        hi = min(self.count() - 1, last + 9)
        changed = False
        for i in range(lo, hi + 1):
            li = self.item(i)
            if li is None:
                continue
            it = li.data(Qt.UserRole)
            if not isinstance(it, Channel):
                continue
            if not full and li.data(_EPG_ROLE):
                continue
            nn = self._manager.epg_now_next_for(getattr(it, "tvg_id", ""),
                                                getattr(it, "name", ""), it)
            if not isinstance(nn, dict):
                continue  # defensive: mocked/broken managers return junk
            text = _fmt_now_title(nn)
            if (li.data(_EPG_ROLE) or "") != text:
                li.setData(_EPG_ROLE, text)
                changed = True
        if changed:
            self.viewport().update()

    def _load_visible_artwork(self) -> None:
        if not self.isVisible() or not self.count():
            return
        first, last = self._visible_range()
        lo = max(0, first - _PREFETCH_TILES)
        hi = min(self.count() - 1, last + _PREFETCH_TILES)
        self._release_far_icons(lo, hi)
        for i in range(lo, hi + 1):
            self._request_tile_artwork(self.item(i), prefetch=not (first <= i <= last))
        self._update_epg_tiles(full=False)

    def _release_far_icons(self, lo: int, hi: int) -> None:
        """Drop icons well outside the window so RAM tracks the window size.

        Coming back is cheap: the pixmap is usually still in ``_pixmaps``,
        and otherwise the image is already on disk."""
        lo -= _RELEASE_MARGIN
        hi += _RELEASE_MARGIN
        stale = [r for r in self._decorated if r < lo or r > hi]
        if not stale:
            return
        neutral = QIcon(_neutral_pixmap())
        for row in stale:
            li = self.item(row)
            if li is not None:
                li.setIcon(neutral)
            self._decorated.discard(row)

    def _set_tile_icon(self, li: QListWidgetItem, pm: QPixmap) -> None:
        li.setIcon(QIcon(pm))
        row = li.data(_ROW_ROLE)
        if row is not None:
            self._decorated.add(row)

    def _remember_pixmap(self, url: str, pm: QPixmap) -> None:
        self._pixmaps[url] = pm
        self._pixmaps.move_to_end(url)
        while len(self._pixmaps) > _MAX_CACHED_PIXMAPS:
            old, _ = self._pixmaps.popitem(last=False)
            # Allow a re-fetch (disk cache hit) if it scrolls back into view.
            self._requested_urls.discard(old)

    def _request_tile_artwork(self, li: QListWidgetItem, prefetch: bool = False) -> None:
        it = li.data(Qt.UserRole)
        if it is None:
            return
        logo = getattr(it, "logo", "") or getattr(it, "poster", "")
        if not logo or logo in self._failed_urls:
            # No artwork (yet): show the initials tile, and for visible items
            # kick off the lookup — channels fall back to iptv-org,
            # movies/series to the provider chain. Off-screen tiles resolve
            # when they scroll into the prefetch window.
            row = li.data(_ROW_ROLE)
            if row is not None and row not in self._decorated:
                self._set_tile_icon(li, _placeholder_pixmap(li.text()))
            if not logo and not prefetch:
                # On screen right now — the only place frame-grabbing is allowed.
                self._resolve_missing_artwork(li, framegrab=True)
            return
        pm = self._pixmaps.get(logo)
        if pm is not None:
            self._set_tile_icon(li, pm)  # already downloaded for another tile
            self._pixmaps.move_to_end(logo)
            return
        if logo in self._requested_urls:
            # Fetch in flight — attach this tile so it gets the result too.
            self._artwork_requests.setdefault(logo, []).append(li)
            return
        # Fast scrolling would otherwise pile up thousands of stale prefetches
        # in front of the tiles the user is actually looking at.
        if prefetch and len(self._artwork_requests) >= _MAX_PENDING_ARTWORK:
            return
        self._requested_urls.add(logo)
        self._artwork_requests.setdefault(logo, []).append(li)
        self._manager.fetch_artwork(
            logo, self._on_artwork,
            priority=PRIORITY_PREFETCH if prefetch else PRIORITY_VISIBLE)

    def _on_logo_resolved(self, item: Any, url: str) -> None:
        # Worker thread -> GUI thread.
        self.sig_logo.emit(item, url)

    def _apply_logo(self, item: Any, url: str) -> None:
        tiles = self._logo_pending.pop(id(item), [])
        if not url or url in self._failed_urls:
            return  # nothing matched (or the fallback is dead too) — keep the initials tile
        if getattr(item, "logo_override", ""):
            # A logo the user chose by hand is not replaced by a resolved one
            # (the tile shows item.logo, which is the chosen one).
            return
        if isinstance(item, Channel):
            item.logo = url
        else:
            item.poster = url  # VOD keeps artwork in poster; the grid reads either
        pm = self._pixmaps.get(url)
        if pm is not None:
            for li in tiles:
                self._set_tile_icon(li, pm)
            return
        self._artwork_requests.setdefault(url, []).extend(tiles)
        if url in self._requested_urls:
            return  # another tile already queued this URL
        self._requested_urls.add(url)
        self._manager.fetch_artwork(url, self._on_artwork)

    def _on_artwork(self, url: str, path: Optional[str]) -> None:
        # Called from a worker thread — marshal to the GUI thread via signal.
        if path is None:
            self.sig_artwork_failed.emit(url)
            return
        self.sig_artwork.emit(url, path)

    def _apply_artwork(self, url: str, path: str) -> None:
        # Decoding is ~1.5 ms per image and cached tiles all come back at once
        # (a 600-tile scan over a warm cache was a 300 ms freeze), so spread
        # the work across event-loop turns instead of blocking the scroll.
        self._decode_queue.append((url, path))
        if not self._decode_timer.isActive():
            self._decode_timer.start()

    def _decode_step(self) -> None:
        for _ in range(_DECODE_BATCH):
            if not self._decode_queue:
                self._decode_timer.stop()
                return
            url, path = self._decode_queue.popleft()
            self._decode_one(url, path)

    def _decode_one(self, url: str, path: str) -> None:
        items = self._artwork_requests.pop(url, [])
        pm = self._pixmaps.get(url)
        if pm is None:
            pm = QPixmap(path)
        if pm.isNull():
            self._on_artwork_failed(url, items)
            return
        if pm.width() > _TILE_SIZE.width() or pm.height() > _TILE_SIZE.height():
            # Cache at the larger of the fixed tile size and the current
            # dynamic tile so posters stay sharp when the grid shows big tiles,
            # without keeping oversized pixmaps for tiny ones.
            cache_sz = _TILE_SIZE
            if (self._tile_size.width() > _TILE_SIZE.width()
                    or self._tile_size.height() > _TILE_SIZE.height()):
                cache_sz = self._tile_size
            pm = pm.scaled(cache_sz, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        self._remember_pixmap(url, pm)
        for li in items:
            self._set_tile_icon(li, pm)

    def _on_artwork_failed(self, url: str, tiles: Optional[List[QListWidgetItem]] = None) -> None:
        """The artwork URL is dead: fall back to iptv-org / TMDb for its tiles.

        Playlists routinely carry stale ``tvg-logo`` URLs; without this the
        tiles would keep the placeholder even though artwork exists upstream."""
        if tiles is None:
            tiles = self._artwork_requests.pop(url, [])
        self._requested_urls.discard(url)
        # One failure isn't proof the URL is dead — under a burst the CDN
        # resets connections. Give it another pass before falling back.
        self._fail_counts[url] = self._fail_counts.get(url, 0) + 1
        if self._fail_counts[url] < 2:
            return
        self._failed_urls.add(url)
        for li in tiles:
            it = li.data(Qt.UserRole)
            if it is None or id(it) in self._logo_tried:
                continue
            if getattr(it, "logo_override", ""):
                continue        # the user chose this one: it is not swapped for a resolved logo
            self._logo_tried.add(id(it))
            self._logo_pending.setdefault(id(it), []).append(li)
            if isinstance(it, Channel):
                it.logo = ""
                self._manager.resolve_channel_logo_async(it, self._on_logo_resolved)
            else:
                it.logo = ""
                it.poster = ""
                self._manager.resolve_poster_async(it, self._on_logo_resolved)

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        # Re-fit posters to the new viewport, then load any newly visible tiles.
        self._recompute_tile_size()
        # Not restarted while pending: a resize burst gets ONE scan, and a
        # self-sustaining burst can never starve the scan altogether.
        if not self._resize_scan_timer.isActive():
            self._resize_scan_timer.start()

    # -- overlaid Select/Play buttons ----------------------------------------
    def _hit_button(self, pos: QPoint):
        """Return (item, 'select'|'play') if ``pos`` lands on an overlay button."""
        idx = self.indexAt(pos)
        if not idx.isValid():
            return None, None
        li = self.item(idx.row())
        if li is None:
            return None, None
        rect = self.visualItemRect(li)
        icon_rect, _ = PosterDelegate.tile_layout(rect, self.iconSize())
        select_rect, play_rect = PosterDelegate.button_rects(icon_rect)
        if select_rect.contains(pos):
            return li, "select"
        if play_rect.contains(pos):
            return li, "play"
        return None, None

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton:
            li, which = self._hit_button(event.position().toPoint() if hasattr(event, "position") else event.pos())
            if li is not None and which is not None:
                # Select the tile so the Select button reflects state, then
                # route the action — Play starts playback, Select opens info.
                self.setCurrentItem(li)
                it = li.data(Qt.UserRole)
                if it is not None:
                    if which == "play":
                        self.itemActivated.emit(it)
                    else:
                        self.itemSelected.emit(it)
                return  # swallow — don't fall through to default click handling
        super().mousePressEvent(event)

    def _on_activate(self, li: QListWidgetItem) -> None:
        it = li.data(Qt.UserRole)
        if it is not None:
            self.itemActivated.emit(it)

    def _on_select(self, li: QListWidgetItem) -> None:
        # A single click only opens the info panel — playback needs a double
        # click, so browsing a section doesn't start streams by accident.
        it = li.data(Qt.UserRole)
        if it is not None:
            self.itemSelected.emit(it)

    def set_matrix_provider(self, cb) -> None:
        """``cb()`` -> the multiview grid currently SHOWING in the player,
        or None. The poster context menu then offers its slots — right-click
        a channel/movie and pick A1, B2… to assign it straight into that
        matrix slot (owner request 2026-12-30)."""
        self._matrix_provider = cb

    def _menu_for_item(self, it) -> QMenu:
        """The poster context menu. Built as a method (not inline in the
        event) so tests can pin what a right-click offers."""
        menu = QMenu(self)
        act_play = menu.addAction(tr('Play'))
        act_fav = menu.addAction("Remove from Favorites" if getattr(it, "favorite", False) else "Add to Favorites")
        act_dl = None
        if getattr(it, "section", "") in (SECTION_MOVIES, SECTION_SERIES):
            act_dl = menu.addAction(
                "⬇ Download Series" if isinstance(it, Series) else "⬇ Download")
        # Matrix slots: only for something with a stream of its own.
        if getattr(it, "url", "") and not isinstance(it, Series):
            matrix_menu = menu.addMenu(tr('Play in matrix slot'))
            grid = self._matrix_provider() if self._matrix_provider else None
            if grid is None:
                hint = matrix_menu.addAction(tr('Turn on a matrix layout first (▦)'))
                hint.setEnabled(False)
            else:
                for idx, tile in enumerate(grid.tiles):
                    row, col = divmod(idx, grid.cols)
                    act = matrix_menu.addAction(f"{chr(ord('A') + row)}{col + 1}")
                    act.triggered.connect(
                        lambda _checked=False, t=tile: grid.assign_stream(t, it))
        return menu, act_play, act_fav, act_dl

    def contextMenuEvent(self, event) -> None:  # noqa: N802
        li = self.itemAt(event.pos())
        if li is None:
            return
        it = li.data(Qt.UserRole)
        if it is None:
            return
        menu, act_play, act_fav, act_dl = self._menu_for_item(it)
        chosen = menu.exec(event.globalPos())
        if chosen == act_play:
            self.itemActivated.emit(it)
        elif chosen == act_fav:
            self._manager.toggle_favorite(it)
            self.viewport().update()
            self.favorite_toggled.emit(it)
        elif act_dl is not None and chosen == act_dl:
            self.download_requested.emit(it)


def _clip_text(text: str, limit: int) -> str:
    """Collapse whitespace and cap length for remote-derived display strings."""
    text = re.sub(r"\s+", " ", str(text or "")).strip()
    if len(text) > limit:
        text = text[:limit - 1].rstrip() + "…"
    return text


# Provider strings are painted with NO click — tile and row text, the
# sidebar, the guide lines, the strip over the video. A real name is never
# this long, and a 4 MB one costs about half a second of GUI time per tile
# per repaint (measured 2026-12-13): a guide may be 256 MB long, so a hostile
# provider could freeze the Play tab. Only WHAT IS PAINTED is cut; the entry
# keeps its text (search, the signature and the cache are untouched).
_PAINT_TEXT_LIMIT = 500


def _paint_text(text: Any) -> str:
    """A remote string cut to a length painting it can afford. Length only:
    anything plausible comes back exactly as it was."""
    text = str(text or "")
    return text if len(text) <= _PAINT_TEXT_LIMIT else text[:_PAINT_TEXT_LIMIT]


# A failure text quotes the request it could not make after "url: " — WITHOUT
# its scheme on the plain-HTTP lane (no curl library): "Max retries exceeded
# with url: /live/USER/PASS/1.m3u8?token=…", whichever request failed (the
# manifest, a redirect target, a rendition playlist), and as it SENT it — a
# path with a space or a non-ASCII character comes back re-quoted
# (/l%20ive/…; measured on the library, 2026-12-13); WITH its scheme on that
# lane's HTTP errors ("403 Client Error: Forbidden for url: http://…"), where
# the recorder's scheme rule stops at a parenthesis and cannot match a
# bracketed IPv6 host. So no match against a URL finds it whole: the failure
# line takes everything after "url: " up to the next space.
_QUOTED_URL_RE = re.compile(r"url: \S*")


# QLabel GUESSES per text whether it is markup (Qt::AutoText), and every
# string shown here can come from a remote provider. Measured 2026-12-13: a
# name like <img src='file:///…'> displayed that local image, and a
# font-size:400pt span asked for a 1599x608 label — in the info view's
# title, the strip over the video, the status line. (No request leaves the
# machine for an http image: checked against a local server.) No label in
# this tab ever meant rich text, so none of them guesses.
class _PlainLabel(QLabel):
    def __init__(self, text: str = "", parent: Optional[QWidget] = None) -> None:
        super().__init__(text, parent)
        self.setTextFormat(Qt.PlainText)


def _plain_markup(text: Any) -> str:
    """Text for the sinks Qt reads as markup with no plain-text switch (the
    strip's hover tooltip, an Identify candidate's tooltip, the download
    confirmations). A string that does not look like markup is given as it
    is — Qt shows it as plain text; one that does is handed over as markup
    that shows it exactly as it is."""
    text = str(text or "")
    if not _QtText.mightBeRichText(text):
        return text
    return "<qt>" + html.escape(text).replace("\n", "<br />") + "</qt>"


def _local_hhmm(ts: Any) -> str:
    """"HH:MM" in the system timezone — or "--:--" for a time the platform
    cannot represent. A broken or hostile guide can carry a programme before
    1970 or beyond the calendar: ``time.localtime`` then raises (OSError on
    Windows for negative values, OverflowError/ValueError for huge ones), and
    it used to take the Play click and the channel info view down with it."""
    try:
        return time.strftime('%H:%M', time.localtime(ts))
    except (TypeError, OverflowError, OSError, ValueError):
        return "--:--"


def _fmt_prog(title: str, start: int, end: int) -> str:
    """'14:30–16:00 Title' — programme times in the SYSTEM local timezone.

    The XMLTV offsets are baked into the stored epochs at parse time, so
    ``time.localtime`` renders whatever the user's clock says — no timezone
    setting to manage."""
    if not title:
        return ""
    title = _paint_text(title)   # a guide title is remote, and tiles paint it with no click
    if start and end:
        return f"{_local_hhmm(start)}–{_local_hhmm(end)}  {title}"
    return title


def _fmt_now_title(epg: Dict[str, Any]) -> str:
    """Format the "now" programme of an :meth:`IPTVCache.epg_now_next` dict."""
    if not isinstance(epg, dict):
        return ""  # defensive: mocked/broken managers return junk
    return _fmt_prog(epg.get("now") or "",
                     epg.get("now_start") or 0, epg.get("now_end") or 0)


class ContentList(QTableWidget):
    """List view alternative with columns: name, category, EPG now-playing."""

    itemActivated = Signal(object)
    download_requested = Signal(object)  # context Download -> VOD download
    favorite_toggled = Signal(object)    # context Favorites -> the tab re-checks its view rules

    def __init__(self, manager: IPTVManager, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._manager = manager
        self.setColumnCount(4)
        self.setHorizontalHeaderLabels([tr('Name'), tr('Category'), tr('Now Playing'), tr('Status')])
        self.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeToContents)
        self.horizontalHeader().setSectionResizeMode(2, QHeaderView.Stretch)
        # The Status column is fitted exactly like the Category column: only
        # once the build has ended (see set_items / _populate_step).
        self.horizontalHeader().setSectionResizeMode(_HEALTH_COL, QHeaderView.ResizeToContents)
        self.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.setAlternatingRowColors(True)
        self.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.itemDoubleClicked.connect(self._on_activate)
        self.verticalHeader().setDefaultSectionSize(20)
        self._items: List[Any] = []
        # Refresh the "Now Playing" column for visible rows periodically —
        # EPG data goes stale as programmes change.
        self._epg_timer = QTimer(self)
        self._epg_timer.setInterval(60_000)
        self._epg_timer.timeout.connect(self._refresh_visible_epg)
        self._epg_timer.start()
        # ... and when the viewport stops moving over new rows (the column is
        # filled for VISIBLE rows only — see _populate_step).
        self._epg_scroll_timer = QTimer(self)
        self._epg_scroll_timer.setSingleShot(True)
        self._epg_scroll_timer.setInterval(120)
        self._epg_scroll_timer.timeout.connect(self._refresh_visible_epg)
        self.verticalScrollBar().valueChanged.connect(
            lambda _v: self._epg_scroll_timer.start())
        # Chunked row population — same doctrine as ContentGrid (a 74k×3
        # synchronous cell build froze the GUI for seconds).
        self._populate_timer = QTimer(self)
        self._populate_timer.setInterval(0)
        self._populate_timer.timeout.connect(self._populate_step)
        self._populate_pos = 0
        self._populate_total = 0

    def set_items(self, items: List[Any]) -> None:
        self._items = items
        self._populate_timer.stop()
        # Fit-to-content stays OFF until the build ends — see _populate_step
        # (for the Status column too: it is fitted the same way).
        self.horizontalHeader().setSectionResizeMode(1, QHeaderView.Interactive)
        self.horizontalHeader().setSectionResizeMode(_HEALTH_COL, QHeaderView.Interactive)
        self.setRowCount(len(items))
        self._populate_pos = 0
        self._populate_total = len(items)
        if items:
            self._populate_step()
            if self._populate_pos < self._populate_total:
                self._populate_timer.start()

    def _populate_step(self) -> None:
        """Build the next _POPULATE_BATCH rows (one event-loop turn).

        Two things must not happen per row here:

        * "Now Playing" is left EMPTY and filled for the visible rows when the
          build finishes. It used to be looked up for every row as it was
          built — two database reads per row on the GUI thread, so a long Live
          section froze the app for the whole build (measured 2026-12-12:
          2 min 15 s for one 5,351-channel source). Off-screen rows get their
          text when they scroll into view.
        * The Category column must not be in ResizeToContents mode: with the
          list visible Qt then recomputes it from EVERY row after EVERY cell
          written — quadratic. Measured 2026-12-12: 4.6 s for one 1,000-row
          batch near the end of a 5,351-row section (19 s total), against
          14 ms per batch with the mode off. The mode is switched back on
          once, below — the final look is identical and that single fit costs
          ~6 ms even on a 66k-row section."""
        end = min(self._populate_pos + _POPULATE_BATCH, self._populate_total)
        for r in range(self._populate_pos, end):
            it = self._items[r]
            name = getattr(it, "name", "") or getattr(it, "display_name", "")
            self.setItem(r, 0, QTableWidgetItem(_paint_text(name)))
            self.setItem(r, 1, QTableWidgetItem(_paint_text(getattr(it, "group", ""))))
            self.setItem(r, 2, QTableWidgetItem(""))
            # The last stream check's verdict — two dict lookups, like the
            # grid's painter, never a database read.
            self.setItem(r, _HEALTH_COL,
                         self._health_item(_health_text(self._manager.item_health(it))))
            self.item(r, 0).setData(Qt.UserRole, it)
        self._populate_pos = end
        if end >= self._populate_total:
            self._populate_timer.stop()
            self.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeToContents)
            self.horizontalHeader().setSectionResizeMode(_HEALTH_COL, QHeaderView.ResizeToContents)
            self._refresh_visible_epg()

    @staticmethod
    def _health_item(text: str) -> QTableWidgetItem:
        """A Status cell: problems red, a connection limit amber, OK plain."""
        cell = QTableWidgetItem(text)
        if text in ("Dead", "Gone", "Blocked", "No data", "Denied") or text.startswith("Error"):
            cell.setForeground(QColor(232, 112, 96))
        elif text == "Busy":
            cell.setForeground(QColor(226, 168, 74))
        return cell

    def refresh_health(self) -> None:
        """Re-read the Status column of the rows built so far — after a
        stream check. Only a cell whose text changed is rewritten."""
        for r in range(self._populate_pos):
            cell = self.item(r, _HEALTH_COL)
            if cell is None:
                break
            text = _health_text(self._manager.item_health(self._items[r]))
            if cell.text() != text:
                self.setItem(r, _HEALTH_COL, self._health_item(text))
        self.viewport().update()

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        # A list built while it was hidden skipped its end-of-build refresh
        # (that one bails out on an invisible widget): the view switch calls
        # set_items BEFORE the stack shows the list, and a one-batch section
        # builds synchronously — "Now Playing" then stayed blank until the
        # 60 s tick (independent review 2026-12-12). Deferred by one turn,
        # like the grid's artwork pass: rowAt() needs the laid-out viewport.
        QTimer.singleShot(0, self._refresh_visible_epg)

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        # Rows exposed by a taller viewport (maximize, splitter drag) were
        # built off-screen with an empty "Now Playing", and the scroll
        # position did not change — so the scroll debounce never fires for
        # them (review 2026-12-12). Same debounce as a scroll.
        timer = getattr(self, "_epg_scroll_timer", None)
        if timer is not None:
            timer.start()

    def _refresh_visible_epg(self) -> None:
        """Update the Now Playing column for rows currently in the viewport."""
        if not self.isVisible() or self.rowCount() == 0:
            return
        first = max(0, self.rowAt(0))
        last = self.rowAt(self.viewport().height())
        if last < 0:
            last = self.rowCount() - 1
        for r in range(first, min(last + 1, self.rowCount())):
            name_item = self.item(r, 0)
            now_item = self.item(r, 2)
            if name_item is None or now_item is None:
                continue
            it = name_item.data(Qt.UserRole)
            if isinstance(it, Channel) and (it.tvg_id or it.name):
                now = _fmt_now_title(self._manager.epg_now_next_for(it.tvg_id, it.name, it))
                if now != now_item.text():
                    # An empty answer clears too (the grid's rule): a programme
                    # that ended used to leave its old "Now: …" on the row.
                    now_item.setText(now)

    def _on_activate(self, item: QTableWidgetItem) -> None:
        it = self.item(item.row(), 0).data(Qt.UserRole)
        if it is not None:
            self.itemActivated.emit(it)

    def contextMenuEvent(self, event) -> None:  # noqa: N802
        """Right-click row menu — mirrors the grid's (Play / Favorites /
        Download), which the list view never had."""
        row_item = self.itemAt(event.pos())
        if row_item is None:
            return
        it = self.item(row_item.row(), 0).data(Qt.UserRole)
        if it is None:
            return
        menu = QMenu(self)
        act_play = menu.addAction(tr('Play'))
        act_fav = menu.addAction("Remove from Favorites" if getattr(it, "favorite", False) else "Add to Favorites")
        act_dl = None
        if getattr(it, "section", "") in (SECTION_MOVIES, SECTION_SERIES):
            act_dl = menu.addAction(
                "⬇ Download Series" if isinstance(it, Series) else "⬇ Download")
        chosen = menu.exec(event.globalPos())
        if chosen == act_play:
            self.itemActivated.emit(it)
        elif chosen == act_fav:
            self._manager.toggle_favorite(it)
            self.favorite_toggled.emit(it)
        elif act_dl is not None and chosen == act_dl:
            self.download_requested.emit(it)


# ---------------------------------------------------------------------------
# Detail panel for movies/series
# ---------------------------------------------------------------------------

# Below this width the detail panel is one column; from here up it splits
# into POSTER | TEXT (a narrow player pane would cramp either side).
_DETAIL_TWO_COL_WIDTH = 620
# Pixels the text column keeps in the two-column layout; the poster column
# never takes more than the rest.
_DETAIL_TEXT_MIN = 360


def _picture_urls(item: Any) -> Tuple[str, str]:
    """``(picture, still)`` — which image is THE picture of an item.

    The POSTER is the picture: the grid tile shows it, so the info view shows
    it too — every time, whatever the order in which metadata and artwork
    arrive. A backdrop/still is secondary: it is the picture only when there
    is no poster at all, and otherwise shown apart (under the text). The view
    used to ask for ``backdrop or poster``, so it depended on timing and on
    history — a still replaced the poster while it was open (owner report
    2026-12-12)."""
    poster = (getattr(item, "poster", "") or "").strip()
    backdrop = (getattr(item, "backdrop", "") or "").strip()
    still = "" if backdrop in ("", poster) else backdrop
    if poster:
        return poster, still
    return still or (getattr(item, "logo", "") or "").strip(), ""


class _WrapRow(QWidget):
    """A row of buttons that continues on a new line when they don't fit.

    Which buttons exist is the panel's business (it hides Download for live
    channels, Play for a series); the row only lines up the ones currently
    visible, left to right, wrapping at its own width. Its reported minimum
    width is the widest visible button, so a layout can always squeeze it
    narrow enough to wrap — a plain layout would refuse to shrink below one
    long line (the ResponsiveRow lesson)."""

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._grid = QGridLayout(self)
        self._grid.setContentsMargins(0, 0, 0, 0)
        self._grid.setSpacing(8)
        # Every pixel the buttons don't need goes to an unused column, so
        # they keep their natural width and line up on the left.
        self._grid.setColumnStretch(64, 1)
        self._buttons: List[QPushButton] = []
        self._lines = 0
        self._key: Any = None
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self.reflow)

    def add(self, button: QPushButton) -> None:
        self._buttons.append(button)
        button.setParent(self)
        button.installEventFilter(self)
        self._key = None  # a new button changes the line-up
        self.reflow()

    def line_count(self) -> int:
        """Lines the visible buttons occupy just now (tests)."""
        return self._lines

    def eventFilter(self, obj, event) -> bool:  # noqa: N802
        # A button the panel showed or hid changes the line-up. Re-fit after
        # the current event: hiding happens in the middle of show_item.
        if event.type() in (QEvent.Show, QEvent.Hide):
            self._key = None
            self._timer.start(0)
        return super().eventFilter(obj, event)

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self.reflow()

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        ms = super().minimumSizeHint()
        widest = max((b.minimumSizeHint().width() for b in self._buttons
                      if not b.isHidden()), default=0)
        ms.setWidth(widest)
        return ms

    def reflow(self) -> None:
        visible = [b for b in self._buttons if not b.isHidden()]
        widths = [b.sizeHint().width() for b in visible]
        key = (self.width(), tuple(widths))
        if key == self._key:
            return
        self._key = key
        for b in self._buttons:
            self._grid.removeWidget(b)
        w = self.width()
        x = row = col = 0
        for b, bw in zip(visible, widths):
            if col and x + bw > w:
                row += 1
                x = col = 0
            self._grid.addWidget(b, row, col)
            x += bw + 8
            col += 1
        self._lines = row + 1


class _SparePicture(QLabel):
    """A picture shown in whatever room the layout has to spare.

    It reports (almost) no size of its own, so it can never make the page
    scroll: the picture is simply scaled into the rectangle it is given
    (aspect kept, centred, never above twice its native size) and nothing is
    drawn when the room is too small to be worth it. In the single-column
    layout (``set_block(True)``) there is no spare room — it is a plain 16:9
    block instead."""

    TOO_SMALL = (240, 150)  # below this it is a thumbnail, not a picture

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._full: Optional[QPixmap] = None
        self._block = False
        self._default_max_h = self.maximumHeight()
        self._fitted_for: Any = None
        self._fitted = QPixmap()
        self.setAlignment(Qt.AlignHCenter | Qt.AlignTop)

    def set_block(self, on: bool) -> None:
        if on == self._block:
            return
        self._block = on
        if not on:
            self.setMinimumHeight(1)
            self.setMaximumHeight(self._default_max_h)
        self.updateGeometry()
        self._refit()

    def set_picture(self, pixmap: Optional[QPixmap]) -> None:
        self._full = pixmap
        self._fitted_for = None
        self._refit()

    def _block_height(self) -> int:
        return int(self.width() * 9 / 16) if self.width() > 20 else 16

    def sizeHint(self) -> QSize:  # noqa: N802
        return QSize(1, self._block_height() if self._block else 1)

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        return QSize(1, 1)

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        if self._block and self.height() != self._block_height():
            self.setFixedHeight(self._block_height())
        self._refit()

    def _refit(self) -> None:
        pm = self._full
        if pm is None or pm.isNull():
            self.setPixmap(QPixmap())
            return
        w, h = max(1, self.width() - 2), max(1, self.height() - 2)
        key = (id(pm), w, h)
        if key != self._fitted_for:
            if w < self.TOO_SMALL[0] or h < self.TOO_SMALL[1]:
                self._fitted = QPixmap()  # not worth a sliver of a picture
            else:
                scale = min(w / pm.width(), h / pm.height(), 2.0)
                self._fitted = pm.scaled(
                    max(1, int(pm.width() * scale)), max(1, int(pm.height() * scale)),
                    Qt.KeepAspectRatio, Qt.SmoothTransformation)
            self._fitted_for = key
        self.setPixmap(self._fitted)


class DetailPanel(QScrollArea):
    """The info view that takes over the player's picture area: poster,
    title, synopsis, year, rating, genres, actions and the episode list.

    A wide panel is POSTER | TEXT; a narrow one a single column with the
    artwork between the facts and the synopsis (see _apply_layout_mode)."""

    play_requested = Signal(object)  # an Episode or the parent item
    # VOD downloads (Download Manager): the item itself (movie/series), an
    # (episode, series) pair, or a series + season number.
    download_requested = Signal(object)
    download_season_requested = Signal(object, int)
    artwork_found = Signal(object, str)  # (item, poster url) — feeds the grid
    # (item) — a cleared manual match: the grid tile must drop its icon and
    # become eligible for auto-resolution again.
    artwork_reset = Signal(object)
    # (item, second-line text) — Identify/translate/metadata found a
    # canonical or translated title; the grid paints it as the dim 2nd line.
    title2_found = Signal(object, str)
    sig_artwork = Signal(str, object)    # (url, path) — marshals worker -> GUI
    sig_artwork_failed = Signal(str)     # (url) — fetch gave up, worker -> GUI
    sig_metadata = Signal(str, dict)     # (key, metadata) — marshals worker -> GUI
    sig_identify = Signal(object)        # (candidates) — Identify search, worker -> GUI
    sig_thumb = Signal(str, object)      # (url, path) — candidate thumbnail, worker -> GUI
    sig_translated = Signal(str)         # (translation, "" = failed) — worker -> GUI
    sig_still = Signal(str, object)      # (url, path) — the secondary picture, worker -> GUI
    guide_changed = Signal()             # a channel's guide mapping changed — tiles repaint
    logo_changed = Signal(object)        # (item) — the channel's chosen logo changed
    closed = Signal()                    # user clicked the close button

    def __init__(self, manager: IPTVManager, parent: Optional[QWidget] = None,
                 llm_config_fn: Any = None) -> None:
        super().__init__(parent)
        self._manager = manager
        # Accessor returning the LLM config when an AI key is configured
        # (None hides the Translate button) — a closure over the tab's live
        # config so reloads are picked up.
        self._llm_config_fn = llm_config_fn
        self.sig_artwork.connect(self._apply_artwork)
        self.sig_artwork_failed.connect(self._on_artwork_gone)
        self.sig_metadata.connect(self._apply_metadata)
        self.sig_identify.connect(self._on_identify_results)
        self.sig_thumb.connect(self._apply_identify_thumb)
        self.sig_translated.connect(self._on_translated)
        self.sig_still.connect(self._apply_still)
        self.setWidgetResizable(True)
        # Flush and opaque: the view takes over the WHOLE picture area (and
        # covers a playing picture), so it is a page, not a floating box.
        self.setStyleSheet("QScrollArea { background-color: #05070c; border: none; }")
        inner = QWidget()
        # Page: title row, action row, then a BODY. A wide panel splits the
        # body into POSTER | TEXT (see _apply_layout_mode); a narrow one is a
        # single column, the artwork sitting in the text column where it
        # always was.
        self._page = QVBoxLayout(inner)
        self._page.setContentsMargins(12, 12, 12, 12)
        self.setWidget(inner)
        self._two_col = False
        self._body = QHBoxLayout()
        self._body.setSpacing(16)
        self._poster_w = QWidget(inner)
        self._poster_col = QVBoxLayout(self._poster_w)
        self._poster_col.setContentsMargins(0, 0, 0, 0)
        self._poster_w.hide()  # no poster column until the panel is wide
        self._body.addWidget(self._poster_w)
        self._layout = QVBoxLayout()
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._body.addLayout(self._layout, 1)

        # Header row: title on the left, close button on the right.
        self._header = QWidget(inner)
        header = QHBoxLayout(self._header)
        header.setContentsMargins(0, 0, 0, 0)
        header.setSpacing(8)
        self.title = _PlainLabel("")
        self.title.setStyleSheet(scale_qss("color: #ffffff; font-size: 27px; font-weight: 700;"))
        self.title.setWordWrap(True)
        header.addWidget(self.title, 1)
        self.close_btn = QPushButton(tr('✕'))
        self.close_btn.setToolTip(tr('Hide details'))
        self.close_btn.setFixedSize(28, 28)
        self.close_btn.setCursor(Qt.PointingHandCursor)
        self.close_btn.setStyleSheet(scale_qss(
            "QPushButton { background-color: rgba(42,122,191,0.25); "
            "border: 1px solid #2a7abf; border-radius: 4px; "
            "color: #ffffff; font-size: 21px; font-weight: bold; }\n"
            "QPushButton:hover { background-color: rgba(230,126,34,0.85); "
            "border-color: #e67e22; color: white; }")
        )
        self.close_btn.clicked.connect(self._on_close)
        header.addWidget(self.close_btn, 0, Qt.AlignTop)
        self._page.addWidget(self._header)
        # Action row — continues on another line when the panel is narrow.
        self.actions = _WrapRow(inner)
        self._page.addWidget(self.actions)
        self._page.addLayout(self._body, 1)

        # Play: the player gets the whole picture area back (the host tab
        # hides this view on play). First in the row — it is the main action.
        self.play_btn = QPushButton(tr('▶ Play'))
        self.play_btn.setToolTip(tr('Play — the player gets the whole picture area back'))
        self.play_btn.setCursor(Qt.PointingHandCursor)
        self.play_btn.setStyleSheet(scale_qss(
            "QPushButton { background-color: rgba(42,122,191,0.55); "
            "border: 1px solid #2a7abf; border-radius: 4px; "
            "color: #ffffff; font-size: 19px; font-weight: bold; }\n"
            "QPushButton:hover { background-color: rgba(42,122,191,0.9); "
            "border-color: #2a7abf; color: white; }"))
        self.play_btn.clicked.connect(self._on_play_clicked)
        self.actions.add(self.play_btn)
        self.play_btn.hide()  # nothing to play until an item with a url is shown
        # VOD download — movies download directly, series queue every
        # episode (after a confirmation in the tab). Hidden for channels.
        self.download_btn = QPushButton(tr('⬇ Download'))
        self.download_btn.setToolTip(
            tr("Download to the Download Manager's default folder"))
        self.download_btn.setCursor(Qt.PointingHandCursor)
        self.download_btn.setStyleSheet(scale_qss(
            "QPushButton { background-color: rgba(42,122,191,0.25); "
            "border: 1px solid #2a7abf; border-radius: 4px; "
            "color: #ffffff; font-size: 19px; font-weight: bold; }\n"
            "QPushButton:hover { background-color: rgba(46,164,79,0.85); "
            "border-color: #2ea44f; color: white; }")
        )
        self.download_btn.clicked.connect(
            lambda: self._on_download_clicked())
        self.actions.add(self.download_btn)

        # --- Identify (manual metadata match) + Translate (AI) --------------
        # TVBox-style aggregator playlists carry independent re-phrased
        # Chinese names no database resolves reliably (measured 3/108 exact
        # on the 2026-11-22 study) — the HUMAN makes the final call here.
        # Same button chrome as download_btn.
        _action_qss = scale_qss(
            "QPushButton { background-color: rgba(42,122,191,0.25); "
            "border: 1px solid #2a7abf; border-radius: 4px; "
            "color: #ffffff; font-size: 17px; font-weight: bold; }\n"
            "QPushButton:hover { background-color: rgba(42,122,191,0.55); "
            "border-color: #2a7abf; color: white; }")
        self.identify_btn = QPushButton(tr('🔍 Identify…'))
        self.identify_btn.setToolTip(
            tr('Search the video database by title and pick the right match'))
        self.identify_btn.setCursor(Qt.PointingHandCursor)
        self.identify_btn.setStyleSheet(_action_qss)
        self.identify_btn.clicked.connect(self._on_identify_clicked)
        self.actions.add(self.identify_btn)
        self.translate_btn = QPushButton(tr('文A Translate'))
        self.translate_btn.setToolTip(
            tr('Translate this title to English with your AI key (cached for this entry)'))
        self.translate_btn.setCursor(Qt.PointingHandCursor)
        self.translate_btn.setStyleSheet(_action_qss)
        self.translate_btn.clicked.connect(self._on_translate_clicked)
        self.actions.add(self.translate_btn)
        # Guide fix (live channels): pick the guide channel whose schedule
        # this one shows. Hidden for everything but a live channel.
        self.guide_btn = QPushButton(tr('📋 Fix guide…'))
        self.guide_btn.setToolTip(tr('Pick the guide channel whose schedule this channel shows'))
        self.guide_btn.setCursor(Qt.PointingHandCursor)
        self.guide_btn.setStyleSheet(_action_qss)
        self.guide_btn.clicked.connect(self._on_fix_guide)
        self.actions.add(self.guide_btn)
        self.guide_btn.hide()
        # Channel logo (live channels): a picture the user chooses. Stored
        # as a user override; it wins over the playlist's logo and over the
        # logos the grid resolves by name.
        self.logo_btn = QPushButton(tr('🖼 Logo…'))
        self.logo_btn.setToolTip(tr('Show another picture for this channel (a picture address)'))
        self.logo_btn.setCursor(Qt.PointingHandCursor)
        self.logo_btn.setStyleSheet(_action_qss)
        self.logo_btn.clicked.connect(self._on_pick_logo)
        self.actions.add(self.logo_btn)
        self.logo_btn.hide()

        # Canonical/translated title line (secondary to the 27px bold title:
        # same themed color, smaller size + normal weight — the EPG-line
        # dimming idiom is painted-only in this codebase, QSS text sources
        # stay #ffffff per test_font_scale's pure-white rule).
        self.subtitle = _PlainLabel("")
        self.subtitle.setStyleSheet(scale_qss(
            "color: #ffffff; font-size: 16px; font-weight: 400;"))
        self.subtitle.setWordWrap(True)
        shrink_label(self.subtitle)
        self._layout.addWidget(self.subtitle)

        # Identify candidates area (hidden until Identify… is clicked).
        self._identify_w = QWidget()
        idv = QVBoxLayout(self._identify_w)
        idv.setContentsMargins(0, 4, 0, 4)
        idv.setSpacing(4)
        self._identify_query = QLineEdit()
        self._identify_query.setPlaceholderText(
            tr('Search title… (edit keywords, then press Enter)'))
        self._identify_query.returnPressed.connect(self._run_identify_search)
        self._identify_go = QPushButton(tr('Search'))
        self._identify_go.clicked.connect(self._run_identify_search)
        self._identify_clear = QPushButton(tr('✕ Clear match'))
        self._identify_clear.setToolTip(
            tr('Remove the manual match for this entry'))
        self._identify_clear.clicked.connect(self._on_clear_match)
        id_row = QHBoxLayout()
        id_row.addWidget(self._identify_query, 1)
        id_row.addWidget(self._identify_go)
        id_row.addWidget(self._identify_clear)
        idv.addLayout(id_row)
        self._identify_results = QListWidget()
        self._identify_results.setMaximumHeight(260)
        self._identify_results.itemClicked.connect(self._on_pick_candidate)
        idv.addWidget(self._identify_results)
        self._identify_status = _PlainLabel("")
        self._identify_status.setStyleSheet(scale_qss(
            "color: #ffffff; font-size: 15px; font-weight: 400;"))
        shrink_label(self._identify_status)
        idv.addWidget(self._identify_status)
        self._layout.addWidget(self._identify_w)
        self._identify_w.hide()
        self._identify_candidates: List[Dict[str, Any]] = []
        self._identify_for = 0          # id(item) the results belong to
        self._thumb_rows: Dict[str, List[QListWidgetItem]] = {}
        self._translate_for = 0         # id(item) a translation is running for

        self.meta_lbl = _PlainLabel("")
        self.meta_lbl.setStyleSheet(scale_qss("color: #ffffff; font-size: 18px;"))
        self.meta_lbl.setWordWrap(True)
        self._layout.addWidget(self.meta_lbl)

        # Where the entry comes from (owner request 2026-12-30): the folder
        # for a local file, the URL for a remote one — Xtream logins masked.
        # Selectable so the address can be copied.
        self.address_lbl = _PlainLabel("")
        self.address_lbl.setStyleSheet(scale_qss("color: #ffffff; font-size: 15px;"))
        self.address_lbl.setWordWrap(True)
        self.address_lbl.setTextInteractionFlags(Qt.TextSelectableByMouse)
        shrink_label(self.address_lbl)
        self._layout.addWidget(self.address_lbl)

        self.backdrop = _PlainLabel("")
        self.backdrop.setMinimumHeight(220)
        # The wide layout bounds the label; this is its unbounded default.
        self._backdrop_max = self.backdrop.maximumSize()
        self.backdrop.setStyleSheet("background-color: #0b1120; border: 1px solid #1a2a4a; border-radius: 6px;")
        self.backdrop.setAlignment(Qt.AlignCenter)
        self.backdrop.setScaledContents(False)
        # Preferred height (not Fixed) so the label grows to fit the scaled
        # image — a Fixed policy crops portrait posters scaled to full width.
        self.backdrop.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        self._layout.addWidget(self.backdrop)

        self.synopsis = _PlainLabel("")
        self.synopsis.setStyleSheet(scale_qss("color: #ffffff; font-size: 20px;"))
        self.synopsis.setWordWrap(True)
        self._layout.addWidget(self.synopsis)

        # Secondary picture — a still from the movie, only when the poster is
        # the main picture (see _picture_urls). It takes the spare room under
        # the text; the tail stretch gets what is left.
        self.still = _SparePicture()
        self._layout.addWidget(self.still, 100)
        self.still.hide()

        self.episodes_label = _PlainLabel(tr('Episodes'))
        self.episodes_label.setObjectName("section_label")
        self._layout.addWidget(self.episodes_label)
        self.episodes_label.hide()

        self.episodes = QListWidget()
        # Single-click plays an episode — the user is already in the series
        # detail panel, so requiring a double-click is unintuitive. Keep
        # double-click too for habit's sake.
        self.episodes.itemClicked.connect(self._on_episode)
        self.episodes.itemDoubleClicked.connect(self._on_episode)
        # Right-click an episode: download it (or its whole season) instead
        # of playing it. Season context lives on UserRole+1 of each row.
        self.episodes.setContextMenuPolicy(Qt.CustomContextMenu)
        self.episodes.customContextMenuRequested.connect(self._episode_menu)
        self._layout.addWidget(self.episodes)
        self.episodes.hide()
        # Spare height goes to the bottom: a label that is given spare
        # height centres its text in mid-air instead of sitting under the
        # line above.
        self._layout.addStretch(1)

        self._current: Any = None
        self._episodes: List[Any] = []
        self._artwork_pm: Optional[QPixmap] = None
        self._placeholder_pm: Optional[QPixmap] = None  # channel tile, own size
        self._still_pm: Optional[QPixmap] = None        # the secondary picture
        self._expected_still_url = ""
        self._fit_timer = QTimer(self)
        self._fit_timer.setSingleShot(True)
        self._fit_timer.timeout.connect(self._fit_backdrop)
        self._header.installEventFilter(self)
        self.actions.installEventFilter(self)
        # Guards against stale async results: fast browsing must not apply the
        # previous item's metadata/artwork to the newly shown one.
        self._expected_meta_key = ""
        self._expected_artwork_url = ""
        self._dead_pictures: set = set()   # picture URLs that failed for the item on show

    def _set_address(self, item: Any) -> None:
        """The entry's own address — folder for a local file, URL for a
        remote one (an Xtream login masked). Plain text: it is provider
        text, whatever it holds."""
        from iptv import alternates
        source = alternates.source_of(self._manager, item)
        self.address_lbl.setText(_paint_text(
            tr('Address: {text}').format(text=item_address(item, source))))

    def show_item(self, item: Any) -> None:
        self._current = item
        self._dead_pictures = set()
        self._artwork_pm = None
        self._placeholder_pm = None
        self.show()  # panel starts hidden until something is actually selected
        self._set_address(item)
        if isinstance(item, Channel):
            self._show_channel(item)
            return
        self.title.setText(_paint_text(getattr(item, "name", "")))
        year = getattr(item, "year", "") or extract_year(getattr(item, "name", ""))
        rating = getattr(item, "rating", 0.0)
        genres = getattr(item, "genres", []) or []
        self.meta_lbl.setText(
            f"{year}  •  ★ {rating:.1f}  •  {', '.join(genres) if genres else '—'}"
        )
        self.synopsis.setText(getattr(item, "synopsis", "") or "Loading metadata…")
        # Identify/Translate are VOD-only; Translate additionally needs an
        # AI key (embedded or user-set).
        self.identify_btn.setVisible(
            getattr(item, "section", "") in (SECTION_MOVIES, SECTION_SERIES))
        llm_cfg = self._llm_config_fn() if callable(self._llm_config_fn) else None
        self.translate_btn.setVisible(
            getattr(item, "section", "") in (SECTION_MOVIES, SECTION_SERIES)
            and llm_cfg is not None)
        # Play needs something to open: movies and VOD rows carry a url, a
        # series has none until an episode is picked from the list below.
        self.play_btn.setVisible(bool(getattr(item, "url", "")))
        self.guide_btn.hide()     # live channels only (_show_channel)
        self.logo_btn.hide()      # live channels only (_show_channel)
        self.subtitle.setText(_clip_text(
            getattr(item, "display_title", "")
            or getattr(item, "original_title", ""), 200))
        self._identify_w.hide()
        self._identify_results.clear()
        self._identify_candidates = []
        self._identify_status.setText("")
        self._thumb_rows.clear()
        self._identify_for = 0
        # The "-actress" split is a CJK-playlist idiom — applying it to a
        # hyphenated Latin title ("Spider-Man") would prefill a truncated
        # query (review LOW finding, 2026-11-22).
        name = getattr(item, "name", "")
        if cjk_fraction(name) >= 0.30:
            query, _actress = split_actress_suffix(name)
        else:
            query = name
        self._identify_query.setText(query)
        self._identify_clear.setVisible(bool(getattr(item, "manual_match", False)))

        # Artwork. The poster is THE picture; a still is secondary. A series
        # keeps that room for its episode list.
        picture, still = _picture_urls(item)
        self._expected_artwork_url = picture
        # "Loading…" even with no picture URL yet — the metadata lookup below
        # may still bring one. _apply_metadata ends the state when the lookup
        # answers without a picture (it used to sit on "Loading…" forever).
        self._set_backdrop_state(tr('Loading artwork…'))
        self._scale_backdrop()  # wide layout: a text state gets a modest box
        if picture:
            self._manager.fetch_artwork(picture, self._on_artwork)
        self._show_still("" if isinstance(item, Series) else still)

        # Episodes for series.
        if isinstance(item, Series):
            self.download_btn.setText(tr('⬇ Download Series'))
            self.download_btn.setToolTip(
                tr('Download every episode (asks for confirmation first)'))
            self.download_btn.show()
            self.episodes_label.setText(tr('Episodes'))  # a channel's guide leaves "Upcoming…" here
            self.episodes_label.show()
            self.episodes.show()
            self.episodes.clear()
            self._episodes = []
            seasons = sorted({e.season for e in item.episodes} or [1])
            for s in seasons:
                hdr = QListWidgetItem(f"— Season {s} —")
                hdr.setFlags(Qt.NoItemFlags)
                self.episodes.addItem(hdr)
                for ep in item.episodes_for(s):
                    li = QListWidgetItem(
                        f"S{ep.season:02d}E{ep.episode:02d}  {_paint_text(ep.title or ep.name)}")
                    li.setData(Qt.UserRole, ep)
                    li.setData(Qt.UserRole + 1, s)
                    self.episodes.addItem(li)
                    self._episodes.append(ep)
        else:
            if getattr(item, "section", "") in (SECTION_MOVIES, SECTION_SERIES):
                self.download_btn.setText(tr('⬇ Download'))
                self.download_btn.setToolTip(
                    tr("Download to the Download Manager's default folder"))
                self.download_btn.setVisible(bool(getattr(item, "url", "")))
            else:
                self.download_btn.hide()
            self.episodes_label.hide()
            self.episodes.hide()

        # Resolve metadata on demand.
        section = getattr(item, "section", SECTION_MOVIES)
        self._expected_meta_key = metadata_key(section, getattr(item, "name", ""), year)
        self._manager.resolve_metadata(section, getattr(item, "name", ""), year, self._on_metadata)

    def _show_channel(self, ch: Any) -> None:
        """Detail panel for a live TV channel: logo, group, full EPG guide.

        No TMDb lookup — channels aren't movies. The EPG store is queried
        directly (ch.epg_now/epg_next were designed as item attributes but
        nothing ever populated them — the read was blank forever before the
        fix). Shows Now (with elapsed %), Next, and the next 24 h schedule."""
        self.title.setText(_paint_text(ch.display_name))
        guide = self._manager.epg_guide_for(getattr(ch, "tvg_id", ""),
                                            getattr(ch, "name", ""), item=ch)
        if not isinstance(guide, dict):
            guide = {"now_next": {}, "programmes": []}  # defensive (mocked mgr)
        nn = guide["now_next"]
        parts = []
        if nn.get("now"):
            line = "Now: " + _fmt_prog(nn["now"],
                                       nn.get("now_start") or 0,
                                       nn.get("now_end") or 0)
            ns, ne = nn.get("now_start") or 0, nn.get("now_end") or 0
            if ns and ne > ns:
                pct = min(100, max(0, int((time.time() - ns) / (ne - ns) * 100)))
                line += f"  ({pct}%)"
            parts.append(line)
        if nn.get("next"):
            parts.append("Next: " + _fmt_prog(nn["next"],
                                              nn.get("next_start") or 0,
                                              nn.get("next_end") or 0))
        rows = guide["programmes"]
        if not parts and not rows:
            # Nothing on: say so — a blank area under the title reads as
            # "still loading", and "Fix guide…" is the way out.
            if getattr(ch, "epg_channel", ""):
                parts.append(tr('No guide data for the channel you chose — pick another with Fix guide.'))
            else:
                parts.append(tr('No guide data for this channel.'))
        self.meta_lbl.setText(_paint_text(ch.group) or "Live TV")
        # Channels have no catalogue identity — hide the Identify/Translate
        # lane and the subtitle line entirely for this view.
        self.identify_btn.hide()
        self.translate_btn.hide()
        self.play_btn.setVisible(bool(getattr(ch, "url", "")))
        # The guide fix and the logo are for live streams only: recent VOD
        # rows render through here too, and a local file has no guide.
        is_live_stream = (
            getattr(ch, "section", SECTION_LIVE) not in (SECTION_MOVIES, SECTION_SERIES)
            and not (getattr(ch, "extra", None) or {}).get("local_file"))
        self.guide_btn.setVisible(is_live_stream)
        self.logo_btn.setVisible(is_live_stream)
        self.subtitle.setText("")
        self._identify_w.hide()
        if getattr(ch, "section", "") in (SECTION_MOVIES, SECTION_SERIES) and ch.url:
            # Recent-list VOD rows are transient Channel objects — they're
            # still downloadable even though they render via this path.
            self.download_btn.setText(tr('⬇ Download'))
            self.download_btn.setToolTip(
                tr("Download to the Download Manager's default folder"))
            self.download_btn.show()
        else:
            self.download_btn.hide()  # live channels are endless streams
        self.synopsis.setText("\n".join(parts))
        self.episodes.clear()
        self._episodes = []
        if rows:
            self.episodes_label.setText(tr('Upcoming — next 24 h'))
            for r in rows:
                li = QListWidgetItem(
                    f"{_local_hhmm(r['start'])}  {_paint_text(r['title'])}")
                # Guide rows are display-only — clicking must not "play" them.
                li.setFlags(li.flags() & ~Qt.ItemIsSelectable)
                li.setData(Qt.UserRole, None)
                self.episodes.addItem(li)
            self.episodes_label.show()
            self.episodes.show()
        else:
            self.episodes_label.hide()
            self.episodes.hide()
        self._expected_meta_key = ""  # drop any in-flight movie/series metadata
        self._expected_artwork_url = ch.logo
        self._artwork_pm = None
        self._show_still("")
        self._placeholder_pm = None
        if ch.logo:
            self._set_backdrop_state(tr('Loading logo…'))
            self._scale_backdrop()
            self._manager.fetch_artwork(ch.logo, self._on_artwork)
        else:
            self._placeholder_pm = _placeholder_pixmap(ch.display_name)
            self._set_backdrop_state("", self._placeholder_pm)
            self._scale_backdrop()

    def _on_show_now(self) -> Any:
        """The channel on show as its source's loaded playlist holds it NOW
        (after a refresh the lists serve a new object for it). A choice made
        here must land on that one — the tile the user looks at is it, not
        the copy this view was filled from."""
        ch = self._current
        if not isinstance(ch, Channel):
            return ch
        try:
            return self._manager.fresh_copy(ch) or ch
        except Exception:
            return ch

    def _on_fix_guide(self) -> None:
        """“Fix guide…”: pick the guide channel this channel shows the
        schedule of (or go back to the automatic match). The choice is
        stored as a user override, then the view redraws with its guide."""
        ch = self._on_show_now()
        if not isinstance(ch, Channel):
            return
        from .iptv_settings_dialog import GuidePickerDialog
        dlg = GuidePickerDialog(self._manager, ch, self)
        if dlg.exec() != QDialog.Accepted:
            return
        if dlg.cleared:
            self._manager.clear_epg_override(ch)
        else:
            self._manager.set_epg_override(ch, dlg.channel_id)
        self.guide_changed.emit()
        self.show_item(ch)

    def _on_pick_logo(self) -> None:
        """“Logo…”: the address of the picture this channel should show.
        Empty goes back to the playlist's own logo."""
        ch = self._on_show_now()
        if not isinstance(ch, Channel):
            return
        url, ok = QInputDialog.getText(
            self, tr('Channel logo'),
            tr('Picture address for this channel (empty = the playlist’s own):'),
            text=getattr(ch, "logo_override", "") or "")
        if not ok:
            return
        url = url.strip()
        if url and not _is_picture_address(url):
            QMessageBox.warning(self, tr('Channel logo'), tr(
                'That is not a picture address: use an http:// or https:// address.'))
            return
        if url:
            self._manager.set_logo_override(ch, url)
        else:
            self._manager.clear_logo_override(ch)
        self.logo_changed.emit(ch)
        self.show_item(ch)

    def _set_backdrop_state(self, text: str = "",
                            pixmap: Optional[QPixmap] = None) -> None:
        """Show a message or a picture on the backdrop label.

        Order matters: QLabel.setPixmap() clears the text — even for a null
        pixmap — so the old setText(...) + setPixmap(QPixmap()) pairs never
        showed their message (the label stayed blank while artwork loaded
        and after a match was cleared)."""
        self.backdrop.setPixmap(pixmap if pixmap is not None else QPixmap())
        self.backdrop.setText(text)

    def _on_artwork(self, url: str, path: Optional[str]) -> None:
        if not path:
            self.sig_artwork_failed.emit(url)
            return
        self.sig_artwork.emit(url, path)

    def _on_artwork_gone(self, url: str) -> None:
        # Don't leave the panel stuck on "Loading…" when the URL is dead.
        if url != self._expected_artwork_url:
            return
        self._dead_pictures.add(url)
        name = getattr(self._current, "name", "") or getattr(self._current, "display_name", "")
        if isinstance(self._current, Channel):
            self._placeholder_pm = _placeholder_pixmap(name)
            self._set_backdrop_state("", self._placeholder_pm)
        else:
            # A dead poster is no poster: the entry's own still (else its
            # logo) is the picture again — fetched for that, and no longer a
            # second image. (It used to come back by accident: left stored
            # for rescaling, as the picture AND in the still slot.) Every URL
            # is tried once, so a dead fallback cannot loop.
            fallback = self._fallback_picture()
            if fallback:
                self._expected_artwork_url = fallback
                self._artwork_pm = None
                self._set_backdrop_state(tr('Loading artwork…'))
                self._show_still("")  # it is the picture now
                self._manager.fetch_artwork(fallback, self._on_artwork)
            else:
                self._set_backdrop_state(tr('No artwork available'))
        self._scale_backdrop()  # wide layout: re-fit the box to what is shown now

    def _fallback_picture(self) -> str:
        """What becomes the picture now that the poster turned out dead: the
        entry's still, else its logo — whichever has not failed too."""
        item = self._current
        candidates = [(getattr(item, "backdrop", "") or "").strip()]
        if not getattr(item, "override_code", ""):
            # The logo belongs to the playlist title an Identify pick declared
            # wrong — it is never a picture for the picked film.
            candidates.append((getattr(item, "logo", "") or "").strip())
        for candidate in candidates:
            if candidate and candidate not in self._dead_pictures:
                return candidate
        return ""

    def _show_still(self, url: str) -> None:
        """The secondary picture (a still): hidden, or fetched for the slot
        under the text. A late answer for the previous item is dropped by
        the url guard in _apply_still."""
        self._still_pm = None
        self._expected_still_url = url
        self.still.set_picture(None)
        self.still.setVisible(bool(url))
        if url:
            self._manager.fetch_artwork(url, self._on_still_artwork)

    def _on_still_artwork(self, url: str, path: Optional[str]) -> None:
        # Called from a worker thread — marshal to the GUI thread via signal.
        self.sig_still.emit(url, path)

    def _apply_still(self, url: str, path: Optional[str]) -> None:
        if url != self._expected_still_url:
            return  # a late answer for a previously shown item
        if not path:
            self.still.hide()  # the download failed — no empty slot left behind
            return
        pm = QPixmap(path)
        if pm.isNull():
            self.still.hide()
            return
        self._still_pm = pm
        self.still.set_picture(pm)
        self.still.show()

    def _apply_artwork(self, url: str, path: str) -> None:
        # Drop artwork that belongs to a previously shown item.
        if url != self._expected_artwork_url:
            return
        pm = QPixmap(path)
        if pm.isNull():
            self._on_artwork_gone(url)   # downloaded, but not an image
            return
        self._artwork_pm = pm  # keep the full-res for rescaling on resize
        self._scale_backdrop()

    def _scale_backdrop(self) -> None:
        """Rescale the stored artwork to fit the panel, preserving aspect ratio.

        Scales to the viewport width (minus margins) but caps the height at
        60% of the viewport height — portrait posters scaled to full width
        would be taller than the panel and got cropped under the old Fixed
        height policy. When the width-based scale would exceed the height cap,
        the image is scaled to height instead so it always fits. The wide
        POSTER | TEXT layout has its own rule — see _fit_backdrop."""
        if self._two_col:
            # After the layout pass: the fit needs the room left under the
            # title and action rows.
            self._fit_timer.start(0)
            return
        pm = self._artwork_pm
        if pm is None or pm.isNull():
            # A channel placeholder keeps its own size; put it back in case
            # the wide layout had fitted it.
            if self._placeholder_pm is not None:
                self.backdrop.setPixmap(self._placeholder_pm)
            return
        # viewport width is the reliable inner width (accounts for scrollbar).
        vw = max(200, self.viewport().width() - 24)  # 24 = left+right margins
        vh = self.viewport().height()
        max_h = max(220, int(vh * 0.6))  # cap at 60% of viewport, min 220px
        iw, ih = pm.width(), pm.height()
        if iw <= 0 or ih <= 0:
            return
        # Scale to width first; check if the resulting height fits.
        scaled_h = int(ih * vw / iw)
        if scaled_h <= max_h:
            # Width-driven: fits within the height cap.
            scaled = pm.scaledToWidth(vw, Qt.SmoothTransformation)
        else:
            # Height-driven: would exceed the cap, so scale to height instead.
            scaled = pm.scaledToHeight(max_h, Qt.SmoothTransformation)
        self.backdrop.setPixmap(scaled)
        # Grow the label to match the scaled image so it doesn't crop.
        self.backdrop.setMinimumHeight(scaled.height())

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        if getattr(self, "_two_col", None) is None:
            return  # a resize during the base class constructor
        self._apply_layout_mode()
        self._scale_backdrop()

    def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802
        # The view is a child of the player, whose double-click toggles
        # fullscreen. One that no child here handled (a word of the synopsis,
        # the poster, empty space) must stay here — it used to bubble up and
        # switch the window, which folded the view away too.
        event.accept()

    def _apply_layout_mode(self) -> None:
        """Wide panel: POSTER | TEXT. Narrow panel: one column — the artwork
        goes back into the text column, between the facts and the synopsis,
        exactly where the single-column layout always had it."""
        wide = self.width() >= _DETAIL_TWO_COL_WIDTH
        # Before the change check: the panel STARTS single-column, so its
        # first resize is no "switch" — the still must still get its mode.
        self.still.set_block(not wide)
        if wide == self._two_col:
            return
        self._two_col = wide
        if wide:
            self._layout.removeWidget(self.backdrop)
            self._poster_col.addWidget(self.backdrop, 0, Qt.AlignTop | Qt.AlignHCenter)
            self._poster_w.show()
        else:
            self._poster_w.hide()
            self._poster_col.removeWidget(self.backdrop)
            self._layout.insertWidget(self._layout.indexOf(self.synopsis), self.backdrop)
            # The single-column layout sizes the label itself.
            self.backdrop.setMinimumSize(0, 220)
            self.backdrop.setMaximumSize(self._backdrop_max)
        self.backdrop.show()  # moving it between columns hid it

    def eventFilter(self, obj, event) -> bool:  # noqa: N802
        # A title that wraps onto another line, or an action row that wraps,
        # leaves less height for the poster: fit it again once laid out.
        header = getattr(self, "_header", None)
        if (getattr(self, "_two_col", False) and header is not None
                and obj in (header, self.actions) and event.type() == QEvent.Resize):
            self._fit_timer.start(0)
        return super().eventFilter(obj, event)

    def _fit_backdrop(self) -> None:
        """Wide layout: size the poster column to the picture.

        The column is exactly as wide — and the picture box as tall — as the
        fitted image, so the text column gets every pixel the picture does
        not need. The picture is fitted inside the column limit × the room
        left under the title and action rows: a portrait poster normally
        ends height-driven and large, a landscape logo width-driven. Text
        states ("Loading…", "No artwork available") get a modest box and a
        channel placeholder keeps its own size. Nothing is scaled beyond
        twice its native size — a small logo stays small and crisp instead
        of becoming a blur."""
        avail_w = max(200, self.width() - 24)
        placeholder = self._artwork_pm is None and self._placeholder_pm is not None
        pm = self._placeholder_pm if placeholder else self._artwork_pm
        if pm is None or pm.isNull():
            col_w = max(180, min(300, avail_w - 16 - _DETAIL_TEXT_MIN))
            box_h = 220
        else:
            iw, ih = pm.width(), pm.height()
            col_max = max(180, min(int(avail_w * (0.55 if iw > ih else 0.42)),
                                   avail_w - 16 - _DETAIL_TEXT_MIN) - 2)
            # Room from the poster column's top to the bottom of the viewport
            # (12 px bottom margin), less the label's own 2 px of border so a
            # poster that fills the room never starts a scrollbar.
            # Meaningful only once laid out.
            room_h = self.viewport().height() - self._poster_w.y() - 12 - 2
            if room_h < 120:
                return
            scale = min(col_max / iw, max(220, room_h) / ih,
                        1.0 if placeholder else 2.0)
            col_w = int(iw * scale) + 2
            box_h = int(ih * scale) + 2
            pm = pm.scaled(col_w - 2, box_h - 2, Qt.KeepAspectRatio,
                           Qt.SmoothTransformation)
        self.backdrop.setFixedWidth(col_w)
        self.backdrop.setFixedHeight(box_h)
        if pm is not None and not pm.isNull():  # a text state has no picture
            self.backdrop.setPixmap(pm)

    def _on_metadata(self, key: str, meta: Dict[str, Any]) -> None:
        if self._current is None:
            return
        # A provider MISS must reach the GUI too (empty dict) — the panel used
        # to sit on "Loading metadata…" forever when every provider missed.
        self.sig_metadata.emit(key, dict(meta or {}))

    def _apply_metadata(self, key: str, meta: Dict[str, Any]) -> None:
        # Drop metadata that belongs to a previously shown item.
        if self._current is None or key != self._expected_meta_key:
            return
        if not meta:
            # Every provider missed (negative-cached result). Clear the
            # placeholders instead of leaving them on "Loading…" forever.
            if not getattr(self._current, "synopsis", ""):
                self.synopsis.setText(tr(
                    "No metadata found — try 🔍 Identify to search by title."))
            if not self._expected_artwork_url:
                self._set_backdrop_state(tr('No artwork available'))
                self._scale_backdrop()
            return
        # Canonical original title from the provider (e.g. missav's Japanese
        # original for a Chinese-translated playlist name) becomes the dim
        # second line — unless a manual Identify match/translation overrides.
        if not getattr(self._current, "display_title", ""):
            t2 = str(meta.get("original_title") or "")
            if t2 and t2 != getattr(self._current, "name", ""):
                self._current.original_title = t2
                if not getattr(self._current, "manual_match", False):
                    self.subtitle.setText(_clip_text(t2, 200))
                    self.title2_found.emit(self._current, t2)
        if meta.get("synopsis"):
            self._current.synopsis = meta["synopsis"]
            self.synopsis.setText(meta["synopsis"])
        if meta.get("year"):
            self._current.year = meta["year"]
        if meta.get("rating"):
            self._current.rating = meta["rating"]
        if meta.get("genres"):
            self._current.genres = meta["genres"]
        if meta.get("poster") and not getattr(self._current, "poster", ""):
            self._current.poster = meta["poster"]
            # The grid tile is still showing a placeholder — hand it the URL
            # instead of making the user rebuild the section to see it.
            self.artwork_found.emit(self._current, meta["poster"])
        # An Identify pick means the playlist title named ANOTHER film: the
        # automatic lookup — still by that title — must not add its still
        # under the picked cover. (A translation alone is not a pick: it
        # carries no code.)
        if (meta.get("backdrop") and not getattr(self._current, "backdrop", "")
                and not getattr(self._current, "override_code", "")):
            self._current.backdrop = meta["backdrop"]
        year = getattr(self._current, "year", "")
        rating = getattr(self._current, "rating", 0.0)
        genres = getattr(self._current, "genres", []) or []
        self.meta_lbl.setText(
            f"{year}  •  ★ {rating:.1f}  •  {', '.join(genres) if genres else '—'}"
        )
        # Metadata may have brought a poster and/or a still. The poster is
        # THE picture: it is fetched when it is not what is on show (or on its
        # way) for this item. It used to be fetched only while the label was
        # still empty and with the still first in line — so a poster that was
        # still downloading got dropped for the still.
        picture, still = _picture_urls(self._current)
        if still in self._dead_pictures:
            still = ""      # tried once already: never requested again
        if picture in self._dead_pictures:
            # The poster is known dead: whatever took its place (the still, the
            # logo) stays THE picture — it is not requested again, and it is
            # not shown a second time in the still slot. A still the lookup
            # brings now is shown beside that picture — or becomes THE picture
            # when nothing had replaced the poster.
            if self._expected_artwork_url in self._dead_pictures:
                picture, still = still, ""
            else:
                picture = ""
                if still == self._expected_artwork_url:
                    still = ""
        if picture and picture != self._expected_artwork_url:
            self._expected_artwork_url = picture
            self._set_backdrop_state(tr('Loading artwork…'))
            self._artwork_pm = None  # the still that was the picture must not come back
            self._scale_backdrop()
            self._manager.fetch_artwork(picture, self._on_artwork)
        elif not self._expected_artwork_url:
            # The lookup answered and brought no picture: nothing is loading.
            self._set_backdrop_state(tr('No artwork available'))
            self._scale_backdrop()
        self._show_still("" if isinstance(self._current, Series) else still)

    # -- Identify (manual metadata match) + AI translate --------------------
    def _on_identify_clicked(self) -> None:
        """Toggle the Identify area; opening it runs the prefilled search."""
        if self._identify_w.isVisible():
            self._identify_w.hide()
            return
        self._identify_w.show()
        if not self._identify_results.count():
            self._run_identify_search()

    def _run_identify_search(self) -> None:
        item = self._current
        if item is None:
            return
        query = self._identify_query.text().strip()
        if not query:
            return
        self._identify_for = id(item)
        self._identify_results.clear()
        self._identify_candidates = []
        self._thumb_rows.clear()
        self._identify_status.setText(tr("Searching…"))
        self._manager.missav_search_async(query, self.sig_identify.emit)

    def _on_identify_results(self, candidates: List[Dict[str, Any]]) -> None:
        """Populate the candidate list (GUI thread via sig_identify)."""
        if self._current is None or id(self._current) != self._identify_for:
            return  # stale — the user moved on to another entry
        self._identify_candidates = list(candidates or [])
        if not self._identify_candidates:
            self._identify_status.setText(
                tr("No results — try fewer/different keywords."))
            return
        for cand in self._identify_candidates:
            mins = cand.get("duration") or 0
            label = (f"{_clip_text(cand.get('title_cn') or cand.get('title') or '?', 110)}"
                     f"  [{cand.get('code', '?')}]"
                     + (f"  {mins // 60}m" if mins else ""))
            li = QListWidgetItem(label)
            li.setData(Qt.UserRole, cand)
            li.setToolTip(_plain_markup(_clip_text(cand.get("title") or "", 200)))
            self._identify_results.addItem(li)
            thumb = cand.get("poster") or ""
            if thumb:
                self._thumb_rows.setdefault(thumb, []).append(li)
                self._manager.fetch_artwork(thumb, self._on_identify_thumb)
        self._identify_status.setText(
            tr("Click the correct match to apply it."))

    def _on_identify_thumb(self, url: str, path: Optional[str]) -> None:
        # Worker thread -> GUI thread.
        if path:
            self.sig_thumb.emit(url, path)
        else:
            self.sig_thumb.emit(url, None)

    def _apply_identify_thumb(self, url: str, path: Optional[str]) -> None:
        rows = self._thumb_rows.pop(url, [])
        if not path:
            return
        pm = QPixmap(path)
        if pm.isNull():
            return
        pm = pm.scaledToHeight(72, Qt.SmoothTransformation)
        icon = QIcon(pm)
        for li in rows:
            li.setIcon(icon)

    def _on_pick_candidate(self, li: QListWidgetItem) -> None:
        """User clicked a candidate: persist + apply the manual match."""
        if self._current is None:
            return
        cand = li.data(Qt.UserRole) or {}
        poster = str(cand.get("poster") or "")
        if poster.endswith("cover-t.jpg"):
            poster = poster[:-len("cover-t.jpg")] + "cover.jpg"
        payload = {
            "provider": "manual",
            "code": str(cand.get("code") or ""),
            "title": str(cand.get("title_cn") or ""),
            "original_title": str(cand.get("title") or ""),
            "poster": poster,
        }
        duration = int(cand.get("duration") or 0)
        if duration:
            payload["duration_min"] = duration // 60
        self._manager.set_entry_override(self._current, payload)
        self._apply_override(payload)
        self._identify_w.hide()

    def _apply_override(self, payload: Dict[str, Any]) -> None:
        """Refresh the panel after an override was persisted (pick/reload)."""
        item = self._current
        if item is None:
            return
        t2 = (str(payload.get("display_title") or "")
              or str(payload.get("original_title") or "")
              or str(payload.get("title") or ""))
        self.subtitle.setText(_clip_text(t2, 200))
        self.title2_found.emit(item, t2)
        poster = str(payload.get("poster") or "")
        if poster:
            # Replace whatever artwork state with the matched cover.
            item.backdrop = ""
            self._expected_artwork_url = poster
            self._show_still("")
            self._set_backdrop_state(tr('Loading artwork…'))
            self._artwork_pm = None  # the previous cover must not come back on a resize
            self._scale_backdrop()
            self._manager.fetch_artwork(poster, self._on_artwork)
            self.artwork_found.emit(item, poster)
        self._identify_clear.setVisible(True)
        self._translate_for = 0

    def _on_clear_match(self) -> None:
        if self._current is None:
            return
        self._manager.clear_entry_override(self._current)
        self.title2_found.emit(self._current, "")
        self.artwork_reset.emit(self._current)
        self.subtitle.setText("")
        self._set_backdrop_state(tr('No artwork available'))
        self._show_still("")
        self._artwork_pm = None  # the cleared cover must not come back on a resize
        self._scale_backdrop()
        self._expected_artwork_url = ""
        if not getattr(self._current, "synopsis", ""):
            self.synopsis.setText(tr("No metadata found — try 🔍 Identify to search by title."))
        self._identify_clear.setVisible(False)

    def _on_translate_clicked(self) -> None:
        """On-demand AI translation of the entry name, cached as an override.

        Off the GUI thread (LLM round trip), marshalled back via sig_translated.
        Never automatic — one call per click, per entry (API-spend guard)."""
        item = self._current
        if item is None or self._translate_for:
            return
        cfg = self._llm_config_fn() if callable(self._llm_config_fn) else None
        if cfg is None or not getattr(cfg, "api_key", ""):
            return  # button is hidden in this state anyway
        name = getattr(item, "name", "")
        if not name:
            return
        self._translate_for = id(item)
        self.translate_btn.setEnabled(False)
        self.subtitle.setText(tr("Translating…"))

        def _work() -> None:
            text = ""
            try:
                from agent.llm import create_llm_client
                client = create_llm_client(cfg)
                reply = client.chat(
                    [{"role": "user", "content":
                      "Translate the following video title to English. "
                      "Output ONLY the translation — no quotes, no notes.\n\n"
                      + name[:500]}],
                    effort="low",
                    model=getattr(cfg, "fast_model", "") or None,
                )
                text = (getattr(reply, "content", "") or "").strip()
            except Exception:
                logger.exception("IPTV title translation failed")
            self.sig_translated.emit(text[:200])

        threading.Thread(target=_work, daemon=True).start()

    def _on_translated(self, text: str) -> None:
        was_for = self._translate_for
        self._translate_for = 0
        self.translate_btn.setEnabled(True)
        item = self._current
        if item is None or id(item) != was_for or was_for == 0:
            return  # stale or already switched
        if not text:
            self.subtitle.setText(tr(
                "Translation failed — check the AI key in Settings."))
            return
        # Merge into the entry's override (an Identify poster survives this).
        self._manager.set_entry_override(item, {"display_title": text})
        self._apply_override({"display_title": text})

    def _on_episode(self, li: QListWidgetItem) -> None:
        ep = li.data(Qt.UserRole)
        if ep is not None:
            self.play_requested.emit(ep)

    def _on_download_clicked(self) -> None:
        if self._current is not None:
            self.download_requested.emit(self._current)

    def _episode_menu(self, pos: QPoint) -> None:
        """Right-click an episode row: download that episode or the whole
        season it belongs to (season stored on the row at build time)."""
        li = self.episodes.itemAt(pos)
        if li is None:
            return
        ep = li.data(Qt.UserRole)
        season = li.data(Qt.UserRole + 1)
        if ep is None:
            return  # season header / guide row — nothing to download
        menu = QMenu(self.episodes)
        act_ep = menu.addAction(tr('⬇ Download episode'))
        act_season = menu.addAction(f"⬇ Download Season {season:02d}")
        chosen = menu.exec(self.episodes.viewport().mapToGlobal(pos))
        if chosen == act_ep:
            self.download_requested.emit((ep, self._current))
        elif chosen == act_season:
            self.download_season_requested.emit(self._current, season)

    def _on_play_clicked(self) -> None:
        if self._current is not None:
            self.play_requested.emit(self._current)

    def _on_close(self) -> None:
        """Hide the panel — the host tab also clears the grid selection."""
        self.hide()
        self.closed.emit()


# ---------------------------------------------------------------------------
# Main IPTV tab
# ---------------------------------------------------------------------------

class IPTVTab(QWidget):
    """The top-level IPTV tab."""

    def __init__(self, config: DeeptorrentConfig, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._config = config
        self._signals = _IPTVSignals()
        self._signals.progress.connect(self._on_progress)
        self._signals.load_done.connect(self._on_load_done)
        self._signals.artwork_ready.connect(self._on_artwork_ready)
        self._signals.metadata_ready.connect(self._on_metadata_ready)
        self._signals.search_done.connect(self._on_search_results)
        self._signals.status.connect(self._on_status)
        self._signals.player_state.connect(self._on_player_state)
        self._signals.player_position.connect(self._on_player_position)
        self._signals.player_error.connect(self._on_player_error)
        self._signals.auto_refresh_done.connect(self._on_auto_refresh_done)

        self._manager = IPTVManager(
            sources=[_source_from_config(s) for s in config.iptv.sources],
            tmdb_api_key=config.iptv.tmdb_api_key,
            data_dir=config.iptv.cache_dir or None,
            cache_seconds=config.iptv.cache_seconds,
            hwdec=config.iptv.hwdec,
            tpdb_api_key=config.iptv.tpdb_api_key,
            framegrab_posters=config.iptv.framegrab_posters,
            stashdb_api_key=config.iptv.stashdb_api_key,
            omdb_api_key=config.iptv.omdb_api_key,
            fanarttv_api_key=config.iptv.fanarttv_api_key,
            enable_javbus=config.iptv.enable_javbus,
            enable_javlibrary=config.iptv.enable_javlibrary,
            enable_fanza=config.iptv.enable_fanza,
            enable_wikipedia=config.iptv.enable_wikipedia,
            enable_missav=config.iptv.enable_missav,
            cache_limit_mb=config.iptv.cache_limit_mb,
            epg_url=config.iptv.epg_url,
            enable_epg=config.iptv.enable_epg,
            xtream_series_concurrency=config.iptv.xtream_series_concurrency,
        )
        # The list order the user picked last time (a view rule).
        self._manager.set_sort_mode(getattr(config, "ui_iptv_sort", "") or "")
        # LAN sharing follows the config from the start (it is off unless the
        # user turned it on).
        self._apply_sharing()
        # Guides go stale independently of playlist refreshes — re-fetch any
        # guide older than 6h, checked hourly.
        self._epg_refresh_timer = QTimer(self)
        self._epg_refresh_timer.setInterval(3600_000)
        self._epg_refresh_timer.timeout.connect(
            lambda: self._manager.maybe_refresh_epg())
        self._epg_refresh_timer.start()
        # Per-source auto refresh (each source's "Auto-refresh: N min"):
        # once a minute the manager is asked which sources are due. The
        # check is a few dict lookups; a due source is refreshed on the
        # manager's own worker — never on this thread.
        self._auto_refresh_failed: Dict[str, bool] = {}   # "refresh failed" before the run
        self._auto_refresh_timer = QTimer(self)
        self._auto_refresh_timer.setInterval(60_000)
        self._auto_refresh_timer.timeout.connect(self._auto_refresh_tick)
        self._auto_refresh_timer.start()
        self._current_section = SECTION_LIVE
        self._current_category = ""
        self._current_year = ""  # set when a year node is selected
        # Which source the content pane is showing. Every enabled source is
        # loaded and listed in the tree; this is just the current view.
        self._current_source_id = ""
        # Content signature of the playlist currently backing the grid +
        # sidebar (see manager._playlist_signature): an unchanged fresh
        # publish skips both rebuilds — the double populate (cache copy +
        # fresh copy) was a full 74k-row GUI freeze twice per refresh.
        self._shown_playlist_sig = ""
        self._shown_playlist: Any = None   # the VERY objects the grid shows
        self._sidebar_sigs: Dict[str, str] = {}
        self._sidebar_sources: List[tuple] = []   # (id, name) of the sources the tree was built from, in order
        # Sources still loading (drives the load progress bar's visibility
        # together with the chunked grid-build stage).
        self._sources_loading = False
        # Monotonic guard so a slow search_async result never overwrites a
        # newer query's results.
        self._search_seq = 0
        self._results_shown = False       # the pane shows search RESULTS, not a section
        self._status_before_search = ""   # what the status line said before the last search
        self._search_status_seq = None    # … and which search its "Searching…" belongs to
        # Folder-scoped search: the tree key of the last node the user actually
        # entered (source/section/category/year/bulk). When the scope toggle is
        # on, the search box filters only the items under this node.
        self._scope_key: Optional[tuple] = None
        self._scope_label: str = ""
        # Download Manager engine (wired by MainWindow via set_download_engine)
        # — VOD downloads from the grid/detail panel go through it.
        self._dl_engine: Any = None
        self._build_ui()
        self._populate_source_dropdown()
        # Show the source tree straight away (nodes read "loading…" until
        # their playlist lands), then load every enabled source in the
        # background — the first to arrive becomes the visible one.
        self._rebuild_sidebar()
        if any(s.enabled for s in self._manager.sources):
            self._refresh()

    # -- UI construction -----------------------------------------------------
    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)

        # --- Toolbar (in a widget so fullscreen mode can hide it) ---
        # ResponsiveRow: the row's ~1140px of button minimums must not
        # become the window's minimum — optional buttons overflow into a
        # "⋯" menu instead (attached at the end of _build_ui).
        self._toolbar_w = ResponsiveRow()
        toolbar = QHBoxLayout(self._toolbar_w)
        toolbar.setContentsMargins(0, 0, 0, 0)
        toolbar.setSpacing(6)
        self._source_combo = QComboBox()
        self._source_combo.setMinimumWidth(180)
        self._source_combo.currentTextChanged.connect(self._on_source_changed)
        toolbar.addWidget(_PlainLabel(tr('Source:')))
        toolbar.addWidget(self._source_combo)

        self._refresh_btn = QPushButton(tr('⟳'))
        self._refresh_btn.setToolTip(tr('Refresh playlist'))
        self._refresh_btn.clicked.connect(self._refresh)
        toolbar.addWidget(self._refresh_btn)

        self._search = QLineEdit()
        self._search.setPlaceholderText(tr('Search channels, movies, series…'))
        # Debounce: searching 50k entries on every keystroke stutters the UI.
        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(300)
        self._search_timer.timeout.connect(lambda: self._on_search(self._search.text()))
        self._search.textChanged.connect(lambda _t: self._search_timer.start())

        # Folder scope for the search box. With 50k-entry providers a global
        # search buries the handful of hits inside the folder the user is
        # browsing — toggled on, the query runs only within the tree node
        # clicked last (source, section, category, year or bulk slice).
        self._scope_btn = QPushButton(tr('📍 Folder'))
        self._scope_btn.setCheckable(True)
        self._scope_btn.setToolTip(
            tr("Search only inside the folder selected in the tree (subfolders "
               "included). Off = search the whole playlist."))
        self._scope_btn.toggled.connect(self._on_scope_toggled)
        toolbar.addWidget(self._scope_btn)

        # "✗ Hide dead": leaves out what the last stream check found dead
        # (Play menu → Stream Check). A view filter, like the search box —
        # the playlist itself is never touched.
        self._hide_dead_btn = QPushButton(tr('✗ Hide dead'))
        self._hide_dead_btn.setCheckable(True)
        self._hide_dead_btn.setToolTip(tr(
            "Leave out the streams the last stream check found dead, missing, "
            "blocked or refused. Check streams in the Play menu."))
        self._hide_dead_btn.toggled.connect(self._on_hide_dead_toggled)
        toolbar.addWidget(self._hide_dead_btn)

        # Order of the lists: as the provider lists them (default), by
        # channel number, or A to Z. A view choice (iptv.visibility) — the
        # playlist keeps its own order.
        self._sort_btn = QPushButton(tr('↕ Sort'))
        self._sort_btn.setToolTip(tr('Order of the channel list'))
        self._sort_btn.clicked.connect(self._show_sort_menu)
        toolbar.addWidget(self._sort_btn)
        self._sort_menu = QMenu(self._sort_btn)
        self._sort_actions: Dict[str, Any] = {}
        for mode, label in (
                (iptv_visibility.SORT_PLAYLIST, tr('Provider order')),
                (iptv_visibility.SORT_CHNO, tr('Channel number')),
                (iptv_visibility.SORT_NAME, tr('Name A–Z'))):
            act = self._sort_menu.addAction(label)
            act.setCheckable(True)
            act.triggered.connect(lambda _checked=False, m=mode: self._set_sort_mode(m))
            self._sort_actions[mode] = act
        toolbar.addWidget(self._search, 1)

        self._view_grid_btn = QPushButton(tr('▦ Grid'))
        self._view_grid_btn.setObjectName("btn_accent")
        self._view_grid_btn.setToolTip(tr('Show content as poster tiles'))
        self._view_grid_btn.clicked.connect(lambda: self._set_view("grid"))
        toolbar.addWidget(self._view_grid_btn)

        self._view_list_btn = QPushButton(tr('≡ List'))
        self._view_list_btn.setToolTip(tr('Show content as a details list'))
        self._view_list_btn.clicked.connect(lambda: self._set_view("list"))
        toolbar.addWidget(self._view_list_btn)

        self._open_file_btn = QPushButton(tr('▶ Open File'))
        self._open_file_btn.setToolTip(tr('Play a local video file'))
        self._open_file_btn.clicked.connect(self._open_local_file)
        toolbar.addWidget(self._open_file_btn)

        self._settings_btn = QPushButton(tr('⚙'))
        self._settings_btn.setToolTip(tr('IPTV Settings'))
        toolbar.addWidget(self._settings_btn)
        layout.addWidget(self._toolbar_w)

        # Section quick-jump chips (v5.1): Live / Movies / Series / Favorites /
        # Recent for the CURRENT source — one click instead of digging the
        # tree. The tree stays for categories/years; chips are the fast lane.
        self._section_chips_w = QWidget()
        chips_row = QHBoxLayout(self._section_chips_w)
        chips_row.setContentsMargins(2, 0, 2, 0)
        chips_row.setSpacing(6)
        self._section_chip_btns = {}
        layout.addWidget(self._section_chips_w)

        # --- Body: splitter sidebar | content | player ---
        splitter = QSplitter(Qt.Horizontal)

        # Sidebar (grouping picker + section/category tree).
        sidebar = QWidget()
        sb_layout = QVBoxLayout(sidebar)
        sb_layout.setContentsMargins(0, 0, 0, 0)
        group_row = QHBoxLayout()
        group_row.setContentsMargins(4, 2, 4, 2)
        group_row.addWidget(_PlainLabel(tr('Group:')))
        self._group_combo = QComboBox()
        self._group_combo.addItem(tr('Categories'), "category")
        self._group_combo.addItem(tr('Years'), "year")
        self._group_combo.setToolTip(
            tr('Group Movies/Series by provider category or by release year'))
        gidx = self._group_combo.findData(self._group_mode())
        self._group_combo.setCurrentIndex(gidx if gidx >= 0 else 0)
        # Connect after setCurrentIndex so restoring the saved mode doesn't
        # fire a spurious change (which would re-save the config).
        self._group_combo.currentIndexChanged.connect(self._on_group_mode_changed)
        group_row.addWidget(self._group_combo, 1)
        sb_layout.addLayout(group_row)
        self._tree = QTreeWidget()
        self._tree.setHeaderHidden(True)
        self._tree.setMinimumWidth(160)
        self._tree.itemClicked.connect(self._on_tree_click)
        sb_layout.addWidget(self._tree)
        splitter.addWidget(sidebar)
        self._sidebar = sidebar

        # Content area: just the stacked grid/list. The detail/metadata panel
        # is no longer wedged under the grid (which used to squeeze the other
        # posters) — it now floats as a separate zone over the player pane and
        # hides as soon as playback starts (see _hide_detail_for_playback).
        content = QWidget()
        cl_layout = QVBoxLayout(content)
        cl_layout.setContentsMargins(0, 0, 0, 0)
        self._grid = ContentGrid(self._manager)
        self._list = ContentList(self._manager)
        self._stack = QStackedWidget()
        self._stack.addWidget(self._grid)
        self._stack.addWidget(self._list)
        self._stack.setCurrentWidget(self._grid)
        cl_layout.addWidget(self._stack)
        splitter.addWidget(content)
        self._content = content

        # Chunked grid build drives the "Building grid i/N" load stage.
        self._grid.grid_progress.connect(self._on_grid_progress)

        # Player pane.
        player_col = QWidget()
        pl_layout = QVBoxLayout(player_col)
        pl_layout.setContentsMargins(0, 0, 0, 0)
        self._player = PlayerWidget(self._manager, self._config)
        self._player.sig_fullscreen.connect(self._on_player_fullscreen)
        self._player.sig_pure.connect(self._on_player_pure)
        self._player.sig_compact.connect(self._on_player_compact)
        self._player.sig_retry.connect(self._grid.set_retry_count)
        # Player state → IPTVTab so it can stop the loading pulse / set the
        # playing marker on the grid. (_signals.player_state is the agent
        # bridge path; this is the direct GUI path that actually fires.)
        self._player.sig_state.connect(self._on_player_state)
        self._player.sig_error.connect(self._on_player_error)
        self._player.sig_playback_started.connect(self._on_playback_started)
        self._player.sig_streams_closed.connect(self._on_streams_closed)
        # Alternate feeds (iptv.alternates): the status line names the source
        # a switched channel now comes from, and a session refusal may have
        # this tab refresh the source's playlist once.
        self._player.feed_switched.connect(self._on_feed_switched)
        self._player._session_refresh_fn = self._refresh_source_for
        self._signals.source_refreshed.connect(self._on_source_refreshed)
        pl_layout.addWidget(self._player)
        # Poster right-click → "Play in matrix slot ▸" (A1, B2…): the
        # player's multiview grid, only while it is showing.
        self._grid.set_matrix_provider(self._player._matrix_grid_showing)
        splitter.addWidget(player_col)

        # Detail/metadata panel — a separate zone that takes over the player's
        # whole picture area. It shows on selection, disappears when content
        # starts playing, and — selected again while something IS playing —
        # covers the picture until the user closes it.
        # The LLM accessor closure reads the LIVE config so Translate appears
        # as soon as an AI key is configured (reload_config replaces _config).
        self._detail = DetailPanel(
            self._manager,
            llm_config_fn=lambda: (
                self._config.llm
                if getattr(self._config.llm, "api_key", "") else None))
        self._detail.play_requested.connect(self._play_item)
        self._detail.artwork_found.connect(self._grid.apply_external_artwork)
        self._detail.artwork_reset.connect(self._grid.reset_tile_artwork)
        self._detail.title2_found.connect(self._grid.set_tile_title2)
        self._detail.guide_changed.connect(self.refresh_guide)
        self._detail.logo_changed.connect(self._on_logo_changed)
        self._detail.closed.connect(self._on_detail_closed)
        self._detail.download_requested.connect(self._on_download_requested)
        self._detail.download_season_requested.connect(self._download_season)
        self._grid.download_requested.connect(self._on_download_requested)
        self._list.download_requested.connect(self._on_download_requested)
        self._detail.setParent(self._player)
        self._detail.hide()
        self._player.video_stack.installEventFilter(self)
        self._player.mv_btn.toggled.connect(self._on_multiview_shown)
        # Content needs enough width for a 3×3 poster grid; the player pane
        # gets the remainder. Sidebar stays narrow (tree only).
        splitter.setStretchFactor(0, 1)
        splitter.setStretchFactor(1, 4)
        splitter.setStretchFactor(2, 5)
        splitter.setSizes([160, 560, 720])
        self._splitter = splitter

        # Show/hide toggles for the two browser panes — dragging the splitter
        # all the way left used to be the only way to close them. Wired after
        # the panes exist, so the initial setChecked(True) emits nothing.
        self._pane_widths: Dict[QWidget, int] = {}
        self._sidebar_btn = QPushButton(tr('🗂 Tree'))
        self._sidebar_btn.setCheckable(True)  # unchecked = hidden (default below)
        self._sidebar_btn.setToolTip(tr('Show/hide the category tree (left pane)'))
        self._content_btn = QPushButton(tr('🖼 Content'))
        self._content_btn.setCheckable(True)
        self._content_btn.setToolTip(tr('Show/hide the channels/posters area'))
        idx = toolbar.indexOf(self._view_grid_btn)
        toolbar.insertWidget(idx, self._sidebar_btn)
        toolbar.insertWidget(idx + 1, self._content_btn)
        self._sidebar_btn.toggled.connect(self._toggle_sidebar)
        self._content_btn.toggled.connect(self._toggle_content)
        # Player-first layout: both browser panes start CLOSED — the toolbar
        # toggles re-open them at the default widths (seeded below, since a
        # pane hidden from birth has never reported a width to remember).
        self._pane_widths[self._sidebar] = 160
        self._pane_widths[self._content] = 560
        self._sidebar.setVisible(False)
        self._content.setVisible(False)

        layout.addWidget(splitter, 1)

        # --- Status bar (in a widget so fullscreen mode can hide it) ---
        self._status_w = QWidget()
        status = QHBoxLayout(self._status_w)
        status.setContentsMargins(0, 0, 0, 0)
        self._status_lbl = _PlainLabel(tr('Ready'))
        self._status_lbl.setStyleSheet(scale_qss("color: #ffffff; font-size: 17px;"))
        status.addWidget(self._status_lbl)
        status.addStretch()
        # (The old artwork-sweep indicator is gone with the sweep itself —
        # artwork now resolves for the visible window, which needs no
        # hours-long progress bar.)
        self._progress = QProgressBar()
        self._progress.setMaximumWidth(240)
        self._progress.setMaximumHeight(14)
        self._progress.hide()
        status.addWidget(self._progress)
        layout.addWidget(self._status_w)

        # Wire content activation -> play/detail.
        self._grid.itemActivated.connect(self._on_item_activated)
        self._grid.itemSelected.connect(self._on_item_selected)
        self._list.itemActivated.connect(self._on_item_activated)
        # A favorite is never hidden by a source's hide patterns: toggling
        # one may change what the view lists.
        self._grid.favorite_toggled.connect(self._on_favorite_toggled)
        self._list.favorite_toggled.connect(self._on_favorite_toggled)
        self._rules_version = self._manager.view_version   # nothing to catch up with
        self._sync_sort_menu()

        # Narrow windows: the toolbar's button minimums sum to ~1140px, which
        # used to lock the whole window wide. Optional buttons collapse into
        # a "⋯" menu in hide-first order — the source picker and search box
        # always stay on the row.
        self._toolbar_overflow = OverflowRow(self._toolbar_w, (
            self._open_file_btn, self._settings_btn, self._refresh_btn,
            self._scope_btn, self._hide_dead_btn, self._sort_btn,
            self._sidebar_btn,
            self._content_btn, self._view_list_btn, self._view_grid_btn,
        ))
        # Live status text must not grow the window's minimum width.
        shrink_label(self._status_lbl)

    # -- sources -------------------------------------------------------------
    def _populate_source_dropdown(self) -> None:
        self._source_combo.blockSignals(True)
        self._source_combo.clear()
        for s in self._manager.sources:
            if s.enabled:
                self._source_combo.addItem(s.name, s.id)
        self._source_combo.blockSignals(False)

    def _sync_source_combo(self, source_id: str) -> None:
        idx = self._source_combo.findData(source_id)
        if idx >= 0 and idx != self._source_combo.currentIndex():
            self._source_combo.blockSignals(True)
            self._source_combo.setCurrentIndex(idx)
            self._source_combo.blockSignals(False)

    def _on_source_changed(self, _name: str) -> None:
        """Dropdown is a jump, not a reload: every source is already loaded."""
        sid = self._source_combo.currentData()
        if not sid:
            return
        self._current_source_id = sid
        self._manager.set_active_source(sid)
        self._current_category = ""
        self._current_year = ""
        # Folder-search scope follows the jump: it now points at this
        # source's current section, not a folder of the previous source.
        self._scope_key = (sid, self._current_section, "")
        self._scope_label = self._scope_label_for(sid, self._current_section)
        self._update_search_placeholder()
        self._select_tree_node((sid, self._current_section, ""))
        self._show_section(self._current_section, "", sid)
        self._rebuild_section_chips()

    def _refresh(self) -> None:
        """Load every enabled source in the background.

        Each one publishes its playlist as it lands, so the first provider is
        usable while the rest are still downloading."""
        sources = [s for s in self._manager.sources if s.enabled]
        if not sources:
            self._set_status("No source configured. Open Settings → IPTV to add one.")
            return
        self._progress.show()
        self._progress.setRange(0, 0)
        self._pending_sources = len(sources)
        self._sources_loading = True
        self._set_status(f"Loading {len(sources)} source(s)…"
                         if len(sources) > 1 else f"Loading {sources[0].name}…")
        self._manager.load_all_async(
            on_progress=lambda c, t: self._signals.progress.emit(c, t),
            on_done=lambda ok, pl: self._signals.load_done.emit(ok, pl),
        )

    def _auto_refresh_tick(self) -> None:
        """Once a minute: refresh the sources whose own interval has elapsed."""
        due = self._manager.auto_refresh_due()
        if not due:
            return
        # Whether each was already showing "refresh failed" — the only thing
        # about an UNCHANGED source that the status line may still need to say.
        self._auto_refresh_failed = {
            s.id: bool(getattr(self._manager.playlist_for(s.id), "stale", False))
            for s in due}
        self._manager.auto_refresh_async(
            due, on_done=lambda ok, pl: self._signals.auto_refresh_done.emit(ok, pl))

    def _on_auto_refresh_done(self, ok: bool, pl: Any) -> None:
        """A per-source auto refresh finished (IPTVManager.auto_refresh_async).

        Quiet by design: a source whose content did not change and whose
        "refresh failed" note did not move is left exactly as it is — grid,
        tree AND status line (a line that rewrites itself to "Loaded N
        entries" every hour while nothing happened reads as activity that
        is not there). Everything else goes through the one publish path
        every load takes."""
        sid = pl.source_id
        on_show = any(s.id == sid for s in self._manager.sources if s.enabled)
        sig = getattr(pl, "signature", "")
        if (on_show and sig and sig == self._sidebar_sigs.get(sid)
                and bool(getattr(pl, "stale", False)) == self._auto_refresh_failed.get(sid)):
            return
        self._on_load_done(ok, pl)

    # -- signal handlers (GUI thread) ----------------------------------------
    def _on_progress(self, count: int, total) -> None:
        if total:
            self._progress.setRange(0, total)
            self._progress.setValue(count)
        else:
            self._progress.setRange(0, 0)
        self._set_status(f"Loading… {count} entries")

    def _on_load_done(self, ok: bool, pl: Any) -> None:
        """One source finished. Others may still be loading behind it."""
        loaded = set(self._manager.loaded_source_ids())
        enabled = [s for s in self._manager.sources if s.enabled]
        remaining = [s for s in enabled if s.id not in loaded]
        # Disabled or deleted while its load was in flight: the loading state
        # below is still brought in step (this may be the last source that was
        # loading), but nothing of it goes on show and it never takes the
        # pane back.
        on_show = any(s.id == pl.source_id for s in enabled)
        stale_note = ""
        if getattr(pl, "stale", False):
            # Refresh failed; the manager kept the previous cached copy.
            stale_note = " (refresh failed — showing cached data)"
        if remaining:
            if on_show:
                source = next(s for s in enabled if s.id == pl.source_id)
                if pl.total == 0 or getattr(pl, "error", None):
                    prefix = _source_empty_message(source, pl)
                else:
                    prefix = (f"Loaded {pl.total} entries from "
                              f"{self._source_name(pl.source_id)}{stale_note}")
                self._set_status(f"{prefix} — {len(remaining)} source(s) still loading…")
            else:
                self._set_status(f"{len(remaining)} source(s) still loading…")
        else:
            self._sources_loading = False
            # The grid may still be draining its chunked build — its stage
            # owns the bar until the last chunk lands (whichever ends last
            # hides it).
            if not self._grid.is_populating():
                self._progress.hide()
            total = 0
            stale = []
            empty_messages = []
            for source in enabled:
                p = self._manager.playlist_for(source.id)
                if p is None:
                    continue
                total += p.total
                if p.stale:
                    stale.append(self._source_name(source.id))
                if p.total == 0 or getattr(p, "error", None):
                    message = _source_empty_message(source, p)
                    if message not in empty_messages:
                        empty_messages.append(message)
            if not enabled:
                # The publish that ended the sweep belonged to a source that
                # was removed meanwhile: the line must say what is true now.
                self._set_status("No source configured. Open Settings → IPTV to add one.")
            elif total == 0:
                self._set_status("; ".join(empty_messages) if empty_messages else
                                 "No entries loaded. Check the source URL/credentials "
                                 "in Settings → IPTV.")
            else:
                notes = []
                if stale:
                    notes.append("refresh failed for " + ", ".join(stale) +
                                 "; showing cached data")
                if empty_messages:
                    notes.extend(empty_messages)
                suffix = f" — {'; '.join(notes)}" if notes else ""
                self._set_status(f"Loaded {total} entries from "
                                 f"{len(enabled)} source(s){suffix}")
        if not on_show:
            return
        # The first source WITH CONTENT becomes the visible one. A failed or
        # empty one must not claim the pane and leave it empty while later
        # sources load (the status line carries its failure either way).
        first = not self._current_source_id
        if first:
            first = bool(ok and pl.total > 0 and pl.source_id)
            if first:
                self._current_source_id = pl.source_id
                # Search and the "current" playlist follow the source on show
                # (after a removal they still pointed at the removed one).
                self._manager.set_active_source(pl.source_id)
                self._sync_source_combo(pl.source_id)
        # Byte-identical republish (cache copy then unchanged fresh copy —
        # the common refresh case): skip BOTH the sidebar rebuild and the
        # grid rebuild. The double populate was two full 74k-row GUI freezes
        # per refresh for content that didn't change.
        sig = getattr(pl, "signature", "")
        # WHICH sources exist, under which name and in which order, is part of
        # the tree too. The skip is keyed per source, so a source that was
        # disabled, deleted, moved or renamed used to stay in the tree — or
        # stay missing — until some OTHER source's content changed (review of
        # the 10.0 hotfix).
        sources_now = [(s.id, s.name) for s in enabled]
        listing_changed = sources_now != self._sidebar_sources
        same_content = (bool(sig) and not first
                        and sig == self._sidebar_sigs.get(pl.source_id))
        unchanged = same_content and not listing_changed
        # The grid may skip a rebuild only for the VERY objects it shows: a
        # new object generation with equal content would leave it bound to
        # objects the manager no longer serves (the manager keeps the live
        # objects on identical content — this is the belt to that brace).
        same_objects = (sig == self._shown_playlist_sig
                        and pl is self._shown_playlist)
        if unchanged and (pl.source_id != self._current_source_id or same_objects):
            return
        self._sidebar_sigs[pl.source_id] = sig
        if listing_changed:
            self._rebuild_sidebar()      # a source was added, removed, moved or renamed: every node
        else:
            self._rebuild_sidebar(changed=pl.source_id)
        if first or pl.source_id == self._current_source_id:
            if same_content and same_objects:
                return                   # only the tree changed: the grid shows these very objects
            # A search still in flight was computed on the objects shown
            # BEFORE this publish; its late answer would rebind the grid to
            # them — objects the manager no longer serves (review of the 10.0
            # hotfix). `_show_section` is what spends it.
            results_were_shown = self._results_shown
            self._show_section(self._current_section, self._current_category,
                               self._current_source_id, year=self._current_year)
            query = self._search.text().strip()
            if query and results_were_shown:
                # The pane showed the RESULTS of the query in the box: run it
                # again on the new objects — the view was just replaced by
                # the unfiltered section. A query left in the box while the
                # user moved on to a folder stays where it is: the folder is
                # what is on show.
                self._on_search(query)

    def _source_name(self, source_id: str) -> str:
        for s in self._manager.sources:
            if s.id == source_id:
                return s.name
        return source_id

    def _on_artwork_ready(self, url: str, path: str) -> None:
        # Grid/list apply artwork via their own callbacks; this is a no-op hook.
        pass

    def _on_metadata_ready(self, key: str, meta: dict) -> None:
        pass

    def _on_grid_progress(self, done: int, total: int) -> None:
        """Chunked grid-build stage of the load progress (B3).

        The bar stays visible while rows are still building AND sources are
        still loading; whichever stage finishes last hides it."""
        if done >= total:
            if not self._sources_loading:
                self._progress.hide()
            return
        self._progress.setRange(0, max(1, total))
        self._progress.setValue(done)
        self._progress.show()

    def _on_status(self, msg: str) -> None:
        self._set_status(msg)

    def _on_player_state(self, state: str) -> None:
        self._set_status(f"Player: {state}")
        # NOTE: the backend emits "playing" immediately on loadfile, before the
        # stream is actually open — so we do NOT clear loading here. Real
        # playback-start is detected by _update_loading (buffer_status poll)
        # and signalled via sig_playback_started → _on_playback_started.
        if state in ("stopped", "ended", "idle"):
            # Clear both the loading pulse and the orange "Playing" marker.
            self._grid.set_loading_item(None)
            self._grid.set_playing_item(None)

    def _on_playback_started(self) -> None:
        """Real playback detected (buffer_status confirms time-pos advancing).
        Stop the loading pulse and mark the tile as playing."""
        self._grid.set_loading_item(None)
        if self._player._current_item is not None:
            self._grid.set_playing_item(self._player._current_item)

    def _on_player_position(self, pos: float, dur: float) -> None:
        pass

    def _on_player_error(self, msg: str) -> None:
        self._set_status(f"Player error: {_paint_text(msg)}")
        self._grid.set_loading_item(None)

    def _on_feed_switched(self, label: str, why: str) -> None:
        """The player opened the channel's next other address (the ordinary
        retries were spent): say where it comes from — a source name, never
        an address."""
        item = self._player._current_item
        name = _paint_text(getattr(item, "display_name", "") or getattr(item, "name", "") or "")
        self._set_status(tr('No answer from {name} — trying it via {source} ({why}).').format(
            name=name, source=_paint_text(label), why=why))

    def _refresh_source_for(self, item: Any) -> bool:
        """The provider refused the stream as a session problem (401/403/407/
        458): refresh the channel's OWN source once, off this thread, and
        replay the channel with the address that comes back
        (``_on_source_refreshed``). False when there is nothing to refresh."""
        sid = self._manager.source_id_of(item)
        src = next((s for s in self._manager.sources if s.id == sid and s.enabled), None)
        if src is None or src.kind == "local_folder":
            return False
        self._manager.load_source_async(
            src, on_done=lambda ok, pl: self._signals.source_refreshed.emit(
                (ok, pl)),
            use_cache=False)
        return True

    def _on_source_refreshed(self, payload: tuple) -> None:
        """The source of the channel on show was refreshed for a session
        refusal. The lists follow the refreshed copy whatever happened
        meanwhile — the publish every load makes (a Retry pressed while the
        source reloaded used to leave them stale). The channel is played
        again with the address that came back when it is still the one on
        show AND its failure is what is on show (the error screen, nothing
        retrying). Otherwise nothing is interrupted: a Retry takes the
        channel from the refreshed copy itself (``PlayerWidget._retry``)."""
        ok, pl = payload
        player = self._player
        self._on_load_done(ok, pl)
        shown = player._current_item
        if shown is None or getattr(pl, "source_id", "") != self._manager.source_id_of(shown):
            return                        # the user moved on
        fresh = entry_in(pl, shown)       # live, a film or a series
        name = _paint_text(self._source_name(pl.source_id))
        if fresh is None:
            note = tr('{source} was refreshed — this channel is no longer in it.')
        elif player._feed is not None and player._feed is not player._session_refresh_feed:
            # The user picked another of the channel's addresses meanwhile
            # (the error screen's button): that one keeps playing.
            note = tr('{source} was refreshed — the channel keeps playing from its other address.')
        elif getattr(fresh, "url", "") == getattr(shown, "url", ""):
            note = tr('{source} was refreshed — this channel’s address did not change.')
        elif player.error_overlay.isHidden() or player._error_retry_pending:
            # A new address, but this channel is playing — or an attempt of
            # its own is under way (a Retry pressed meanwhile). That goes on.
            note = tr('{source} was refreshed — this channel has a new address.')
        else:
            self._play_item(fresh)
            # The replay is this feature's own doing, not a new playback: a
            # refusal of the new address does not earn the channel a second
            # reload (a provider that changes addresses on every download
            # would otherwise be reloaded without end).
            player._session_refreshed = True
            return
        self._set_status(note.format(source=name))

    def _on_streams_closed(self) -> None:
        """Force-stop finished: every provider playback connection is closed
        (main player backend destroyed, grid tiles torn down, recorder
        stopped) and the player is fully idle."""
        self._set_status(tr("All provider streams closed — playback "
                            "connections released."))
        self._grid.set_loading_item(None)
        self._grid.set_playing_item(None)

    def sync_fullscreen_chrome(self, on: bool) -> None:
        """Force the chrome to match the window's real fullscreen state.

        Called by MainWindow.changeEvent: the window can leave fullscreen
        without the player knowing (OS shortcuts, showNormal() from the tray
        / open-target / agent-playback paths), and the menu bar would stay
        hidden forever."""
        self._on_player_fullscreen(on)
        if not on:
            # A stale pure layer must not keep the activity rail hidden —
            # _set_controls_autohide(False) clears the flag directly,
            # without the sig_pure round-trip.
            self._on_player_pure(False)
        self._player._set_controls_autohide(on)

    def _on_player_pure(self, on: bool) -> None:
        """Collapse/restore the chrome REGULAR fullscreen keeps (the main
        window's activity rail + agent side panel) for the pure layer."""
        chrome = getattr(self.window(), "set_video_pure_chrome", None)
        if chrome is not None:
            try:
                chrome(on)
            except Exception:
                pass

    def _on_player_compact(self, on: bool) -> None:
        """Collapse chrome around the existing surface for compact host mode.

        Unlike conventional PiP this never reparents or recreates ``surface``;
        the whole top-level host is resized and Windows topmost state is changed
        through SetWindowPos by PlayerWidget.
        """
        self._on_player_fullscreen(on)

    def _on_player_fullscreen(self, on: bool) -> None:
        """Hide/show everything around the player so fullscreen is video-only.

        The video widget itself can't be detached into its own window (the
        mpv/VLC embed is tied to its native winId), so instead the tab and
        main-window chrome collapse around it."""
        for w in (self._toolbar_w, self._section_chips_w, self._sidebar,
                  self._content, self._status_w):
            w.setVisible(not on)
        # The metadata overlay is part of the player pane — collapse it too so
        # fullscreen is video-only, but remember whether it was open so it can
        # come back when fullscreen exits (it hides on play anyway).
        if on:
            self._detail_was_visible = self._detail.isVisible()
            self._detail.hide()
        elif getattr(self, "_detail_was_visible", False):
            self._detail.show()
            self._layout_detail_overlay()
            self._detail_was_visible = False
        # Also hide the main window's menu bar (best-effort). The main tab
        # bar is NOT touched: it is permanently hidden (navigation lives in
        # the menus), and un-hiding it on the way out of fullscreen left an
        # empty strip under the menu bar.
        win = self.window()
        try:
            menubar = win.menuBar() if hasattr(win, "menuBar") else None
            if menubar is not None:
                menubar.setVisible(not on)
            statusbar = win.statusBar() if hasattr(win, "statusBar") else None
            if statusbar is not None:
                statusbar.setVisible(not on)
            chrome = getattr(win, "set_video_fullscreen_chrome", None)
            if chrome is not None:
                chrome(on)
        except Exception:
            pass

    # -- detail/metadata overlay --------------------------------------------
    def eventFilter(self, obj, event):  # noqa: N802
        """Keep the info view glued to the player's picture area.

        The VIDEO STACK is watched, not the player: the stack also resizes
        when the control bar under it grows or shrinks (the now-playing
        strip, a status line that wraps), and during the player's own resize
        event the layout has not given the stack its new size yet."""
        if (obj is self._player.video_stack
                and event.type() in (QEvent.Resize, QEvent.Move)):
            self._layout_detail_overlay()
        return super().eventFilter(obj, event)

    def _layout_detail_overlay(self) -> None:
        """The info view takes over the player's WHOLE picture area.

        It never covers the control bar. It hides as soon as something starts
        playing (the player gets the area back); selected again while
        something IS playing, it covers the picture — raise_() puts it above
        the native mpv/VLC window — and playback goes on underneath until the
        user closes it."""
        vs = self._player.video_stack
        if vs is None:
            return
        # Position relative to the PlayerWidget (the detail's parent).
        origin = vs.mapTo(self._player, QPoint(0, 0))
        self._detail.setGeometry(origin.x(), origin.y(), vs.width(), vs.height())
        self._detail.raise_()

    # -- sidebar -------------------------------------------------------------
    _SECTIONS = [
        (SECTION_LIVE, "Live TV"),
        (SECTION_MOVIES, "Movies"),
        (SECTION_SERIES, "Series"),
        (SECTION_FAVORITES, "Favorites"),
        (SECTION_RECENT, "Recently Watched"),
    ]

    def _group_mode(self) -> str:
        """Sidebar grouping for VOD sections: "category" (default) or "year"."""
        return getattr(self._config.iptv, "vod_group_mode", "category")

    def _on_group_mode_changed(self, _idx: int) -> None:
        mode = self._group_combo.currentData() or "category"
        if mode == self._group_mode():
            return
        self._config.iptv.vod_group_mode = mode
        try:
            self._config.to_file(DeeptorrentConfig.default_config_path())
        except OSError:
            pass
        # A category selection doesn't translate to a year one — drop back to
        # the whole section under the new grouping.
        self._current_category = ""
        self._current_year = ""
        # The old scope node no longer exists under the new grouping.
        self._scope_key = (self._current_source_id or "", self._current_section, "")
        self._scope_label = self._scope_label_for(self._current_source_id,
                                                  self._current_section)
        self._update_search_placeholder()
        self._rebuild_sidebar()
        self._show_section(self._current_section,
                           source_id=self._current_source_id or None)

    def _tree_state(self) -> tuple:
        """Snapshot which nodes are expanded, keyed by their data tuple.

        The tree is rebuilt every time a source finishes loading, so without
        this the user's expansion and selection would be thrown away several
        times during startup."""
        expanded = set()

        def _walk(node: QTreeWidgetItem) -> None:
            data = node.data(0, Qt.UserRole)
            if data is not None and node.isExpanded():
                expanded.add(data)
            for i in range(node.childCount()):
                _walk(node.child(i))

        for i in range(self._tree.topLevelItemCount()):
            _walk(self._tree.topLevelItem(i))
        current = self._tree.currentItem()
        return expanded, (current.data(0, Qt.UserRole) if current else None)

    def _rebuild_sidebar(self, changed: Optional[str] = None) -> None:
        """Source -> Section -> Category.

        Every enabled source is listed at once (they all stay loaded), so
        moving between providers is just a click instead of a reload.

        ``changed`` is the id of the ONE source whose playlist just published:
        only its own top-level subtree is rebuilt then, in place. Building a
        big provider's subtree costs 0.3-0.4 s on the GUI thread (3,572
        categories, each with year nodes), and the startup sweep publishes
        several small sources right after the big one — each used to rebuild
        EVERY source again (measured 2026-12-12 under the app stylesheet:
        five full rebuilds, ~1 s of stalls right after launch)."""
        expanded, selected = self._tree_state()
        sources = [s for s in self._manager.sources if s.enabled]
        loaded = set(self._manager.loaded_source_ids())
        # With a single source the extra level is pure friction — expand it.
        only_one = len(sources) == 1
        ids = [s.id for s in sources]
        # What the tree was built from — the unchanged-content skip in
        # _on_load_done compares against it — and no skip record of a source
        # that is gone (it would match that source forever once re-enabled).
        self._sidebar_sources = [(s.id, s.name) for s in sources]
        for sid in [s for s in self._sidebar_sigs if s not in ids]:
            del self._sidebar_sigs[sid]

        if changed in ids and self._tree_top_level_ids() == ids:
            # In-place swap: same sources in the same order, one of them new.
            idx = ids.index(changed)
            # Qt moves the selection on to the next source when the removed
            # node was the CURRENT one (a nested current node just becomes
            # invalid); that node's key always survives the swap, so the
            # restore below brings the selection back either way.
            old = self._tree.takeTopLevelItem(idx)  # the tree no longer owns it
            del old                                 # ...so its subtree dies here
            top = QTreeWidgetItem([sources[idx].name])
            top.setData(0, Qt.UserRole, (changed, "", ""))
            self._tree.insertTopLevelItem(idx, top)
            self._fill_source_node(top, sources[idx], loaded, expanded, only_one)
        else:
            self._tree.clear()
            for src in sources:
                top = QTreeWidgetItem([src.name])
                top.setData(0, Qt.UserRole, (src.id, "", ""))
                self._tree.addTopLevelItem(top)
                self._fill_source_node(top, src, loaded, expanded, only_one)

        if selected is not None:
            self._select_tree_node(selected)
        self._rebuild_section_chips()

    def _tree_top_level_ids(self) -> List[str]:
        ids = []
        for i in range(self._tree.topLevelItemCount()):
            key = tuple(self._tree.topLevelItem(i).data(0, Qt.UserRole) or ())
            ids.append(key[0] if key else "")
        return ids

    def _fill_source_node(self, top: QTreeWidgetItem, src: Any, loaded: set,
                          expanded: set, only_one: bool) -> None:
        """Build one source's sections/categories under its (attached) node."""
        key = (src.id, "", "")
        if src.id not in loaded:
            top.setText(0, f"{src.name}  (loading…)")
            return
        pl = self._manager.playlist_for(src.id)
        # What the source lists for the user — its hide patterns (source
        # settings) may leave entries out of that.
        text = f"{src.name} ({self._manager.visible_total(src.id) if pl else 0})"
        hidden = self._manager.hidden_count(src.id) if pl else 0
        if hidden:
            text += " " + tr('— {n} hidden').format(n=hidden)
        top.setText(0, text)
        for sid, label in self._SECTIONS:
            sec_key = (src.id, sid, "")
            sec = QTreeWidgetItem([f"{label} ({self._section_count(sid, src.id)})"])
            sec.setData(0, Qt.UserRole, sec_key)
            top.addChild(sec)
            if sid in (SECTION_LIVE, SECTION_MOVIES, SECTION_SERIES):
                # Movies/Series sub-group each category by release year in
                # year mode. Years hang UNDER the category so the
                # provider's own separation (e.g. "Movie VOD" vs
                # "XXX VOD") survives; a year node is a 4-tuple
                # (src, section, category, year).
                by_year = (sid in (SECTION_MOVIES, SECTION_SERIES)
                           and self._group_mode() == "year")
                # One pass over the section — NOT years_for per category
                # (thousands of categories x the full section each time).
                year_map = (self._manager.years_by_category(sid, src.id)
                            if by_year else {})
                for cat in self._manager.categories_for(sid, src.id):
                    child = QTreeWidgetItem([f"{_paint_text(cat.name)} ({cat.count})"])
                    child.setData(0, Qt.UserRole, (src.id, sid, cat.name))
                    sec.addChild(child)
                    if by_year:
                        for yc in year_map.get(cat.name, []):
                            self._add_year_or_bulk_node(
                                child, src.id, sid, cat.name, yc, expanded)
                        child.setExpanded((src.id, sid, cat.name) in expanded)
                    else:
                        # Category mode: if the category itself is too
                        # large, add bulk children directly under it.
                        self._add_bulk_nodes_if_needed(
                            child, src.id, sid, cat.name, "",
                            cat.count, expanded)
            sec.setExpanded(sec_key in expanded)
        top.setExpanded(only_one or key in expanded
                        or src.id == self._current_source_id)

    def _add_year_or_bulk_node(self, parent: QTreeWidgetItem, src_id: str,
                               sid: str, cat_name: str, yc, expanded: set) -> None:
        """Add a year node under a category. If the year bucket has more than
        BULK_SIZE items, add numbered bulk children instead of making the year
        node a clickable leaf."""
        ynode = QTreeWidgetItem([f"{yc.name} ({yc.count})"])
        ynode.setData(0, Qt.UserRole, (src_id, sid, cat_name, yc.name))
        parent.addChild(ynode)
        self._add_bulk_nodes_if_needed(
            ynode, src_id, sid, cat_name, yc.name, yc.count, expanded)

    def _add_bulk_nodes_if_needed(self, parent: QTreeWidgetItem, src_id: str,
                                  sid: str, cat_name: str, year: str,
                                  count: int, expanded: set) -> None:
        """If ``count`` exceeds BULK_SIZE, add numbered bulk children under
        ``parent``. Each bulk node is a 5-tuple key
        (src, section, category, year, bulk_index) — 1-based."""
        if count <= BULK_SIZE:
            return
        n_bulks = (count + BULK_SIZE - 1) // BULK_SIZE
        for i in range(n_bulks):
            start = i * BULK_SIZE + 1
            end = min((i + 1) * BULK_SIZE, count)
            label = f"{start}\u2013{end}"  # en-dash
            bnode = QTreeWidgetItem([label])
            bnode.setData(0, Qt.UserRole,
                          (src_id, sid, cat_name, year, i + 1))
            parent.addChild(bnode)
        parent.setExpanded(tuple(parent.data(0, Qt.UserRole)) in expanded)

    def _select_tree_node(self, key: tuple) -> None:
        """Restore selection after a rebuild (no-op if the node is gone)."""
        def _walk(node: QTreeWidgetItem):
            if node.data(0, Qt.UserRole) == key:
                return node
            for i in range(node.childCount()):
                hit = _walk(node.child(i))
                if hit is not None:
                    return hit
            return None

        for i in range(self._tree.topLevelItemCount()):
            hit = _walk(self._tree.topLevelItem(i))
            if hit is not None:
                self._tree.setCurrentItem(hit)
                return

    def _section_count(self, sid: str, source_id: Optional[str] = None) -> int:
        if sid == SECTION_FAVORITES:
            return len(self._manager.favorites(source_id))
        if sid == SECTION_RECENT:
            return len(self._manager.recent_visible(source_id))
        return len(self._manager.items_for(sid, source_id=source_id))

    def _on_tree_click(self, item: QTreeWidgetItem, _col: int) -> None:
        data = item.data(0, Qt.UserRole)
        if data is None:
            return
        # Keys are 3-tuples (source/section/category nodes), 4-tuples
        # (year nodes under a category), or 5-tuples (bulk nodes under a
        # year or category). Pad so all unpack the same way.
        key = tuple(data)
        source_id, section, category = (key + ("", "", ""))[:3]
        year = key[3] if len(key) > 3 else ""
        bulk = key[4] if len(key) > 4 else 0
        if source_id and source_id != self._current_source_id:
            self._current_source_id = source_id
            self._manager.set_active_source(source_id)
            self._sync_source_combo(source_id)
        if not section:
            # Clicked the source itself — show its default section.
            item.setExpanded(not item.isExpanded())
            section, category, year = self._current_section, "", ""
            bulk = 0
        elif bulk == 0 and self._has_bulk_children(item):
            # Parent node with bulk children (category or year with >500
            # items) — expand/collapse instead of showing all items, so the
            # metadata scraper never processes tens of thousands of entries.
            item.setExpanded(not item.isExpanded())
            return
        self._current_section = section
        self._current_category = category
        self._current_year = year
        # Remember the entered node as the folder-search scope (label minus
        # its trailing count, e.g. "Movies (1234)" -> "Movies").
        self._scope_key = (source_id, section, category, year, bulk)[:5] \
            if year or bulk else (source_id, section, category)
        self._scope_label = re.sub(r"\s*\([^()]*\)\s*$", "",
                                   item.text(0)).strip() or item.text(0)
        self._update_search_placeholder()
        self._show_section(section, category, source_id, year=year, bulk=bulk)
        self._sync_section_chips()

    @staticmethod
    def _has_bulk_children(item: QTreeWidgetItem) -> bool:
        """True if any child of ``item`` is a bulk node (5-tuple key)."""
        for i in range(item.childCount()):
            child_key = tuple(item.child(i).data(0, Qt.UserRole) or ())
            if len(child_key) >= 5:
                return True
        return False

    # -- section quick-jump chips (v5.1) -------------------------------------
    def _rebuild_section_chips(self) -> None:
        """Rebuild the chip row for the current source (counts when loaded)."""
        for btn in self._section_chip_btns.values():
            btn.deleteLater()
        self._section_chip_btns = {}
        sid_source = self._current_source_id
        loaded = sid_source in self._manager.loaded_source_ids() if sid_source else False
        for sid, label in self._SECTIONS:
            btn = QPushButton(label)
            btn.setObjectName("chip_btn")
            btn.setCheckable(False)
            btn.setCursor(Qt.PointingHandCursor)
            if loaded:
                btn.setToolTip(f"{label} — {self._section_count(sid, sid_source)} items")
            else:
                btn.setToolTip(label)
                btn.setEnabled(False)
            btn.clicked.connect(lambda _c=False, s=sid: self._goto_section(s))
            self._section_chips_w.layout().addWidget(btn)
            self._section_chip_btns[sid] = btn
        self._section_chips_w.layout().addStretch(1)
        self._sync_section_chips()

    def _sync_section_chips(self) -> None:
        """Mark the chip matching the current section; none for sub folders."""
        for sid, btn in self._section_chip_btns.items():
            on = (sid == self._current_section and not self._current_category
                  and not self._current_year)
            if bool(btn.property("on")) != on:
                btn.setProperty("on", on)
                btn.style().unpolish(btn)
                btn.style().polish(btn)

    def _goto_section(self, sid: str) -> None:
        """Chip click: jump to a top-level section of the current source."""
        self._current_section = sid
        self._current_category = ""
        self._current_year = ""
        sid_source = self._current_source_id or None
        self._scope_key = (self._current_source_id, sid, "")
        self._scope_label = self._scope_label_for(self._current_source_id, sid)
        self._update_search_placeholder()
        self._show_section(sid, "", sid_source)
        self._select_tree_node((self._current_source_id, sid, ""))
        self._sync_section_chips()

    # -- content display -----------------------------------------------------
    def _show_section(self, section: str, category: str = "",
                      source_id: Optional[str] = None, year: str = "",
                      bulk: int = 0) -> None:
        source_id = source_id or self._current_source_id or None
        # A section (a folder, a source) is on show now — not search results,
        # and not the answer of a search that is still running: it was
        # started for the view before this one, and used to land on top of
        # the folder the user had just opened (a tree, dropdown or chip
        # click spent nothing; only a publish did).
        self._search_seq += 1
        self._results_shown = False
        if section == SECTION_FAVORITES:
            items = self._manager.favorites(source_id)
        elif section == SECTION_RECENT:
            # Recent is a list of dicts; surface as lightweight playable rows
            # — the ones the hide patterns leave, as in every other list.
            items = [Channel(id=r["item_id"], name=r["name"], url=r["url"], section=r["section"])
                     for r in self._manager.recent_visible(source_id)]
        else:
            items = self._manager.items_for(section, category, source_id=source_id,
                                            year=year)
        # Slice to the requested bulk (1-based index) when specified.
        if bulk > 0:
            start = (bulk - 1) * BULK_SIZE
            items = items[start:start + BULK_SIZE]
        items = self._folder_filter(items)
        self._set_content_items(items)
        # Record which playlist content the view now shows (skip-signal for
        # identical republishes — see _on_load_done).
        try:
            pl = self._manager.playlist_for(source_id) if source_id else \
                self._manager.current_playlist()
            self._shown_playlist_sig = getattr(pl, "signature", "") if pl else ""
            self._shown_playlist = pl if pl else None
        except Exception:
            self._shown_playlist_sig = ""
            self._shown_playlist = None

    def _set_content_items(self, items: List[Any]) -> None:
        """Populate only the visible view; the hidden one is filled lazily on
        view switch (populating both doubles the cost for huge playlists).

        ``items`` is what the view would show; with "✗ Hide dead" on, the
        entries the last stream check found dead are left out here."""
        self._view_items = items
        if self._hide_dead_btn.isChecked():
            items = [i for i in items if not self._is_dead(i)]
        self._current_items = items
        if self._stack.currentWidget() is self._grid:
            self._grid.set_items(items)
            self._list_synced = False
        else:
            self._list.set_items(items)
            self._grid_synced = False

    def _is_dead(self, item: Any) -> bool:
        """The last stream check found this entry's stream dead."""
        try:
            row = self._manager.item_health(item)
        except Exception:
            return False
        return bool(row) and row.get("status") in _DEAD_STATUSES

    def _on_hide_dead_toggled(self, on: bool) -> None:
        _toggle_accent(self._hide_dead_btn, on)
        # The view is rebuilt from what it was handed, not re-queried.
        self._set_content_items(getattr(self, "_view_items", []))

    def refresh_health(self) -> None:
        """A stream check changed verdicts: repaint the tiles (the painter
        reads each verdict as it paints), refresh the list's Status column
        and apply "✗ Hide dead" again."""
        self._grid.viewport().update()
        self._list.refresh_health()
        if self._hide_dead_btn.isChecked():
            self._set_content_items(getattr(self, "_view_items", []))

    def refresh_guide(self) -> None:
        """A guide mapping changed: ask the tiles and the visible rows for
        their “Now” line again at once, instead of on the next minute tick."""
        self._grid._update_epg_tiles(full=True)
        self._list._refresh_visible_epg()

    def _on_logo_changed(self, item: Any) -> None:
        """A channel's chosen logo changed: its tile drops what it had and
        asks for the new one at once (the next scroll would be too late)."""
        self._grid.reset_tile_artwork(item)
        self._grid._load_visible_artwork()
        self._grid.viewport().update()

    # -- view rules: hide patterns of a source, order of the lists -----------
    def _show_sort_menu(self) -> None:
        self._sort_menu.popup(self._sort_btn.mapToGlobal(QPoint(0, self._sort_btn.height())))

    def _sync_sort_menu(self) -> None:
        for mode, act in self._sort_actions.items():
            act.setChecked(mode == self._manager.sort_mode)

    def _set_sort_mode(self, mode: str) -> None:
        """Sort menu: apply the order, remember it for the next launch, and
        show the folder on show again in it."""
        if not self._manager.set_sort_mode(mode):
            return
        self._config.ui_iptv_sort = mode     # saved with the next config save
        if self._rules_applied():
            self._rebuild_sidebar()
            self._reshow_current()

    def _rules_applied(self) -> bool:
        """Bring the view's skips in step with the manager's rules. True when
        a hide pattern or the order changed since the last look."""
        self._sync_sort_menu()
        version = self._manager.view_version
        if version == getattr(self, "_rules_version", None):
            return False
        self._rules_version = version
        # The next publishes must not pass as "unchanged content": the tree's
        # counts and the lists follow the new rules from here on.
        self._sidebar_sigs.clear()
        self._shown_playlist_sig = ""
        return True

    def _reshow_current(self) -> None:
        """Show the folder on show again — under the rules in force now."""
        if getattr(self, "_results_shown", False) and self._search.text().strip():
            self._on_search(self._search.text())
            return
        scope = getattr(self, "_scope_key", None) or ()
        bulk = scope[4] if len(scope) == 5 else 0
        self._show_section(self._current_section, self._current_category,
                           self._current_source_id or None,
                           year=self._current_year, bulk=bulk)

    def _on_favorite_toggled(self, item: Any) -> None:
        """A favorite toggled: a favorite is never hidden, so when a pattern
        matches the entry, what the patterns remove just changed (the folder
        on show and the tree's counts follow). An entry no pattern matches
        moves nothing — the view on show stays where it is."""
        if self._manager.pattern_hides(item):
            self._rebuild_sidebar()
            self._reshow_current()

    def _set_view(self, view: str) -> None:
        if view == "grid":
            if not getattr(self, "_grid_synced", True):
                self._grid.set_items(getattr(self, "_current_items", []))
            self._grid_synced = True
            self._stack.setCurrentWidget(self._grid)
            self._view_grid_btn.setObjectName("btn_accent")
            self._view_list_btn.setObjectName("")
        else:
            if not getattr(self, "_list_synced", True):
                self._list.set_items(getattr(self, "_current_items", []))
            self._list_synced = True
            self._stack.setCurrentWidget(self._list)
            self._view_grid_btn.setObjectName("")
            self._view_list_btn.setObjectName("btn_accent")
        self._view_grid_btn.style().polish(self._view_grid_btn)
        self._view_list_btn.style().polish(self._view_list_btn)

    def _toggle_sidebar(self, on: bool) -> None:
        _toggle_accent(self._sidebar_btn, on)
        self._set_pane_visible(self._sidebar, on)

    def _toggle_content(self, on: bool) -> None:
        _toggle_accent(self._content_btn, on)
        self._set_pane_visible(self._content, on)

    def _set_pane_visible(self, pane: QWidget, on: bool) -> None:
        """Hide/show a splitter pane, remembering that pane's own width so it
        returns at its dragged size instead of collapsed.

        Per-pane (not one saved layout): splitter.sizes() reports a HIDDEN
        pane as 0, so a shared snapshot taken while the other pane was
        hidden would restore this pane to zero width — the tree reopened
        as a collapsed sliver after both panes had been toggled."""
        sizes = self._splitter.sizes()
        idx = self._splitter.indexOf(pane)
        if not on:
            if 0 <= idx < len(sizes) and sizes[idx] > 0:
                self._pane_widths[pane] = sizes[idx]
            pane.setVisible(False)
            return
        pane.setVisible(True)
        remembered = self._pane_widths.get(pane, 0)
        if remembered > 0 and 0 <= idx < len(sizes):
            sizes[idx] = remembered
            self._splitter.setSizes(sizes)

    def _on_search(self, text: str) -> None:
        text = text.strip()
        # Invalidate any in-flight async result on EVERY path (review MED
        # finding, 2026-11-22): a late global result must never overwrite a
        # restored section view or a freshly applied scoped result.
        self._search_seq += 1
        if not text:
            self._show_section(self._current_section, self._current_category,
                               year=self._current_year)
            return
        if self._scope_btn.isChecked() and self._scope_key:
            q = text.lower()
            hits = [i for i in self._scope_items() if self._matches_query(i, q)]
            self._set_content_items(hits)
            self._results_shown = True
            self._set_status(
                f"{len(hits)} match(es) in {self._scope_label or 'folder'}")
            return
        # Global search scans every entry of the current playlist (a 74k-name
        # linear pass is 100-300 ms) — run it off the GUI thread; the result
        # is marshalled back via _signals.search_done.
        seq = self._search_seq
        # The pane is about to show the RESULTS of the query in the box. A
        # publish that lands while they are still being computed spends
        # this search, and must run the query again — not leave the box
        # holding it over the unfiltered section until the text is edited
        # (follow-up review of the 10.0 hotfix).
        self._results_shown = True
        # What the line said before, and which search its "Searching…"
        # belongs to: a search that is spent before it answers (a folder was
        # opened, the box cleared, a publish landed) must not leave the line
        # saying so for good — nothing else writes it (review of round 6).
        if self._status_lbl.text() != tr("Searching…"):
            self._status_before_search = self._status_lbl.text()
        self._search_status_seq = seq
        self._set_status(tr("Searching…"))
        self._manager.search_async(
            text, lambda results: self._signals.search_done.emit((seq, results)))

    def _on_search_results(self, payload: tuple) -> None:
        seq, results = payload
        if seq != self._search_seq:
            # A newer query superseded this one — or a folder was opened,
            # the box cleared, a publish landed. Only in the latter cases
            # has nothing else written the line since: put back what it said
            # before this search. A newer search's own "Searching…" stays.
            if (getattr(self, "_search_status_seq", None) == seq
                    and self._status_lbl.text() == tr("Searching…")):
                self._set_status(self._status_before_search)
            return
        items: List[Any] = []
        for section in (SECTION_LIVE, SECTION_MOVIES, SECTION_SERIES):
            items.extend((results or {}).get(section, []))
        self._set_content_items(items)
        # (no flag here: it was set when this search started, and nothing
        # since could have cleared it — a newer search, a publish, a folder,
        # a cleared box all spend the answer first)
        self._set_status(f"{len(items)} match(es)")

    @staticmethod
    def _matches_query(item: Any, q: str) -> bool:
        """Every word of ``q`` must appear in the name, the channel display
        name or the group — in any order (the same rule as
        IPTVManager.search, plus the channel display name)."""
        return iptv_visibility.matches_query(
            item, iptv_visibility.search_tokens(q), ("name", "display_name", "group"))

    def _on_scope_toggled(self, on: bool) -> None:
        # Accent while active — same visual language as the Grid/List view
        # buttons (the global stylesheet has no :checked rule, so a checked
        # toggle would otherwise look identical to unchecked).
        self._scope_btn.setObjectName("btn_accent" if on else "")
        self._scope_btn.style().polish(self._scope_btn)
        self._update_search_placeholder()
        # Re-run the box immediately so toggling switches between the scoped
        # and global result sets without retyping.
        self._on_search(self._search.text())

    def _update_search_placeholder(self) -> None:
        if self._scope_btn.isChecked() and self._scope_label:
            self._search.setPlaceholderText(f"Search in {self._scope_label}…")
        else:
            self._search.setPlaceholderText(tr('Search channels, movies, series…'))

    def _scope_label_for(self, source_id: str, section: str) -> str:
        """Human label for a scope set programmatically (source jump / group
        mode change) — tree clicks use the node's own text instead."""
        src = self._source_name(source_id) if source_id else ""
        sec = next((label for sid, label in self._SECTIONS
                    if sid == section), "")
        return " · ".join(p for p in (src, sec) if p)

    def _scope_items(self) -> List[Any]:
        """Every item under the last-entered tree node — the domain of the
        folder-scoped search. A source node means the whole source; a category
        or year node means everything beneath it (bulk children included)."""
        key = self._scope_key or ()
        source_id, section, category = (key + ("", "", ""))[:3]
        year = key[3] if len(key) > 3 else ""
        bulk = key[4] if len(key) > 4 else 0
        if not source_id:
            return []
        if not section:  # the source node itself — everything it lists
            # As the lists have it: a hidden entry is offered by no list, and
            # so by no search; the sort order is the one on show.
            return self._manager.listed_items(source_id)
        if section == SECTION_FAVORITES:
            return self._manager.favorites(source_id)
        if section == SECTION_RECENT:
            # Recent rows are dicts; surface them as lightweight playable
            # objects, same as _show_section does for the content pane.
            return [Channel(id=r["item_id"], name=r["name"], url=r["url"],
                            section=r["section"])
                    for r in self._manager.recent_visible(source_id)]
        items = self._manager.items_for(section, category, source_id=source_id,
                                        year=year)
        if bulk > 0:
            start = (bulk - 1) * BULK_SIZE
            items = items[start:start + BULK_SIZE]
        return items

    def _folder_filter(self, items: List[Any]) -> List[Any]:
        """Apply the search text to a folder's items when the scope toggle is
        on — tree clicks then re-filter the newly opened folder, so one query
        can be carried across folders."""
        text = self._search.text().strip()
        if not text or not self._scope_btn.isChecked():
            return items
        q = text.lower()
        return [i for i in items if self._matches_query(i, q)]

    def _on_item_selected(self, item: Any) -> None:
        """Single click (or Select button): info only, never playback."""
        self._detail.show_item(item)
        self._layout_detail_overlay()

    def _on_detail_closed(self) -> None:
        """User clicked the panel's ✕ — clear the grid selection too so the
        Select button de-highlights and the poster looks unselected again."""
        self._grid.clearSelection()
        self._grid.setCurrentItem(None)

    def _on_item_activated(self, item: Any) -> None:
        # Play button (or double click) plays. Series are the exception: their
        # url is empty (the user picks an episode from the detail panel), so
        # there is nothing to play yet — open the metadata overlay instead.
        if isinstance(item, Series):
            self._detail.show_item(item)
            self._layout_detail_overlay()
        else:
            self._play_item(item)

    def keyPressEvent(self, event) -> None:  # noqa: N802
        # Forward unhandled keys to the player while something is playing and
        # no input/list owns the keyboard (see player_keys_blocked_by_focus).
        # Key events the focused child consumed never reach here, so channel
        # list navigation keeps working; this only rescues the stranded case
        # where focus sits on the tab/window itself.
        player = self._player
        if (player is not None and player._backend is not None
                and not player_keys_blocked_by_focus(QApplication.focusWidget())):
            player.keyPressEvent(event)
            if event.isAccepted():
                return
        super().keyPressEvent(event)

    def _hide_detail_for_playback(self) -> None:
        """Starting playback hands the picture area back — from ANY entry
        point: Play in the tab or inside the view, Open Media File, a
        torrent, a web stream from the browser, drag-and-drop, the agent.
        The fullscreen note goes with it: a view that was open when
        fullscreen (or compact mode) began must not come back over the video
        when it ends."""
        was_up = self._detail.isVisible()
        self._detail_was_visible = False
        self._detail.hide()
        if was_up:
            # The view vanished under the pointer; see shield_next_double_click.
            self._player.shield_next_double_click()

    def _on_multiview_shown(self, on: bool) -> None:
        # ▦ shows the tile grid in this same picture area: the view gives way.
        if on:
            self._hide_detail_for_playback()

    def _play_item(self, item: Any) -> None:
        # The info view is a separate zone over the player — starting playback
        # hands the whole picture area back, so the view goes away first.
        self._hide_detail_for_playback()
        name = getattr(item, "name", "") or getattr(item, "display_name", "")
        status = f"Loading {_paint_text(name)}…" if name else "Loading stream…"
        if isinstance(item, Channel):
            # Show what's actually on: "Loading CNN… — 18:30–19:00  News Hour".
            now_line = _fmt_now_title(self._manager.epg_now_next_for(
                getattr(item, "tvg_id", ""), name, item))
            if now_line:
                status += f"  —  {now_line}"
        self._set_status(status)
        self._grid.set_loading_item(item)  # pulse the Play button while opening
        self._player.play(item)

    # -- local file playback (generic player) --------------------------------
    _VIDEO_EXT = ("*.mp4 *.mkv *.avi *.mov *.wmv *.flv *.webm *.m4v *.mpg "
                  "*.mpeg *.ts *.m2ts *.vob *.3gp *.ogv")
    _AUDIO_EXT = "*.mp3 *.flac *.m4a *.aac *.ogg *.opus *.wav *.wma *.aiff *.alac"
    # Audio first-class: the default filter shows both, so music files aren't
    # hidden behind a dropdown switch.
    VIDEO_FILTER = (
        f"Media Files ({_VIDEO_EXT} {_AUDIO_EXT});;"
        f"Video Files ({_VIDEO_EXT});;"
        f"Audio Files ({_AUDIO_EXT});;All Files (*)"
    )

    def _open_local_file(self) -> None:
        from PySide6.QtWidgets import QFileDialog
        path, _ = QFileDialog.getOpenFileName(self, "Open Media File", "", self.VIDEO_FILTER)
        if path:
            self.play_file(path)

    def play_file(self, path: str) -> None:
        """Play a local media file (mpv/VLC decode virtually any codec)."""
        if not os.path.isfile(path):
            self._set_status(f"File not found: {path}")
            return
        self._hide_detail_for_playback()
        ch = Channel(id=path, name=os.path.basename(path), url=path, section=SECTION_MOVIES)
        self._player.play(ch)
        self._set_status(f"Playing {os.path.basename(path)}")

    def play_web_stream(self, url: str, title: str = "", headers: Optional[Dict[str, str]] = None) -> None:
        """Play a remote stream (HLS/DASH/direct file) captured from the browser.

        mpv decodes proprietary codecs (H.264/AAC) that the built-in
        QtWebEngine browser lacks, so this is the in-app playback path for
        HTML5-unplayable videos."""
        if not url:
            return
        self._hide_detail_for_playback()
        name = title or url.rstrip("/").rsplit("/", 1)[-1] or "Web stream"
        ch = Channel(id=url, name=name, url=url, section=SECTION_MOVIES,
                     extra={"headers": dict(headers or {})})
        self._player.play(ch)
        self._set_status(f"Playing {_paint_text(name)}")

    # -- settings hook (wired by MainWindow) ---------------------------------
    @property
    def manager(self) -> IPTVManager:
        """The live IPTVManager — settings pages use it for cache stats/clear."""
        return self._manager

    def reset_artwork_state(self) -> None:
        """An external cache clear wiped artwork/metadata: drop in-memory
        memos so tiles re-resolve instead of showing dead pixmaps."""
        self._grid.reset_artwork_state()

    def set_settings_callback(self, cb) -> None:
        self._settings_btn.clicked.connect(cb)

    def set_mini_callback(self, cb) -> None:
        """7.8: forward to the player's ◱ Mini toolbar button."""
        self._player.set_mini_callback(cb)

    def set_engine(self, engine: Any) -> None:
        """Give the player access to the torrent engine for QoS throttling."""
        self._player.set_engine(engine)

    def set_download_engine(self, engine: Any) -> None:
        """Give VOD downloads access to the Download Manager (dlmgr)."""
        self._dl_engine = engine

    # -- VOD downloads --------------------------------------------------------
    def _on_download_requested(self, payload: Any) -> None:
        """Route a download request from the grid / detail panel / episode
        menu: a Movie downloads directly; a Series queues every episode after
        a confirmation; an (episode, series) pair downloads that episode."""
        if isinstance(payload, tuple):
            ep, series = payload
            if series is not None:
                self._download_batch(series, [ep])
            return
        item = payload
        if isinstance(item, Series):
            episodes = list(item.episodes)
            if not episodes:
                self._set_status(f"No episodes listed for {_paint_text(item.name)}")
                return
            folder = os.path.join(self._download_root(),
                                  _safe_folder_name(item.name))
            ans = QMessageBox.question(
                self, tr('Download Series'),
                _plain_markup(f"Download all {len(episodes)} episodes of\n\"{_paint_text(item.name)}\"?\n\n"
                               f"Files go to:\n{folder}"),
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
            if ans != QMessageBox.Yes:
                return
            self._download_batch(item, episodes)
        else:
            self._download_batch(item, [item])

    def _download_season(self, series: Any, season: int) -> None:
        """Queue one season of a series (episode-list context menu)."""
        if series is None:
            return
        episodes = list(series.episodes_for(season))
        if not episodes:
            self._set_status(f"No episodes in season {season:02d}")
            return
        folder = os.path.join(self._download_root(),
                              _safe_folder_name(series.name))
        ans = QMessageBox.question(
            self, tr('Download Season'),
            _plain_markup(f"Download all {len(episodes)} episodes of "
                          f"{_paint_text(series.name)} Season {season:02d}?\n\nFiles go to:\n{folder}"),
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if ans != QMessageBox.Yes:
            return
        self._download_batch(series, episodes)

    def _download_root(self) -> str:
        return getattr(self._config.download, "default_folder", "") or ""

    def _source_of(self, item: Any) -> Any:
        """The PlaylistSource an item came from (for UA/Referer headers)."""
        sid = self._manager.source_id_of(item) or self._current_source_id
        for s in self._manager.sources:
            if s.id == sid:
                return s
        return None

    def _download_batch(self, parent: Any, entries: List[Any]) -> None:
        """Queue VOD entries (a movie, or episodes of a series) into the
        Download Manager.

        The engine calls run on ONE worker thread: add_stream_job parses the
        HLS/DASH manifest over the network and must never block the GUI
        thread, and a series batch keeps its provider load serialized (same
        pattern as the Site Grabber dialog)."""
        engine = self._dl_engine
        if engine is None:
            self._set_status("Download engine unavailable")
            return
        headers = build_playback_headers(parent, self._source_of(parent))
        referrer = headers.get("Referer", "")
        is_series = isinstance(parent, Series)
        # Episodes land in a per-series subfolder; single movies go straight
        # to the Download Manager's default folder. (With no configured root,
        # skip the subfolder too — a relative path would land in the CWD.)
        root = self._download_root()
        series_dir = ""
        if is_series and root:
            series_dir = os.path.join(root, _safe_folder_name(parent.name))
        base_name = getattr(parent, "name", "") or "vod"
        total = len(entries)
        single = total == 1
        self._set_status(
            f"Queuing {total} VOD download{'s' if not single else ''}…")

        def _failed(text: str) -> str:
            """A failure as the STATUS LINE may say it. No stream URL: they
            carry the provider's credentials (an Xtream one is
            http://host/series/USER/PASS/…), and a connection error quotes
            the request it could not make — after "url: ", without its
            scheme ("Max retries exceeded with url: /live/USER/PASS/1.m3u8")
            or with it ("403 Client Error: Forbidden for url: http://…"),
            whichever request failed and as it sent it. So everything after
            "url: " goes whole, FIRST (`_QUOTED_URL_RE`): the recorder's
            scheme rule stops at a parenthesis, cannot match a bracketed
            IPv6 host and would leave the tail of such a URL; it still
            takes every other URL that carries its scheme. Two
            substitutions on a string and nothing more: this runs inside
            the except handler too, where a raise would kill the worker
            over a line that says "Queuing…" for good (narrow reviews of
            round 6 — an earlier version split the entry's URL to match its
            path, and an unbalanced "[" in a provider's URL raised). The
            log keeps the message (security reviews of round 6)."""
            out = _QUOTED_URL_RE.sub("url: <stream URL>", text)
            return redact_recording_error(out)

        def _worker() -> None:
            queued = 0
            failures: List[str] = []
            for entry in entries:
                # What the line says of an entry whose name cannot be worked
                # out below — or that has no URL to offer: its own name, or
                # its series' — never a nameless "…failed: : reason".
                title = str(getattr(entry, "title", "") or getattr(entry, "name", "")
                            or base_name)
                # A URL that is missing or not a string at all (a hand-edited
                # cache) is one failed download that says so: the engine would
                # queue "123" and fail on it later — and .strip() on it used
                # to kill the worker in silence.
                raw = getattr(entry, "url", "")
                url = raw.strip() if isinstance(raw, str) else ""
                if not url:
                    failures.append(f"{title}: no url")
                    continue
                try:
                    # The title is worked out IN here: an entry the batch
                    # cannot even name (a corrupt season number) is one
                    # failed download — not a worker that dies in silence
                    # over a line that says "Queuing…" for good.
                    if is_series:
                        title = _episode_filename(base_name, entry)
                        save_path = os.path.join(series_dir, "")
                    else:
                        title = (getattr(entry, "name", "") or
                                 getattr(entry, "display_name", "") or "vod")
                        save_path = ""
                    low = url.lower().split("?", 1)[0]
                    if low.endswith((".m3u8", ".mpd")):
                        job = engine.add_stream_job(
                            url=url, filename=title, save_path=save_path,
                            headers=headers, referrer=referrer)
                    else:
                        job = engine.add_job(
                            url=url, filename=title, save_path=save_path,
                            headers=headers, referrer=referrer)
                    if getattr(job, "error_message", ""):
                        logger.warning("VOD download not queued for %s: %s",
                                       _clip_text(title, 200), job.error_message)
                        failures.append(_failed(f"{title}: {job.error_message}"))
                    else:
                        queued += 1
                except Exception as exc:  # provider/parse failure on one item
                    try:
                        reason = str(exc)
                    except Exception:     # an exception whose text cannot be read
                        reason = type(exc).__name__
                    # `reason`, not `exc`: the log call formats the exception
                    # itself, and when its text cannot be read even logging's
                    # own error report raises — out of this handler.
                    logger.warning("VOD download failed for %s: %s", _clip_text(title, 200), reason)
                    failures.append(_failed(f"{title}: {reason}"))
            if queued:
                where = series_dir or self._download_root() or "the default folder"
                self._signals.status.emit(
                    f"⬇ {queued} download{'s' if queued != 1 else ''} queued "
                    f"({where}) — see the Download tab")
            if failures:
                self._signals.status.emit(
                    f"⬇ {len(failures)} download(s) failed: {_paint_text(failures[0])}")

        threading.Thread(target=_worker, daemon=True,
                         name="iptv-vod-download").start()

    def reload_config(self, config: DeeptorrentConfig) -> None:
        """Re-apply config after the user edits IPTV settings."""
        self._config = config
        self._manager.set_sources([_source_from_config(s) for s in config.iptv.sources])
        self._manager.set_sort_mode(getattr(config, "ui_iptv_sort", "") or "")
        if self._rules_applied():
            # A hide pattern or the order changed: the tree's counts and the
            # folder on show follow the new rules now (a later publish of
            # unchanged content must not pass as "nothing to do").
            self._rebuild_sidebar()
            if self._current_source_id in {s.id for s in self._manager.sources if s.enabled}:
                # (A source that just went is handled below, by the hand-over.)
                self._reshow_current()
        self._manager.set_tmdb_key(config.iptv.tmdb_api_key)
        self._manager.set_tpdb_key(config.iptv.tpdb_api_key)
        self._manager.set_stashdb_key(config.iptv.stashdb_api_key)
        self._manager.set_omdb_key(config.iptv.omdb_api_key)
        self._manager.set_fanarttv_key(config.iptv.fanarttv_api_key)
        self._manager.cache_seconds = config.iptv.cache_seconds
        self._manager.hwdec = config.iptv.hwdec
        self._manager.cache_limit_mb = config.iptv.cache_limit_mb
        self._manager.set_framegrab_enabled(config.iptv.framegrab_posters)
        self._manager.set_epg(config.iptv.epg_url, config.iptv.enable_epg)
        # Apply buffer/hwdec changes to the running player immediately.
        self._player.apply_config()
        self._populate_source_dropdown()
        enabled_now = [s.id for s in self._manager.sources if s.enabled]
        # The info view goes with its source — whichever source is current
        # (the view stays up when the dropdown moves on) and whether or not
        # this tab is the one on show (the agent can remove a source while
        # the user sits on another tab): Play, Download and Identify must
        # not keep serving a source that was removed or switched off. A view
        # folded away for fullscreen counts as on show, and is not brought
        # back (follow-up reviews of the 10.0 hotfix).
        detail = getattr(self, "_detail", None)
        shown = getattr(detail, "_current", None)
        if (detail is not None and shown is not None
                and self._manager.source_id_of(shown) not in enabled_now
                and (not detail.isHidden() or getattr(self, "_detail_was_visible", False))):
            detail.hide()
            self._detail_was_visible = False
        # The viewed source may have just been deleted or disabled.
        if self._current_source_id not in enabled_now:
            self._current_source_id = ""
            # Not through the removed source's filters: the next source is
            # shown unfiltered, and search and "current" follow a source that
            # still exists.
            self._current_category = ""
            self._current_year = ""
            self._scope_key = None
            self._scope_label = ""
            self._update_search_placeholder()
            # A search that is still running was started for the removed
            # source: its answer must not refill the pane. The query in the
            # box is another matter: while its results were what the user
            # was looking at, the source that takes the pane runs it again.
            self._search_seq += 1
            # Nothing valid is on show any more: let go of it now, instead of
            # keeping the deleted source's entries until a network refresh
            # happens to finish.
            self._set_content_items([])
            self._shown_playlist_sig = ""
            self._shown_playlist = None
            # A source that still exists and is loaded takes the pane right
            # away — a sweep that is already running goes on with the list it
            # started with and publishes nothing else for a while.
            for sid in enabled_now:
                loaded = self._manager.playlist_for(sid)
                if loaded is not None and loaded.total > 0:
                    self._on_load_done(True, loaded)
                    break
        # Which sources exist is part of the tree: bring it in line now, not
        # when some source's content next changes (the publish path skips
        # unchanged sources).
        if ([(s.id, s.name) for s in self._manager.sources if s.enabled]
                != self._sidebar_sources):
            self._rebuild_sidebar()
        self._refresh()
        self._apply_sharing()

    def _apply_sharing(self) -> None:
        """Bring the LAN sharing server in line with the config (off unless
        the user turned it on in Play → Settings → Network Sharing)."""
        try:
            from iptv import sharing as iptv_sharing
            iptv_sharing.apply_settings(self._config, self._manager)
        except Exception:
            logger.exception("network sharing could not be applied")

    # -- status helper -------------------------------------------------------
    def _set_status(self, msg: str) -> None:
        self._status_lbl.setText(msg)

    # -- lifecycle -----------------------------------------------------------
    def shutdown(self) -> None:
        self._auto_refresh_timer.stop()
        self._epg_refresh_timer.stop()
        try:
            from iptv import sharing as iptv_sharing
            iptv_sharing.shutdown()      # nothing may keep listening
        except Exception:
            logger.exception("network sharing could not be stopped")
        self._player.shutdown()
        self._manager.shutdown()


# ---------------------------------------------------------------------------
# Config -> model adapter
# ---------------------------------------------------------------------------

def _source_from_config(s: IPTVSourceConfig):
    from iptv.models import PlaylistSource

    return PlaylistSource(
        id=s.id,
        name=s.name,
        kind=s.kind,
        url=s.url,
        user_agent=s.user_agent,
        referer=s.referer,
        username=s.username,
        password=s.password,
        enabled=s.enabled,
        auto_refresh_minutes=s.auto_refresh_minutes,
        epg_url=getattr(s, "epg_url", ""),
        content_type=getattr(s, "content_type", "auto") or "auto",
        exclude_groups=getattr(s, "exclude_groups", "") or "",
        exclude_names=getattr(s, "exclude_names", "") or "",
    )


# ---------------------------------------------------------------------------
# Agent bridge: agent tools (worker threads) -> IPTV tab (GUI thread)
# ---------------------------------------------------------------------------

class _AgentBridgeSignals(QObject):
    play_item = Signal(object)       # Channel/Movie from the playlist
    play_url = Signal(str, str)      # (url, title)
    play_file = Signal(str)
    stop = Signal()
    pause = Signal()
    set_volume = Signal(int)
    add_subs = Signal(str)           # subtitle file path → load into player
    reload_config = Signal()         # agent changed IPTV config → re-apply live
    guide_mapped = Signal()          # agent changed a guide mapping → tiles re-ask
    health_checked = Signal()        # answers were recorded → Status column, tiles, "Hide dead"


class AgentIPTVBridge:
    """Thread-safe bridge between the agent's iptv_* tools and the Play tab.

    Agent tools run on AgentLoop worker threads, so every playback action is
    emitted as a queued Qt signal and executed on the GUI thread. Reads go
    through the IPTVManager (internally locked) and a state snapshot fed by
    the player's signals, so no tool ever touches Qt objects off-thread."""

    def __init__(self, tab: IPTVTab) -> None:
        self._tab = tab
        self.manager: IPTVManager = tab._manager
        self._state_lock = threading.Lock()
        self._state: Dict[str, Any] = {
            "state": "stopped", "position": 0.0, "duration": 0.0, "title": "", "url": "",
        }
        s = self._signals = _AgentBridgeSignals()
        s.play_item.connect(self._do_play_item)
        s.play_url.connect(self._do_play_url)
        s.play_file.connect(self._do_play_file)
        s.stop.connect(tab._player.stop)
        s.pause.connect(tab._player._toggle_pause)
        # Setting the slider value re-triggers valueChanged -> _on_volume,
        # which updates both the backend and the persisted config.
        s.set_volume.connect(tab._player.vol.setValue)
        s.add_subs.connect(self._do_add_subs)
        # Agent-side config edits (sources/keys/settings tools) re-apply the
        # live config exactly like a settings-dialog OK does.
        s.reload_config.connect(lambda: tab.reload_config(tab._config))
        s.guide_mapped.connect(self._on_guide_mapped)
        s.health_checked.connect(tab.refresh_health)
        # Queued delivery to the GUI thread — safe to snapshot player state.
        tab._player.sig_state.connect(self._on_player_state)
        tab._player.sig_position.connect(self._on_player_position)

    # -- called from agent worker threads (queued onto the GUI thread) ------
    def play_item(self, item: Any) -> None:
        self._signals.play_item.emit(item)

    def play_url(self, url: str, title: str = "") -> None:
        self._signals.play_url.emit(url, title or "")

    def play_file(self, path: str) -> None:
        self._signals.play_file.emit(path)

    def stop(self) -> None:
        self._signals.stop.emit()

    def pause(self) -> None:
        self._signals.pause.emit()

    def set_volume(self, level: int) -> None:
        self._signals.set_volume.emit(max(0, min(100, int(level))))

    def request_reload(self) -> None:
        """Agent changed IPTV config — re-apply it on the GUI thread (same
        path as the settings dialog's OK: sources, keys, player options,
        then a background refresh of every enabled source)."""
        self._signals.reload_config.emit()

    def refresh_guide(self) -> None:
        """Agent changed a guide mapping — the tiles and rows ask for their
        “Now” line again on the GUI thread."""
        self._signals.guide_mapped.emit()

    def refresh_health(self) -> None:
        """A stream check recorded answers — the agent's check runs with no
        view attached, so the Status column, the tiles and "Hide dead" are
        told to read the record again on the GUI thread."""
        self._signals.health_checked.emit()

    def _on_guide_mapped(self) -> None:
        self._tab.refresh_guide()
        # The info view shows a channel's whole schedule: redraw it when it
        # is on show for the channel whose mapping just changed.
        detail = self._tab._detail
        shown = getattr(detail, "_current", None)
        if isinstance(shown, Channel) and not detail.isHidden():
            detail.show_item(shown)

    def add_subtitle_file(self, path: str) -> None:
        """Load a downloaded subtitle file into the player (GUI thread)."""
        self._signals.add_subs.emit(path)

    def status(self) -> Dict[str, Any]:
        """Now-playing snapshot — callable from any thread."""
        with self._state_lock:
            out = dict(self._state)
        cfg = self._tab._config.iptv
        out["volume"] = cfg.volume
        out["muted"] = cfg.muted
        return out

    # -- GUI thread slots ----------------------------------------------------
    def _do_play_item(self, item: Any) -> None:
        self._tab._play_item(item)
        self._snapshot_item()
        self._focus_tab()

    def _do_play_url(self, url: str, title: str) -> None:
        self._tab.play_web_stream(url, title)
        self._snapshot_item()
        self._focus_tab()

    def _do_play_file(self, path: str) -> None:
        self._tab.play_file(path)
        self._snapshot_item()
        self._focus_tab()

    def _focus_tab(self) -> None:
        """Bring the Play tab forward so the user sees what was started."""
        tabs = getattr(self._tab.window(), "main_tabs", None)
        if tabs is not None:
            tabs.setCurrentWidget(self._tab)

    def _do_add_subs(self, path: str) -> None:
        backend = self._tab._player._backend
        if backend is not None and os.path.isfile(path):
            backend.add_subtitle_file(path)

    def _snapshot_item(self) -> None:
        item = self._tab._player._current_item
        with self._state_lock:
            self._state["title"] = getattr(item, "name", "") if item else ""
            self._state["url"] = getattr(item, "url", "") if item else ""

    def _on_player_state(self, state: str) -> None:
        with self._state_lock:
            self._state["state"] = state
        self._snapshot_item()

    def _on_player_position(self, pos: float, dur: float) -> None:
        with self._state_lock:
            self._state["position"] = pos
            self._state["duration"] = dur
