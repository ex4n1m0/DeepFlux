"""CLI REPL for Deeptorrent: natural language torrent control."""
from __future__ import annotations

import argparse
import logging
import os
import re
import sys
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

# 7.8: main.py deliberately imports NOTHING heavy at module level. The
# default boot is the Qt-light mini player (gui/mini_player.py — measured
# ~215 ms to play() vs 3–6 s for the full app; FAST_VIDEO_OPEN_STUDY.md);
# the engine/agent/gui.main_window chains load lazily inside the branch
# that needs them. This also makes --register-associations, the installer
# steps and second-instance forwarding near-instant.
# Platforms where the embedded player exists — the mini player's home.
# MUST stay in sync with gui.main_window._PLAY_TAB_SUPPORTED (macOS has no
# embedded player there either); duplicated only so this module never has
# to import the heavy chain to ask.
_MINI_BOOT_SUPPORTED = sys.platform in ("win32", "linux")

# Background work must yield to the UI thread (owner directive 2026-12-12: "I
# would prefer a slower process and keep the app responsive"). Python threads
# have no priorities: a CPU-bound worker (IPTV playlist/guide parse, agent
# streaming, ...) holds the GIL one switch interval at a time, and the GUI
# thread — which needs it for every event it dispatches — waits out each
# slice. At CPython's default 5 ms that convoy left the GUI thread blocked
# 41 % of the time during a 13 s guide parse, in stalls up to 175 ms
# (measured 2026-12-12); 1 ms cuts that to under 1 % for ~4 % more background
# time. The knee sits between 2 ms and 5 ms — 1 ms keeps a margin below it.
GIL_SWITCH_INTERVAL = 0.001


def _shorten_gil_switch_interval() -> None:
    """See GIL_SWITCH_INTERVAL."""
    try:
        sys.setswitchinterval(GIL_SWITCH_INTERVAL)
    except (ValueError, OverflowError):  # pragma: no cover - the constant is valid
        pass


def _enable_crash_log() -> None:
    """Windowed builds have no console — native faults (extension code, GC
    heap corruption) die silently. Dump the Python stack of the faulting
    thread to a file so crashes are diagnosable (2026-11-06).

    MUST pass all_threads=False (2026-11-07). faulthandler installs a
    VECTORED exception handler on Windows: it fires on EVERY raised
    exception on ANY thread — including ones the raiser catches itself.
    libmpv's native threads raise-and-catch internal exceptions (code
    0xe24c4a02, observed ~2x/hour during IPTV playback); with
    all_threads=True faulthandler then walks EVERY thread's Python stack
    from that foreign thread, which itself AVs probabilistically and KILLS
    the process (11 crashes on 2026-11-06, two proven via WER dumps:
    AV inside Py_DumpTracebackThreads under RtlpCallVectoredHandlers on a
    libmpv thread). all_threads=False only dumps the faulting thread —
    verified safe for no-tstate foreign threads; benign mpv exceptions
    just log a 2-line "Windows fatal exception: code 0xe24c4a02" header."""
    try:
        import faulthandler
        _base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
        _path = os.path.join(_base, "DeepFlux", "faulthandler.log")
        os.makedirs(os.path.dirname(_path), exist_ok=True)
        faulthandler.enable(open(_path, "a", encoding="utf-8"), all_threads=False)
    except Exception:
        pass


def format_size(num: int) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(num) < 1024:
            return f"{num:.1f} {unit}"
        num /= 1024
    return f"{num:.1f} PB"


def format_rate(num: int) -> str:
    if num < 1024:
        return f"{num} B/s"
    return f"{num / 1024:.1f} KB/s"


def print_torrent_table(torrents: List[Dict[str, Any]]) -> None:
    if not torrents:
        print("No torrents.")
        return
    headers = ["Name", "Hash", "State", "Progress", "Down", "Up", "Seeds", "Peers", "Size", "Health"]
    rows = [headers]
    for t in torrents:
        health = "OK" if t.get("num_peers", 0) > 0 or t.get("progress", 0) > 0 else "stalled"
        rows.append(
            [
                t.get("name", "")[:28],
                t.get("info_hash", "")[:12],
                t.get("state", "?"),
                f"{t.get('progress', 0) * 100:.1f}%",
                format_rate(t.get("download_rate", 0)),
                format_rate(t.get("upload_rate", 0)),
                str(t.get("num_seeds", 0)),
                str(t.get("num_peers", 0)),
                format_size(t.get("total_size", 0)),
                health,
            ]
        )
    widths = [max(len(str(r[i])) for r in rows) for i in range(len(headers))]
    for i, row in enumerate(rows):
        print("  ".join(str(cell).ljust(widths[j]) for j, cell in enumerate(row)))
        if i == 0:
            print("-" * (sum(widths) + 2 * (len(headers) - 1)))


class Repl:
    def __init__(self, config_path: Optional[str] = None) -> None:
        # Heavy imports live here (not at module level) so the default
        # mini-player boot never pays for the CLI stack (7.8).
        import threading

        from agent.loop import AgentLoop
        from agent.tools import ToolRegistry
        from config import DeeptorrentConfig, LLM_PROVIDER_PRESETS
        from engine import TorrentEngine

        self.config_path = config_path or DeeptorrentConfig.default_config_path()
        self.config = DeeptorrentConfig.from_file(self.config_path)
        # "local" (bundled llama.cpp server) is keyless by design — like
        # "custom" it must not be downgraded to the offline demo mode.
        if (self.config.llm.api_key
                or self.config.llm.provider in ("custom", "local")):
            # A persisted "dummy" (GUI wrote it on a no-key shutdown) heals
            # back to DeepSeek once a key exists again.
            if self.config.llm.provider not in LLM_PROVIDER_PRESETS:
                self.config.llm.provider = "deepseek"
        else:
            self.config.llm.provider = "dummy"
            print("Note: No LLM API key configured. Using demo/placeholder mode.")
        self._streamed = False  # True while reply tokens are streaming to stdout
        try:
            self.engine = TorrentEngine()
            self.engine.start()
            self.tools = ToolRegistry(self.engine, self.config)
            self.agent = AgentLoop(self.engine, self.config, tools=self.tools, on_event=self._on_agent_event)
            if self.config.watchdog.enabled:
                self.agent.start_watchdog()
        except Exception as exc:
            # Fail cleanly with a readable message instead of a raw traceback.
            print(f"Failed to initialize Deeptorrent: {exc}")
            logger.exception("REPL initialization failed")
            raise SystemExit(1) from exc
        # Keep the Jackett source list fresh / start Jackett if needed (no-op
        # when Jackett isn't configured). Background — never blocks the REPL.
        threading.Thread(target=self._jackett_sync, daemon=True).start()
        # Local AI: lazily start the bundled llama.cpp server when the
        # "local" provider is configured (clean no-op otherwise).
        threading.Thread(target=self._local_model_start, daemon=True).start()
        # Daily-gated yt-dlp freshness probe (outdated = partial downloads).
        threading.Thread(target=self._ytdlp_update_check, daemon=True).start()
        # Anonymous usage ping — live user count on the website; silent.
        try:
            from infra import telemetry
            telemetry.start_heartbeat(self.config,
                                      data_dir=os.path.dirname(self.config_path))
        except Exception:
            logger.debug("telemetry heartbeat failed to start", exc_info=True)

    def _ytdlp_update_check(self) -> None:
        from dlmgr import ytdlp_update
        try:
            result = ytdlp_update.check_and_maybe_update(self.config, self.config_path)
        except Exception:
            logger.debug("yt-dlp update check failed", exc_info=True)
            return
        if not result:
            return
        if result.get("notice") is False and not (result.get("updated") or result.get("update_error")):
            return  # warning switched off, automatic updates on: nothing to say
        if result.get("updated"):
            print(f"\n[yt-dlp] YouTube downloader updated to {result['updated']} — "
                  f"used from the next start.")
        elif result.get("update_error"):
            print(f"\n[yt-dlp] The automatic YouTube downloader update failed: "
                  f"{result['update_error']}")
        elif result.get("can_update"):
            # The one-click update lives in the app's GUI (Agent tab link /
            # Settings → Download Manager); the REPL only reports.
            print(f"\n[yt-dlp] YouTube downloader {result['installed']} is outdated — "
                  f"{result['latest']} is available. Update it in the app "
                  f"(Settings → Download Manager), or switch on automatic "
                  f"yt-dlp updates there.")
        else:
            print(f"\n[yt-dlp] YouTube downloader {result['installed']} is outdated "
                  f"(latest {result['latest']}) — YouTube downloads may fail part-way. "
                  f"Run: python -m pip install --upgrade yt-dlp")

    def _jackett_sync(self) -> None:
        from infra import jackett
        try:
            result = jackett.maybe_auto_sync(self.config, self.config_path)
        except Exception:
            logger.debug("Jackett auto-sync failed", exc_info=True)
            return
        if result and result.get("changed"):
            print(f"\n[Jackett] Synced {result['total']} indexer(s) "
                  f"({result['enabled']} enabled).")

    def _local_model_start(self) -> None:
        from infra import local_model
        if self.config.llm.provider != "local":
            return
        try:
            local_model.reap_orphan()
            if local_model.ensure_running(self.config):
                print("\n[local AI] llama.cpp server ready on 127.0.0.1:8199.")
            else:
                print("\n[local AI] no local model installed yet — download one "
                      "in the app (Settings → AI & API Keys → AI Agent Key…).")
        except Exception:
            logger.debug("local model start failed", exc_info=True)

    def run(self) -> None:
        print("Deeptorrent REPL. Type 'help' for hints or 'exit' to quit.")
        while True:
            try:
                user_input = input("\n> ")
            except (EOFError, KeyboardInterrupt):
                break
            user_input = user_input.strip()
            if not user_input:
                continue
            if user_input.lower() in ("exit", "quit"):
                break
            if user_input.lower() == "help":
                self._print_help()
                continue
            self._handle(user_input)
        self.shutdown()

    def _on_agent_event(self, event: dict) -> None:
        """Stream reply tokens and tool activity to the terminal."""
        etype = event.get("type", "")
        if etype == "stream_delta":
            text = event.get("text", "")
            if event.get("kind") == "reasoning":
                # Thinking trace: dim it (ANSI) so it's distinct from the reply.
                print(f"\033[2m{text}\033[0m", end="", flush=True)
            else:
                print(text, end="", flush=True)
            self._streamed = True
        elif etype == "tool_start":
            print(f"\n[tool] {event.get('tool', '?')} {event.get('args', {})}")
        elif etype == "error":
            print(f"\nError: {event.get('message', '')}")

    def _handle(self, user_input: str) -> None:
        user_input = user_input.strip()

        # Direct paste of a magnet link (with or without the 'magnet:' prefix), optionally followed by a category.
        if user_input.startswith(("magnet:", "?xt=urn:btih:")):
            return self._direct_add_magnet(user_input)

        # Direct load of a .torrent file by path, optionally followed by a category.
        path = self._strip_optional_category(user_input)
        if path.lower().endswith(".torrent") and os.path.isfile(path):
            return self._direct_add_torrent_file(user_input)

        # Handle the special "pause everything over X GB" command with direct filtering
        # so it works even in the demo/placeholder LLM mode.
        pause_match = re.match(r"pause everything over (\d+)\s*gb?", user_input, re.IGNORECASE)
        if pause_match:
            threshold_gb = int(pause_match.group(1))
            threshold = threshold_gb * 1024 * 1024 * 1024
            torrents = self.engine.list_torrents()
            paused = []
            for t in torrents:
                if t.get("total_size", 0) > threshold:
                    self.engine.pause(t["info_hash"])
                    paused.append(t["info_hash"])
            print(f"Paused {len(paused)} torrent(s) over {threshold_gb} GB: {paused}")
            print_torrent_table(self.engine.list_torrents())
            return

        self._streamed = False
        try:
            response = self.agent.chat(user_input)
        except Exception as exc:
            print(f"Error: {exc}")
            return

        content = response.get("content", "")
        if self._streamed:
            # Tokens were already printed live — just end the line.
            print()
        elif content:
            print(content)
        if response.get("pending_confirmation"):
            print("Type 'yes' to confirm the pending action(s).")
            return

        print_torrent_table(self.engine.list_torrents())

    @staticmethod
    def _strip_optional_category(user_input: str) -> str:
        m = re.search(r"\bto\s+(Movies|TV|Software|Other)\s*$", user_input, re.IGNORECASE)
        if m:
            return user_input[: m.start()].strip()
        return user_input

    def _extract_category(self, user_input: str) -> tuple[str, str]:
        m = re.search(r"\bto\s+(Movies|TV|Software|Other)\s*$", user_input, re.IGNORECASE)
        if m:
            category = m.group(1).capitalize()
            rest = user_input[: m.start()].strip()
            return rest, category
        return user_input, "Other"

    def _direct_add_magnet(self, user_input: str) -> None:
        uri, category = self._extract_category(user_input)
        try:
            result = self.tools.call("add_magnet", {"uri": uri, "save_path": self.config.default_save_path, "category": category})
            print(f"Added magnet: {result}")
        except Exception as exc:
            print(f"Error: {exc}")
        print_torrent_table(self.engine.list_torrents())

    def _direct_add_torrent_file(self, user_input: str) -> None:
        path, category = self._extract_category(user_input)
        if not os.path.isfile(path):
            print(f"Torrent file not found: {path}")
            return
        try:
            result = self.tools.call("add_torrent_file", {"path": path, "save_path": self.config.default_save_path, "category": category})
            print(f"Added torrent file: {result}")
        except Exception as exc:
            print(f"Error: {exc}")
        print_torrent_table(self.engine.list_torrents())

    def _print_help(self) -> None:
        print(
            "Commands:\n"
            "  <paste a magnet link>\n"
            "  <paste a .torrent file path>\n"
            "  add magnet:?xt=urn:btih:HASH to Movies\n"
            "  add C:\\path\\to\\file.torrent to Software\n"
            "  pause everything over 50GB\n"
            "  list torrents\n"
            "  pause/resume/remove HASH\n"
            "  diagnose HASH\n"
            "  yes  (confirm a pending action)\n"
            "  exit"
        )

    def shutdown(self) -> None:
        try:
            from infra import telemetry
            telemetry.stop_heartbeat()
        except Exception:
            pass
        self.agent.cancel()
        self.agent.stop_watchdog()
        self.tools.shutdown()
        self.engine.stop()
        try:
            from infra import local_model
            local_model.stop_server()
        except Exception:
            pass
        print("Goodbye.")


def _configure_logging(level: str) -> None:
    """Configure logging to a rotating file in the user's app data dir.

    When the app is built windowed (no console), stdout/stderr are invalid
    handles, so we must not rely on them. We route logs to a file alongside
    the config so the user (and we) can still inspect them when debugging.
    """
    log_dir = os.path.join(os.path.expanduser("~"), ".deeptorrent")
    try:
        os.makedirs(log_dir, exist_ok=True)
    except OSError:
        log_dir = os.path.expanduser("~")
    log_path = os.path.join(log_dir, "deeptorrent.log")

    handlers: list[logging.Handler] = []
    try:
        from logging.handlers import RotatingFileHandler

        handlers.append(
            RotatingFileHandler(log_path, maxBytes=2_000_000, backupCount=3, encoding="utf-8")
        )
    except Exception:
        # Fallback to a plain file handler if RotatingFileHandler is unavailable.
        try:
            handlers.append(logging.FileHandler(log_path, encoding="utf-8"))
        except Exception:
            pass

    # In a console session (e.g. --cli), also mirror to stdout for convenience.
    try:
        if sys.stdout is not None and sys.stdout.writable():
            handlers.append(logging.StreamHandler(sys.stdout))
    except Exception:
        pass

    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=handlers or None,
        force=True,
    )
    logging.getLogger(__name__).info("Logging initialized; log file: %s", log_path)


def _load_control_token() -> str:
    """Read the control-API token with stdlib only (mirrors
    dlmgr.control_api.load_control_api_token's reader) — importing dlmgr
    would drag the curl_cffi chain into the fast forward path (7.8)."""
    try:
        path = os.path.join(os.path.expanduser("~"), ".deeptorrent",
                            "control_api.token")
        with open(path, "r", encoding="ascii") as f:
            token = f.read().strip()
        return token if len(token) >= 32 else ""
    except OSError:
        return ""


def _forward_to_running_instance(targets: List[str],
                                 ports: Optional[List[int]] = None,
                                 config_path: Optional[str] = None) -> bool:
    """Send open targets to an already-running DeepFlux via its control API.

    Returns True if a running instance accepted them (this process should
    exit); False if no instance is running (start the GUI normally).
    ``ports``/``config_path`` exist for tests; production leaves them None
    and the probe covers the CONFIGURED control port first (Settings can
    move it — the default range alone would miss it and boot a second
    instance; 2026-11-17 study F6) plus the default 53742–53751 range."""
    import json as _json
    from urllib.request import Request, urlopen

    token = _load_control_token()
    if not token:
        return False
    auth = {"Authorization": f"Bearer {token}"}
    if ports is None:
        ports = []
        try:
            cfgp = config_path or os.path.join(
                os.path.expanduser("~"), ".deeptorrent", "config.json")
            with open(cfgp, "r", encoding="utf-8") as f:
                p = int(_json.load(f).get("download", {})
                        .get("control_api_port", 0))
            if 1024 < p < 65536:
                ports.append(p)
        except Exception:
            pass
        ports.extend(range(53742, 53752))
    for port in ports:
        base = f"http://127.0.0.1:{port}"
        try:
            with urlopen(Request(f"{base}/api/health", headers=auth), timeout=0.5) as resp:
                if resp.status != 200:
                    continue
        except Exception:
            continue
        ok = True
        for t in targets:
            try:
                # Relative paths from Explorer/shell must survive the hop.
                if not t.startswith(("magnet:", "http://", "https://")) and os.path.exists(t):
                    t = os.path.abspath(t)
                req = Request(
                    f"{base}/api/open",
                    data=_json.dumps({"target": t}).encode("utf-8"),
                    headers={"Content-Type": "application/json", **auth},
                    method="POST",
                )
                with urlopen(req, timeout=3) as resp:
                    if resp.status != 200:
                        ok = False
            except Exception:
                ok = False
        return ok
    return False


def _decide_boot(targets: List[str], mini_supported: bool) -> str:
    """Pick the boot surface: "mini" (the lightweight player window) or
    "full" (the whole app).

    The mini player is the DEFAULT for plain launches and for video/audio
    association opens (owner decision 7.8). Any target that is not a local
    media file — magnet:, .torrent, http(s), html, a missing file with a
    non-media name — needs the engines/agent/browser and boots the full
    app directly, exactly as before."""
    if not mini_supported:
        return "full"  # macOS: no embedded player in that build
    from infra.file_associations import AUDIO_EXTS, VIDEO_EXTS
    media_exts = tuple(VIDEO_EXTS) + tuple(AUDIO_EXTS)
    for t in targets or []:
        t = (t or "").strip().strip('"')
        if not t:
            continue
        # Scheme targets go to the full app even when their STRING ends in
        # a media extension — magnet dn= names ("magnet:?…&dn=movie.mp4")
        # and direct URLs ("https://host/v.mp4") are common shapes.
        if t.startswith("magnet:") or "://" in t:
            return "full"
        if not t.lower().endswith(media_exts):
            return "full"
    return "mini"


def main() -> None:
    _enable_crash_log()
    _shorten_gil_switch_interval()
    # Linux: the Play tab embeds mpv/VLC video via X11 window IDs, and
    # Wayland has no cross-client window embedding — so default Qt to xcb
    # (XWayland on Wayland sessions). An explicit QT_QPA_PLATFORM from the
    # user/CI (offscreen boot tests) always wins.
    if sys.platform == "linux" and not os.environ.get("QT_QPA_PLATFORM"):
        os.environ["QT_QPA_PLATFORM"] = "xcb"

    # Give the built-in Chromium browser the same network privacy features as
    # mainstream browsers: DNS-over-HTTPS via Cloudflare and Encrypted Client
    # Hello (ECH). ISPs/middleboxes that reset TLS connections based on
    # plaintext SNI (and flaky system DNS) break streaming without these.
    os.environ["QTWEBENGINE_CHROMIUM_FLAGS"] = (
        os.environ.get("QTWEBENGINE_CHROMIUM_FLAGS", "") +
        " --enable-features=EncryptedClientHello,DnsOverHttps"
        " --dns-over-https-mode=secure"
        " --dns-over-https-templates=https://cloudflare-dns.com/dns-query"
    ).strip()

    parser = argparse.ArgumentParser(description="DeepFlux")
    parser.add_argument("--config", help="Path to config.json")
    parser.add_argument("--log-level", default="INFO", help="Logging level")
    parser.add_argument(
        "--cli",
        action="store_true",
        help="Launch the legacy command-line REPL (hidden by default; GUI is the default)",
    )
    parser.add_argument(
        "--native-messaging",
        action="store_true",
        help="Run as a Chrome native messaging host (stdio mode). Launched by the browser extension.",
    )
    parser.add_argument(
        "--register-native-host",
        action="store_true",
        help="Register the native messaging host (Windows registry / Linux browser config dirs) and exit.",
    )
    parser.add_argument(
        "--unregister-native-host",
        action="store_true",
        help="Remove the native messaging host registration and exit.",
    )
    parser.add_argument(
        "--extension-id",
        default="",
        help="Chrome extension ID for native messaging host registration (used with --register-native-host).",
    )
    parser.add_argument(
        "--register-associations",
        action="store_true",
        help="Register DeepFlux file/protocol associations (torrent, magnet, media, html) and exit.",
    )
    parser.add_argument(
        "--unregister-associations",
        action="store_true",
        help="Remove DeepFlux file/protocol associations and exit.",
    )
    parser.add_argument(
        "--setup-jackett",
        action="store_true",
        help="Installer final step: install/locate the Jackett service, link its "
             "API key, add all public indexers, and test the connection.",
    )
    parser.add_argument(
        "--setup-flaresolverr",
        action="store_true",
        help="Installer final step: extract the bundled FlareSolverr, start it and "
             "link it into Jackett to unlock Cloudflare-protected indexers.",
    )
    parser.add_argument(
        "--setup-localmodel",
        action="store_true",
        help="Installer final step: extract the bundled llama.cpp runtimes and "
             "download the hardware-matched uncensored model that becomes the "
             "default local AI (no cloud key needed).",
    )
    parser.add_argument(
        "--ytdlp-selfcheck",
        metavar="DIR",
        help="Internal: run the start-up check of a downloaded yt-dlp release in a "
             "short-lived child process and exit (see infra/ytdlp_overlay.py).",
    )
    parser.add_argument(
        "targets",
        nargs="*",
        help="Files or URIs to open (.torrent, magnet:, media files, html) — used by file associations.",
    )
    # Chrome's native messaging launches the host as:
    #   Deeptorrent4.exe chrome-extension://<id>/ --parent-window=<hwnd>
    # with no --native-messaging flag, so detect the extension origin in argv.
    args, unknown = parser.parse_known_args()
    chrome_origin = any(a.startswith("chrome-extension://") for a in unknown + args.targets)
    if not args.native_messaging and chrome_origin:
        args.native_messaging = True
        args.targets = []

    # --- yt-dlp update: start-up check of a downloaded release -----------
    # A bare child process of the frozen app (infra/ytdlp_overlay.py). It
    # comes before the log setup on purpose: the windowed child has no
    # stdout, writes its result to a file and must touch nothing else.
    if args.ytdlp_selfcheck:
        from infra.ytdlp_overlay import selfcheck_main
        sys.exit(selfcheck_main([args.ytdlp_selfcheck]))

    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

    _configure_logging(args.log_level)

    # --- Native messaging host mode (stdio, no GUI) ---
    if args.native_messaging:
        from config import DeeptorrentConfig
        from native_messaging.host import NativeMessagingHost
        native_config = DeeptorrentConfig.from_file(
            args.config or DeeptorrentConfig.default_config_path())
        host = NativeMessagingHost(api_port=native_config.download.control_api_port)
        host.run()
        return

    # --- Register/unregister native messaging host ---
    if args.register_native_host:
        from native_messaging.register import register_native_host
        success = register_native_host(extension_id=args.extension_id)
        print(f"Native host registration: {'success' if success else 'failed'}")
        return
    if args.unregister_native_host:
        from native_messaging.register import unregister_native_host
        success = unregister_native_host()
        print(f"Native host unregistration: {'success' if success else 'failed'}")
        return

    # --- Register/unregister file & protocol associations ---
    if args.register_associations:
        from infra.file_associations import register_associations
        print(f"File associations: {'registered' if register_associations() else 'failed'}")
        return
    if args.unregister_associations:
        from infra.file_associations import unregister_associations
        print(f"File associations: {'removed' if unregister_associations() else 'failed'}")
        return

    # --- Installer final step: one-shot Jackett bootstrap -----------------
    if args.setup_jackett:
        from gui.jackett_setup_dialog import run_setup_jackett_dialog
        return run_setup_jackett_dialog(config_path=args.config)

    # --- Installer final step: FlareSolverr extraction + Jackett link -----
    if args.setup_flaresolverr:
        from gui.jackett_setup_dialog import run_setup_jackett_dialog
        return run_setup_jackett_dialog(config_path=args.config, mode="flaresolverr")

    # --- Installer final step: local AI (llama.cpp + model download) ------
    if args.setup_localmodel:
        from gui.jackett_setup_dialog import run_setup_jackett_dialog
        return run_setup_jackett_dialog(config_path=args.config, mode="localmodel")

    # --- Single instance: forward opened files/URIs to a running DeepFlux ---
    if args.targets and _forward_to_running_instance(args.targets):
        return

    # GUI is the default and only user-facing interface. The CLI REPL is still
    # available via --cli for debugging/automation, but the packaged build
    # runs windowed (no console) so the REPL is effectively hidden.
    if not args.cli:
        if _decide_boot(args.targets, _MINI_BOOT_SUPPORTED) == "mini":
            # 7.8 fast path: the mini player IS the app's face — a compact
            # player (idle state = owner banner + Open file) with the full
            # app one ⤢ morph away (staged build behind a progress bar).
            from gui.mini_player import run_mini_player
            media_targets = [t.strip().strip('"') for t in args.targets
                             if t and t.strip()]
            sys.exit(run_mini_player(config_path=args.config,
                                     media=media_targets[0] if media_targets else None,
                                     queue=media_targets[1:]))
        from gui import run_gui
        sys.exit(run_gui(config_path=args.config, open_targets=args.targets))

    repl = Repl(config_path=args.config)
    try:
        repl.run()
    finally:
        repl.shutdown()


if __name__ == "__main__":
    main()
