"""Mini player (7.8) — the default lightweight boot surface.

Covers: the boot-mode decision (main.py::_decide_boot), the config section
roundtrip, the window's idle/playing states, the staged morph to the full
app (monotonic progress + all tabs + ControlAPI port handoff), the reverse
morph, control-API open routing, and the graceful-shutdown handoff when
closing the mini window while the full app is hidden.

Offscreen like the other GUI tests; conftest's autouse fixtures keep every
config/state path in a per-test temp dir.
"""
from __future__ import annotations

import os
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault(
    "QTWEBENGINE_CHROMIUM_FLAGS", "--disable-gpu --no-sandbox")

import pytest

from config import DeeptorrentConfig


# --------------------------------------------------------------------------
# Boot decision (pure function, no Qt)
# --------------------------------------------------------------------------

def test_decide_boot_defaults_to_mini():
    import main
    assert main._decide_boot([], True) == "mini"
    assert main._decide_boot(["C:/x/video.mp4"], True) == "mini"
    assert main._decide_boot(["C:/x/song.flac", "C:/y/a.mkv"], True) == "mini"
    # A video with a MISSING file still goes mini (name says media; the
    # player surfaces "cannot open" instead of the full app's agent error).
    assert main._decide_boot(["C:/gone/movie.mp4"], True) == "mini"


def test_decide_boot_routes_non_media_to_full():
    import main
    assert main._decide_boot(["magnet:?xt=urn:btih:X"], True) == "full"
    assert main._decide_boot(["C:/x/movie.torrent"], True) == "full"
    assert main._decide_boot(["https://example.com/page"], True) == "full"
    assert main._decide_boot(["C:/x/page.html"], True) == "full"
    # Mixed targets: one non-media item drags everything to the full app.
    assert main._decide_boot(["C:/x/video.mp4", "magnet:?xt=urn:btih:X"],
                             True) == "full"
    # Scheme targets whose STRING ends in a media extension (magnet dn=
    # names, direct media URLs) must NOT boot the mini player.
    assert main._decide_boot(
        ["magnet:?xt=urn:btih:X&dn=movie.mp4"], True) == "full"
    assert main._decide_boot(["https://example.com/v.mp4"], True) == "full"
    assert main._decide_boot(["http://example.com/v.mkv"], True) == "full"


def test_decide_boot_unsupported_platform_is_full():
    import main
    # macOS has no embedded player — the full app boots as before.
    assert main._decide_boot([], False) == "full"
    assert main._decide_boot(["C:/x/video.mp4"], False) == "full"


def test_forward_probe_covers_the_configured_control_port(tmp_path, monkeypatch):
    """2026-11-17 study F6: the second-instance forward used to probe only
    the hardcoded 53742–53751 range — a configured control_api_port outside
    it was invisible, so the 'open' booted a whole second app instead of
    forwarding. The probe must try the CONFIGURED port first."""
    import json as _json
    import main

    opened = []

    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self):   # /api/health
            self.send_response(200)
            self.end_headers()

        def do_POST(self):  # /api/open
            opened.append(self.path)
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            self.send_response(200)
            self.end_headers()

        def log_message(self, *a):   # silence the test run
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    server.timeout = 0.05
    import threading as _threading
    _threading.Thread(target=server.serve_forever,
                      kwargs={"poll_interval": 0.05}, daemon=True).start()
    try:
        monkeypatch.setattr(main, "_load_control_token", lambda: "t" * 40)
        cfg_path = tmp_path / "config.json"
        cfg_path.write_text(_json.dumps(
            {"download": {"control_api_port": port}}), encoding="utf-8")

        assert main._forward_to_running_instance(
            ["C:/x/video.mp4"], config_path=str(cfg_path)) is True
        # The configured port answered the open.
        assert opened and opened[0] == "/api/open"

        # Without a listener anywhere (ports pinned to nothing), the forward
        # declines and the caller boots its own GUI.
        assert main._forward_to_running_instance(
            ["C:/x/video.mp4"], ports=[port + 7]) is False
    finally:
        server.shutdown()
        server.server_close()


def test_main_module_stays_light():
    """The whole point of the fast path: importing main must NOT drag the
    engine/agent/gui chains (regression guard for the 7.8 restructure)."""
    import subprocess
    import sys
    code = (
        "import sys, main; "
        "heavy = [m for m in sys.modules if m.split('.')[0] in "
        "('gui', 'agent', 'engine', 'dlmgr', 'requests', 'urllib3', 'PySide6')]; "
        "assert not heavy, heavy[:5]"
    )
    env = dict(os.environ, PYTHONPATH=os.path.dirname(os.path.dirname(
        os.path.abspath(__file__))))
    # -S skips site (and with it the venv's sitecustomize.py — the Qt-first
    # ASLR-dice guard from 2026-11-21 imports PySide6.QtCore in EVERY
    # subprocess, which would false-positive this assertion). PYTHONPATH is
    # honored regardless of -S, and main's module level is stdlib-only, so
    # the import itself is unaffected. First hit at the 9.4 gate (2026-11-22)
    # — the 9.3 gate predates the guard.
    proc = subprocess.run([sys.executable, "-S", "-c", code], env=env,
                          capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, proc.stderr


def test_gui_package_stays_light_for_mini_boot():
    """Regression (review finding 1): importing gui.mini_player executes the
    gui package __init__ FIRST — an eager `from .main_window import …`
    there silently dragged the ENTIRE heavy chain (QtWebEngine, engine,
    agent) into the fast boot. The package must stay lazy."""
    import subprocess
    import sys
    code = (
        "import sys; import gui.mini_player; "
        "banned = ('gui.main_window', 'PySide6.QtWebEngineWidgets', "
        "'PySide6.QtWebEngineCore', 'engine', 'agent', 'dlmgr', 'requests'); "
        "leaked = [m for m in banned if m in sys.modules]; "
        "assert not leaked, leaked"
    )
    env = dict(os.environ, PYTHONPATH=os.path.dirname(os.path.dirname(
        os.path.abspath(__file__))))
    proc = subprocess.run([sys.executable, "-c", code], env=env,
                          capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, proc.stderr


# --------------------------------------------------------------------------
# Config section
# --------------------------------------------------------------------------

def test_mini_player_config_roundtrip(tmp_path):
    cfg = DeeptorrentConfig()
    cfg.mini_player.volume = 42
    cfg.mini_player.muted = True
    cfg.mini_player.geometry = "QUJD"
    cfg.mini_player.last_folder = "D:/videos"
    path = str(tmp_path / "config.json")
    cfg.to_file(path)
    loaded = DeeptorrentConfig.from_file(path)
    assert loaded.mini_player.volume == 42
    assert loaded.mini_player.muted is True
    assert loaded.mini_player.geometry == "QUJD"
    assert loaded.mini_player.last_folder == "D:/videos"


def test_mini_player_config_filters_unknown_and_clamps(tmp_path):
    import json
    path = str(tmp_path / "config.json")
    # Write a hand-edited section: unknown key + out-of-range volume.
    payload = {"mini_player": {"volume": 500, "muted": "yes", "hax": 1}}
    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f)
    loaded = DeeptorrentConfig.from_file(path)
    assert loaded.mini_player.volume == 100      # clamped
    assert loaded.mini_player.muted is True      # truthy
    assert not hasattr(loaded.mini_player, "hax")  # unknown key dropped


# --------------------------------------------------------------------------
# Window states (stub backend — no libmpv needed)
# --------------------------------------------------------------------------

class _StubBackend:
    name = "stub"

    def __init__(self):
        self.played = []
        self.stops = 0
        self.mutes = []        # every set_mute call, in order
        self.volumes = []
        self.loop_file = None  # last set_loop_file value

    def play(self, url, headers=None):
        self.played.append(url)

    def stop(self):
        self.stops += 1

    def pause(self): pass

    def resume(self): pass

    def seek(self, s): pass

    def seek_by(self, d): pass

    def set_volume(self, v):
        self.volumes.append(v)

    def set_mute(self, m):
        self.mutes.append(bool(m))

    def set_loop_file(self, enabled):
        self.loop_file = bool(enabled)

    def set_hwdec(self, h): pass

    def destroy(self): pass


@pytest.fixture()
def qapp():
    from PySide6.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    yield app


@pytest.fixture()
def mini(qapp, tmp_path, monkeypatch):
    import gui.mini_player as mp
    from gui.mini_player import MiniPlayerWindow
    cfg_path = str(tmp_path / "config.json")
    cfg = DeeptorrentConfig()
    cfg.stats.ping_enabled = False
    # Music autostart is UNCONDITIONAL since 2026-11-19 (owner: "it should
    # start white and playing"), so the config can no longer suppress it —
    # tests that don't opt in neutralize the autostart seam instead, or a
    # completed morph would spin up a real mpv instance.
    import gui.agent_music as _am
    monkeypatch.setattr(_am, "maybe_autostart", lambda cfg: False)
    cfg.to_file(cfg_path)
    stub = _StubBackend()
    win = MiniPlayerWindow(DeeptorrentConfig.from_file(cfg_path), cfg_path,
                           backend_factory=lambda: stub)
    mp._MINI_WINDOW = win   # production: run_mini_player owns this global
    yield win, stub, mp
    if mp._MINI_WINDOW is win:
        mp._MINI_WINDOW = None
    win._morphing = False   # never leave the guard latched on a failure


def test_idle_state_is_default(mini):
    win, stub, mp = mini
    win.show()
    assert win._stack.currentWidget() is win._idle_page
    # The owner banner resolves (dev tree; frozen ships it via app.spec).
    assert not win._idle_bg._banner.isNull()


def test_idle_banner_fits_whole_window(mini):
    """Owner 2026-11-10/11: the banner must be FULLY visible — fitted, never
    cropped (object-fit: contain), scaled as large as the window allows,
    black bars where the window's shape differs. Earlier attempts pinned
    (a) a sibling background widget that never resized with the window
    (small logo top-left) and (b) a crop/cover fill — both rejected. This
    test resizes the WINDOW and asserts the real path."""
    from PySide6.QtWidgets import QApplication
    win, _, _ = mini
    win.show()
    bg = win._idle_bg
    banner = bg._banner
    if banner.isNull():
        pytest.skip("banner art not present in this tree")
    win.resize(680, 440)
    QApplication.instance().processEvents()
    # The banner widget (the idle page) fills the stacked page.
    assert bg.width() >= 678 and bg.height() >= 438, \
        f"banner widget is {bg.width()}x{bg.height()}, not the whole window"
    scaled = bg._scaled
    # Fit: the WHOLE image is inside the viewport, one axis exactly matches,
    # aspect preserved (the wide banner fills the width, letterboxes top and
    # bottom in a 680x440 window).
    assert scaled.width() <= bg.width() and scaled.height() <= bg.height()
    assert scaled.width() == bg.width() or scaled.height() == bg.height()
    src_ar = banner.width() / banner.height()
    out_ar = scaled.width() / scaled.height()
    assert abs(src_ar - out_ar) < 0.02


def test_arrow_keys_seek_and_focus_returns_to_window(mini, tmp_path):
    """←/→ must seek ±10 s no matter what was clicked last: sliders never
    take focus and every transport click re-seats focus on the window (the
    PlayerWidget focus-stranding lesson)."""
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication

    win, stub, _ = mini
    app = QApplication.instance()
    win.show()
    media = str(tmp_path / "k.mp4")
    with open(media, "wb") as f:
        f.write(b"v" * 256)
    win.open_media(media)
    app.processEvents()

    # Sliders must never own the keyboard.
    assert int(win.seek.focusPolicy() & Qt.FocusPolicy.StrongFocus) == 0
    assert int(win.vol.focusPolicy() & Qt.FocusPolicy.StrongFocus) == 0

    # Arrow keys reach the window and drive the backend.
    seeks = []
    stub.seek_by = lambda d: seeks.append(d)
    QTest.keyClick(win, Qt.Key.Key_Left)
    QTest.keyClick(win, Qt.Key.Key_Right)
    assert seeks == [-10, 10]

    # After a transport click, focus returns to the window so Space/F/
    # arrows keep working (offscreen QPA still tracks focusWidget).
    QTest.mouseClick(win._play_btn, Qt.MouseButton.LeftButton)
    app.processEvents()
    assert QApplication.focusWidget() is win


def test_open_media_plays_and_updates_transport(mini, tmp_path):
    win, stub, _ = mini
    media = str(tmp_path / "movie.mp4")
    with open(media, "wb") as f:
        f.write(b"v" * 1024)
    win.open_media(media)
    assert stub.played == [media]
    assert win._stack.currentWidget() is win._video_page
    assert "movie.mp4" in win.windowTitle()
    win._on_position(12.0, 120.0)
    assert win.seek.maximum() == 120
    assert win._time_lbl.text().startswith("0:12")


def test_opening_overlay_is_never_read_as_markup(mini):
    """(Found while verifying the 10.0 hotfix — measured.) QLabel guesses per
    text whether it is markup: "Opening <name>…" with a media name like
    `<img src='file:///…'>` or `<span style='font-size:400pt'>` was rendered
    as markup (a bare label showed that local image, and asked for 1599x608
    for the span). A provider chooses the name of a stream."""
    from PySide6.QtGui import Qt
    win, stub, _ = mini
    name = "<span style='font-size:400pt'>big</span>.mp4"
    win.surface.show_opening(name)
    overlay = win.surface._overlay
    assert overlay.textFormat() == Qt.PlainText
    assert name in overlay.text()                    # shown as it is
    assert overlay.sizeHint().height() < 60          # a guessing label wants 608


def test_opening_overlay_covers_the_cold_start_wait(mini, tmp_path):
    """2026-11-17 study F4: the first open pays backend init + demux behind
    a black window — the 'Opening…' overlay must be up BEFORE play and come
    down on the backend's first word (state or error), never linger."""
    win, stub, _ = mini
    media = str(tmp_path / "movie.mp4")
    with open(media, "wb") as f:
        f.write(b"v" * 1024)
    win.show()
    win.open_media(media)
    assert stub.played == [media]
    assert win.surface._overlay.isVisible()
    assert "movie.mp4" in win.surface._overlay.text()
    # Any backend state drops the overlay (playing/buffering/stopped alike).
    win.backendState.emit("buffering")
    assert not win.surface._overlay.isVisible()
    # Re-open: overlay returns, an error path also clears it.
    win.open_media(media)
    assert win.surface._overlay.isVisible()
    win._on_error("boom")
    assert not win.surface._overlay.isVisible()


def test_prewarm_backend_pays_the_cold_start_at_idle(mini, tmp_path):
    """2026-11-17 study F4: run_mini_player pre-creates the backend at idle
    so the first open_media pays only loadfile+demux. The factory must be
    called ONCE; open_media reuses; a failing factory is swallowed."""
    calls = {"n": 0}

    def factory():
        calls["n"] += 1
        return _StubBackend()

    from gui.mini_player import MiniPlayerWindow

    cfg_path = str(tmp_path / "config.json")
    DeeptorrentConfig().to_file(cfg_path)
    win = MiniPlayerWindow(DeeptorrentConfig.from_file(cfg_path), cfg_path,
                           backend_factory=factory)
    win.prewarm_backend()
    win.prewarm_backend()          # idempotent — never two backends
    assert calls["n"] == 1
    backend = win._backend
    media = str(tmp_path / "clip.mkv")
    with open(media, "wb") as f:
        f.write(b"v" * 512)
    win.open_media(media)
    assert calls["n"] == 1          # reused, not rebuilt
    assert win._backend is backend
    assert backend.played == [media]

    # A factory that raises must not leak the exception into the boot path.
    def boom():
        raise RuntimeError("no mpv")
    win2 = MiniPlayerWindow(DeeptorrentConfig.from_file(cfg_path), cfg_path,
                            backend_factory=boom)
    win2.prewarm_backend()          # silent no-op
    assert win2._backend is None


def test_open_media_rejects_non_media_silently(mini, tmp_path, monkeypatch):
    import gui.mini_player as mp_mod
    # Media-NAMED but missing files pop a warning dialog (blocking offscreen)
    # — neutralize it; the dialog itself is covered by its own test below.
    monkeypatch.setattr(mp_mod.QMessageBox, "warning",
                        staticmethod(lambda *a, **k: None))
    win, stub, _ = mini
    win.open_media(str(tmp_path / "notes.txt"))
    win.open_media("C:/definitely/not/here.mp3")
    assert stub.played == []
    assert win._stack.currentWidget() is win._idle_page


def test_geometry_persists(mini, tmp_path):
    win, _, _ = mini
    win.show()
    win._save_prefs()
    cfg_path = str(tmp_path / "config.json")
    loaded = DeeptorrentConfig.from_file(cfg_path)
    assert loaded.mini_player.geometry, "geometry should persist on save"


def test_morph_cycle_full_roundtrip(mini, tmp_path):
    """The full two-way morph: staged build with monotonic progress, all
    tabs present, reverse morph keeps engines alive, routed opens go to the
    right surface, and closing the mini window runs MainWindow's graceful
    closeEvent."""
    from PySide6.QtWidgets import QApplication

    win, stub, mp = mini
    app = QApplication.instance()
    win.show()
    media = str(tmp_path / "movie.mp4")
    with open(media, "wb") as f:
        f.write(b"v" * 1024)
    win.open_media(media)

    stages = []
    orig = win._on_stage
    win._on_stage = lambda s, f: (stages.append((s, f)), orig(s, f))

    win.morph_to_full()
    # Drive the loop until the worker import + queued signal + staged build
    # complete (offscreen construction is ~1-2 s).
    deadline = time.time() + 90
    while not (win._main is not None and not win._morphing
               and not win.isVisible()):
        app.processEvents()
        assert time.time() < deadline, "morph did not complete"

    main = win._main
    names = [main.main_tabs.tabText(i)
             for i in range(main.main_tabs.count())]
    assert "Agent" in names and "Browse" in names
    assert "Download" in names and "Play" in names
    fracs = [f for _, f in stages]
    assert fracs == sorted(fracs), stages
    assert stages[0][0] == "loading" and stages[-1][0] == "done"
    assert fracs[-1] >= 100.0
    assert main.isVisible() and not win.isVisible()
    assert win._backend.stops >= 1, "playback must stop before the morph"

    # Reverse morph: hidden full app keeps its engines; mini is back — and
    # the mini's idle state is now the LOGO LOOP (owner 2026-11-22), so the
    # stub plays it the moment the mini re-opens.
    main.morph_to_mini()
    app.processEvents()
    assert win.isVisible() and not main.isVisible()
    assert main._mini_view is True
    from gui.mini_player import resolve_logo_video_path as _logo
    assert win._logo_mode and stub.played[-1] == _logo()

    # Control-API routing while in mini view: media → mini window… (the
    # media open replaces the logo loop.)
    win.route_open_target(media)
    app.processEvents()
    assert stub.played == [media, _logo(), media]
    assert not win._logo_mode

    # …non-media → un-hide the full app.
    class _FakeTools:
        def call(self, name, args):
            return {"info_hash": "abc"}

        def shutdown(self):
            pass

    main.tools = _FakeTools()
    main._refresh = lambda: None
    win.route_open_target("magnet:?xt=urn:btih:ABC")
    for _ in range(20):
        app.processEvents()
    assert main.isVisible() and not main._mini_view

    # Close from the mini side routes through MainWindow's graceful path.
    main.morph_to_mini()
    app.processEvents()
    closed = {"graceful": False}
    orig_close = main.closeEvent

    def spy(ev):
        closed["graceful"] = True
        orig_close(ev)

    main.closeEvent = spy
    win.close()
    app.processEvents()
    assert closed["graceful"], "graceful shutdown path did not run"
    assert main._dl_api is not None  # shutdown ran; object remains reachable


def test_instant_morph_back_and_forth(mini, tmp_path):
    """After the first morph, subsequent switches must not rebuild."""
    from PySide6.QtWidgets import QApplication
    win, _, _ = mini
    app = QApplication.instance()
    win.show()
    win.morph_to_full()
    deadline = time.time() + 90
    while not (win._main is not None and not win._morphing):
        app.processEvents()
        assert time.time() < deadline
    main = win._main
    main.morph_to_mini()
    app.processEvents()
    built_with = main  # identity of the singleton full app
    win.morph_to_full()          # instant path — no overlay, no rebuild
    app.processEvents()
    assert win._main is built_with
    assert not win._morphing
    assert built_with.isVisible()


def test_open_handler_stays_signal_marshaled_after_roundtrip(mini, tmp_path):
    """Review finding 3: returning from mini view used to rebind the
    control-API open handler to the RAW open_target method — /api/open then
    ran QWidget code on the API's HTTP thread."""
    from PySide6.QtWidgets import QApplication
    win, _, _ = mini
    app = QApplication.instance()
    win.show()
    win.morph_to_full()
    deadline = time.time() + 90
    while not (win._main is not None and not win._morphing):
        app.processEvents()
        assert time.time() < deadline
    main = win._main
    main.morph_to_mini()
    app.processEvents()
    # In mini view the handler must point at the mini window's SIGNAL…
    assert main._dl_api._open_handler is not main.open_target
    win.morph_to_full()          # back to full view
    app.processEvents()
    # …and back in full view at the signal emit, never the raw method.
    assert main._dl_api._open_handler is not main.open_target


def test_full_boot_first_morph_routes_media_to_mini(tmp_path, monkeypatch):
    """Review finding 4: a session that booted the FULL app directly (e.g.
    a magnet open) has no mini window when ◱ Mini is pressed — media opens
    must still land in the freshly created mini window, not un-hide the
    full app."""
    import gui.mini_player as mp
    from PySide6.QtWidgets import QApplication
    from gui.main_window import MainWindow

    # The logo loop would spin a REAL libmpv here (the fresh window uses the
    # real factory) — same seam rule as the music autostart: neutralize the
    # idle video for this test.
    monkeypatch.setattr(mp, "resolve_logo_video_path", lambda: "")

    app = QApplication.instance() or QApplication([])
    cfg_path = str(tmp_path / "config.json")
    cfg = DeeptorrentConfig()
    cfg.stats.ping_enabled = False
    cfg.to_file(cfg_path)
    main = MainWindow(cfg_path)
    app.processEvents()

    stub = _StubBackend()
    win = mp.MiniPlayerWindow(DeeptorrentConfig.from_file(cfg_path),
                              cfg_path, backend_factory=lambda: stub)
    mp._MINI_WINDOW = None   # simulate: full app booted first, no mini yet
    main.morph_to_mini()
    app.processEvents()
    assert main._mini_view and not main.isVisible()
    mini_now = mp.get_mini_window()
    assert mini_now is not None

    media = str(tmp_path / "video.mp4")
    with open(media, "wb") as f:
        f.write(b"v" * 512)
    # The freshly created mini window has the REAL backend factory; swap in
    # the stub so the assertion observes the play call deterministically.
    mini_now._backend = stub
    # Routed media must play in the mini window, and the full app must stay
    # hidden.
    handler = main._dl_api._open_handler
    handler(media)               # exactly what the HTTP thread calls
    for _ in range(10):
        app.processEvents()
    assert stub.played == [media]
    assert not main.isVisible()

    # Teardown: run the real graceful close so this test's ControlAPI port
    # and engines never leak into later tests in the same process.
    main._mini_view = False
    main.close()
    app.processEvents()
    mp._MINI_WINDOW = None
    mini_now._morphing = False


def test_declined_quit_prompt_cancels_mini_close(mini, monkeypatch):
    """Requirement 6: closing the mini window while the hidden full app has
    active transfers PROMPTS via MainWindow.closeEvent — a declined prompt
    must leave the mini window open (closing it anyway would strand the app
    with no visible window and quit unclean)."""
    from PySide6.QtWidgets import QApplication
    win, _, _ = mini
    app = QApplication.instance()
    win.show()

    class _DecliningMain:
        config = win._config
        config_path = win._config_path

        def close(self):
            return False   # user pressed "No" in the transfers prompt

    win._main = _DecliningMain()
    win.close()
    app.processEvents()
    assert win.isVisible(), "declined quit must keep the mini window open"
    win._main = None


def test_close_resume_export_is_time_bounded():
    """2026-11-17 study F5: the closeEvent fast-resume export must pass an
    explicit SHORT timeout — the engine method default is 15 s and the call
    runs while the window is frozen on the user's screen. Source-pin in the
    test_crash_log.py style (scanning the repo's call sites)."""
    import re
    from pathlib import Path
    import gui.main_window as mw
    src = Path(mw.__file__).read_text(encoding="utf-8")
    m = re.search(r"export_resume_data\(timeout=([\d.]+)\)", src)
    assert m, "closeEvent must call export_resume_data with an explicit timeout"
    assert float(m.group(1)) <= 5.0, "close-path resume export must stay time-bounded"


def test_media_queue_autoplays(mini, tmp_path):
    """Multi-select "Open with" queues every target; each stop advances."""
    from PySide6.QtWidgets import QApplication
    win, stub, _ = mini
    app = QApplication.instance()
    first = str(tmp_path / "a.mp4")
    second = str(tmp_path / "b.mp4")
    for p in (first, second):
        with open(p, "wb") as f:
            f.write(b"v" * 512)
    win.show()
    win.open_media(first)
    assert stub.played == [first]
    win._queue = [second]
    win._on_state("stopped")
    for _ in range(10):
        app.processEvents()
    assert stub.played == [first, second]


def test_stop_button_returns_to_idle_and_drops_queue(mini, tmp_path):
    """⏹ (owner 2026-11-18 — the mini player shipped without a stop button):
    a deliberate stop halts the backend, drops the on-deck queue (a stop
    must never auto-advance) and returns to the IDLE state — the one-shot
    logo intro on its FIRST idle (2026-11-22), the static banner after
    that."""
    from PySide6.QtWidgets import QApplication
    from gui.mini_player import resolve_logo_video_path as _logo

    win, stub, _ = mini
    app = QApplication.instance()
    first = str(tmp_path / "a.mp4")
    second = str(tmp_path / "b.mp4")
    for p in (first, second):
        with open(p, "wb") as f:
            f.write(b"v" * 512)
    win.show()
    win.open_media(first)
    win._queue = [second]
    win._on_position(30.0, 90.0)
    assert win._stack.currentWidget() is win._video_page

    win._stop_btn.click()
    app.processEvents()

    assert stub.stops == 1, "the stop button must stop the backend"
    assert win._logo_mode, "first idle plays the one-shot intro"
    assert win._stack.currentWidget() is win._video_page
    assert win._queue == [], "a deliberate stop drops the on-deck queue"
    assert win._last_media == ""
    assert win._time_lbl.text() == "0:00 / 0:00"
    assert win.seek.value() == 0
    assert stub.played == [first, _logo()], "stop must not auto-advance the queue"
    # The intro's natural end (backend "stopped") lands on the static
    # banner — and a SECOND deliberate stop never replays the intro.
    win._on_state("stopped")
    for _ in range(10):
        app.processEvents()
    assert stub.played == [first, _logo()]
    assert win._stack.currentWidget() is win._idle_page
    win.open_media(first)
    app.processEvents()
    win._stop_btn.click()
    app.processEvents()
    assert stub.played == [first, _logo(), first], "second stop → banner, no replay"
    assert not win._logo_mode
    assert win._stack.currentWidget() is win._idle_page


def test_stop_key_and_skip_buttons_match_full_player(mini, tmp_path):
    """Key/button parity with the full PlayerWidget (owner 2026-11-18):
    S stops; ⏪/⏩ buttons and ←/→ keys all skip ±10 s — the same amount the
    full player uses (PlayerWidget.SKIP_SECONDS == 10)."""
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest

    win, stub, _ = mini
    media = str(tmp_path / "k.mp4")
    with open(media, "wb") as f:
        f.write(b"v" * 256)
    win.show()
    win.open_media(media)

    seeks = []
    stub.seek_by = lambda d: seeks.append(d)
    win._rw_btn.click()
    win._ff_btn.click()
    QTest.keyClick(win, Qt.Key.Key_Left)
    QTest.keyClick(win, Qt.Key.Key_Right)
    assert seeks == [-10, 10, -10, 10]

    QTest.keyClick(win, Qt.Key.Key_S)
    assert stub.stops == 1
    # Stop lands on the logo loop (the mini's idle state since 2026-11-22).
    assert win._logo_mode
    assert win._stack.currentWidget() is win._video_page


def test_missing_media_file_warns(mini, tmp_path, monkeypatch):
    """A media-NAMED file that cannot be opened surfaces a message, not a
    silent idle banner."""
    import gui.mini_player as mp_mod
    calls = []
    monkeypatch.setattr(
        mp_mod.QMessageBox, "warning",
        staticmethod(lambda *a, **k: calls.append(a)))
    win, stub, _ = mini
    win.open_media(str(tmp_path / "vanished.mp4"))
    assert calls, "expected a warning dialog for the missing media file"
    assert stub.played == []


def test_agent_music_button_toggles_and_yields_to_media(mini, tmp_path, monkeypatch):
    """Owner 2026-11-18: the Agent tab's ♫ button starts/stops the bundled
    looping track; opening media in the mini player stops it AND unchecks
    the button (the controller notifies, nobody clicked anything). Fake mpv
    seam — no audio hardware needed offscreen."""
    import sys as _sys
    import types as _types
    import gui.agent_music as am

    if not am.MUSIC_SUPPORTED:
        pytest.skip("no bundled player stack on this platform")

    made = []
    mod = _types.ModuleType("mpv")

    class _P:
        def __init__(self, **kw):
            self.kw = kw
            self.loads = []
            self.term = 0

        def loadfile(self, p):
            self.loads.append(p)

        def terminate(self):
            self.term += 1

    def _mpv(**kw):
        p = _P(**kw)
        made.append(p)
        return p

    mod.MPV = _mpv
    monkeypatch.setitem(_sys.modules, "mpv", mod)
    track = tmp_path / "t.mp3"
    track.write_bytes(b"x")
    monkeypatch.setattr(am, "resolve_music_path", lambda: str(track))
    import iptv.player as pm
    monkeypatch.setattr(pm, "ensure_mpv_dll_on_path", lambda: None)
    am._CONTROLLER = None   # fresh singleton — MainWindow wires its listener

    from PySide6.QtWidgets import QApplication
    win, stub, _ = mini
    app = QApplication.instance()
    win.show()
    win.morph_to_full()
    deadline = time.time() + 90
    while not (win._main is not None and not win._morphing
               and not win.isVisible()):
        app.processEvents()
        assert time.time() < deadline, "morph did not complete"
    main = win._main

    # The button exists on player-stack platforms and toggles the track on.
    assert main.music_btn is not None
    assert not main.music_btn.isChecked()
    assert main.music_btn.objectName() == "btn_accent"   # blue like the sibling buttons when idle (owner 2026-11-22)
    main.music_btn.click()
    app.processEvents()
    assert main.music_btn.isChecked(), "button must reflect music started"
    # Owner color contract: WHITE while playing (2026-11-18), BLUE accent
    # chip when idle (2026-11-22; dark btn_secondary 2026-11-19→11-22).
    assert main.music_btn.objectName() == "btn_music_on"
    assert made and made[0].kw["loop_file"] == "inf"
    assert made[0].loads and made[0].loads[0].endswith("t.mp3")

    # Opening media in the mini player stops the music and unchecks the
    # button — through the controller's listener, not a click.
    media = str(tmp_path / "video.mp4")
    with open(media, "wb") as f:
        f.write(b"v" * 1024)
    main.morph_to_mini()
    app.processEvents()
    win.open_media(media)
    app.processEvents()
    assert made[0].term == 1, "media open must stop the background music"
    assert not main.music_btn.isChecked(), "button must uncheck itself"
    assert main.music_btn.objectName() == "btn_accent"   # back to blue idle

    # Graceful teardown path also terminates the (restarted) player.
    main.music_btn.click()
    app.processEvents()
    assert made[-1].term == 0
    main._mini_view = False
    main.close()
    app.processEvents()
    assert made[-1].term == 1, "closeEvent must tear the music player down"
    am._CONTROLLER = None


def test_mini_has_no_music_button(mini):
    """Owner 2026-11-18 (8.3 feedback): the mini player carries NO ♫ switch —
    the toggle lives only in the full app's Agent tab, and mini-only
    sessions are silent by design."""
    win, _, _ = mini
    win.show()
    assert getattr(win, "_music_btn", None) is None


def _music_mpv_seam(monkeypatch, tmp_path):
    """Fake the mpv module for the background-music controller; returns the
    list of created fake players."""
    import sys as _sys
    import types as _types
    import gui.agent_music as am

    made = []
    mod = _types.ModuleType("mpv")

    class _P:
        """Music fake that ALSO survives MpvBackend.create (the video-resume
        path creates a real backend with the same module) — decorator/item
        protocol stubs make it usable there, and `kw["loop_file"]` tells the
        music instance apart from a video one."""
        def __init__(self, **kw):
            self.kw = kw
            self.loads = []
            self.term = 0

        def loadfile(self, p):
            self.loads.append(p)

        def terminate(self):
            self.term += 1

        def property_observer(self, name):
            def deco(fn):
                return fn
            return deco

        def event_callback(self, name):
            def deco(fn):
                return fn
            return deco

        def __setitem__(self, k, v):
            pass

        def __getitem__(self, k):
            return None

    def _mpv(**kw):
        p = _P(**kw)
        made.append(p)
        return p

    mod.MPV = _mpv
    monkeypatch.setitem(_sys.modules, "mpv", mod)
    monkeypatch.setattr(am, "resolve_music_path", lambda: str(tmp_path / "m.mp3"))
    import iptv.player as pm
    monkeypatch.setattr(pm, "ensure_mpv_dll_on_path", lambda: None)
    am._CONTROLLER = None
    return made


def _drive_morph(win, app):
    win.morph_to_full()
    deadline = time.time() + 90
    while not (win._main is not None and not win._morphing
               and not win.isVisible()):
        app.processEvents()
        assert time.time() < deadline, "morph did not complete"
    # Let post-morph 0/300 ms timers (target dispatch, music autostart) run.
    end = time.time() + 1.2
    while time.time() < end:
        app.processEvents()
        time.sleep(0.01)


def test_morph_to_full_starts_background_music(qapp, tmp_path, monkeypatch):
    """Owner 2026-11-18 (8.3 feedback: "once we open the full player the
    music didn't start"): completing the morph starts the looping track when
    the user hasn't turned it off and no media is being routed/resumed."""
    import gui.agent_music as am
    from gui.mini_player import MiniPlayerWindow

    if not am.MUSIC_SUPPORTED:
        pytest.skip("no bundled player stack on this platform")
    made = _music_mpv_seam(monkeypatch, tmp_path)

    cfg_path = str(tmp_path / "music_on.json")
    cfg = DeeptorrentConfig()
    cfg.stats.ping_enabled = False
    cfg.to_file(cfg_path)
    win = MiniPlayerWindow(DeeptorrentConfig.from_file(cfg_path), cfg_path,
                           backend_factory=lambda: _StubBackend())
    win.show()
    _drive_morph(win, qapp)
    assert made, "full app opened with nothing playing — music must start"
    assert made[0].kw["loop_file"] == "inf"
    assert made[0].loads and made[0].loads[0].endswith("m.mp3")

    # Graceful teardown: closeEvent stops the music (no live libmpv at exit).
    main = win._main
    main._mini_view = False
    main.close()
    for _ in range(20):
        qapp.processEvents()
    assert made[0].term == 1
    am._CONTROLLER = None


def test_morph_suppresses_music_when_media_resumes(qapp, tmp_path, monkeypatch):
    """The morph's last-video auto-resume is media — media always wins over
    music, so the track must NOT start."""
    import gui.agent_music as am
    from gui.mini_player import MiniPlayerWindow

    if not am.MUSIC_SUPPORTED:
        pytest.skip("no bundled player stack on this platform")
    made = _music_mpv_seam(monkeypatch, tmp_path)

    cfg_path = str(tmp_path / "music_on2.json")
    cfg = DeeptorrentConfig()
    cfg.stats.ping_enabled = False
    cfg.to_file(cfg_path)
    stub = _StubBackend()
    win = MiniPlayerWindow(DeeptorrentConfig.from_file(cfg_path), cfg_path,
                           backend_factory=lambda: stub)
    win.show()
    media = str(tmp_path / "watched.mp4")
    with open(media, "wb") as f:
        f.write(b"v" * 512)
    win.open_media(media)          # sets _last_media
    _drive_morph(win, qapp)
    music = [p for p in made if "loop_file" in p.kw]
    assert not music, "video resumed in the Play tab — music must stay off"
    main = win._main
    main._mini_view = False
    main.close()
    for _ in range(20):
        qapp.processEvents()
    am._CONTROLLER = None


# --------------------------------------------------------------------------
# Logo loop idle state (owner 2026-11-22: loop until media / full app; the
# first pass is audible, every loop after is muted)
# --------------------------------------------------------------------------

def test_logo_intro_plays_once_then_lands_on_banner(mini):
    """Owner 2026-11-22 (same-day amendment to the 9.6 loop): the intro
    video plays ONE audible, non-looping pass and its natural EOF lands on
    the static banner — never an endless loop."""
    from gui.mini_player import resolve_logo_video_path as _logo
    win, stub, _ = mini
    win._start_logo_loop()
    assert win._logo_mode
    assert win._stack.currentWidget() is win._video_page
    assert stub.played == [_logo()]
    assert stub.loop_file is False        # one pass — no native looping
    assert stub.mutes == [False]          # config.muted defaults to False
    assert win._last_media == "", "the logo must never offer Play-tab resume"
    # Natural end of the pass (mpv eof-reached -> "stopped") -> banner.
    win._on_state("stopped")
    assert not win._logo_mode
    assert win._stack.currentWidget() is win._idle_page


def test_logo_intro_plays_only_once_per_window(mini):
    """Every idle return AFTER the one pass goes straight to the static
    banner — no replay on later stops or morph-backs."""
    win, stub, _ = mini
    win._start_logo_loop()
    win._on_state("stopped")              # intro done -> banner
    assert win._stack.currentWidget() is win._idle_page
    plays_before = len(stub.played)
    win._start_logo_loop()                # e.g. ⏹ from real media later
    assert win._stack.currentWidget() is win._idle_page
    assert len(stub.played) == plays_before
    assert not win._logo_mode


def test_logo_intro_respects_user_mute(mini, tmp_path):
    """A user-muted mini player stays silent — their setting beats the
    one-time sting."""
    win, stub, _ = mini
    win._config.mini_player.muted = True
    win._start_logo_loop()
    assert stub.mutes == [True]


def test_real_media_takes_over_from_logo_intro(mini, tmp_path):
    """Opening media leaves logo mode, un-loops, and restores the user's
    own mute/volume state."""
    win, stub, _ = mini
    win._start_logo_loop()
    media = str(tmp_path / "m.mp4")
    with open(media, "wb") as f:
        f.write(b"v" * 256)
    win.open_media(media)
    assert not win._logo_mode
    assert stub.loop_file is False
    assert stub.mutes[-1] is False        # restored from config (muted=False)
    assert stub.played[-1] == media
    assert win._last_media == media


def test_logo_intro_controls_skip_to_banner(mini):
    """⏹/S during the intro SKIPS to the static banner; M and the volume
    slider stay inert WHILE the intro plays — its audio is not adjustable,
    and the volume path writes the config."""
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    win, stub, _ = mini
    win._start_logo_loop()
    # While the intro is the surface, M and the volume slider are inert.
    QTest.keyClick(win, Qt.Key.Key_M)
    assert stub.mutes == [False], "the intro's audio is not user-togglable"
    vol_before = win._config.mini_player.volume
    win.vol.setValue(vol_before - 20)
    assert win._config.mini_player.volume == vol_before
    assert stub.volumes == [], "volume changes must not reach the intro"
    # ⏹/S skips the intro: backend stops, static banner shows.
    QTest.keyClick(win, Qt.Key.Key_S)
    assert not win._logo_mode, "S skips the intro -> banner"
    assert win._stack.currentWidget() is win._idle_page
    assert stub.stops == 1, "the backend is stopped when skipping"


def test_logo_intro_missing_file_falls_back_to_banner(mini, monkeypatch):
    import gui.mini_player as mp
    monkeypatch.setattr(mp, "resolve_logo_video_path", lambda: "")
    win, stub, _ = mini
    win._start_logo_loop()
    assert not win._logo_mode
    assert win._stack.currentWidget() is win._idle_page
    assert stub.played == []


def test_morph_stops_the_logo_intro(mini):
    """morph_to_full must kill the intro (no video running under the full
    app, no restart from a late backend event)."""
    from PySide6.QtWidgets import QApplication
    win, stub, mp = mini
    app = QApplication.instance()
    win._start_logo_loop()
    win.morph_to_full()
    app.processEvents()
    assert not win._logo_mode
    assert stub.loop_file is False
    # A late "stopped" (the morph's own stop echoing back) must not restart.
    win._on_state("stopped")
    for _ in range(10):
        app.processEvents()
    assert not win._logo_mode
