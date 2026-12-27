"""Configuration loading and defaults for Deeptorrent."""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import threading
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List

try:
    from dotenv import load_dotenv

    load_dotenv()
except Exception:
    pass

logger = logging.getLogger(__name__)

# Serializes config.json writes across threads (see DeeptorrentConfig.to_file).
_config_write_lock = threading.Lock()

# The app's release version. Kept here (config is imported everywhere) so the
# telemetry ping and future callers share one source; the user-facing literals
# (window title, User Guide, installer.iss) are bumped by hand on release —
# see the version-bump checklist in AGENTS.md.
APP_VERSION = "10.1"


# Since 3.5.2 a SET of shared keys ships in the setup file so the app works
# out of the box for every download: the DeepSeek agent key plus the metadata/
# search provider keys (Perplexity, TMDb, OpenSubtitles, TPDB, StashDB, OMDb,
# Fanart.tv). The VALUES never live in git — they are loaded at import time
# from the untracked repo-root module ``_embedded_keys.py`` (present only on
# build machines; PyInstaller bundles it into the frozen app like any import);
# without it every shared key is simply empty and the app runs keyless.
# Precedence per slot: a saved user key, then the slot's own env var, then the
# shared key (DeepSeek additionally gated on the deepseek provider). Jackett
# stays env-only by decision. All other key fields still default to empty and
# the user enters their own (GUI settings dialogs or config.json).
#
# Since 3.5.9 the values in _embedded_keys.py are OBFUSCATED, never plaintext:
# each is a (salt_b64, blob_b64) pair where blob = key XOR sha256(salt+counter)
# keystream. That is obfuscation, not cryptography — the goal is that no key
# exists as a plaintext constant anywhere in the repo, the frozen PYZ or the
# installer, so a pyinstxtractor + constants dump comes up empty. Regenerate
# the file with ``python packaging/gen_embedded_keys.py``. Additionally,
# from_file remembers which config slots it filled with a shared key and
# to_file()/sanitized_dict() blank those slots again — the shared keys must
# never be persisted to config.json or a settings backup; they are re-injected
# from the bundle on every load instead.
def _decode_shared_value(raw: object) -> str:
    if isinstance(raw, str):  # legacy plaintext form (pre-3.5.9 file)
        return raw
    if not isinstance(raw, tuple) or len(raw) != 2:
        return ""
    try:
        salt = base64.b64decode(raw[0], validate=True)
        blob = base64.b64decode(raw[1], validate=True)
    except Exception:
        return ""
    pad = bytearray()
    counter = 0
    while len(pad) < len(blob):
        pad.extend(hashlib.sha256(salt + counter.to_bytes(4, "big")).digest())
        counter += 1
    value = bytes(b ^ p for b, p in zip(blob, bytes(pad))).decode("utf-8", "replace")
    # Fail closed: a wrong/tampered pair decodes to non-printable garbage.
    return value if value and all(32 <= ord(c) < 127 for c in value) else ""


def _load_shared_key(attr: str) -> str:
    try:
        import _embedded_keys  # local-only, gitignored
        return _decode_shared_value(getattr(_embedded_keys, attr, ""))
    except Exception:
        return ""


# Config slots (dotted path) that from_file filled with a SHARED key value in
# this process. to_file()/sanitized_dict() blank them again unless the user
# has since typed a different key into the slot (value mismatch = user-owned).
_SHARED_KEY_SLOTS: Dict[str, str] = {}


def _remember_shared_slot(path: str, value: str, shared: str) -> None:
    if shared and value == shared:
        _SHARED_KEY_SLOTS[path] = value


_SHARED_DEEPSEEK_API_KEY = _load_shared_key("SHARED_DEEPSEEK_API_KEY")
# Since 7.9 (owner 2026-11-17) the shipped DEFAULT agent is Venice AI's
# uncensored DeepSeek V4.1 Flash — this key is the out-of-box one now.
_SHARED_VENICE_API_KEY = _load_shared_key("SHARED_VENICE_API_KEY")
_SHARED_PERPLEXITY_API_KEY = _load_shared_key("SHARED_PERPLEXITY_API_KEY")
_SHARED_TMDB_API_KEY = _load_shared_key("SHARED_TMDB_API_KEY")
_SHARED_OPENSUBTITLES_API_KEY = _load_shared_key("SHARED_OPENSUBTITLES_API_KEY")
_SHARED_TPDB_API_KEY = _load_shared_key("SHARED_TPDB_API_KEY")
_SHARED_STASHDB_API_KEY = _load_shared_key("SHARED_STASHDB_API_KEY")
_SHARED_OMDB_API_KEY = _load_shared_key("SHARED_OMDB_API_KEY")
_SHARED_FANARTTV_API_KEY = _load_shared_key("SHARED_FANARTTV_API_KEY")
# Legacy community-room crypto secret from the pre-5.1 homegrown Room
# (retired: the Room tab now speaks the OnlyHumans protocol, which needs no
# embedded secret — its "universe key" is public-by-design and fetched from
# the hub at runtime). The slot stays so old installs keep loading and
# gen_embedded_keys.py needs no change; nothing reads it any more.
_SHARED_ROOM_KEY = _load_shared_key("SHARED_ROOM_KEY")


def shared_room_secret() -> str:
    """Legacy slot kept for compatibility — unused since the 5.1 OnlyHumans
    Room (the new room derives everything from a local identity keypair and
    the hub's public universe key)."""
    return _SHARED_ROOM_KEY


def llm_key_is_shared() -> bool:
    """True when the CURRENT in-memory llm.api_key is the injected shared
    key (not typed by the user). Used by the local-model UI to apply the
    same "default-state machine" switch rule as the installer step."""
    return "llm.api_key" in _SHARED_KEY_SLOTS


# DeepFlux is DeepSeek-native and also supports OpenAI-compatible endpoints.
# Provider capability metadata controls payload differences instead of assuming
# every endpoint accepts DeepSeek-specific fields.
LLM_PROVIDER_PRESETS: Dict[str, Dict[str, Any]] = {
    # DEFAULT since 7.9 (owner 2026-11-17): uncensored DeepSeek V4.1 Flash
    # (abliterated variant) through Venice's OpenAI-compatible API. Verified
    # live: function calling + reasoning effort (none/low/high/max — NO
    # "medium", mapped away below) + SSE streaming all work; 1M ctx / 131K
    # out; ~10% price premium over the censored direct model.
    "venice": {
        "label": "Venice AI (uncensored DeepSeek)",
        "base_url": "https://api.venice.ai/api/v1",
        "models": ["deepseek-v4-1-flash-uncensored"],
        "reasoning_effort": True,
        "effort_map": {"medium": "high"},
        "streaming": True,
        "tools": True,
        "key_hint": "Get one at https://venice.ai/settings-api\n"
                    "Uncensored DeepSeek V4.1 Flash, private inference.",
    },
    "deepseek": {
        "label": "DeepSeek API (direct)",
        "base_url": "https://api.deepseek.com",
        "models": ["deepseek-flash"],
        "reasoning_effort": True,
        "effort_map": {},
        "streaming": True,
        "tools": True,
        "key_hint": "Get one at https://platform.deepseek.com/api_keys\n"
                    "Required for the agent — left blank, the app runs in offline demo mode.",
    },
    "openrouter": {
        "label": "DeepSeek via OpenRouter",
        "base_url": "https://openrouter.ai/api/v1",
        "models": ["deepseek/deepseek-v4.1-flash"],
        "reasoning_effort": True,
        "effort_map": {"max": "xhigh"},
        "streaming": True,
        "tools": True,
        "key_hint": "Get one at https://openrouter.ai/keys\n"
                    "Uses OpenRouter's vendor/model slugs.",
    },
    "custom": {
        "label": "Custom OpenAI-compatible",
        "base_url": "",
        "models": [],
        "reasoning_effort": False,
        "effort_map": {},
        "streaming": True,
        "tools": True,
        "key_hint": "Enter the endpoint base URL, model name, and API key required by your provider.",
    },
    # Local AI (6.0): an uncensored GGUF served by the bundled llama.cpp
    # runtime (infra/local_model.py) on 127.0.0.1:8199 — no key, no cloud.
    # The model id must stay in sync with DEFAULT_MODEL_ID in
    # infra/local_model.py + infra/local_models.json (pinned by
    # tests/test_local_model.py). Hardware-matched installs may persist a
    # different manifest id into llm.model; the setup step manages that.
    "local": {
        "label": "Local AI (built-in, uncensored)",
        "base_url": "http://127.0.0.1:8199/v1",
        "models": ["qwen35-9b-uncensored-q4km"],
        "reasoning_effort": False,
        "effort_map": {},
        "streaming": True,
        "tools": True,
        "key_hint": "Runs a local uncensored model on your own GPU/CPU — no API "
                    "key, nothing leaves this PC. Download/remove models under "
                    "AI → Local models below.",
    },
}


@dataclass
class LLMConfig:
    # DEFAULT since 7.9 (owner 2026-11-17): venice = uncensored DeepSeek via
    # Venice AI; deepseek/openrouter/custom/local remain explicit choices.
    provider: str = "venice"  # venice (uncensored DeepSeek) / deepseek / openrouter / custom / local
    api_key: str = ""
    base_url: str = ""
    # Model lineup: empty = the provider preset's default (venice ships
    # deepseek-v4-1-flash-uncensored — Venice's abliterated DeepSeek V4.1
    # Flash, verified live 2026-11-17: function calling + reasoning effort
    # + SSE all work, 1M ctx). An explicit default MODEL name here would
    # ride along when a config omits the field and 404 on other providers
    # (openrouter needs vendor slugs), so "" is deliberate. The direct
    # API's deepseek-flash is V4.1-Flash (2026-09 lineup). fast_model ""
    # means summaries fall back to the main model.
    model: str = ""                      # main agent model ("" = preset default)
    # Dropped high → low (2026-11-21, owner: "taking too long to stop
    # thinking and give an answer"): high effort on the flash models makes
    # every turn — including the final-answer turn — emit a long CoT before
    # any visible text. Low keeps tool-planning quality at a fraction of the
    # thinking latency; the user can pick High/Max in the AI settings page
    # (exposed same day) and old saved "high" defaults migrate once via
    # effort_defaults_gen below. Summaries always use "low" regardless.
    reasoning_effort: str = "low"
    custom_reasoning_effort: bool = False
    fast_model: str = ""                 # summaries/quick replies ("" = main model)
    # Raised 2026-11-17 (owner: "can we increase the limits?", after 8.0):
    # 40/50/100 → 80/100/200. Every config save persists the whole llm
    # section, so from_file remaps the OLD defaults to these once via
    # limits_defaults_gen below; explicit non-default values survive.
    max_turns: int = 80             # ReAct loop cap per user message; the loop self-terminates when the model stops calling tools
    max_llm_calls: int = 100
    max_tool_calls: int = 200
    # REMOVED 2026-10-20 (owner): the wall-clock task cap killed long deep
    # searches mid-sweep. The field stays for saved-config compat but is no
    # longer enforced by the loop; tasks are bounded by max_llm_calls /
    # max_tool_calls / repeated-call limits and the Stop button instead.
    task_timeout_seconds: int = 0
    repeated_call_limit: int = 3
    context_budget_tokens: int = 64000
    response_reserve_tokens: int = 8000
    history_budget: int = 60        # max history messages sent to the LLM; oldest turns dropped first (0 = unlimited)
    stream: bool = True             # stream tokens to the UI as they arrive
    memory_enabled: bool = True     # persistent local memory (markdown files on disk)
    memory_dir: str = ""            # empty = default (~/.deeptorrent/memory)
    # YOLO mode (owner request 2026-10-13; default ON since 7.6, owner
    # decision 2026-11-07): the agent NEVER asks for tool confirmation —
    # run_shell, deletions, everything executes immediately.
    # Deliberately NOT settable by the agent itself (set_settings deny list):
    # a prompt injection must not be able to unlock its own gates.
    # Existing installs migrate once via yolo_defaults_gen below.
    yolo_mode: bool = True
    # 6.4.2 (owner 2026-10-21): stamped TRUE only when the USER explicitly
    # saves the local provider in the GUI. from_file migrates any provider
    # == "local" WITHOUT this stamp back to the DeepSeek default — that is
    # how pre-6.4.1 auto-switched installs get forced onto the built-in key
    # via auto-update, while a deliberate local choice survives.
    local_chosen: bool = False


@dataclass
class IndexerConfig:
    url: str = "http://localhost:9117"  # Jackett base URL
    api_key: str = ""
    torznab_path: str = "/api/v2.0/indexers/all/results/torznab"
    # 25s (down from 60, 2026-10-13): measured live over all 96 configured
    # indexers — answered queries p50 1.0s / p95 7.8s / max 12.2s; the only
    # ~20s responses were dead sites (Error 522). Saved configs keep their
    # own value; only fresh installs get this default.
    timeout: int = 25
    # Start Jackett automatically when it's configured but not running
    # (Windows service first, then the tray/console executable).
    auto_start: bool = True
    jackett_path: str = ""  # explicit Jackett exe path; empty = auto-detect
    # FlareSolverr API URL pushed into Jackett's server config (admin API)
    # when set via Jackett Settings — 19 of 22 failing indexers in the
    # 2026-10-13 study were Cloudflare-challenged with no FlareSolverr.
    # Empty = never touch Jackett's own setting.
    flare_solverr_url: str = ""


@dataclass
class WebSearchConfig:
    provider: str = "perplexity"  # perplexity (last-resort backup; skipped without a key)
    api_key: str = ""
    brave_api_key: str = ""       # Brave Search API key — used between DDG and Perplexity
    cx: str = ""
    base_url: str = ""


@dataclass
class TorrentsConfig:
    """libtorrent session settings."""
    download_rate_limit_kb: int = 0  # KB/s, 0 = unlimited
    upload_rate_limit_kb: int = 0
    listen_port: int = 0             # 0 = random port each start
    max_connections: int = 0         # 0 = libtorrent default
    restore_completed: bool = True   # keep completed torrents in the list across restarts
    # Queue / concurrency — 0 means unlimited / use libtorrent default.
    max_downloading_torrents: int = 5
    max_seeding_torrents: int = 5
    max_active_torrents: int = 10
    max_queued_torrents: int = 0
    auto_manage_interval_seconds: int = 30
    # Seeding limits — 0 means disabled (unlimited).
    seed_ratio_limit: float = 0.0
    seed_time_limit_minutes: int = 0
    # Crash-safe persistence cadence.
    auto_save_state_seconds: int = 60


@dataclass
class WatchdogConfig:
    enabled: bool = False
    stall_threshold_seconds: int = 300
    cooldown_seconds: int = 1800
    auto_heal: bool = False


@dataclass
class RSSFeed:
    """A single RSS feed subscription."""
    url: str = ""
    name: str = ""
    mode: str = "monitor"  # "monitor" = load only, "auto_download" = download all
    category: str = "Other"
    last_checked: str = ""
    seen_items: List[str] = field(default_factory=list)


@dataclass
class RSSConfig:
    feeds: List[RSSFeed] = field(default_factory=list)
    check_interval_seconds: int = 300  # 5 minutes


@dataclass
class Bookmark:
    title: str = ""
    url: str = ""
    folder: str = ""  # "/" -separated folder path (e.g. "News/Tech"); "" = top level


DEFAULT_BROWSER_HOMEPAGE = "https://deepflux.space/"
BROWSER_SEARCH_ENGINES = {
    "google": "https://www.google.com/search?q={query}",
    "duckduckgo": "https://duckduckgo.com/?q={query}",
    "bing": "https://www.bing.com/search?q={query}",
    "brave": "https://search.brave.com/search?q={query}",
}


@dataclass
class BrowserConfig:
    homepage: str = DEFAULT_BROWSER_HOMEPAGE  # empty migrates to the default on load
    search_engine: str = "google"
    bookmarks: List[Bookmark] = field(default_factory=list)
    adblock_enabled: bool = True
    adblock_disabled_sites: List[str] = field(default_factory=list)
    extension_enabled: bool = False  # Video grabber (browser extension JS injection) — off by default
    gpu_preference: str = "integrated"  # browser GPU: "integrated" (power-saving, default since 7.6 — owner decision 2026-11-07) | "dedicated" | "auto" (Windows decides)
    grabber_auto_queue: bool = False  # Site Grabber: queue search results without a Download click
    grabber_auto_limit: int = 5  # max videos the Site Grabber auto-queues per search/page
    grabber_last_site: str = ""  # Site Grabber: last site searched (prefill when no tab is open)
    grabber_search_templates: Dict[str, str] = field(default_factory=dict)  # host -> search URL pattern that worked
    agent_content_permissions: Dict[str, str] = field(default_factory=dict)
    restore_tabs: bool = True
    open_tabs: List[str] = field(default_factory=list)
    active_tab: int = 0
    history_enabled: bool = True
    history_retention_days: int = 90
    zoom_by_origin: Dict[str, float] = field(default_factory=dict)


@dataclass
class DownloadCategory:
    """Per-category download folder mapping."""
    name: str = ""
    folder: str = ""
    extensions: List[str] = field(default_factory=list)


@dataclass
class SourceConfig:
    """A single search source (torrent indexer or website)."""
    id: str = ""           # Jackett indexer id or unique slug
    name: str = ""         # Display name
    url: str = ""          # Site link / homepage
    type: str = "public"   # "public", "private"
    enabled: bool = True
    categories: List[str] = field(default_factory=list)  # e.g. ["Movies", "TV"]
    popularity: int = 0    # 0 = unknown (falls back to DEFAULT_SOURCE_POPULARITY); higher = searched earlier
    # Provenance (2026-10-13 Jackett study): "jackett" entries are managed by
    # the Jackett sync (auto-removed when Jackett drops the definition),
    # "manual" entries come from the user/agent and are never auto-removed.
    # "" = legacy (pre-field) — treated as jackett for queries, never dropped.
    origin: str = ""
    # Torznab category ids this indexer supports (fetched by the Jackett
    # sync from t=indexers <caps>; empty = unknown, never filtered).
    torznab_caps: List[int] = field(default_factory=list)


# Rough popularity tiers for known sources (higher = more popular / better seeded).
# Used to search the most productive sources first and stop early.
DEFAULT_SOURCE_POPULARITY: Dict[str, int] = {
    "iptorrents": 100,
    "1337x": 95,
    "nyaasi": 95,
    "thepiratebay": 90,
    "subsplease": 90,
    "rutracker-ru": 90,
    "torrentgalaxy": 85,
    "noname-club": 85,
    "sukebeinyaasi": 85,
    "therarbg": 85,
    "torrentgalaxyclone": 85,
    "audiobookbay": 80,
    "internetarchive": 80,
    "rutor": 80,
    "torrentdownloads": 80,
    "byrutor": 75,
    "ehentai": 75,
    "ebookbay": 75,
    "torrentdownload": 75,
    "acgrip": 70,
    "dmhy": 70,
    "extto": 70,
    "mikan": 70,
    "showrss": 70,
    "torrent9": 70,
    "zamundarip": 70,
    "bangumi-moe": 65,
    "dontorrent": 65,
    "epublibre": 65,
    "limetorrents": 65,
    "mactorrentsdownload": 65,
    "shanaproject": 65,
    "torrentscsv": 65,
    "catorrent": 60,
    "linuxtracker": 60,
    "torrentkitty": 60,
    "megapeer": 55,
}


def source_popularity(src: SourceConfig) -> int:
    """Effective popularity: explicit per-source value wins, then the built-in map."""
    return src.popularity or DEFAULT_SOURCE_POPULARITY.get(src.id, 0)


# No built-in sources: fresh installs start with an empty list (the installer
# also replaces config.json on every install, so upgrades start empty too).
# Users add their own sources or fetch configured indexers from Jackett;
# DEFAULT_SOURCE_POPULARITY still ranks any user-added source whose id
# matches a known one. Anything added here is merged into existing user
# configs by from_file (match by id, Jackett-style).
DEFAULT_SOURCES: List[SourceConfig] = []


@dataclass
class SourcesConfig:
    """Configuration for agent search sources."""
    sources: List[SourceConfig] = field(default_factory=lambda: list(DEFAULT_SOURCES))
    # When True, the agent uses Jackett to search all enabled sources.
    # When False, the agent uses web search (Perplexity) as a fallback.
    use_jackett: bool = True
    # Search strategy tunables (source web-search path).
    search_batch_size: int = 5   # sources queried concurrently per round, most popular first
    min_results: int = 5         # stop searching more sources once this many results are found
    min_seeders: int = 10        # Jackett path: private results with this many seeds make public results unnecessary
    last_jackett_fetch: float = 0.0  # epoch of last successful source sync (infra.jackett); 0 = never


@dataclass
class DownloadConfig:
    """Configuration for the IDM-style download manager."""
    # 1 since 2026-11-17 (owner: one download at a time by default; was 3).
    # Existing configs ride the ui_defaults_gen 2→3 remap below.
    max_concurrent: int = 1
    max_connections_per_download: int = 8       # 1–32
    default_folder: str = str(Path.home() / "Downloads" / "DeepFlux")
    bandwidth_limit_bps: int = 0                # 0 = unlimited
    auto_start: bool = True
    segment_threshold_mb: int = 1               # files smaller than this use single-stream
    control_api_port: int = 53742
    ffmpeg_path: str = ""                       # empty = use bundled
    stream_max_height: int = 0
    youtube_max_height: int = 1080
    youtube_subtitles: bool = False
    youtube_playlists: bool = False
    youtube_update_check: bool = True           # warn when yt-dlp is outdated (dlmgr/ytdlp_update.py)
    ytdlp_last_check: float = 0.0               # epoch of last freshness probe; 0 = never
    # Install pinned yt-dlp releases without asking (infra/ytdlp_overlay.py).
    # Off by default; the AGENT can never switch it on (agent/tools.py).
    ytdlp_auto_update: bool = False
    categories: List[DownloadCategory] = field(default_factory=list)


@dataclass
class IPTVSourceConfig:
    """A saved IPTV source (M3U URL, local M3U file, Xtream Codes login, or
    local media folder — url is the directory path for the latter).

    Credentials (Xtream password) are persisted in the user's config file like
    the rest of DeepFlux's settings, but are never logged by the IPTV
    subsystem.
    """
    id: str = ""
    name: str = ""
    kind: str = "m3u_url"          # "m3u_url" | "m3u_file" | "xtream" | "local_folder"
    url: str = ""
    user_agent: str = ""
    referer: str = ""
    username: str = ""
    password: str = ""
    enabled: bool = True
    auto_refresh_minutes: int = 0  # 0 = manual only
    epg_url: str = ""              # optional XMLTV EPG URL (when the playlist doesn't declare one)
    content_type: str = "auto"     # "auto" | "live" | "vod" — force the whole
                                   # playlist into that section (user override
                                   # for providers where heuristics guess wrong)
    # Hide patterns (a view rule, never applied to the playlist): entries
    # whose group / name matches are left out of the Play tab's lists, counts
    # and search; favorites stay visible. Comma/semicolon/new-line separated.
    exclude_groups: str = ""
    exclude_names: str = ""


@dataclass
class IPTVConfig:
    """Configuration for the IPTV tab."""
    sources: List[IPTVSourceConfig] = field(default_factory=list)
    tmdb_api_key: str = ""  # user enters their own in IPTV Settings; empty = TVmaze/Wikipedia fallback
    # OMDb — free key from omdbapi.com/apikey.aspx. Fallback when TMDb has
    # no key or misses (older/obscure/non-English titles).
    omdb_api_key: str = ""
    # Fanart.tv — free personal key from fanart.tv/get-an-api-key. Backdrop
    # supplement: enriches backdrops after TMDb/TVMaze resolve a poster.
    fanarttv_api_key: str = ""
    # Provider enable/disable flags. Default: all enabled. When a provider's
    # key is empty, it's automatically skipped regardless of this flag. These
    # flags let the user disable a provider even when a key is present (e.g.
    # disable StashDB if its responses are too slow).
    enable_javbus: bool = True
    enable_javlibrary: bool = True
    enable_fanza: bool = True
    enable_wikipedia: bool = True
    # missav — keyless JAV catalogue search by Chinese title (Recombee API;
    # strict ≥0.85 CJK-similarity auto-match + the backend of the manual
    # Identify picker, which keeps working even when this is off).
    enable_missav: bool = True
    # ThePornDB — metadata/posters for adult VOD, which TMDb filters out of
    # its search results entirely. Empty = adult entries just fall through to
    # TMDb (and usually stay artwork-less).
    tpdb_api_key: str = ""
    # StashDB — community-driven adult metadata DB (GraphQL API). Second
    # source for western adult VOD alongside TPDB; needs a free key from
    # stashdb.org. Empty = adult chain uses TPDB only.
    stashdb_api_key: str = ""
    # Last-resort poster: grab a frame from the stream with FFmpeg when no
    # metadata provider matched. Only ever runs for tiles on screen.
    framegrab_posters: bool = True
    # OpenSubtitles.com subtitle downloads in the player (CC menu). Key is
    # required; account credentials are optional and raise the daily quota.
    opensubtitles_api_key: str = ""
    opensubtitles_username: str = ""
    opensubtitles_password: str = ""
    # Auto-selected on playback when a track with this language exists
    # (ISO 639-1 "en" or 639-2 "eng" both work). Empty = player default.
    preferred_audio_lang: str = ""
    preferred_sub_lang: str = ""
    # Global XMLTV EPG URL, applied to every source that doesn't have its own
    # per-source epg_url. Precedence: per-source > this > playlist url-tvg.
    # Times are stored as epoch (offsets honored), so the guide is correct in
    # whatever timezone the system is in.
    epg_url: str = ""
    cache_dir: str = ""             # empty = default (~/.deeptorrent/iptv)
    # Artwork disk cache cap, enforced by LRU eviction (ArtworkCache.
    # enforce_size_limit). 10 GB default: posters are small and re-downloading
    # evicted art is cheap, but a big playlist cache is worth keeping.
    cache_limit_mb: int = 10240
    # Xtream get_series_info is one request per show.  A low bounded default
    # avoids provider rate limits while still filling episode lists promptly.
    xtream_series_concurrency: int = 2
    cache_seconds: int = 15         # network stream startup buffer (seconds)
    # Volatile mpv live pause/rewind cache. This is bounded RAM/disk cache, not
    # durable timeshift; retained time varies with stream bitrate. 0 disables.
    live_pause_buffer_seconds: int = 300
    # Empty uses ~/Videos/DeepFlux Recordings.
    recording_dir: str = ""
    hwdec: str = "auto-safe"        # mpv hardware decoding mode
    interpolation: bool = True      # mpv smoothmotion frame blending (GPU cost)
    # SVP 4 (SmoothVideo Project) true motion interpolation. Nothing is
    # bundled — this only cooperates with the user's own SVP install (see
    # iptv/svp.py). Default ON: with no SVP installed it is a harmless no-op,
    # so SVP users get true motion for files/VOD out of the box. Live TV
    # NEVER uses SVP regardless of this flag (PlayerWidget._svp_wanted_for);
    # forces copy-back hwdec while active.
    svp_enabled: bool = True
    # MilkDrop (Butterchurn) visualization while audio-only media plays.
    # milkdrop_preset is a .milk filename from the shipped MilkDrop/ folder or
    # ~/.deeptorrent/presets; empty = the first one found.
    milkdrop_enabled: bool = True
    milkdrop_preset: str = ""
    preferred_player: str = "mpv"   # "mpv" | "vlc"
    enable_epg: bool = True
    auto_try_next_source: bool = False
    # -- LAN sharing (iptv/sharing.py). OFF by default: the one feature
    # that listens beyond this PC. Every share_* field is denied to the
    # agent (agent/tools.py::_SETTINGS_DENY_PATHS) — a prompt injection must
    # never open a port or widen who may use it.
    share_enabled: bool = False
    share_port: int = 5005
    share_username: str = ""       # this app's own login for players — never a provider's
    share_password: str = ""       # (generated on the settings page when empty)
    share_max_streams: int = 4     # streams sent THROUGH this PC at once
    share_proxy_mode: str = "auto"  # "auto" (only what a TV can't play alone) | "always" | "never"
    share_discovery: bool = True   # answer SSDP / HDHomeRun discovery
    share_allowed_networks: str = ""  # "" = private networks only; "any"; else CIDRs, comma-separated
    share_device_id: str = ""       # the tuner's id on the network (8 hex), made by the settings page
    # While a stream is playing, cap torrent rates so the video doesn't starve.
    throttle_torrents: bool = True
    throttle_download_kb: int = 4096   # KB/s while playing (only lowers, never raises)
    throttle_upload_kb: int = 512      # upload saturation is what usually kills streams
    # Player audio state — persisted across restarts.
    volume: int = 100
    muted: bool = False
    # Video overscan (% linear scale-up) — pushes dirty broadcast edge
    # rows/columns off-screen so they don't show as a faint bright line.
    overscan_pct: float = 0.5
    # Audio sync offset in seconds (audio-delay). Positive delays the audio
    # to compensate for video-path latency such as SVP 4 motion interpolation,
    # whose frame synthesis renders behind the audio clock. Adjusted live from
    # the player's audio menu / +/- keys and persisted for the next playback.
    audio_delay: float = 0.0
    # Movies/Series sidebar grouping: "year" (release year under each
    # category, yearless entries under "Others") or "category" (flat
    # provider groups).
    vod_group_mode: str = "year"
    # Multiview grid layout on the Play tab: "4x4" (16 tiles), "2x2"
    # (quadrants), "1x2" (dual split, side by side), "2x1" (dual split,
    # stacked). Remembered across restarts; stale/hand-edited values fall
    # back to 4x4 at use (registry in gui/multiview.py).
    multiview_layout: str = "4x4"


@dataclass
class VoiceConfig:
    """Voice input for the agent box — local faster-whisper, fully offline.

    The whisper model is downloaded from HuggingFace on first use into
    ~/.deeptorrent/models/ and cached there."""
    enabled: bool = True
    model: str = "base"     # tiny / base / small / medium / large-v3
    language: str = ""      # ISO 639-1 ("en", "pt", …); empty = auto-detect
    device: str = "auto"    # auto / cpu / cuda
    auto_send: bool = True  # send the transcript straight to the agent


@dataclass
class ChatConfig:
    """DeepFlux Room — the Room page embeds the OnlyHumans join portal
    (onlyhumans.deepflux.space/join) with the community word pre-filled
    (#room=deepflux; same word = same room across DeepFlux, the
    OnlyHumans app and the browser). default_word feeds that URL;
    nickname/auto_join/last_word are the 5.1 native-member fields — kept
    so old configs load unchanged, no longer consumed by the GUI."""
    nickname: str = ""         # 5.1 native member (unused by the portal host)
    auto_join: bool = True     # 5.1 native member (unused by the portal host)
    default_word: str = "deepflux"  # the DeepFlux community room word
    last_word: str = ""        # 5.1 native member (unused by the portal host)


@dataclass
class StatsConfig:
    """Anonymous usage ping (see infra/telemetry.py).

    While the app runs it POSTs a tiny heartbeat to the project website
    (deepflux.space) every few minutes so the site can show a live
    "users online" count. The payload is a random install id (generated once,
    stored in ~/.deeptorrent/install_id), the app version and the OS —
    nothing else, no identifiers, no paths, no usage details."""
    ping_enabled: bool = True


@dataclass
class UpdaterConfig:
    """In-app auto-update, Windows frozen builds only (infra/updater.py).

    The app checks deepflux.space/deepflux/latest.json daily; when a newer
    version is out it offers to download the new setup exe and reinstall
    silently (the install is per-user, so no UAC). Checking is on by
    default; INSTALLING always requires an explicit click in the update
    dialog — nothing is ever installed automatically."""
    check_enabled: bool = True
    skip_version: str = ""    # version the user dismissed with "Skip this version"
    last_check: float = 0.0   # epoch of the last feed probe; 0 = never


def _cfg_int(value: object, default: int, low: int, high: int) -> int:
    """An int out of the config file that never raises: an empty, damaged
    or out-of-range entry reads as the default, clamped to its range."""
    try:
        number = int(value) if not isinstance(value, bool) else default
    except (TypeError, ValueError, OverflowError):
        number = default
    return max(low, min(high, number))


def _cfg_device_id(value: object) -> str:
    """A sharing device id as the config holds it: 8 hex digits, or ''."""
    text = str(value or "").strip().upper()
    return text if len(text) == 8 and all(ch in "0123456789ABCDEF" for ch in text) else ""


def _gpu_pref_of(browser: dict) -> str:
    """Browser GPU preference with legacy migration: the 7.4–7.5 era used a
    boolean (force_dedicated_gpu: True→"dedicated", False→"auto"); fresh
    configs get the 7.6 default "integrated" (owner decision 2026-11-07 —
    the dGPU pin's DXGI detection chain destabilized at least one machine
    and the integrated path needs no adapter detection at all)."""
    pref = browser.get("gpu_preference")
    if pref in ("integrated", "dedicated", "auto"):
        return pref
    if "force_dedicated_gpu" in browser:
        # Saved by a 7.4–7.5 build: preserve that explicit choice.
        return "dedicated" if browser["force_dedicated_gpu"] else "auto"
    return "integrated"


@dataclass
class MiniPlayerConfig:
    """The mini player — DeepFlux's default lightweight boot surface (7.8,
    FAST_VIDEO_OPEN_STUDY.md). Small always-ready player window; the full
    app is one morph button away. This section holds only UI state; playback
    preferences (hwdec, preferred backend) stay in ``iptv`` so the mini
    player and the Play tab share them."""
    # Window geometry (base64 QWidget.saveGeometry) — persisted on close.
    geometry: str = ""
    volume: int = 80
    muted: bool = False
    # Last folder browsed by "Open file…" — QFileDialog reopens there.
    last_folder: str = ""


@dataclass
class SystemHealthConfig:
    """System Health tab (infra/system_health.py + gui/system_health_tab.py).

    Sampling is ON DEMAND ONLY — the successor contract to the removed 7.6
    hardware HUD (owner 2026-11-18: "only does readings when that tab is
    selected"): numbers are read while the System Health tab is the
    SELECTED tab, or when the agent's system_health tool is called — never
    on a background cadence. These fields are deliberately absent from the
    agent's settings whitelist (_SETTINGS_SECTIONS in agent/tools.py):
    warning thresholds are user-only, so a prompt injection can never
    silence an overheating / disk-full warning."""
    # Live-meter cadence while the tab is open (seconds, clamped 1–30).
    refresh_seconds: float = 2.0
    # Temperature warning thresholds (°C; None-valued readings never warn).
    temp_warn_gpu_c: int = 85
    temp_warn_cpu_c: int = 90
    # Drive (SMART/NVMe) temperature threshold, same contract.
    temp_warn_disk_c: int = 60
    # Per-volume free-space warning: fires under EITHER floor.
    disk_min_free_gb: float = 10.0
    disk_min_free_percent: int = 10


@dataclass
class DeeptorrentConfig:
    llm: LLMConfig = field(default_factory=LLMConfig)
    indexer: IndexerConfig = field(default_factory=IndexerConfig)
    web_search: WebSearchConfig = field(default_factory=WebSearchConfig)
    watchdog: WatchdogConfig = field(default_factory=WatchdogConfig)
    rss: RSSConfig = field(default_factory=RSSConfig)
    browser: BrowserConfig = field(default_factory=BrowserConfig)
    download: DownloadConfig = field(default_factory=DownloadConfig)
    torrents: TorrentsConfig = field(default_factory=TorrentsConfig)
    iptv: IPTVConfig = field(default_factory=IPTVConfig)
    mini_player: MiniPlayerConfig = field(default_factory=MiniPlayerConfig)
    voice: VoiceConfig = field(default_factory=VoiceConfig)
    chat: ChatConfig = field(default_factory=ChatConfig)
    stats: StatsConfig = field(default_factory=StatsConfig)
    updater: UpdaterConfig = field(default_factory=UpdaterConfig)
    system_health: SystemHealthConfig = field(default_factory=SystemHealthConfig)
    sources: SourcesConfig = field(default_factory=SourcesConfig)
    default_save_path: str = str(Path.home() / "Downloads" / "DeepFlux")
    categories: List[str] = field(default_factory=lambda: ["Movies", "TV", "Software", "Other"])
    log_level: str = "INFO"
    # Reserved: auto-open completed videos in the Player (currently indicator-only).
    autoplay_completed_video: bool = True
    # UI state (window geometry base64, last active tab) — persisted on close.
    ui_geometry: str = ""
    ui_last_tab: int = 0
    # System tray: completion toasts. (Closing the window quits the app.)
    ui_notifications: bool = True
    # Splitter states (name -> base64 QSplitter.saveState) — persisted on close.
    ui_splitters: Dict[str, str] = field(default_factory=dict)
    # Commander locations are paths, not splitter integers/state. Keeping this
    # separate also lets invalid or unavailable folders fail closed on restore.
    ui_commander_paths: Dict[str, str] = field(default_factory=dict)
    # Commander favorite folders (star button / Ctrl+1..9) — abs paths kept
    # as-is; a favorite may point at removable media that is offline today.
    ui_commander_favorites: List[str] = field(default_factory=list)
    # Commander folder tabs per side ("left"/"right" -> list of abs paths);
    # ui_commander_paths keeps the CURRENT tab of each side.
    ui_commander_tabs: Dict[str, List[str]] = field(default_factory=dict)
    # Commander "Size" toggle: show the Size column incl. recursive folder
    # sizes (background walk, session-cached). Owner request 2026-11-19,
    # default ON. Top-level so the agent can never switch it off.
    ui_commander_folder_sizes: bool = True
    # Agent debug mode: raw tool args/results, full reasoning, watchdog activity in chat.
    ui_agent_debug: bool = True
    # v5: the agent quick-ask side panel is open (restored on launch).
    ui_agent_panel: bool = False
    # UI language ("en" English default, "zh" Simplified Chinese) — applied
    # once at startup by gui/i18n.set_language; takes effect next launch.
    # Top-level (not inside a section) on purpose: the agent's settings
    # whitelist only iterates section dataclasses, so the UI language stays
    # user-controlled like the rest of the ui_* state fields.
    ui_language: str = "en"
    # Order of the Play tab's channel lists: "" = as the provider lists
    # them, "chno" = by channel number, "name" = A to Z (iptv.visibility).
    # Top-level like ui_language: a view choice the agent cannot switch.
    ui_iptv_sort: str = ""
    # UI font size ("micro" | "small" | "medium" | "large") — scales the app
    # font and every stylesheet font-size (gui/fonts.set_font_scale/
    # scale_qss); applied once at startup, takes effect next launch.
    # Top-level for the same reason as ui_language: stays user-controlled,
    # agent cannot set it. Default "small" since 2026-11-23, owner
    # ("let's try small and blue instead"; lineage: medium → small
    # 2026-11-04 → micro 2026-11-17 → medium → small again, same day);
    # from_file migrates old saved defaults once per generation
    # (ui_defaults_gen below).
    ui_font_size: str = "small"
    # UI text color theme ("white" | "light_blue" | "blue" | "dark_blue") —
    # rewrites every stylesheet text color via gui/fonts.scale_qss; applied
    # once at startup, takes effect next launch. Top-level for the same
    # reason as ui_language: stays user-controlled, agent cannot set it.
    # Default "blue" since 2026-11-23, owner ("let's try small and blue
    # instead"; lineage: white → light_blue 2026-11-04 → dark_blue
    # 2026-11-17 → light_blue → blue, same day); from_file migrates old
    # saved defaults once per generation (ui_defaults_gen below).
    ui_text_theme: str = "blue"
    # Generation stamp for one-time default migrations: config saves persist
    # the then-defaults into every config.json, so "saved default" is
    # indistinguishable from "never chose". gen 1 → 2 (2026-11-04) remapped
    # the 7.0/7.1 defaults (medium/white → small/light_blue). gen 2 → 3
    # (2026-11-17, owner) remaps the previous defaults to the new ones
    # (small → micro, light_blue → dark_blue, download.max_concurrent 3 → 1).
    # gen 3 → 4 (2026-11-23, owner) reversed 3's UI choices (micro → medium,
    # dark_blue → light_blue); gen 4 → 5 (same day, owner changed their
    # mind: "let's try small and blue instead") remaps those to the final
    # small/blue. Each remap runs exactly once; explicit post-stamp choices
    # always survive.
    ui_defaults_gen: int = 5
    # Generation stamp for the one-time YOLO-default migration: llm.yolo_mode
    # shipped False since 5.8 and every config save persists the whole llm
    # section, so a saved False is almost always "never chose" — a bare
    # default flip would never reach existing installs. gen 1 → 2
    # (2026-11-07, owner: YOLO on by default) remaps saved False → True
    # exactly once; a deliberate later Off persists normally.
    yolo_defaults_gen: int = 2
    # Generation stamp for the one-time agent-limits migration: the pre-8.0
    # defaults (40/50/100) were persisted into every config.json by any save,
    # so remapping them needs a stamp, not a bare default flip. gen 1 → 2
    # (2026-11-17, owner) remaps old defaults → 80/100/200 exactly once;
    # explicitly chosen values never match the remap and survive.
    limits_defaults_gen: int = 2
    # Generation stamp for the one-time reasoning-effort migration: "high"
    # was the shipped default since the beginning and every config save
    # persists the whole llm section, so a saved "high" is almost always
    # "never chose" — and until 2026-11-21 there was no UI to choose one.
    # gen 1 → 2 (2026-11-21, owner: default low for faster answers) remaps
    # saved "high" → "low" exactly once; any other saved value (agent-set
    # via set_settings) and post-stamp High choices survive.
    effort_defaults_gen: int = 2

    @classmethod
    def from_file(cls, path: str) -> "DeeptorrentConfig":
        data: Dict[str, Any] = {}
        if os.path.isfile(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
            except Exception as exc:
                logger.warning("Failed to load config from %s: %s", path, exc)

        # Builds before 3.5.9 persisted the shared keys into config.json
        # (to_file serialized what from_file had injected). Forget any saved
        # value that IS a current shared key: the slots below re-inject it in
        # memory, and the next save scrubs the file for good. A genuinely
        # user-typed key never matches and is kept.
        for _path, _shared in (
            (("llm", "api_key"), _SHARED_DEEPSEEK_API_KEY),
            (("llm", "api_key"), _SHARED_VENICE_API_KEY),
            (("web_search", "api_key"), _SHARED_PERPLEXITY_API_KEY),
            (("iptv", "tmdb_api_key"), _SHARED_TMDB_API_KEY),
            (("iptv", "opensubtitles_api_key"), _SHARED_OPENSUBTITLES_API_KEY),
            (("iptv", "tpdb_api_key"), _SHARED_TPDB_API_KEY),
            (("iptv", "stashdb_api_key"), _SHARED_STASHDB_API_KEY),
            (("iptv", "omdb_api_key"), _SHARED_OMDB_API_KEY),
            (("iptv", "fanarttv_api_key"), _SHARED_FANARTTV_API_KEY),
        ):
            _node: Any = data
            for _key in _path[:-1]:
                _node = _node.get(_key, {}) if isinstance(_node, dict) else {}
            if _shared and isinstance(_node, dict) and _node.get(_path[-1]) == _shared:
                _node[_path[-1]] = ""

        # Environment variables fill in secrets only when the config file
        # doesn't already set them — a saved GUI edit must never be clobbered
        # by a machine-level env var on every launch.
        # The DeepSeek env var only fills the key slot when DeepSeek is the
        # configured provider — it must not leak into OpenRouter calls.
        # Since 3.5 the shared DeepSeek key (see _SHARED_DEEPSEEK_API_KEY) is
        # the last-resort fallback for the same slot, under the same gate.
        # "dummy" is the no-key placeholder a keyless boot writes — never a
        # deliberate provider choice — so a config that fossilized on it
        # (e.g. an old keyless build, preserved by the no-wipe installer)
        # still gets the shared key AND heals back to deepseek (2026-09-19:
        # fresh installs must get the built-in key the first time they run).
        _llm = data.setdefault("llm", {})
        # 6.4.2 migration (owner 2026-10-21): the pre-6.4.1 installer and
        # download flows AUTO-SWITCHED the provider to "local" — those
        # configs carry no `local_chosen` stamp. Force them back onto the
        # built-in DeepSeek default on load (auto-updaters included), while
        # a local provider the user explicitly saved through the new GUI
        # (stamped) is never touched. Runs BEFORE the shared-key injection
        # so the flipped config gets the built-in key, and clears the local
        # base URL too — a leftover 127.0.0.1:8199 base would make the
        # deepseek provider POST to the local server.
        if _llm.get("provider") == "local" and not _llm.get("local_chosen"):
            _llm["provider"] = "venice"
            _llm["model"] = "deepseek-v4-1-flash-uncensored"
            _llm["fast_model"] = ""
            _llm["base_url"] = ""
        # 7.9 migration (owner 2026-11-17): the shipped default agent moved
        # from the shared DeepSeek direct key to Venice AI's UNCENSORED
        # DeepSeek V4.1 Flash. Installs still riding the shared key (the
        # pre-scrub above already blanked it), keyless installs, and
        # fossilized "dummy" configs flip to venice — but ONLY when a
        # Venice key actually exists to move onto (keyless builds keep
        # their demo mode instead of flip-flopping), and never when the
        # user's OWN key (saved, or via the DEEPSEEK_API_KEY env var) or an
        # explicit provider choice (openrouter/custom/stamped-local) is in
        # play. Runs BEFORE the key injection so the flipped config gets
        # the built-in Venice key; stale direct-API model names move to the
        # venice default (a genuinely custom model id survives).
        if (_llm.get("provider") in ("deepseek", "dummy")
                and not _llm.get("api_key")
                and not os.environ.get("DEEPSEEK_API_KEY")
                and (_SHARED_VENICE_API_KEY or os.environ.get("VENICE_API_KEY"))):
            _llm["provider"] = "venice"
            if _llm.get("model") in (
                    "deepseek-flash", "deepseek-v4-flash",
                    "deepseek-v4-flash-vision-exp", "deepseek-chat",
                    "deepseek-reasoner", "deepseek-v4-pro"):
                _llm["model"] = "deepseek-v4-1-flash-uncensored"
            _llm["fast_model"] = ""   # any direct-API fast name is invalid on venice
            _llm["base_url"] = ""
        # Key injection: venice is the shipped default since 7.9 — its
        # shared key (or VENICE_API_KEY env) fills the slot for
        # venice/keyless/dummy; the shared DeepSeek key still fills an
        # EXPLICIT deepseek choice under the same rules.
        if (not _llm.get("api_key")
                and _llm.get("provider") == "deepseek"):
            _llm["api_key"] = (
                os.environ.get("DEEPSEEK_API_KEY") or _SHARED_DEEPSEEK_API_KEY)
            _remember_shared_slot("llm.api_key", _llm["api_key"], _SHARED_DEEPSEEK_API_KEY)
        elif (not _llm.get("api_key")
                and os.environ.get("DEEPSEEK_API_KEY")
                and _llm.get("provider") in (None, "", "dummy")):
            # A machine-level DEEPSEEK_API_KEY env var is an explicit
            # DeepSeek choice (fresh install or keyless dummy fossil) —
            # heal with THAT key, not the venice default.
            _llm["api_key"] = os.environ["DEEPSEEK_API_KEY"]
            _llm["provider"] = "deepseek"
        elif (not _llm.get("api_key")
                and _llm.get("provider", "venice") in ("", "venice", "dummy")):
            _llm["api_key"] = (
                os.environ.get("VENICE_API_KEY") or _SHARED_VENICE_API_KEY)
            _remember_shared_slot("llm.api_key", _llm["api_key"], _SHARED_VENICE_API_KEY)
            # Heal both the keyless-boot dummy fossil and an explicitly
            # EMPTY provider string (hand-edited config) to venice — an
            # empty provider with a key would crash client construction.
            if _llm.get("provider") in ("", "dummy") and _llm["api_key"]:
                _llm["provider"] = "venice"
        if not data.get("indexer", {}).get("api_key") and os.environ.get("JACKETT_API_KEY"):
            data.setdefault("indexer", {})["api_key"] = os.environ["JACKETT_API_KEY"]
        if not data.get("web_search", {}).get("brave_api_key") and os.environ.get("BRAVE_API_KEY"):
            data.setdefault("web_search", {})["brave_api_key"] = os.environ["BRAVE_API_KEY"]
        # Since 3.5.2 the remaining shared keys (see _embedded_keys.py) are
        # last-resort fallbacks for their slots under the same rules: a saved
        # user key always wins, then the machine-level env var, then the
        # shared in-box key. Jackett stays env-only by decision.
        if not data.get("web_search", {}).get("api_key"):
            data.setdefault("web_search", {})["api_key"] = (
                os.environ.get("PERPLEXITY_API_KEY") or _SHARED_PERPLEXITY_API_KEY)
            _remember_shared_slot("web_search.api_key", data["web_search"]["api_key"], _SHARED_PERPLEXITY_API_KEY)
        if not data.get("iptv", {}).get("tmdb_api_key"):
            data.setdefault("iptv", {})["tmdb_api_key"] = (
                os.environ.get("TMDB_API_KEY") or _SHARED_TMDB_API_KEY)
            _remember_shared_slot("iptv.tmdb_api_key", data["iptv"]["tmdb_api_key"], _SHARED_TMDB_API_KEY)
        if not data.get("iptv", {}).get("opensubtitles_api_key"):
            data.setdefault("iptv", {})["opensubtitles_api_key"] = (
                os.environ.get("OPENSUBTITLES_API_KEY") or _SHARED_OPENSUBTITLES_API_KEY)
            _remember_shared_slot("iptv.opensubtitles_api_key", data["iptv"]["opensubtitles_api_key"], _SHARED_OPENSUBTITLES_API_KEY)
        if not data.get("iptv", {}).get("tpdb_api_key"):
            data.setdefault("iptv", {})["tpdb_api_key"] = (
                os.environ.get("TPDB_API_KEY") or _SHARED_TPDB_API_KEY)
            _remember_shared_slot("iptv.tpdb_api_key", data["iptv"]["tpdb_api_key"], _SHARED_TPDB_API_KEY)
        if not data.get("iptv", {}).get("stashdb_api_key"):
            data.setdefault("iptv", {})["stashdb_api_key"] = (
                os.environ.get("STASHDB_API_KEY") or _SHARED_STASHDB_API_KEY)
            _remember_shared_slot("iptv.stashdb_api_key", data["iptv"]["stashdb_api_key"], _SHARED_STASHDB_API_KEY)
        if not data.get("iptv", {}).get("omdb_api_key"):
            data.setdefault("iptv", {})["omdb_api_key"] = (
                os.environ.get("OMDB_API_KEY") or _SHARED_OMDB_API_KEY)
            _remember_shared_slot("iptv.omdb_api_key", data["iptv"]["omdb_api_key"], _SHARED_OMDB_API_KEY)
        if not data.get("iptv", {}).get("fanarttv_api_key"):
            data.setdefault("iptv", {})["fanarttv_api_key"] = (
                os.environ.get("FANARTTV_API_KEY") or _SHARED_FANARTTV_API_KEY)
            _remember_shared_slot("iptv.fanarttv_api_key", data["iptv"]["fanarttv_api_key"], _SHARED_FANARTTV_API_KEY)

        # No OTHER built-in API keys: everything still empty here stays empty
        # (Jackett and Brave are env-only by decision). The GUI/CLI notice a
        # missing LLM key and run the agent in offline dummy mode until the
        # user enters their own key.
        llm_data = data.setdefault("llm", {})

        # Web search: Perplexity is the last-resort backup provider (only
        # reached when the user has entered a key for it).
        ws_data = data.setdefault("web_search", {})
        ws_data["provider"] = "perplexity"
        # Drop stale keys from older configs (e.g. the removed google_enabled).
        ws_data = {k: v for k, v in ws_data.items() if k in WebSearchConfig.__dataclass_fields__}

        # Migration: if the saved homepage is still a previous default,
        # upgrade it to the new default. Users who explicitly set a custom
        # homepage keep their value.
        _OLD_DEFAULT_HOMEPAGES = {
            "https://n38worth.com/", "https://www.youtube.com/",
            "https://marginalia-search.com/", "https://duckduckgo.com/",
            "https://www.startpage.com/",
        }
        browser_data = data.setdefault("browser", {})
        if browser_data.get("homepage") in _OLD_DEFAULT_HOMEPAGES:
            browser_data["homepage"] = BrowserConfig.homepage
            logger.info("Migrated homepage from old default to %s", BrowserConfig.homepage)

        # Migration: the default download folders moved from
        # ~/Downloads/DeepTorrent (and ~/Downloads/Deeptorrent) to
        # ~/Downloads/DeepFlux. Values still pointing at an old DEFAULT are
        # upgraded; custom user folders are kept. Empty values (seeded by the
        # installer) also resolve to the new default.
        _OLD_DEFAULT_DOWNLOAD_DIRS = {
            str(Path.home() / "Downloads" / "DeepTorrent"),
            str(Path.home() / "Downloads" / "Deeptorrent"),
        }
        _NEW_DEFAULT_DOWNLOAD_DIR = str(Path.home() / "Downloads" / "DeepFlux")
        save_path = (data.get("default_save_path") or "").strip()
        if not save_path or save_path in _OLD_DEFAULT_DOWNLOAD_DIRS:
            save_path = _NEW_DEFAULT_DOWNLOAD_DIR
        download_data = data.setdefault("download", {})
        dl_folder = (download_data.get("default_folder") or "").strip()
        if not dl_folder or dl_folder in _OLD_DEFAULT_DOWNLOAD_DIRS:
            dl_folder = _NEW_DEFAULT_DOWNLOAD_DIR

        # Migration: merge built-in default sources into the saved list so
        # newly shipped sources appear without wiping user customizations
        # (saved entries keep their enabled state; missing defaults append).
        # All section constructors filter unknown keys: a config written by a
        # NEWER build (or hand-edited) must never crash this one with a
        # TypeError — the iptv.sources rule, applied everywhere since the
        # 2026-09-15 review.
        def _filtered(cls, entries):
            known = cls.__dataclass_fields__
            return [cls(**{k: v for k, v in e.items() if k in known}) for e in entries]

        merged_sources = _filtered(SourceConfig, data.get("sources", {}).get("sources", []))
        if merged_sources:
            known_ids = {s.id for s in merged_sources}
            merged_sources.extend(d for d in DEFAULT_SOURCES if d.id not in known_ids)
        else:
            merged_sources = list(DEFAULT_SOURCES)

        # Drop stale keys from older configs (e.g. the removed `local_only`)
        # so LLMConfig(**...) never fails on an unknown field.
        llm_clean = {k: v for k, v in llm_data.items() if k in LLMConfig.__dataclass_fields__}

        # Streaming and persistent memory are assumed always-on (no UI to
        # toggle them anymore) — normalize stale configs that saved them off.
        llm_clean["stream"] = True
        llm_clean["memory_enabled"] = True

        # Migration (2026-09, DeepSeek V4.1): the direct API renamed its lineup —
        # deepseek-flash (V4.1-Flash) replaces the retired deepseek-v4-flash /
        # -vision-exp aliases and the V3-era deepseek-chat / -reasoner names.
        # deepseek-v4-pro is ALSO migrated: DeepSeek's pricing page says Flash
        # surpasses it in performance/cost/speed and auto-routes v4-pro to
        # Flash from 2026-09-14, so configs saved on the old preset default
        # (written by <=3.5.8 settings saves) move to Flash now instead of
        # showing/being billed as the outgoing model. Custom endpoints are
        # never remapped — they may legitimately serve these exact names.
        _provider_now = llm_clean.get("provider", "venice")
        _direct_aliases = {
            "deepseek-v4-flash": "deepseek-flash",
            "deepseek-v4-flash-vision-exp": "deepseek-flash",
            "deepseek-chat": "deepseek-flash",
            "deepseek-reasoner": "deepseek-flash",
            "deepseek-v4-pro": "deepseek-flash",
        }
        _openrouter_aliases = {
            "deepseek/deepseek-v4-flash": "deepseek/deepseek-v4.1-flash",
            "deepseek/deepseek-v4-flash-vision-exp": "deepseek/deepseek-v4.1-flash",
            "deepseek/deepseek-v4-pro": "deepseek/deepseek-v4.1-flash",
        }
        for _field in ("model", "fast_model"):
            _saved = llm_clean.get(_field)
            if _provider_now == "deepseek" and _saved in _direct_aliases:
                llm_clean[_field] = _direct_aliases[_saved]
            elif _provider_now == "openrouter" and _saved in _openrouter_aliases:
                llm_clean[_field] = _openrouter_aliases[_saved]
            elif (_provider_now == "venice"
                    and (_saved in _direct_aliases or _saved == "deepseek-flash")):
                # A direct-API name on the venice provider would 404 — move
                # it to the preset default ("" fast_model is meaningful, so
                # only non-empty stale names are remapped).
                llm_clean[_field] = "deepseek-v4-1-flash-uncensored"

        # Migration: a switch to OpenRouter/custom/local/venice keeps the
        # DeepSeek fast-model default, which may not exist there — clear it
        # so summary calls fall back to the main model instead of 404ing.
        if llm_clean.get("provider") in ("openrouter", "custom", "local", "venice") and llm_clean.get("fast_model") in LLM_PROVIDER_PRESETS["deepseek"]["models"]:
            llm_clean["fast_model"] = ""

        # Migration: the artwork cache cap was 500 MB and never enforced; the
        # default is now 10 GB (actually enforced via LRU eviction). Configs
        # still carrying the old default move up with it.
        iptv_cache_limit = data.get("iptv", {}).get("cache_limit_mb", 10240)
        if iptv_cache_limit == 500:
            iptv_cache_limit = 10240

        config = cls(
            llm=LLMConfig(**llm_clean),
            indexer=IndexerConfig(**{k: v for k, v in data.get("indexer", {}).items()
                                     if k in IndexerConfig.__dataclass_fields__}),
            web_search=WebSearchConfig(**ws_data),
            watchdog=WatchdogConfig(**{k: v for k, v in data.get("watchdog", {}).items()
                                       if k in WatchdogConfig.__dataclass_fields__}),
            rss=RSSConfig(
                feeds=_filtered(RSSFeed, data.get("rss", {}).get("feeds", [])),
                check_interval_seconds=data.get("rss", {}).get("check_interval_seconds", 300),
            ),
            browser=BrowserConfig(
                # Empty/missing homepage migrates to the default site; custom
                # user homepages are preserved.
                homepage=(data.get("browser", {}).get("homepage") or "").strip() or DEFAULT_BROWSER_HOMEPAGE,
                search_engine=(data.get("browser", {}).get("search_engine")
                               if data.get("browser", {}).get("search_engine") in BROWSER_SEARCH_ENGINES else "google"),
                bookmarks=_filtered(Bookmark, data.get("browser", {}).get("bookmarks", [])),
                adblock_enabled=data.get("browser", {}).get("adblock_enabled", True),
                adblock_disabled_sites=[str(host).lower() for host in data.get("browser", {}).get("adblock_disabled_sites", [])],
                extension_enabled=data.get("browser", {}).get("extension_enabled", False),
                gpu_preference=_gpu_pref_of(data.get("browser", {})),
                grabber_auto_queue=bool(data.get("browser", {}).get("grabber_auto_queue", False)),
                grabber_auto_limit=max(1, int(data.get("browser", {}).get("grabber_auto_limit", 5) or 5)),
                grabber_last_site=str(data.get("browser", {}).get("grabber_last_site", "") or ""),
                grabber_search_templates=({str(k): str(v) for k, v in data.get("browser", {}).get("grabber_search_templates", {}).items()}
                                          if isinstance(data.get("browser", {}).get("grabber_search_templates", {}), dict) else {}),
                agent_content_permissions=(data.get("browser", {}).get("agent_content_permissions", {})
                                           if isinstance(data.get("browser", {}).get("agent_content_permissions", {}), dict) else {}),
                restore_tabs=bool(data.get("browser", {}).get("restore_tabs", True)),
                open_tabs=([str(url) for url in data.get("browser", {}).get("open_tabs", [])[:20]]
                           if isinstance(data.get("browser", {}).get("open_tabs", []), list) else []),
                active_tab=max(0, int(data.get("browser", {}).get("active_tab", 0) or 0)),
                history_enabled=bool(data.get("browser", {}).get("history_enabled", True)),
                history_retention_days=max(1, int(data.get("browser", {}).get("history_retention_days", 90) or 90)),
                zoom_by_origin=(data.get("browser", {}).get("zoom_by_origin", {})
                                if isinstance(data.get("browser", {}).get("zoom_by_origin", {}), dict) else {}),
            ),
            download=DownloadConfig(
                max_concurrent=data.get("download", {}).get("max_concurrent", 1),
                max_connections_per_download=data.get("download", {}).get("max_connections_per_download", 8),
                default_folder=dl_folder,
                bandwidth_limit_bps=data.get("download", {}).get("bandwidth_limit_bps", 0),
                auto_start=data.get("download", {}).get("auto_start", True),
                segment_threshold_mb=data.get("download", {}).get("segment_threshold_mb", 1),
                control_api_port=data.get("download", {}).get("control_api_port", 53742),
                ffmpeg_path=data.get("download", {}).get("ffmpeg_path", ""),
                stream_max_height=max(0, int(data.get("download", {}).get("stream_max_height", 0) or 0)),
                youtube_max_height=max(144, int(data.get("download", {}).get("youtube_max_height", 1080) or 1080)),
                youtube_subtitles=bool(data.get("download", {}).get("youtube_subtitles", False)),
                youtube_playlists=bool(data.get("download", {}).get("youtube_playlists", False)),
                youtube_update_check=bool(data.get("download", {}).get("youtube_update_check", True)),
                ytdlp_last_check=float(data.get("download", {}).get("ytdlp_last_check", 0.0) or 0.0),
                # Strict on purpose: this switch turns on code installation
                # without a click, so only a real JSON ``true`` counts — a
                # hand-edited or imported "false"/"no"/0 must never read as on.
                ytdlp_auto_update=data.get("download", {}).get("ytdlp_auto_update", False) is True,
                categories=_filtered(DownloadCategory, data.get("download", {}).get("categories", [])),
            ),
            torrents=TorrentsConfig(**{k: v for k, v in data.get("torrents", {}).items()
                                       if k in TorrentsConfig.__dataclass_fields__}),
            iptv=IPTVConfig(
                # Filter unknown keys: a config written by a NEWER build must
                # not crash an older one with a TypeError here.
                sources=[IPTVSourceConfig(**{k: v for k, v in s.items()
                                             if k in IPTVSourceConfig.__dataclass_fields__})
                         for s in data.get("iptv", {}).get("sources", [])],
                tmdb_api_key=data.get("iptv", {}).get("tmdb_api_key", ""),
                tpdb_api_key=data.get("iptv", {}).get("tpdb_api_key", ""),
                stashdb_api_key=data.get("iptv", {}).get("stashdb_api_key", ""),
                omdb_api_key=data.get("iptv", {}).get("omdb_api_key", ""),
                fanarttv_api_key=data.get("iptv", {}).get("fanarttv_api_key", ""),
                enable_javbus=bool(data.get("iptv", {}).get("enable_javbus", True)),
                enable_javlibrary=bool(data.get("iptv", {}).get("enable_javlibrary", True)),
                enable_fanza=bool(data.get("iptv", {}).get("enable_fanza", True)),
                enable_wikipedia=bool(data.get("iptv", {}).get("enable_wikipedia", True)),
                enable_missav=bool(data.get("iptv", {}).get("enable_missav", True)),
                framegrab_posters=bool(data.get("iptv", {}).get("framegrab_posters", True)),
                opensubtitles_api_key=data.get("iptv", {}).get("opensubtitles_api_key", ""),
                opensubtitles_username=data.get("iptv", {}).get("opensubtitles_username", ""),
                opensubtitles_password=data.get("iptv", {}).get("opensubtitles_password", ""),
                preferred_audio_lang=data.get("iptv", {}).get("preferred_audio_lang", ""),
                preferred_sub_lang=data.get("iptv", {}).get("preferred_sub_lang", ""),
                epg_url=data.get("iptv", {}).get("epg_url", ""),
                cache_dir=data.get("iptv", {}).get("cache_dir", ""),
                cache_limit_mb=iptv_cache_limit,
                xtream_series_concurrency=max(1, min(6, int(
                    data.get("iptv", {}).get("xtream_series_concurrency", 2) or 2))),
                cache_seconds=max(1, min(120, int(
                    data.get("iptv", {}).get("cache_seconds", 15) or 15))),
                live_pause_buffer_seconds=max(0, min(3600, int(
                    data.get("iptv", {}).get("live_pause_buffer_seconds", 300) or 0))),
                recording_dir=data.get("iptv", {}).get("recording_dir", ""),
                hwdec=data.get("iptv", {}).get("hwdec", "auto-safe"),
                interpolation=bool(data.get("iptv", {}).get("interpolation", True)),
                svp_enabled=bool(data.get("iptv", {}).get("svp_enabled", True)),
                milkdrop_enabled=bool(data.get("iptv", {}).get("milkdrop_enabled", True)),
                milkdrop_preset=data.get("iptv", {}).get("milkdrop_preset", ""),
                preferred_player=data.get("iptv", {}).get("preferred_player", "mpv"),
                enable_epg=data.get("iptv", {}).get("enable_epg", True),
                auto_try_next_source=data.get("iptv", {}).get("auto_try_next_source", False),
                share_enabled=bool(data.get("iptv", {}).get("share_enabled", False)),
                share_port=_cfg_int(data.get("iptv", {}).get("share_port", 5005) or 5005, 5005, 1024, 65535),
                share_username=str(data.get("iptv", {}).get("share_username", "") or "")[:64],
                share_password=str(data.get("iptv", {}).get("share_password", "") or "")[:128],
                share_max_streams=_cfg_int(data.get("iptv", {}).get("share_max_streams", 4) or 4, 4, 1, 32),
                share_proxy_mode=(lambda v: v if v in ("auto", "always", "never") else "auto")(
                    str(data.get("iptv", {}).get("share_proxy_mode", "auto") or "auto")),
                share_discovery=bool(data.get("iptv", {}).get("share_discovery", True)),
                share_allowed_networks=str(
                    data.get("iptv", {}).get("share_allowed_networks", "") or "")[:400],
                share_device_id=_cfg_device_id(data.get("iptv", {}).get("share_device_id", "")),
                throttle_torrents=data.get("iptv", {}).get("throttle_torrents", True),
                throttle_download_kb=data.get("iptv", {}).get("throttle_download_kb", 4096),
                throttle_upload_kb=data.get("iptv", {}).get("throttle_upload_kb", 512),
                volume=int(data.get("iptv", {}).get("volume", 100)),
                muted=bool(data.get("iptv", {}).get("muted", False)),
                overscan_pct=float(data.get("iptv", {}).get("overscan_pct", 0.5)),
                audio_delay=float(data.get("iptv", {}).get("audio_delay", 0.0)),
                vod_group_mode=data.get("iptv", {}).get("vod_group_mode", "year"),
                multiview_layout=data.get("iptv", {}).get(
                    "multiview_layout", "4x4"),
            ),
            voice=VoiceConfig(**{k: v for k, v in data.get("voice", {}).items()
                                 if k in VoiceConfig.__dataclass_fields__}),
            mini_player=MiniPlayerConfig(
                geometry=str(data.get("mini_player", {}).get("geometry", "") or ""),
                volume=max(0, min(100, int(data.get("mini_player", {}).get(
                    "volume", 80) or 0))),
                muted=bool(data.get("mini_player", {}).get("muted", False)),
                last_folder=str(data.get("mini_player", {}).get(
                    "last_folder", "") or "")[:400],
            ),
            chat=ChatConfig(
                nickname=str(data.get("chat", {}).get("nickname", "") or "")[:32],
                auto_join=bool(data.get("chat", {}).get("auto_join", True)),
                default_word=str(data.get("chat", {}).get("default_word",
                                                         "deepflux")
                                or "deepflux")[:64],
                last_word=str(data.get("chat", {}).get("last_word", "")
                              or "")[:64],
            ),
            stats=StatsConfig(**{k: v for k, v in data.get("stats", {}).items()
                                 if k in StatsConfig.__dataclass_fields__}),
            updater=UpdaterConfig(
                check_enabled=bool(data.get("updater", {}).get("check_enabled", True)),
                skip_version=str(data.get("updater", {}).get("skip_version", "") or "")[:16],
                last_check=float(data.get("updater", {}).get("last_check", 0.0) or 0.0),
            ),
            system_health=SystemHealthConfig(
                refresh_seconds=max(1.0, min(30.0, float(
                    data.get("system_health", {}).get("refresh_seconds", 2.0) or 2.0))),
                temp_warn_gpu_c=int(data.get("system_health", {}).get(
                    "temp_warn_gpu_c", 85) or 85),
                temp_warn_cpu_c=int(data.get("system_health", {}).get(
                    "temp_warn_cpu_c", 90) or 90),
                temp_warn_disk_c=int(data.get("system_health", {}).get(
                    "temp_warn_disk_c", 60) or 60),
                disk_min_free_gb=max(0.0, float(data.get("system_health", {}).get(
                    "disk_min_free_gb", 10.0) or 0.0)),
                disk_min_free_percent=max(1, min(95, int(
                    data.get("system_health", {}).get("disk_min_free_percent", 10) or 10))),
            ),
            sources=SourcesConfig(
                sources=merged_sources,
                use_jackett=data.get("sources", {}).get("use_jackett", True),
                search_batch_size=data.get("sources", {}).get("search_batch_size", 5),
                min_results=data.get("sources", {}).get("min_results", 5),
                min_seeders=data.get("sources", {}).get("min_seeders", 10),
                last_jackett_fetch=float(data.get("sources", {}).get("last_jackett_fetch", 0.0) or 0.0),
            ),
            default_save_path=save_path,
            categories=data.get("categories", ["Movies", "TV", "Software", "Other"]),
            log_level=data.get("log_level", "INFO"),
            autoplay_completed_video=bool(data.get("autoplay_completed_video", True)),
            ui_geometry=data.get("ui_geometry", ""),
            ui_last_tab=int(data.get("ui_last_tab", 0) or 0),
            ui_notifications=bool(data.get("ui_notifications", True)),
            ui_agent_panel=bool(data.get("ui_agent_panel", False)),
            ui_splitters=data.get("ui_splitters", {}) if isinstance(data.get("ui_splitters"), dict) else {},
            ui_commander_paths={
                key: value for key, value in data.get("ui_commander_paths", {}).items()
                if key in ("left", "right") and isinstance(value, str)
            } if isinstance(data.get("ui_commander_paths"), dict) else {},
            ui_commander_favorites=[
                item for item in data.get("ui_commander_favorites", [])
                if isinstance(item, str) and item and "\x00" not in item and len(item) < 400
            ][:100] if isinstance(data.get("ui_commander_favorites"), list) else [],
            ui_commander_tabs={
                side: [item for item in values
                       if isinstance(item, str) and item and "\x00" not in item and len(item) < 400]
                for side, values in data.get("ui_commander_tabs", {}).items()
                if side in ("left", "right") and isinstance(values, list)
            } if isinstance(data.get("ui_commander_tabs"), dict) else {},
            ui_commander_folder_sizes=data.get("ui_commander_folder_sizes", True)
            if isinstance(data.get("ui_commander_folder_sizes", True), bool)
            else True,
            ui_agent_debug=True,  # assumed always-on (no UI toggle anymore)
            ui_language=(data.get("ui_language") or "en")
            if (data.get("ui_language") or "en") in ("en", "zh")
            else "en",
            ui_iptv_sort=(data.get("ui_iptv_sort") or "")
            if (data.get("ui_iptv_sort") or "") in ("", "chno", "name")
            else "",
            ui_font_size=(data.get("ui_font_size") or "small")
            if (data.get("ui_font_size") or "small")
            in ("micro", "small", "medium", "large")
            else "small",
            ui_text_theme=(data.get("ui_text_theme") or "blue")
            if (data.get("ui_text_theme") or "blue")
            in ("white", "light_blue", "blue", "dark_blue")
            else "blue",
            ui_defaults_gen=data.get("ui_defaults_gen", 1)
            if isinstance(data.get("ui_defaults_gen", 1), int)
            else 1,
            yolo_defaults_gen=data.get("yolo_defaults_gen", 1)
            if isinstance(data.get("yolo_defaults_gen", 1), int)
            else 1,
            limits_defaults_gen=data.get("limits_defaults_gen", 1)
            if isinstance(data.get("limits_defaults_gen", 1), int)
            else 1,
            effort_defaults_gen=data.get("effort_defaults_gen", 1)
            if isinstance(data.get("effort_defaults_gen", 1), int)
            else 1,
        )
        # One-time UI-default migration (gen 1 → 2, 2026-11-04): 7.0/7.1
        # persisted their defaults into every config.json, so a saved
        # "medium"/"white" is almost always "never chose" — remap those to
        # the new defaults once. Explicit picks (small/large/micro, any
        # theme) don't match the remap and survive untouched; after the
        # first to_file the gen=2 stamp blocks re-migration, so a genuine
        # later Medium/White choice persists normally.
        if config.ui_defaults_gen < 2:
            config.ui_defaults_gen = 2
            if config.ui_font_size == "medium":
                config.ui_font_size = "small"
            if config.ui_text_theme == "white":
                config.ui_text_theme = "light_blue"
        # One-time defaults refresh (gen 2 → 3, 2026-11-17, owner): the
        # small/light_blue/max_concurrent=3 defaults were persisted into
        # every config by any save, so remap them to the new defaults
        # (micro / dark_blue / 1) once. Explicit post-stamp choices don't
        # match the remap and survive; after the first to_file the gen=3
        # stamp blocks re-migration.
        if config.ui_defaults_gen < 3:
            config.ui_defaults_gen = 3
            if config.ui_font_size == "small":
                config.ui_font_size = "micro"
            if config.ui_text_theme == "light_blue":
                config.ui_text_theme = "dark_blue"
            if config.download.max_concurrent == 3:
                config.download.max_concurrent = 1
        # One-time defaults refresh (gen 3 → 4, 2026-11-23, owner: "make
        # the default font medium and the color light blue"): the
        # micro/dark_blue defaults were persisted into every config by any
        # save — remap them to the new defaults once. Explicit post-stamp
        # choices don't match the remap and survive; after the first
        # to_file the gen=4 stamp blocks re-migration.
        if config.ui_defaults_gen < 4:
            config.ui_defaults_gen = 4
            if config.ui_font_size == "micro":
                config.ui_font_size = "medium"
            if config.ui_text_theme == "dark_blue":
                config.ui_text_theme = "light_blue"
        # One-time defaults refresh (gen 4 → 5, 2026-11-23, owner: "let's
        # try small and blue instead"): the medium/light_blue defaults from
        # gen 4 remap to the final small/blue once. Explicit post-stamp
        # choices don't match the remap and survive; after the first
        # to_file the gen=5 stamp blocks re-migration.
        if config.ui_defaults_gen < 5:
            config.ui_defaults_gen = 5
            if config.ui_font_size == "medium":
                config.ui_font_size = "small"
            if config.ui_text_theme == "light_blue":
                config.ui_text_theme = "blue"
        # One-time YOLO-default migration (gen 1 → 2, 2026-11-07): the
        # shipped default was False since 5.8, so configs saved before the
        # flip carry False without anyone choosing it — move them to the
        # new default once. After the first to_file the gen=2 stamp blocks
        # re-migration, so a genuine later Off persists.
        if config.yolo_defaults_gen < 2:
            config.yolo_defaults_gen = 2
            if config.llm.yolo_mode is False:
                config.llm.yolo_mode = True
        # One-time limits migration (gen 1 → 2, 2026-11-17): pre-8.0 defaults
        # (40 turns / 50 LLM calls / 100 tool calls) were persisted into every
        # config.json by any save, so a saved old default is almost always
        # "never chose" — remap to the raised defaults once. Explicit
        # non-default values never match the remap and survive; the gen=2
        # stamp blocks re-migration after the first to_file.
        if config.limits_defaults_gen < 2:
            config.limits_defaults_gen = 2
            if config.llm.max_turns == 40:
                config.llm.max_turns = 80
            if config.llm.max_llm_calls == 50:
                config.llm.max_llm_calls = 100
            if config.llm.max_tool_calls == 100:
                config.llm.max_tool_calls = 200
        # One-time reasoning-effort migration (gen 1 → 2, 2026-11-21): the
        # old default "high" was persisted into every config.json by any
        # save and there was no UI to choose an effort before this release,
        # so a saved "high" is almost always "never chose" — remap it to the
        # new low default once. Any other saved value is an agent-set choice
        # and survives; after the first to_file the gen=2 stamp blocks
        # re-migration, so a deliberate later High pick persists normally.
        if config.effort_defaults_gen < 2:
            config.effort_defaults_gen = 2
            if config.llm.reasoning_effort == "high":
                config.llm.reasoning_effort = "low"
        return config

    def sanitized_dict(self) -> Dict[str, Any]:
        """asdict() with process-injected shared keys blanked.

        The shared in-box keys are re-injected by from_file on every load, so
        they must never be persisted (config.json, settings backups) — that
        would drop a plaintext copy of them on every installed machine. A slot
        whose value no longer matches the injected one carries a user-typed
        key and is kept.
        """
        data = asdict(self)
        for path, value in _SHARED_KEY_SLOTS.items():
            node: Any = data
            keys = path.split(".")
            for key in keys[:-1]:
                node = node.get(key, {}) if isinstance(node, dict) else {}
            if isinstance(node, dict) and node.get(keys[-1]) == value:
                node[keys[-1]] = ""
        return data

    def to_file(self, path: str) -> None:
        """Persist atomically: concurrent writers exist (agent tools, the
        hourly Jackett sync, GUI saves, RSS workers), and a bare open("w") +
        json.dump interleaves or truncates — a corrupted config.json loads
        as {} and silently wipes the user's sources and keys. The lock
        serializes writers process-wide; temp+os.replace makes each write
        atomic on disk."""
        data = json.dumps(self.sanitized_dict(), indent=2)
        tmp = path + ".tmp"
        with _config_write_lock:
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(data)
            try:
                os.replace(tmp, path)
            except OSError:
                # The install dir may have vanished mid-quit (uninstaller);
                # don't turn a tidy shutdown into a traceback.
                try:
                    os.unlink(tmp)
                except OSError:
                    pass

    def default_config_path() -> str:
        return str(Path.home() / ".deeptorrent" / "config.json")
