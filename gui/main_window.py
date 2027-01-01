"""PySide6 main window for Deeptorrent."""
from __future__ import annotations

import html
import json
import logging
import os
import re
import sys
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests

from PySide6.QtCore import (QAbstractAnimation, QEasingCurve, QEvent, QLineF,
                            QLocale, QObject, QPointF, QProcess, QRectF, QSize,
                            QStringListModel, Qt, QTimer, QVariantAnimation,
                            Signal)
from PySide6.QtGui import (QAction, QActionGroup, QColor, QCursor, QIcon,
                           QKeySequence, QLinearGradient, QPainter,
                           QPainterPath, QPen, QPixmap, QShortcut,
                           QTextCharFormat, QTextCursor)
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QCompleter,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMenu,
    QMenuBar,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QSplitter,
    QSystemTrayIcon,
    QTabWidget,
    QTableWidget,
    QTableWidgetItem,
    QTextBrowser,
    QToolButton,
    QVBoxLayout,
    QWidget,
    QWidgetAction,
)
from PySide6.QtWebEngineWidgets import QWebEngineView
from PySide6.QtWebEngineCore import QWebEngineProfile, QWebEnginePage, QWebEngineSettings, QWebEngineUrlSchemeHandler
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtCore import QUrl, QByteArray

from agent.loop import AgentLoop
from agent.tools import ToolRegistry
from agent.rss import RSSMonitor
from agent.sessions import SessionStore, auto_name, new_session_id
from config import APP_VERSION, DeeptorrentConfig
from engine import TorrentEngine
from infra.config_backup import (
    SettingsBackupError,
    decrypt_settings,
    encrypt_settings,
    validate_settings,
)
from engine.state import TorrentStateManager
from gui.rss_dialog import RSSDialog
from gui.rss_viewer import RSSViewer
from gui.i18n import tr
from gui.ytdlp_update_runner import (
    YtdlpUpdateRunner,
    ask_to_install,
    show_failed,
    show_installed,
)
from gui.update_dialog import (
    RESULT_SKIP,
    RESULT_UPDATE_NOW,
    UpdateDialog,
    UpdateProgressDialog,
    _UpdateSignals,
)
from gui.settings_dialog import (
    API_KEY_PAGES,
    BROWSER_SETTINGS_PAGES,
    DOWNLOAD_SETTINGS_PAGES,
    APIKeysDialog,
    BrowserSettingsDialog,
    DownloadsSettingsDialog,
    IndexerSettingsDialog,
)
from gui.sources_dialog import SourcesDialog
from gui.help_dialog import HelpDialog, AboutDialog
from gui.downloads_tab import DownloadsTab
from gui.column_sizing import AutoColumnSizer
from gui.responsive import OverflowRow, ResponsiveRow
from gui.commander_tab import CommanderTab
from gui.commander_bridge import CommanderBridge
from gui.settings_hub import SettingsHub
from gui.agent_panel import AgentPanel
from gui.agent_sessions_bar import AgentSessionsBar
from gui.win_taskbar import TaskbarProgress
from gui.browser_bridge import BrowserBridge, accept_language_header, normalize_browser_target

# v7.6 tab icons for the menu bar (EN title -> icon kind; looked up
# through tr() so translated tab titles still find their icon). The icons
# are PAINTED line-art in the light accent blue (owner request 2026-11-07:
# "high tech, all blue" — emoji rendered in clashing native colors).
_TAB_ICONS = {
    "Agent": "agent",
    "Browse": "browse",
    "Download": "download",
    "Play": "play",
    "Command": "command",
    "Room": "room",
    # Last in the map = LAST tab = far-right icon chip (owner 2026-11-18:
    # "the tab icon goes to the top where the other tab icons are, on the
    # far right").
    "System Health": "health",
}


def _tab_icon_pixmap(kind: str, size: float = 16.0, dpr: float = 2.0) -> QPixmap:
    """Paint one menu-bar tab icon: light-blue icon on a 16-unit grid.

    Icon-contract rules (2026-11-07 pixel-forensics of the first attempt,
    which rendered as 9x14 anti-aliased mush): draw with PURE FLOAT
    geometry (never int()-cast coordinates — rounding fragmented the
    shapes), uniform 2.0-unit strokes, shapes spanning most of the
    canvas, and SOLID fill where a small outline would smother (the play
    triangle). devicePixelRatio keeps it crisp under DPI scaling.
    """
    import math
    pm = QPixmap(round(size * dpr), round(size * dpr))
    pm.setDevicePixelRatio(dpr)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing)
    accent = QColor("#a8edff")
    pen = QPen(accent, 2.0)
    pen.setCapStyle(Qt.RoundCap)
    pen.setJoinStyle(Qt.RoundJoin)
    p.setPen(pen)
    p.setBrush(Qt.NoBrush)

    def _dot(x: float, y: float, r: float) -> None:
        p.setBrush(accent)
        p.drawEllipse(QPointF(x, y), r, r)
        p.setBrush(Qt.NoBrush)

    if kind == "agent":
        # Neural node: closed hexagon + bright core dot.
        path = QPainterPath()
        r = 6.0
        pts = [(8.0 + r * math.cos(math.radians(60 * k - 90)),
                8.0 + r * math.sin(math.radians(60 * k - 90))) for k in range(6)]
        path.moveTo(*pts[0])
        for pt in pts[1:]:
            path.lineTo(*pt)
        path.closeSubpath()
        p.drawPath(path)
        _dot(8.0, 8.0, 1.7)
    elif kind == "browse":
        # Globe: circle + one equator + one meridian.
        p.drawEllipse(QRectF(2.5, 2.5, 11.0, 11.0))
        p.drawLine(QLineF(2.5, 8.0, 13.5, 8.0))
        p.drawEllipse(QRectF(5.75, 2.5, 4.5, 11.0))
    elif kind == "download":
        # Arrow down onto a tray line.
        p.drawLine(QLineF(8.0, 3.0, 8.0, 9.0))
        p.drawLine(QLineF(4.8, 6.4, 8.0, 9.6))
        p.drawLine(QLineF(11.2, 6.4, 8.0, 9.6))
        p.drawLine(QLineF(3.0, 12.5, 13.0, 12.5))
    elif kind == "play":
        # SOLID triangle — outlines smother at this size.
        path = QPainterPath()
        path.moveTo(5.5, 3.5)
        path.lineTo(12.5, 8.0)
        path.lineTo(5.5, 12.5)
        path.closeSubpath()
        p.setBrush(accent)
        p.drawPath(path)
        p.setBrush(Qt.NoBrush)
    elif kind == "command":
        # Dual-pane file manager: two squares with a clear gap.
        p.drawRoundedRect(QRectF(2.5, 4.0, 5.0, 8.0), 1.5, 1.5)
        p.drawRoundedRect(QRectF(8.5, 4.0, 5.0, 8.0), 1.5, 1.5)
    elif kind == "room":
        # Chat bubble + tail + two dots.
        p.drawRoundedRect(QRectF(2.5, 3.5, 11.0, 7.5), 3.0, 3.0)
        p.drawLine(QLineF(5.5, 11.0, 4.5, 13.5))
        _dot(6.2, 7.2, 0.9)
        _dot(9.8, 7.2, 0.9)
    elif kind == "health":
        # Heartbeat pulse: flat baseline, one sharp spike up and dip down —
        # reads as "system health" even at 16 px.
        path = QPainterPath()
        path.moveTo(2.5, 9.0)
        path.lineTo(5.3, 9.0)
        path.lineTo(7.0, 4.0)
        path.lineTo(9.0, 12.7)
        path.lineTo(10.6, 9.0)
        path.lineTo(13.5, 9.0)
        p.drawPath(path)
    else:
        # Unknown page: a diamond.
        path = QPainterPath()
        path.moveTo(8.0, 2.5)
        path.lineTo(13.5, 8.0)
        path.lineTo(8.0, 13.5)
        path.lineTo(2.5, 8.0)
        path.closeSubpath()
        p.drawPath(path)
    p.end()
    return pm
from gui.browser_history import BrowserHistory
from gui.browser_channel import create_channel, channel_injection_script
# The Play (IPTV/player) tab is Windows + Linux. macOS stays excluded
# (owner decision 2026-09-18): libmpv cannot embed into a Qt widget there
# without rewriting playback on the mpv render API. Linux was excluded by
# the same 2026-09-18 decision and RE-INCLUDED by the owner's 2026-10-11
# full-feature study: mpv --wid / libvlc set_xwindow embed fine under X11,
# so the Linux build forces QT_QPA_PLATFORM=xcb (XWayland on Wayland
# sessions — native Wayland has no cross-client window embedding) and
# bundles libmpv (see iptv/player.py + packaging/app_linux.spec). Everything
# downstream (tab creation, agent iptv_* tools, menus,
# stream-while-downloading) keys off this flag.
_PLAY_TAB_SUPPORTED = sys.platform in ("win32", "linux")
if _PLAY_TAB_SUPPORTED:
    from gui.iptv_tab import AgentIPTVBridge, IPTVTab  # noqa: E402
    from gui.iptv_settings_dialog import IPTV_SETTINGS_PAGES, IPTVMetadataDialog  # noqa: E402
from gui.room_tab import RoomTab  # noqa: E402
from gui.system_health_tab import SystemHealthTab  # noqa: E402
from gui.voice_input import MIN_SECONDS, SAMPLE_RATE as VOICE_SAMPLE_RATE, VoiceRecorder, VoiceTranscriber, pcm_to_whisper_audio  # noqa: E402
from gui.fonts import scale_qss  # noqa: E402
from dlmgr.engine import DownloadEngine  # noqa: E402
from dlmgr.control_api import ControlAPI  # noqa: E402
from gui.window_sizing import roomy  # noqa: E402

logger = logging.getLogger(__name__)

_DWMWA_WINDOW_CORNER_PREFERENCE = 33
_DWMWCP_DEFAULT = 0
_DWMWCP_DONOTROUND = 1

# In-app action link inside the Agent-tab yt-dlp notice. It is never a URL
# anything navigates to: _on_chat_link_clicked matches it EXACTLY and only
# opens the update confirmation — nothing is installed without that click.
_YTDLP_UPDATE_LINK = "deepflux-action:ytdlp-update"


class _AgentSignals(QObject):
    """Qt signals used to safely cross from the agent worker thread to the GUI thread."""
    event = Signal(dict)
    finished = Signal(dict)


class _OpenSignals(QObject):
    """Marshals /api/open requests (HTTP thread) onto the GUI thread."""
    open_target = Signal(str)


class _PlaySignals(QObject):
    """Marshals /api/play requests (HTTP thread) onto the GUI thread."""
    play_stream = Signal(dict)


class _RefreshSignals(QObject):
    """Cross-thread marshalling for the torrent table refresh worker."""
    torrents = Signal(list)
    # (info_hash, status) for torrents waiting to stream (buffer threshold).
    stream_status = Signal(str, object)


class _ChatHistoryEdit(QTextBrowser):
    """Read-only chat view with the DeepFlux logo painted full-opacity,
    centered behind the text. The logo is scaled to at most 60% of the
    viewport (same as the Browse tab start page), aspect ratio preserved,
    never cropped. The widget background matches the logo's own background
    so the letterbox margins blend in."""

    LOGO_OPACITY = 1.0
    # Share of the viewport the logo may occupy — matches the Browse tab
    # start page (max-width:60%; max-height:60vh).
    LOGO_MAX_RATIO = 0.6
    # Solid black background — blends with the DeepFlux logo's black edges.
    BG_GRADIENT_START = "#000000"
    BG_GRADIENT_END = "#000000"

    def __init__(self, logo_path: str = "", parent: Optional[QWidget] = None):
        super().__init__(parent)
        self._logo = QPixmap(logo_path) if logo_path else QPixmap()
        self._scaled_logo = QPixmap()
        self._logo_visible = True
        self._rescale_logo()
        # Matrix digital rain behind the idle banner (owner request
        # 2026-11-17, modeled on the analyzed catch22.net matrix.scr). Runs
        # ONLY while the logo is visible (pre-first-message) and the widget
        # is on screen; the effect paints behind the banner's margins.
        from gui.matrix_rain import FPS, MatrixRain
        self._rain = MatrixRain()
        self._rain_timer = QTimer(self)
        self._rain_timer.setInterval(int(1000 / FPS))
        self._rain_timer.timeout.connect(self._on_rain_tick)

    def _on_rain_tick(self) -> None:
        if self._logo_visible and not self.isHidden():
            self._rain.tick()
            self.viewport().update()

    def _sync_rain_timer(self) -> None:
        running = self._logo_visible and not self.isHidden()
        if running and not self._rain_timer.isActive():
            self._rain_timer.start()
        elif not running and self._rain_timer.isActive():
            self._rain_timer.stop()

    def set_logo_visible(self, visible: bool) -> None:
        """Show/hide the logo background (hidden once the conversation starts
        so the chat becomes plain black and text is always easy to read)."""
        if self._logo_visible != visible:
            self._logo_visible = visible
            self._sync_rain_timer()
            self.viewport().update()

    def showEvent(self, event) -> None:
        self._sync_rain_timer()
        super().showEvent(event)

    def hideEvent(self, event) -> None:
        self._sync_rain_timer()
        super().hideEvent(event)

    def _rescale_logo(self) -> None:
        if self._logo.isNull():
            return
        vp = self.viewport().size()
        # Fit inside 60% of the viewport (same cap as the Browse tab start
        # page), aspect ratio preserved; centered drawing letterboxes the rest.
        target = self._logo.size()
        target.scale(max(1, int(vp.width() * self.LOGO_MAX_RATIO)),
                     max(1, int(vp.height() * self.LOGO_MAX_RATIO)), Qt.KeepAspectRatio)
        # SmoothTransformation is bilinear: fine at ≤2x, but it aliases on
        # large downscales (1254px source -> ~500px viewport) — the neon
        # edges go jagged. Cascade alias-free 2:1 steps until within 2x of
        # the target, then do the final smooth scale (mipmap-style).
        img = self._logo.toImage()
        while img.width() > 2 * target.width() and img.width() > 1:
            img = img.scaled(max(1, img.width() // 2), max(1, img.height() // 2),
                             Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
        self._scaled_logo = QPixmap.fromImage(
            img.scaled(target, Qt.KeepAspectRatio, Qt.SmoothTransformation))

    def resizeEvent(self, event) -> None:
        self._rescale_logo()
        super().resizeEvent(event)

    def paintEvent(self, event) -> None:
        painter = QPainter(self.viewport())
        rect = self.viewport().rect()
        if self._logo_visible:
            gradient = QLinearGradient(rect.topLeft(), rect.bottomRight())
            gradient.setColorAt(0, QColor(self.BG_GRADIENT_START))
            gradient.setColorAt(1, QColor(self.BG_GRADIENT_END))
            painter.fillRect(rect, gradient)
            # Rain behind the logo: the banner's solid center stays crisp,
            # the letterbox margins carry the effect.
            self._rain.paint(painter, rect)
        else:
            painter.fillRect(rect, QColor("#000000"))
        if self._logo_visible and not self._scaled_logo.isNull():
            vp = self.viewport().rect()
            x = vp.x() + (vp.width() - self._scaled_logo.width()) // 2
            y = vp.y() + (vp.height() - self._scaled_logo.height()) // 2
            painter.setOpacity(self.LOGO_OPACITY)
            painter.drawPixmap(x, y, self._scaled_logo)
        painter.end()
        super().paintEvent(event)


# ---------------------------------------------------------------------------
# Chat panel styling
# ---------------------------------------------------------------------------

CHAT_CSS = """
/* Note: text background bands are applied programmatically per block in
   MainWindow._insert_html (opaque black) because CSS backgrounds on
   container elements are unreliable for block-level children. */
body { font-family: 'Inter', 'Segoe UI', sans-serif; font-size: 18px; color: #ffffff; background-color: transparent; }
p { padding: 2px 4px; }
.msg-user {
    border-left: 1px solid #2a7abf;
    padding: 4px 8px; margin: 3px 0; border-radius: 4px; color: #ffffff;
}
.msg-agent {
    border-left: 1px solid #a8edff;
    padding: 4px 8px; margin: 3px 0; border-radius: 4px; color: #ffffff;
}
.msg-event {
    border-left: 1px solid #1a2a4a;
    padding: 4px 10px; margin: 3px 0; border-radius: 4px;
    color: #ffffff; font-size: 18px;
}
.msg-debug {
    border-left: 1px solid #2a2a3a;
    padding: 4px 10px; margin: 3px 0; border-radius: 4px;
    color: #5a7a6a; font-size: 17px;
    font-family: 'JetBrains Mono', 'Cascadia Mono', 'Consolas', monospace;
    white-space: pre-wrap;
}
.msg-error {
    border-left: 1px solid #ff3366;
    padding: 4px 8px; margin: 3px 0; border-radius: 4px; color: #ff8080;
}
.msg-pending {
    border-left: 1px solid #ffcc00;
    padding: 4px 8px; margin: 3px 0; border-radius: 4px; color: #ffffff;
}
table { border-collapse: collapse; width: 100%; margin: 8px 0; border-radius: 6px; overflow: hidden; }
th { color: #ffffff; padding: 2px 8px; text-align: left; font-size: 18px; font-weight: 600; border-bottom: 1px solid #1a2a4a; }
td { border: none; border-bottom: 1px solid #1a2a4a; padding: 2px 8px; font-size: 18px; color: #ffffff; }
h2 { color: #ffffff; font-size: 21px; margin: 12px 0 6px 0; font-weight: 700; }
h3 { color: #ffffff; font-size: 20px; margin: 10px 0 4px 0; font-weight: 600; }
h4 { color: #ffffff; font-size: 18px; margin: 8px 0 4px 0; }
code { background-color: #000000; padding: 2px 6px; border-radius: 4px; font-family: 'JetBrains Mono', 'Cascadia Code', 'Fira Code', Consolas, monospace; font-size: 18px; color: #ffffff; }
hr { border: none; border-top: 1px solid #1a2a4a; margin: 12px 0; }
a { color: #ffffff; text-decoration: none; }
a:hover { color: #ffffff; }
ul { margin: 4px 0 4px 20px; }
ol { margin: 4px 0 4px 20px; }
li { margin: 2px 0; color: #ffffff; }
b { color: #ffffff; }
i { color: #ffffff; }
blockquote { border-left: 1px solid #1a2a4a; margin: 6px 0; padding: 4px 12px; color: #ffffff; }
"""


def _markdown_to_html(md: str) -> str:
    """Convert a subset of Markdown to HTML for QTextEdit.

    Handles: headings, bold, italic, code, links, horizontal rules,
    unordered/ordered lists, and pipe tables.
    """
    if not md:
        return ""

    lines = md.split("\n")
    html_lines: List[str] = []
    i = 0

    while i < len(lines):
        line = lines[i]
        stripped = line.strip()

        # Horizontal rule
        if re.match(r"^-{3,}$", stripped) or re.match(r"^\*{3,}$", stripped):
            html_lines.append("<hr>")
            i += 1
            continue

        # Headings
        m = re.match(r"^(#{1,4})\s+(.+)$", stripped)
        if m:
            level = len(m.group(1))
            text = _inline_md(m.group(2))
            html_lines.append(f"<h{level + 1}>{text}</h{level + 1}>")
            i += 1
            continue

        # Pipe table — collect consecutive table rows.
        if "|" in stripped and stripped.startswith("|") or (stripped.count("|") >= 2 and i + 1 < len(lines) and re.match(r"^\|[\s\-:|]+\|$", lines[i + 1].strip())):
            table_lines = []
            while i < len(lines) and "|" in lines[i].strip() and lines[i].strip().startswith("|"):
                table_lines.append(lines[i].strip())
                i += 1
            html_lines.append(_table_to_html(table_lines))
            continue

        # Unordered list
        if re.match(r"^[-*]\s+", stripped):
            items = []
            while i < len(lines) and re.match(r"^[-*]\s+", lines[i].strip()):
                items.append(_inline_md(re.sub(r"^[-*]\s+", "", lines[i].strip())))
                i += 1
            html_lines.append("<ul>" + "".join(f"<li>{it}</li>" for it in items) + "</ul>")
            continue

        # Ordered list
        if re.match(r"^\d+\.\s+", stripped):
            items = []
            while i < len(lines) and re.match(r"^\d+\.\s+", lines[i].strip()):
                items.append(_inline_md(re.sub(r"^\d+\.\s+", "", lines[i].strip())))
                i += 1
            html_lines.append("<ol>" + "".join(f"<li>{it}</li>" for it in items) + "</ol>")
            continue

        # Blockquote
        if stripped.startswith(">"):
            quote_lines = []
            while i < len(lines) and lines[i].strip().startswith(">"):
                quote_lines.append(_inline_md(lines[i].strip().lstrip("> ")))
                i += 1
            html_lines.append(f"<blockquote>{' '.join(quote_lines)}</blockquote>")
            continue

        # Empty line
        if not stripped:
            html_lines.append("<br>")
            i += 1
            continue

        # Regular paragraph
        html_lines.append(_inline_md(stripped))
        i += 1

    html = "\n".join(html_lines)
    # Collapse runs of blank lines — each becomes a full-height empty block
    # in QTextDocument, so consecutive ones stack into large empty bands.
    html = re.sub(r"(?:<br>\s*){2,}", "<br>", html)
    # Drop <br> adjacent to block elements (lists, tables, headings, quotes,
    # rules) — those already carry their own margins, so the extra <br> just
    # adds a big gap.
    html = re.sub(r"<br>\s*(?=<(?:ul|ol|table|h[234]|blockquote|hr)[ >])", "", html)
    html = re.sub(r"</(ul|ol|table|h[234]|blockquote)>\s*<br>", r"</\1>", html)
    # Trim leading/trailing line breaks.
    html = re.sub(r"^(?:\s*<br>)+|(?:<br>\s*)+$", "", html)
    return html


def _inline_md(text: str) -> str:
    """Convert inline markdown (bold, italic, code, links) to HTML."""
    # Escape HTML special chars first.
    text = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    # Inline code: `code`
    text = re.sub(r"`([^`]+)`", r"<code>\1</code>", text)
    # Bold: **text** or __text__
    text = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", text)
    text = re.sub(r"__(.+?)__", r"<b>\1</b>", text)
    # Italic: *text* or _text_ (but not inside bold markers)
    text = re.sub(r"(?<!\*)\*(?!\*)(.+?)(?<!\*)\*(?!\*)", r"<i>\1</i>", text)
    # Links: [text](url) — the URL is quote-encoded so a crafted one can't
    # break out of the href attribute (the text itself was escaped at the
    # top; quotes survive that pass, review 2026-09-15).
    def _md_link(m):
        url = m.group(2).replace('"', "%22")
        return f'<a href="{url}">{m.group(1)}</a>'
    text = re.sub(r"\[([^\]]+)\]\(([^)]+)\)", _md_link, text)
    return text


# Runs of this many non-space characters get zero-width spaces inserted so the
# QTextDocument line breaker can wrap them. Magnet links, info hashes and long
# URLs otherwise stay one unbreakable token and overflow the chat width.
_LONG_TOKEN_LIMIT = 28
_LONG_TOKEN_CHUNK = 20


def _break_long_tokens(html: str) -> str:
    """Insert zero-width spaces into long unbroken tokens in HTML text nodes.

    Tags are left untouched; entities (&amp;, &#123;) are never split.
    """
    def _soften(text: str) -> str:
        out = []
        # Split entities aside first so a break never lands inside one.
        for part in re.split(r"(&\w+;|&#\d+;)", text):
            if part.startswith("&") and part.endswith(";"):
                out.append(part)
                continue
            out.append(re.sub(
                rf"\S{{{_LONG_TOKEN_LIMIT},}}",
                lambda m: "\u200b".join(
                    m.group(0)[i:i + _LONG_TOKEN_CHUNK]
                    for i in range(0, len(m.group(0)), _LONG_TOKEN_CHUNK)
                ),
                part,
            ))
        return "".join(out)

    parts = re.split(r"(<[^>]+>)", html)
    for idx in range(0, len(parts), 2):  # even indices = text nodes
        if parts[idx]:
            parts[idx] = _soften(parts[idx])
    return "".join(parts)


def _table_to_html(table_lines: List[str]) -> str:
    """Convert pipe-delimited table lines to an HTML table."""
    if len(table_lines) < 2:
        return "<br>".join(table_lines)

    def parse_row(row: str) -> List[str]:
        row = row.strip()
        if row.startswith("|"):
            row = row[1:]
        if row.endswith("|"):
            row = row[:-1]
        return [c.strip() for c in row.split("|")]

    header = parse_row(table_lines[0])
    # Skip separator row (table_lines[1])
    body = [parse_row(r) for r in table_lines[2:]]

    html = '<table><tr>' + "".join(f"<th>{_inline_md(h)}</th>" for h in header) + '</tr>'
    for row in body:
        html += '<tr>' + "".join(f"<td>{_inline_md(c)}</td>" for c in row) + '</tr>'
    html += '</table>'
    return html


def format_size(num: int) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(num) < 1024:
            return f"{num:.1f} {unit}"
        num /= 1024
    return f"{num:.1f} PB"


def format_rate(num: int) -> str:
    if num < 1024:
        return f"{num} B/s"
    if num < 1024 ** 2:
        return f"{num / 1024:.1f} KB/s"
    if num < 1024 ** 3:
        return f"{num / 1024 ** 2:.1f} MB/s"
    return f"{num / 1024 ** 3:.2f} GB/s"


def _human_state(state: str) -> str:
    """Friendlier labels for raw libtorrent state names."""
    return {
        "downloading_metadata": "metadata",
        "queued_for_checking": "queued",
        "checking_files": "checking",
        "checking_resume_data": "resume check",
    }.get(state, state or "—")


def _fmt_eta(eta: Optional[int]) -> str:
    if not eta:
        return "—"
    h, r = divmod(eta, 3600)
    m, s = divmod(r, 60)
    if h:
        return f"{h}h {m:02d}m"
    if m:
        return f"{m}m {s:02d}s"
    return f"{s}s"


def _split_torrent_buckets(torrents: List[Dict[str, Any]]):
    """Split a torrent list into (ongoing, seeding) buckets.

    State-based, like _clear_completed_torrents: "seeding" and "finished"
    both mean complete (whether or not it is uploading right now). Splitting
    on ``progress >= 1.0`` would let a torrent at 99.996% (rounded to 1.0
    in the status dict) flicker onto the Seeding tab while its state still
    reads "downloading"."""
    downloading, seeding = [], []
    for t in torrents:
        (seeding if t.get("state") in ("seeding", "finished") else downloading).append(t)
    return downloading, seeding


# ---------------------------------------------------------------------------
# Custom deepflux:// URL scheme — serves internal pages (start page, etc.)
# without the about:blank / data: URL hacks. The scheme must be registered
# BEFORE any QWebEngineProfile is created (Chromium locks the scheme list at
# profile-init time), so register_deepflux_scheme() is called at the top of
# run_gui().
# ---------------------------------------------------------------------------
_DEEPFLUX_SCHEME = "deepflux"
_deepflux_scheme_registered = False


def register_deepflux_scheme() -> None:
    """Register the deepflux:// URL scheme with Chromium (idempotent).

    Must be called before the first QWebEngineProfile is created."""
    global _deepflux_scheme_registered
    if _deepflux_scheme_registered:
        return
    from PySide6.QtWebEngineCore import QWebEngineUrlScheme
    scheme = QWebEngineUrlScheme(QByteArray(_DEEPFLUX_SCHEME.encode()))
    scheme.setFlags(QWebEngineUrlScheme.Flag.SecureScheme
                    | QWebEngineUrlScheme.Flag.LocalScheme)
    QWebEngineUrlScheme.registerScheme(scheme)
    _deepflux_scheme_registered = True


class _DeepFluxSchemeHandler(QWebEngineUrlSchemeHandler):  # noqa: N801
    """Serves deepflux:// internal pages.

    Currently serves:
    - deepflux://start/  → the built-in start page (logo + clock)
    - deepflux://start   → same
    Any other path returns a simple 404 page.
    """

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._start_html = ""

    def set_start_page_html(self, html: str) -> None:
        """Provide the start-page HTML (built by MainWindow)."""
        self._start_html = html

    def requestStarted(self, request) -> None:  # noqa: N802
        from PySide6.QtCore import QBuffer, QIODevice
        path = request.requestUrl().path().strip("/")
        if path in ("start", ""):
            body = self._start_html or "<html><body><h1>DeepFlux</h1></body></html>"
            mime = "text/html; charset=utf-8"
        else:
            import html
            safe_path = html.escape(path)
            body = scale_qss(f"<html><body style='background:#000;color:#ffffff;font-family:sans-serif;"
                             f"display:flex;align-items:center;justify-content:center;height:100vh;margin:0'>"
                             f"<h2>404 — deepflux://{safe_path} not found</h2></body></html>")
            mime = "text/html; charset=utf-8"
        buf = QBuffer(self)
        buf.setData(body.encode("utf-8"))
        buf.open(QIODevice.OpenModeFlag.ReadOnly)
        request.respond(buf, mime)


class _BrowserPage(QWebEnginePage):
    """Custom QWebEnginePage that opens new windows/tabs in the internal
    browser instead of the external system browser, and enforces a
    navigation/permission/certificate policy consistent with a real
    browser:

    - ``magnet:`` links are intercepted and handed to the torrent engine
      (the page never navigates to them).
    - ``javascript:``/``vbscript:`` navigations from untrusted origins are
      blocked (XSS hardening).
    - TLS certificate errors surface a dialog so the user can decide
      whether to ignore them (default: reject).
    - ``window.alert()``/``confirm()``/``prompt()`` show native Qt dialogs
      instead of silently no-op'ing.
    - Geolocation/notifications/clipboard/media-capture permission
      requests show a dialog (default: deny).

    When a page calls window.open() or a link with target="_blank" is
    clicked, Chromium calls createWindow(). We emit a signal so the
    MainWindow can create a new internal tab with the requested URL."""

    # Emitted when a new window/tab should be created. Carries the URL.
    newTabRequested = Signal(QUrl)
    # Emitted when a magnet: (or other torrent) link is clicked. Carries
    # the full magnet URI so the MainWindow can add it to the engine.
    magnetRequested = Signal(str)
    # Emitted when a TLS certificate error needs a user decision. Carries
    # the QWebEngineCertificateError so the receiver can accept/reject it.
    certificateErrorRequested = Signal(object)
    # Emitted with a short status message for the browser status bar
    # (e.g. "Blocked javascript: navigation", "Magnet sent to engine").
    statusMessage = Signal(str)

    # Schemes that are handed off to the OS / app instead of the browser.
    _INTERCEPT_SCHEMES = ("magnet",)
    # Schemes blocked from top-level navigation entirely (anti-XSS/LFI).
    _BLOCKED_SCHEMES = ("javascript", "vbscript", "file", "data", "blob")
    _ALLOWED_SCHEMES = ("http", "https", "about", _DEEPFLUX_SCHEME)

    def __init__(self, profile, parent=None) -> None:
        super().__init__(profile, parent)
        # Hold live references to certificate-error objects pending a
        # user decision so they aren't garbage-collected before the
        # dialog resolves.
        self._pending_cert_errors: List[Any] = []

    def createWindow(self, _type):  # noqa: N802
        # Return a dummy page — we'll intercept the URL via urlChanged
        # and redirect it to a new tab.
        page = _BrowserPage(self.profile(), self)
        page.urlChanged.connect(self._on_new_page_url)
        return page

    def _on_new_page_url(self, url: QUrl) -> None:
        """When the dummy page gets a URL, emit it and delete the dummy."""
        sender = self.sender()
        if sender:
            sender.deleteLater()
        if url and not url.isEmpty():
            self.newTabRequested.emit(url)

    # -- navigation policy ----------------------------------------------------
    def acceptNavigationRequest(self, url: QUrl, nav_type, _is_main):  # noqa: N802
        """Intercept magnet: links and block dangerous schemes.

        Returning False cancels the navigation; the scheme handler is
        responsible for routing the URL to the right subsystem."""
        scheme = url.scheme().lower()
        if scheme in self._INTERCEPT_SCHEMES:
            self.magnetRequested.emit(url.toString())
            self.statusMessage.emit(f"Sent {scheme}: link to DeepFlux")
            return False
        if scheme in self._BLOCKED_SCHEMES:
            self.statusMessage.emit(f"Blocked {scheme}: navigation")
            return False
        if _is_main and scheme and scheme not in self._ALLOWED_SCHEMES:
            self.statusMessage.emit(f"Blocked unsupported {scheme}: navigation")
            return False
        if scheme == "about" and url.toString() != "about:blank":
            self.statusMessage.emit("Blocked unsupported about: navigation")
            return False
        return True

    # -- TLS certificate errors ----------------------------------------------
    def certificateError(self, error) -> bool:  # noqa: N802
        """Surface certificate errors to the user instead of silently
        rejecting. Non-overridable errors are always rejected; overridable
        ones emit a signal so the MainWindow can show a dialog."""
        if not error.isOverridable():
            self.statusMessage.emit(f"TLS error (not overridable): {error.description()}")
            return False
        # Keep the error alive until the dialog resolves it.
        self._pending_cert_errors.append(error)
        error.defer()
        self.certificateErrorRequested.emit(error)
        return False  # deferred — the dialog accepts/rejects later

    # -- JavaScript dialogs ---------------------------------------------------
    def javaScriptAlert(self, _frame, msg):  # noqa: N802
        """Show window.alert() as a native Qt message box."""
        title = self._safe_dialog_title()
        QMessageBox.information(self.view() if self.view() else None,
                                title, msg)

    def javaScriptConfirm(self, _frame, msg):  # noqa: N802
        """Show window.confirm() as a native Qt question dialog."""
        title = self._safe_dialog_title()
        r = QMessageBox.question(
            self.view() if self.view() else None, title, msg,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No)
        return r == QMessageBox.StandardButton.Yes

    def javaScriptPrompt(self, _frame, msg, default):  # noqa: N802
        """Show window.prompt() as a native Qt input dialog."""
        title = self._safe_dialog_title()
        parent = self.view() if self.view() else None
        text, ok = QInputDialog.getText(parent, title, msg, text=default)
        return (ok, text) if ok else (False, "")

    # -- permissions ----------------------------------------------------------
    def permissionRequest(self, feature):  # noqa: N802
        """Ask the user before granting geolocation/notifications/etc.

        Defaults to deny for sensitive capture features (camera/mic/
        screen) since this is a download-focused browser, not a general
        one; geolocation/notifications/clipboard get a prompt."""
        return self._decide_permission(feature, prompt=True, origin=self.url().toString())

    def featurePermissionRequest(self, security_origin, feature):  # noqa: N802
        """Same policy as permissionRequest (Qt emits both for some
        features depending on version)."""
        origin = security_origin.toString() if hasattr(security_origin, "toString") else str(security_origin)
        return self._decide_permission(feature, prompt=True, origin=origin)

    def _decide_permission(
        self, feature, prompt: bool, origin: str = "",
    ) -> "QWebEnginePage.PermissionPolicy":
        """Resolve a permission request with a user dialog or a safe default."""
        # Sensitive capture features: deny without prompting (no UI to
        # meaningfully grant camera/mic/screen access in this app).
        sensitive = (
            QWebEnginePage.Feature.MediaAudioCapture,
            QWebEnginePage.Feature.MediaVideoCapture,
            QWebEnginePage.Feature.MediaAudioVideoCapture,
            QWebEnginePage.Feature.DesktopAudioVideoCapture,
            QWebEnginePage.Feature.DesktopVideoCapture,
            QWebEnginePage.Feature.MouseLock,
        )
        if feature in sensitive:
            return QWebEnginePage.PermissionPolicy.PermissionDeniedByUser
        if not prompt:
            return QWebEnginePage.PermissionPolicy.PermissionDeniedByUser
        name = self._permission_name(feature)
        parent = self.view() if self.view() else None
        r = QMessageBox.question(
            parent, tr('Permission Request'),
            f"Origin:\n{origin or self.url().toString() or '(unknown)'}\n\n"
            f"This page wants to use: {name}.\nAllow?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No)
        return (QWebEnginePage.PermissionPolicy.PermissionGrantedByUser
                if r == QMessageBox.StandardButton.Yes
                else QWebEnginePage.PermissionPolicy.PermissionDeniedByUser)

    @staticmethod
    def _permission_name(feature) -> str:
        return {
            QWebEnginePage.Feature.Geolocation: "Location",
            QWebEnginePage.Feature.Notifications: "Notifications",
            QWebEnginePage.Feature.ClipboardReadWrite: "Clipboard read",
            QWebEnginePage.Feature.LocalFontsAccess: "Local fonts",
        }.get(feature, f"Feature {feature}")

    # -- helpers --------------------------------------------------------------
    def _safe_dialog_title(self) -> str:
        """Title for JS dialogs — the page title or the host, never empty."""
        title = self.title() or ""
        if title:
            return title[:80]
        try:
            host = self.url().host()
            return host or "JavaScript"
        except Exception:
            return "JavaScript"


def promote_open_link_action(menu: QMenu, action) -> bool:
    """Move `action` ("Open link in new tab") to the TOP of `menu`.

    Returns True when the menu was reordered. Only acts when the action is
    part of the standard menu and marked visible (QtWebEngine only adds
    link actions for link contexts, so plain right-clicks keep the normal
    menu). Separators exposed at the top by the move are dropped — a QMenu
    must never open on a separator row."""
    if action is None or not action.isVisible():
        return False
    if action not in menu.actions():
        return False
    menu.removeAction(action)
    acts = menu.actions()
    while acts and acts[0].isSeparator():
        menu.removeAction(acts.pop(0))
    menu.insertAction(menu.actions()[0] if menu.actions() else None, action)
    return True


class _BrowserView(QWebEngineView):
    """QWebEngineView whose link context menu puts "Open link in new tab"
    FIRST — the most-used right-click action in a browser (owner request
    2026-10-28). Everything else keeps QtWebEngine's standard order."""

    def contextMenuEvent(self, event) -> None:  # noqa: N102
        menu = self.createStandardContextMenu()
        promote_open_link_action(
            menu, self.page().action(QWebEnginePage.WebAction.OpenLinkInNewTab))
        menu.exec(event.globalPos())
        menu.deleteLater()


class _ElideLabel(QLabel):
    """QLabel that elides its text to whatever width it actually gets.

    A plain QLabel's minimumSizeHint is its FULL text width, so tab-title
    labels grew the tab strip's (and therefore the whole window's) minimum
    — with many tabs open the window ballooned to a huge size (owner
    report 2026-11-07). The browser tab strip must FIT the space it has,
    no matter how many tabs are open: this label reports a zero-width
    minimum and paints an elided copy of its text (full title in the
    tooltip)."""

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        ms = super().minimumSizeHint()
        ms.setWidth(0)
        return ms

    def paintEvent(self, _event) -> None:  # noqa: N102
        painter = QPainter(self)
        fm = self.fontMetrics()
        painter.drawText(
            self.rect(),
            int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
            fm.elidedText(self.text(), Qt.TextElideMode.ElideRight, self.width()),
        )


# Widest a browser tab chip may get, Chrome-style: tabs share the row and
# elide when narrow; a single long title must never stretch its chip (or
# the window) out.
_BROWSER_TAB_MAX_WIDTH = 220

# Small text indent that marks a File-menu row as belonging to a zone
# (headers sit flush left, items are pushed in — see _file_zone/_file_item).
_FILE_ITEM_INDENT = "    "


def _file_zone(menu: QMenu, title: str, first: bool = False) -> None:
    """Open a labeled zone in the flat File menu: a separator line followed
    by a bold disabled header row. QMenu.addSection() must NOT be used for
    this — its text does not render under the app stylesheet (verified
    offscreen 2026-09-10: only an unlabeled line appeared), so zones were
    invisible in the shipped menu."""
    if not first:
        menu.addSeparator()
    header = QAction(title, menu)
    font = header.font()
    font.setBold(True)
    header.setFont(font)
    header.setEnabled(False)
    menu.addAction(header)


def _file_item(menu: QMenu, text: str, *, indent: bool = True) -> QAction:
    """Add a clickable row to the File menu. Zone items carry the small
    _FILE_ITEM_INDENT so each zone reads as a block under its header; rows
    outside any zone (Exit) pass indent=False."""
    action = QAction(_FILE_ITEM_INDENT + text if indent else text, menu)
    menu.addAction(action)
    return action


class _MenuUrlHost(QWidget):
    """Address-bar container for the menu bar's right corner (owner change
    2026-11-04: the browser URL bar moved out of the auto-hide chrome into
    the menu row, right of Help). Its sizeHint tracks the fill width set by
    MainWindow._fit_menubar_url_host — QMenuBar anchors corner widgets by
    their sizeHint, so a plain QWidget's hint (the line edit's natural
    width) would snap the bar back to the window's right edge on every
    internal layout pass."""

    def __init__(self) -> None:
        super().__init__()
        self._fill_width = 240

    def set_fill_width(self, width: int) -> None:
        self._fill_width = max(1, int(width))

    def sizeHint(self) -> QSize:  # noqa: N802
        hint = super().sizeHint()
        return QSize(self._fill_width, hint.height())


class _BookmarksPopup(QMenu):
    """The Bookmarks toolbar popup (and its folder submenus). QMenu
    swallows right-clicks on plain actions (they never reach any
    handler), so this subclass turns a right press into a context menu
    for whatever is under the cursor: a top-level bookmark action
    (bookmark_urls) or a folder submenu title (folder_paths). Folder
    bookmark ROWS handle their own right-click via the row widgets.
    MainWindow._rebuild_bookmarks_bar keeps both maps in sync."""

    def __init__(self, title, parent):
        super().__init__(title, parent)
        # QAction -> bookmark url, for the top-level (plain-action) entries.
        self.bookmark_urls: Dict[QAction, str] = {}
        # QAction (a submenu's menuAction) -> full folder path.
        self.folder_paths: Dict[QAction, str] = {}

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.RightButton:
            act = self.actionAt(event.position().toPoint())
            url = self.bookmark_urls.get(act)
            folder = None if url else self.folder_paths.get(act)
            if url or folder:
                event.accept()
                # The popup STAYS OPEN under the context menu (owner
                # 2026-11-07: it vanishing the moment the remove menu
                # appeared felt like the menu crashed). Picking Remove
                # rebuilds the open menu in place — the entry disappears
                # live; dismissing the context menu leaves the popup for
                # further browsing.
                # Climb to the MainWindow: a SUBMENU's QObject parent is
                # its parent menu, not the window (and Qt may reparent
                # popup menus at show time — resolve at dispatch, never
                # cache).
                win = self.parent()
                while win is not None and not hasattr(win, "_bookmark_context_menu"):
                    win = win.parent()
                if win is not None:
                    pos = event.globalPosition().toPoint()
                    if url:
                        win._bookmark_context_menu(url, pos)
                    else:
                        win._bookmark_folder_context_menu(folder, pos)
                return
        super().mousePressEvent(event)


def _write_bytes_atomic(path: str, payload: bytes) -> None:
    """Temp + fsync + os.replace write. config.json must never be written in
    place — a truncated file loads as {} and silently wipes sources/keys
    (review 2026-11-06)."""
    tmp_path = path + ".importing"
    with open(tmp_path, "wb") as fh:
        fh.write(payload)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp_path, path)


def _reload_config_in_place(config: DeeptorrentConfig, path: str) -> None:
    """Replace a live config object's fields from the file at `path` WITHOUT
    rebinding the object, so every holder of the reference (agent loop, tool
    registry, background writers) sees the new values."""
    fresh = DeeptorrentConfig.from_file(path)
    for name in config.__dataclass_fields__:
        setattr(config, name, getattr(fresh, name))


class _EdgeSlide(QObject):
    """Smooth slide-in/out for the browser auto-hide banners.

    Owner request 2026-11-07: the top chrome (address bar + tab strip)
    and the left activity rail used to appear/vanish instantly; both now
    animate over DURATION_MS (half a second). The animation drives BOTH
    the minimum and the maximum of the axis on every frame — a
    layout-implied minimum (the chrome's fixed-height rows, the rail's
    fixed width) always beats a too-small maximum, so a maximum-only
    animation would be a visual no-op below the layout minimum. The
    natural constraints are captured at construction and restored on
    every exit path, so direct show()/hide() callers elsewhere (pure
    video fullscreen) never meet a collapsed widget.

    reveal()/collapse() animate; reversing mid-flight keeps the current
    extent and scales the duration to the remaining distance so a
    reversal never feels slower than the full slide. A completed collapse
    hides the widget (the layout then reserves nothing — same end state
    as the old instant hide) and fires on_hidden. hide_now()/show_now()
    jump instantly, for invisible contexts (tab switch, DOM fullscreen).

    natural() MUST be invariant under the slide's own constraint
    mutation: it is consulted at animation start (and, for a from-hidden
    reveal, right after the axis was zeroed), so it can never read the
    animated axis' live minimum/maximum — that is exactly what _set_axis
    mutates every frame. Capture a constant at wiring time (a stored
    fixed width) or use sizeHint(), which constraints don't affect.
    """

    DURATION_MS = 500  # owner-requested half-second slide

    def __init__(self, widget, natural, on_hidden=None, *, vertical=True,
                 parent=None):
        super().__init__(parent or widget)
        self._w = widget
        self._natural_of = natural        # () -> full extent in px
        self._on_hidden = on_hidden       # called when a collapse completes
        self._vertical = vertical
        self._restore = self._mins()      # natural (min, max) constraints
        self._anim = QVariantAnimation(self)
        self._anim.valueChanged.connect(self._apply)
        self._anim.finished.connect(self._finished)
        self._target = None               # None | "shown" | "hidden"
        self._cur = None                  # last applied extent in px
        self._full = None                 # natural extent of this anim cycle
        self._retargeting = False         # finished() fired by our own stop()

    # -- axis plumbing -----------------------------------------------------

    def _mins(self):
        if self._vertical:
            return self._w.minimumHeight(), self._w.maximumHeight()
        return self._w.minimumWidth(), self._w.maximumWidth()

    def _set_axis(self, value):
        if self._vertical:
            self._w.setMinimumHeight(value)
            self._w.setMaximumHeight(value)
        else:
            self._w.setMinimumWidth(value)
            self._w.setMaximumWidth(value)

    def _apply(self, value):
        self._cur = int(value)
        self._set_axis(self._cur)

    def _restore_axis(self):
        lo, hi = self._restore
        if self._vertical:
            self._w.setMinimumHeight(lo)
            self._w.setMaximumHeight(hi)
        else:
            self._w.setMinimumWidth(lo)
            self._w.setMaximumWidth(hi)

    # -- animation -----------------------------------------------------------

    def _stop_anim(self):
        """Stop without running the completion handler."""
        self._target = None
        self._retargeting = True
        try:
            # Some Qt builds emit finished on stop; the guard eats either.
            self._anim.stop()
        finally:
            self._retargeting = False

    def _animate_to(self, target):
        """Start (or reverse) the slide toward `target` ("shown"/"hidden").

        The natural extent is read from natural() only while at rest and
        cached for the whole animation cycle: mid-flight the widget's own
        constraints are polluted (the rail's natural width IS its
        minimumWidth), so a reversal must reuse the value captured when
        the cycle began — otherwise it would animate toward the polluted
        extent and pop to the restored size on completion.
        """
        running = self._anim.state() == QAbstractAnimation.State.Running
        if not running:
            self._full = max(1, int(self._natural_of()))
        full = self._full
        end = 0 if target == "hidden" else full
        if running:
            start = self._cur if self._cur is not None else full
        elif target == "hidden":
            start = full
        else:
            start = 0
        self._stop_anim()
        self._target = target
        self._anim.setStartValue(start)
        self._anim.setEndValue(end)
        self._anim.setDuration(
            max(1, round(self.DURATION_MS * abs(end - start) / full)))
        self._anim.setEasingCurve(QEasingCurve.OutCubic)
        self._anim.start()

    def _finished(self):
        if self._retargeting:
            return
        target, self._target = self._target, None
        if target == "hidden":
            self._restore_axis()
            self._w.hide()
            if self._on_hidden is not None:
                self._on_hidden()
        elif target == "shown":
            self._restore_axis()

    # -- public API ------------------------------------------------------------

    def reveal(self):
        """Slide in. No-op when already shown (or sliding in)."""
        if self._target == "shown":
            return
        if self._target is None and not self._w.isHidden():
            return
        if self._w.isHidden():
            # Appear at zero extent first, then grow — the widget must be
            # visible for the slide to be seen at all.
            self._set_axis(0)
            self._w.show()
        self._animate_to("shown")

    def collapse(self):
        """Slide out. No-op when already hidden (or sliding out)."""
        if self._target == "hidden":
            return
        if self._target is None and self._w.isHidden():
            return
        self._animate_to("hidden")

    def is_animating_out(self) -> bool:
        """True while a collapse is in flight — mid-slide the semantic
        "hidden" flag is still down (it flips on completion), so callers
        that must not leave a half-hidden banner behind check this."""
        return self._target == "hidden"

    def hide_now(self):
        """Instant hide, any animation discarded (invisible contexts)."""
        self._stop_anim()
        self._restore_axis()
        self._cur = 0
        self._w.hide()

    def show_now(self):
        """Instant show at natural size, any animation discarded."""
        self._stop_anim()
        self._restore_axis()
        self._cur = int(self._natural_of())
        self._w.show()


class MainWindow(QMainWindow):
    # Merged Agents-tab input: Enter/Agent = conversational torrent agent,
    # Ctrl+Enter/Search = instant web sweep.
    _INPUT_PLACEHOLDER = "AI Deep Search ... (Enter = agent, Ctrl+Enter = web)"
    # Browser auto-hide: how close to a window edge the cursor must come
    # (px) to reveal the hidden chrome (top) / activity rail (left).
    _EDGE_REVEAL_PX = 10
    # Grace the visible chrome gets after the mouse LEAVES it before it
    # slides away (owner 2026-11-07: 400ms felt instant — the toolbar
    # banner vanished while you were still aiming around it).
    _CHROME_HIDE_GRACE_MS = 2000

    def __init__(self, config_path: Optional[str] = None,
                 progress=None) -> None:
        """``progress`` (7.8): optional callback ``(stage_key, fraction)``
        invoked between construction stages so the mini player's morph can
        show an honest progress bar (the callback pumps the event loop).
        None (every existing caller) = zero overhead, identical behavior."""
        super().__init__()
        self._progress_cb = progress
        self._mini_view = False  # True while the mini player owns the surface
        self.config_path = config_path or DeeptorrentConfig.default_config_path()
        self.config = DeeptorrentConfig.from_file(self.config_path)
        # "local" (bundled llama.cpp server) is keyless by design — it must
        # not be downgraded to the offline demo mode.
        if (not self.config.llm.api_key
                and self.config.llm.provider not in ("custom", "local")):
            self.config.llm.provider = "dummy"

        self.engine = TorrentEngine(
            download_limit_kb=self.config.torrents.download_rate_limit_kb,
            upload_limit_kb=self.config.torrents.upload_rate_limit_kb,
            listen_port=self.config.torrents.listen_port,
            max_connections=self.config.torrents.max_connections,
            max_downloading_torrents=self.config.torrents.max_downloading_torrents,
            max_seeding_torrents=self.config.torrents.max_seeding_torrents,
            max_active_torrents=self.config.torrents.max_active_torrents,
            max_queued_torrents=self.config.torrents.max_queued_torrents,
            auto_manage_interval_seconds=self.config.torrents.auto_manage_interval_seconds,
            seed_ratio_limit=self.config.torrents.seed_ratio_limit,
            seed_time_limit_minutes=self.config.torrents.seed_time_limit_minutes,
        )
        self.engine.start()
        self._state_manager = TorrentStateManager(
            str(Path.home() / ".deeptorrent")
        )
        self._agent_signals = _AgentSignals()
        self._agent_signals.event.connect(self._on_agent_event)
        self._agent_signals.finished.connect(self._on_agent_finished)
        self._agent_thread: Optional[threading.Thread] = None
        self._search_thread: Optional[threading.Thread] = None
        self._search_timed_out_flag = False
        # Live token-streaming state: doc position where the streamed reply
        # text begins (replaced by the rendered bubble when finished), and
        # whether a reasoning stream block is currently open.
        self._stream_content_start: Optional[int] = None
        self._stream_reasoning_started = False
        # Elapsed-time ticker shown while the agent is working.
        self._busy_started = 0.0
        self._busy_timer = QTimer(self)
        self._busy_timer.setInterval(1000)
        self._busy_timer.timeout.connect(self._tick_busy)
        self._refresh_signals = _RefreshSignals()
        self._refresh_signals.torrents.connect(self._render_torrents)
        self._refresh_signals.stream_status.connect(self._on_stream_status)
        self._refresh_inflight = False
        self._selected_hash: Optional[str] = None
        # Stream-while-downloading: info_hash -> wait state (buffer threshold).
        self._stream_waits: Dict[str, Dict[str, Any]] = {}
        # Active torrent stream being playback-capped at the verified
        # download frontier (see _register_stream_playback).
        self._stream_active: Optional[Dict[str, Any]] = None
        self._player_pos: tuple = (0.0, 0.0)
        self._stream_tick_timer = QTimer(self)
        self._stream_tick_timer.setInterval(1000)
        self._stream_tick_timer.timeout.connect(self._on_stream_playback_tick)
        # Tray + completion notifications.
        self._tray: Optional[QSystemTrayIcon] = None
        self._last_notify_path = ""
        self._known_complete: Optional[set] = None
        # --- Download manager (IDM-style) ---  (created before the agent's
        # tool registry: the add_download tool submits jobs to it)
        self._dl_engine = DownloadEngine(self.config.download)
        self._dl_engine.start()
        self._dl_api = ControlAPI(self._dl_engine, self.config.download.control_api_port)
        # File-association / second-instance opens arrive on the HTTP thread;
        # a queued Qt signal delivers them safely to the GUI thread.
        self._open_signals = _OpenSignals()
        self._open_signals.open_target.connect(self.open_target)
        self._dl_api.set_open_handler(self._open_signals.open_target.emit)
        self._play_signals = _PlaySignals()
        self._play_signals.play_stream.connect(self.play_web_stream)
        self._dl_api.set_play_handler(self._play_signals.play_stream.emit)
        if progress is None:
            self._dl_api.start()
        # During a staged morph (progress set) the server starts at the END
        # of __init__ instead: the progress hook pumps the event loop between
        # stages, and a queued /api/open delivered mid-build would reach
        # widgets that don't exist yet (chat error sink lives in a later
        # stage) — the AttributeError would abort the whole morph.

        self.tools = ToolRegistry(self.engine, self.config, dl_engine=self._dl_engine,
                                  enable_iptv_tools=_PLAY_TAB_SUPPORTED)
        self.agent = AgentLoop(
            self.engine, self.config, tools=self.tools,
            on_event=lambda evt: self._agent_signals.event.emit(evt),
        )
        if self.config.watchdog.enabled:
            self.agent.start_watchdog()
        # Agent task sessions (owner 2026-11-22, ZCode-style): every
        # conversation auto-saves locally into ~/.deeptorrent/agent_sessions
        # (DF_AGENT_SESSIONS override) and the Agent tab sidebar lists/
        # renames/deletes them. Boot deliberately starts BLANK — saved tasks
        # open only when clicked. All storage is local-only.
        self._sessions = SessionStore()
        self._session_id = ""       # "" = fresh unnamed task; set on first send
        self._session_name = ""
        self._transcript: List[Dict[str, str]] = []  # rendered lines {"k","t"}
        self._rss_monitor = RSSMonitor(self.config.rss)
        self._stage("engines", 35.0)

        # Jackett integration: auto-start the service when needed and keep the
        # sources list synced with Jackett's configured indexers. Checked at
        # startup (background thread — Jackett may need a cold start) and then
        # hourly; the sync itself is daily-gated inside maybe_auto_sync.
        self._jackett_notice_shown = False  # unreachable notice: once per session
        self._jackett_sync_thread: Optional[threading.Thread] = None
        self._start_jackett_sync()
        self._jackett_timer = QTimer(self)
        self._jackett_timer.setInterval(3600_000)  # 1h; sync itself is daily-gated
        self._jackett_timer.timeout.connect(self._start_jackett_sync)
        self._jackett_timer.start()
        self._ytdlp_notice_shown = False  # outdated notice: once per session
        self._ytdlp_wait_cursor = False
        self._ytdlp_runner = YtdlpUpdateRunner(self)
        self._ytdlp_runner.found.connect(self._on_ytdlp_found)
        self._ytdlp_runner.failed.connect(self._on_ytdlp_update_failed)
        self._ytdlp_runner.installed.connect(self._on_ytdlp_update_installed)
        threading.Thread(target=self._ytdlp_update_worker, daemon=True,
                         name="ytdlp-update").start()

        # Local AI (6.0): when the "local" provider is configured, reap any
        # orphaned llama-server from a previous run and make sure ours is up
        # (the installer step normally left it running). A configured-but-
        # missing model (e.g. a /VERYSILENT update skipped the step) surfaces
        # a dim notice pointing at the in-app download UI.
        threading.Thread(target=self._local_model_worker, daemon=True,
                         name="local-model-start").start()

        # In-app auto-update (Windows frozen builds only — the worker checks
        # and no-ops elsewhere). Daily-gated feed probe; installing always
        # goes through the update dialog's explicit "Update now".
        self._update_signals = _UpdateSignals()
        self._update_signals.found.connect(self._on_update_found)
        self._update_signals.status.connect(self._on_update_check_status)
        self._update_signals.download_done.connect(self._on_update_downloaded)
        self._update_signals.download_failed.connect(self._on_update_download_failed)
        self._update_notice_shown = False   # auto-prompt: once per session
        self._update_force_prompt = False   # manual check bypasses that guard
        self._update_check_running = False
        self._update_in_progress = False    # set while the apply helper owns our shutdown
        self._pending_update = None         # UpdateInfo for the running download
        threading.Thread(target=self._update_check_worker, daemon=True,
                         kwargs={"force": False}, name="update-check").start()

        # Per-exe Windows graphics preference for the built-in browser
        # (default "integrated" since 7.6, owner decision 2026-11-07 — the
        # dGPU pin's DXGI detection chain destabilized this machine and
        # drained laptop batteries; the integrated write needs no adapter
        # detection at all). Runs on a DELAYED daemon thread, NOT inline at
        # startup — the DXGI/registry work on the main thread during
        # startup disturbed the heap such that the frozen build's lazy
        # imports AV'd (2026-11-06 forensic: the PyInstaller archive-extract
        # fault tracked the call). Writing it late costs nothing: the
        # preference is only read when Chromium's GPU process starts on the
        # NEXT launch.
        threading.Thread(target=self._gpu_preference_worker, daemon=True,
                         name="gpu-preference").start()

        # Anonymous usage ping — powers the live "users online" count on the
        # website (deepflux.space). Payload: random install id + version + OS;
        # off-switch in Download settings. Every failure is silent.
        try:
            from infra import telemetry
            telemetry.start_heartbeat(self.config,
                                      data_dir=os.path.dirname(self.config_path))
        except Exception:
            logger.debug("telemetry heartbeat failed to start", exc_info=True)
        self._stage("services", 38.0)

        # --- Branding ---
        self.setWindowTitle(f"DeepFlux {APP_VERSION} - {tr('AI Deep Search')}")
        self.setGeometry(100, 100, 1200, 800)

        # Set window icon (shows in taskbar, title bar, alt-tab).
        icon_path = self._resolve_icon_path()
        if icon_path:
            self.setWindowIcon(QIcon(icon_path))
            # Also set the app icon for taskbar on Windows.
            if sys.platform == "win32":
                import ctypes
                try:
                    ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("deepflux.app")
                except Exception:
                    pass

        # Dark cyberpunk theme for the whole window.
        self.setStyleSheet(scale_qss("""
            /* === Global === */
            QMainWindow, QWidget {
                background-color: #05070c;
                color: #ffffff;
                font-family: "Inter", "Segoe UI", "Helvetica Neue", sans-serif;
            }
            QLabel {
                color: #ffffff;
            }

            /* === Menu bar === */
            QMenuBar {
                background-color: #080b12;
                color: #ffffff;
                border-bottom: 1px solid #1a2a4a;
                /* 1px top pad nudges the (top-anchored) menu chips down;
                   the icon row's top margin compensates so the corner
                   icons stay put (owner nudge 2026-11-07). */
                padding: 1px 0px 0px 0px;
            }
            /* v7.6 (owner 2026-11-07): menu titles sit on PERMANENT chips
               matching the tab-icon buttons (TopLeftCorner) — same #14203a
               rest fill (darkened from #1a2a4a, owner request), 4px radius,
               solid-accent hover, text centered in the chip. The physical
               gap between QMenuBar items is a fixed style metric (7px —
               layout() is None on this build, QSS margin is ignored), so
               visual separation comes from a 2px border colored EXACTLY
               like the bar (a "moat") instead of unmovable spacing. */
            QMenuBar::item {
                background-color: #14203a; color: #ffffff;
                border: 6px solid #080b12; border-radius: 9px;
                padding: 2px 8px;
            }
            QMenuBar::item:selected {
                background-color: #2a7abf; color: #ffffff;
                border: 6px solid #080b12;
            }
            QMenuBar::item:checked { background-color: #2a7abf; color: #ffffff; }
            /* Browser address bar in the menu-bar row (right of Help,
               Browse tab) — slimmer padding than the big inputs so the
               menu row stays close to its menus-only height. */
            QLineEdit#browser_url_bar { padding: 1px 10px; }

            /* === Agent quick-ask panel (v5) === */
            #agent_panel { background-color: #080b12; border-left: 1px solid #1a2a4a; }
            #agent_panel QLabel#panel_title { font-size: 16px; font-weight: 700; }

            /* === Agent first-run setup cards (v5.1) === */
            /* 7.6: chip language everywhere (owner 2026-11-07) — same
               recipe as the menu-bar chips: #14203a fill + invisible moat
               colored like the surrounding background, accent hover. */
            QPushButton#setup_card {
                background-color: #14203a;
                color: #ffffff;
                border-left: 6px solid #05070c;
                border-right: 6px solid #05070c;
                border-top: 2px solid #05070c;
                border-bottom: 2px solid #05070c;
                border-radius: 9px;
                padding: 6px 10px;
                font-size: 16px;
                font-weight: 600;
                text-align: left;
            }
            QPushButton#setup_card:hover {
                background-color: #2a7abf;
                color: #ffffff;
            }

            /* === Play section chips (v5.1) === */
            QPushButton#chip_btn {
                background: transparent;
                color: #ffffff;
                border: 1px solid #1a2a4a;
                border-radius: 999px;
                padding: 2px 14px;
                font-size: 15px;
            }
            QPushButton#chip_btn:hover { color: #ffffff; border-color: #2a7abf; }
            QPushButton#chip_btn[on="true"] {
                background-color: #1a2a4a;
                color: #ffffff;
                border: 1px solid #2a7abf;
            }

            /* === Status-bar chips + bell (v5; restyled 7.6 to match the
               menu-bar chips: permanent #14203a chip + 6px invisible moat
               colored like the status bar's own #080b12 background, solid
               accent hover) === */
            QPushButton#status_chip {
                background-color: #14203a;
                color: #ffffff;
                border-left: 6px solid #080b12;
                border-right: 6px solid #080b12;
                border-top: 2px solid #080b12;
                border-bottom: 2px solid #080b12;
                border-radius: 6px;
                padding: 0px 6px;
                font-size: 15px;
            }
            QPushButton#status_chip:hover {
                background-color: #2a7abf;
                color: #ffffff;
                border-left: 6px solid #080b12;
                border-right: 6px solid #080b12;
                border-top: 2px solid #080b12;
                border-bottom: 2px solid #080b12;
            }
            QMenu {
                background-color: #0b1120;
                color: #ffffff;
                border: 1px solid #1a2a4a;
                border-radius: 6px;
                padding: 4px;
            }
            QMenu::item { padding: 3px 20px; border-radius: 4px; }
            QMenu::item:selected { background-color: #1a2a4a; color: #ffffff; }

            /* === Tables === */
            QTableWidget {
                background-color: #080b12;
                color: #ffffff;
                gridline-color: #1a2a4a;
                border: 1px solid #1a2a4a;
                border-radius: 6px;
                selection-background-color: #1a2a4a;
                selection-color: #ffffff;
                alternate-background-color: #0a0e16;
                font-size: 18px;
            }
            QTableWidget::item { padding: 1px 4px; }
            QTableWidget::item:selected { background-color: #1a2a4a; color: #ffffff; }
            QHeaderView::section {
                background-color: #0b1120;
                color: #ffffff;
                border: none;
                border-bottom: 1px solid #1a2a4a;
                padding: 2px 4px;
                font-weight: 600;
                font-size: 17px;
            }

            /* === Buttons === */
            QPushButton {
                background-color: #0b1120;
                color: #ffffff;
                border: 1px solid #1a2a4a;
                border-radius: 3px;
                padding: 2px 10px;
                font-size: 18px;
                font-weight: 500;
            }
            QPushButton:hover {
                background-color: #1a2a4a;
                border: 1px solid #2a7abf;
                color: #ffffff;
            }
            QPushButton:pressed {
                background-color: #0a1a2a;
            }
            QPushButton:disabled {
                background-color: #080b12;
                color: #ffffff;
                border-color: #1a2a4a;
            }

            /* === Primary action buttons (accent) — 7.6: FILLED accent chip
               (was outline-on-dark); white text on the bright fill is the
               documented keep-white exception. === */
            QPushButton#btn_accent {
                background-color: #2a7abf;
                border-left: 6px solid #05070c;
                border-right: 6px solid #05070c;
                border-top: 2px solid #05070c;
                border-bottom: 2px solid #05070c;
                border-radius: 9px;
                padding: 2px 10px;
                color: #ffffff;
            }
            QPushButton#btn_accent:hover {
                background-color: #3b8ad2;
                color: #ffffff;
            }

            /* === Secondary buttons — 7.6 chip recipe (see setup_card). === */
            QPushButton#btn_secondary {
                background-color: #14203a;
                border-left: 6px solid #05070c;
                border-right: 6px solid #05070c;
                border-top: 2px solid #05070c;
                border-bottom: 2px solid #05070c;
                border-radius: 9px;
                padding: 2px 10px;
                color: #ffffff;
            }
            QPushButton#btn_secondary:hover {
                background-color: #2a7abf;
                color: #ffffff;
            }

            /* === ♫ Music toggle WHILE PLAYING (owner 2026-11-18; idle went
               dark 2026-11-19, then BLUE accent like the sibling buttons
               2026-11-22: white when playing, btn_accent when idle) — a
               white FILL with deliberately DARK text (themeable white would
               vanish on it; same keep-white-exception family, inverted). === */
            QPushButton#btn_music_on {
                background-color: #ffffff;
                border-left: 6px solid #05070c;
                border-right: 6px solid #05070c;
                border-top: 2px solid #05070c;
                border-bottom: 2px solid #05070c;
                border-radius: 9px;
                padding: 2px 10px;
                color: #0a1a2e;
            }
            QPushButton#btn_music_on:hover {
                background-color: #dbe9f8;
                color: #0a1a2e;
            }

            /* === Inputs === */
            QLineEdit {
                background-color: #080b12;
                color: #ffffff;
                border: 1px solid #1a2a4a;
                border-radius: 3px;
                padding: 2px 8px;
                font-size: 18px;
                selection-background-color: #1a2a4a;
            }
            QLineEdit:focus {
                border: 1px solid #2a7abf;
            }
            QLineEdit::placeholder {
                color: #ffffff;
            }
            /* Large hero inputs: Agent chat + Browser web search. */
            QLineEdit#big_input {
                font-size: 18px;
                padding: 6px 12px;
                border-radius: 6px;
            }

            /* === Chat panel === */
            QTextEdit {
                background-color: #05070c;
                color: #ffffff;
                border: none;
                font-size: 18px;
                line-height: 1.4;
            }

            /* === Tabs === */
            QTabWidget::pane {
                border: 1px solid #1a2a4a;
                background-color: #000000;
            }
            /* Main tab bar is hidden — navigation lives in the menus. */
            QTabWidget#main_tabs::pane {
                border: none;
                background-color: #000000;
            }
            QTabWidget#main_tabs::tab-bar {
                height: 0;
                border: none;
            }
            /* Torrent sub-tabs (Downloading/Seeding): a visible bar but no
               nested frame — the tables already fill the pane. */
            QTabWidget#torrent_tabs::pane {
                border: none;
                background-color: transparent;
            }
            /* Browser tab bar is hidden — the hover strip replaces it. */
            QTabWidget#browser_tabs::tab-bar {
                height: 0;
                border: none;
            }
            QTabWidget#browser_tabs::pane {
                border: none;
            }
            /* Browser tab strip: the row above the web view that reveals on
               hover at the top edge and pushes the page down (it never
               covers site content). The strip's own widget stylesheet makes
               it opaque — these rules keep inner containers transparent. */
            QWidget#browser_strip {
                background: transparent;
            }
            /* Direct children (tab chip container) stay transparent. */
            QWidget#browser_strip > QWidget {
                background: transparent;
            }
            /* Buttons inside the strip are opaque. */
            QWidget#browser_strip QPushButton,
            QWidget#browser_strip QToolButton {
                background-color: #080b12;
                color: #ffffff;
                border: 1px solid #1a2a4a;
                border-radius: 3px;
                padding: 2px 8px;
            }
            QWidget#browser_strip QPushButton:hover,
            QWidget#browser_strip QToolButton:hover {
                background-color: #1a2a4a;
                border: 1px solid #2a7abf;
                color: #ffffff;
            }
            QTabBar::tab {
                background-color: #080b12;
                color: #ffffff;
                padding: 2px 12px;
                margin-right: 2px;
                border: 1px solid #1a2a4a;
                border-bottom: none;
                border-top-left-radius: 6px;
                border-top-right-radius: 6px;
            }
            QTabBar::tab:selected {
                background-color: #05070c;
                color: #ffffff;
                border-color: #2a7abf;
            }
            QTabBar::tab:hover:!selected {
                color: #ffffff;
            }

            /* === Scroll bars === */
            QScrollBar:vertical {
                background: #080b12;
                width: 10px;
                border-radius: 5px;
            }
            QScrollBar::handle:vertical {
                background: #1a2a4a;
                min-height: 30px;
                border-radius: 5px;
            }
            QScrollBar::handle:vertical:hover {
                background: #2a7abf;
            }
            QScrollBar:horizontal {
                background: #080b12;
                height: 10px;
                border-radius: 5px;
            }
            QScrollBar::handle:horizontal {
                background: #1a2a4a;
                min-width: 30px;
                border-radius: 5px;
            }
            QScrollBar::handle:horizontal:hover {
                background: #2a7abf;
            }
            QScrollBar::add-line, QScrollBar::sub-line { height: 0; width: 0; }

            /* === Section labels === */
            QLabel#section_label {
                color: #ffffff;
                font-size: 17px;
                font-weight: 600;
                padding: 0px;
            }
        """))

        self._build_ui()
        self._start_refresh_timer()
        self._setup_status_bar()
        self._setup_shortcuts()
        self._setup_input_history()
        self.setAcceptDrops(True)

        # Restore window geometry from the previous session; always start
        # on the Agent tab (user request 3.5.4).
        if self.config.ui_geometry:
            try:
                self.restoreGeometry(QByteArray.fromBase64(self.config.ui_geometry.encode("ascii")))
            except Exception:
                pass
        self.main_tabs.setCurrentWidget(self._agents_tab)

        # Check for incomplete torrents from a previous session.
        QTimer.singleShot(1000, self._check_incomplete_torrents)

        # System tray icon (minimize-to-tray + completion toasts).
        self._setup_tray()
        if progress is not None:
            # Staged morph: the control API was withheld above — now every
            # widget exists and queued opens are safe.
            self._dl_api.start()
        self._stage("done", 100.0)

    def changeEvent(self, event) -> None:  # noqa: N802
        # Single source of truth for video-fullscreen chrome: the window can
        # leave fullscreen behind the player's back (Win+Down, showNormal()
        # from the tray / open_target / agent playback), which used to leave
        # the menu bar, tab bar and status bar hidden for good.
        super().changeEvent(event)
        if event.type() == QEvent.WindowStateChange and not self.isFullScreen():
            iptv = getattr(self, "iptv_tab", None)
            if iptv is not None:
                try:
                    iptv.sync_fullscreen_chrome(False)
                except Exception:
                    logger.exception("failed to restore fullscreen chrome")

    def set_video_fullscreen_chrome(self, on: bool) -> None:
        """Collapse layout and native Windows chrome around fullscreen video."""
        if sys.platform == "win32":
            try:
                import ctypes
                preference = ctypes.c_uint32(
                    _DWMWCP_DONOTROUND if on else _DWMWCP_DEFAULT)
                ctypes.windll.dwmapi.DwmSetWindowAttribute(
                    int(self.winId()), _DWMWA_WINDOW_CORNER_PREFERENCE,
                    ctypes.byref(preference), ctypes.sizeof(preference))
            except (AttributeError, OSError):
                pass
        m = 0 if on else 4
        self._tabs_layout.setContentsMargins(m, m, m, m)

    def set_video_pure_chrome(self, on: bool) -> None:
        """Hide the app chrome regular fullscreen KEEPS (activity rail, agent
        side panel) for pure fullscreen, and restore it afterwards.

        Regular fullscreen deliberately leaves the menus visible (the look
        the owner likes); pure fullscreen is video-ONLY, so everything else
        goes. Visibility is snapshotted on entry so an open agent panel
        comes back exactly as it was."""
        if on:
            if getattr(self, "_pure_chrome_saved", None) is None:
                self._pure_chrome_saved = (self.agent_panel.isVisibleTo(self),)
            self.agent_panel.hide()
        else:
            saved = getattr(self, "_pure_chrome_saved", None)
            if saved is not None:
                self.agent_panel.setVisible(saved[0])
                self._pure_chrome_saved = None

    def _restore_splitters(self) -> None:
        """Restore user-adjusted splitter sizes from the previous session."""
        # NOTE: versioned keys ("agent_v5", "browser_v4") — when a layout's
        # default ratio changes, bump the key so stale saved states from the
        # old layout don't override the new default.
        for name, splitter in (
            ("download_v5_stack", self.agent_splitter),
            ("commander_v1", self.commander_tab.splitter),
        ):
            state = self.config.ui_splitters.get(name, "")
            if state:
                try:
                    splitter.restoreState(QByteArray.fromBase64(state.encode("ascii")))
                except Exception:
                    pass

    def _save_splitters(self) -> None:
        """Persist splitter sizes so the layout survives restarts."""
        for name, splitter in (
            ("download_v5_stack", self.agent_splitter),
            ("commander_v1", self.commander_tab.splitter),
        ):
            try:
                self.config.ui_splitters[name] = bytes(splitter.saveState().toBase64()).decode("ascii")
            except Exception:
                pass

    def _resolve_icon_path(self) -> str:
        """Find the icon file — works in dev mode and PyInstaller bundle."""
        candidates = [
            # Dev mode: relative to project root.
            os.path.join(os.path.dirname(__file__), "..", "packaging", "icon.ico"),
            os.path.join(os.path.dirname(__file__), "..", "DeepTorrent.png"),
            # PyInstaller bundle.
            os.path.join(sys._MEIPASS, "packaging", "icon.ico") if hasattr(sys, "_MEIPASS") else "",
            os.path.join(sys._MEIPASS, "DeepTorrent.png") if hasattr(sys, "_MEIPASS") else "",
        ]
        for path in candidates:
            if path and os.path.isfile(path):
                return os.path.abspath(path)
        return ""

    def _resolve_logo_path(self) -> str:
        """Find the logo PNG for the branding header."""
        candidates = [
            os.path.join(os.path.dirname(__file__), "..", "packaging", "logo_48.png"),
            os.path.join(os.path.dirname(__file__), "..", "DeepFlux.png"),
            os.path.join(sys._MEIPASS, "packaging", "logo_48.png") if hasattr(sys, "_MEIPASS") else "",
            os.path.join(sys._MEIPASS, "DeepFlux.png") if hasattr(sys, "_MEIPASS") else "",
        ]
        for path in candidates:
            if path and os.path.isfile(path):
                return os.path.abspath(path)
        return ""

    def _stage(self, stage: str, fraction: float) -> None:
        """Report a construction milestone to the morph progress bar (no-op
        when MainWindow was built the normal way)."""
        cb = getattr(self, "_progress_cb", None)
        if cb is not None:
            try:
                cb(stage, fraction)
            except Exception:
                logger.debug("progress callback failed", exc_info=True)

    def _resolve_banner_path(self) -> str:
        """Wordmark banner for the Agent tab background — resolved by the
        Qt-free shared resolver (7.8: also the mini player's idle background;
        single source of truth in gui/brand_assets.py)."""
        from gui.brand_assets import resolve_banner_path
        return resolve_banner_path()

    def _resolve_watermark_path(self) -> str:
        """Full-size logo PNG for the chat watermark (prefers high-res) —
        shared resolver, see gui/brand_assets.py."""
        from gui.brand_assets import resolve_logo_path
        return resolve_logo_path()

    def _load_browser_icon(self, name: str) -> QIcon:
        """Load an SVG or PNG icon for the browser nav bar."""
        # Try SVG first (crisp at any size), then PNG fallback.
        for ext in ("svg", "png"):
            candidates = [
                os.path.join(os.path.dirname(__file__), "..", "packaging", "icons", f"{name}.{ext}"),
                os.path.join(sys._MEIPASS, "packaging", "icons", f"{name}.{ext}") if hasattr(sys, "_MEIPASS") else "",
            ]
            for path in candidates:
                if path and os.path.isfile(path):
                    if ext == "svg":
                        with open(path, "rb") as f:
                            data = QByteArray(f.read())
                        renderer = QSvgRenderer(data)
                        if renderer.isValid():
                            pixmap = QPixmap(20, 20)
                            pixmap.fill(Qt.GlobalColor.transparent)
                            from PySide6.QtGui import QPainter
                            painter = QPainter(pixmap)
                            renderer.render(painter)
                            painter.end()
                            return QIcon(pixmap)
                    else:
                        return QIcon(path)
        return QIcon()

    def _build_ui(self) -> None:
        central = QWidget()
        self.setCentralWidget(central)
        outer_layout = QVBoxLayout(central)
        outer_layout.setContentsMargins(0, 0, 0, 0)
        outer_layout.setSpacing(0)

        # --- Main content: a single tabbed interface ---
        layout = QHBoxLayout()
        layout.setContentsMargins(4, 4, 4, 4)
        outer_layout.addLayout(layout)
        self._tabs_layout = layout  # margins collapse during fullscreen video

        # Top-level tabs — tab bar hidden; navigation lives in the menus
        # via "Go to" items. QSS collapses the bar so the layout can't
        # re-expand it (plain .hide() doesn't stick on Qt).
        self.main_tabs = QTabWidget()
        self.main_tabs.setObjectName("main_tabs")
        self.main_tabs.tabBar().hide()
        layout.addWidget(self.main_tabs)

        # --- Agents tab: one merged deep-search window ---------------------
        # A single history + input row serving both pipelines:
        #   Enter / [Agent]         -> the conversational torrent agent
        #   Ctrl+Enter / [Search]   -> instant web sweep (no agent turn)
        # The DeepFlux logo shows centered until the first message is sent.
        self._stage("agent", 48.0)
        agents_tab = QWidget()
        agents_tab.setStyleSheet("background-color: #000000;")
        agents_tab_layout = QVBoxLayout(agents_tab)
        agents_tab_layout.setContentsMargins(0, 0, 0, 0)

        # Tasks sidebar (owner 2026-11-22): ZCode-style session list left of
        # the chat. Every conversation auto-saves as a local task; click to
        # reopen (transcript + full LLM context), rename, delete. The bar is
        # a pure view — persistence lives in MainWindow + agent/sessions.py.
        agents_splitter = QSplitter(Qt.Horizontal)
        agents_splitter.setContentsMargins(0, 0, 0, 0)
        agents_splitter.setChildrenCollapsible(True)
        self._agents_splitter = agents_splitter
        self._sessions_bar = AgentSessionsBar()
        self._sessions_bar.set_sessions(self._sessions.list_sessions())
        self._sessions_bar.new_requested.connect(self._on_task_new)
        self._sessions_bar.selected.connect(self._on_task_selected)
        self._sessions_bar.rename_requested.connect(self._on_task_rename)
        self._sessions_bar.delete_requested.connect(self._on_task_delete)
        agents_splitter.addWidget(self._sessions_bar)
        agents_chat_col = QWidget()
        agents_col_layout = QVBoxLayout(agents_chat_col)
        agents_col_layout.setContentsMargins(0, 0, 0, 0)
        agents_splitter.addWidget(agents_chat_col)
        agents_splitter.setStretchFactor(0, 0)
        agents_splitter.setStretchFactor(1, 1)
        agents_splitter.setCollapsible(1, False)  # the chat itself never folds away
        agents_splitter.setSizes([210, 900])
        agents_tab_layout.addWidget(agents_splitter)

        # Hardware HUD (6.1) REMOVED in 7.6 (owner decision 2026-11-07):
        # the always-on CPU/RAM/GPU strip's 2s sampler was bisect-proven to
        # be the boot-crash trigger on the dev machine (worker bisect: base
        # stripped run + manual agent chat = alive; HUD re-enabled ALONE =
        # AV in ~30s, repeatedly). infra/hardware_monitor.py STAYS — the
        # local-AI model picker's GPU detection uses it.

        self.chat_history = _ChatHistoryEdit(self._resolve_banner_path())
        self.chat_history.setReadOnly(True)
        self.chat_history.setOpenLinks(False)
        # Bottom dead-zone (~2 rows): at max scroll the viewport fold lands in
        # this blank strip instead of clipping the last content row in half
        # (most visible on the 20-row web-sweep results table).
        self.chat_history.setViewportMargins(0, 0, 0, 28)
        self.chat_history.anchorClicked.connect(self._on_chat_link_clicked)
        self.chat_history.document().setDefaultStyleSheet(scale_qss(CHAT_CSS))
        self.chat_history.setStyleSheet(scale_qss("QTextBrowser { background-color: transparent; color: #ffffff; border: 1px solid #1a2a4a; border-radius: 3px; padding: 2px; }"))
        agents_col_layout.addWidget(self.chat_history)

        # First-run setup cards (v5.1): visible while the chat is fresh, so a
        # new install lands on "what do I do first" instead of a black void.
        # Hidden by the first real user message (the auto-greeting keeps them
        # up); Clear brings them back.
        # ResponsiveRow + OverflowRow (2026-11-22): the cards used to demand
        # ~1250px and locked the whole window wide. The cards are valid
        # overflow candidates — the app only hides the whole CONTAINER, never
        # an individual card, so OverflowRow stays the only per-card hider.
        self._onboarding = ResponsiveRow()
        onb_row = QHBoxLayout(self._onboarding)
        onb_row.setContentsMargins(2, 2, 2, 6)
        onb_row.setSpacing(10)
        onb_cards = []
        for icon, title, tip, handler in self._onboarding_cards():
            card = QPushButton(f"{icon}  {title}")
            card.setObjectName("setup_card")
            card.setToolTip(tip)
            card.clicked.connect(handler)
            onb_row.addWidget(card)
            onb_cards.append(card)
        onb_row.addStretch(1)
        agents_col_layout.addWidget(self._onboarding)
        # Rightmost card folds into "⋯" first.
        self._onboarding_overflow = OverflowRow(self._onboarding, tuple(reversed(onb_cards)))

        # ResponsiveRow + OverflowRow (2026-11-22): the full row (input +
        # 🎤 + Clear + Status + YOLO + ♫ + Search + Ask Agent) demanded
        # ~880px and locked the window wide. Optional toggles fold into a
        # "⋯" menu on narrow windows; the input + Search + Ask Agent core
        # stays. Candidates: widgets the app itself never hides (music_btn
        # may not exist on macOS — the tuple is built conditionally).
        agent_input_row = ResponsiveRow()
        agent_input_layout = QHBoxLayout(agent_input_row)
        self.chat_input = QLineEdit()
        self.chat_input.setObjectName("big_input")
        self.chat_input.setPlaceholderText(tr(self._INPUT_PLACEHOLDER))
        self.chat_input.returnPressed.connect(self._on_send)
        agent_input_layout.addWidget(self.chat_input)

        voice_btn = QPushButton(tr('🎤'))
        voice_btn.setObjectName("btn_secondary")
        voice_btn.setToolTip(tr('Dictate to the agent (local whisper, offline) — click to start, click again to stop & send'))
        voice_btn.setFixedWidth(44)
        voice_btn.clicked.connect(self._on_voice_toggle)
        self.voice_btn = voice_btn
        agent_input_layout.addWidget(voice_btn)

        clear_btn = QPushButton(tr('Clear'))
        clear_btn.setObjectName("btn_secondary")
        clear_btn.setToolTip(tr(
            "Start a fresh task — the current conversation stays saved in the tasks sidebar"))
        clear_btn.clicked.connect(self._clear_chat)
        self.clear_btn = clear_btn
        agent_input_layout.addWidget(clear_btn)

        status_btn = QPushButton(tr('Status'))
        status_btn.setObjectName("btn_secondary")
        status_btn.setToolTip(tr('Show Agent capabilities, integrations, and execution limits'))
        status_btn.clicked.connect(self._show_agent_diagnostics)
        agent_input_layout.addWidget(status_btn)

        yolo_btn = QPushButton(tr('YOLO'))
        yolo_btn.setObjectName("btn_secondary")
        yolo_btn.setCheckable(True)
        yolo_btn.setChecked(self.config.llm.yolo_mode)
        yolo_btn.setToolTip(
            "YOLO mode: the agent runs EVERYTHING without asking — shell\n"
            "commands, downloads, file deletions, settings writes. On by\n"
            "default; this button turns it off; applies to the next message."
        )
        yolo_btn.clicked.connect(self._on_yolo_toggle)
        self.yolo_btn = yolo_btn
        self._sync_yolo_button()
        agent_input_layout.addWidget(yolo_btn)

        # ♫ Background music (owner 2026-11-18): the bundled looping track.
        # Stops whenever other media opens (mini player / Play tab) and when
        # toggled off — never auto-resumes. macOS ships no player stack, so
        # the button simply doesn't exist there.
        from gui.agent_music import MUSIC_SUPPORTED
        self.music_btn = None
        if MUSIC_SUPPORTED:
            music_btn = QPushButton(tr('♫'))
            music_btn.setObjectName("btn_accent")   # blue like the sibling buttons when idle (owner 2026-11-22; dark chip 2026-11-19→11-22)
            music_btn.setCheckable(True)
            music_btn.setFixedWidth(44)
            music_btn.setToolTip(tr(
                'Background music on/off — loops until you turn it off;\n'
                'stops automatically when other media opens'))
            music_btn.clicked.connect(self._on_music_toggle)
            self.music_btn = music_btn
            from gui import agent_music
            agent_music.controller().add_state_listener(self._sync_music_button)
            agent_input_layout.addWidget(music_btn)

        search_btn = QPushButton(tr('Search'))
        search_btn.setObjectName("btn_accent")
        search_btn.setToolTip(tr('Instant web sweep — no agent involved (Ctrl+Enter)'))
        search_btn.clicked.connect(self._on_search_send)
        self.search_btn = search_btn
        agent_input_layout.addWidget(search_btn)

        send_btn = QPushButton(tr('Ask Agent'))
        send_btn.setObjectName("btn_accent")
        send_btn.setToolTip(tr('Send the message to the AI agent (Enter)'))
        send_btn.clicked.connect(self._on_agent_button)
        self.send_btn = send_btn
        agent_input_layout.addWidget(send_btn)
        agents_col_layout.addWidget(agent_input_row)
        # Hide-first order: ♫ and 🎤 fold first (least essential), Clear /
        # YOLO / Status last; the input + Search + Ask Agent core remains.
        overflow_candidates = []
        if self.music_btn is not None:
            overflow_candidates.append(self.music_btn)
        overflow_candidates.extend((self.voice_btn, status_btn,
                                    self.yolo_btn, self.clear_btn))
        self._agent_input_overflow = OverflowRow(agent_input_row, tuple(overflow_candidates))

        # --- Torrents panel (top-right of the Agent tab) ---
        torrents_tab = QWidget()
        torrents_tab_layout = QVBoxLayout(torrents_tab)
        torrents_tab_layout.setContentsMargins(0, 0, 0, 0)

        # Quick-action buttons above the torrent list. ResponsiveRow: the
        # row's button minimums (~640px) overflow into a "⋯" menu on narrow
        # windows instead of locking the window wide.
        torrents_btn_row = ResponsiveRow()
        btn_layout = QHBoxLayout(torrents_btn_row)
        add_magnet_btn = QPushButton(tr('+ Magnet'))
        add_magnet_btn.setObjectName("btn_accent")
        add_magnet_btn.setToolTip(tr('Add a torrent from a magnet link'))
        add_magnet_btn.clicked.connect(self._add_magnet_dialog)
        btn_layout.addWidget(add_magnet_btn)
        add_file_btn = QPushButton(tr('+ Torrent File'))
        add_file_btn.setObjectName("btn_accent")
        add_file_btn.setToolTip(tr('Add a torrent from a .torrent file'))
        add_file_btn.clicked.connect(self._add_torrent_file_dialog)
        btn_layout.addWidget(add_file_btn)
        rss_btn = QPushButton(tr('RSS'))
        rss_btn.setToolTip(tr('Manage RSS feeds and their downloads'))
        rss_btn.clicked.connect(self._open_rss_dialog)
        btn_layout.addWidget(rss_btn)
        btn_layout.addStretch()
        remove_btn = QPushButton(tr('Remove'))
        remove_btn.setToolTip(tr('Remove the selected torrent from the list (keep files)'))
        remove_btn.clicked.connect(self._remove_selected_torrent)
        btn_layout.addWidget(remove_btn)
        clear_completed_btn = QPushButton(tr('Clear Completed'))
        clear_completed_btn.setToolTip(tr('Drop finished torrents from the list (files stay)'))
        clear_completed_btn.clicked.connect(self._clear_completed_torrents)
        btn_layout.addWidget(clear_completed_btn)
        torrents_tab_layout.addWidget(torrents_btn_row)
        self._torrent_btn_overflow = OverflowRow(torrents_btn_row, (
            clear_completed_btn, remove_btn, rss_btn, add_file_btn,
        ))

        torrents_label = QLabel(tr('◈ Torrents'))
        torrents_label.setObjectName("section_label")
        torrents_tab_layout.addWidget(torrents_label)
        # Two sub-tabs (owner request 2026-12-30): the default "Downloading"
        # tab carries only ongoing downloads; torrents that reached 100% and
        # are seeding (or finished) live on their own "Seeding" tab,
        # qBittorrent-style — the main list stays clean.
        self.torrent_tabs = QTabWidget()
        self.torrent_tabs.setObjectName("torrent_tabs")
        self.torrent_table = self._build_torrent_table(
            [tr('Name'), tr('State'), tr('Progress'), tr('Down'), tr('Up'), tr('ETA'), tr('Seeds'), tr('Peers'), tr('Size'), tr('Health')])
        self.seeding_table = self._build_torrent_table(
            [tr('Name'), tr('State'), tr('Up'), tr('Seeds'), tr('Peers'), tr('Size'), tr('Ratio'), tr('Uploaded'), tr('Seed Time')])
        # Name columns auto-fit so torrent names are always fully visible and
        # absorb leftover width; every column stays user-draggable.
        self._torrent_sizer = AutoColumnSizer(self.torrent_table, fill_column=0)
        self._seeding_sizer = AutoColumnSizer(self.seeding_table, fill_column=0)
        self.torrent_tabs.addTab(self.torrent_table, tr('Downloading'))
        self.torrent_tabs.addTab(self.seeding_table, tr('Seeding'))
        self.torrent_tabs.currentChanged.connect(self._on_torrent_subtab_changed)
        torrents_tab_layout.addWidget(self.torrent_tabs)
        # Per-tick bucket cache: _render_torrents splits the list every tick;
        # only the visible sub-tab's table is painted (the other one renders
        # when its tab is selected).
        self._pending_buckets: Dict[QTableWidget, List[Dict[str, Any]]] = {}

        # --- Downloads panel (bottom-right of the Agent tab) ---
        downloads_panel = QWidget()
        downloads_panel_layout = QVBoxLayout(downloads_panel)
        downloads_panel_layout.setContentsMargins(0, 0, 0, 0)
        downloads_panel_layout.setSpacing(2)
        downloads_label = QLabel(tr('◈ Downloads'))
        downloads_label.setObjectName("section_label")
        downloads_panel_layout.addWidget(downloads_label)
        self.downloads_tab = DownloadsTab(self._dl_engine, self.config, self)
        self.downloads_tab.set_play_callback(self.play_file_in_player)
        self.downloads_tab.set_torrent_callback(self._on_downloaded_torrent_file)
        self.downloads_tab.set_notify_callback(
            lambda job: self._notify("Download complete", job.filename, path=job.save_path))
        downloads_panel_layout.addWidget(self.downloads_tab)

        # Downloads page (v5.1): torrents ABOVE direct downloads — each list
        # gets the full window width (the old side-by-side split starved two
        # 10-column tables at half width each). View chips focus one pane.
        page = QWidget()
        page_layout = QVBoxLayout(page)
        page_layout.setContentsMargins(0, 0, 0, 0)
        page_layout.setSpacing(4)

        chips = QWidget()
        chips_row = QHBoxLayout(chips)
        chips_row.setContentsMargins(2, 0, 2, 0)
        from PySide6.QtWidgets import QButtonGroup
        self._dl_view_group = QButtonGroup(self)
        self._dl_view_group.setExclusive(True)
        self._dl_panes = {"torrents": torrents_tab, "downloads": downloads_panel}
        for mode, label, tip in (
            ("both", tr("Both"), tr("Torrents and direct downloads, stacked")),
            ("torrents", tr("Torrents"), tr("Focus the torrent list (full height)")),
            ("downloads", tr("Downloads"),
             tr("Focus the direct-download queue (full height)")),
        ):
            chip = QPushButton(label)
            chip.setObjectName("status_chip")
            chip.setCheckable(True)
            chip.setToolTip(tip)
            chip.clicked.connect(lambda _c=False, m=mode: self._set_dl_view(m))
            self._dl_view_group.addButton(chip)
            chips_row.addWidget(chip)
            if mode == "both":
                chip.setChecked(True)
        chips_row.addStretch(1)
        page_layout.addWidget(chips)

        self.agent_splitter = QSplitter(Qt.Vertical)
        self.agent_splitter.addWidget(torrents_tab)
        self.agent_splitter.addWidget(downloads_panel)
        self.agent_splitter.setStretchFactor(0, 1)
        self.agent_splitter.setStretchFactor(1, 1)
        self.agent_splitter.setChildrenCollapsible(True)
        page_layout.addWidget(self.agent_splitter)
        # setSizes() before the window is shown gets overridden by widget size
        # hints; enforce the 50/50 split once the real height is known.
        self._agent_ratio_applied = False
        self.main_tabs.addTab(page, tr("Download"))
        self._stage("downloads", 50.0)
        # Drag & drop and other flows surface this tab to show the torrent list.
        self._torrents_tab = page
        # Enforce 50/50 when the Download tab becomes visible (it's not the
        # default tab, so the splitter has no width at startup).
        self.main_tabs.currentChanged.connect(self._on_main_tab_changed)

        # --- Browser panel (the whole Browser tab) ---
        browser_tab = QWidget()
        browser_tab_layout = QVBoxLayout(browser_tab)
        browser_tab_layout.setContentsMargins(0, 0, 0, 0)
        browser_tab_layout.setSpacing(2)

        # Shared profile for all browser tabs — named + on-disk so cookies,
        # logins, and cache survive app restarts (a default-constructed
        # profile is off-the-record and forgets everything).
        browser_storage = str(Path.home() / ".deeptorrent" / "browser")
        os.makedirs(browser_storage, exist_ok=True)
        self._browser_history = BrowserHistory(
            os.path.join(browser_storage, "history.sqlite"),
            self.config.browser.history_retention_days,
        )
        self.browser_profile = QWebEngineProfile("deeptorrent", self)
        self.browser_profile.setPersistentStoragePath(browser_storage)
        self.browser_profile.setCachePath(os.path.join(browser_storage, "cache"))
        # --- Engine-level profile tuning (standards-aligned defaults) -----
        # UA: strip the "QtWebEngine/x.y" token so sites don't fingerprint us
        # as an embedded browser and serve degraded content. The Chrome
        # version token stays accurate (matches the bundled Chromium).
        _ua = self.browser_profile.httpUserAgent()
        _ua = re.sub(r"\s*QtWebEngine/[\d.]+", "", _ua)
        self.browser_profile.setHttpUserAgent(_ua)
        # Accept-Language: derive from the system locale, fall back to the
        # universal en-US,en so sites don't detect a bot / serve wrong lang.
        # QtWebEngine sends NO Accept-Language by default, and the value
        # must be a real BCP 47 tag — QLocale.name() ("en_MO"), never
        # locale.getlocale() ("English_Macao SAR"): the latter produced
        # "English-MacaoSAR,..." and Google answered every search from the
        # embedded browser with its "unusual traffic" captcha.
        _lang_header = accept_language_header(QLocale.system().name())
        self.browser_profile.setHttpAcceptLanguage(_lang_header)
        # Persistent cookies (default is already AllowPersistentCookies when
        # a storage path is set, but make it explicit).
        from PySide6.QtWebEngineCore import QWebEngineProfile as _Prof
        self.browser_profile.setPersistentCookiesPolicy(
            _Prof.PersistentCookiesPolicy.AllowPersistentCookies)
        # HTTP cache: 100 MB on disk — the default is small enough that
        # heavy browsing re-downloads assets; 100MB is the Chrome default.
        self.browser_profile.setHttpCacheMaximumSize(100 * 1024 * 1024)
        self.browser_profile.setHttpCacheType(_Prof.HttpCacheType.DiskHttpCache)
        # Spell check on, using the system language (best-effort; Qt ships
        # a handful of dictionaries).
        self.browser_profile.setSpellCheckEnabled(True)
        self.browser_profile.setSpellCheckLanguages([_lang_header.split(",")[0]])
        # --- Page-level settings applied to every page in the profile -----
        _ps = self.browser_profile.settings()
        # Disable speculative cross-origin DNS lookups for browser privacy.
        _ps.setAttribute(QWebEngineSettings.DnsPrefetchEnabled, False)
        # Smooth scrolling like modern browsers.
        _ps.setAttribute(QWebEngineSettings.ScrollAnimatorEnabled, True)
        # Back-forward cache: keep pages alive for instant back/forward
        # instead of reloading (Qt 6.7+).
        _ps.setAttribute(QWebEngineSettings.BackForwardCacheEnabled, True)
        # Local files must not become a bridge from disk content to remote origins.
        _ps.setAttribute(QWebEngineSettings.LocalContentCanAccessRemoteUrls, False)
        # Icons: load favicons for the tab strip / bookmarks.
        _ps.setAttribute(QWebEngineSettings.AutoLoadIconsForPage, True)
        _ps.setAttribute(QWebEngineSettings.TouchIconsEnabled, True)
        # PDF: use Chromium's built-in viewer instead of downloading.
        _ps.setAttribute(QWebEngineSettings.PdfViewerEnabled, True)
        # WebGL + accelerated 2D canvas (default on, but be explicit).
        _ps.setAttribute(QWebEngineSettings.WebGLEnabled, True)
        _ps.setAttribute(QWebEngineSettings.Accelerated2dCanvasEnabled, True)
        # Hyperlink auditing (ping=) — off for privacy, matches most
        # privacy-conscious browsers.
        _ps.setAttribute(QWebEngineSettings.HyperlinkAuditingEnabled, False)
        # Custom deepflux:// scheme handler — serves internal pages (start
        # page) without the about:blank / data: URL hacks. The scheme was
        # registered with Chromium in run_gui() before this profile was
        # created.
        self._deepflux_handler = _DeepFluxSchemeHandler(self)
        self.browser_profile.installUrlSchemeHandler(
            QByteArray(_DEEPFLUX_SCHEME.encode()), self._deepflux_handler)
        from dlmgr.browser_extension import inject_into_profile
        # Video grabber extension — inject only if enabled in config.
        # The script is stored so it can be removed/re-inserted at runtime
        # via the toolbar toggle button.
        self._extension_script = inject_into_profile(
            self.browser_profile, self._dl_api.port, self._dl_api.api_token)
        if not self.config.browser.extension_enabled:
            self.browser_profile.scripts().remove(self._extension_script)
        from dlmgr.adblock import AdBlockInterceptor
        self.adblock_interceptor = AdBlockInterceptor()
        self.adblock_interceptor.set_enabled(self.config.browser.adblock_enabled)
        self.adblock_interceptor.set_allowed_sites(set(self.config.browser.adblock_disabled_sites))
        self._adblock_blocked_count = 0
        self.adblock_interceptor.blockedRequest.connect(self._on_adblock_blocked)
        self.browser_profile.setUrlRequestInterceptor(self.adblock_interceptor)
        # QWebChannel: direct JS ↔ Python bridge (window.deepflux). The
        # existing browser extension keeps using the control-API XHR path;
        # this channel is the idiomatic Qt way for new page-side code to
        # call the app without HTTP loopback.
        self._web_channel, self._channel_bridge = create_channel(self)
        # Inject the qwebchannel.js + bootstrap before the extension so
        # window.deepflux is ready by the time the extension's IIFE runs.
        from PySide6.QtWebEngineCore import QWebEngineScript
        _ch_script = QWebEngineScript()
        _ch_script.setName("deepflux_webchannel")
        _ch_script.setSourceCode(channel_injection_script())
        _ch_script.setInjectionPoint(QWebEngineScript.DocumentCreation)
        _ch_script.setWorldId(QWebEngineScript.ApplicationWorld)
        _ch_script.setRunsOnSubFrames(False)
        self.browser_profile.scripts().insert(_ch_script)
        # Keep a live cache of the browser session's cookies so file
        # downloads handed to the internal download manager carry the same
        # login session the browser has (private sites gate files on it).
        self._browser_cookies: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
        self.browser_profile.cookieStore().cookieAdded.connect(self._on_browser_cookie_added)
        self.browser_profile.cookieStore().cookieRemoved.connect(self._on_browser_cookie_removed)
        self.browser_profile.cookieStore().loadAllCookies()
        # Handle file downloads triggered inside the browser: .torrent files
        # are added to the torrent engine automatically; everything else is
        # routed to the internal segmented download manager (Downloads panel).
        self.browser_profile.downloadRequested.connect(self._on_browser_download_requested)

        # Navigation bar
        nav_layout = QHBoxLayout()
        self.browser_back_btn = QPushButton()
        self.browser_back_btn.setObjectName("btn_secondary")
        self.browser_back_btn.setFixedWidth(34)
        self.browser_back_btn.setIcon(self._load_browser_icon("back"))
        self.browser_back_btn.setToolTip(tr('Back'))
        self.browser_back_btn.clicked.connect(lambda: self._current_browser_view().back())
        nav_layout.addWidget(self.browser_back_btn)

        self.browser_fwd_btn = QPushButton()
        self.browser_fwd_btn.setObjectName("btn_secondary")
        self.browser_fwd_btn.setFixedWidth(34)
        self.browser_fwd_btn.setIcon(self._load_browser_icon("forward"))
        self.browser_fwd_btn.setToolTip(tr('Forward'))
        self.browser_fwd_btn.clicked.connect(lambda: self._current_browser_view().forward())
        nav_layout.addWidget(self.browser_fwd_btn)

        self.browser_reload_btn = QPushButton()
        self.browser_reload_btn.setObjectName("btn_secondary")
        self.browser_reload_btn.setFixedWidth(34)
        self.browser_reload_btn.setIcon(self._load_browser_icon("reload"))
        self.browser_reload_btn.setToolTip(tr('Reload'))
        self.browser_reload_btn.clicked.connect(lambda: self._current_browser_view().reload())
        nav_layout.addWidget(self.browser_reload_btn)

        self.browser_home_btn = QPushButton()
        self.browser_home_btn.setObjectName("btn_secondary")
        self.browser_home_btn.setFixedWidth(34)
        self.browser_home_btn.setIcon(self._load_browser_icon("home"))
        self.browser_home_btn.setToolTip(tr('Home'))
        self.browser_home_btn.clicked.connect(self._browser_go_home)
        nav_layout.addWidget(self.browser_home_btn)

        # New tab button
        self.browser_new_tab_btn = QPushButton()
        self.browser_new_tab_btn.setObjectName("btn_secondary")
        self.browser_new_tab_btn.setFixedWidth(34)
        self.browser_new_tab_btn.setIcon(self._load_browser_icon("newtab"))
        self.browser_new_tab_btn.setToolTip(tr('New Tab'))
        self.browser_new_tab_btn.clicked.connect(lambda: self._browser_new_tab())
        nav_layout.addWidget(self.browser_new_tab_btn)

        # Bookmarks button — pops the bookmark folder tree (the same menu
        # that lives under File → Bookmarks).
        self.browser_bookmarks_btn = QPushButton(tr('Bookmarks'))
        self.browser_bookmarks_btn.setObjectName("btn_secondary")
        self.browser_bookmarks_btn.setToolTip(tr('Open your bookmarks'))
        self.browser_bookmarks_btn.clicked.connect(self._browser_show_bookmarks)
        nav_layout.addWidget(self.browser_bookmarks_btn)

        self.browser_private_btn = QPushButton(tr('Private'))
        self.browser_private_btn.setObjectName("btn_secondary")
        self.browser_private_btn.setToolTip(tr('Open an off-the-record tab'))
        self.browser_private_btn.clicked.connect(lambda: self._browser_new_tab(private=True))
        nav_layout.addWidget(self.browser_private_btn)

        self.browser_devtools_btn = QPushButton(tr('DevTools'))
        self.browser_devtools_btn.setObjectName("btn_secondary")
        self.browser_devtools_btn.setToolTip(tr('Open Chromium developer tools for the current tab (F12)'))
        self.browser_devtools_btn.clicked.connect(self._browser_open_devtools)
        nav_layout.addWidget(self.browser_devtools_btn)
        self._browser_devtools_windows: List[QWebEngineView] = []

        self.browser_url_bar = QLineEdit()
        self.browser_url_bar.setObjectName("browser_url_bar")
        self.browser_url_bar.setPlaceholderText(tr('Enter URL or search...'))
        self.browser_url_bar.returnPressed.connect(self._browser_navigate)
        self._browser_history_model = QStringListModel(self)
        self._browser_history_completer = QCompleter(self._browser_history_model, self)
        self._browser_history_completer.setCaseSensitivity(Qt.CaseInsensitive)
        self._browser_history_completer.setFilterMode(Qt.MatchContains)
        self.browser_url_bar.setCompleter(self._browser_history_completer)
        self.browser_url_bar.textEdited.connect(self._browser_update_history_suggestions)
        # Arrowing through suggestions sets the text programmatically, which
        # clears QLineEdit's modified flag — keep it "being edited" so a page
        # URL change can't clobber the highlighted suggestion (_url_bar_editing).
        self._browser_history_completer.highlighted[str].connect(
            lambda _text: self.browser_url_bar.setModified(True))
        # NOT added to nav_layout: the address bar lives in the menu-bar row
        # right of Help (owner change 2026-11-04) — the menubar section below
        # hosts it in a corner-widget container that fills the leftover
        # width, visible only while the Browse tab is active. The nav buttons
        # and the tab strip keep the hover-reveal chrome below.

        self.browser_go_btn = QPushButton(tr('Go'))
        self.browser_go_btn.setObjectName("btn_accent")
        self.browser_go_btn.setToolTip(tr('Open the address or run the search (Enter)'))
        self.browser_go_btn.clicked.connect(self._browser_navigate)
        nav_layout.addWidget(self.browser_go_btn)

        self.browser_zoom_label = QLabel(tr('100%'))
        self.browser_zoom_label.setMinimumWidth(42)
        self.browser_zoom_label.setAlignment(Qt.AlignCenter)
        # The percentage badge is a control, not just a readout — the cursor
        # + tooltip make that discoverable, click opens the zoom menu.
        self.browser_zoom_label.setCursor(Qt.PointingHandCursor)
        self.browser_zoom_label.setToolTip(
            tr('Page zoom — click for controls (Ctrl+scroll wheel, Ctrl+= / Ctrl+-, Ctrl+0 reset)'))
        self.browser_zoom_label.mousePressEvent = lambda _e: self._browser_zoom_menu()
        nav_layout.addWidget(self.browser_zoom_label)

        self.browser_bookmark_btn = QPushButton()
        self.browser_bookmark_btn.setObjectName("btn_secondary")
        self.browser_bookmark_btn.setFixedWidth(34)
        self.browser_bookmark_btn.setIcon(self._load_browser_icon("bookmark"))
        self.browser_bookmark_btn.setToolTip(tr('Bookmark this page'))
        self.browser_bookmark_btn.clicked.connect(self._browser_add_bookmark)
        nav_layout.addWidget(self.browser_bookmark_btn)

        # Ad-block toggle button
        self.browser_adblock_btn = QPushButton()
        self.browser_adblock_btn.setObjectName("btn_secondary")
        self.browser_adblock_btn.setCheckable(True)
        self.browser_adblock_btn.setChecked(self.config.browser.adblock_enabled)
        self.browser_adblock_btn.setIcon(self._load_browser_icon("adblock"))
        self.browser_adblock_btn.setToolTip(tr('Toggle ad blocking; right-click for site exceptions'))
        self.browser_adblock_btn.setFixedWidth(34)
        self._update_adblock_button_style()
        self.browser_adblock_btn.clicked.connect(self._toggle_adblock)
        self.browser_adblock_btn.setContextMenuPolicy(Qt.CustomContextMenu)
        self.browser_adblock_btn.customContextMenuRequested.connect(self._browser_adblock_menu)
        nav_layout.addWidget(self.browser_adblock_btn)

        # Video grabber toggle button — the injected extension monitors for
        # downloadable videos on every page. It once caused continuous
        # repaints (flashing during video playback) via a CSS pulse
        # animation + unconditional 5s DOM rescans; both are gone now, the
        # button remains as a plain on/off for video detection.
        self.browser_extension_btn = QPushButton()
        self.browser_extension_btn.setObjectName("btn_secondary")
        self.browser_extension_btn.setCheckable(True)
        self.browser_extension_btn.setChecked(self.config.browser.extension_enabled)
        # Own "video" icon — it used to reuse the adblock shield, putting two
        # identical adjacent icons on the bar with different meanings.
        self.browser_extension_btn.setIcon(self._load_browser_icon("video"))
        self.browser_extension_btn.setToolTip(
            "Toggle video detection (off by default — turn on to offer "
            "downloading videos found on the current page)")
        self.browser_extension_btn.setFixedWidth(34)
        self._update_extension_button_style()
        self.browser_extension_btn.clicked.connect(self._toggle_extension)
        nav_layout.addWidget(self.browser_extension_btn)

        # Site Grabber — keyword search on video sites (see the SiteGrabberDialog);
        # queues resolved streams in the download manager.
        self.browser_grabber_btn = QPushButton()
        self.browser_grabber_btn.setObjectName("btn_secondary")
        self.browser_grabber_btn.setIcon(self._load_browser_icon("grabber"))
        self.browser_grabber_btn.setToolTip(
            "Site Grabber — search a video site by keywords and queue the "
            "results as downloads")
        self.browser_grabber_btn.setFixedWidth(34)
        self.browser_grabber_btn.clicked.connect(self._open_site_grabber)
        nav_layout.addWidget(self.browser_grabber_btn)

        for widget, name in (
            (self.browser_back_btn, "Browser back"),
            (self.browser_fwd_btn, "Browser forward"),
            (self.browser_reload_btn, "Reload page"),
            (self.browser_home_btn, "Browser home"),
            (self.browser_new_tab_btn, "New browser tab"),
            (self.browser_bookmarks_btn, "Open bookmarks"),
            (self.browser_private_btn, "New private tab"),
            (self.browser_devtools_btn, "Open developer tools"),
            (self.browser_url_bar, "Browser address and search"),
            (self.browser_go_btn, "Go to address"),
            (self.browser_bookmark_btn, "Bookmark current page"),
            (self.browser_adblock_btn, "Toggle ad blocking"),
            (self.browser_extension_btn, "Toggle video detection"),
            (self.browser_grabber_btn, "Open site grabber"),
        ):
            widget.setAccessibleName(name)

        # Auto-hide chrome container: the nav buttons AND the tab strip form
        # ONE row block above the web view that reveals on hover at the top
        # edge and pushes the page down (owner change 2026-10-28, extending
        # the 6.5 tab-strip logic to the whole top bar; the address bar moved
        # OUT into the menu-bar row on 2026-11-04). Opaque background —
        # a translucent widget would force per-frame alpha blending over
        # video playback (YouTube etc.). The load-progress bar and the find
        # bar stay OUTSIDE it so both remain usable while chrome is hidden.
        self._browser_chrome = QWidget()
        self._browser_chrome.setObjectName("browser_chrome")
        self._browser_chrome.setStyleSheet("background: #080b12;")
        _chrome_layout = QVBoxLayout(self._browser_chrome)
        _chrome_layout.setContentsMargins(0, 0, 0, 0)
        _chrome_layout.setSpacing(0)
        _chrome_layout.addLayout(nav_layout)

        self.browser_progress = QProgressBar()
        self.browser_progress.setRange(0, 100)
        self.browser_progress.setTextVisible(False)
        self.browser_progress.setFixedHeight(3)
        self.browser_progress.hide()
        browser_tab_layout.addWidget(self.browser_progress)

        self.browser_find_bar = QWidget()
        find_layout = QHBoxLayout(self.browser_find_bar)
        find_layout.setContentsMargins(4, 0, 4, 0)
        self.browser_find_input = QLineEdit()
        self.browser_find_input.setPlaceholderText(tr('Find in page'))
        self.browser_find_input.setAccessibleName("Find text in current page")
        self.browser_find_input.textChanged.connect(lambda: self._browser_find(False))
        find_layout.addWidget(self.browser_find_input)
        self.browser_find_result = QLabel("")
        find_layout.addWidget(self.browser_find_result)
        find_prev = QPushButton(tr('Previous'))
        find_prev.clicked.connect(lambda: self._browser_find(True))
        find_layout.addWidget(find_prev)
        find_next = QPushButton(tr('Next'))
        find_next.clicked.connect(lambda: self._browser_find(False))
        find_layout.addWidget(find_next)
        find_close = QPushButton(tr('Close'))
        find_close.clicked.connect(self._browser_hide_find)
        find_layout.addWidget(find_close)
        self.browser_find_bar.hide()
        browser_tab_layout.addWidget(self.browser_find_bar)

        self._browser_session_timer = QTimer(self)
        self._browser_session_timer.setSingleShot(True)
        self._browser_session_timer.setInterval(1500)
        self._browser_session_timer.timeout.connect(self._persist_browser_session)

        # Tabbed browser — each tab holds a QWebEngineView sharing the profile.
        self.browser_tabs = QTabWidget()
        self.browser_tabs.setObjectName("browser_tabs")
        self.browser_tabs.setTabsClosable(True)
        self.browser_tabs.tabCloseRequested.connect(self._browser_close_tab)
        self.browser_tabs.currentChanged.connect(self._browser_tab_changed)
        # Hide the built-in tab bar — the hover chrome's strip replaces it.
        self.browser_tabs.tabBar().hide()
        # DOM fullscreen state: (view, tab index, title, tooltip) while a web
        # view owns the screen, plus its ESC shortcut.
        self._browser_fs_state = None
        self._browser_fs_esc = None

        # Tab strip: one chip per open tab, row directly under the address
        # bar inside the chrome container (they reveal together).
        self._browser_strip = QWidget()
        self._browser_strip.setObjectName("browser_strip")
        self._browser_strip.setStyleSheet("background: #080b12;")
        _ov = QVBoxLayout(self._browser_strip)
        _ov.setContentsMargins(0, 0, 0, 0)
        _ov.setSpacing(0)

        # Tab strip content: one chip per open tab. ResponsiveRow: the row's
        # reported minimum is CAPPED (240px floor) so no number of tabs can
        # ever grow the window's minimum again — chips shrink and elide to
        # fit whatever width the strip actually has (owner report
        # 2026-11-07: many tabs ballooned the window to a huge size).
        self._tab_strip_container = ResponsiveRow(min_width=240)
        self._tab_strip_container.setStyleSheet("background: transparent;")
        self._tab_strip_layout = QHBoxLayout(self._tab_strip_container)
        self._tab_strip_layout.setContentsMargins(4, 0, 0, 2)
        self._tab_strip_layout.setSpacing(2)
        self._tab_strip_layout.addStretch()
        _ov.addWidget(self._tab_strip_container)

        _chrome_layout.addWidget(self._browser_strip)
        # insertWidget(0): the chrome must be the FIRST row (above the
        # progress/find bars) — the nav layout moved into the chrome at the
        # top of this method, but addWidget would append after them.
        browser_tab_layout.insertWidget(0, self._browser_chrome, 0)
        browser_tab_layout.addWidget(self.browser_tabs, 1)
        # Ctrl+scroll zoom needs an APP-level filter: QWebEngineView wheel
        # events target its internal render widget, so filters installed on
        # the view or its ancestors never see them (same reason the chrome
        # hover tracking uses a poll timer instead of mouse events).
        QApplication.instance().installEventFilter(self)

        # Auto-hide: the chrome (address bar + tab strip) shows when the
        # cursor enters the top edge zone and hides (after a short delay)
        # when it leaves; the activity rail gets the same treatment on the
        # LEFT edge while the Browse tab is active. Hover detection is a
        # 120ms cursor poll — QWebEngineView consumes mouse events
        # (separate Chromium compositor), so event-filter tracking doesn't
        # work; the poll is the only reliable way. Visibility is tracked in
        # the _chrome_hidden flag so the logic works even while the tab
        # page itself is hidden. The chrome SLIDES over
        # _EdgeSlide.DURATION_MS (owner request 2026-11-07 — it used to pop
        # in/out instantly); the flag flips when the slide completes, so
        # the reveal zone keeps tracking the shrinking banner and
        # re-hovering it reverses the slide.
        self._chrome_hidden = True
        self._chrome_hide_timer = QTimer(self)
        self._chrome_hide_timer.setSingleShot(True)
        self._chrome_hide_timer.timeout.connect(self._hide_browser_chrome)
        self._chrome_slide = _EdgeSlide(
            self._browser_chrome,
            lambda: self._browser_chrome.sizeHint().height(),
            self._on_chrome_slide_hidden,
            vertical=True,
            parent=self,
        )
        self._strip_poll = QTimer(self)
        self._strip_poll.timeout.connect(self._poll_browser_hover)
        self._strip_poll.start(120)
        # Start with the chrome hidden — it only appears on mouse hover, and
        # showing it pushes the page down (never covers content).
        self._browser_chrome.hide()

        # Restore persistent tabs after the chrome exists; private tabs never persist.
        restore_urls = self.config.browser.open_tabs if self.config.browser.restore_tabs else []
        restore_urls = [
            url for url in restore_urls[:20]
            if QUrl(url).scheme().lower() in ("http", "https")
        ]
        if restore_urls:
            for saved_url in restore_urls:
                self._browser_new_tab(url=QUrl(saved_url))
            self.browser_tabs.setCurrentIndex(
                min(self.config.browser.active_tab, self.browser_tabs.count() - 1))
        else:
            self._browser_new_tab(url=QUrl(self.config.browser.homepage))

        # Keep a reference to the first view for backward compatibility.
        self.browser_view = self._current_browser_view()

        # Let the agent's browser_* tools drive the browser (every action is
        # queued onto the GUI thread; the calling worker waits for the result).
        self._browser_bridge = BrowserBridge(self)
        self.tools.set_browser_bridge(self._browser_bridge)

        # Agents tab (leftmost): the merged deep-search window.
        # v5: Agent is the landing page, so Browse inserts first and Agent
        # lands at index 0 — Ctrl+1 finally matches the page the app opens on.
        self.main_tabs.insertTab(0, browser_tab, tr("Browse"))
        self.main_tabs.insertTab(0, agents_tab, tr("Agent"))
        self._browser_tab = browser_tab
        self._agents_tab = agents_tab
        self._stage("browser", 82.0)

        # --- IPTV tab (M3U/Xtream player + metadata) ---
        if _PLAY_TAB_SUPPORTED:
            self.iptv_tab = IPTVTab(self.config, self)
            self.iptv_tab.set_settings_callback(self._open_iptv_settings)
            self.iptv_tab.set_engine(self.engine)
            # VOD downloads (movies/series from the Play tab) queue into dlmgr.
            self.iptv_tab.set_download_engine(self._dl_engine)
            self.main_tabs.addTab(self.iptv_tab, tr("Play"))
            # Let the agent's iptv_* tools drive playback (queued onto the GUI
            # thread) and read the playlist/player state.
            self._iptv_bridge = AgentIPTVBridge(self.iptv_tab)
            self.tools.set_iptv_bridge(self._iptv_bridge)
            # Player position feeds the torrent-stream frontier cap.
            self.iptv_tab._player.sig_position.connect(self._on_player_position)
            # 7.8: the ◱ Mini button hands the visible surface to the mini
            # player (stop playback → hide full app → show mini window).
            self.iptv_tab.set_mini_callback(self.morph_to_mini)
        self._stage("play", 90.0)

        # --- Commander tab (dual-pane file manager) ---
        self.commander_tab = CommanderTab(self.config, self)
        self.main_tabs.addTab(self.commander_tab, tr("Command"))
        # Agent bridge: the commander_* tools drive these panes (thread-safe).
        self._commander_bridge = CommanderBridge(self.commander_tab, self)
        self.tools.set_commander_bridge(self._commander_bridge)

        # --- Room tab (DeepFlux Room — the embedded OnlyHumans portal) ---
        self.room_tab = RoomTab(self.config, self)
        # Portal file chips download through blob URLs — route them into
        # the browser save flow (without a downloadRequested consumer,
        # QtWebEngine silently drops the download).
        self.room_tab.attach_download_handler(self._on_browser_download_requested)
        self.main_tabs.addTab(self.room_tab, tr("Room"))

        # --- System Health tab (hardware readout + inventory) ---
        # LAST tab on purpose (owner 2026-11-18): its icon chip is the far
        # right one in the menu bar's tab-icon row. Construction is pure
        # widget building — sampling starts ONLY when the tab becomes
        # current (see _on_main_tab_changed → set_active); nothing here
        # samples at boot (the removed 7.6 HUD's contract).
        self.system_health_tab = SystemHealthTab(self.config, self)
        self.main_tabs.addTab(self.system_health_tab, tr("System Health"))

        # Restore saved splitter positions (user-adjusted sizes persist).
        self._restore_splitters()

        # Menu bar — v5: plain menus only. Page navigation moved to the left
        # activity rail (the 3.5-era menu-bar page-buttons violated the
        # platform contract: menu items that were really tab switches). File
        # holds actions on content + session; Settings gathers every settings
        # surface in labeled zones; Help is unchanged.
        menubar = QMenuBar(self)
        self._menubar = menubar
        if sys.platform == "darwin":
            # The native macOS menu bar lives at the top of the screen — keep
            # the in-window bar so the layout stays intact there too.
            menubar.setNativeMenuBar(False)
        self.setMenuBar(menubar)
        # --- v7.6 tab icons (replaced the v5 left activity rail, owner
        # decision 2026-11-07): one small icon per tab in the menu bar's
        # TOP-LEFT CORNER widget (same mechanism as the Browse-tab URL bar
        # in the top-right — QWidgetAction-in-menubar rendered nothing on
        # this build), each on a PERMANENT rounded chip (owner follow-up:
        # "make them always look like hover"). Hover = solid accent fill;
        # the active tab keeps the chip + accent border; the Download icon
        # carries the active-transfer count (see _set_download_badge).
        self._tab_icon_actions: List[QToolButton] = []
        self._download_tab_action: Optional[QToolButton] = None
        # Keep the row referenced on self — a corner widget with no parent
        # and no Python ref gets garbage-collected (C++ deleted) right
        # after construction; same reason _menubar_url_host lives on self.
        _icons_row = self._tab_icons_row = QWidget()
        _icons_row.setAttribute(Qt.WA_StyledBackground, False)
        _icons_lay = QHBoxLayout(_icons_row)
        _icons_lay.setContentsMargins(6, 1, 0, 2)
        _icons_lay.setSpacing(4)
        _kinds_tr = {tr(k): v for k, v in _TAB_ICONS.items()}
        for _i in range(self.main_tabs.count()):
            _title = self.main_tabs.tabText(_i)
            _kind = _kinds_tr.get(_title, "generic")
            _btn = QToolButton(_icons_row)
            _btn.setIcon(QIcon(_tab_icon_pixmap(_kind)))
            _btn.setIconSize(QSize(16, 16))
            _btn.setToolButtonStyle(Qt.ToolButtonIconOnly)
            _btn.setCheckable(True)
            _btn.setCursor(Qt.PointingHandCursor)
            _btn.setToolTip(f"{_title}  (Ctrl+{_i + 1})")
            _btn.setStyleSheet(
                "QToolButton { background-color: #14203a;"
                " border: 6px solid #080b12; border-radius: 9px;"
                " padding: 2px; }"
                "QToolButton:hover { background-color: #2a7abf; }"
                "QToolButton:checked { border: 6px solid #a8edff; }")
            _btn.clicked.connect(
                lambda _c=False, idx=_i: self.main_tabs.setCurrentIndex(idx))
            _icons_lay.addWidget(_btn)
            self._tab_icon_actions.append(_btn)
            if _title == tr("Download"):
                self._download_tab_action = _btn
        menubar.setCornerWidget(_icons_row, Qt.TopLeftCorner)
        # NB: menu-item separation is done VISUALLY (bar-colored border
        # moat in the QSS above) — menubar.layout() is None on this build
        # and QSS margin is ignored, so the 7px style gap is unmovable.
        self._sync_tab_icon_actions()
        file_menu = menubar.addMenu(tr("File"))

        add_magnet_action = _file_item(file_menu, tr("Add Magnet Link..."), indent=False)
        add_magnet_action.triggered.connect(self._add_magnet_dialog)

        add_torrent_action = _file_item(file_menu, tr("Add .torrent File..."))
        add_torrent_action.triggered.connect(self._add_torrent_file_dialog)

        save_pdf_action = _file_item(file_menu, tr("Save Page as PDF..."))
        save_pdf_action.triggered.connect(self._browser_save_pdf)

        file_menu.addSeparator()
        export_action = _file_item(file_menu, tr("Back Up All Settings..."))
        export_action.triggered.connect(self._export_settings)

        import_action = _file_item(file_menu, tr("Restore Settings from Backup..."))
        import_action.triggered.connect(self._import_settings)

        assoc_action = _file_item(file_menu, tr("Set as Default App for Magnets && Media..."))
        assoc_action.triggered.connect(self._register_file_associations)

        file_menu.addSeparator()
        exit_action = _file_item(file_menu, tr("Exit"), indent=False)
        exit_action.triggered.connect(self._tray_quit)

        # --- Settings menu: every settings surface, one entry point (v5) ---
        # Same labeled-zone pattern the File menu used since 3.5.6 (zones are
        # separator + bold disabled header — QMenu.addSection() text does not
        # render under the app stylesheet). Ctrl+, opens this menu anywhere.
        settings_menu = menubar.addMenu(tr("Settings"))
        self._settings_menu = settings_menu

        hub_action = _file_item(settings_menu, tr("Settings Hub… (search)"), indent=False)
        hub_action.triggered.connect(self._open_settings_hub)
        settings_menu.addSeparator()

        # Language: restart-to-apply (gui/i18n), one click either way. The
        # native names stay untranslated in both languages by convention.
        _file_zone(settings_menu, tr("Language"), first=True)
        lang_group = QActionGroup(settings_menu)
        for _code, _native in (("en", "English"), ("zh", "简体中文")):
            _lang_act = settings_menu.addAction(_native)
            _lang_act.setCheckable(True)
            _lang_act.setChecked(getattr(self.config, "ui_language", "en") == _code)
            lang_group.addAction(_lang_act)
            _lang_act.triggered.connect(
                lambda _checked=False, code=_code: self._set_ui_language(code))
        settings_menu.addSeparator()

        # Font size: same restart-to-apply convention as Language. Display
        # scaling differs per machine — micro..large covers the "font too
        # big here / too small there" reports. Default small since
        # 2026-11-23, owner (from_file migrates old saved defaults once).
        _file_zone(settings_menu, tr("Font Size"))
        size_group = QActionGroup(settings_menu)
        for _size, _size_label in (("micro", tr("Micro")),
                                   ("small", tr("Small")),
                                   ("medium", tr("Medium")),
                                   ("large", tr("Large"))):
            _size_act = settings_menu.addAction(_size_label)
            _size_act.setCheckable(True)
            _size_act.setChecked(getattr(self.config, "ui_font_size", "small") == _size)
            size_group.addAction(_size_act)
            _size_act.triggered.connect(
                lambda _checked=False, size=_size: self._set_ui_font_size(size))
        settings_menu.addSeparator()

        # Text color: same restart-to-apply convention as Font Size. Body
        # text ships pure white; the tiers recolor every stylesheet text
        # via gui/fonts.scale_qss on the next launch (the background ladder
        # was darkened 2026-11-03 so dark blue stays readable). Default
        # blue since 2026-11-23, owner (from_file migrates old saved
        # defaults once).
        _file_zone(settings_menu, tr("Text Color"))
        theme_group = QActionGroup(settings_menu)
        for _theme, _theme_label in (("white", tr("White")),
                                     ("light_blue", tr("Light Blue")),
                                     ("blue", tr("Blue")),
                                     ("dark_blue", tr("Dark Blue"))):
            _theme_act = settings_menu.addAction(_theme_label)
            _theme_act.setCheckable(True)
            _theme_act.setChecked(
                getattr(self.config, "ui_text_theme", "light_blue") == _theme)
            theme_group.addAction(_theme_act)
            _theme_act.triggered.connect(
                lambda _checked=False, theme=_theme: self._set_ui_text_theme(theme))

        # v7.6 (owner decision 2026-11-07): the Settings menu's feature
        # zones became TOP-LEVEL menus placed right of Settings — API,
        # Downloads, Browser, Play. Settings keeps the app-level items
        # only (Hub, Language, Font Size, Text Color).

        api_menu = menubar.addMenu(tr("API"))
        for label, page in API_KEY_PAGES:
            action = _file_item(api_menu, tr(label))
            action.triggered.connect(
                lambda _checked=False, selected=page: self._open_api_keys(selected))

        downloads_menu = menubar.addMenu(tr("Downloads"))
        indexer_settings_action = _file_item(downloads_menu, tr("Jackett Indexer Settings..."))
        indexer_settings_action.triggered.connect(self._open_indexer_settings)

        for label, page in DOWNLOAD_SETTINGS_PAGES:
            action = _file_item(downloads_menu, tr(label))
            action.triggered.connect(
                lambda _checked=False, selected=page: self._open_downloads_settings(selected))

        sources_action = _file_item(downloads_menu, tr("Torrent Search Sources..."))
        sources_action.triggered.connect(self._open_sources)

        rss_action2 = _file_item(downloads_menu, tr("RSS Feed Subscriptions..."))
        rss_action2.triggered.connect(self._open_rss_dialog)

        browser_menu = menubar.addMenu(tr("Browser"))
        for label, page in BROWSER_SETTINGS_PAGES:
            action = _file_item(browser_menu, tr(label))
            action.triggered.connect(
                lambda _checked=False, selected=page: self._open_browser_settings(selected))

        history_action = _file_item(browser_menu, tr("Browser History..."))
        history_action.triggered.connect(self._show_browser_history)

        devtools_action = _file_item(browser_menu, tr("Browser Developer Tools"))
        devtools_action.triggered.connect(self._browser_open_devtools)

        if _PLAY_TAB_SUPPORTED:
            play_menu = menubar.addMenu(tr("Play"))
            for label, _cls in IPTV_SETTINGS_PAGES:
                action = _file_item(play_menu, tr(label))
                action.triggered.connect(lambda _c=False, page_cls=_cls: self._open_iptv_page(page_cls))
            play_menu.addSeparator()
            lineup_action = _file_item(play_menu, tr("Export Lineup (M3U)..."))
            lineup_action.triggered.connect(self._export_iptv_lineup)
            strm_action = _file_item(play_menu, tr("Export Favorites (.strm)..."))
            strm_action.triggered.connect(self._export_iptv_favorites)

        # Bookmarks live ONLY under the browser toolbar's Bookmarks button
        # (import/export + the folder tree) — nothing bookmark-related in the
        # menus (user request 3.5.6).
        self._bookmarks_menu = _BookmarksPopup(tr("Bookmarks"), self)
        self._rebuild_bookmarks_bar()

        # --- Agent side panel -------------------------------------------------
        # (v7.6: the v5 left activity rail is REMOVED, owner decision
        # 2026-11-07 — its tab icons live in the menu bar left of File and
        # its feature menus moved out of Settings; see _setup_menus.)
        self.agent_panel = AgentPanel(self)
        self.agent_panel.setVisible(False)
        self.agent_panel.submit_requested.connect(self._on_agent_panel_submit)
        self.agent_panel.open_chat_requested.connect(
            lambda: self.main_tabs.setCurrentWidget(self._agents_tab))
        self.agent_panel.close_requested.connect(lambda: self._toggle_agent_panel(False))
        layout.addWidget(self.agent_panel, 0)
        # v5 quick-ask panel restores with the window (session preference).
        if getattr(self.config, "ui_agent_panel", False):
            self.agent_panel.setVisible(True)

        # Help dropdown menu
        help_menu = menubar.addMenu(tr("Help"))

        guide_action = QAction(tr("User Guide"), self)
        guide_action.triggered.connect(self._open_help)
        help_menu.addAction(guide_action)

        check_update_action = QAction(tr("Check for Updates…"), self)
        check_update_action.triggered.connect(self._check_for_updates_manually)
        help_menu.addAction(check_update_action)

        about_action = QAction(tr("About"), self)
        about_action.triggered.connect(self._open_about)
        help_menu.addAction(about_action)

        # Address bar in the menu-bar row (owner change 2026-11-04): the
        # browser URL bar sits right of Help, filling the remaining width —
        # always reachable without the hover reveal, which the nav buttons
        # and tab strip below still need. QMenuBar corner widgets only ever
        # get their sizeHint (never the leftover space), so
        # _fit_menubar_url_host sets the container's fixed width on every
        # menubar resize; per-tab visibility swaps the corner widget in/out
        # (hiding alone does NOT shrink the bar — verified) so every other
        # tab keeps the slim menu row.
        self._menubar_url_host = _MenuUrlHost()
        _url_host_layout = QHBoxLayout(self._menubar_url_host)
        _url_host_layout.setContentsMargins(10, 2, 10, 2)
        _url_host_layout.addWidget(self.browser_url_bar)
        menubar.setCornerWidget(self._menubar_url_host, Qt.TopRightCorner)
        menubar.installEventFilter(self)
        if self.main_tabs.currentWidget() is not getattr(self, "_browser_tab", None):
            # Every other tab starts without the bar; the Browse tab gets it
            # from _on_main_tab_changed the moment it becomes active.
            menubar.setCornerWidget(None, Qt.TopRightCorner)
            self._menubar_url_host.hide()

        self._stage("chrome", 96.0)

    def _start_refresh_timer(self) -> None:
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._refresh)
        self.timer.start(1000)

        # Periodic crash-safe persistence for torrents.
        self._torrent_save_timer = QTimer(self)
        self._torrent_save_timer.timeout.connect(self._persist_torrent_state)
        self._torrent_save_timer.start(
            max(10, self.config.torrents.auto_save_state_seconds) * 1000
        )

        # RSS monitor timer — checks auto-download feeds periodically.
        self._rss_worker = None  # overlap guard for _check_rss_feeds
        self._rss_timer = QTimer(self)
        self._rss_timer.timeout.connect(self._check_rss_feeds)
        interval = max(60, self.config.rss.check_interval_seconds) * 1000
        self._rss_timer.start(interval)

    # ------------------------------------------------------------------
    # Status bar / shortcuts / input history / drag & drop
    # ------------------------------------------------------------------

    def _setup_status_bar(self) -> None:
        """Status strip (v5): hover URL left; activity chips + event bell +
        transfer summary right. The chips make global state visible from any
        page and jump to their page on click; the bell keeps a persistent log
        of events that previously lived only in the Agent transcript or a
        six-second tray balloon."""
        self.statusBar().setStyleSheet(
            "QStatusBar { background: #080b12; border-top: 1px solid #1a2a4a;"
            " padding: 0px; }"
            "QStatusBar::item { border: 0px; }")
        _sb_layout = self.statusBar().layout()
        if _sb_layout is not None:
            _sb_layout.setSpacing(4)
            _sb_layout.setContentsMargins(4, 0, 4, 0)
        # Left: hovered link URL (browser linkHovered).
        self._hover_label = QLabel("")
        self._hover_label.setStyleSheet(scale_qss("color: #ffffff; font-size: 17px; padding: 0px 8px;"))
        self.statusBar().addWidget(self._hover_label, 1)

        # Center-right chips: downloads + agent. Flat buttons styled by QSS.
        # (initial text only — the per-second refresh text is phase-2 i18n)
        self._dl_chip = QPushButton(tr("⬇ idle"))
        self._dl_chip.setObjectName("status_chip")
        self._dl_chip.setToolTip(tr("Active downloads — click to open the Download page"))
        self._dl_chip.clicked.connect(
            lambda: self.main_tabs.setCurrentWidget(self._torrents_tab))
        self.statusBar().addPermanentWidget(self._dl_chip)

        self._agent_chip = QPushButton(tr("🧠 agent"))
        self._agent_chip.setObjectName("status_chip")
        self._agent_chip.setToolTip(tr("Agent state — click to open the quick-ask panel (Ctrl+K)"))
        self._agent_chip.clicked.connect(lambda: self._focus_agent_ask())
        self.statusBar().addPermanentWidget(self._agent_chip)

        self._bell_btn = QPushButton(tr('🔔'))
        self._bell_btn.setObjectName("status_chip")
        self._bell_btn.setToolTip(tr("Recent events — completions, syncs, updates"))
        self._bell_btn.clicked.connect(self._show_event_log)
        self.statusBar().addPermanentWidget(self._bell_btn)

        # Right: permanent transfer summary.
        self._status_label = QLabel(tr("Ready"))
        self._status_label.setStyleSheet(scale_qss("color: #ffffff; font-size: 17px; padding: 0px 8px;"))
        self._status_label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.statusBar().addPermanentWidget(self._status_label)

        # Persistent event log feeding the bell (newest first when shown).
        self._events = deque(maxlen=40)
        self._new_events = 0

    def _push_event(self, icon: str, text: str) -> None:
        """Record an event for the bell log (adjacent duplicates collapse)."""
        stamp = time.strftime("%H:%M")
        if self._events and self._events[0][2] == text:
            _icon, _stamp, _text, n = self._events.popleft()
            self._events.appendleft((icon, stamp, _text, n + 1))
        else:
            self._events.appendleft((icon, stamp, text, 1))
        self._new_events += 1
        self._bell_btn.setText(f"🔔 {self._new_events}" if self._new_events else "🔔")

    def _show_event_log(self) -> None:
        menu = QMenu(self)
        # exec() keeps the menu parented to the window forever — delete it
        # with the dialog or every bell click leaks a QMenu child
        # (2026-11-09 review).
        menu.setAttribute(Qt.WA_DeleteOnClose)
        if not self._events:
            act = menu.addAction(tr('(nothing yet)'))
            act.setEnabled(False)
        else:
            for icon, stamp, text, n in list(self._events)[:30]:
                suffix = f"  ×{n}" if n > 1 else ""
                menu.addAction(f"{icon} {stamp}  {text}{suffix}").setEnabled(False)
        self._new_events = 0
        self._bell_btn.setText(tr('🔔'))
        menu.exec(QCursor.pos())

    def _update_status_bar(self, torrents: List[Dict[str, Any]]) -> None:
        """Refresh the status bar summary (called from _render_torrents)."""
        t_down = sum(t.get("download_rate", 0) for t in torrents)
        t_up = sum(t.get("upload_rate", 0) for t in torrents)
        t_downloading = sum(1 for t in torrents if t.get("state") == "downloading" and not t.get("paused"))
        t_seeding = sum(1 for t in torrents if t.get("state") == "seeding" and not t.get("paused"))
        t_queued = sum(1 for t in torrents if t.get("is_queued"))
        t_paused = sum(1 for t in torrents if t.get("paused"))
        try:
            jobs = self._dl_engine.list_jobs()
        except Exception:
            jobs = []
        d_active = sum(1 for j in jobs if j.status.value in ("downloading", "queued"))
        d_speed = sum(j.speed_bps for j in jobs if j.status.value == "downloading")

        parts = []
        if torrents:
            parts.append(f"{tr('Torrents')}: {len(torrents)}  ↓ {format_rate(t_down)}  ↑ {format_rate(t_up)}")
            sub = []
            if t_downloading:
                sub.append(f"{t_downloading} {tr('downloading')}")
            if t_seeding:
                sub.append(f"{t_seeding} {tr('seeding')}")
            if t_queued:
                sub.append(f"{t_queued} {tr('queued')}")
            if t_paused:
                sub.append(f"{t_paused} {tr('paused')}")
            if sub:
                parts[-1] += " (" + ", ".join(sub) + ")"
        if d_active:
            parts.append(f"{tr('Downloads')}: {d_active} {tr('active')}  ↓ {format_rate(d_speed)}")
        self._status_label.setText("   •   ".join(parts) if parts else tr("Ready"))

        # v5: download chip + taskbar progress; v7.6: the old rail badge
        # lives on the Download tab icon in the menu bar.
        active = t_downloading + d_active
        self._dl_chip.setText(f"⬇ {active} · {format_rate(t_down + d_speed)}" if active else tr("⬇ idle"))
        self._set_download_badge(active)
        busy = bool(self._agent_thread and self._agent_thread.is_alive())
        self._agent_chip.setText(tr("🧠 busy…") if busy else tr("🧠 agent"))
        self._update_taskbar_progress(torrents, jobs, active)

    def _update_taskbar_progress(self, torrents: List[Dict[str, Any]], jobs: List[Any], active: int) -> None:
        """Aggregate progress of ACTIVE transfers onto the Windows taskbar."""
        tb = getattr(self, "_taskbar", None)
        if tb is None:
            return
        try:
            if not active:
                tb.clear()
                return
            done = den = 0.0
            for t in torrents:
                if t.get("state") == "downloading" and not t.get("paused"):
                    total = float(t.get("total_wanted") or t.get("size") or 0)
                    if total > 0:
                        done += float(t.get("progress", 0.0)) * total
                        den += total
            # Direct downloads count too (2026-11-09 review): the jobs
            # parameter used to be accepted and ignored, so a download-only
            # session showed an indeterminate bar forever.
            from dlmgr.job import JobStatus
            for job in jobs:
                if job.status in (JobStatus.DOWNLOADING, JobStatus.PROCESSING):
                    total = float(job.file_size or 0)
                    if total > 0:
                        done += min(1.0, float(job.progress)) * total
                        den += total
            if den > 0:
                tb.set_progress(done, den)
            else:
                tb.set_indeterminate()
        except Exception:
            logger.debug("taskbar progress update failed", exc_info=True)

    def _setup_shortcuts(self) -> None:
        """Global + browser-scoped keyboard shortcuts."""
        def sc(seq: str, fn, parent=None, context=Qt.ApplicationShortcut) -> None:
            s = QShortcut(QKeySequence(seq), parent or self)
            s.setContext(context)
            s.activated.connect(fn)
            # macOS convention: shortcuts answered by Cmd (Meta), not Ctrl.
            # Qt does not translate "Ctrl+X" strings, so register a twin.
            if sys.platform == "darwin" and seq.startswith("Ctrl+"):
                m = QShortcut(QKeySequence("Meta+" + seq[5:]), parent or self)
                m.setContext(context)
                m.activated.connect(fn)

        for i in range(self.main_tabs.count()):
            sc(f"Ctrl+{i + 1}", lambda idx=i: self.main_tabs.setCurrentIndex(idx))
        # v5: agent quick-ask panel + Settings menu.
        sc("Ctrl+K", self._focus_agent_ask)
        sc("Ctrl+,", self._open_settings_hub)
        sc("Ctrl+M", self._add_magnet_dialog)
        sc("Ctrl+O", self._add_torrent_file_dialog)
        sc("Ctrl+F", self._browser_or_agent_find)
        sc("Ctrl+Q", self.close)

        # Browser-scoped: only fire while the Browser tab is shown.
        bt = self._browser_tab
        sc("Ctrl+T", lambda: self._browser_new_tab(), parent=bt, context=Qt.WidgetWithChildrenShortcut)
        sc("Ctrl+W", lambda: self._browser_close_tab(self.browser_tabs.currentIndex()), parent=bt, context=Qt.WidgetWithChildrenShortcut)
        sc("F5", lambda: self._current_browser_view().reload(), parent=bt, context=Qt.WidgetWithChildrenShortcut)
        sc("Ctrl+L", self._browser_focus_url)
        # Zoom controls (browser-scoped).
        sc("Ctrl+=", lambda: self._browser_zoom(0.1), parent=bt, context=Qt.WidgetWithChildrenShortcut)
        sc("Ctrl++", lambda: self._browser_zoom(0.1), parent=bt, context=Qt.WidgetWithChildrenShortcut)
        sc("Ctrl+-", lambda: self._browser_zoom(-0.1), parent=bt, context=Qt.WidgetWithChildrenShortcut)
        sc("Ctrl+0", lambda: self._browser_set_zoom(1.0), parent=bt, context=Qt.WidgetWithChildrenShortcut)
        sc("F12", self._browser_open_devtools, parent=bt, context=Qt.WidgetWithChildrenShortcut)

    # ------------------------------------------------------------------
    # v5: agent quick-ask panel + Settings popup + window chrome
    # ------------------------------------------------------------------

    def _focus_agent_ask(self) -> None:
        """Ctrl+K: focus the agent's ask box — the side panel off the Agent
        page, the main input on it."""
        if self.main_tabs.currentWidget() is self._agents_tab:
            self.chat_input.setFocus()
            self.chat_input.selectAll()
            return
        self._toggle_agent_panel(True)
        self.agent_panel.focus_input()

    def _toggle_agent_panel(self, visible: bool) -> None:
        was = self.agent_panel.isVisible()
        self.agent_panel.setVisible(visible)
        if was != visible:
            self.config.ui_agent_panel = visible

    def _on_agent_panel_submit(self, text: str) -> None:
        """Route a panel send through the ONE agent pipeline: the panel and
        the Agent page share a conversation, so we reuse _on_send verbatim
        (busy guards, input history, mirrors) instead of a second pipeline."""
        if self._agent_thread and self._agent_thread.is_alive():
            self.agent_panel.append_exchange("error", "The agent is still working — please wait.")
            return
        self.chat_input.setText(text)
        self._on_send()

    def _onboarding_cards(self):
        """(icon, title, tooltip, handler) rows for the first-run cards."""
        cards = [
            ("⬇", tr("Add a download"), tr("Paste a magnet link or add a .torrent file"),
             self._add_magnet_dialog),
            ("🔑", tr("Add an AI key"), tr("The built-in shared key works out of the "
             "box; add your own to be independent"), lambda: self._open_api_keys("ai")),
            ("🔎", tr("Connect Jackett"), tr("Link Jackett to search dozens of torrent "
             "indexers from the agent"), self._open_indexer_settings),
        ]
        if _PLAY_TAB_SUPPORTED:
            cards.append(("▶", tr("Add a playlist"), tr("Add an IPTV playlist (M3U or "
                          "Xtream) for live TV, movies and series"),
                          lambda: self._open_iptv_page(IPTV_SETTINGS_PAGES[0][1])))
        return cards

    def _open_settings_hub(self) -> None:
        """Ctrl+, / rail pin: searchable launcher for every settings surface."""
        entries = []
        for label, page in API_KEY_PAGES:
            entries.append({"category": tr("AI & API Keys"), "title": tr(label).rstrip("…"),
                            "description": tr("Open the key manager"),
                            "open": lambda p=page: self._open_api_keys(p)})
        zone = [(tr("Jackett Indexer Settings"), tr("Service URL, key, auto-start, sync"),
                 self._open_indexer_settings)]
        for label, page in DOWNLOAD_SETTINGS_PAGES:
            zone.append((tr(label).rstrip("…"), tr("Torrent / queue / manager preferences"),
                         lambda p=page: self._open_downloads_settings(p)))
        zone += [
            (tr("Torrent Search Sources"), tr("Which indexers the agent searches"),
             self._open_sources),
            (tr("RSS Feed Subscriptions"), tr("Feeds and auto-download rules"),
             self._open_rss_dialog),
        ]
        for title, desc, cb in zone:
            entries.append({"category": tr("Downloads & Sources"), "title": title,
                            "description": desc, "open": cb})
        for label, page in BROWSER_SETTINGS_PAGES:
            entries.append({"category": tr("Browser"), "title": tr(label).rstrip("…"),
                            "description": tr("Browser preferences"),
                            "open": lambda p=page: self._open_browser_settings(p)})
        zone = [
            (tr("Browser History"), tr("Recently visited pages"), self._show_browser_history),
            (tr("Back Up All Settings"), tr("Export everything as an encrypted .dfc"),
             self._export_settings),
        ]
        for title, desc, cb in zone:
            entries.append({"category": tr("Browser"), "title": title,
                            "description": desc, "open": cb})
        if _PLAY_TAB_SUPPORTED:
            for label, _cls in IPTV_SETTINGS_PAGES:
                entries.append({"category": tr("Play"), "title": tr(label).rstrip("…"),
                                "description": tr("IPTV / player preferences"),
                                "open": lambda c=_cls: self._open_iptv_page(c)})
        SettingsHub(entries, self).exec()

    def _set_ui_language(self, code: str) -> None:
        """Settings-menu language picker (gui/i18n): persist + inform. The
        language itself applies on the next launch — same convention as the
        other restart-to-apply settings."""
        if getattr(self.config, "ui_language", "en") == code:
            return
        self.config.ui_language = code
        self.config.to_file(self.config_path)
        QMessageBox.information(
            self, tr("Language"),
            tr("The new language applies after DeepFlux restarts."))

    def _set_ui_font_size(self, size: str) -> None:
        """Settings-menu font-size picker (gui/fonts): persist + inform. The
        scale applies on the next launch — stylesheets bake their font
        sizes at setStyleSheet time, same restart convention as Language."""
        if getattr(self.config, "ui_font_size", "small") == size:
            return
        self.config.ui_font_size = size
        self.config.to_file(self.config_path)
        QMessageBox.information(
            self, tr("Font Size"),
            tr("The new font size applies after DeepFlux restarts."))

    def _set_ui_text_theme(self, theme: str) -> None:
        """Settings-menu text-color picker (gui/fonts): persist + inform.
        Stylesheets bake their text colors at setStyleSheet time, so the
        theme applies on the next launch — same convention as Font Size."""
        if getattr(self.config, "ui_text_theme", "light_blue") == theme:
            return
        self.config.ui_text_theme = theme
        self.config.to_file(self.config_path)
        QMessageBox.information(
            self, tr("Text Color"),
            tr("The new text color applies after DeepFlux restarts."))

    def _apply_dark_titlebar(self) -> None:
        """Match the OS title bar to the dark theme (Windows-only, v5)."""
        if sys.platform != "win32":
            return
        try:
            import ctypes
            hwnd = int(self.winId())
            # DWMWA_USE_IMMERSIVE_DARK_MODE = 20 (19 on pre-20H1 builds).
            for attr in (20, 19):
                value = ctypes.c_int(1)
                hr = ctypes.windll.dwmapi.DwmSetWindowAttribute(
                    hwnd, attr, ctypes.byref(value), ctypes.sizeof(value))
                if hr == 0:
                    return
        except Exception:
            logger.debug("dark titlebar failed", exc_info=True)

    def _browser_or_agent_find(self) -> None:
        if self.main_tabs.currentWidget() is self._browser_tab:
            self.browser_find_bar.show()
            self.browser_find_input.setFocus()
            self.browser_find_input.selectAll()
            return
        self.main_tabs.setCurrentWidget(self._agents_tab)
        self.chat_input.setFocus()

    def _browser_hide_find(self) -> None:
        self._current_browser_view().findText("")
        self.browser_find_result.clear()
        self.browser_find_bar.hide()

    def _browser_find(self, backward: bool = False) -> None:
        text = self.browser_find_input.text()
        if not text:
            self._current_browser_view().findText("")
            self.browser_find_result.clear()
            return
        flags = QWebEnginePage.FindFlag.FindBackward if backward else QWebEnginePage.FindFlag(0)

        def done(result) -> None:
            try:
                total = result.numberOfMatches()
                active = result.activeMatch()
                self.browser_find_result.setText(f"{active}/{total}" if total else "0/0")
            except Exception:
                self.browser_find_result.clear()

        self._current_browser_view().findText(text, flags, done)

    def _browser_focus_url(self) -> None:
        self.main_tabs.setCurrentWidget(self._browser_tab)
        # The address bar lives in the always-visible menu-bar row (the tab
        # switch above installs it via _on_main_tab_changed) — no chrome
        # reveal needed before focusing it.
        self.browser_url_bar.setFocus()
        self.browser_url_bar.selectAll()

    def _fit_menubar_url_host(self) -> None:
        """Stretch the menu-bar address-bar container to the space right of
        the last menu.

        QMenuBar never expands corner widgets into leftover space (it
        anchors them right-edge by sizeHint), and changing the width does
        NOT trigger a relayout — the stale anchor leaves the widget
        overhanging the right edge. So: update the host's fill-driven
        sizeHint (every future internal layout pass then anchors
        consistently) AND place it explicitly. Recomputed on every menubar
        resize (menus keep constant width; Language and Font Size are both
        restart-to-apply)."""
        host = getattr(self, "_menubar_url_host", None)
        bar = self.menuBar()
        if host is None or not host.isVisible() or not bar.actions():
            return
        menus_right = max(bar.actionGeometry(act).right() for act in bar.actions())
        width = max(240, bar.width() - menus_right - 4)
        hint = host.sizeHint()
        host.set_fill_width(width)
        host.setGeometry(
            bar.width() - width, max(0, (bar.height() - hint.height()) // 2),
            width, hint.height())

    def _browser_zoom(self, delta: float, view: Optional[QWebEngineView] = None) -> None:
        view = view or self._current_browser_view()
        self._browser_set_zoom(view.zoomFactor() + delta, view=view)

    def _browser_set_zoom(self, factor: float, view: Optional[QWebEngineView] = None) -> None:
        view = view or self._current_browser_view()
        factor = max(0.5, min(3.0, float(factor)))
        view.setZoomFactor(factor)
        # The badge shows the active tab's zoom — skip it for a non-current
        # view (e.g. a detached fullscreen view zoomed via Ctrl+scroll); it
        # resyncs on tab change / fullscreen exit.
        if view is self.browser_tabs.currentWidget():
            self.browser_zoom_label.setText(f"{round(factor * 100)}%")
        if not view.property("deepflux_private"):
            origin = self._browser_origin(view.url().toString())
            if origin:
                self.config.browser.zoom_by_origin[origin] = factor
                self._schedule_browser_session_save()

    def _browser_zoom_menu(self) -> None:
        """Zoom controls opened by clicking the nav-bar percentage badge."""
        menu = QMenu(self.browser_zoom_label)
        menu.addAction(tr('Zoom in  (Ctrl+=  or Ctrl+scroll up)'), lambda: self._browser_zoom(0.1))
        menu.addAction(tr('Zoom out  (Ctrl+-  or Ctrl+scroll down)'), lambda: self._browser_zoom(-0.1))
        menu.addAction(tr('Reset to 100%  (Ctrl+0)'), lambda: self._browser_set_zoom(1.0))
        menu.exec(self.browser_zoom_label.mapToGlobal(
            self.browser_zoom_label.rect().bottomLeft()))

    def _browser_show_bookmarks(self) -> None:
        """Pop the bookmark folder tree under the toolbar Bookmarks button
        (same menu as File → Bookmarks)."""
        btn = self.browser_bookmarks_btn
        self._bookmarks_menu.exec(btn.mapToGlobal(btn.rect().bottomLeft()))

    def _browser_open_devtools(self) -> None:
        inspected = self._current_browser_view()
        devtools = QWebEngineView()
        devtools.setAttribute(Qt.WA_DeleteOnClose)
        devtools.setWindowTitle(f"DeepFlux DevTools — {inspected.title() or inspected.url().host()}")
        devtools.resize(760, 520)
        page = QWebEnginePage(inspected.page().profile(), devtools)
        devtools.setPage(page)
        inspected.page().setDevToolsPage(page)
        self._browser_devtools_windows.append(devtools)
        devtools.destroyed.connect(
            lambda _obj=None, view=devtools: self._browser_devtools_windows.remove(view)
            if view in self._browser_devtools_windows else None)
        devtools.show()

    def _sync_tab_icon_actions(self) -> None:
        """Menu-bar tab icons (v7.6): the checked icon follows the current
        tab. Guarded — _on_main_tab_changed fires during _build_ui's
        insertTab calls, before the icons exist."""
        actions = getattr(self, "_tab_icon_actions", None)
        if not actions:
            return
        current = self.main_tabs.currentIndex()
        for i, act in enumerate(actions):
            act.setChecked(i == current)

    def _fit_tab_icon_height(self) -> None:
        """Match the icon chips' height to the menu chips'.

        The menu items' height follows the app FONT SIZE setting while the
        icon chips' natural height does not — measured mismatch at the
        default font: icons 29px vs menus 22px, which read as vertically
        misaligned chips. Called once after the first show (post-layout)
        so actionGeometry is final; recalibrates on every launch."""
        acts = [a for a in self.menuBar().actions() if a.text()]
        if not acts:
            return
        h = self.menuBar().actionGeometry(acts[0]).height()
        if h <= 10:
            return  # geometry not laid out yet
        for b in getattr(self, "_tab_icon_actions", None) or []:
            b.setFixedHeight(h)

    def _set_download_badge(self, active: int) -> None:
        """Active-transfer count onto the Download tab icon (v7.6 successor
        of the removed activity-rail badge): the bare count appears as the
        button's text beside the painted icon, and the button switches to
        icon+text style only while a count is showing."""
        act = getattr(self, "_download_tab_action", None)
        if act is None:
            return
        if active:
            act.setText(str(active))
            act.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        else:
            act.setText("")
            act.setToolButtonStyle(Qt.ToolButtonIconOnly)

    def _poll_browser_hover(self) -> None:
        """Check cursor position and show/hide the browser chrome (address
        bar + tab strip).

        Called by a 120ms timer (QWebEngineView consumes mouse events so
        event-filter tracking doesn't work). Showing the chrome pushes the
        page content down; hiding it lets the page fill the space again —
        chrome never covers site content. The chrome SLIDES over
        _EdgeSlide.DURATION_MS rather than popping (2026-11-07). (The v5
        activity rail's left-edge auto-hide died with the rail in 7.6.)"""
        from PySide6.QtGui import QCursor
        # Off the Browse tab / during DOM fullscreen: chrome hidden.
        if (self.main_tabs.currentWidget() is not self._browser_tab
                or self._browser_fs_state is not None):
            self._hide_browser_chrome(force=True)
            return
        cursor = QCursor.pos()
        self._check_chrome_hover(self._browser_tab.mapFromGlobal(cursor))

    def _on_chrome_slide_hidden(self) -> None:
        """Collapse-completed hook: the chrome is now semantically hidden."""
        self._chrome_hidden = True

    def _check_chrome_hover(self, pos) -> None:
        """Show/hide the browser chrome based on cursor position."""
        # Reveal zone: a thin strip at the top edge while the chrome is
        # hidden (a full-chrome-height zone would pop the bar while the
        # user aims at site headers); once visible, the zone extends a few
        # px past the chrome so it doesn't flicker-hide at the boundary.
        # Mid-slide the zone tracks the shrinking/growing bar — hovering
        # a half-collapsed chrome reverses its slide.
        if self._chrome_hidden:
            zone_h = self._EDGE_REVEAL_PX
        else:
            zone_h = self._browser_chrome.height() + 6
        in_zone = (0 <= pos.x() <= self._browser_tab.width()
                   and pos.y() < zone_h)
        if in_zone:
            self._chrome_hide_timer.stop()
            self._show_browser_chrome()
        elif not self._chrome_hidden and not self._browser_chrome.underMouse():
            if not self._chrome_hide_timer.isActive():
                self._chrome_hide_timer.start(self._CHROME_HIDE_GRACE_MS)

    def _show_browser_chrome(self) -> None:
        """Reveal the browser chrome (address bar + tab strip) — slides in
        over _EdgeSlide.DURATION_MS.

        Also called by paths that programmatically focus the address bar
        (Ctrl+L etc.) — focusing a hidden bar would look like a no-op."""
        self._chrome_hidden = False
        self._chrome_slide.reveal()  # no-op unless hidden or mid-slide-out

    def _hide_browser_chrome(self, force: bool = False) -> None:
        """Hide the browser chrome (fired by the hide timer / tab switch).

        The timer path slides out over _EdgeSlide.DURATION_MS; the
        _chrome_hidden flag flips when the slide COMPLETES (the reveal
        zone keeps tracking the shrinking bar while it animates). force
        skips the underMouse guard AND jumps instantly — its callers are
        invisible contexts (other tabs, DOM fullscreen)."""
        if not force and self._browser_chrome.underMouse():
            return
        self._chrome_hide_timer.stop()
        if force:
            self._chrome_hidden = True
            self._chrome_slide.hide_now()
        else:
            self._chrome_slide.collapse()

    def _setup_input_history(self) -> None:
        """Terminal-style Up/Down recall for the merged Agents input."""
        self._input_history: List[str] = []
        self._input_history_idx = -1
        self._agent_busy = False
        self._search_busy = False
        self.chat_input.installEventFilter(self)
        self.browser_url_bar.installEventFilter(self)  # select-all on focus

    def eventFilter(self, obj, event) -> bool:  # noqa: N802
        # A fullscreened web view getting Alt+F4 / window-close: exit DOM
        # fullscreen instead of closing (it has no tab to return to).
        if (self._browser_fs_state is not None
                and obj is self._browser_fs_state[0]
                and event.type() == QEvent.Close):
            event.ignore()
            obj.page().triggerAction(QWebEnginePage.ExitFullScreen)
            return True
        # Ctrl+scroll over a browser view → zoom. QtWebEngine doesn't wire up
        # Chromium's browser-layer ctrl+wheel zoom, so deliver it ourselves
        # (must be seen app-level — wheel events go to the view's internal
        # render widget, and per-widget filters never fire for them).
        if event.type() == QEvent.Wheel and event.modifiers() & Qt.ControlModifier:
            view = self._browser_view_for_widget(obj)
            if view is not None:
                self._browser_zoom(0.1 if event.angleDelta().y() > 0 else -0.1, view=view)
                return True
        if obj is self.chat_input and event.type() == QEvent.KeyPress:
            if event.key() in (Qt.Key_Up, Qt.Key_Down):
                self._input_history_nav(-1 if event.key() == Qt.Key_Up else 1)
                return True
            # Ctrl+Enter routes to the web sweep; swallow it so QLineEdit
            # doesn't also emit returnPressed (which is wired to the agent).
            if event.key() in (Qt.Key_Return, Qt.Key_Enter) and event.modifiers() & Qt.ControlModifier:
                self._on_search_send()
                return True
        if obj is self.browser_url_bar and self._url_bar_event(event):
            return True
        # Menu-bar resizes re-fit the address-bar container (corner widgets
        # never expand on their own — see _fit_menubar_url_host).
        if (obj is getattr(self, "_menubar", None)
                and event.type() == QEvent.Resize):
            self._fit_menubar_url_host()
        return super().eventFilter(obj, event)

    def _url_bar_event(self, event) -> bool:
        """Address-bar event policy (eventFilter helper). True = consumed."""
        if event.type() == QEvent.FocusIn:
            # Select-all like a real browser (deferred so the click doesn't
            # collapse the selection) — but NOT when focus merely returns
            # from a popup or window re-activation: the history completer's
            # popup closing mid-typing (no more matches) hands focus back
            # with PopupFocusReason, and selecting everything then made the
            # next keystroke replace the whole text ("letters disappear").
            if event.reason() not in (Qt.PopupFocusReason, Qt.ActiveWindowFocusReason):
                QTimer.singleShot(0, self.browser_url_bar.selectAll)
        elif event.type() == QEvent.KeyPress and event.key() == Qt.Key_Escape:
            # Esc drops unsubmitted edits and shows the page URL again.
            self._browser_reset_url_bar()
            return True
        return False

    def _input_history_nav(self, delta: int) -> None:
        if not self._input_history:
            return
        if self._input_history_idx == -1:
            self._input_history_idx = len(self._input_history)
        self._input_history_idx = max(0, min(len(self._input_history), self._input_history_idx + delta))
        if self._input_history_idx == len(self._input_history):
            self.chat_input.clear()
        else:
            self.chat_input.setText(self._input_history[self._input_history_idx])
            self.chat_input.end()

    # -- drag & drop ---------------------------------------------------------
    def dragEnterEvent(self, event) -> None:  # noqa: N802
        md = event.mimeData()
        if md.hasUrls() or (md.hasText() and md.text().strip().startswith("magnet:")):
            event.acceptProposedAction()

    def dropEvent(self, event) -> None:  # noqa: N802
        md = event.mimeData()
        added = 0
        errors = 0
        candidates: List[str] = []
        for u in md.urls():
            candidates.append(u.toLocalFile() or u.toString())
        if not candidates and md.hasText():
            candidates.append(md.text().strip())

        ignored = 0
        for s in candidates:
            s = s.strip()
            try:
                if (s.lower().endswith(".torrent") and os.path.isfile(s)) or (
                    s.lower().startswith(("http://", "https://")) and ".torrent" in s.lower()
                ):
                    self.tools.call("add_torrent_file", {
                        "path": s,
                        "save_path": self.config.default_save_path,
                        "category": "Other",
                    })
                    added += 1
                elif s.startswith("magnet:"):
                    self.tools.call("add_magnet", {
                        "uri": s,
                        "save_path": self.config.default_save_path,
                        "category": "Other",
                    })
                    added += 1
                else:
                    ignored += 1
            except Exception as exc:
                errors += 1
                logger.warning("drag&drop add failed for %s: %s", s[:60], exc)
        if added:
            self._append_agent(f"**Added {added} torrent(s) via drag & drop.**")
            # Surface the Torrents tab so the user sees the result.
            self.main_tabs.setCurrentWidget(self._torrents_tab)
        if errors:
            self._append_error(f"Drag & drop: {errors} item(s) could not be added.")
        if ignored:
            self._append_error(
                f"Drag & drop: {ignored} item(s) not recognized — drop a .torrent file, "
                "a magnet link, or a .torrent download URL."
            )
        if added or errors:
            self._refresh()

    def _sync_yolo_button(self) -> None:
        """Reflect llm.yolo_mode on the toggle (accent + label when on)."""
        on = bool(self.config.llm.yolo_mode)
        self.yolo_btn.blockSignals(True)
        self.yolo_btn.setChecked(on)
        self.yolo_btn.blockSignals(False)
        wanted = "btn_accent" if on else "btn_secondary"
        if self.yolo_btn.objectName() != wanted:
            self.yolo_btn.setObjectName(wanted)
            self.yolo_btn.style().unpolish(self.yolo_btn)
            self.yolo_btn.style().polish(self.yolo_btn)

    def _sync_music_button(self, playing: bool) -> None:
        """Reflect the music controller's state on the ♫ toggle (also fires
        when a media-open hook stopped the music — the button must revert
        even though nobody clicked it). Owner color contract: WHITE fill
        while playing (2026-11-18), BLUE accent chip like the sibling
        buttons when idle (2026-11-22; dark btn_secondary chip
        2026-11-19→11-22) — the YOLO-style objectName swap + repolish."""
        btn = getattr(self, "music_btn", None)
        if btn is None:
            return
        btn.blockSignals(True)
        btn.setChecked(playing)
        btn.blockSignals(False)
        wanted = "btn_music_on" if playing else "btn_accent"
        if btn.objectName() != wanted:
            btn.setObjectName(wanted)
            btn.style().unpolish(btn)
            btn.style().polish(btn)

    def _on_music_toggle(self) -> None:
        """User toggled the Agent-tab background music. Session-only
        (owner 2026-11-19: "when we press should go dark and stop"): the
        music starts again on the next full-app open, so nothing is
        persisted here."""
        from gui import agent_music
        ctl = agent_music.controller()
        was_playing = ctl.is_playing()
        now_playing = ctl.toggle()
        if was_playing == now_playing:   # start failed (no track / no player)
            QMessageBox.warning(
                self, tr("DeepFlux"),
                tr("Background music is unavailable on this install "
                   "(bundled track or audio backend missing)."))
            self._sync_music_button(False)

    def _on_yolo_toggle(self) -> None:
        """User toggled YOLO mode — confirm the risky direction, persist, and
        make sure the running agent picks it up on the next message."""
        want = self.yolo_btn.isChecked()
        if want and not self.config.llm.yolo_mode:
            box = QMessageBox(QMessageBox.Warning, tr("YOLO mode"),
                              tr("Turn off ALL agent confirmations?"),
                              QMessageBox.Yes | QMessageBox.No, self)
            box.setInformativeText(
                "The agent will run shell commands, downloads, file deletions and\n"
                "settings changes immediately, without asking. Only enable this if\n"
                "you accept that a misunderstood request can act on your machine\n"
                "unattended. The agent itself can never switch this on."
            )
            if box.exec() != QMessageBox.Yes:
                self._sync_yolo_button()  # snap back to off
                return
        self.config.llm.yolo_mode = want
        try:
            self.config.to_file(self.config_path)
        except Exception as exc:
            logger.warning("Failed to persist yolo_mode: %s", exc)
        self._sync_yolo_button()
        state = "ON — tools run without confirmation" if want else "OFF"
        self._append_event(f"🔓 YOLO mode {state}.")
        # The loop reads config per chat and shares this config object; the
        # reload also rebuilds the registry so nothing caches the old mode.
        self._reload_agent()

    def _show_agent_diagnostics(self) -> None:
        try:
            result = self.tools.call("agent_diagnostics", {})
        except Exception as exc:
            self._append_error(f"Could not load Agent status: {exc}")
            return
        llm = result["llm"]
        integrations = result["integrations"]
        limits = result["limits"]
        tools = result["tools"]
        integration_rows = "\n".join(
            f"| {name.replace('_', ' ').title()} | {'Available' if value else 'Unavailable'} |"
            if isinstance(value, bool) else f"| {name.replace('_', ' ').title()} | {value} |"
            for name, value in integrations.items()
        )
        self._append_agent(
            "## Agent Status\n\n"
            f"**Provider:** `{llm['provider']}`  \n"
            f"**Model:** `{llm['model']}`  \n"
            f"**Tools:** {tools['total']} total, {tools['read_only']} read-only, "
            f"{tools['confirmation_required']} confirmation-required\n\n"
            "| Integration | Status |\n|---|---|\n"
            f"{integration_rows}\n\n"
            "| Limit | Value |\n|---|---:|\n"
            f"| Turns | {limits['max_turns']} |\n"
            f"| LLM requests | {limits['max_llm_calls']} |\n"
            f"| Tool calls | {limits['max_tool_calls']} |\n"
            f"| Task timeout | "
            + ("unlimited" if not limits.get("task_timeout_seconds")
               else f"{limits['task_timeout_seconds']} s")
            + " |\n"
            f"| Context budget | {limits['context_budget_tokens']} tokens |"
        )

    def _on_agent_button(self) -> None:
        if self._agent_thread and self._agent_thread.is_alive():
            self.agent.cancel()
            self.send_btn.setEnabled(False)
            self.send_btn.setText(tr('Stopping…'))
            return
        self._on_send()

    def _on_send(self) -> None:
        """Send a message to the AI agent (Agent button / Enter)."""
        text = self.chat_input.text().strip()
        if not text:
            return
        # Don't allow a new message while the agent is still working.
        if self._agent_thread and self._agent_thread.is_alive():
            self._append_search_error("The agent is still working — please wait.")
            return
        self.chat_input.clear()
        self._append_user(text)
        # Task sessions: first message starts a task; save immediately with
        # the outgoing message spliced in (agent.chat() logs it only on the
        # worker thread) so a crash mid-turn still persists the user's words.
        self._ensure_task(text)
        self._save_current_session(extra_user_msg=text)
        # Record for Up/Down recall (skip consecutive duplicates).
        if not self._input_history or self._input_history[-1] != text:
            self._input_history.append(text)
        self._input_history_idx = -1
        self._set_busy(True)

        # Run agent.chat() in a background thread so the GUI stays responsive.
        def _worker():
            try:
                response = self.agent.chat(text)
            except Exception as exc:
                import traceback
                tb = traceback.format_exc()
                logger.error("Agent worker thread crashed:\n%s", tb)
                response = {"role": "assistant", "content": f"Error: {exc}", "tool_calls": []}
            self._agent_signals.finished.emit(response)

        self._agent_thread = threading.Thread(target=_worker, daemon=True)
        self._agent_thread.start()

    # ------------------------------------------------------------------
    # Voice input (mic button next to the agent input)
    # ------------------------------------------------------------------

    def _on_voice_toggle(self) -> None:
        """Mic button: click to start recording, click again to stop & transcribe."""
        if not self.config.voice.enabled:
            self._append_event("🎤 Voice input is disabled (config → voice.enabled).")
            return
        recorder = self._voice_recorder()
        if recorder.recording:
            rate, channels, sample_format = recorder.format_info()
            pcm = recorder.stop()
            self._reset_voice_button()
            audio = pcm_to_whisper_audio(pcm, rate, channels, sample_format)
            if len(audio) / VOICE_SAMPLE_RATE < MIN_SECONDS:
                self._append_event("🎤 Too short — hold a thought, then click again.")
                return
            self.voice_btn.setEnabled(False)
            self.voice_btn.setText(tr('…'))
            self._voice_transcriber().transcribe_async(audio)
            return
        if recorder.start():
            self.voice_btn.setText(tr('⏺'))
            self.voice_btn.setStyleSheet("color: #ff5555;")
            self.voice_btn.setToolTip(tr('Recording — click again to stop & transcribe'))

    def _voice_recorder(self) -> VoiceRecorder:
        if getattr(self, "_voice_rec", None) is None:
            self._voice_rec = VoiceRecorder(self)
            self._voice_rec.failed.connect(self._on_voice_failed)
        return self._voice_rec

    def _voice_transcriber(self) -> VoiceTranscriber:
        if getattr(self, "_voice_tr", None) is None:
            v = self.config.voice
            self._voice_tr = VoiceTranscriber(v.model, v.language, v.device, self)
            self._voice_tr.status.connect(lambda msg: self._append_event(f"🎤 {msg}"))
            self._voice_tr.done.connect(self._on_voice_done)
            self._voice_tr.failed.connect(self._on_voice_failed)
        return self._voice_tr

    def _reset_voice_button(self) -> None:
        self.voice_btn.setEnabled(True)
        self.voice_btn.setText(tr('🎤'))
        self.voice_btn.setStyleSheet("")
        self.voice_btn.setToolTip(tr('Dictate to the agent (local whisper, offline) — click to start, click again to stop & send'))

    def _on_voice_done(self, text: str) -> None:
        self._reset_voice_button()
        if not text:
            self._append_event("🎤 Nothing recognized — try again.")
            return
        self.chat_input.setText(text)
        agent_busy = self._agent_thread and self._agent_thread.is_alive()
        if self.config.voice.auto_send and not agent_busy:
            self._on_send()
        else:
            self._append_event("🎤 Transcript left in the input box for review.")

    def _on_voice_failed(self, message: str) -> None:
        self._reset_voice_button()
        self._append_event(f"🎤 Voice input failed: {message}")

    def _on_search_send(self) -> None:
        """Instant web sweep (Ctrl+Enter / Search button) — no agent involved.

        Web results only; torrent results come from the Agent button, which
        runs the full conversational pipeline (its tools include the indexer
        cascade)."""
        text = self.chat_input.text().strip()
        if not text:
            return
        # Search has its own worker thread — it no longer blocks (or is
        # blocked by) the agent. A search already in flight gives feedback
        # instead of silently doing nothing.
        if getattr(self, "_search_thread", None) and self._search_thread.is_alive():
            self._append_search_error("A search is already in progress — please wait.")
            return
        self._search_timed_out_flag = False
        self.chat_input.clear()
        self._append_search_user(text)
        # A web sweep is a task too: it names/creates one when the chat was
        # fresh (agent history stays untouched — sweeps have no LLM context).
        self._ensure_task(text)
        self._save_current_session()
        # Record for Up/Down recall (skip consecutive duplicates).
        if not self._input_history or self._input_history[-1] != text:
            self._input_history.append(text)
        self._input_history_idx = -1
        self._set_search_busy(True)

        # Watchdog: unblock the UI after 60s. Late results are still rendered
        # when they arrive (marked as late), never discarded.
        self._search_timeout_timer = QTimer(self)
        self._search_timeout_timer.setSingleShot(True)
        self._search_timeout_timer.setInterval(60_000)
        self._search_timeout_timer.timeout.connect(self._search_timed_out)
        self._search_timeout_timer.start()

        def _worker():
            try:
                web_results: List[Dict[str, Any]] = []
                answer = ""
                try:
                    dr = self.tools._web_search.search(text, limit=20)
                    answer = dr.get("answer", "")
                    seen_urls = set()
                    for r in dr.get("results", []):
                        u = r.get("url", "")
                        if u and u in seen_urls:
                            continue  # dedupe by URL
                        if u:
                            seen_urls.add(u)
                        if not answer and r.get("answer"):
                            answer = r["answer"]
                        r["_source"] = r.get("source") or "web"
                        web_results.append(r)
                except Exception as exc:
                    logger.warning("Web search failed: %s", exc)

                self._agent_signals.finished.emit({
                    "role": "assistant",
                    "content": "",
                    "_search_results": web_results,
                    "_search_answer": answer,
                })
            except Exception as exc:
                logger.error("Search worker crashed: %s", exc, exc_info=True)
                self._agent_signals.finished.emit({
                    "role": "assistant",
                    "content": f"Search failed: {exc}",
                    "tool_calls": [],
                })

        self._search_thread = threading.Thread(target=_worker, daemon=True)
        self._search_thread.start()

    def _set_busy(self, busy: bool) -> None:
        """Agent working: disable the Agent button and show elapsed time."""
        self._agent_busy = busy
        self.send_btn.setEnabled(True)
        self.send_btn.setText("Stop" if busy else "Agent")
        self.send_btn.setToolTip(
            "Stop after the current operation" if busy
            else "Ask the conversational torrent agent (Enter)"
        )
        if busy:
            self._busy_started = time.time()
            self._busy_timer.start()
        else:
            self._busy_timer.stop()
        self._refresh_input_placeholder()
        self.agent_panel.set_busy(busy)
        # No task switching/creating/deleting while either pipeline runs —
        # evaluate BOTH flags (a sweep ending must not re-enable mid-turn).
        bar = getattr(self, "_sessions_bar", None)
        if bar is not None:
            bar.set_interactive(not (self._agent_busy or getattr(self, "_search_busy", False)))

    def _tick_busy(self) -> None:
        """Update the elapsed-time indicator while the agent is working."""
        self._refresh_input_placeholder()

    def _set_search_busy(self, busy: bool) -> None:
        """Web sweep running: disable the Search button."""
        self._search_busy = busy
        self.search_btn.setEnabled(not busy)
        self._refresh_input_placeholder()
        bar = getattr(self, "_sessions_bar", None)
        if bar is not None:
            bar.set_interactive(not (self._search_busy or getattr(self, "_agent_busy", False)))

    def _refresh_input_placeholder(self) -> None:
        """Shared input placeholder: agent status wins over search status.

        The input itself stays enabled — the two pipelines run independently,
        only their own send buttons lock."""
        if self._agent_busy:
            elapsed = int(time.time() - self._busy_started)
            self.chat_input.setPlaceholderText(f"Agent is working... ({elapsed}s)")
        elif self._search_busy:
            self.chat_input.setPlaceholderText(tr('Searching...'))
        else:
            self.chat_input.setPlaceholderText(tr(self._INPUT_PLACEHOLDER))
            # Don't yank focus while the user is on another tab.
            if self.main_tabs.currentWidget() is self._agents_tab:
                self.chat_input.setFocus()

    # ------------------------------------------------------------------
    # Browser tab
    # ------------------------------------------------------------------

    def _current_browser_view(self) -> QWebEngineView:
        """Return the QWebEngineView of the currently active browser tab."""
        idx = self.browser_tabs.currentIndex()
        if idx < 0:
            # No tabs — create one.
            self._browser_new_tab()
            idx = self.browser_tabs.currentIndex()
        w = self.browser_tabs.widget(idx)
        if not isinstance(w, QWebEngineView):
            raise RuntimeError("Active browser tab has no web view")
        return w

    def _browser_view_for_widget(self, obj) -> Optional[QWebEngineView]:
        """Return the browser-tab web view containing obj, if any.

        Walks up the parent chain because wheel events are delivered to the
        view's internal render widget, not the view itself. Non-browser web
        views (e.g. the DevTools window) and non-browser widgets return None
        so their events pass through untouched."""
        w = obj if isinstance(obj, QWidget) else None
        while w is not None:
            if isinstance(w, QWebEngineView):
                fs = getattr(self, "_browser_fs_state", None)
                if (self.browser_tabs.indexOf(w) >= 0
                        or (fs is not None and fs[0] is w)):
                    return w
                return None
            w = w.parentWidget()
        return None

    def _browser_new_tab(self, url: Optional[QUrl] = None, private: bool = False) -> QWebEngineView:
        """Create a new browser tab and load the given URL (or homepage)."""
        # _BrowserView (not plain QWebEngineView): reorders the link context
        # menu so "Open link in new tab" is the first row.
        view = _BrowserView()
        if private:
            profile = QWebEngineProfile(view)
            from dlmgr.adblock import AdBlockInterceptor
            private_adblock = AdBlockInterceptor()
            private_adblock.set_enabled(self.config.browser.adblock_enabled)
            private_adblock.set_allowed_sites(set(self.config.browser.adblock_disabled_sites))
            profile.setUrlRequestInterceptor(private_adblock)
            profile._deepflux_adblock = private_adblock
            profile.downloadRequested.connect(self._on_browser_download_requested)
        else:
            profile = self.browser_profile
        page = _BrowserPage(profile, view)
        # Chromium's first composited frame paints the page background —
        # unset, that is white, which flashes on every load / tab switch
        # against the dark theme. Set the app background explicitly.
        page.setBackgroundColor(QColor("#080b12"))
        view.setPage(page)
        view.setProperty("deepflux_private", private)
        # QWebChannel: each persistent page gets the isolated application bridge.
        if not private:
            from PySide6.QtWebEngineCore import QWebEngineScript
            page.setWebChannel(self._web_channel, QWebEngineScript.ApplicationWorld)
        view.urlChanged.connect(self._browser_url_changed)
        view.titleChanged.connect(self._browser_title_changed)
        # Loading feedback in the tab title.
        view.loadStarted.connect(lambda v=view: self._browser_set_tab_loading(v, True))
        view.loadProgress.connect(self._browser_load_progress)
        view.loadFinished.connect(lambda ok, v=view: self._browser_load_finished(v, ok))
        page.renderProcessTerminated.connect(
            lambda status, code, v=view: self._browser_renderer_terminated(v, status, code))
        # The floating tab overlay never mutates page DOM/layout.
        # Show hovered link URL in the status bar (like a real browser).
        page.linkHovered.connect(
            lambda url: self._hover_label.setText(url if url else ""))
        # When the page requests a new window/tab, create one internally —
        # INHERIT the privacy flag: a target=_blank from a private tab used
        # to open a persistent-profile tab (history, cookies, restore, agent
        # channel), leaking the private session's outbound links.
        page.newTabRequested.connect(lambda u, p=private: self._browser_new_tab(url=u, private=p))
        # magnet: links clicked in a page → torrent engine (the page never
        # navigates to them; acceptNavigationRequest returns False).
        page.magnetRequested.connect(self._browser_magnet_clicked)
        # TLS certificate errors → user dialog (deferred accept/reject).
        page.certificateErrorRequested.connect(self._browser_cert_error)
        page.permissionRequested.connect(self._browser_permission_requested)
        # Short status messages from the page policy (blocked schemes etc.)
        page.statusMessage.connect(self._browser_status_message)
        # DOM fullscreen (YouTube ⛶): Chromium only emits the request — the
        # app must accept it and give the view the screen, otherwise the
        # player's fullscreen button silently does nothing.
        page.settings().setAttribute(QWebEngineSettings.FullScreenSupportEnabled, True)
        page.fullScreenRequested.connect(
            lambda req, v=view: self._browser_fullscreen_requested(v, req))
        load_url = url if url and not url.isEmpty() else None
        if load_url is None and self.config.browser.homepage:
            load_url = QUrl(self.config.browser.homepage)
        idx = self.browser_tabs.addTab(view, "Private" if private else "New Tab")
        if load_url is not None:
            view.load(load_url)
        else:
            self._browser_show_start_page(view)
        self.browser_tabs.setCurrentIndex(idx)
        self.browser_view = view  # backward-compat reference
        self._schedule_browser_session_save()
        return view

    def _browser_fullscreen_requested(self, view: QWebEngineView, request) -> None:
        """Hand the whole screen to a web view (or take it back).

        The view leaves the tab widget and becomes its own fullscreen
        top-level window; tab bookkeeping handlers all tolerate
        indexOf(view) == -1 while it's detached."""
        request.accept()
        if request.toggleOn():
            idx = self.browser_tabs.indexOf(view)
            if idx < 0 or self._browser_fs_state is not None:
                return  # one fullscreen view at a time
            self._browser_fs_state = (view, idx,
                                      self.browser_tabs.tabText(idx),
                                      self.browser_tabs.tabToolTip(idx))
            view.setParent(None)  # drop out of the tab widget → own window
            view.installEventFilter(self)  # reroute window-close → exit fullscreen
            view.showFullScreen()
            # Chromium doesn't map ESC to exit-fullscreen here; do it ourselves.
            esc = QShortcut(QKeySequence("Esc"), view)
            esc.setContext(Qt.WidgetShortcut)
            esc.activated.connect(
                lambda v=view: v.page().triggerAction(QWebEnginePage.ExitFullScreen))
            self._browser_fs_esc = esc
        else:
            state, self._browser_fs_state = self._browser_fs_state, None
            view.removeEventFilter(self)
            if self._browser_fs_esc is not None:
                self._browser_fs_esc.deleteLater()
                self._browser_fs_esc = None
            if state is not None and state[0] is view:
                _v, idx, text, tip = state
                ins = min(idx, self.browser_tabs.count())
                self.browser_tabs.insertTab(ins, view, text)
                self.browser_tabs.setTabToolTip(ins, tip)
                self.browser_tabs.setCurrentIndex(ins)
                self._rebuild_browser_tab_strip()

    def _browser_close_tab(self, idx: int) -> None:
        """Close a browser tab. Keep at least one tab open."""
        if self.browser_tabs.count() <= 1:
            # Don't close the last tab — reload homepage instead.
            self._browser_go_home()
            return
        w = self.browser_tabs.widget(idx)
        self.browser_tabs.removeTab(idx)
        if w:
            w.deleteLater()
        self._rebuild_browser_tab_strip()
        self._schedule_browser_session_save()

    @staticmethod
    def _browser_origin(url: str) -> str:
        from urllib.parse import urlsplit
        try:
            parsed = urlsplit(url)
            port = f":{parsed.port}" if parsed.port else ""
        except ValueError:
            return ""
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            return ""
        return f"{parsed.scheme}://{parsed.hostname.lower()}{port}"

    def _browser_agent_content_allowed(self, url: str) -> bool:
        if self._current_browser_view().property("deepflux_private"):
            return False
        origin = self._browser_origin(url)
        if not origin:
            return url.startswith(f"{_DEEPFLUX_SCHEME}://")
        policy = self.config.browser.agent_content_permissions.get(origin, "ask")
        if policy == "allow":
            return True
        if policy == "deny":
            return False
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle(tr('Share Page with Agent'))
        box.setText(
            "Allow the Agent to read the rendered text and links from this page?\n\n"
            f"Origin: {origin}\n\n"
            "The content will be sent to your configured LLM provider."
        )
        box.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
        box.setDefaultButton(QMessageBox.StandardButton.No)
        remember = QCheckBox(tr('Remember this choice for this origin'))
        box.setCheckBox(remember)
        allowed = box.exec() == QMessageBox.StandardButton.Yes
        if remember.isChecked():
            self.config.browser.agent_content_permissions[origin] = "allow" if allowed else "deny"
            self._save_config()
        return allowed

    def _confirm_browser_action(
        self,
        action: str,
        url: str,
        title: str = "",
        source_url: str = "",
    ) -> bool:
        source_url = source_url or self._current_browser_view().url().toString()
        labels = {
            "download": "start this download",
            "play": "play this stream",
            "magnet": "add this magnet",
            "torrent": "add this torrent",
        }
        detail = f"Source page:\n{source_url or '(unknown)'}\n\nTarget:\n{url}"
        if title:
            detail += f"\n\nName:\n{title}"
        answer = QMessageBox.warning(
            self,
            tr('Browser Action'),
            f"Allow this page to {labels.get(action, action)}?\n\n{detail}",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return answer == QMessageBox.StandardButton.Yes

    def _browser_magnet_clicked(self, uri: str) -> None:
        """A magnet: link was clicked in a web page — add it to the engine."""
        if not self._confirm_browser_action("magnet", uri):
            self._browser_status_message("Magnet action canceled")
            return
        try:
            result = self.tools.call("add_magnet", {
                "uri": uri,
                "save_path": self.config.default_save_path,
                "category": "Other",
            })
            self._append_event(f"🧲 Magnet added from browser: {uri[:80]}")
            if not result.get("success"):
                self._append_error(f"Magnet failed: {result.get('error', 'unknown')}")
        except Exception as exc:
            logger.warning("Browser magnet click failed: %s", exc)
            self._append_error(f"Failed to add magnet: {exc}")

    def _browser_permission_requested(self, permission) -> None:
        from PySide6.QtWebEngineCore import QWebEnginePermission

        kind = permission.permissionType()
        sensitive = {
            QWebEnginePermission.PermissionType.MediaAudioCapture,
            QWebEnginePermission.PermissionType.MediaVideoCapture,
            QWebEnginePermission.PermissionType.MediaAudioVideoCapture,
            QWebEnginePermission.PermissionType.DesktopAudioVideoCapture,
            QWebEnginePermission.PermissionType.DesktopVideoCapture,
            QWebEnginePermission.PermissionType.MouseLock,
            QWebEnginePermission.PermissionType.Unsupported,
        }
        if kind in sensitive:
            permission.deny()
            return
        origin = permission.origin().toString()
        answer = QMessageBox.question(
            self,
            tr('Browser Permission'),
            f"Origin:\n{origin or '(unknown)'}\n\n"
            f"Allow access to {kind.name}?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer == QMessageBox.StandardButton.Yes:
            permission.grant()
        else:
            permission.deny()

    def _browser_cert_error(self, error) -> None:
        """Show a dialog for an overridable TLS certificate error."""
        try:
            host = error.url().host() or error.url().toString()
            desc = error.description() or "The site's certificate is invalid."
            r = QMessageBox.warning(
                self, tr('Certificate Error'),
                f"Secure connection to {host} failed:\n\n{desc}\n\n"
                "Proceed anyway? (not recommended)",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No)
            if r == QMessageBox.StandardButton.Yes:
                error.acceptCertificate()
            else:
                error.rejectCertificate()
        except Exception:
            # If anything goes wrong, reject to stay safe.
            try:
                error.rejectCertificate()
            except Exception:
                pass
        finally:
            page = self.sender()
            if page is not None and error in getattr(page, "_pending_cert_errors", []):
                page._pending_cert_errors.remove(error)

    def _browser_status_message(self, msg: str) -> None:
        """Show a short browser-engine status message (blocked schemes,
        magnet handoff, TLS notices) in the browser status bar."""
        if msg:
            self._hover_label.setText(msg)

    def _rebuild_browser_tab_strip(self) -> None:
        """Rebuild the tab chips — one per open browser tab."""
        layout = self._tab_strip_layout
        while layout.count():
            item = layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        current = self.browser_tabs.currentIndex()
        for i in range(self.browser_tabs.count()):
            chip = QWidget()
            chip.setAttribute(Qt.WA_StyledBackground)
            # Auto-fit (owner report 2026-11-07): the strip's chips must
            # SHARE the available width — never grow the window. The chip
            # caps at _BROWSER_TAB_MAX_WIDTH and shrinks freely (the title
            # label is an _ElideLabel whose minimum is zero), so any number
            # of tabs fits the space the strip already has.
            chip.setMaximumWidth(_BROWSER_TAB_MAX_WIDTH)
            is_active = i == current
            chip.setStyleSheet(
                f"background: {'#1a2a4a' if is_active else '#080b12'};"
                f" border: 1px solid {'#2a7abf' if is_active else '#1a2a4a'};"
                " border-radius: 3px;")
            cl = QHBoxLayout(chip)
            cl.setContentsMargins(6, 1, 2, 1)
            cl.setSpacing(2)
            lbl = _ElideLabel(self.browser_tabs.tabText(i))
            lbl.setToolTip(self.browser_tabs.tabToolTip(i))
            lbl.setStyleSheet(scale_qss(
                f"background: transparent; color: {'#2a7abf' if is_active else '#8a9ab0'}; font-size: 17px;"))
            lbl.setCursor(Qt.PointingHandCursor)
            lbl.mousePressEvent = lambda _e, idx=i: self.browser_tabs.setCurrentIndex(idx)
            cl.addWidget(lbl)
            if self.browser_tabs.count() > 1:
                x = QPushButton(tr('×'))
                x.setFixedSize(20, 20)
                x.setAttribute(Qt.WA_StyledBackground)
                # Visible-by-default white × (owner report 2026-11-07: the
                # old tiny dark-red × was barely visible); turns red on
                # hover for the destructive affordance. Pure-white literal
                # per the text-theme contract (scale_qss rewrites it).
                x.setStyleSheet(scale_qss(
                    "QPushButton { background: transparent; color: #ffffff;"
                    " border: 1px solid transparent; border-radius: 4px;"
                    " font-size: 19px; font-weight: 700; padding: 0px; }"
                    "QPushButton:hover { color: #ff5555;"
                    " background: #3a1a2a; border: 1px solid #ff5555; }"))
                x.clicked.connect(lambda _c, idx=i: self._browser_close_tab(idx))
                cl.addWidget(x)
            layout.addWidget(chip)
        layout.addStretch()

    def _schedule_browser_session_save(self) -> None:
        if hasattr(self, "_browser_session_timer"):
            self._browser_session_timer.start()

    def _persist_browser_session(self) -> None:
        if getattr(self, "_skip_config_save", False):
            return
        urls = []
        active_persistent = 0
        current = self.browser_tabs.currentIndex()
        for index in range(self.browser_tabs.count()):
            view = self.browser_tabs.widget(index)
            if not isinstance(view, QWebEngineView) or view.property("deepflux_private"):
                continue
            url = view.url().toString()
            if view.url().scheme().lower() not in ("http", "https"):
                continue
            if index == current:
                active_persistent = len(urls)
            urls.append(url)
        self.config.browser.open_tabs = urls[:20]
        self.config.browser.active_tab = min(active_persistent, max(0, len(urls) - 1))
        self.config.to_file(self.config_path)

    def _browser_tab_changed(self, idx: int) -> None:
        """When the active tab changes, update the URL bar and back-compat ref."""
        if idx < 0:
            return
        w = self.browser_tabs.widget(idx)
        if isinstance(w, QWebEngineView):
            self.browser_view = w
            self.browser_url_bar.setText(self._display_url(w.url().toString()))
            self.browser_zoom_label.setText(f"{round(w.zoomFactor() * 100)}%")
            self._rebuild_browser_tab_strip()
            self._browser_update_nav_buttons()
            self._schedule_browser_session_save()

    def _browser_title_changed(self, title: str) -> None:
        """Update the tab title when the page title changes."""
        view = self.sender()
        if not isinstance(view, QWebEngineView):
            return
        idx = self.browser_tabs.indexOf(view)
        if idx >= 0:
            prefix = "Private — " if view.property("deepflux_private") else ""
            display = prefix + (title or "New Tab")
            self.browser_tabs.setTabText(idx, display[:32])
            self.browser_tabs.setTabToolTip(idx, display)
            self._rebuild_browser_tab_strip()

    def _browser_load_progress(self, progress: int) -> None:
        view = self.sender()
        if view is not self._current_browser_view():
            return
        self.browser_progress.setValue(progress)
        self.browser_progress.setVisible(progress < 100)

    def _browser_load_finished(self, view: QWebEngineView, ok: bool) -> None:
        self._browser_set_tab_loading(view, False)
        if ok and self.config.browser.history_enabled and not view.property("deepflux_private"):
            self._browser_history.record(view.url().toString(), view.title())
            # Resetting the completer model mid-typing yanks the popup
            # (and its selection) out from under the user; the next
            # keystroke refreshes it with the real prefix anyway.
            if not self._url_bar_editing():
                self._browser_update_history_suggestions("")
        if view is self._current_browser_view():
            self.browser_progress.hide()
            self._browser_update_nav_buttons()
            if not ok and view.url().scheme() in ("http", "https"):
                self._browser_status_message(
                    f"Page failed to load: {view.url().toString()} — check the connection and retry.")

    def _browser_renderer_terminated(self, view: QWebEngineView, status, code: int) -> None:
        if self.browser_tabs.indexOf(view) < 0:
            return
        answer = QMessageBox.warning(
            self,
            tr('Browser Renderer Stopped'),
            f"The page renderer stopped ({status}, code {code}). Reload this tab?",
            QMessageBox.StandardButton.Retry | QMessageBox.StandardButton.Close,
            QMessageBox.StandardButton.Retry,
        )
        if answer == QMessageBox.StandardButton.Retry:
            view.reload()
        else:
            self._browser_close_tab(self.browser_tabs.indexOf(view))

    def _browser_update_nav_buttons(self) -> None:
        try:
            history = self._current_browser_view().history()
            self.browser_back_btn.setEnabled(history.canGoBack())
            self.browser_fwd_btn.setEnabled(history.canGoForward())
        except Exception:
            self.browser_back_btn.setEnabled(False)
            self.browser_fwd_btn.setEnabled(False)

    def _browser_set_tab_loading(self, view: QWebEngineView, loading: bool) -> None:
        idx = self.browser_tabs.indexOf(view)
        if idx < 0:
            return
        if loading:
            self.browser_tabs.setTabText(idx, tr('Loading…'))
        elif self.browser_tabs.tabText(idx) == "Loading…":
            title = view.title() or "New Tab"
            self.browser_tabs.setTabText(idx, title[:25])
            self.browser_tabs.setTabToolTip(idx, title)
        self._rebuild_browser_tab_strip()

    def _browser_update_history_suggestions(self, text: str) -> None:
        if not self.config.browser.history_enabled:
            self._browser_history_model.setStringList([])
            return
        urls = [entry["url"] for entry in self._browser_history.suggestions(text, 20)]
        self._browser_history_model.setStringList(urls)

    def _browser_navigate(self) -> None:
        """Navigate to the URL in the browser address bar."""
        text = self.browser_url_bar.text().strip()
        if not text:
            return
        try:
            target = normalize_browser_target(text, self.config.browser.search_engine)
        except ValueError as exc:
            self._browser_status_message(str(exc))
            return
        # Submitted: the bar may follow the page's URL again (redirects,
        # the search-engine URL a query resolves to, ...).
        self.browser_url_bar.setModified(False)
        self._current_browser_view().load(QUrl(target))

    def _url_bar_editing(self) -> bool:
        """True while the user is typing in the address bar (focused, with
        edits not yet submitted). Page URL changes must not clobber that
        text — a redirect, hash change or SPA pushState in the current tab
        used to replace what the user was typing mid-word."""
        bar = self.browser_url_bar
        return bar.hasFocus() and bar.isModified()

    def _browser_reset_url_bar(self) -> None:
        """Show the current tab's URL in the address bar, dropping any
        unsubmitted edits (Esc in the bar; also clears the modified flag)."""
        view = self._current_browser_view() if self.browser_tabs.count() else None
        self.browser_url_bar.setText(self._display_url(view.url().toString()) if view else "")
        self.browser_url_bar.selectAll()

    @staticmethod
    def _display_url(url_str: str) -> str:
        """Address-bar text for a page URL — blank for internal pages
        (deepflux://, about:blank, or data: URLs)."""
        if not url_str or url_str in ("about:blank",):
            return ""
        if url_str.startswith(("data:", f"{_DEEPFLUX_SCHEME}://")):
            return ""
        return url_str

    def _browser_url_changed(self, url) -> None:
        """Update the address bar when the page URL changes (current tab only)."""
        # Only update if the signal came from the active tab.
        view = self.sender()
        if isinstance(view, QWebEngineView):
            idx = self.browser_tabs.indexOf(view)
            if not view.property("deepflux_private"):
                origin = self._browser_origin(url.toString())
                factor = max(0.5, min(3.0, float(self.config.browser.zoom_by_origin.get(origin, 1.0))))
                # Only apply when it actually differs — setZoomFactor forces a
                # full re-render pass, and YouTube's SPA pushState fires
                # urlChanged repeatedly during playback.
                if abs(view.zoomFactor() - factor) > 0.001:
                    view.setZoomFactor(factor)
            if idx == self.browser_tabs.currentIndex():
                if not self._url_bar_editing():
                    self.browser_url_bar.setText(self._display_url(url.toString()))
                self.browser_zoom_label.setText(f"{round(view.zoomFactor() * 100)}%")
            self._schedule_browser_session_save()

    def _browser_go_home(self) -> None:
        """Navigate to the configured homepage (or the built-in start page)."""
        if self.config.browser.homepage:
            self._current_browser_view().load(QUrl(self.config.browser.homepage))
        else:
            self._browser_show_start_page(self._current_browser_view())

    def _browser_show_start_page(self, view) -> None:
        """Render the built-in start page: DeepFlux logo centered on black,
        no network load. Served via the deepflux:// scheme so the page has
        a real, addressable origin (no about:blank / data: URL hacks)."""
        html = self._start_page_html()
        self._deepflux_handler.set_start_page_html(html)
        view.setUrl(QUrl(f"{_DEEPFLUX_SCHEME}://start/"))

    def _start_page_html(self) -> str:
        """Start page HTML with the logo embedded as a data URI (cached)."""
        cached = getattr(self, "_start_page_cache", None)
        if cached:
            return cached
        img_tag = ""
        logo_path = self._resolve_watermark_path()
        if logo_path:
            import base64
            try:
                with open(logo_path, "rb") as f:
                    data = base64.b64encode(f.read()).decode("ascii")
                img_tag = (f'<img id="df-logo" src="data:image/png;base64,{data}" alt="DeepFlux" '
                           f'style="max-width:60%; max-height:60vh;">')
            except OSError:
                pass
        # Static logo (rotation removed). Clock badge mirrors the extension's
        # status badge styling (dlmgr/browser_extension.py createStatusBadge).
        # scale_qss: font-size + the themeable clock text follow the app-wide
        # font scale / text color theme like every other surface.
        html = scale_qss(
            "<html><head><title>DeepFlux</title>"
            "<meta http-equiv='Content-Security-Policy' content=\"default-src 'none'; img-src data:; style-src 'unsafe-inline'; script-src 'unsafe-inline'\">"
            "<style>"
            "#df-clock { position:fixed; top:10px; left:10px; "
            "background:linear-gradient(135deg, #011d3e, #001431); color:#ffffff; "
            "border: 1px solid #2a7abf; border-radius:5px; padding:4px 7px; "
            "font-family:'Segoe UI', Arial, sans-serif; font-size:11px; font-weight:600; "
            "box-shadow:0 2px 6px rgba(42, 122, 191, 0.3); user-select:none; "
            "display:flex; align-items:center; gap:4px; }"
            "#df-clock .dot { display:inline-block; width:5px; height:5px; "
            "border-radius:50%; flex-shrink:0; background:#2a7abf; "
            "box-shadow:0 0 3px #2a7abf; }"
            "</style></head>"
            "<body style='background:#000; margin:0; height:100vh; display:flex; "
            "align-items:center; justify-content:center; overflow:hidden;'>"
            "<div id='df-clock'><span class='dot'></span><span id='df-clock-text'></span></div>"
            f"{img_tag}"
            "<script>"
            "(function(){"
            "var el=document.getElementById('df-clock-text');"
            "function tick(){el.textContent=new Date().toLocaleTimeString();}"
            "tick();setInterval(tick,1000);"
            "})();"
            "</script></body></html>"
        )
        self._start_page_cache = html
        return html

    def _browser_add_bookmark(self) -> None:
        """Bookmark the current page."""
        url = self.browser_url_bar.text().strip()
        if not url:
            return
        # Derive a title from the current page title or the URL.
        title = self._current_browser_view().title() or url
        # Check if already bookmarked.
        for b in self.config.browser.bookmarks:
            if b.url == url:
                QMessageBox.information(self, tr('Bookmark'), tr('This page is already bookmarked.'))
                return
        from config import Bookmark
        self.config.browser.bookmarks.append(Bookmark(title=title, url=url))
        self._save_config()
        self._rebuild_bookmarks_bar()

    def _browser_open_bookmark(self, url: str) -> None:
        """Open a bookmarked URL in the current tab."""
        self._current_browser_view().load(QUrl(url))

    def _browser_open_internal(self, url_str: str) -> None:
        """Open a URL in the internal browser (new tab) and switch to it.

        Used by agent chat links and search result links."""
        if not url_str:
            return
        # Switch to the Web tab.
        self.main_tabs.setCurrentWidget(self._browser_tab)
        self._browser_new_tab(url=QUrl(url_str))

    def _on_adblock_blocked(self, _host: str) -> None:
        self._adblock_blocked_count += 1
        self.browser_adblock_btn.setToolTip(
            f"Ad blocking enabled — {self._adblock_blocked_count} request(s) blocked this session. "
            "Right-click for site exceptions.")

    def _browser_adblock_menu(self, position) -> None:
        host = self._current_browser_view().url().host().lower()
        if not host:
            return
        menu = QMenu(self.browser_adblock_btn)
        disabled = host in self.config.browser.adblock_disabled_sites
        action = menu.addAction(
            f"Enable blocking on {host}" if disabled else f"Disable blocking on {host}")
        chosen = menu.exec(self.browser_adblock_btn.mapToGlobal(position))
        if chosen is not action:
            return
        if disabled:
            self.config.browser.adblock_disabled_sites = [
                saved for saved in self.config.browser.adblock_disabled_sites if saved != host]
        else:
            self.config.browser.adblock_disabled_sites.append(host)
        self.adblock_interceptor.set_allowed_sites(set(self.config.browser.adblock_disabled_sites))
        self._save_config()
        self._current_browser_view().reload()

    def _toggle_adblock(self) -> None:
        """Toggle ad-blocking on/off."""
        enabled = self.browser_adblock_btn.isChecked()
        self.adblock_interceptor.set_enabled(enabled)
        self.config.browser.adblock_enabled = enabled
        self._save_config()
        self._update_adblock_button_style()

    def _update_adblock_button_style(self) -> None:
        """Update the AdBlock button appearance based on its state."""
        if self.browser_adblock_btn.isChecked():
            self.browser_adblock_btn.setStyleSheet(
                scale_qss("QPushButton { background: #2a7abf; color: #ffffff; font-weight: 600; }")
            )
        else:
            self.browser_adblock_btn.setStyleSheet("")

    def _toggle_extension(self) -> None:
        """Toggle the video grabber extension on/off.

        When off, the extension script is removed from the profile so it
        no longer injects into new page loads. Existing pages need a
        reload to clear the already-injected script."""
        enabled = self.browser_extension_btn.isChecked()
        self.config.browser.extension_enabled = enabled
        self._save_config()
        if enabled:
            self.browser_profile.scripts().insert(self._extension_script)
        else:
            self.browser_profile.scripts().remove(self._extension_script)
        self._update_extension_button_style()
        # Reload all open tabs so the change takes effect immediately.
        for i in range(self.browser_tabs.count()):
            view = self.browser_tabs.widget(i)
            if isinstance(view, QWebEngineView):
                view.reload()

    def _update_extension_button_style(self) -> None:
        """Update the video grabber button appearance based on its state."""
        if self.browser_extension_btn.isChecked():
            self.browser_extension_btn.setStyleSheet(
                scale_qss("QPushButton { background: #2a7abf; color: #ffffff; font-weight: 600; }")
            )
        else:
            self.browser_extension_btn.setStyleSheet("")

    def _open_site_grabber(self) -> None:
        """Open (or re-raise) the Site Grabber: keyword search on a video
        site, results listed with thumbnails, selected items queued as
        HLS downloads in the download manager."""
        dialog = getattr(self, "_grabber_dialog", None)
        if dialog is not None:
            dialog.show()
            dialog.raise_()
            dialog.activateWindow()
            return
        from gui.grabber_dialog import SiteGrabberDialog
        dialog = SiteGrabberDialog(self.config, self._dl_engine, self)
        self._grabber_dialog = dialog
        dialog.show()

    def _browser_remove_bookmark(self, url: str) -> None:
        """Remove a bookmark."""
        self.config.browser.bookmarks = [b for b in self.config.browser.bookmarks if b.url != url]
        self._save_config()
        self._rebuild_bookmarks_bar()

    def _export_bookmarks(self) -> None:
        path, _ = QFileDialog.getSaveFileName(
            self, "Export Bookmarks", "DeepFlux Bookmarks.html", "HTML Files (*.html)")
        if not path:
            return
        import html
        rows = [
            f'<DT><A HREF="{html.escape(bookmark.url, quote=True)}">'
            f'{html.escape(bookmark.title or bookmark.url)}</A>'
            for bookmark in self.config.browser.bookmarks
        ]
        document = "\n".join([
            "<!DOCTYPE NETSCAPE-Bookmark-file-1>",
            '<META HTTP-EQUIV="Content-Type" CONTENT="text/html; charset=UTF-8">',
            "<TITLE>DeepFlux Bookmarks</TITLE>",
            "<H1>DeepFlux Bookmarks</H1>",
            "<DL><p>",
            *rows,
            "</DL><p>",
        ])
        try:
            with open(path, "w", encoding="utf-8") as file:
                file.write(document)
        except OSError as exc:
            QMessageBox.warning(self, tr('Export Bookmarks'), f"Could not export bookmarks:\n{exc}")

    def _show_browser_history(self) -> None:
        dialog = QDialog(self)
        dialog.setWindowTitle(tr('Browser History'))
        roomy(dialog)
        layout = QVBoxLayout(dialog)
        items = QListWidget()
        for entry in self._browser_history.suggestions("", 100):
            item = QListWidgetItem(f"{entry['title']}\n{entry['url']}")
            item.setData(Qt.UserRole, entry["url"])
            items.addItem(item)
        items.itemDoubleClicked.connect(
            lambda item: (self._browser_open_internal(item.data(Qt.UserRole)), dialog.accept()))
        layout.addWidget(items)
        clear = QPushButton(tr('Clear History'))
        clear.clicked.connect(lambda: (self._clear_browser_history(), dialog.accept()))
        layout.addWidget(clear)
        dialog.exec()

    def _browser_save_pdf(self) -> None:
        title = self._current_browser_view().title() or "page"
        safe = re.sub(r'[<>:"/\\|?*]+', "", title).strip() or "page"
        path, _ = QFileDialog.getSaveFileName(
            self, "Save Page as PDF", f"{safe}.pdf", "PDF Files (*.pdf)")
        if not path:
            return
        self._current_browser_view().page().printToPdf(path)
        self._browser_status_message(f"Saving page to {path}")

    def _import_bookmarks(self) -> None:
        """Import bookmarks from another browser (File menu + Browser Settings)."""
        from gui.settings_dialog import BookmarkImportDialog
        from dlmgr.bookmarks_import import merge_bookmarks

        dialog = BookmarkImportDialog(self)
        if dialog.exec() == QDialog.Accepted and dialog.imported:
            added, updated = merge_bookmarks(self.config.browser.bookmarks, dialog.imported)
            self._save_config()
            self._rebuild_bookmarks_bar()
            QMessageBox.information(
                self,
                tr('Import Bookmarks'),
                f"Imported {added} new bookmark(s); organized {updated} existing one(s) into folders.",
            )

    def _rebuild_bookmarks_bar(self) -> None:
        """Rebuild the Bookmarks button popup from config.

        Import/Export lead (the button always does something, even with an
        empty bookmark list), then the folder tree: folders become submenus,
        plain bookmarks are actions that open the URL. The menu is never
        disabled — an exec() on a disabled QMenu silently does nothing,
        which is why the button could look dead (3.5.6 fix).
        """
        menu = self._bookmarks_menu
        menu.clear()
        menu.bookmark_urls = {}
        menu.folder_paths = {}

        import_action = QAction(tr('Import Bookmarks...'), self)
        import_action.triggered.connect(self._import_bookmarks)
        menu.addAction(import_action)
        export_action = QAction(tr('Export Bookmarks...'), self)
        export_action.triggered.connect(self._export_bookmarks)
        menu.addAction(export_action)

        if not self.config.browser.bookmarks:
            empty = QAction(tr('(no bookmarks yet — import some)'), self)
            empty.setEnabled(False)
            menu.addAction(empty)
            return

        menu.addSeparator()

        # Build the folder tree: node = {"folders": {name: node}, "items": [Bookmark]}.
        tree: dict = {"folders": {}, "items": []}
        entries: list = []
        seen_folders: set = set()
        for b in self.config.browser.bookmarks:
            if not b.folder:
                entries.append(("bm", b))
                continue
            node = tree
            for part in b.folder.split("/"):
                node = node["folders"].setdefault(part, {"folders": {}, "items": []})
            node["items"].append(b)
            top = b.folder.split("/")[0]
            if top not in seen_folders:
                seen_folders.add(top)
                entries.append(("folder", top, tree["folders"][top]))

        for entry in entries:
            if entry[0] == "bm":
                b = entry[1]
                action = menu.addAction(b.title[:40] or b.url)
                action.setToolTip(b.url)
                menu.bookmark_urls[action] = b.url  # right-click → remove
                action.triggered.connect(lambda _c, u=b.url: self._browser_open_bookmark(u))
            else:
                name, node = entry[1], entry[2]
                submenu = _BookmarksPopup(name, menu)
                menu.addMenu(submenu)
                menu.folder_paths[submenu.menuAction()] = name  # right-click → remove
                self._fill_bookmark_menu(submenu, node, prefix=name)

    def _fill_bookmark_menu(self, menu: _BookmarksPopup, node: dict,
                            prefix: str = "") -> None:
        """Fill a folder menu with subfolder submenus and bookmark rows.
        `prefix` is the menu's own folder path, so nested subfolders
        register their FULL path ("News/Tech") for right-click removal."""
        for name, sub in node["folders"].items():
            path = f"{prefix}/{name}" if prefix else name
            submenu = _BookmarksPopup(name, menu)
            menu.addMenu(submenu)
            menu.folder_paths[submenu.menuAction()] = path  # right-click → remove
            self._fill_bookmark_menu(submenu, sub, prefix=path)
        for b in node["items"]:
            self._add_bookmark_menu_item(menu, b)

    def _add_bookmark_menu_item(self, menu: QMenu, b) -> None:
        """Add a bookmark row (open + remove) to a folder menu.

        QMenu swallows right-clicks on plain actions, so each row is a
        QWidgetAction: a title button that opens the URL and a small x
        button that removes the bookmark — same capabilities as the bar.
        """
        row = QWidget()
        row.setStyleSheet("background: transparent;")
        lay = QHBoxLayout(row)
        lay.setContentsMargins(6, 0, 4, 0)
        lay.setSpacing(2)

        title = b.title[:40] or b.url
        open_btn = QPushButton(title)
        open_btn.setFlat(True)
        open_btn.setToolTip(b.url)
        open_btn.setStyleSheet("text-align: left; border: none; padding: 4px;")
        open_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        open_btn.clicked.connect(
            lambda checked, u=b.url, m=menu: (m.close(), self._browser_open_bookmark(u))
        )
        lay.addWidget(open_btn, 1)

        # Right-click anywhere on the row opens the same remove menu (context
        # events propagate from the NoContextMenu buttons up to the row).
        row.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        row.customContextMenuRequested.connect(
            lambda pos, u=b.url, w=row: self._bookmark_context_menu(u, w.mapToGlobal(pos))
        )

        remove_btn = QToolButton()
        remove_btn.setText(tr('✕'))
        remove_btn.setToolTip(tr('Remove bookmark'))
        remove_btn.setFixedSize(20, 20)
        remove_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        remove_btn.clicked.connect(
            lambda checked, u=b.url, m=menu: (m.close(), self._browser_remove_bookmark(u))
        )
        lay.addWidget(remove_btn)

        action = QWidgetAction(menu)
        action.setDefaultWidget(row)
        menu.addAction(action)

    def _bookmark_folder_context_menu(self, folder: str, global_pos) -> None:
        """Right-click menu for a FOLDER submenu title: remove the whole
        folder and every bookmark under it. Non-blocking popup(), like
        _bookmark_context_menu."""
        menu = QMenu(self)
        menu.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        remove_action = menu.addAction(
            tr("Remove folder '{name}' and its bookmarks").format(name=folder))

        def _remove() -> None:
            prefix = folder + "/"
            self.config.browser.bookmarks = [
                b for b in self.config.browser.bookmarks
                if b.folder != folder and not b.folder.startswith(prefix)
            ]
            self._save_config()
            # No close(): the popup rebuilds IN PLACE (the folder submenu
            # disappears from the open menu).
            self._rebuild_bookmarks_bar()

        remove_action.triggered.connect(_remove)
        menu.popup(global_pos)

    def _bookmark_context_menu(self, url: str, global_pos) -> None:
        """Right-click menu for a bookmark (top-level popup actions and
        folder rows both land here): remove it. Non-blocking popup() — this
        runs inside the bookmarks popup's own mouse-press dispatch, and a
        nested exec() there can wedge the menu's event loop."""
        menu = QMenu(self)
        menu.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        remove_action = menu.addAction(tr('Remove bookmark'))

        def _remove() -> None:
            # No close(): the bookmarks popup rebuilds IN PLACE (the entry
            # disappears from the open menu) — QMenu handles dynamic
            # action changes while shown.
            self._browser_remove_bookmark(url)

        remove_action.triggered.connect(_remove)
        menu.popup(global_pos)

    def _save_config(self) -> None:
        """Save the current config to disk."""
        try:
            self.config.to_file(self.config_path)
        except Exception as exc:
            logger.warning("Failed to save config: %s", exc)

    # ------------------------------------------------------------------
    # Jackett auto-start + source sync (startup, then hourly)
    # ------------------------------------------------------------------

    def _start_jackett_sync(self, force: bool = False) -> None:
        """Kick off the background Jackett check (no-op while one is running).

        force=True bypasses the daily gate — used when the user just saved
        Jackett settings and expects the sources list to refresh now."""
        if self._jackett_sync_thread and self._jackett_sync_thread.is_alive():
            return
        self._jackett_sync_thread = threading.Thread(
            target=self._jackett_sync_worker, args=(force,), daemon=True)
        self._jackett_sync_thread.start()

    def _jackett_sync_worker(self, force: bool = False) -> None:
        from infra import jackett
        try:
            result = jackett.maybe_auto_sync(self.config, self.config_path, force=force)
        except Exception as exc:
            logger.debug("Jackett auto-sync failed: %s", exc, exc_info=True)
            return
        if result:
            self._agent_signals.event.emit({"type": "jackett_sync", **result})
        # Same lazy-start contract as Jackett itself: when FlareSolverr is
        # configured (our local instance) but down — e.g. after a reboot —
        # bring it up so Cloudflare-walled indexers work again. Cheap health
        # check when it's already running; a custom remote URL is never ours.
        try:
            from infra import flaresolverr
            # An install/update re-copies the bundled zip; delete it when the
            # extracted copy exists (the postinstall step is skipped under
            # /VERYSILENT self-updates, so this is the reliable cleanup point).
            flaresolverr.cleanup_bundled_zip()
            if (self.config.indexer.flare_solverr_url
                    and flaresolverr.find_executable() is not None
                    and not flaresolverr.is_running()
                    and flaresolverr.ensure_running(self.config)):
                self._agent_signals.event.emit({
                    "type": "flaresolverr",
                    "success": True,
                    "message": "FlareSolverr was not running — started it "
                               "(Cloudflare-protected indexers are unlocked).",
                })
        except Exception as exc:
            logger.debug("FlareSolverr auto-start check failed: %s", exc)

    # ------------------------------------------------------------------
    # yt-dlp freshness check (startup only — the probe itself is daily-gated)
    # ------------------------------------------------------------------

    def _ytdlp_update_worker(self) -> None:
        # check + (automatic mode) install: the config flag is the owner's
        # opt-in, ask mode is the default (infra/ytdlp_overlay.py).
        from dlmgr import ytdlp_update
        try:
            result = ytdlp_update.check_and_maybe_update(self.config, self.config_path)
        except Exception as exc:
            logger.debug("yt-dlp update check failed: %s", exc, exc_info=True)
            return
        if result:
            self._agent_signals.event.emit({"type": "ytdlp_update", **result})

    def _on_ytdlp_update_event(self, event: dict) -> None:
        """Outcome of the daily yt-dlp probe (worker → GUI thread). The
        version and error strings are network- or file-sourced: escape them
        before the chat document, like the sibling branches."""

        def _esc(value) -> str:
            return html.escape(str(value if value not in (None, "") else "?"), quote=True)

        latest = _esc(event.get("latest"))
        if event.get("updated"):
            self._append_event(tr("📼 YouTube downloader updated to yt-dlp {version} — "
                                  "restart DeepFlux to use it.").format(version=latest))
            return
        if event.get("update_error"):
            self._append_event(tr("📼 The YouTube downloader could not be updated to yt-dlp "
                                  "{version}: {error}").format(version=latest,
                                                               error=_esc(event.get("update_error"))))
            return
        if self._ytdlp_notice_shown or event.get("notice") is False:
            return
        self._ytdlp_notice_shown = True
        if event.get("can_update"):
            # <u>: chat anchors are styled as plain text, so the link needs
            # its own underline to read as one.
            self._append_event(
                tr("📼 YouTube downloader update available: yt-dlp {installed} → {version}.")
                .format(installed=_esc(event.get("installed")), version=latest)
                + " "
                + f'<a href="{_YTDLP_UPDATE_LINK}"><u>{tr("Update now")}</u></a>')
            return
        if event.get("frozen"):
            hint = ("YouTube downloads may fail part-way. "
                    "Update DeepFlux to pick up a newer bundled downloader.")
        else:
            hint = ("YouTube downloads may fail part-way. "
                    "Run: python -m pip install --upgrade yt-dlp")
        self._append_event(
            f"📼 YouTube downloader (yt-dlp {_esc(event.get('installed'))}) is outdated — "
            f"{latest} is available. {hint}")

    def _ytdlp_update_from_notice(self) -> None:
        """"Update now" in the Agent-tab notice: look the pinned release up
        off the GUI thread, then ask before anything is downloaded."""
        self._ytdlp_runner.check()

    def _on_ytdlp_found(self, info) -> None:
        from PySide6.QtCore import Qt
        from PySide6.QtGui import QCursor
        from PySide6.QtWidgets import QApplication, QMessageBox
        if info is None:
            QMessageBox.information(
                self, tr('YouTube downloader'),
                tr("The YouTube downloader is up to date — nothing newer has been "
                   "released for DeepFlux yet."))
            return
        if ask_to_install(self, info) and self._ytdlp_runner.install(info):
            self._ytdlp_wait_cursor = True
            QApplication.setOverrideCursor(QCursor(Qt.WaitCursor))

    def _on_ytdlp_update_failed(self, message: str) -> None:
        self._ytdlp_clear_wait_cursor()
        show_failed(self, message)

    def _on_ytdlp_update_installed(self, version: str) -> None:
        """A yt-dlp release is installed; offer the restart that activates it."""
        self._ytdlp_clear_wait_cursor()
        if show_installed(self, version):
            self._restart_app(skip_config_save=False)

    def _ytdlp_clear_wait_cursor(self) -> None:
        if getattr(self, "_ytdlp_wait_cursor", False):
            self._ytdlp_wait_cursor = False
            from PySide6.QtWidgets import QApplication
            QApplication.restoreOverrideCursor()

    def _gpu_preference_worker(self) -> None:
        """Apply the per-exe GPU preference (Settings → Browser; default
        "integrated" since 7.6), AFTER the startup allocation storm
        settles (see __init__)."""
        try:
            time.sleep(15)
            if sys.platform == "win32":
                from infra.gpu_preference import apply_gpu_preference
                apply_gpu_preference(self.config.browser.gpu_preference)
        except Exception:
            logger.debug("GPU preference application skipped", exc_info=True)

    def _local_model_worker(self) -> None:
        """Lazy-start the bundled llama.cpp server for the "local" provider
        (same contract as Jackett/FlareSolverr auto-start) and surface a
        notice when the selected model isn't installed."""
        from infra import local_model
        if self.config.llm.provider != "local":
            return
        try:
            local_model.reap_orphan()
            entry = local_model.entry_by_id(self.config.llm.model)
            if not ((entry and local_model.is_installed(entry))
                    or local_model.installed_models()):
                self._agent_signals.event.emit({
                    "type": "local_model", "success": False,
                    "message": "Local AI is selected but no model is installed "
                               "yet — download one in Settings → AI & API Keys "
                               "→ AI Agent Key….",
                })
                return
            was_down = not local_model.is_running()
            if local_model.ensure_running(self.config) and was_down:
                self._agent_signals.event.emit({
                    "type": "local_model", "success": True,
                    "message": "Local AI server was not running — started it.",
                })
            elif was_down and local_model.server_manually_off():
                self._agent_signals.event.emit({
                    "type": "local_model", "success": False,
                    "message": "The local AI server is turned OFF — turn it "
                               "back on in Settings → AI & API Keys → "
                               "AI Agent Key….",
                })
        except Exception as exc:
            logger.debug("local model startup check failed: %s", exc)

    # ------------------------------------------------------------------
    # In-app auto-update (Windows frozen builds; see infra/updater.py)
    # ------------------------------------------------------------------

    def _update_check_worker(self, force: bool) -> None:
        from infra import updater
        if self._update_check_running:
            if force:
                # A manual click during the startup probe used to return
                # SILENTLY — no dialog at all (2026-11-09 review).
                self._update_signals.status.emit(
                    "An update check is already running — one moment.")
            return
        self._update_check_running = True
        try:
            try:
                info = updater.maybe_check_update(self.config, self.config_path,
                                                  force=force)
            except Exception as exc:
                logger.debug("update check failed: %s", exc, exc_info=True)
                if force:
                    self._update_signals.status.emit(
                        f"Update check failed: {exc}")
                return
            if info is None:
                if force:
                    if updater.updates_supported():
                        from config import APP_VERSION
                        self._update_signals.status.emit(
                            f"You're up to date — DeepFlux {APP_VERSION} "
                            f"is the newest version.")
                    else:
                        self._update_signals.status.emit(
                            "Automatic updates are only available in the "
                            "installed Windows build. New versions are at "
                            "deepflux.space.")
                return
            if force:
                # A manual check re-offers even a skipped/already-prompted
                # version — the user asked.
                self._update_force_prompt = True
            self._update_signals.found.emit(info)
        finally:
            self._update_check_running = False

    def _check_for_updates_manually(self) -> None:
        """Help → Check for Updates…: a forced probe that also reports the
        'up to date' / 'unsupported build' outcomes the silent startup
        check never shows."""
        threading.Thread(target=self._update_check_worker, daemon=True,
                         kwargs={"force": True}, name="update-check").start()

    def _on_update_check_status(self, message: str) -> None:
        from PySide6.QtWidgets import QMessageBox
        QMessageBox.information(self, tr('DeepFlux updates'), message)

    def _on_update_found(self, info) -> None:
        from config import APP_VERSION
        if self._update_notice_shown and not self._update_force_prompt:
            return
        self._update_force_prompt = False
        self._update_notice_shown = True
        self._push_event("⟳", f"Update available: {info.version}")
        dialog = UpdateDialog(self, info, APP_VERSION)
        result = dialog.exec()
        if result == RESULT_UPDATE_NOW:
            self._start_update_download(info)
        elif result == RESULT_SKIP:
            self.config.updater.skip_version = info.version
            try:
                self.config.to_file(self.config_path)
            except Exception as exc:
                logger.warning("Could not persist skipped version: %s", exc)

    def _start_update_download(self, info) -> None:
        self._pending_update = info
        progress = UpdateProgressDialog(self, info, self._update_signals)
        progress.exec()

    def _on_update_downloaded(self, path) -> None:
        info = self._pending_update
        self._pending_update = None
        if info is None or not path:
            # None path = cancelled (the X-close also cancels since
            # 2026-11-09) — no install prompt may appear after the user
            # dismissed the dialog.
            return
        self._confirm_and_apply(info, path)

    def _on_update_download_failed(self, message: str) -> None:
        self._pending_update = None
        if "cancel" in (message or "").lower():
            return  # the user pressed Cancel — not an error to report
        from PySide6.QtWidgets import QMessageBox
        QMessageBox.warning(
            self, tr('Update download failed'),
            f"The update could not be downloaded:\n{message}\n\n"
            "A partially downloaded file is kept and resumed if you try "
            "again. You can also download the setup file from "
            "deepflux.space at any time.")

    def _confirm_and_apply(self, info, path) -> None:
        """Last stop before the helper takes over: verify the environment,
        spell out what will happen, then hand shutdown to the helper."""
        from PySide6.QtWidgets import QMessageBox
        from infra import updater
        if path is None or not updater.verify_file(path, info):
            QMessageBox.warning(self, tr('Update'),
                                "The downloaded file did not pass the "
                                "integrity check. Please try again.")
            return
        others = updater.other_instances_running()
        if others:
            QMessageBox.warning(
                self, tr('Update'),
                f"{others} other DeepFlux window(s) are open. Close them "
                f"first — the update replaces the program files while it "
                f"runs.")
            return
        if not updater.install_dir_writable():
            # Machine-wide install (the installer's elevation dialog was
            # used) or an unwritable dir: degrade to a manual run.
            QMessageBox.information(
                self, tr('Update downloaded'),
                f"The new version was downloaded to:\n{path}\n\n"
                "This install needs the setup file to be run by hand — "
                "close DeepFlux and double-click it when convenient.")
            return
        try:
            active = sum(
                1 for t in self.engine.list_torrents()
                if t.get("state") == "downloading" and not t.get("paused")
            ) + sum(
                1 for j in self._dl_engine.list_jobs()
                if j.status.value in ("downloading", "queued")
            )
        except Exception:
            active = 0
        transfers = (f"{active} active transfer(s) will pause and resume "
                     f"automatically.\n" if active else "")
        reply = QMessageBox.question(
            self, f"Install DeepFlux {info.version}?",
            f"DeepFlux will close, install version {info.version} and "
            f"restart.\n{transfers}Your sources, API keys and settings are "
            f"kept.\n\nContinue?",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.Yes,
        )
        if reply != QMessageBox.Yes:
            return
        try:
            updater.apply_update(path)
        except Exception as exc:
            QMessageBox.critical(
                self, tr('Update'),
                f"The update could not be started: {exc}\n"
                f"The setup file is at:\n{path}")
            return
        # The helper waits for our exit — shut down through the normal
        # close path (resume data, config, telemetry leave all happen).
        self._update_in_progress = True
        self.close()


    # ------------------------------------------------------------------
    # Tool event formatting helpers
    # ------------------------------------------------------------------

    # Friendly labels and icons for each tool name.
    _TOOL_LABELS = {
        "web_search": ("🔍", "Searching the web"),
        "web_fetch": ("🌐", "Fetching web page"),
        "scan_video_page": ("🎬", "Scanning video page"),
        "list_page_videos": ("🎬", "Listing page videos"),
        "download_video": ("🎬", "Downloading video"),
        "search_indexers": ("🔍", "Searching indexers"),
        "find_alt_trackers": ("🔎", "Finding alternative trackers"),
        "find_alt_release": ("🔎", "Finding alternative releases"),
        "refresh_tracker_list": ("📋", "Refreshing tracker list"),
        "agent_diagnostics": ("", "Checking Agent status"),
        "system_health": ("🖥", "Reading system health"),
        "list_torrents": ("📋", "Listing torrents"),
        "get_torrent_status": ("📊", "Getting torrent status"),
        "diagnose_swarm": ("🩺", "Diagnosing swarm"),
        "get_swarm_stats": ("📊", "Getting swarm stats"),
        "add_magnet": ("🧲", "Adding magnet"),
        "add_torrent_file": ("📁", "Adding torrent file"),
        "add_download": ("⬇", "Starting download"),
        "list_downloads": ("📋", "Listing downloads"),
        "pause_download": ("⏸", "Pausing download"),
        "resume_download": ("▶", "Resuming download"),
        "retry_download": ("↻", "Retrying download"),
        "cancel_download": ("✖", "Cancelling download"),
        "remove_download": ("🗑", "Removing download entry"),
        "set_torrent_rate_limits": ("🚦", "Setting torrent rate limits"),
        "set_sequential_download": ("⏩", "Toggling sequential download"),
        "set_super_seeding": ("⚡", "Toggling super seeding"),
        "set_torrent_upload_limit": ("🚦", "Setting torrent upload limit"),
        "force_recheck": ("🔍", "Re-checking torrent files"),
        "force_reannounce": ("📡", "Reannouncing to trackers"),
        "add_rss_feed": ("📡", "Adding RSS feed"),
        "remove_rss_feed": ("🗑", "Removing RSS feed"),
        "pause_torrent": ("⏸", "Pausing torrent"),
        "resume_torrent": ("▶", "Resuming torrent"),
        "remove_torrent": ("🗑", "Removing torrent"),
        "set_file_priority": ("⚙", "Setting file priority"),
        "add_tracker": ("➕", "Adding tracker"),
        "propose_rename_and_category": ("✏", "Proposing rename"),
        "analyze_organization": ("", "Analyzing organization"),
        "apply_organization_plan": ("", "Applying organization plan"),
        "save_memory": ("🧠", "Saving memory"),
        "search_memory": ("🧠", "Searching memory"),
        "list_memories": ("", "Listing memories"),
        "edit_memory": ("", "Editing memory"),
        "forget_memory": ("", "Forgetting memory"),
        "browser_list_tabs": ("🗂", "Listing browser tabs"),
        "browser_navigate": ("🌐", "Navigating browser"),
        "browser_close_tab": ("✖", "Closing browser tab"),
        "browser_switch_tab": ("↹", "Switching browser tab"),
        "browser_go": ("↶", "Browser navigation"),
        "browser_get_content": ("📄", "Reading browser page"),
        "browser_snapshot": ("", "Inspecting browser controls"),
        "browser_wait": ("", "Waiting for browser page"),
        "browser_click_ref": ("", "Clicking referenced element"),
        "browser_type_ref": ("", "Typing into referenced element"),
        "browser_select_ref": ("", "Selecting referenced option"),
        "browser_check_ref": ("", "Setting referenced control"),
        "browser_click": ("🖱", "Clicking page element"),
        "browser_fill": ("⌨", "Filling form field"),
        "browser_scroll": ("↕", "Scrolling page"),
        "browser_add_bookmark": ("🔖", "Adding bookmark"),
        "browser_remove_bookmark": ("🔖", "Removing bookmark"),
        "browser_list_bookmarks": ("🔖", "Listing bookmarks"),
        "list_directory": ("📂", "Listing directory"),
        "create_folder": ("📁", "Creating folder"),
        "copy_path": ("📄", "Copying"),
        "move_path": ("📦", "Moving"),
        "rename_path": ("✏", "Renaming"),
        "delete_path": ("🗑", "Deleting"),
        "iptv_search": ("📺", "Searching IPTV playlist"),
        "iptv_list": ("📺", "Listing IPTV content"),
        "iptv_epg": ("🗓", "Checking TV guide"),
        "iptv_now_playing": ("🎬", "Checking player state"),
        "iptv_find_subtitles": ("💬", "Searching OpenSubtitles"),
        "iptv_load_subtitle": ("💬", "Loading subtitle"),
        "iptv_play": ("▶", "Starting playback"),
        "iptv_pause": ("⏸", "Toggling pause"),
        "iptv_stop": ("⏹", "Stopping playback"),
        "iptv_set_volume": ("🔊", "Setting volume"),
        "iptv_list_sources": ("📺", "Listing IPTV sources"),
        "iptv_check_streams": ("🩺", "Checking IPTV streams"),
        "iptv_epg_match": ("🗓", "Matching TV guide channels"),
        "iptv_set_epg_match": ("🗓", "Setting a channel's TV guide"),
        "iptv_add_source": ("📺", "Adding IPTV source"),
        "iptv_update_source": ("📺", "Updating IPTV source"),
        "iptv_remove_source": ("📺", "Removing IPTV source"),
        "list_api_keys": ("🔑", "Checking API keys"),
        "set_api_key": ("🔑", "Setting API key"),
        "list_settings": ("⚙", "Reading settings"),
        "set_settings": ("⚙", "Changing setting"),
        "list_torrent_sources": ("🗂", "Listing search sources"),
        "add_torrent_source": ("🗂", "Adding search source"),
        "remove_torrent_source": ("🗂", "Removing search source"),
        "run_shell": ("💻", "Running command"),
        "commander_state": ("🗂", "Reading Commander panes"),
        "commander_navigate": ("🗂", "Navigating a Commander pane"),
        "commander_select": ("🗂", "Selecting files in Commander"),
        "commander_transfer": ("🗂", "Transferring files in Commander"),
    }

    def _format_tool_args(self, tool: str, args: dict) -> str:
        """Human-readable summary of what a tool is doing, not raw JSON.

        Values are LLM-controlled and can echo fetched page content — every
        interpolation is HTML-escaped before reaching the rich-text sink
        (a crafted anchor used to allow href breakout / markup injection,
        incl. a one-click no-confirmation magnet link; review 2026-09-15)."""
        def esc(v) -> str:
            return html.escape(str(v if v is not None else ""), quote=True)
        if tool == "web_search":
            return f"for \"{esc(args.get('query', ''))}\""
        if tool == "web_fetch":
            url = esc(args.get("url", ""))
            return f"<a href=\"{url}\">{url}</a>"
        if tool in ("search_indexers",):
            return f"for \"{esc(args.get('query', ''))}\""
        if tool in ("find_alt_trackers", "find_alt_release"):
            return f"for \"{esc(args.get('torrent_name', ''))}\""
        if tool == "search_memory":
            return f"for \"{esc(args.get('query', ''))}\""
        if tool == "save_memory":
            return f"\"{esc(str(args.get('content', ''))[:60])}\""
        if tool in ("add_magnet",):
            uri = args.get("uri", "")
            short = uri[:60] + "..." if len(uri) > 60 else uri
            return f"magnet: {esc(short)}"
        if tool in ("add_torrent_file",):
            return f"file: {esc(args.get('path', ''))}"
        if tool in ("diagnose_swarm", "get_torrent_status", "get_swarm_stats",
                     "pause_torrent", "resume_torrent", "remove_torrent",
                     "set_super_seeding", "set_torrent_upload_limit"):
            return f"hash: {esc(args.get('info_hash', '')[:12])}..."
        if tool == "add_tracker":
            return f"tracker: {esc(args.get('url', ''))}"
        if tool in ("list_directory", "create_folder", "delete_path"):
            return esc(args.get("path", ""))
        if tool in ("copy_path", "move_path"):
            return f"{esc(args.get('source', ''))} → {esc(args.get('destination', ''))}"
        if tool == "rename_path":
            return f"{esc(args.get('path', ''))} → {esc(args.get('new_name', ''))}"
        if tool in ("iptv_search", "iptv_epg"):
            return f"for \"{esc(args.get('query', '') or args.get('channel', ''))}\""
        if tool in ("iptv_epg_match", "iptv_set_epg_match"):
            # The channel is the user's own playlist text; the guide id is
            # whatever the model read back from a tool result.
            target = args.get("guide_channel", "")
            return (f"\"{esc(args.get('channel', ''))}\""
                    + (f" → guide {esc(target)}" if target
                       else " (automatic again)" if args.get("clear") else ""))
        if tool == "iptv_play":
            return f"\"{esc(args.get('query', '') or args.get('title', '') or args.get('url', '') or args.get('file', '') or args.get('item_id', ''))}\""
        if tool == "iptv_set_volume":
            return f"to {args.get('level', '')}"
        if tool == "browser_navigate":
            return f"to {esc(args.get('url', ''))}"
        if tool in ("browser_close_tab", "browser_switch_tab"):
            return f"tab {args.get('index', '')}"
        if tool == "browser_go":
            return esc(args.get("action", ""))
        if tool == "browser_click":
            return esc(args.get("selector", "")) or f"\"{esc(args.get('text', ''))}\""
        if tool == "browser_fill":
            return f"{esc(args.get('selector', ''))} = \"{esc(str(args.get('value', ''))[:40])}\""
        if tool == "browser_scroll":
            return esc(args.get("direction", "down"))
        if tool in ("browser_add_bookmark", "browser_remove_bookmark"):
            return esc(args.get("url", "")) or "(current page)"
        if tool in ("pause_download", "resume_download", "retry_download",
                    "cancel_download", "remove_download"):
            return f"job {esc(args.get('job_id', ''))}"
        if tool in ("force_recheck", "force_reannounce", "set_sequential_download"):
            return f"hash: {esc(args.get('info_hash', '')[:12])}..."
        if tool == "set_torrent_rate_limits":
            return f"↓{args.get('download_kb', 0)} ↑{args.get('upload_kb', 0)} KB/s"
        if tool in ("add_rss_feed", "remove_rss_feed"):
            return esc(args.get("url", ""))
        if tool == "iptv_add_source":
            return f"\"{esc(args.get('name', '') or args.get('url', ''))}\""
        if tool in ("iptv_update_source", "iptv_remove_source"):
            return f"\"{esc(args.get('source', ''))}\""
        if tool == "set_api_key":
            clearing = not str(args.get("value", "")).strip()
            return f"{esc(args.get('slot', ''))}" + (" (clearing)" if clearing else "")
        if tool == "set_settings":
            return f"{esc(args.get('path', ''))} = {esc(args.get('value', ''))}"
        if tool in ("add_torrent_source", "remove_torrent_source"):
            return f"\"{esc(args.get('name', '') or args.get('source', ''))}\""
        if tool == "run_shell":
            command = str(args.get("command", ""))
            return f"\"{esc(command[:90])}{'…' if len(command) > 90 else ''}\"" + (" (detached)" if not args.get("wait", True) else "")
        # Generic fallback.
        parts = [f"{esc(k)}={esc(v)}" for k, v in args.items() if k not in ("save_path",)]
        return ", ".join(parts[:3]) if parts else ""

    def _on_agent_event(self, event: dict) -> None:
        """Handle a live progress event from the agent (called on GUI thread)."""
        try:
            etype = event.get("type", "")
            if etype == "thinking":
                turn = event.get("turn", "?")
                self._append_event(f"🧠 Thinking... (step {turn})")
            elif etype == "stopping":
                self._append_event(event.get("message", "Stopping…"))
            elif etype == "stream_delta":
                self._on_stream_delta(event.get("kind", "content"), event.get("text", ""))
            elif etype == "model_reasoning":
                # Complete thinking trace (non-streamed); capped unless debug is on.
                content = (event.get("content") or "").strip()
                if content:
                    if not self.config.ui_agent_debug and len(content) > 600:
                        content = content[:600] + "…"
                    safe = content.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace("\n", "<br>")
                    self._append_event(f"🧠 {safe}")
            elif etype == "reasoning":
                content = event.get("content", "")
                if content:
                    # Tool-turn narration is model output that can echo
                    # fetched page content — escape it like every other
                    # rich-text insert (the model_reasoning branch above
                    # already did; this mainline path didn't — review
                    # 2026-09-15).
                    safe = str(content).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace("\n", "<br>")
                    self._append_event(f"💭 {safe}")
            elif etype == "tool_start":
                # A new tool turn begins — seal any streamed text so it isn't
                # replaced when the final answer arrives.
                self._seal_stream()
                tool = event.get("tool", "?")
                args = event.get("args", {})
                icon, label = self._TOOL_LABELS.get(tool, ("🔧", tool))
                arg_str = self._format_tool_args(tool, args)
                self._append_event(f"{icon} {label} — {arg_str}" if arg_str else f"{icon} {label}")
                if self.config.ui_agent_debug and args:
                    self._append_debug(args)
            elif etype == "tool_progress":
                message = event.get("message", "")
                if message:
                    safe = message.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
                    self._append_event(f"&nbsp;&nbsp;· {safe}")
            elif etype == "tool_end":
                tool = event.get("tool", "?")
                icon, label = self._TOOL_LABELS.get(tool, ("🔧", tool))
                summary = event.get("summary", "")
                if summary:
                    safe = summary.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
                    self._append_event(f"  ✅ {label} done — {safe}")
                else:
                    self._append_event(f"  ✅ {label} done")
                if self.config.ui_agent_debug and event.get("result") is not None:
                    self._append_debug(event["result"])
                # No tab jump when the agent queues a transfer — the user
                # stays on the Agent tab (owner request 2026-11-17: automatic
                # tab jumps are annoying; the event line above reports it).
            elif etype == "watchdog":
                message = event.get("message", "")
                if message:
                    safe = message.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
                    self._append_event(f"🩺 {safe}")
            elif etype == "error":
                self._append_error(event.get("message", "Unknown error"))
            elif etype == "pending_confirmation":
                tools = event.get("tools", [])
                reasoning = event.get("reasoning", "")
                self._append_pending(f"⏳ Waiting for confirmation: {', '.join(tools)}")
                if reasoning:
                    self._append_event(f"💭 {reasoning}")
            elif etype == "rss_auto_download":
                feed = event.get("feed", "")
                count = event.get("count", 0)
                self._append_agent(f"📡 **RSS auto-download:** {count} new item(s) from '{feed}' added to downloads.")
                self._refresh()
            elif etype == "rss_monitor":
                feed = event.get("feed", "")
                new_items = event.get("new_items", 0)
                # The feed name is user/agent-settable — escape it before the
                # rich-text sink (markup injection incl. one-click magnet
                # links; review 2026-11-06).
                safe_feed = str(feed).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
                self._append_event(f"📡 RSS monitor: {new_items} new item(s) in '{safe_feed}' (monitor mode, not downloaded)")
            elif etype == "jackett_sync":
                if not event.get("reachable", True):
                    # The hourly timer re-checks — show the failure once per session.
                    if self._jackett_notice_shown:
                        return
                    self._jackett_notice_shown = True
                    self._append_event("🧩 Jackett is configured but not reachable — auto-start failed. "
                                       "Searches fall back to web sources.")
                    return
                if event.get("sync_failed") and not event.get("changed"):
                    self._append_event("🧩 Jackett answered but no sources were synced — check the API key, "
                                       "or that indexers are configured in Jackett.")
                    return
                parts = []
                if event.get("started"):
                    parts.append("Jackett was not running — started it")
                if event.get("changed"):
                    total, enabled = event.get("total", 0), event.get("enabled", 0)
                    if event.get("bootstrap"):
                        parts.append(f"fetched {total} indexer(s) from Jackett and enabled them")
                    else:
                        parts.append(f"fetched {total} indexer(s) from Jackett ({enabled} enabled)")
                if event.get("removed_zombies"):
                    parts.append(f"removed {len(event['removed_zombies'])} source(s) that no longer exist in Jackett")
                if parts:
                    self._append_event("🧩 " + "; ".join(parts) + ".")
            elif etype == "flaresolverr":
                # Escape like the sibling branches (tool_progress/tool_end):
                # the message embeds the user/agent-settable flare URL and
                # requests exception text — raw markup must never reach the
                # chat document (a one-click link could be injected).
                message = str(event.get("message") or
                              ("FlareSolverr URL saved in Jackett." if event.get("success")
                               else "FlareSolverr config push failed."))
                message = message.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
                self._append_event("🧩 " + message)
            elif etype == "ytdlp_update":
                self._on_ytdlp_update_event(event)
            elif etype == "local_model":
                # Escape like the sibling branches: message text must never
                # reach the chat document as raw markup.
                message = str(event.get("message") or "")
                message = message.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
                prefix = "🧠 " if event.get("success") else "⚠️ "
                self._append_event(prefix + message)
        except Exception:
            logger.debug("event handler failed", exc_info=True)

    def _on_stream_delta(self, kind: str, text: str) -> None:
        """Render one streamed token chunk (reasoning dimmed, content plain)."""
        if not text:
            return
        safe = (text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
                .replace("\n", "<br>"))
        # insertHtml parses each fragment as standalone HTML and strips its
        # leading whitespace — streamed tokens like " user" would glue onto the
        # previous word ("Theuser..."). Route edge spaces through insertText,
        # which is literal. (Trailing whitespace is preserved by insertHtml.)
        lead_m = re.match(r" +", safe)
        lead = lead_m.group(0) if lead_m else ""
        if lead_m:
            safe = safe[lead_m.end():]
        if kind == "reasoning":
            if not self._stream_reasoning_started:
                self._stream_append(scale_qss('<span style="color:#ffffff; font-size:18px">🧠 '))
                self._stream_reasoning_started = True
            if lead:
                self._stream_insert_text(lead)
            if safe:
                self._stream_append(scale_qss(f'<span style="color:#ffffff; font-size:18px">{safe}</span>'))
            return
        if self._stream_reasoning_started and self._stream_content_start is None:
            self._stream_append("<br><br>")  # separate thinking from the answer
        if self._stream_content_start is None:
            cursor = self.chat_history.textCursor()
            cursor.movePosition(QTextCursor.MoveOperation.End)
            self._stream_content_start = cursor.position()
        if lead:
            self._stream_insert_text(lead)
        if safe:
            self._stream_append(f"<span>{safe}</span>")

    def _stream_insert_text(self, text: str) -> None:
        """Insert literal (non-HTML) text at the document end — whitespace is
        preserved exactly, unlike insertHtml fragments."""
        cursor = self.chat_history.textCursor()
        cursor.movePosition(QTextCursor.MoveOperation.End)
        cursor.setCharFormat(QTextCharFormat())
        cursor.insertText(text)
        self.chat_history.setTextCursor(cursor)

    def _stream_append(self, html_fragment: str) -> None:
        """Append a raw HTML fragment at the document end (no band painting —
        the logo is already hidden once a conversation is underway)."""
        html_fragment = _break_long_tokens(html_fragment)
        cursor = self.chat_history.textCursor()
        cursor.movePosition(QTextCursor.MoveOperation.End)
        cursor.insertHtml(html_fragment)
        self.chat_history.setTextCursor(cursor)
        self.chat_history.ensureCursorVisible()

    def _seal_stream(self) -> None:
        """Keep the currently streamed text as-is (a new tool turn follows)."""
        if self._stream_content_start is not None:
            self._stream_append("<br>")
            self._stream_content_start = None
            # Next turn's reasoning re-earns its 🧠 prefix after a seal.
            self._stream_reasoning_started = False

    def _finalize_stream(self) -> bool:
        """Drop the raw streamed reply text; returns True if a stream was live."""
        if self._stream_content_start is None:
            self._stream_reasoning_started = False
            return False
        cursor = self.chat_history.textCursor()
        cursor.setPosition(self._stream_content_start)
        cursor.movePosition(QTextCursor.MoveOperation.End, QTextCursor.MoveMode.KeepAnchor)
        cursor.removeSelectedText()
        self._stream_content_start = None
        self._stream_reasoning_started = False
        return True

    def _search_timed_out(self) -> None:
        """Hard timeout for direct searches — unblock the Search tab UI.

        Results arriving later are still rendered (marked as late)."""
        logger.warning("Search timed out (60s)")
        self._search_timed_out_flag = True
        self._append_search_error("Search is taking longer than 60s — the network may be slow. Results will appear here if they arrive.")
        self._set_search_busy(False)
        # The sweep WORKER may still be alive (late results) — keep the
        # tasks sidebar locked until it actually finishes, or a task
        # switch would persist this sweep's late results into the wrong
        # session file (review MED 2026-11-22).
        bar = getattr(self, "_sessions_bar", None)
        if bar is not None:
            bar.set_interactive(not self._tasks_locked())

    def _on_chat_link_clicked(self, url) -> None:
        """Handle clicks on links in the chat — magnet links are added directly,
        .torrent links added, the in-app yt-dlp update link opens its
        confirmation, other URLs open in the internal browser."""
        url_str = url.toString() if hasattr(url, "toString") else str(url)
        if url_str == _YTDLP_UPDATE_LINK:
            self._ytdlp_update_from_notice()
            return
        if url_str.startswith("magnet:"):
            try:
                result = self.tools.call("add_magnet", {
                    "uri": url_str,
                    "save_path": self.config.default_save_path,
                    "category": "Other",
                })
                self._append_agent(f"**Added from search result.**\n\n- **Info hash:** `{result.get('info_hash', '')}`\n- **Save path:** `{result.get('save_path', '')}`")
                self.main_tabs.setCurrentWidget(self._torrents_tab)
            except Exception as exc:
                self._append_error(f"Failed to add magnet: {exc}")
            self._refresh()
        elif self._is_torrent_download_url(url_str):
            # .torrent download links (e.g. Jackett-proxied private tracker URLs).
            try:
                result = self.tools._add_torrent_from_url(url_str, self.config.default_save_path, "Other")
                self._append_agent(f"**Added from search result.**\n\n- **Info hash:** `{result.get('info_hash', '')}`\n- **Save path:** `{result.get('save_path', '')}`")
                self.main_tabs.setCurrentWidget(self._torrents_tab)
            except Exception as exc:
                self._append_error(f"Failed to add torrent: {exc}")
            self._refresh()
        else:
            # Open regular URLs in the internal browser (new tab).
            self._browser_open_internal(url_str)

    # -- browser downloads ----------------------------------------------------
    @staticmethod
    def _browser_cookie_key(cookie) -> Tuple[str, str, str]:
        domain = cookie.domain().strip().lower()
        path = cookie.path() or "/"
        name = bytes(cookie.name()).decode("utf-8", "ignore")
        return domain, path, name

    def _on_browser_cookie_added(self, cookie) -> None:
        """Cache browser cookies with their RFC domain/path/security scope."""
        try:
            domain, path, name = self._browser_cookie_key(cookie)
            if not domain or not name:
                return
            expires = 0
            expiration = cookie.expirationDate()
            if expiration.isValid():
                expires = expiration.toSecsSinceEpoch()
            key = (domain, path, name)
            # LRU, not FIFO: re-setting an existing cookie must refresh its
            # recency, or the earliest-set LOGIN cookies were the first
            # evicted at the cap after heavy browsing (review 2026-09-15).
            self._browser_cookies.pop(key, None)
            if len(self._browser_cookies) >= 5000:
                self._browser_cookies.pop(next(iter(self._browser_cookies)), None)
            self._browser_cookies[key] = {
                "value": bytes(cookie.value()).decode("utf-8", "ignore"),
                "host_only": not domain.startswith("."),
                "secure": bool(cookie.isSecure()),
                "expires": expires,
            }
        except Exception:
            logger.debug("Could not cache browser cookie", exc_info=True)

    def _on_browser_cookie_removed(self, cookie) -> None:
        try:
            self._browser_cookies.pop(self._browser_cookie_key(cookie), None)
        except Exception:
            logger.debug("Could not remove cached browser cookie", exc_info=True)

    @staticmethod
    def _browser_origins_related(url: str, source_url: str) -> bool:
        from urllib.parse import urlparse
        try:
            host = (urlparse(url).hostname or "").lower()
            source = (urlparse(source_url).hostname or "").lower()
        except Exception:
            return False
        return bool(host and source) and (
            host == source or host.endswith("." + source) or source.endswith("." + host)
        )

    def _browser_cookies_for(self, url: str, source_url: str = "") -> str:
        """Build an RFC-scoped Cookie header for an approved same-site download."""
        from urllib.parse import urlparse
        try:
            parsed = urlparse(url)
            host = (parsed.hostname or "").lower()
            request_path = parsed.path or "/"
        except Exception:
            return ""
        if not host or not source_url or not self._browser_origins_related(url, source_url):
            return ""
        now = int(time.time())
        matches = []
        for key, details in list(self._browser_cookies.items()):
            raw_domain, cookie_path, name = key
            if details["expires"] and details["expires"] <= now:
                self._browser_cookies.pop(key, None)
                continue
            domain = raw_domain.lstrip(".")
            domain_matches = host == domain if details["host_only"] else host == domain or host.endswith("." + domain)
            path_matches = request_path == cookie_path or (
                request_path.startswith(cookie_path.rstrip("/") + "/"))
            if (
                not domain_matches or not path_matches
                or details["secure"] and parsed.scheme.lower() != "https"
            ):
                continue
            # LRU: refresh recency on use (see _on_browser_cookie_added).
            self._browser_cookies.pop(key, None)
            self._browser_cookies[key] = details
            matches.append((len(cookie_path), name, details["value"]))
        matches.sort(reverse=True)
        return "; ".join(f"{name}={value}" for _length, name, value in matches)

    def _on_browser_download_requested(self, item) -> None:
        """Route browser downloads: .torrent files keep QtWebEngine's own
        downloader (small files, and the profile's session cookies apply —
        needed on private trackers); everything else is handed to the
        internal segmented download manager with a notification."""
        try:
            url = item.url().toString()
            name = item.downloadFileName() or "download"
        except Exception:
            return
        is_torrent = name.lower().endswith(".torrent") or url.split("?")[0].lower().endswith(".torrent")
        source_url = ""
        try:
            page = item.page()
            source_url = page.url().toString() if page is not None else ""
        except Exception:
            pass
        if not self._confirm_browser_action(
            "torrent" if is_torrent else "download", url, name, source_url):
            item.cancel()
            self._browser_status_message("Browser download canceled")
            return
        if not is_torrent:
            self._route_browser_download(item, url, name)
            return
        # Stash .torrent files in a temp folder; they're added to the
        # engine (and persisted) on completion, not kept as user files.
        import tempfile
        dl_dir = os.path.join(tempfile.gettempdir(), "deepflux_torrents")
        try:
            os.makedirs(dl_dir, exist_ok=True)
            item.setDownloadDirectory(dl_dir)
            item.stateChanged.connect(lambda _st, it=item: self._on_browser_download_state(it, True))
            item.accept()
            self._append_event(f"⬇ Browser download started: {name}")
        except Exception as exc:
            logger.warning("Browser download failed to start: %s", exc)

    def _route_browser_download(self, item, url: str, name: str) -> None:
        """Hand a browser file download to the internal segmented download
        manager (dlmgr) instead of QtWebEngine's silent downloader, with the
        browser session's cookies/referrer, and notify the user."""
        try:
            item.cancel()  # dismiss QtWebEngine's own download
        except Exception:
            pass
        try:
            referrer = ""
            private = False
            try:
                page = item.page()
                if page is not None:
                    referrer = page.url().toString()
                    private = bool(page.view() and page.view().property("deepflux_private"))
            except Exception:
                pass
            low = url.lower().split("?", 1)[0]
            cookies = "" if private else self._browser_cookies_for(url, referrer)
            if low.endswith((".m3u8", ".mpd")):
                job = self._dl_engine.add_stream_job(
                    url=url, filename=name,
                    cookies=cookies, referrer=referrer, source_url=referrer,
                )
            else:
                job = self._dl_engine.add_job(
                    url=url, filename=name,
                    cookies=cookies, referrer=referrer, source_url=referrer,
                )
            self._append_event(f"⬇ Download started: {name} → Download Manager")
            self._notify("Download started", name, path=job.save_path)
            # No tab jump: the toast + event line above already report where
            # the file went (owner request 2026-11-17 — no automatic jumps).
        except Exception as exc:
            logger.warning("Browser download failed to start: %s", exc)
            self._append_error(f"Download failed to start: {name} ({exc})")

    def _on_browser_download_state(self, item, is_torrent: bool) -> None:
        """React to a browser download finishing (QtWebEngine downloads are
        .torrent files only; everything else goes through the dlmgr)."""
        try:
            state = item.state()
            done = state == item.DownloadState.DownloadCompleted
            failed = state in (item.DownloadState.DownloadCancelled, item.DownloadState.DownloadInterrupted)
        except Exception:
            return
        if failed:
            self._append_error(f"Browser download failed: {item.downloadFileName()}")
            return
        if not done:
            return
        path = os.path.join(item.downloadDirectory(), item.downloadFileName())
        # .torrent downloaded — add it to the torrent engine automatically.
        try:
            result = self.tools.call("add_torrent_file", {
                "path": path,
                "save_path": self.config.default_save_path,
                "category": "Other",
            })
            info_hash = result.get("info_hash", "")
            if info_hash:
                self._state_manager.store_torrent_file(path, info_hash)
            self._append_agent(
                f"**Torrent added from browser download.**\n\n"
                f"- **File:** `{item.downloadFileName()}`\n"
                f"- **Info hash:** `{info_hash}`\n"
                f"- **Save path:** `{self.config.default_save_path}`"
            )
            # No tab jump on the auto-added torrent (owner request
            # 2026-11-17): the agent message above reports it.
            self._refresh()
            self._persist_torrent_state()
        except Exception as exc:
            self._append_error(f"Downloaded torrent could not be added: {exc}")
        finally:
            try:
                os.unlink(path)
            except OSError:
                pass

    def _register_file_associations(self) -> None:
        """Register DeepFlux for torrent/magnet/media/html files (per-user)."""
        try:
            from infra.file_associations import register_associations
            ok = register_associations()
        except Exception as exc:
            ok = False
            logger.exception("association registration failed: %s", exc)
        if ok:
            QMessageBox.information(
                self, tr('Default App'),
                "DeepFlux registered for:\n\n"
                "  •  .torrent files and magnet: links (set as default)\n"
                "  •  Video & audio files (available in 'Open with' / Default Apps)\n"
                "  •  .html / web documents (available in 'Open with' / Default Apps)\n\n"
                "Windows only lets you choose defaults for media/web files yourself:\n"
                "Settings → Apps → Default apps → DeepFlux.",
            )
        else:
            QMessageBox.warning(self, tr('Default App'), tr('Registration failed — see the log for details.'))

    def showEvent(self, event) -> None:
        super().showEvent(event)
        # Window chrome once (v5): dark OS title bar + taskbar progress hook.
        if not getattr(self, "_chrome_applied", False):
            self._chrome_applied = True
            self._apply_dark_titlebar()
            try:
                self._taskbar = TaskbarProgress(int(self.winId()))
            except Exception:
                self._taskbar = None
        # Calibrate the tab-icon chips to the menu chips' height once the
        # menu bar has real geometry (v7.6 vertical alignment fix).
        if not getattr(self, "_tab_icons_fitted", False):
            self._tab_icons_fitted = True
            QTimer.singleShot(0, self._fit_tab_icon_height)
        # Enforce default split ratios once the splitters have real
        # dimensions — pre-show setSizes() gets overridden by content size hints.
        if not self._agent_ratio_applied:
            self._agent_ratio_applied = True
            # Downloads tab: 50% torrents / 50% downloads (side by side).
            # Defer to the next event-loop tick so the splitter has its real
            # width (the Download tab may not be the current tab at startup).
            QTimer.singleShot(0, self._enforce_agent_split)
            # Agent tab: tasks sidebar gets a fixed ~190px, the chat the
            # rest (same rule as _enforce_agent_split — pre-show
            # setSizes() alone is overridden by size hints).
            QTimer.singleShot(0, self._enforce_tasks_sidebar_width)

    def _set_dl_view(self, mode: str) -> None:
        """Download page view chips: both panes, or focus one (v5.1)."""
        self._dl_panes["torrents"].setVisible(mode in ("both", "torrents"))
        self._dl_panes["downloads"].setVisible(mode in ("both", "downloads"))

    def _enforce_agent_split(self) -> None:
        """Set the Download tab splitter to 50/50 if no saved state restored it
        (a restored user ratio must win — review 2026-11-06)."""
        w = self.agent_splitter.width()
        if w > 0 and not self.config.ui_splitters.get("download_v5_stack", ""):
            self.agent_splitter.setSizes([w // 2, w - w // 2])

    def _enforce_tasks_sidebar_width(self) -> None:
        """Give the Agent tab's tasks sidebar its default ~210px once the
        splitter has real width (pre-show setSizes() is overridden by
        size hints — the documented splitter rule)."""
        splitter = getattr(self, "_agents_splitter", None)
        if splitter is None:
            return
        w = splitter.width()
        if w > 200:
            splitter.setSizes([210, w - 210])

    def _on_main_tab_changed(self, index: int) -> None:
        """Enforce the 50/50 Download split when that tab becomes visible —
        first visit only; re-visits must not clobber a user-adjusted ratio
        (review 2026-11-06)."""
        # Guarded like everything else here: fires during _build_ui's
        # insertTab calls and on test hosts that bind only a method subset.
        sync = getattr(self, "_sync_tab_icon_actions", None)
        if sync is not None:
            sync()
        if self.main_tabs.widget(index) is self._torrents_tab:
            if not self._agent_ratio_applied:
                QTimer.singleShot(0, self._enforce_agent_split)
        # System Health samples ONLY while it is the current tab (owner
        # 2026-11-18) — both directions of every switch flip the gate.
        health_tab = getattr(self, "system_health_tab", None)
        if health_tab is not None:
            health_tab.set_active(
                self.main_tabs.widget(index) is health_tab)
        # Same doctrine for the Commander's recursive folder sizes: no
        # background walks while another tab is in front (the right pane
        # starts at the drive root — walking it unbidden on every launch
        # would hammer the disk).
        commander_tab = getattr(self, "commander_tab", None)
        if commander_tab is not None:
            commander_tab.set_active(
                self.main_tabs.widget(index) is commander_tab)
        # Menu-bar address bar: installed only while the Browse tab is
        # active. Swapping the corner widget (not just hiding it — a hidden
        # corner widget does NOT shrink the menu bar) keeps every other tab's
        # menu row slim.
        url_host = getattr(self, "_menubar_url_host", None)
        if url_host is not None:
            on_browse = (self.main_tabs.widget(index)
                         is getattr(self, "_browser_tab", None))
            bar = self.menuBar()
            if on_browse:
                bar.setCornerWidget(url_host, Qt.TopRightCorner)
                url_host.show()
                # Deferred: setCornerWidget invalidates the menubar layout,
                # and that activation pass runs AFTER this handler and would
                # re-anchor the host from stale metrics — the singleShot fit
                # gets the last word.
                QTimer.singleShot(0, self._fit_menubar_url_host)
            elif bar.cornerWidget(Qt.TopRightCorner) is not None:
                bar.setCornerWidget(None, Qt.TopRightCorner)
                url_host.hide()

    def open_target(self, target: str) -> None:
        """Open a file or URI passed via file association / second instance.

        Dispatch: magnet → torrent engine; .torrent file → torrent engine;
        video/audio file → Player tab; html/http(s) → Browser tab."""
        target = target.strip().strip('"')
        if not target:
            return
        # Leaving the mini view (an open that needs the full UI un-hides us).
        self._return_from_mini()
        # Bring the window to the front — the user just "opened" something.
        self.showNormal()
        self.raise_()
        self.activateWindow()
        try:
            if target.startswith("magnet:"):
                result = self.tools.call("add_magnet", {
                    "uri": target, "save_path": self.config.default_save_path, "category": "Other",
                })
                self._append_agent(f"**Magnet added.**\n\n- **Info hash:** `{result.get('info_hash', '')}`")
                self.main_tabs.setCurrentWidget(self._torrents_tab)
                self._refresh()
            elif target.lower().startswith(("http://", "https://")):
                self._browser_open_internal(target)
            elif os.path.isfile(target):
                low = target.lower()
                if low.endswith(".torrent"):
                    result = self.tools.call("add_torrent_file", {
                        "path": target, "save_path": self.config.default_save_path, "category": "Other",
                    })
                    info_hash = result.get("info_hash", "")
                    if info_hash:
                        self._state_manager.store_torrent_file(target, info_hash)
                    self._append_agent(
                        f"**Torrent added.**\n\n- **File:** `{os.path.basename(target)}`\n"
                        f"- **Info hash:** `{info_hash}`\n- **Save path:** `{self.config.default_save_path}`"
                    )
                    self.main_tabs.setCurrentWidget(self._torrents_tab)
                    self._refresh()
                elif self._is_video_file(low) or low.endswith(
                        (".mp3", ".flac", ".m4a", ".aac", ".ogg", ".opus", ".wav", ".wma")):
                    self.play_file_in_player(target)
                elif low.endswith((".html", ".htm", ".mhtml", ".svg")):
                    self._browser_open_internal(QUrl.fromLocalFile(target).toString())
                else:
                    self._append_error(f"Don't know how to open: {os.path.basename(target)}")
            else:
                self._append_error(f"Cannot open (not found): {target[:100]}")
        except Exception as exc:
            self._append_error(f"Failed to open {os.path.basename(target)[:60]}: {exc}")

    def _on_downloaded_torrent_file(self, path: str, job_id: str) -> None:
        """A completed download-manager job turned out to be a .torrent file —
        add it to the torrent engine and remove the job from the list."""
        try:
            result = self.tools.call("add_torrent_file", {
                "path": path,
                "save_path": self.config.default_save_path,
                "category": "Other",
            })
            info_hash = result.get("info_hash", "")
            if info_hash:
                self._state_manager.store_torrent_file(path, info_hash)
            self._append_agent(
                f"**Torrent added from download.**\n\n"
                f"- **File:** `{os.path.basename(path)}`\n"
                f"- **Info hash:** `{info_hash}`\n"
                f"- **Save path:** `{self.config.default_save_path}`"
            )
            # The .torrent job itself is no longer useful — drop it and the file.
            try:
                self._dl_engine.remove_job(job_id)
                os.unlink(path)
            except OSError:
                pass
            # No tab jump on the auto-added torrent (owner request
            # 2026-11-17): the agent message above reports it.
            self._refresh()
        except Exception as exc:
            self._append_error(f"Downloaded torrent could not be added: {exc}")

    def _is_torrent_download_url(self, url: str) -> bool:
        """True for direct .torrent files and URLs served by the configured indexer."""
        from urllib.parse import urlparse
        try:
            parsed = urlparse(url)
        except Exception:
            return False
        if parsed.path.lower().endswith(".torrent"):
            return True
        indexer_host = urlparse(self.config.indexer.url).netloc
        return bool(indexer_host) and parsed.netloc == indexer_host

    def _on_agent_finished(self, response: dict) -> None:
        """Handle the final agent/search response (called on GUI thread)."""
        try:
            search_results = response.get("_search_results")
            if search_results is not None:
                # Stop the search watchdog timer if it's running.
                if hasattr(self, "_search_timeout_timer") and self._search_timeout_timer.isActive():
                    self._search_timeout_timer.stop()
                # Late results (after the watchdog fired) are still rendered,
                # with a note — never silently discarded.
                late = getattr(self, "_search_timed_out_flag", False)
                self._search_timed_out_flag = False
                self._render_search_results(
                    search_results,
                    answer=response.get("_search_answer", ""),
                    late=late,
                )
                self._set_search_busy(False)
            else:
                content = response.get("content", "")
                # If the reply was streamed live, replace the raw streamed text
                # with the fully markdown-rendered bubble.
                self._finalize_stream()
                if content:
                    self._append_agent(content)
                if response.get("pending_confirmation"):
                    self._append_pending("Type 'yes' to confirm the pending action(s).")
                self._set_busy(False)
        except Exception:
            logger.error("failed to render response", exc_info=True)
            # Make sure both UIs are re-enabled on error.
            self._set_busy(False)
            self._set_search_busy(False)
        finally:
            # The turn is complete (agent reply, sweep results or error):
            # persist the task in its final state.
            self._save_current_session()
            self._refresh()

    def _render_search_results(self, results: list, answer: str = "", late: bool = False) -> None:
        """Render web sweep results in the merged Agents history."""
        import html as _html

        def esc(s: str) -> str:
            return _html.escape(s or "", quote=True)

        parts = []
        if late:
            parts.append('<i>(results arrived after the timeout)</i><br><br>')

        if answer:
            parts.append(f'<b>Summary</b><br>{esc(answer)}<br><br>')
        if not results:
            parts.append("<b>No results found.</b> Try a different search term.")
        else:
            rows_html = ""
            for i, r in enumerate(results, 1):
                url = r.get("url", "") or r.get("download_url", "")
                title = r.get("name", "") or r.get("title", "")
                title = esc(title)
                if url:
                    name = f'<a href="{esc(url)}">{title}</a>'
                else:
                    name = title
                rows_html += f"<tr><td>{i}</td><td>{name}</td></tr>"
            parts.append(
                f"<b>Web results</b> ({len(results)} found):<br><br>"
                f"<table><tr><th>#</th><th>Title</th></tr>"
                f"{rows_html}</table>"
                # No <br> here: a bare break right after a table makes Qt
                # under-compute the last row's height (clips it in half).
            )

        # Seal any live agent stream first: inserting at the document end must
        # not be swallowed when the stream's final answer replaces the raw
        # streamed text. Then scroll back to the TOP of the new results — a
        # results table is read from row 1 down, and landing at the document
        # bottom hides leading rows.
        self._seal_stream()
        self.chat_history.set_logo_visible(False)
        results_html = f'<div class="msg-agent">{"".join(parts)}</div>'
        self._log_transcript("search_html", results_html)
        start_pos = self._insert_html_into(self.chat_history, results_html)
        self._scroll_to_char_pos(self.chat_history, start_pos)

    @staticmethod
    def _scroll_to_char_pos(widget: QTextBrowser, char_pos: int) -> None:
        """Scroll so the block containing `char_pos` sits at the viewport top.

        Character positions + cursorRect do the document→viewport mapping for
        us (no manual margin math, no stale document().size() height — the old
        approach could overshoot and land mid-table with a half-clipped row).
        Deferred one tick so the scrollbar range reflects the new content."""
        def _go() -> None:
            doc = widget.document()
            cursor = QTextCursor(doc)
            cursor.setPosition(min(char_pos, max(0, doc.characterCount() - 1)))
            rect = widget.cursorRect(cursor)  # viewport coords; forces layout
            sb = widget.verticalScrollBar()
            sb.setValue(max(0, min(sb.maximum(), sb.value() + rect.top())))

        QTimer.singleShot(0, _go)

    def _append_search_user(self, text: str) -> None:
        """Render a web-sweep query in the merged Agents history."""
        self.chat_history.set_logo_visible(False)
        self._log_transcript("search_user", text)
        safe = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        self._insert_html(f'<div class="msg-user"><b>Search:</b> {safe}</div>')

    def _append_search_error(self, text: str) -> None:
        """Render a web-sweep error in the merged Agents history."""
        self._log_transcript("error", text)
        safe = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        self._insert_html(f'<div class="msg-error">{safe}</div>')

    # ------------------------------------------------------------------
    # Chat panel message rendering
    # ------------------------------------------------------------------

    def _append_user(self, text: str) -> None:
        """Render a user message as a styled bubble."""
        # First user message: hide the logo so the chat turns plain black.
        self.chat_history.set_logo_visible(False)
        self._log_transcript("user", text)
        safe = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        self._insert_html(f'<div class="msg-user"><b>{tr("You:")}</b> {safe}</div>')
        self.agent_panel.append_exchange("user", text)
        # The startup auto-"Hello" is gone (owner decision 2026-11-07, 7.6)
        # — every first user message hides the onboarding cards.
        self._onboarding.hide()

    def _clear_chat(self) -> None:
        """Clear the merged Agents history and restore the logo background.

        Task-session semantics (2026-11-22): the current task was already
        auto-saved with every turn, so Clear just detaches from it — the
        saved copy stays in the sidebar until the user deletes it, and the
        next message starts a NEW task."""
        self._save_current_session()
        self._session_id = ""
        self._session_name = ""
        self._transcript = []
        self.chat_history.clear()
        self.chat_history.set_logo_visible(True)
        self._stream_content_start = None
        self._stream_reasoning_started = False
        # Reset the agent's conversation history so old context doesn't leak back in.
        self.agent.history.clear()
        self.agent.pending.clear()
        self.agent_panel.clear_view()
        self._onboarding.show()
        self._refresh_sessions_bar()

    # ------------------------------------------------------------------
    # Agent task sessions (sidebar: list / open / rename / delete)
    # ------------------------------------------------------------------

    def _log_transcript(self, kind: str, text: str) -> None:
        """Record a rendered chat line for the current task's saved
        transcript. Replay never routes through the _append_* methods, so
        no re-entrancy guard is needed."""
        self._transcript.append({"k": kind, "t": text})

    def _ensure_task(self, first_message: str) -> None:
        """Lazily start a task on the first message of a fresh chat."""
        if self._session_id:
            return
        self._session_id = new_session_id()
        self._session_name = auto_name(first_message)

    def _save_current_session(self, extra_user_msg: str = "") -> None:
        """Persist the current task (atomic file write). Called after each
        rendered turn, on errors, on switch/delete/new, and at close.

        ``extra_user_msg``: agent.chat() appends the user message on the
        WORKER thread, so the save issued right after _append_user (GUI
        thread, pre-turn) must splice the outgoing message in itself —
        that is exactly the crash-mid-turn state worth persisting."""
        if not self._session_id:
            return
        messages = list(getattr(self.agent, "history", None) or [])
        if extra_user_msg:
            messages = messages + [{"role": "user", "content": extra_user_msg}]
        try:
            if self._sessions.save(
                self._session_id, self._session_name, messages, list(self._transcript)
            ):
                self._refresh_sessions_bar()
        except Exception:
            logger.error("failed to save agent session", exc_info=True)

    def _tasks_locked(self) -> bool:
        """No task switching/creating/deleting while a turn or sweep runs —
        the Stop button is the way out; the sidebar is disabled meanwhile.

        Thread-aliveness is checked BESIDES the flags: a web sweep that
        hit its 60s watchdog clears ``_search_busy`` while its worker is
        still alive (late results render by design) — allowing a switch
        then would persist task A's late results into task B's file."""
        if getattr(self, "_agent_busy", False) or getattr(self, "_search_busy", False):
            return True
        for attr in ("_agent_thread", "_search_thread"):
            thread = getattr(self, attr, None)
            if thread is not None and thread.is_alive():
                return True
        return False

    def _on_task_new(self) -> None:
        """➕ New — same as Clear: archive the current task, blank chat."""
        if self._tasks_locked():
            return
        self._clear_chat()

    def _on_task_selected(self, session_id: str) -> None:
        """Sidebar click — save the outgoing task, open the clicked one."""
        if self._tasks_locked():
            self._append_event(
                tr("A search or agent turn is still finishing — wait a moment before switching tasks."))
            self._sessions_bar.set_current(self._session_id)
            return
        if session_id == self._session_id:
            return
        self._save_current_session()
        self._load_session(session_id)

    def _load_session(self, session_id: str) -> None:
        """Open a saved task: transcript replay + full LLM context."""
        data = self._sessions.load(session_id)
        if data is None:
            self._append_event(tr("Could not open that task (its file is unreadable)."))
            self._refresh_sessions_bar()
            return
        self._session_id = data.id
        self._session_name = data.name
        self._transcript = [dict(e) for e in data.transcript]
        # Re-sanitize on load (belt-and-braces alongside save-time
        # sanitization): a hand-edited or older-schema file must never
        # hand the LLM a dangling tool-call exchange.
        from agent.sessions import sanitize_messages
        self.agent.history = sanitize_messages([dict(m) for m in data.messages])
        self.agent.pending.clear()
        self._stream_content_start = None
        self._stream_reasoning_started = False
        self.chat_history.clear()
        self.agent_panel.clear_view()
        if self._transcript:
            self.chat_history.set_logo_visible(False)
            self._onboarding.hide()
            self._replay_transcript()
        else:
            self.chat_history.set_logo_visible(True)
            self._onboarding.show()
        self._refresh_sessions_bar()

    def _replay_transcript(self) -> None:
        """Re-render the saved transcript with the SAME builders the live
        chat uses — deliberately not calling _append_* (those mirror to the
        agent panel, ring the status bell and re-log the transcript)."""
        def _esc(t: str) -> str:
            return t.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

        for entry in self._transcript:
            kind = entry.get("k")
            text = entry.get("t", "")
            if kind == "user":
                self._insert_html(f'<div class="msg-user"><b>{tr("You:")}</b> {_esc(text)}</div>')
            elif kind == "search_user":
                self._insert_html(f'<div class="msg-user"><b>Search:</b> {_esc(text)}</div>')
            elif kind == "agent":
                self._insert_html(
                    f'<div class="msg-agent"><b>{tr("Agent:")}</b><br>{_markdown_to_html(text)}</div>')
            elif kind == "event":
                self._insert_html(f'<div class="msg-event">{text}</div>')
            elif kind == "error":
                self._insert_html(f'<div class="msg-error"><b>Error:</b> {_esc(text)}</div>')
            elif kind == "pending":
                self._insert_html(f'<div class="msg-pending"><b>⚠ Action needed:</b> {_esc(text)}</div>')
            elif kind == "search_html":
                self._insert_html(text)

    def _on_task_rename(self, session_id: str) -> None:
        """✎ Rename — QInputDialog prefilled with the current name."""
        if self._tasks_locked():
            return
        data = self._sessions.load(session_id)
        current = data.name if data else ""
        text, ok = QInputDialog.getText(self, tr("Rename task"), tr("Task name:"), text=current)
        if not ok:
            return
        name = text.strip()
        if not name:
            return
        if self._sessions.rename(session_id, name):
            if session_id == self._session_id:
                self._session_name = name
            self._refresh_sessions_bar()

    def _on_task_delete(self, session_id: str) -> None:
        """🗑 Delete — confirmed; deleting the open task leaves a blank chat."""
        if self._tasks_locked():
            return
        data = self._sessions.load(session_id)
        name = data.name if data else session_id
        reply = QMessageBox.question(
            self, tr("Delete task"),
            f"{tr('Delete')} '{name}'?\n{tr('This cannot be undone.')}",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        )
        if reply != QMessageBox.Yes:
            return
        self._sessions.delete(session_id)
        if session_id == self._session_id:
            self._session_id = ""
            self._session_name = ""
            self._transcript = []
            self.agent.history.clear()
            self.agent.pending.clear()
            self.chat_history.clear()
            self.chat_history.set_logo_visible(True)
            self._stream_content_start = None
            self._stream_reasoning_started = False
            self.agent_panel.clear_view()
            self._onboarding.show()
        self._refresh_sessions_bar()

    def _refresh_sessions_bar(self) -> None:
        bar = getattr(self, "_sessions_bar", None)
        if bar is None:
            return
        bar.set_sessions(self._sessions.list_sessions())
        bar.set_current(self._session_id)

    def _append_agent(self, text: str) -> None:
        """Render an agent message as a styled bubble with markdown rendering."""
        self._log_transcript("agent", text)
        body = _markdown_to_html(text)
        self._insert_html(f'<div class="msg-agent"><b>{tr("Agent:")}</b><br>{body}</div>')
        self.agent_panel.append_exchange("agent", text)

    def _append_event(self, text: str) -> None:
        """Render a lightweight progress event (tool call, thinking, etc.)."""
        self._log_transcript("event", text)
        self._insert_html(f'<div class="msg-event">{text}</div>')
        # Status-bar bell: strip the lightweight events' HTML-ish wrapper so
        # the log stays readable plain text.
        import re as _re
        plain = _re.sub(r"<[^>]+>", "", text).strip()
        if plain:
            self._push_event("·", plain[:120])

    def _append_error(self, text: str) -> None:
        """Render an error message."""
        self._log_transcript("error", text)
        safe = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        self._insert_html(f'<div class="msg-error"><b>Error:</b> {safe}</div>')
        self.agent_panel.append_exchange("error", text)
        self._push_event("⚠", text[:120])

    def _append_debug(self, data) -> None:
        """Render raw tool data in debug mode (preformatted, capped)."""
        if isinstance(data, (dict, list)):
            text = json.dumps(data, indent=2, ensure_ascii=False, default=str)
        else:
            text = str(data)
        if len(text) > 4000:
            text = text[:4000] + "\n… (truncated)"
        safe = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        self._insert_html(f'<div class="msg-debug">{safe}</div>')

    def _append_pending(self, text: str) -> None:
        """Render a pending-confirmation prompt."""
        self._log_transcript("pending", text)
        safe = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        self._insert_html(f'<div class="msg-pending"><b>⚠ Action needed:</b> {safe}</div>')

    def _insert_html(self, html: str) -> None:
        """Insert HTML at the end of the chat document and scroll to bottom."""
        # Funnel invariant: any insert seals a live agent stream first, so a
        # block arriving mid-stream (RSS event, error, search result) can't be
        # erased when _finalize_stream later trims the raw streamed text.
        self._seal_stream()
        html = _break_long_tokens(html)
        doc = self.chat_history.document()
        cursor = self.chat_history.textCursor()
        cursor.movePosition(QTextCursor.MoveOperation.End)
        start = cursor.position()
        cursor.insertHtml(html + "<br>")
        end = cursor.position()
        # Paint a translucent-black band behind every inserted block so ALL
        # text stays readable over the logo. CSS backgrounds on container
        # divs are unreliable when the div contains block-level children,
        # so this is applied programmatically per block instead.
        band = QColor(0, 0, 0, 255)  # 100% opaque black
        block = doc.findBlock(start)
        while block.isValid() and block.position() <= end:
            block_cursor = QTextCursor(block)
            fmt = block_cursor.blockFormat()
            fmt.setBackground(band)
            block_cursor.setBlockFormat(fmt)
            block = block.next()
        self.chat_history.setTextCursor(cursor)
        self.chat_history.ensureCursorVisible()

    def _insert_html_into(self, widget: QTextBrowser, html: str) -> int:
        """Insert HTML at the end of a QTextBrowser and scroll to bottom.

        Returns the document character position where the new content starts,
        so callers can scroll back to it (see _scroll_to_char_pos)."""
        html = _break_long_tokens(html)
        doc = widget.document()
        cursor = widget.textCursor()
        cursor.movePosition(QTextCursor.MoveOperation.End)
        start = cursor.position()
        cursor.insertHtml(html + "<br>")
        end = cursor.position()
        band = QColor(0, 0, 0, 255)
        block = doc.findBlock(start)
        while block.isValid() and block.position() <= end:
            block_cursor = QTextCursor(block)
            fmt = block_cursor.blockFormat()
            fmt.setBackground(band)
            block_cursor.setBlockFormat(fmt)
            block = block.next()
        widget.setTextCursor(cursor)
        widget.ensureCursorVisible()
        return start

    def _refresh(self) -> None:
        """Fetch torrent state off the GUI thread; render via signals.

        The engine's command queue blocks until the engine thread answers —
        doing that on the Qt thread stutters the whole UI while the engine is
        busy (hash checks, large adds). Skip the tick if the previous fetch
        is still running."""
        if self._refresh_inflight:
            return
        self._refresh_inflight = True

        def _worker() -> None:
            try:
                torrents = self.engine.list_torrents()
            except Exception:
                self._refresh_inflight = False
                return
            self._refresh_signals.torrents.emit(torrents)
            # Stream waits need per-file progress + the verified contiguous
            # prefix to know when the buffer threshold is reached.
            for h in list(self._stream_waits):
                try:
                    st = self.engine.get_torrent_status(h)
                    w = self._stream_waits.get(h)
                    if w is not None:
                        try:
                            st["_stream_prefix"] = self.engine.get_file_prefix(
                                h, w.get("file_index", 0))[0]
                        except Exception:
                            pass
                    self._refresh_signals.stream_status.emit(h, st)
                except Exception:
                    pass
            self._refresh_inflight = False

        threading.Thread(target=_worker, daemon=True).start()

    def _on_torrent_selection_changed(self) -> None:
        table = self.sender()
        if not isinstance(table, QTableWidget):
            table = self._active_torrent_table()
        selected = table.selectedItems()
        self._selected_hash = selected[0].data(Qt.UserRole) if selected else None

    VIDEO_EXTS = (".mp4", ".mkv", ".avi", ".mov", ".wmv", ".flv", ".webm",
                  ".m4v", ".mpg", ".mpeg", ".ts", ".m2ts", ".vob", ".3gp", ".ogv")

    def _is_video_file(self, path: str) -> bool:
        return path.lower().endswith(self.VIDEO_EXTS)

    def _build_torrent_table(self, headers: List[str]) -> QTableWidget:
        """One torrent table with the shared look and behavior."""
        table = QTableWidget()
        table.setColumnCount(len(headers))
        table.setHorizontalHeaderLabels(headers)
        table.setAlternatingRowColors(True)
        table.setSortingEnabled(True)
        table.setSelectionBehavior(QTableWidget.SelectRows)
        table.setSelectionMode(QTableWidget.ExtendedSelection)
        table.itemSelectionChanged.connect(self._on_torrent_selection_changed)
        table.itemDoubleClicked.connect(self._on_torrent_double_clicked)
        table.verticalHeader().setDefaultSectionSize(20)
        table.setContextMenuPolicy(Qt.CustomContextMenu)
        table.customContextMenuRequested.connect(
            lambda pos, t=table: self._torrent_context_menu(pos, t))
        return table

    def _active_torrent_table(self) -> QTableWidget:
        """The table on the currently selected torrent sub-tab."""
        if getattr(self, "torrent_tabs", None) is not None:
            widget = self.torrent_tabs.currentWidget()
            if isinstance(widget, QTableWidget):
                return widget
        return self.torrent_table

    def _on_torrent_subtab_changed(self, _index: int) -> None:
        """Switching Downloading/Seeding: sync the selected hash to the newly
        visible table and paint it from the latest bucket immediately."""
        table = self._active_torrent_table()
        selected = table.selectedItems()
        self._selected_hash = selected[0].data(Qt.UserRole) if selected else None
        # Never paint while the Download tab is hidden — the same flash guard
        # as _render_torrents; the next refresh tick paints it anyway.
        if self.main_tabs.currentWidget() is not self._torrents_tab:
            return
        self._render_pending_bucket()

    def _render_torrents(self, torrents: List[Dict[str, Any]]) -> None:
        """Paint the torrent tables (GUI thread, via _RefreshSignals)."""
        downloading, seeding = _split_torrent_buckets(torrents)
        self._pending_buckets = {self.torrent_table: downloading,
                                 self.seeding_table: seeding}
        # Skip the table rebuild while the Download tab is hidden — it runs
        # every second and each setItem forces a repaint; against a window
        # containing a native QWebEngineView child that recomposition cost
        # shows up as flashing while watching video. Status + toasts stay live.
        if self.main_tabs.currentWidget() is not self._torrents_tab:
            self._update_status_bar(torrents)
            self._notify_completed_torrents(torrents)
            return
        self._render_pending_bucket()

    def _render_pending_bucket(self) -> None:
        """Paint the visible sub-tab from the latest per-tick buckets."""
        # No tick has landed yet: rendering now (or feeding the status bar
        # and the completion-toast baseline an empty list) would race the
        # first refresh — wait for it.
        if not self._pending_buckets:
            return
        table = self._active_torrent_table()
        self._render_torrent_bucket(
            table, self._pending_buckets.get(table, []))
        all_torrents = list(self._pending_buckets.get(self.torrent_table, []))
        all_torrents += self._pending_buckets.get(self.seeding_table, [])
        # Status bar + toasts always cover the FULL list, both buckets.
        self._update_status_bar(all_torrents)
        self._notify_completed_torrents(all_torrents)

    def _render_torrent_bucket(self, table: QTableWidget,
                               torrents: List[Dict[str, Any]]) -> None:
        """Rebuild one torrent table from its bucket."""
        is_seeding_table = table is self.seeding_table
        table.setSortingEnabled(False)  # don't re-sort mid-rebuild
        table.setRowCount(len(torrents))
        for i, t in enumerate(torrents):
            paused = " (paused)" if t.get("paused") else ""
            # Completed video: show a play indicator (double-click plays it).
            playable = t.get("progress", 0) >= 1.0 and self._is_video_file(t.get("name", ""))
            play_mark = "▶ " if playable else ""
            name = play_mark + t.get("name", "") + paused
            state = tr("moving") if t.get("moving") else tr(_human_state(t.get("state", "")))
            if is_seeding_table:
                # Seeds: ratio / uploaded / seed time are the numbers that
                # matter (qBittorrent's seeding columns).
                items = [
                    name, state,
                    format_rate(t.get("upload_rate", 0)),
                    str(t.get("num_seeds", 0)),
                    str(t.get("num_peers", 0)),
                    format_size(t.get("total_size", 0)),
                    f"{t.get('ratio', 0):.2f}",
                    format_size(t.get("all_time_upload", 0)),
                    _fmt_eta(t.get("seeding_time", 0)),
                ]
            else:
                health = "OK" if t.get("num_peers", 0) > 0 or t.get("progress", 0) > 0 else "stalled"
                items = [
                    name, state,
                    f"{t.get('progress', 0) * 100:.1f}%",
                    format_rate(t.get("download_rate", 0)),
                    format_rate(t.get("upload_rate", 0)),
                    _fmt_eta(t.get("eta")),
                    str(t.get("num_seeds", 0)),
                    str(t.get("num_peers", 0)),
                    format_size(t.get("total_size", 0)),
                    health,
                ]
            for j, val in enumerate(items):
                table.setItem(i, j, QTableWidgetItem(val))
            name_item = table.item(i, 0)
            name_item.setToolTip(items[0])  # full name survives manual narrowing
            name_item.setData(Qt.UserRole, t.get("info_hash"))
            if t.get("moving"):
                state_item = table.item(i, 1)
                state_item.setToolTip(
                    tr("Moving files to %s") % (t.get("save_path") or ""))
        table.setSortingEnabled(True)
        # Re-fit columns when the bucket's torrent set changes (names never
        # change afterwards; per-second value columns would jitter if fitted
        # each tick).
        hashes = {t.get("info_hash") for t in torrents}
        attr = "_seeding_autofit_hashes" if is_seeding_table else "_torrent_autofit_hashes"
        if hashes != getattr(self, attr, None):
            setattr(self, attr, hashes)
            (self._seeding_sizer if is_seeding_table else self._torrent_sizer).auto_fit()
        # If the selected torrent disappeared (removed/completed-and-cleared),
        # drop the stale selection — itemSelectionChanged doesn't always
        # fire when the rebuild wipes the selection. Only this table's bucket
        # is checked: the hidden table keeps its own selection.
        if self._selected_hash and not any(
                t.get("info_hash") == self._selected_hash for t in torrents):
            self._selected_hash = None

    def _notify_completed_torrents(self, torrents: List[Dict[str, Any]]) -> None:
        """Toast when a torrent reaches 100% (baseline on first paint so
        torrents that were already complete at startup don't spam)."""
        if self._known_complete is None:
            self._known_complete = {
                t.get("info_hash") for t in torrents if t.get("progress", 0) >= 1.0}
            return
        for t in torrents:
            h = t.get("info_hash")
            if h and t.get("progress", 0) >= 1.0 and h not in self._known_complete:
                self._known_complete.add(h)
                self._notify("Torrent complete", t.get("name", h),
                             path=self._torrent_primary_file(h) or "")

    def _add_magnet_dialog(self) -> None:
        uri, ok = QInputDialog.getText(self, tr('Add Magnet'), tr('Paste a magnet link:'))
        if ok and uri:
            try:
                result = self.tools.call("add_magnet", {"uri": uri, "save_path": self.config.default_save_path, "category": "Other"})
                info_hash = result.get("info_hash", "")
                if info_hash:
                    self._state_manager.store_magnet_uri(info_hash, uri)
                self._append_agent(f"**Magnet added successfully.**\n\n- **Info hash:** `{info_hash}`\n- **Category:** {result.get('category', '')}\n- **Save path:** `{result.get('save_path', '')}`")
                self.main_tabs.setCurrentWidget(self._torrents_tab)
            except Exception as exc:
                self._append_error(f"Error adding magnet: {exc}")
            self._refresh()
            self._persist_torrent_state()

    def _add_torrent_file_dialog(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "Open Torrent File", "", "Torrent Files (*.torrent);;All Files (*)")
        if path:
            try:
                result = self.tools.call("add_torrent_file", {"path": path, "save_path": self.config.default_save_path, "category": "Other"})
                info_hash = result.get("info_hash", "")
                # Store the .torrent file persistently so we can resume after restart.
                if info_hash:
                    self._state_manager.store_torrent_file(path, info_hash)
                self._append_agent(f"**Torrent file added successfully.**\n\n- **Info hash:** `{info_hash}`\n- **Category:** {result.get('category', '')}\n- **Save path:** `{result.get('save_path', '')}`")
                self.main_tabs.setCurrentWidget(self._torrents_tab)
            except Exception as exc:
                self._append_error(f"Error adding torrent file: {exc}")
            self._refresh()
            self._persist_torrent_state()

    def _on_torrent_double_clicked(self, _item) -> None:
        """Double-click: play completed videos; stream in-progress ones; else open the folder."""
        info_hash = self._get_selected_info_hash()
        if not info_hash:
            return
        try:
            status = self.engine.get_torrent_status(info_hash)
        except Exception:
            status = {}
        done = status.get("progress", 0) >= 1.0
        target = self._torrent_primary_file(info_hash) if done else None
        if target and self._is_video_file(target):
            self.play_file_in_player(target)
        elif not done and (
            any(self._is_video_file(f.get("path", "")) for f in status.get("files", []))
            or self._is_video_file(status.get("name", ""))
        ):
            self._stream_torrent(info_hash)
        else:
            self._open_torrent_folder(info_hash)

    def _get_selected_info_hashes(self) -> List[str]:
        """All selected torrent info-hashes (multi-select aware)."""
        seen = []
        for item in self._active_torrent_table().selectedItems():
            if item.column() != 0:
                continue
            h = item.data(Qt.UserRole)
            if h and h not in seen:
                seen.append(h)
        return seen

    def _get_selected_info_hash(self) -> Optional[str]:
        """Return the info_hash of the currently selected torrent row, or None."""
        hashes = self._get_selected_info_hashes()
        return hashes[0] if hashes else None

    def _remove_selected_torrent(self) -> None:
        """Remove the selected torrent (asks whether to delete files too)."""
        info_hash = self._get_selected_info_hash()
        if not info_hash:
            self._append_error("No torrent selected. Click a row in the torrent list first.")
            return
        # Find the torrent name for a nicer message.
        name = ""
        try:
            status = self.engine.get_torrent_status(info_hash)
            name = status.get("name", info_hash[:12])
        except Exception:
            name = info_hash[:12]

        reply = QMessageBox.question(
            self, tr('Remove Torrent'),
            f"Remove '{name}' from the torrent list?\n\n"
            f"This removes it from the engine. The downloaded files stay on disk.",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        )
        if reply != QMessageBox.Yes:
            return
        try:
            self.tools.call("remove_torrent", {"info_hash": info_hash, "delete_files": False})
            self._state_manager.remove_torrent_file(info_hash)
            self._state_manager.remove_resume_data(info_hash)
            self._append_agent(f"**Torrent removed:** {name}\n\nThe downloaded files were kept on disk.")
        except Exception as exc:
            self._append_error(f"Error removing torrent: {exc}")
        self._refresh()

    def _clear_completed_torrents(self) -> None:
        """Remove all finished/seeding torrents from the list (files kept)."""
        try:
            torrents = self.engine.list_torrents()
        except Exception as exc:
            self._append_error(f"Error listing torrents: {exc}")
            return

        completed = [t for t in torrents if t.get("state") in ("finished", "seeding")]
        if not completed:
            self._append_agent("**No completed torrents to clear.**\n\nCompleted torrents (state: finished or seeding) will appear here.")
            return

        names = [t.get("name", t.get("info_hash", "")[:12]) for t in completed]
        reply = QMessageBox.question(
            self, tr('Clear Completed'),
            f"Remove {len(completed)} completed torrent(s) from the list?\n\n"
            f"Files: " + ", ".join(names[:3]) + ("..." if len(names) > 3 else "") + "\n\n"
            "Downloaded files will be kept on disk.",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        )
        if reply != QMessageBox.Yes:
            return

        removed = 0
        for t in completed:
            try:
                self.tools.call("remove_torrent", {"info_hash": t["info_hash"], "delete_files": False})
                self._state_manager.remove_torrent_file(t["info_hash"])
                self._state_manager.remove_resume_data(t["info_hash"])
                removed += 1
            except Exception:
                pass
        self._append_agent(f"**Cleared {removed} completed torrent(s).**\n\nFiles kept on disk:\n" + "\n".join(f"- {n}" for n in names))
        self._refresh()

    def _torrent_row_by_hash(self, info_hash: str) -> Optional[Dict[str, Any]]:
        """The last-rendered row dict for a torrent (either bucket), or None."""
        for bucket in getattr(self, "_pending_buckets", {}).values():
            for t in bucket:
                if t.get("info_hash") == info_hash:
                    return t
        return None

    def _torrent_context_menu(self, position, table: Optional[QTableWidget] = None) -> None:
        """Right-click context menu on a torrent table."""
        table = table or self._active_torrent_table()
        info_hash = self._get_selected_info_hash()
        if not info_hash:
            return
        row = self._torrent_row_by_hash(info_hash)
        completed = bool(row and row.get("progress", 0) >= 1.0)
        menu = QMenu(self)
        menu.setStyleSheet(scale_qss("QMenu { background-color: #0b1120; color: #ffffff; border: 1px solid #1a2a4a; border-radius: 6px; padding: 4px; } QMenu::item { padding: 3px 20px; border-radius: 4px; } QMenu::item:selected { background-color: #1a2a4a; color: #ffffff; }"))

        act_remove = menu.addAction(tr('Remove from list (keep files)'))
        act_delete = menu.addAction(tr('Remove and delete files'))
        menu.addSeparator()
        act_pause = menu.addAction(tr('Pause'))
        act_resume = menu.addAction(tr('Resume'))
        menu.addSeparator()
        # Seeding controls (qBittorrent-style): super seeding only makes
        # sense once the torrent is complete (you are the initial seeder).
        act_super_seed = None
        if completed:
            act_super_seed = menu.addAction(tr('Super seeding mode'))
            act_super_seed.setCheckable(True)
            act_super_seed.setChecked(bool(row.get("super_seeding")))
            act_super_seed.setToolTip(tr(
                'Spread pieces more efficiently while seeding a new torrent '
                '(use when you are the initial seeder)'))
        upload_menu = menu.addMenu(tr('Upload limit'))
        current_kb = int(row.get("upload_limit", 0) // 1024) if row else 0
        for kb, label in ((0, tr('Unlimited')), (10, "10 KB/s"), (50, "50 KB/s"),
                          (100, "100 KB/s"), (250, "250 KB/s"), (500, "500 KB/s")):
            act_limit = upload_menu.addAction(label)
            act_limit.setCheckable(True)
            act_limit.setChecked(current_kb == kb)
            act_limit.triggered.connect(
                lambda _checked=False, k=kb: self._set_upload_limit_selected(k))
        upload_menu.addSeparator()
        act_custom = upload_menu.addAction(tr('Custom…'))
        act_custom.triggered.connect(
            lambda: self._set_upload_limit_selected(None))
        menu.addSeparator()
        act_move = menu.addAction(tr('Change destination folder…'))
        act_open_folder = menu.addAction(tr('Open Folder'))
        act_open_file = menu.addAction(tr('Open File'))
        act_play = menu.addAction(tr('Play in Player'))
        # Streaming only makes sense while there is still something to
        # download — completed torrents just play.
        act_stream = menu.addAction(tr('Stream while downloading')) if not completed else None

        action = menu.exec(table.mapToGlobal(position))
        selected_hashes = self._get_selected_info_hashes() or [info_hash]
        if action == act_remove:
            self._remove_selected_torrent()
        elif action == act_delete:
            self._delete_selected_torrent_with_files()
        elif action == act_pause:
            paused = 0
            for h in selected_hashes:
                try:
                    self.tools.call("pause_torrent", {"info_hash": h})
                    paused += 1
                except Exception as exc:
                    self._append_error(f"Error pausing: {exc}")
            if paused:
                self._append_event(f"⏸ Paused {paused} torrent(s)")
            self._refresh()
        elif action == act_resume:
            resumed = 0
            for h in selected_hashes:
                try:
                    self.tools.call("resume_torrent", {"info_hash": h})
                    resumed += 1
                except Exception as exc:
                    self._append_error(f"Error resuming: {exc}")
            if resumed:
                self._append_event(f"▶ Resumed {resumed} torrent(s)")
            self._refresh()
        elif act_super_seed is not None and action == act_super_seed:
            self._set_super_seeding_selected()
        elif action == act_move:
            self._move_torrent_selected()
        elif action == act_open_folder:
            self._open_torrent_folder(info_hash)
        elif action == act_open_file:
            self._open_torrent_file(info_hash)
        elif action == act_play:
            target = self._torrent_primary_file(info_hash)
            if target:
                self.play_file_in_player(target)
            else:
                QMessageBox.warning(self, tr('Play'), tr('File not found on disk. The torrent may not be fully downloaded.'))
        elif act_stream is not None and action == act_stream:
            self._stream_torrent(info_hash)

    def _set_super_seeding_selected(self) -> None:
        """Toggle super seeding to the opposite of the clicked torrent's state
        for every selected (completed) torrent."""
        rows = []
        for h in self._get_selected_info_hashes():
            row = self._torrent_row_by_hash(h)
            if row is not None:
                rows.append((h, row))
        if not rows:
            return
        # Target = the opposite of the first (clicked) torrent's current
        # state; every selected torrent follows it, qBittorrent-style.
        target = not bool(rows[0][1].get("super_seeding"))
        for h, _row in rows:
            try:
                self.engine.set_super_seeding(h, target)
            except Exception as exc:
                self._append_error(f"Error toggling super seeding: {exc}")
        self._append_event(
            f"{'⚡' if target else '◌'} Super seeding {'on' if target else 'off'} "
            f"for {len(rows)} torrent(s)")
        self._refresh()

    def _set_upload_limit_selected(self, kb: Optional[int]) -> None:
        """Apply a per-torrent upload limit (KB/s) to the selection; None = ask."""
        if kb is None:
            # Default the dialog to the first selected torrent's current
            # limit so tweaking an existing cap is easy.
            current = 0
            hashes = self._get_selected_info_hashes()
            if hashes:
                row = self._torrent_row_by_hash(hashes[0])
                current = int(row.get("upload_limit", 0) // 1024) if row else 0
            kb, ok = QInputDialog.getInt(
                self, tr('Upload limit'),
                tr('Upload limit in KB/s (0 = unlimited):'), current, 0, 10_000_000)
            if not ok:
                return
        for h in self._get_selected_info_hashes():
            try:
                self.engine.set_torrent_upload_limit(h, kb)
            except Exception as exc:
                self._append_error(f"Error setting upload limit: {exc}")
        self._refresh()

    def _move_torrent_selected(self) -> None:
        """Move the selected torrents to a folder the user picks.

        Works while a torrent is still downloading — e.g. when the current
        disk turns out to be too slow. An existing file with the same name
        at the destination refuses the move (files are never overwritten);
        the torrent keeps downloading in its current folder in that case."""
        hashes = self._get_selected_info_hashes()
        if not hashes:
            return
        start = self.config.default_save_path
        first = self._torrent_row_by_hash(hashes[0])
        if first and first.get("save_path"):
            start = first["save_path"]
        folder = QFileDialog.getExistingDirectory(
            self, tr('Choose destination folder'), start)
        if not folder:
            return
        moved = 0
        pending = 0
        for h in hashes:
            try:
                result = self.engine.move_torrent(h, folder)
                moved += 1
                pending += bool(result.get("pending"))
            except Exception as exc:
                self._append_error(f"Error moving torrent: {exc}")
        if moved:
            self._append_event(
                f"📁 Moving {moved} torrent(s) to {folder}" + ("…" if pending else ""))
        self._refresh()

    def _delete_selected_torrent_with_files(self) -> None:
        """Remove the selected torrent AND delete the downloaded files."""
        info_hash = self._get_selected_info_hash()
        if not info_hash:
            return
        name = ""
        try:
            status = self.engine.get_torrent_status(info_hash)
            name = status.get("name", info_hash[:12])
        except Exception:
            name = info_hash[:12]

        reply = QMessageBox.question(
            self, tr('Delete Torrent + Files'),
            f"Permanently delete '{name}' and all downloaded files?\n\n"
            f"⚠ This cannot be undone. The files will be deleted from disk.",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        )
        if reply != QMessageBox.Yes:
            return
        try:
            self.tools.call("remove_torrent", {"info_hash": info_hash, "delete_files": True})
            self._state_manager.remove_torrent_file(info_hash)
            self._state_manager.remove_resume_data(info_hash)
            self._append_agent(f"**Torrent deleted:** {name}\n\nThe downloaded files were permanently deleted from disk.")
        except Exception as exc:
            self._append_error(f"Error deleting torrent: {exc}")
        self._refresh()

    def _open_torrent_folder(self, info_hash: str) -> None:
        """Open the torrent's save folder in Windows Explorer."""
        try:
            status = self.engine.get_torrent_status(info_hash)
        except Exception as exc:
            self._append_error(f"Error locating torrent: {exc}")
            return
        save_path = status.get("save_path", "") or self.config.default_save_path
        name = status.get("name", "")
        # libtorrent saves into save_path; single-file torrents sit directly in
        # save_path, multi-file torrents create a subfolder named after the torrent.
        folder = os.path.join(save_path, name) if name and os.path.isdir(os.path.join(save_path, name)) else save_path
        if not os.path.isdir(folder):
            folder = save_path
        if not os.path.isdir(folder):
            QMessageBox.warning(self, tr('Open Folder'), f"Folder not found:\n{folder}")
            return
        self._reveal_path(folder)

    def _torrent_primary_file(self, info_hash: str) -> Optional[str]:
        """Locate the torrent's primary (largest) file on disk, or None."""
        try:
            status = self.engine.get_torrent_status(info_hash)
        except Exception as exc:
            self._append_error(f"Error locating torrent: {exc}")
            return None
        save_path = status.get("save_path", "") or self.config.default_save_path
        name = status.get("name", "")
        files = status.get("files", [])
        if files:
            biggest = max(files, key=lambda f: f.get("size", 0))
            candidate = os.path.join(save_path, biggest.get("path", ""))
            if os.path.isfile(candidate):
                return candidate
        if name:
            # Single-file torrent: the file sits directly in save_path.
            candidate = os.path.join(save_path, name)
            if os.path.isfile(candidate):
                return candidate
        return None

    def _open_torrent_file(self, info_hash: str) -> None:
        """Open the torrent's primary file directly with its default app."""
        target = self._torrent_primary_file(info_hash)
        if not target:
            QMessageBox.warning(self, tr('Open File'), tr('File not found on disk. The torrent may not be fully downloaded.'))
            return
        self._reveal_path(target)

    def play_file_in_player(self, path: str) -> None:
        """Switch to the Player tab and play a local media file."""
        iptv = getattr(self, "iptv_tab", None)
        if iptv is None:
            # No in-app player in this build (macOS) — hand off to the
            # system player via Finder's default association.
            self._reveal_path(path)
            return
        self.main_tabs.setCurrentWidget(self.iptv_tab)
        self.iptv_tab.play_file(path)

    # -- mini player morph (7.8) ----------------------------------------------
    def morph_to_mini(self) -> None:
        """Become invisible and hand the surface to the mini player.

        The full app keeps RUNNING hidden — engines, agent and downloads
        continue (that's a feature: watch in mini while transfers finish).
        Closing the mini window later routes through OUR closeEvent, so the
        graceful shutdown (fast-resume, config, telemetry leave) still
        happens exactly once."""
        if getattr(self, "_mini_view", False):
            return
        iptv = getattr(self, "iptv_tab", None)
        if iptv is not None:
            try:
                iptv._player.stop()
            except Exception:
                logger.debug("player stop before mini morph failed",
                             exc_info=True)
            # stop() leaves the multiview GRID streams playing (tiles are
            # separate backends) — audio + bandwidth + provider connection
            # caps would keep burning behind the hidden window.
            try:
                iptv._player.force_stop_all_streams()
            except Exception:
                logger.debug("grid force-stop before mini morph failed",
                             exc_info=True)
        # Persist UI state as closeEvent would — a crash while hidden must
        # not lose the session's geometry/splitters.
        try:
            if not getattr(self, "_skip_config_save", False):
                self.config.ui_geometry = bytes(
                    self.saveGeometry().toBase64()).decode("ascii")
                self._save_splitters()
                self.config.to_file(self.config_path)
        except Exception:
            logger.debug("pre-morph UI save failed", exc_info=True)
        # Create/show the mini window FIRST: a session that booted the full
        # app directly has no mini window yet, and the routing below needs
        # it to exist (media opens must land in the mini window, not here).
        from gui.mini_player import show_mini_player
        show_mini_player(self)
        self._mini_view = True
        self._set_mini_view_routing(True)
        self.hide()

    def _return_from_mini(self) -> None:
        """The mini player morphed back to us (or an open-target needed the
        full UI): restore normal routing. Called on the GUI thread."""
        if not getattr(self, "_mini_view", False):
            return
        self._mini_view = False
        self._set_mini_view_routing(False)

    def _set_mini_view_routing(self, mini: bool) -> None:
        """Point the control API's open/play handlers at the active surface.
        In mini view, media opens go to the mini window; everything else
        (and browser-captured streams) un-hides the full app first."""
        from gui.mini_player import get_mini_window
        mini_win = get_mini_window()
        if mini:
            if mini_win is not None:
                # Signal emit only — the handler runs on the HTTP thread and
                # the slot touches QWidgets (queued to the GUI thread).
                self._dl_api.set_open_handler(mini_win.openRequested.emit)
            try:
                self._play_signals.play_stream.disconnect(self.play_web_stream)
            except Exception:
                pass
            try:
                self._play_signals.play_stream.connect(
                    self._play_stream_from_mini)
            except Exception:
                pass
        else:
            # SIGNAL EMIT, never the raw open_target — the handler runs on
            # the API's HTTP thread and open_target touches QWidgets (the
            # original wiring contract, see _OpenSignals above).
            self._dl_api.set_open_handler(self._open_signals.open_target.emit)
            try:
                self._play_signals.play_stream.disconnect(
                    self._play_stream_from_mini)
            except Exception:
                pass
            try:
                self._play_signals.play_stream.connect(self.play_web_stream)
            except Exception:
                pass

    def _play_stream_from_mini(self, payload: dict) -> None:
        """A browser-captured stream arrived while the mini window was the
        visible surface — bring the full app back, then play as usual."""
        self._return_from_mini()
        self.show()
        self.play_web_stream(payload)

    # -- stream while downloading ------------------------------------------
    def _stream_torrent(self, info_hash: str) -> None:
        """Enable sequential download and start playback once enough of the
        video is buffered (mpv reads the growing file from disk)."""
        if getattr(self, "iptv_tab", None) is None:
            QMessageBox.information(
                self, tr('Stream'),
                "Stream-while-downloading needs the built-in player, which is "
                "not available in this build. Let the download finish, then "
                "open the file from the Downloads page.")
            return
        try:
            status = self.engine.get_torrent_status(info_hash)
        except Exception as exc:
            self._append_error(f"Error reading torrent: {exc}")
            return
        videos = [f for f in status.get("files", [])
                  if self._is_video_file(f.get("path", ""))]
        save_path = status.get("save_path", "") or self.config.default_save_path
        if not videos:
            # Single-file torrents have no file list entry; use the name.
            name = status.get("name", "")
            if self._is_video_file(name):
                videos = [{"path": name,
                           "size": status.get("total_size", 0),
                           "downloaded": status.get("total_done", 0)}]
            else:
                QMessageBox.information(
                    self, tr('Stream'),
                    "No video file found in this torrent.\n"
                    "(Metadata may still be downloading.)")
                return
        target = max(videos, key=lambda f: f.get("size", 0))
        file_index = int(target.get("file_id", 0))
        disk_path = os.path.join(save_path, target.get("path", ""))
        # Sequential pieces + make sure the torrent is actually running.
        try:
            self.engine.set_sequential_download(info_hash, True)
            if status.get("paused"):
                self.tools.call("resume_torrent", {"info_hash": info_hash})
        except Exception as exc:
            self._append_error(f"Error enabling stream mode: {exc}")
        size = int(target.get("size", 0))
        done = int(target.get("downloaded", 0))
        # The playable amount is the gapless VERIFIED prefix — file progress
        # counts pieces anywhere in the file (gaps decode as artifacts).
        prefix = done
        try:
            prefix, _sz = self.engine.get_file_prefix(info_hash, file_index)
        except Exception:
            pass
        threshold = (min(32 * 1024 * 1024, max(4 * 1024 * 1024, size // 100))
                     if size else 4 * 1024 * 1024)
        if (size and prefix >= size) or (prefix >= threshold and os.path.isfile(disk_path)):
            if size and prefix < size:
                self._register_stream_playback(info_hash, file_index, disk_path, size)
            self.play_file_in_player(disk_path)
            return
        self._stream_waits[info_hash] = {
            "disk_path": disk_path,
            "file": target.get("path", ""),
            "file_index": file_index,
            "size": size,
            "threshold": threshold,
            "duration": 0.0,          # probed via ffprobe; -1 = unavailable
            "probing": False,
            "last_probe_done": 0,
            "rate": 0.0,              # EMA of the per-file download rate (B/s)
            "last_done": done,
            "last_t": time.time(),
            "deadline": time.time() + 120,
            "announced": False,
        }
        self._append_event(
            f"⏳ Buffering `{os.path.basename(disk_path)}` — playback starts "
            f"at ~{threshold // (1024 * 1024)} MB downloaded…")
        self._refresh()  # kick an immediate status fetch

    def _probe_stream_duration(self, info_hash: str) -> None:
        """ffprobe the partial file for its duration (background thread — the
        wait dict is polled on the GUI thread, never block it)."""
        wait = self._stream_waits.get(info_hash)
        if not wait:
            return
        path = wait["disk_path"]

        def _run() -> None:
            from dlmgr.ffmpeg import find_ffmpeg, find_ffprobe, probe_duration
            ffmpeg = find_ffmpeg(self.config.download.ffmpeg_path)
            if ffmpeg:
                dur = probe_duration(path, find_ffprobe(ffmpeg))
            else:
                dur = -1.0  # no ffmpeg/ffprobe at all — stop retrying
            w = self._stream_waits.get(info_hash)
            if w is not None and w.get("disk_path") == path:
                w["duration"] = dur
                w["probing"] = False

        threading.Thread(target=_run, daemon=True).start()

    def _on_stream_status(self, info_hash: str, status: Dict[str, Any]) -> None:
        """Buffer-threshold check for pending streams (GUI thread).

        The threshold is adaptive: the real per-file download rate (EMA) and
        the video duration (ffprobe on the partial file) feed the classic
        stall-free condition — buffer >= (bitrate - rate) * duration — so a
        connection slower than the video bitrate accumulates enough headroom
        for playback to never catch the download. Fast connections keep the
        small default buffer."""
        wait = self._stream_waits.get(info_hash)
        if not wait:
            return
        now = time.time()
        files = status.get("files", [])
        done = 0
        for f in files:
            if f.get("path") == wait["file"]:
                done = int(f.get("downloaded", 0))
                break
        if not files:
            # Single-file torrents have no file list entry.
            done = int(status.get("total_done", 0))
        # The playable amount is the verified gapless prefix — never let raw
        # per-file progress (counts pieces with gaps) start playback early.
        prefix = status.get("_stream_prefix")
        avail = int(prefix) if prefix is not None else done

        # Per-file download rate, EMA-smoothed (measured on the playable
        # prefix — that's the rate playback actually experiences).
        dt = now - wait["last_t"]
        if dt > 0.2:
            inst = max(0, avail - wait["last_done"]) / dt
            wait["rate"] = inst if not wait["rate"] else 0.7 * wait["rate"] + 0.3 * inst
            wait["last_done"], wait["last_t"] = avail, now

        # Probe the duration once enough of the file head exists; retry as
        # data grows (non-faststart MP4 reveals duration late). -1 = no
        # ffprobe — keep the fixed threshold.
        size = wait["size"]
        if (size and not wait["duration"] and not wait["probing"]
                and avail >= 4 * 1024 * 1024 and avail >= wait["last_probe_done"] * 2):
            wait["probing"] = True
            wait["last_probe_done"] = avail
            self._probe_stream_duration(info_hash)

        # Grow the buffer when the download can't outrun playback.
        if size and wait["duration"] > 0 and wait["rate"] > 0:
            bitrate = size / wait["duration"]
            safe_rate = wait["rate"] / 1.25  # margin for rate dips
            if safe_rate < bitrate:
                needed = int((bitrate - safe_rate) * wait["duration"])
                wait["threshold"] = max(4 * 1024 * 1024, min(needed, size))
                if not wait["announced"]:
                    wait["announced"] = True
                    self._append_event(
                        f"🐢 Download {format_rate(int(wait['rate']))} is below the "
                        f"video bitrate ~{format_rate(int(bitrate))} — buffering "
                        f"{wait['threshold'] // (1024 * 1024)} MB before playback…")

        # The deadline follows the buffer goal instead of a fixed 120s —
        # slow connections get the time they actually need; a stalled
        # download still times out.
        remaining = wait["threshold"] - avail
        if wait["rate"] > 1024 and remaining > 0:
            wait["deadline"] = now + max(60.0, remaining / wait["rate"] * 1.5 + 30)
        if now > wait["deadline"]:
            del self._stream_waits[info_hash]
            self._append_error(f"Streaming timed out waiting for data: {wait['file']}")
            return
        if status.get("progress", 0) >= 1.0 or avail >= wait["threshold"]:
            del self._stream_waits[info_hash]
            if os.path.isfile(wait["disk_path"]):
                # Partial file: cap playback at the verified frontier and
                # keep read-ahead piece deadlines active while it grows.
                if wait["size"] and avail < wait["size"]:
                    self._register_stream_playback(
                        info_hash, wait.get("file_index", 0),
                        wait["disk_path"], wait["size"])
                self.play_file_in_player(wait["disk_path"])
            else:
                self._append_error(f"File not on disk yet: {wait['file']}")

    # -- torrent stream frontier capping (anti-artifact) ----------------------
    def _on_player_position(self, pos: float, dur: float) -> None:
        self._player_pos = (pos, dur)

    def _register_stream_playback(self, info_hash: str, file_index: int,
                                  path: str, size: int) -> None:
        """Watch a still-downloading file during playback: cap the player's
        end at the verified contiguous prefix and keep pieces ahead of the
        playhead on deadline, so mpv never reads zeroed/unverified regions
        (they decode as macroblock artifacts)."""
        self._stream_active = {
            "info_hash": info_hash, "file_index": file_index,
            "path": path, "size": size, "last_end": None,
        }
        self._stream_tick_timer.start()

    def _on_stream_playback_tick(self) -> None:
        active = self._stream_active
        if active is None:
            self._stream_tick_timer.stop()
            return
        if getattr(self, "iptv_tab", None) is None:
            self._stream_active = None
            self._stream_tick_timer.stop()
            return
        player = self.iptv_tab._player
        item = player._current_item
        if item is None or getattr(item, "url", "") != active["path"]:
            # User stopped or switched content — lift the cap and stop.
            if player._backend is not None:
                player._backend.set_playback_end(None)
            self._stream_active = None
            self._stream_tick_timer.stop()
            return
        try:
            prefix, size = self.engine.get_file_prefix(
                active["info_hash"], active["file_index"])
        except Exception:
            return
        size = size or active["size"]
        pos, dur = self._player_pos
        # Read-ahead: pieces covering the 64 MB after the playhead get top
        # priority + a deadline so the frontier stays ahead of playback.
        if dur > 0 and size:
            playhead = int(pos / dur * size)
            try:
                self.engine.set_stream_window(active["info_hash"], playhead,
                                              playhead + 64 * 1024 * 1024)
            except Exception:
                pass
        if not size or prefix >= size:
            # Fully downloaded — uncap and stop watching.
            if player._backend is not None:
                player._backend.set_playback_end(None)
            self._stream_active = None
            self._stream_tick_timer.stop()
            return
        if dur <= 0:
            return
        # Cap 2 MB before the frontier — the demuxer reads a little ahead.
        end_time = max(1.0, (prefix - 2 * 1024 * 1024) / size * dur)
        last = active["last_end"]
        if last is None or abs(end_time - last) > 1.0:
            # If playback stalled exactly at the previous cap, resume it now
            # that the frontier moved (without fighting a deliberate pause).
            if (last is not None and player._backend is not None
                    and not player._backend.is_playing and abs(pos - last) < 2.0):
                player._backend.resume()
            if player._backend is not None:
                player._backend.set_playback_end(end_time)
            active["last_end"] = end_time

    # -- system tray + notifications -----------------------------------------
    def _setup_tray(self) -> None:
        """Tray icon with Show/Quit + completion toasts. Closing the window
        quits the app; the tray icon disappears with it."""
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return
        icon_path = self._resolve_icon_path()
        icon = QIcon(icon_path) if icon_path else self.windowIcon()
        self._tray = QSystemTrayIcon(icon, self)
        self._tray.setToolTip(tr('DeepFlux'))
        menu = QMenu()
        menu.setStyleSheet(scale_qss("QMenu { background-color: #0b1120; color: #ffffff; border: 1px solid #1a2a4a; border-radius: 6px; padding: 4px; } QMenu::item { padding: 3px 20px; border-radius: 4px; } QMenu::item:selected { background-color: #1a2a4a; color: #ffffff; }"))
        menu.addAction(tr('Show DeepFlux'), self._tray_restore)
        menu.addAction(tr('Quit'), self._tray_quit)
        self._tray.setContextMenu(menu)
        self._tray.activated.connect(self._on_tray_activated)
        self._tray.messageClicked.connect(self._on_tray_message_clicked)
        self._tray.show()

    def _tray_restore(self) -> None:
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def _tray_quit(self) -> None:
        self.close()

    def _on_tray_activated(self, reason) -> None:
        if reason in (QSystemTrayIcon.Trigger, QSystemTrayIcon.DoubleClick):
            if self.isVisible():
                self.hide()
            else:
                self._tray_restore()

    def _notify(self, title: str, text: str, path: str = "") -> None:
        """Windows toast/balloon via the tray icon. path powers click-through."""
        self._push_event("🔔", f"{title} — {text}" if text else title)
        if self._tray is None or not self.config.ui_notifications:
            return
        self._last_notify_path = path
        self._tray.showMessage(title, text, QSystemTrayIcon.Information, 6000)

    def _on_tray_message_clicked(self) -> None:
        """Click on a completion toast: show the app and open the result —
        videos play in the Player, anything else reveals its folder."""
        self._tray_restore()
        path = self._last_notify_path
        if path and os.path.isfile(path):
            if self._is_video_file(path):
                self.play_file_in_player(path)
            else:
                self._reveal_path(os.path.dirname(path))

    def play_web_stream(self, payload: dict) -> None:
        """Play a web stream captured by the browser extension (POST /api/play).

        Uses the mpv-backed Player tab — mpv bundles FFmpeg with proprietary
        codecs (H.264/AAC), which the built-in QtWebEngine browser lacks."""
        url = (payload.get("url") or "").strip()
        if not url:
            return
        if getattr(self, "iptv_tab", None) is None:
            self._append_agent(
                "⚠ This build has no built-in video player — use the page's "
                "download option instead of in-app playback.")
            return
        headers = dict(payload.get("headers") or {})
        if payload.get("referrer"):
            headers.setdefault("Referer", payload["referrer"])
        if payload.get("cookies"):
            headers.setdefault("Cookie", payload["cookies"])
        self.showNormal()
        self.raise_()
        self.activateWindow()
        self.main_tabs.setCurrentWidget(self.iptv_tab)
        self.iptv_tab.play_web_stream(url, title=payload.get("title", ""), headers=headers)

    @staticmethod
    def _reveal_path(path: str) -> None:
        """Open a folder in Explorer or launch a file with its default app."""
        if sys.platform == "win32":
            import os as _os
            _os.startfile(path)  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            import subprocess
            subprocess.Popen(["open", path])
        else:
            import subprocess
            subprocess.Popen(["xdg-open", path])

    def _open_api_keys(self, page: str = "all") -> None:
        """Open one focused API Keys page."""
        dialog = APIKeysDialog(self.config, self, page=page)
        if dialog.exec() == QDialog.Accepted:
            self.config.to_file(self.config_path)
            self._reload_agent()
            iptv = getattr(self, "iptv_tab", None)
            if iptv is not None:
                iptv.reload_config(self.config)
            self._append_agent(f"**API settings saved** ({dialog.windowTitle()}).")

    # ------------------------------------------------------------------
    # Settings backup (File → Export/Import Settings)
    # ------------------------------------------------------------------

    def _ask_passphrase(self, title: str, confirm: bool) -> Optional[str]:
        pw, ok = QInputDialog.getText(self, title, tr('Passphrase:'), QLineEdit.Password)
        if not ok or not pw:
            return None
        if confirm:
            pw2, ok = QInputDialog.getText(
                self, title, tr('Confirm passphrase:'), QLineEdit.Password)
            if not ok:
                return None
            if pw != pw2:
                QMessageBox.warning(self, title, tr('Passphrases do not match.'))
                return None
        return pw

    def _export_settings(self) -> None:
        """Write the whole config to a passphrase-encrypted .dfc file."""
        path, _ = QFileDialog.getSaveFileName(
            self, "Export Settings",
            os.path.join(os.path.expanduser("~"), "DeepFluxSettings.dfc"),
            "DeepFlux Settings (*.dfc)")
        if not path:
            return
        pw = self._ask_passphrase("Export Settings", confirm=True)
        if pw is None:
            return
        try:
            # sanitized_dict: the shared in-box keys are re-injected from the
            # bundle on load — a backup file must not carry them out of the
            # app (they'd survive as plaintext once restored to config.json).
            payload = json.dumps(
                self.config.sanitized_dict(), ensure_ascii=False).encode("utf-8")
            Path(path).write_bytes(encrypt_settings(payload, pw))
        except OSError as exc:
            QMessageBox.warning(self, tr('Export Settings'),
                                f"Could not write the file:\n{exc}")
            return
        self._append_agent(
            f"**Settings exported** to `{path}` — passphrase-protected. "
            "Keep the file safe; it contains your API keys.")

    def _import_settings(self) -> None:
        """Replace the config from a .dfc backup; applies after a restart."""
        path, _ = QFileDialog.getOpenFileName(
            self, "Import Settings", "",
            "DeepFlux Settings (*.dfc);;All Files (*)")
        if not path:
            return
        try:
            blob = Path(path).read_bytes()
        except OSError as exc:
            QMessageBox.warning(self, tr('Import Settings'),
                                f"Could not read the file:\n{exc}")
            return
        pw = self._ask_passphrase("Import Settings", confirm=False)
        if pw is None:
            return
        try:
            payload = decrypt_settings(blob, pw)
            validate_settings(payload)
        except SettingsBackupError as exc:
            QMessageBox.warning(self, tr('Import Settings'), str(exc))
            return
        # The running app keeps its in-memory config; the imported file takes
        # effect on the next launch. Back up the current one first, and write
        # the replacement ATOMICALLY (a truncated config.json loads as {} and
        # silently wipes sources/keys — never write it in place,
        # review 2026-11-06).
        try:
            if os.path.exists(self.config_path):
                import shutil
                shutil.copy2(self.config_path, self.config_path + ".bak")
            _write_bytes_atomic(self.config_path, payload)
            # Reload the imported config into the LIVE object so background
            # writers (RSS worker, hourly Jackett sync, agent RSS persist)
            # persist the NEW settings instead of reverting the import on
            # their next tick (review 2026-11-06). Object identity is kept,
            # so the agent loop / tool registry keep working.
            _reload_config_in_place(self.config, self.config_path)
        except OSError as exc:
            QMessageBox.warning(self, tr('Import Settings'),
                                f"Could not replace the current settings:\n{exc}")
            return
        # Guard the freshly imported file for the modal's duration and for
        # both branches: closeEvent / the periodic browser-session save would
        # otherwise re-write the (previously stale) in-memory config.
        self._skip_config_save = True
        box = QMessageBox(self)
        box.setWindowTitle(tr('Import Settings'))
        box.setText(
            tr("Settings imported successfully.\n\n"
               "They take effect after a restart. Your previous settings were "
               "backed up next to the config file (config.json.bak)."))
        restart_btn = box.addButton(tr('Restart now'), QMessageBox.AcceptRole)
        box.addButton(tr('Later'), QMessageBox.RejectRole)
        box.exec()
        # closeEvent re-writes the in-memory config on exit; both branches
        # keep the flag set so the freshly imported file always survives
        # (review 2026-09-15; the in-memory config was reloaded from the
        # imported file above, so background writers are already safe).
        if box.clickedButton() is restart_btn:
            self._restart_app()
        else:
            self._append_agent("**Settings imported** — restart DeepFlux to apply them.")

    def _restart_app(self, skip_config_save: bool = True) -> None:
        """Restart the app.

        ``skip_config_save`` (the default) is the settings-import contract:
        closeEvent must NOT re-save the old in-memory config over the
        imported file. A restart that only activates something new — an
        installed yt-dlp release — passes False, so the session's settings
        are saved as usual."""
        self._skip_config_save = skip_config_save
        # Close FIRST and launch only when the close went through: closeEvent
        # may be declined (active transfers) and the app keeps running —
        # launching before the close would leave two DeepFlux windows.
        if not self.close():
            return
        if getattr(sys, "frozen", False):
            QProcess.startDetached(sys.executable, sys.argv[1:])
        else:
            QProcess.startDetached(
                sys.executable, [os.path.abspath(sys.argv[0]), *sys.argv[1:]])

    def _open_indexer_settings(self) -> None:
        """Open Indexer settings (Jackett)."""
        dialog = IndexerSettingsDialog(self.config, self)
        if dialog.exec() == QDialog.Accepted:
            self.config.to_file(self.config_path)
            self._reload_agent()
            status = "configured" if self.config.indexer.api_key else "not configured (per-source web search)"
            self._append_agent(f"**Jackett Settings saved.** Jackett: `{status}`.")
            # The user just (re)entered the key — sync the sources list now,
            # starting Jackett first if needed.
            self._start_jackett_sync(force=True)
            # A non-empty FlareSolverr URL is pushed into Jackett's own config
            # (admin API) in the background; an empty field never wipes a URL
            # the user may have set directly in Jackett's web UI.
            flare_url = self.config.indexer.flare_solverr_url
            if flare_url:
                def _push_flare() -> None:
                    from infra import jackett
                    try:
                        result = jackett.set_flaresolverr_url(self.config, flare_url)
                    except Exception as exc:  # set_flaresolverr_url already catches; belt+braces
                        result = {"success": False, "message": f"FlareSolverr config push failed: {exc}"}
                    self._agent_signals.event.emit({"type": "flaresolverr", **result})
                threading.Thread(target=_push_flare, daemon=True, name="flaresolverr-push").start()

    def _open_downloads_settings(self, page: str = "all") -> None:
        """Open one focused download settings page."""
        dialog = DownloadsSettingsDialog(self.config, self, page=page)
        if dialog.exec() == QDialog.Accepted:
            self.config.to_file(self.config_path)
            # Torrent rate limits apply live; listen port/connections need a restart.
            try:
                self.engine.set_rate_limits(
                    self.config.torrents.download_rate_limit_kb,
                    self.config.torrents.upload_rate_limit_kb,
                )
            except Exception:
                pass
            # Queue/concurrency and seeding limits also apply live.
            try:
                self.engine.set_queue_settings(
                    max_downloading_torrents=self.config.torrents.max_downloading_torrents,
                    max_seeding_torrents=self.config.torrents.max_seeding_torrents,
                    max_active_torrents=self.config.torrents.max_active_torrents,
                    max_queued_torrents=self.config.torrents.max_queued_torrents,
                    auto_manage_interval_seconds=self.config.torrents.auto_manage_interval_seconds,
                    seed_ratio_limit=self.config.torrents.seed_ratio_limit,
                    seed_time_limit_minutes=self.config.torrents.seed_time_limit_minutes,
                )
            except Exception:
                pass
            # Download-manager settings apply live too.
            try:
                self._dl_engine.update_settings(self.config.download)
            except Exception:
                pass
            self._append_agent(
                f"**{dialog.windowTitle()} saved.** Save path: `{self.config.default_save_path}`, "
                f"Max concurrent: `{self.config.download.max_concurrent}`, "
                f"Max connections: `{self.config.download.max_connections_per_download}`. "
                f"Torrent listen port / connection limit changes apply after restart."
            )

    def _clear_browser_history(self) -> None:
        answer = QMessageBox.question(
            self,
            tr('Clear Browsing History'),
            tr('Delete all locally stored browser history and address suggestions?'),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        self._browser_history.clear()
        self._browser_history_model.setStringList([])
        self.browser_profile.clearAllVisitedLinks()

    def _clear_browser_data(self) -> None:
        answer = QMessageBox.question(
            self,
            tr('Clear Browser Data'),
            tr('Delete persistent browser cookies and HTTP cache? You will be signed out of websites.'),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        self.browser_profile.cookieStore().deleteAllCookies()
        self.browser_profile.clearHttpCache()
        self._browser_cookies.clear()

    def _clear_browser_agent_permissions(self) -> None:
        self.config.browser.agent_content_permissions.clear()
        self.config.to_file(self.config_path)

    def _open_browser_settings(self, page: str = "all") -> None:
        """Open one focused browser settings page."""
        previous_extension = self.browser_extension_btn.isChecked()
        dialog = BrowserSettingsDialog(self.config, self, page=page)
        if dialog.exec() == QDialog.Accepted:
            self.config.to_file(self.config_path)
            self._browser_history.retention_days = self.config.browser.history_retention_days
            if not self.config.browser.history_enabled:
                self._browser_history_model.setStringList([])
            self.browser_adblock_btn.setChecked(self.config.browser.adblock_enabled)
            self.adblock_interceptor.set_enabled(self.config.browser.adblock_enabled)
            self._update_adblock_button_style()
            if previous_extension != self.config.browser.extension_enabled:
                self.browser_extension_btn.setChecked(self.config.browser.extension_enabled)
                self._toggle_extension()
            self._append_agent(
                f"**{dialog.windowTitle()} saved.** Homepage: `{self.config.browser.homepage}`.")

    def _open_iptv_settings(self) -> None:
        """Play-tab gear button: IPTV settings are split into focused pages —
        show a picker menu at the cursor."""
        menu = QMenu(self)
        menu.setStyleSheet(scale_qss("QMenu { background-color: #0b1120; color: #ffffff; border: 1px solid #1a2a4a; border-radius: 6px; padding: 4px; } QMenu::item { padding: 3px 20px; border-radius: 4px; } QMenu::item:selected { background-color: #1a2a4a; color: #ffffff; }"))
        chosen: Dict[str, Any] = {}
        for label, cls in IPTV_SETTINGS_PAGES:
            menu.addAction(tr(label), lambda _c=False, page_cls=cls: chosen.update(cls=page_cls))
        from PySide6.QtGui import QCursor
        menu.exec(QCursor.pos())
        cls = chosen.get("cls")
        if cls is not None:
            self._open_iptv_page(cls)

    def _open_iptv_page(self, dialog_cls) -> None:
        """Open one IPTV settings page and persist on OK.

        A page that declares ``wants_manager`` gets the Play tab's running
        manager (stream checks, health tallies, account facts)."""
        needs_manager = (dialog_cls is IPTVMetadataDialog
                         or getattr(dialog_cls, "wants_manager", False))
        if needs_manager:
            dialog = dialog_cls(self.config, self, manager=self.iptv_tab.manager)
        else:
            dialog = dialog_cls(self.config, self)
        if dialog_cls is IPTVMetadataDialog:
            # The cache page needs the live manager for disk stats + the
            # delete-all button, and the grid must drop its in-memory artwork
            # memos when a clear lands.
            dialog.cache_cleared.connect(self.iptv_tab.reset_artwork_state)
        if hasattr(dialog, "health_changed"):
            # A stream check changed verdicts: tiles and rows repaint.
            dialog.health_changed.connect(self.iptv_tab.refresh_health)
        if hasattr(dialog, "guide_changed"):
            # A guide mapping changed: tiles and rows ask for their Now line.
            dialog.guide_changed.connect(self.iptv_tab.refresh_guide)
        if dialog.exec() == QDialog.Accepted:
            self.config.to_file(self.config_path)
            # Re-apply config to the running IPTV tab (sources, TMDb key, etc.).
            self.iptv_tab.reload_config(self.config)
            self._append_agent(
                f"**IPTV Settings saved** ({dialog.windowTitle()}). "
                f"Sources: `{len(self.config.iptv.sources)}`, "
                f"Player: `{self.config.iptv.preferred_player}`, "
                f"TMDb: {'configured' if self.config.iptv.tmdb_api_key else 'not set (TVmaze fallback)'}."
            )

    # -- IPTV exports (iptv.export) -------------------------------------------
    # Both files carry the providers' stream addresses — an Xtream one holds
    # the account's username and password — so the user is told so before
    # choosing where anything goes, every time.
    def _export_iptv_lineup(self) -> None:
        """Play → Export Lineup: what the Play tab lists, as one M3U playlist."""
        from iptv import export as iptv_export
        try:
            text = iptv_export.m3u_text(self.iptv_tab.manager)
        except Exception:
            logger.exception("lineup export could not be prepared")
            QMessageBox.warning(self, tr("Export Lineup"), tr("The lineup could not be prepared."))
            return
        if "#EXTINF:" not in text:
            QMessageBox.information(
                self, tr("Export Lineup"),
                tr("Nothing to export yet — no source is loaded in the Play tab."))
            return
        if QMessageBox.question(self, tr("Export Lineup"), tr(
                "The exported playlist carries the stream addresses of your providers. "
                "For an Xtream source, every address includes your username and "
                "password. Share the file carefully.")) != QMessageBox.Yes:
            return
        path, _ = QFileDialog.getSaveFileName(
            self, tr("Export Lineup"),
            os.path.join(os.path.expanduser("~"), "DeepFlux.m3u"),
            tr("M3U playlist (*.m3u *.m3u8)"))
        if not path:
            return
        try:
            with open(path, "w", encoding="utf-8", newline="\n") as f:
                f.write(text)
        except OSError as exc:
            QMessageBox.warning(self, tr("Export Lineup"), tr(
                "The file could not be written: {error}").format(error=exc))
            return
        QMessageBox.information(self, tr("Export Lineup"), tr(
            "Saved {n} entries to {path}.").format(n=text.count("#EXTINF:"), path=path))

    def _export_iptv_favorites(self) -> None:
        """Play → Export Favorites: one .strm file per favorite (a series: a
        folder with one per episode), in a new \"DeepFlux Favorites\" folder
        inside the folder the user picks."""
        from iptv import export as iptv_export
        manager = self.iptv_tab.manager
        try:
            files = iptv_export.strm_files(manager)
        except Exception:
            logger.exception("favorites export could not be prepared")
            files = []
        if not files:
            QMessageBox.information(
                self, tr("Export Favorites"),
                tr("Nothing to export yet — mark some channels or movies as favorites first."))
            return
        if QMessageBox.question(self, tr("Export Favorites"), tr(
                "Each favorite becomes a small .strm file holding its stream address — "
                "for an Xtream favorite, that address includes your username and "
                "password. Share the folder carefully.")) != QMessageBox.Yes:
            return
        parent = QFileDialog.getExistingDirectory(
            self, tr("Export Favorites — choose the folder that will hold “DeepFlux Favorites”"),
            os.path.expanduser("~"))
        if not parent:
            return
        folder = os.path.join(parent, "DeepFlux Favorites")
        failures: list = []
        try:
            written = iptv_export.write_strm(manager, folder, failures=failures)
        except OSError as exc:
            QMessageBox.warning(self, tr("Export Favorites"), tr(
                "The files could not be written: {error}").format(error=exc))
            return
        note = (" " + tr("{n} could not be written — {error}").format(
            n=len(failures), error=failures[0]) if failures else "")
        QMessageBox.information(self, tr("Export Favorites"), tr(
            "Saved {n} file(s) to {path}.").format(n=len(written), path=folder) + note)

    def _open_sources(self) -> None:
        """Open the Sources management dialog."""
        dialog = SourcesDialog(self.config, self)
        if dialog.exec() == QDialog.Accepted:
            self.config.to_file(self.config_path)
            self._reload_agent()
            count = len(self.config.sources.sources)
            enabled = sum(1 for s in self.config.sources.sources if s.enabled)
            self._append_agent(
                f"**Sources updated.** {enabled}/{count} sources enabled. "
                f"Jackett integration: {'on' if self.config.sources.use_jackett else 'off'}."
            )

    def _open_help(self) -> None:
        """Open the comprehensive user guide."""
        dialog = HelpDialog(self)
        dialog.exec()

    def _open_about(self) -> None:
        """Open the About dialog."""
        dialog = AboutDialog(self)
        dialog.exec()

    def _reload_agent(self) -> None:
        """Recreate the LLM client and agent loop with the current config."""
        try:
            self.agent.cancel()
            self.agent.stop_watchdog()
            self.tools.shutdown()
        except Exception:
            pass
        # Stash the live conversation so the rebuilt loop below resumes it
        # (task sessions own their history — a settings change must not
        # silently reset the open task's context).
        self._prev_agent_history = list(getattr(self.agent, "history", []) or [])
        self.tools = ToolRegistry(self.engine, self.config, dl_engine=self._dl_engine,
                                  enable_iptv_tools=_PLAY_TAB_SUPPORTED)
        if getattr(self, "_iptv_bridge", None) is not None:
            self.tools.set_iptv_bridge(self._iptv_bridge)
        if getattr(self, "_browser_bridge", None) is not None:
            self.tools.set_browser_bridge(self._browser_bridge)
        if getattr(self, "_commander_bridge", None) is not None:
            self.tools.set_commander_bridge(self._commander_bridge)
        self.agent = AgentLoop(
            self.engine, self.config, tools=self.tools,
            on_event=lambda evt: self._agent_signals.event.emit(evt),
        )
        # Keep the CURRENT task's LLM context across a settings reload —
        # the loop is recreated but the conversation it belongs to isn't.
        self.agent.history = list(getattr(self, "_prev_agent_history", []) or [])
        self._prev_agent_history = []
        if self.config.watchdog.enabled:
            self.agent.start_watchdog()
        self._rss_monitor = RSSMonitor(self.config.rss)
        logger.info("Agent reloaded with provider=%s", self.config.llm.provider)
        # Provider switch to/from local: bring the llama.cpp server in line
        # with the (possibly different) model in the background.
        if self.config.llm.provider == "local":
            threading.Thread(target=self._local_model_worker, daemon=True,
                             name="local-model-reload").start()

    # ------------------------------------------------------------------
    # RSS feeds
    # ------------------------------------------------------------------

    def _open_rss_dialog(self) -> None:
        """Open the RSS feed management dialog."""
        dialog = RSSDialog(self.config, self)
        if dialog.exec() == QDialog.Accepted:
            # Save config to disk.
            self.config.to_file(self.config_path)
            # Update the RSS monitor with the new config.
            self._rss_monitor = RSSMonitor(self.config.rss)
            feed_count = len(self.config.rss.feeds)
            self._append_agent(
                "**RSS feeds updated.**\n\n"
                "| # | Name | Mode | Category |\n"
                "|---|------|------|----------|\n" +
                "\n".join(
                    f"| {i+1} | {f.name or f.url} | {'Auto-download' if f.mode == 'auto_download' else 'Monitor'} | {f.category} |"
                    for i, f in enumerate(self.config.rss.feeds)
                ) +
                f"\n\n**Total feeds:** {feed_count}"
            )
            # Check if "Check Now" was requested — open the viewer window.
            if getattr(dialog, "_check_requested", False):
                self._open_rss_viewer()

    def _check_rss_feeds(self) -> None:
        """Background RSS check. Auto-downloads from auto_download feeds.
        For monitor feeds, just emits a notification — does NOT mark items as seen
        (so the agent can still show them when the user asks)."""
        if not self.config.rss.feeds:
            return
        # Overlap guard: a worker with a few dead feeds can run for minutes
        # (6 redirect hops × 30s timeouts each) — a second concurrent worker
        # saw the same new items before either marked them seen and
        # auto-downloaded everything twice (review 2026-09-15).
        if self._rss_worker is not None and self._rss_worker.is_alive():
            logger.info("RSS check already running — skipping this tick")
            return

        def _worker():
            try:
                self._check_rss_feeds_inner()
            finally:
                self._rss_worker = None

        self._rss_worker = threading.Thread(target=_worker, daemon=True)
        self._rss_worker.start()

    def _check_rss_feeds_inner(self) -> None:
            for feed in list(self.config.rss.feeds):
                try:
                    result = self._rss_monitor.check_feed(feed)
                    if result.get("error"):
                        logger.warning("RSS check failed for %s: %s", feed.url, result["error"])
                        continue

                    new_items = result.get("items", [])
                    if not new_items:
                        continue

                    feed_name = feed.name or feed.url

                    if feed.mode == "auto_download":
                        # Auto-download all new items with magnet/torrent links.
                        ok_items = []
                        for item in new_items:
                            magnet = item.get("magnet_uri", "")
                            torrent_url = item.get("torrent_url", "")
                            try:
                                if magnet:
                                    self.tools.call("add_magnet", {
                                        "uri": magnet,
                                        "save_path": self.config.default_save_path,
                                        "category": feed.category,
                                    })
                                    ok_items.append(item)
                                elif torrent_url:
                                    # Route the URL through the tool's own
                                    # validated path (per-hop redirect checks,
                                    # private-target rejection, 32 MiB cap) —
                                    # the bare requests.get here was the one
                                    # RSS sink without them (2026-11-09 review).
                                    res = self.tools.call("add_torrent_file", {
                                        "path": torrent_url,
                                        "save_path": self.config.default_save_path,
                                        "category": feed.category,
                                    })
                                    if isinstance(res, dict) and res.get("success"):
                                        ok_items.append(item)
                            except Exception as exc:
                                logger.warning("Auto-download failed for %s: %s", item.get("title", ""), exc)

                        # Mark only SUCCESSFULLY downloaded items as seen —
                        # failures used to be marked too and were then never
                        # retried nor shown again (silent loss; the agent's
                        # download_from_feed already had it right).
                        if ok_items:
                            self._rss_monitor.mark_seen(feed, ok_items)

                        if ok_items:
                            self._agent_signals.event.emit({
                                "type": "rss_auto_download",
                                "feed": feed_name,
                                "count": len(ok_items),
                            })
                    else:
                        # Monitor mode: do NOT mark items as seen — leave them
                        # for the agent/user to view later. Just notify.
                        self._agent_signals.event.emit({
                            "type": "rss_monitor",
                            "feed": feed_name,
                            "new_items": len(new_items),
                        })

                except Exception as exc:
                    logger.error("RSS check error for %s: %s", feed.url, exc)

            # Save config (updates seen_items for auto-download feeds).
            try:
                self.config.to_file(self.config_path)
            except Exception:
                pass

    def _open_rss_viewer(self) -> None:
        """Open the RSS viewer window with all feed items in a browsable table."""
        viewer = RSSViewer(self.config, self.tools, self)
        viewer.exec()

    def _check_incomplete_torrents(self) -> None:
        """On startup, restore the torrents of the previous session.

        Always — no question (owner decision 2026-12-30: the app used to ask
        "would you like to restore them?" on every start, and the answer was
        always yes)."""
        entries = self._state_manager.load_state()
        if not entries:
            return
        incomplete = [e for e in entries
                      if e.get("state") not in ("finished", "seeding") and e.get("progress", 0) < 1.0]
        # Completed torrents are restored too (paused) when enabled in settings.
        if self.config.torrents.restore_completed:
            completed = [e for e in entries if e not in incomplete]
        else:
            completed = []
        to_restore = incomplete + completed
        if not to_restore:
            self._state_manager.clear_state()
            return
        self._restore_torrents(to_restore)

    def _restore_torrents(self, entries: List[Dict[str, Any]]) -> None:
        """Re-add torrents from saved state, using fast-resume data when present."""
        restored = 0
        failed = 0
        for entry in entries:
            info_hash = entry.get("info_hash", "")
            save_path = entry.get("save_path", self.config.default_save_path)
            category = entry.get("category", "Other")
            magnet_uri = entry.get("magnet_uri", "")
            torrent_file = entry.get("torrent_file", "")
            # Completed torrents come back paused; interrupted ones keep their
            # previous paused state too.
            was_complete = entry.get("state") in ("finished", "seeding") or entry.get("progress", 0) >= 1.0
            paused = bool(entry.get("paused")) or was_complete
            resume = self._state_manager.load_resume_data(info_hash)

            try:
                # Prefer the stored .torrent file (more reliable than magnet for resume).
                stored_path = self._state_manager.get_stored_torrent_path(info_hash)
                if stored_path:
                    self.engine.add_torrent_file(stored_path, save_path, category, paused=paused, resume=resume)
                    restored += 1
                    continue
                # Fall back to the stored magnet URI if we saved one.
                stored_magnet = self._state_manager.get_stored_magnet_uri(info_hash)
                if stored_magnet:
                    self.engine.add_magnet(stored_magnet, save_path, category, paused=paused, resume=resume)
                    restored += 1
                    continue
                if magnet_uri:
                    self.engine.add_magnet(magnet_uri, save_path, category, paused=paused, resume=resume)
                    restored += 1
                    continue
                if torrent_file and os.path.isfile(torrent_file):
                    self.engine.add_torrent_file(torrent_file, save_path, category, paused=paused, resume=resume)
                    restored += 1
                    continue
                failed += 1
                logger.warning("Cannot restore torrent %s: no magnet or torrent file", info_hash)
            except Exception as exc:
                failed += 1
                logger.warning("Failed to restore torrent %s: %s", info_hash, exc)

        if restored > 0:
            self._append_agent(
                f"**Resumed {restored} download(s) from your last session.**\n\n" +
                (f"Failed to restore {failed}." if failed else "")
            )
        # Clear the state — it will be re-saved on next close.
        self._state_manager.clear_state()
        self._refresh()

    def _save_torrent_state(self) -> None:
        """Save current torrent state to disk for next session."""
        try:
            torrents = self.engine.list_torrents()
            for t in torrents:
                info_hash = t.get("info_hash", "")
                if not info_hash:
                    continue
                # Store .torrent files for torrents added via file.
                torrent_file = t.get("torrent_file", "")
                if torrent_file and os.path.isfile(torrent_file):
                    self._state_manager.store_torrent_file(torrent_file, info_hash)
                # Persist magnet URIs so we can always restore after a crash.
                magnet_uri = t.get("magnet_uri", "")
                if magnet_uri:
                    self._state_manager.store_magnet_uri(info_hash, magnet_uri)
            self._state_manager.save_state(torrents)
        except Exception as exc:
            logger.warning("Failed to save torrent state: %s", exc)

    def _persist_torrent_state(self) -> None:
        """Crash-safe background save: resume data + torrent state + metadata."""
        try:
            resume = self.engine.export_resume_data(timeout=5)
            self._state_manager.save_resume_data(resume)
        except Exception as exc:
            logger.warning("Failed to export resume data: %s", exc)
        self._save_torrent_state()

    def closeEvent(self, event) -> None:
        # Closing the window (X) quits the app — no background instance is
        # left running in the tray.
        # Persist the open task first — every save before this covered
        # completed turns; this one captures anything still unsaved.
        self._save_current_session()
        tb = getattr(self, "_taskbar", None)
        if tb is not None:
            try:
                tb.release()
            except Exception:
                pass
            self._taskbar = None

        # Confirm before quitting with active transfers — EXCEPT during an
        # update: the apply dialog already spelled out the consequences.
        try:
            active_t = sum(
                1 for t in self.engine.list_torrents()
                if t.get("state") == "downloading" and not t.get("paused")
            )
            active_d = sum(
                1 for j in self._dl_engine.list_jobs()
                if j.status.value in ("downloading", "queued")
            )
        except Exception:
            active_t = active_d = 0
        if (active_t or active_d) and not self._update_in_progress:
            reply = QMessageBox.question(
                self, tr('Quit DeepFlux'),
                f"{active_t + active_d} transfer(s) still in progress "
                f"({active_t} torrents, {active_d} downloads).\n\n"
                "They will resume next time you launch the app. Quit anyway?",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
            )
            if reply != QMessageBox.Yes:
                event.ignore()
                return

        # Stop an in-progress voice recording so the mic handle is released.
        if getattr(self, "_voice_rec", None) is not None and self._voice_rec.recording:
            self._voice_rec.stop()

        # Stop the local llama.cpp server we own (loopback-only child of
        # this app; force-kill exits skip this, and the next boot's
        # reap_orphan cleans up the leftover). force on the UPDATE exit:
        # an adopted stateless server keeps install-dir DLLs mapped and
        # makes the installer cancel on a locked file (live 2026-10-20).
        try:
            from infra import local_model
            local_model.stop_server(
                force=getattr(self, "_update_in_progress", False))
        except Exception:
            pass

        # Best-effort telemetry "leaving" note — never blocks the quit.
        try:
            from infra import telemetry
            telemetry.stop_heartbeat()
        except Exception:
            pass

        # Stop the Agent-tab background music — a live libmpv handle at
        # interpreter shutdown is the exit-crash class (owner 2026-11-18).
        try:
            from gui import agent_music
            agent_music.controller().shutdown()
        except Exception:
            pass

        # Persist window geometry + active tab. Skipped when an imported
        # settings file is pending — the old in-memory config must not
        # overwrite it on the way out.
        if not getattr(self, "_skip_config_save", False):
            try:
                self._persist_browser_session()
                self.config.ui_geometry = bytes(self.saveGeometry().toBase64()).decode("ascii")
                self.config.ui_last_tab = self.main_tabs.currentIndex()
                self.config.ui_agent_panel = self.agent_panel.isVisible()
                self._save_splitters()
                self.commander_tab.persist_pane_paths()
                self.config.to_file(self.config_path)
            except Exception as exc:
                logger.warning("Failed to persist UI state: %s", exc)

        # Export fast-resume data first so the next launch skips hash rechecks.
        # Short timeout on purpose (2026-11-17 study F5): the method default
        # is 15 s — a straggler alert must never stretch the visible close.
        try:
            self._state_manager.save_resume_data(
                self.engine.export_resume_data(timeout=3.0))
        except Exception as exc:
            logger.warning("Failed to export resume data: %s", exc)
        # Save torrent state before closing.
        self._save_torrent_state()
        self.timer.stop()
        try:
            self._torrent_save_timer.stop()
        except Exception:
            pass
        try:
            self._rss_timer.stop()
        except Exception:
            pass
        self.agent.cancel()
        self.agent.stop_watchdog()
        self.tools.shutdown()
        self.engine.stop()
        # Stop download manager.
        try:
            self._dl_api.stop()
            self._dl_engine.stop()
        except Exception:
            pass
        # Stop IPTV subsystem (player backend + background threads + cache).
        try:
            iptv = getattr(self, "iptv_tab", None)
            if iptv is not None:
                iptv.shutdown()
        except Exception:
            pass
        # Stop the room page (best-effort graceful leave via the portal's
        # pagehide handler).
        try:
            self.room_tab.shutdown()
        except Exception:
            pass
        # Stop System Health sampling for good (it is already gated to the
        # tab being current, but shutdown must be explicit at exit).
        try:
            self.system_health_tab.shutdown()
        except Exception:
            pass
        # A fullscreened browser view is a parentless top-level window —
        # destroy it so it can't outlive the main window and block the quit.
        if self._browser_fs_state is not None:
            self._browser_fs_state[0].hide()
            self._browser_fs_state[0].deleteLater()
            self._browser_fs_state = None
        event.accept()


def run_gui(config_path: Optional[str] = None, open_targets: Optional[List[str]] = None) -> int:
    # Register the deepflux:// custom URL scheme BEFORE any QWebEngineProfile
    # is created (Chromium locks the scheme list at profile-init time).
    register_deepflux_scheme()
    app = QApplication(sys.argv)
    app.setApplicationName("Deeptorrent")
    # UI language, font size AND text color theme are fixed for the whole
    # process BEFORE any widget builds its labels / any stylesheet is applied
    # (restart-to-apply; gui/i18n + gui/fonts contracts) — so the config
    # loads first, then the bundled fonts (identical text metrics on every
    # machine, scaled).
    from gui.i18n import set_language
    from config import DeeptorrentConfig as _Cfg
    _cfg_path = config_path or _Cfg.default_config_path()
    _cfg_existed = os.path.isfile(_cfg_path)
    _cfg = _Cfg.from_file(_cfg_path)
    from gui.fonts import load_app_fonts, set_font_scale, set_text_theme
    set_font_scale(_cfg.ui_font_size)
    set_text_theme(_cfg.ui_text_theme)
    load_app_fonts(app)
    # Fresh frozen-Linux installs have no installer to seed the sample
    # playlist — apply the same seed the Inno postinstall step writes.
    try:
        from infra.first_run import maybe_seed_fresh_install
        maybe_seed_fresh_install(_cfg, _cfg_path, _cfg_existed)
    except Exception:
        logger.debug("first-run seed skipped", exc_info=True)
    set_language(_cfg.ui_language)
    window = MainWindow(config_path=config_path)
    # Freeze the startup object graph (2026-11-06 forensic): the frozen
    # build's GC re-scans of this enormous graph native-AV'd in innocent
    # code (PyInstaller archive extract during lazy imports, EPG XML parse)
    # across several builds. Freezing keeps the collector off the early
    # objects; everything created afterwards is still collected normally.
    # collect() FIRST (2026-11-07 audit): any cyclic garbage still alive at
    # this instant would otherwise be frozen into the permanent generation
    # and leak for the whole session. (Honesty note: this is a band-aid
    # against the documented environment-level heap/layout AV family, not
    # a cure — crashes continued across builds with it in place.)
    try:
        import gc
        gc.collect()
        gc.freeze()
    except Exception:
        logger.debug("gc.freeze skipped", exc_info=True)
    window.show()
    # Background music starts ON (owner 2026-11-18) unless turned off — a
    # beat after first paint, and never on association launches (their
    # target may be media, and media wins over music by contract).
    if not open_targets:
        def _music_autostart() -> None:
            try:
                from gui.agent_music import maybe_autostart
                maybe_autostart(_cfg)
            except Exception:
                logger.debug("music autostart failed", exc_info=True)
        QTimer.singleShot(800, _music_autostart)
    # Targets passed on the command line (file associations / "Open with").
    # 0 ms (was a fixed 500 ms in ≤7.7): the window is up after show(); the
    # dispatch itself raises/activates, so no settle delay is needed — every
    # association-open saves half a second (FAST_VIDEO_OPEN_STUDY.md C2).
    for t in (open_targets or []):
        QTimer.singleShot(0, lambda t=t: window.open_target(t))
    return app.exec()
