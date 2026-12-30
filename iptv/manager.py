"""IPTVManager — orchestrates sources, parsing, favorites/recent, and threads.

This is the bridge between the GUI and the rest of the ``iptv`` package. It
owns the cache, artwork cache, metadata pipeline, and EPG manager, and runs
all network/parse work on background threads, reporting progress and results
through Qt signals emitted on the GUI thread.

The GUI only ever talks to this manager (and to the player widget directly),
so the rest of the subsystem stays Qt-free and unit-testable.
"""
from __future__ import annotations

import contextlib
import gc
import hashlib
import logging
import os
import sys
import threading
import time
from typing import Any, Callable, Dict, List, Optional

import requests

from . import classify, health, local_folder, m3u_parser, visibility, xtream
from .artwork import ArtworkCache, _BoundedExecutor
from .cache import IPTVCache, default_data_dir
from .epg import EPGManager
from .framegrab import FrameGrabber
from .metadata import MetadataPipeline
from .models import (
    SECTION_LIVE,
    SECTION_MOVIES,
    SECTION_SERIES,
    Category,
    Channel,
    Movie,
    Playlist,
    PlaylistSource,
    Series,
)

logger = logging.getLogger(__name__)

# Hard cap for playlist bodies (2026-11-09 review, M3): playlist downloads
# run at startup for every enabled source and must never buffer an
# unbounded remote body into the GUI process. LIVE measurement the same
# day: a real subscribed source ("ALL", 77,906 cached entries) serves a
# 35.0 MiB body — 32 MiB was too tight and froze its refresh; 64 MiB keeps
# the bound with ~80% headroom over the largest observed real playlist.
_M3U_MAX_BYTES = 64 * 1024 * 1024

# Sidebar bucket for VOD entries whose release year is unknown (no year in
# the name and no metadata lookup yet). Lives here so the GUI and the manager
# share one spelling; a 4-digit year can never collide with it.
YEAR_OTHERS = "Others"

# --- bulk-load CPU budget (owner directive 2026-11-22: "comfort is more
# important than speed") ----------------------------------------------------
# While any playlist sweep runs, the whole process drops to BELOW NORMAL
# priority so the GUI and every OTHER app on the machine stay smooth; NORMAL
# is restored when the last sweep ends. A hard "50% of the cores" affinity
# mask was considered and rejected: it starves small machines and does not
# yield to other processes, which is the actual comfort complaint. Windows
# only — POSIX nice() cannot be un-done by an unprivileged process.
_PRIORITY_LOCK = threading.Lock()
_PRIORITY_REFS = 0


def _win_set_priority_below_normal(below: bool) -> None:
    if sys.platform != "win32":
        return
    try:
        import ctypes
        import os
        process_set_information = 0x0200
        process_query_information = 0x0400
        normal_priority_class = 0x00000020
        below_normal_priority_class = 0x00004000
        kernel32 = ctypes.windll.kernel32
        # GetCurrentProcess()'s pseudo-handle (-1) is REJECTED by
        # SetPriorityClass in some host environments (measured 2026-11-22:
        # ERROR_INVALID_HANDLE under ZCode's process host even unsandboxed;
        # a real handle from OpenProcess works everywhere).
        handle = kernel32.OpenProcess(
            process_set_information | process_query_information,
            False, os.getpid())
        if not handle:
            handle = kernel32.GetCurrentProcess()  # fall back to pseudo
        try:
            kernel32.SetPriorityClass(
                handle,
                below_normal_priority_class if below else normal_priority_class,
            )
        finally:
            if handle != kernel32.GetCurrentProcess():
                kernel32.CloseHandle(handle)
    except Exception:
        logger.debug("SetPriorityClass failed", exc_info=True)


class _LoadPriorityGuard:
    """Reference-counted BELOW_NORMAL switch shared by all bulk-load paths."""

    def __enter__(self) -> "_LoadPriorityGuard":
        global _PRIORITY_REFS
        with _PRIORITY_LOCK:
            first = _PRIORITY_REFS == 0
            _PRIORITY_REFS += 1
        if first:
            _win_set_priority_below_normal(True)
        return self

    def __exit__(self, *exc) -> bool:
        global _PRIORITY_REFS
        with _PRIORITY_LOCK:
            _PRIORITY_REFS -= 1
            last = _PRIORITY_REFS == 0
        if last:
            _win_set_priority_below_normal(False)
        return False


# --- cyclic-GC deferral during bulk loads ------------------------------------
# Building a 78k-entry playlist allocates ~230k GC-tracked objects on a worker
# thread. CPython's cyclic collector reads that as a trigger: a FULL collection
# fires roughly every 70k net allocations, and each one walks the entire heap
# — every already-loaded playlist included — while holding the GIL. Measured
# 2026-12-12: seven 70-100 ms stop-the-world pauses during one 5 s rebuild,
# which was most of what the GUI thread still felt from that work after the
# lock-switch fix. Automatic collection is suspended for the duration of a
# bulk load; reference counting still frees everything acyclic immediately,
# and the few cycles made meanwhile simply wait for the next regular
# collection. Nestable across threads: overlapping loads keep it suspended
# until the last one ends — and never for more than GC_DEFER_MAX_S at a
# stretch: the playlist paths defer around a WHOLE load, network included,
# and a half-dead Xtream server (thousands of series x a 30 s timeout) or a
# trickling M3U server can keep one running for hours. Past the budget the
# collector simply runs again for the rest of that load (the behaviour every
# build had before 2026-12-12); realistic loads finish far earlier.
_gc_defer_lock = threading.Lock()
_gc_defer_depth = 0
_gc_defer_resume = False  # was GC on before the OUTERMOST deferral started?
_gc_defer_expired = False  # did the current suspension outlive its budget?
_gc_defer_generation = 0   # identifies one suspension (outermost entry -> exit)
_gc_defer_timer = None
GC_DEFER_MAX_S = 600.0


@contextlib.contextmanager
def cyclic_gc_deferred():
    """Suspend automatic cyclic GC around a bulk load (see above)."""
    global _gc_defer_depth, _gc_defer_resume, _gc_defer_expired
    global _gc_defer_generation, _gc_defer_timer
    with _gc_defer_lock:
        if _gc_defer_depth == 0:
            _gc_defer_resume = gc.isenabled()
            _gc_defer_expired = False
            _gc_defer_generation += 1
            _gc_defer_timer = None
            try:  # best-effort: "can't start new thread" must not fail a load
                timer = threading.Timer(
                    GC_DEFER_MAX_S, _gc_defer_budget_spent, args=(_gc_defer_generation,))
                timer.daemon = True
                timer.start()
                _gc_defer_timer = timer
            except RuntimeError:
                pass  # no budget for this load: suspended until it ends
        _gc_defer_depth += 1
        _gc_apply_locked()
    try:
        yield
    finally:
        with _gc_defer_lock:
            _gc_defer_depth -= 1
            _gc_apply_locked()
            if _gc_defer_depth == 0:
                _gc_defer_expired = False  # nothing lingers between loads
                if _gc_defer_timer is not None:
                    _gc_defer_timer.cancel()
                _gc_defer_timer = None


def _gc_apply_locked() -> None:
    """Make the collector match the bookkeeping. The caller holds the lock."""
    if _gc_defer_depth == 0:
        want = _gc_defer_resume                 # outermost exit: caller's state
    else:
        want = _gc_defer_resume and _gc_defer_expired
    if want:
        gc.enable()
    else:
        gc.disable()


def _gc_defer_budget_spent(generation: int) -> None:
    """Timer body: a suspension that outlives GC_DEFER_MAX_S releases the
    collector until the load ends. A no-op for a stale timer (its suspension
    ended, or a newer one has begun)."""
    global _gc_defer_expired
    spent = False
    with _gc_defer_lock:
        if generation == _gc_defer_generation and _gc_defer_depth > 0:
            _gc_defer_expired = True
            _gc_apply_locked()
            spent = True
    if spent:
        logger.info(
            "A bulk load has kept cyclic GC suspended for over %.0f s — "
            "collection resumes for the rest of it", GC_DEFER_MAX_S)


class IPTVManager:
    """Coordinates IPTV data flow. Qt-agnostic; uses callbacks for signals."""

    def __init__(
        self,
        sources: List[PlaylistSource],
        tmdb_api_key: str = "",
        data_dir: Optional[str] = None,
        cache_seconds: int = 8,
        hwdec: str = "auto-safe",
        tpdb_api_key: str = "",
        framegrab_posters: bool = True,
        stashdb_api_key: str = "",
        omdb_api_key: str = "",
        fanarttv_api_key: str = "",
        enable_javbus: bool = True,
        enable_javlibrary: bool = True,
        enable_fanza: bool = True,
        enable_wikipedia: bool = True,
        enable_missav: bool = True,
        cache_limit_mb: int = 10240,
        epg_url: str = "",
        enable_epg: bool = True,
        xtream_series_concurrency: int = 2,
    ) -> None:
        self.sources: List[PlaylistSource] = list(sources)
        self.data_dir = data_dir or default_data_dir()
        self.cache_limit_mb = cache_limit_mb
        self.cache = IPTVCache(self.data_dir)
        self.artwork = ArtworkCache(os.path.join(self.data_dir, "artwork"))
        self.metadata = MetadataPipeline(self.cache, tmdb_api_key=tmdb_api_key,
                                         tpdb_api_key=tpdb_api_key,
                                         stashdb_api_key=stashdb_api_key,
                                         omdb_api_key=omdb_api_key,
                                         fanarttv_api_key=fanarttv_api_key,
                                         enable_javbus=enable_javbus,
                                         enable_javlibrary=enable_javlibrary,
                                         enable_fanza=enable_fanza,
                                         enable_wikipedia=enable_wikipedia,
                                         enable_missav=enable_missav)
        # Last-resort poster source when no provider matches (see framegrab.py).
        self.framegrab = FrameGrabber(self.artwork) if framegrab_posters else None
        self.epg = EPGManager(self.cache)
        self.cache_seconds = cache_seconds
        self.hwdec = hwdec
        # Global EPG override (Metadata & Cache settings): applies to every
        # source without its own per-source epg_url.
        self.epg_url = epg_url
        self.enable_epg = enable_epg
        self.xtream_series_concurrency = max(1, min(6, int(
            xtream_series_concurrency or 2)))

        # The currently loaded playlist (per source) and the active source id.
        self._playlists: Dict[str, Playlist] = {}
        self._active_source_id: Optional[str] = None
        self._lock = threading.RLock()

        # source_id -> (content signature, url_tvg, entry count) of the last
        # payload written to the playlist cache (or read from it). An
        # unchanged refresh (the common case) skips re-serializing a
        # potentially tens-of-MB payload, and the GUI uses the signature on
        # the playlist object to skip a full grid rebuild for the fresh copy.
        # The entry count tells a partial load whether the cache holds MORE
        # than it does (see _refresh_source_inner).
        self._saved_cache_state: Dict[str, tuple] = {}

        # Background work tracking.
        self._cancel_flags: Dict[str, threading.Event] = {}
        self._refresh_thread: Optional[threading.Thread] = None
        # Set when load_all_async is called while a sweep is already running:
        # the worker re-runs once with the latest source list instead of
        # downloading the same playlists in parallel (providers answer
        # concurrent duplicate downloads with connection resets).
        self._reload_requested = False
        # source_id -> Event, present while that source is being refreshed.
        self._refresh_events: Dict[str, threading.Event] = {}
        # EPG resolution memos (see epg_channel_id).
        self._epg_id_cache: Dict[str, str] = {}
        self._epg_map: Dict[str, str] = {}
        self._epg_map_version = -1
        self._epg_guide: Optional[Any] = None      # epg_match.GuideIndex
        # View rules (iptv.visibility): what the Play tab shows of each
        # loaded playlist — the hide patterns of its source and the sort
        # order. The playlist itself (cache, signature, favorites, history)
        # keeps every entry.
        self.sort_mode = visibility.SORT_PLAYLIST
        self.view_version = 0        # +1 whenever hide patterns or the order change
        self._rules_text: Dict[str, tuple] = {}          # source id -> (groups, names)
        self._rules: Dict[str, visibility.HideRules] = {}
        self._views: Dict[str, _PlaylistView] = {}       # source id -> the rules' result
        self._view_stamp = 0         # +1 on any change a view is built from
        self._compile_view_rules()
        # Per-source auto refresh (the source dialog's "Auto-refresh"):
        # when that source's last refresh FINISHED — success or not — and
        # the one worker that runs due refreshes, one source at a time.
        self._last_refresh_done: Dict[str, float] = {}
        self._auto_refresh_thread: Optional[threading.Thread] = None
        # Stream / source health (iptv.health): the last verdict per entry,
        # read from the cache on first use. Checks run on a lazy pool of
        # their own — never the artwork pool: a check must not queue behind
        # tile prefetches, and a tile must not wait behind a check.
        self._stream_health: Dict[str, Dict[str, Dict[str, Any]]] = {}
        self._stream_health_loaded = False
        self._accounts: Dict[str, Dict[str, str]] = {}
        # 8 workers (2026-12-30, was 3): the owner's lists run to ~100,000
        # links and the page now allows checking up to that many — three
        # workers would take weeks. Eight concurrent 64 KB probes are still
        # modest traffic; a provider that caps connections answers 429/458,
        # which the checker reports as "limit", not a verdict on the channel.
        self._health_pool = _BoundedExecutor(max_workers=8, idle_timeout=15.0)
        self._health_cancel: Optional[threading.Event] = None
        self._agent_check_at = 0.0         # when the agent last started a check

    # -- source management ---------------------------------------------------
    def set_sources(self, sources: List[PlaylistSource]) -> None:
        with self._lock:
            self.sources = list(sources)
            # Nothing serves a source that is gone or switched off — not the
            # search box, not the hourly guide refresh, not "current": its
            # loaded copy goes with it (a later re-enable loads it again,
            # from the cache). A sweep that is running goes on with the list
            # it started with; `_forget_if_gone` keeps such a source out.
            wanted = {s.id for s in self.sources if s.enabled}
            for sid in [sid for sid in self._playlists if sid not in wanted]:
                del self._playlists[sid]
            self._compile_view_rules()

    # -- view rules: hide patterns and order (iptv.visibility) --------------
    def _compile_view_rules(self) -> None:
        """Compile every source's hide patterns. Caller holds ``self._lock``.
        Unchanged patterns (every settings OK re-applies them) move nothing —
        and nor does a source that was merely removed: the views of the
        sources that remain do not depend on it."""
        texts = {s.id: (getattr(s, "exclude_groups", "") or "",
                        getattr(s, "exclude_names", "") or "")
                 for s in self.sources}
        old = self._rules_text
        changed = any(texts[sid] != patterns for sid, patterns in old.items()
                      if sid in texts) or any(
            any(patterns) for sid, patterns in texts.items() if sid not in old)
        self._rules_text = texts
        self._rules = {sid: visibility.HideRules(groups, names)
                       for sid, (groups, names) in texts.items()}
        for sid in [sid for sid in self._views if sid not in texts]:
            del self._views[sid]
        if changed:
            self._view_stamp += 1
            self.view_version += 1

    def rules_changed_since(self, version: int) -> bool:
        """True when a hide pattern or the sort order changed since the tab
        last looked (``view_version``) — its counts and the view on show
        follow the new rules then."""
        return self.view_version != version

    def set_sort_mode(self, mode: str) -> bool:
        """Order of the lists: SORT_PLAYLIST (as the provider lists them),
        SORT_CHNO (by channel number) or SORT_NAME (A to Z). Returns whether
        it changed; anything else is ignored."""
        if mode not in visibility.SORT_MODES:
            return False
        if mode == self.sort_mode:
            return False
        self.sort_mode = mode
        self._view_stamp += 1
        self.view_version += 1
        return True

    def _view_of(self, pl: Playlist) -> "_PlaylistView":
        """What the view rules make of ``pl`` — rebuilt when the playlist is
        a new object (a load), the stamp moved (a rule, a favorite) or the
        playlist's lists changed length under it."""
        view = self._views.get(pl.source_id)
        stamp = self._view_stamp
        if (view is not None and view.playlist is pl and view.stamp == stamp
                and view.sizes == (len(pl.channels), len(pl.movies), len(pl.series))):
            return view
        view = _PlaylistView(pl, self._rules.get(pl.source_id) or _NO_RULES,
                             self.sort_mode, stamp)
        self._views[pl.source_id] = view
        return view

    def hidden_count(self, source_id: Optional[str] = None) -> int:
        """How many entries the source's hide patterns leave out."""
        pl = self.playlist_for(source_id) if source_id else self.current_playlist()
        return len(self._view_of(pl).hidden) if pl is not None else 0

    def hidden_ids(self, source_id: str) -> frozenset:
        """The entry ids a source's hide patterns remove (empty without
        patterns) — what other lookups must skip to match the lists."""
        pl = self.playlist_for(source_id)
        return self._view_of(pl).hidden if pl is not None else frozenset()

    def listed_items(self, source_id: Optional[str] = None) -> List[Any]:
        """Everything the Play tab lists for a source, in the order it lists
        it — live, then movies, then series — with what the source's hide
        patterns remove left out. The domain of a search scoped to a whole
        source: what no list offers, no search offers either."""
        pl = self.playlist_for(source_id) if source_id else self.current_playlist()
        if pl is None:
            return []
        view = self._view_of(pl)
        out: List[Any] = []
        for section in (SECTION_LIVE, SECTION_MOVIES, SECTION_SERIES):
            out.extend(view.ordered(section))
        return out

    def fresh_copy(self, item: Any) -> Optional[Any]:
        """The entry with this one's id in its source's playlist as loaded
        NOW — another object when the playlist was refreshed since ``item``
        was taken from it (its address may have changed meanwhile), ``item``
        itself when it is that one, None when the playlist no longer has it
        or was never loaded. An episode has no entry of its own and comes
        back as it is."""
        iid = getattr(item, "id", "")
        if not iid:
            return item
        sid = self.source_id_of(item)
        pl = self.playlist_for(sid) if sid else self.current_playlist()
        return entry_in(pl, item) if pl is not None else None

    def visible_total(self, source_id: Optional[str] = None) -> int:
        """Entries the Play tab lists for a source (favorites included,
        hidden entries not)."""
        pl = self.playlist_for(source_id) if source_id else self.current_playlist()
        return sum(self._view_of(pl).counts.values()) if pl is not None else 0

    def _forget_if_gone(self, source_id: str) -> None:
        """Called by the sweep around everything it installs for a source:
        the list can change while the sweep runs (Settings → IPTV), and it
        goes on with the list it started with."""
        with self._lock:
            if not any(s.id == source_id and s.enabled for s in self.sources):
                self._playlists.pop(source_id, None)

    def _cache_ids(self, source_id: str) -> Optional[Dict[str, frozenset]]:
        """What the CACHE holds for a source — ``_entry_ids``' shape — or
        None when there is no readable cache copy (then the recorded entry
        count and the loaded copy are what the save rule has).

        The ids are taken from the STORED payload, without building its
        objects: the copy the sweep's cache phase parsed is gone by the
        time the rule runs, and building a 78k-entry one again costs
        seconds and a transient copy the size of the playlist (both
        reviews of round 6). This reads exactly what ``_playlist_from_cache``
        would build — the field names are its own (pinned by
        test_a_partial_load_is_saved_only_when_it_keeps_every_cached_entry)."""
        try:
            cached = self.cache.load_playlist(source_id)
            if cached is None:          # every decodable payload is read — an empty one holds nothing to lose
                return None

            def rows(field: str) -> List[Any]:
                value = cached.get(field)
                return value if isinstance(value, list) else []

            series = [s for s in rows("series") if isinstance(s, dict)]

            def holdable(value: Any) -> bool:
                """An id the cache can HOLD — hashable: a list or a dict is
                not, and the rule could not compare it either."""
                try:
                    hash(value)
                except TypeError:
                    return False
                return True

            # An id is read whatever its type, as the loader builds it (the
            # app's loaders always write strings; a hand-edited row need
            # not), as long as the cache can hold it: one the loader would
            # build must never read as "not in the cache".
            return {
                "entries": frozenset(
                    row["id"] for field in ("channels", "movies", "series")
                    for row in rows(field)
                    if isinstance(row, dict) and "id" in row
                    and holdable(row["id"])),
                "episodes": frozenset(
                    (s["id"], e.get("season", 0), e.get("episode", 0))
                    for s in series if "id" in s and holdable(s["id"])
                    for e in ((s.get("episodes") or [])
                              if isinstance(s.get("episodes"), list) else [])
                    if isinstance(e, dict)),
            }
        except Exception:
            logger.warning("cache copy of %s could not be read", source_id, exc_info=True)
            return None

    def set_tmdb_key(self, key: str) -> None:
        self.metadata.set_tmdb_key(key)

    def set_tpdb_key(self, key: str) -> None:
        self.metadata.set_tpdb_key(key)

    def set_stashdb_key(self, key: str) -> None:
        self.metadata.set_stashdb_key(key)

    def set_omdb_key(self, key: str) -> None:
        self.metadata.set_omdb_key(key)

    def set_fanarttv_key(self, key: str) -> None:
        self.metadata.set_fanarttv_key(key)

    def set_epg(self, url: str, enabled: bool) -> None:
        """Apply EPG settings at runtime; a newly set/changed URL fetches
        immediately so the guide appears without a playlist refresh."""
        changed = bool(url) and url != self.epg_url
        self.epg_url = url
        self.enable_epg = enabled
        if enabled and changed:
            self.epg.update_async(url)

    def set_framegrab_enabled(self, enabled: bool) -> None:
        """Toggle the frame-grab poster fallback at runtime.

        Enabling lazily creates the FrameGrabber (cheap — no work until a
        visible tile misses every provider); disabling shuts its pool down."""
        if enabled and self.framegrab is None:
            self.framegrab = FrameGrabber(self.artwork)
        elif not enabled and self.framegrab is not None:
            try:
                self.framegrab.shutdown()
            except Exception:
                pass
            self.framegrab = None

    def active_source(self) -> Optional[PlaylistSource]:
        """The source marked active — while it exists and is switched on —
        else the first switched-on one. A switched-off source is served
        nothing (``_forget_if_gone``): picked here, as the agent's own
        manager (no GUI bridge) lazily loads "the active source", its copy
        was dropped at once and nothing was ever loaded while the first
        configured source was off (review of round 6)."""
        with self._lock:
            for s in self.sources:
                if s.enabled and s.id == self._active_source_id:
                    return s
            return next((s for s in self.sources if s.enabled), None)

    def set_active_source(self, source_id: str) -> None:
        with self._lock:
            self._active_source_id = source_id

    # -- loading -------------------------------------------------------------
    def load_source_async(
        self,
        source: PlaylistSource,
        on_progress: Optional[Callable[[int, Optional[int]], None]] = None,
        on_done: Optional[Callable[[bool, Playlist], None]] = None,
        use_cache: bool = True,
    ) -> threading.Thread:
        """Load a source in a background thread. ``on_done(ok, playlist)`` off-thread."""
        cancel = threading.Event()
        with self._lock:
            self._cancel_flags[source.id] = cancel

        def _worker() -> None:
            ok = False
            playlist = Playlist(source_id=source.id)
            try:
                with cyclic_gc_deferred():
                    # Try cached playlist first for instant startup.
                    if use_cache:
                        cached = self.cache.load_playlist(source.id)
                        if cached:
                            playlist = _playlist_from_cache(source.id, cached)
                            with self._lock:
                                self._playlists[source.id] = playlist
                                # Only claim "active" if nothing else has: with
                                # every source loading at once, the last one to
                                # finish must not yank the user's selection.
                                self._active_source_id = self._active_source_id or source.id
                            self._forget_if_gone(source.id)
                            if on_done:
                                on_done(True, playlist)
                            # Then refresh in the background, and notify on_done
                            # again when the fresh data is in so the GUI can
                            # rebuild — otherwise the UI shows the stale cache
                            # until the next manual reload.
                            def _bg_refresh() -> None:
                                try:
                                    with cyclic_gc_deferred():
                                        pl = self._refresh_source(source, on_progress, on_done, True)
                                    self._forget_if_gone(source.id)
                                    if on_done:
                                        on_done(pl.total > 0, pl)
                                except Exception:
                                    logger.exception("background refresh failed for %s", source.name)

                            threading.Thread(target=_bg_refresh, daemon=True).start()
                            return

                    playlist = self._refresh_source(source, on_progress, on_done, False)
                    self._forget_if_gone(source.id)
                    ok = playlist.total > 0
            except Exception:
                logger.exception("load_source_async failed for %s", source.name)
            finally:
                with self._lock:
                    self._cancel_flags.pop(source.id, None)
                if on_done:
                    on_done(ok, playlist)

        t = threading.Thread(target=_worker, daemon=True)
        t.start()
        return t

    def _refresh_source(
        self,
        source: PlaylistSource,
        on_progress,
        on_done,
        is_background_refresh: bool,
    ) -> Playlist:
        """Refresh one source — never twice in parallel.

        A single-source load (agent/CLI) can overlap the GUI's sweep, and two
        concurrent downloads of the same playlist trip provider rate limits
        (connection resets). Followers wait for the in-flight refresh and
        serve whatever it produced."""
        with self._lock:
            done_ev = self._refresh_events.get(source.id)
            if done_ev is None:
                done_ev = threading.Event()
                self._refresh_events[source.id] = done_ev
                leader = True
            else:
                leader = False
        if not leader:
            logger.info(
                "Refresh already in progress for %s — serving its result",
                source.name)
            done_ev.wait(timeout=180)
            with self._lock:
                existing = self._playlists.get(source.id)
            return existing if existing is not None else Playlist(source_id=source.id)
        try:
            return self._refresh_source_inner(
                source, on_progress, on_done, is_background_refresh)
        finally:
            with self._lock:
                self._refresh_events.pop(source.id, None)
                # The leader's finish is what the per-source auto refresh
                # counts from — whichever way the refresh went.
                self._last_refresh_done[source.id] = time.time()
            done_ev.set()

    def _refresh_source_inner(
        self,
        source: PlaylistSource,
        on_progress,
        on_done,
        is_background_refresh: bool,
    ) -> Playlist:
        cancel = self._cancel_flags.get(source.id)
        is_cancelled = (lambda: cancel.is_set()) if cancel else None

        # Defined for every source kind: local_folder/xtream branches never
        # build request headers, but the EPG kickoff at the end references
        # this for all kinds.
        headers: Dict[str, str] = {}

        if source.kind == "local_folder":
            pl = local_folder.scan_folder(
                source, on_progress=on_progress, is_cancelled=is_cancelled)
        elif source.kind == "xtream":
            if not source.has_credentials():
                pl = xtream.XtreamPlaylist(
                    source_id=source.id,
                    error=xtream.XtreamLoadError(
                        xtream.XtreamErrorKind.AUTH_REJECTED,
                        "Xtream server URL, username, and password are required.",
                    ),
                )
            else:
                pl = xtream.load_playlist(
                    source, on_progress=on_progress, is_cancelled=is_cancelled,
                    series_info_concurrency=self.xtream_series_concurrency)
        else:
            text = None
            path = None
            if source.user_agent:
                headers["User-Agent"] = source.user_agent
            if source.referer:
                headers["Referer"] = source.referer
            if source.kind == "m3u_file":
                path = source.url
            else:
                # m3u_url — download. IPTV servers are often flaky (TLS resets,
                # dropped connections), so retry a few times with backoff
                # before giving up.
                text = self._download_m3u(source, headers, is_cancelled)
                if text is None:
                    with self._lock:
                        keep = self._playlists.get(source.id)
                        if keep is not None and keep.total > 0:
                            keep.stale = True
                        else:
                            keep = None
                    if keep is not None:
                        # Refresh failed but a previous (cached) copy is in
                        # memory — keep serving it instead of blanking the
                        # source for the rest of the session.
                        logger.warning(
                            "Refresh failed for %s — keeping the cached "
                            "playlist (%d entries)", source.name, keep.total)
                        return keep
                    pl = Playlist(source_id=source.id)
                    with self._lock:
                        self._playlists[source.id] = pl
                        self._active_source_id = self._active_source_id or source.id
                    return pl
            pl = m3u_parser.parse_m3u(
                source.id, text=text, path=path, on_progress=on_progress, is_cancelled=is_cancelled
            )

        if source.kind == "xtream":
            # Account facts (expiry, status, connections) from the
            # authentication reply — shown by the sources page and the
            # stream check. Never credentials.
            with self._lock:
                self._accounts[source.id] = dict(getattr(pl, "account", None) or {})
        # A parse cancelled mid-way (app shutdown sets every cancel flag)
        # yields a PARTIAL playlist — never persist it over the good cache
        # nor install it as the live copy (review 2026-09-15).
        if is_cancelled and is_cancelled():
            logger.info("Parse for %s cancelled — keeping previous state", source.name)
            with self._lock:
                keep = self._playlists.get(source.id)
            if keep is not None:
                return keep
            return Playlist(source_id=source.id)

        # Per-source content-type override ("live"/"vod") — explicit user
        # intent beats every heuristic (see classify.classify).
        classify.classify(pl, forced=getattr(source, "content_type", "auto") or "auto")
        classify.populate_years(pl)
        _rebuild_categories(pl)

        # EPG URL precedence: per-source setting > global setting > the
        # playlist's own url-tvg declaration.
        epg_url = source.epg_url or self.epg_url or pl.url_tvg
        if epg_url and epg_url != pl.url_tvg:
            pl.url_tvg = epg_url

        with self._lock:
            prev = self._playlists.get(source.id)

        # A PARTIAL load — the Xtream loader marks it with ``error`` when one
        # of its per-series requests fails — must not replace the live copy
        # with holes: a series that came back with NO episodes keeps the ones
        # the live copy holds. Same id AND same name, so a switched server
        # never inherits the old one's episode links. The live copy may be a
        # partial one itself (it keeps its ``error``): its episodes are still
        # the best there are, so this does not require a healthy copy. The
        # full-content signature would otherwise see "changed" and install
        # the holes (independent review of the 9.9 hotfix, 2026-12-12).
        if getattr(pl, "error", None) and prev is not None and prev.total > 0:
            previous = {s.id: s for s in getattr(prev, "series", [])}
            for s in pl.series:
                old = previous.get(s.id)
                if (not s.episodes and old is not None and old.episodes
                        and old.name == s.name):
                    s.episodes = list(old.episodes)

        # Content signature — identity of everything this playlist contains.
        # Unchanged across a refresh → the multi-MB cache re-serialize below
        # is skipped and the GUI skips the grid rebuild for the fresh copy.
        pl.signature = _playlist_signature(pl)

        # Persist to cache — skipped when nothing changed since the last
        # save: a 74k-entry payload is tens of MB of asdict+json.dumps for
        # byte-identical content on every refresh.
        state = (pl.signature, pl.url_tvg, pl.total)
        # A PARTIAL load that LOST anything is never saved (the rule the
        # cancelled parse above already follows): a list request that failed
        # — the Xtream loader then returns that section short or empty — must
        # not become what the next start shows first. "Kept" is what the
        # CACHE holds — it may still hold a healthy copy that the live one,
        # itself partial, has lost — and "lost" means an entry or an episode
        # that is missing from it, not a smaller TOTAL (growth elsewhere used
        # to cancel a lost list out). The cache is READ for the rule, here
        # and now — the sweep and a single-source refresh alike: what it
        # holds at this moment is what must not be lost, a copy another
        # refresh saved meanwhile included. A partial that holds everything
        # the cache holds only ADDS to what the next start shows, and is
        # saved like any other — or the cache would never advance again for
        # a source with one request that keeps failing; what an EARLIER
        # partial answer had and this one lacks did not reach the cache
        # unless the cache holds it too — which the comparison settles. An
        # entry that only MOVED to another section (the Content setting, a
        # renamed group) is not lost: the ids are compared across the
        # sections. Fewer entries than the cache last held is lost before
        # the cache is read at all. Where no cache copy is readable (a
        # locked database), what the LOADED copy holds stands in — it may be
        # a partial one itself, but it is better than nothing. The live copy
        # still takes the partial load; the status line reports the failed
        # one (security review and follow-up reviews of the 10.0 hotfix).
        lost = False
        if getattr(pl, "error", None):
            cached = self._saved_cache_state.get(source.id)
            if cached is not None and pl.total < cached[2]:
                lost = True
            else:
                cache_holds = self._cache_ids(source.id)
                if cache_holds is not None:
                    lost = not _keeps_everything(_entry_ids(pl), cache_holds)
                elif prev is not None and prev.total > 0:
                    lost = not _keeps_everything(_entry_ids(pl), _entry_ids(prev))
        if self._saved_cache_state.get(source.id) != state and not lost:
            self.cache.save_playlist(source.id, _playlist_to_cache(pl), url_tvg=pl.url_tvg)
            self._saved_cache_state[source.id] = state

        # Mark favorites + manual metadata overrides on the loaded items.
        self._apply_favorites(pl)
        self._apply_overrides(pl)

        # IDENTICAL-content republish: keep the LIVE copy installed instead
        # of swapping in this fresh parse (review HIGH finding, 2026-11-22).
        # Swapping objects the GUI is still bound to would orphan the
        # displayed generation — an Identify pick or favorite toggled after
        # the swap mutates the OLD objects while items_for() serves the new
        # ones, so curated state "vanished" until the next refresh. The
        # fresh parse is byte-identical (same signature + url_tvg), so
        # nothing is lost by keeping the objects the user is looking at.
        # A live PARTIAL copy is kept across an equally partial refresh (the
        # same holes — nothing is gained by swapping, and the grid would be
        # rebuilt on every refresh of a source with one request that keeps
        # failing) and replaced only by a healthy load: that is how its
        # error state ends (review of the 10.0 hotfix).
        if (prev is not None and prev.total > 0
                and (not getattr(prev, "error", None) or getattr(pl, "error", None))
                and pl.signature == getattr(prev, "signature", "")
                and pl.url_tvg == prev.url_tvg):
            # A failed refresh — or a partial one whose holes were filled from
            # this copy: the status line says so. ASSIGNED, never only set: the
            # copy stays live across refreshes, so the note has to go again
            # once a later refresh succeeds with the same content (it used to
            # stay up until the content changed).
            prev.stale = bool(getattr(pl, "stale", False) or getattr(pl, "error", None))
            published = prev
        else:
            published = pl
            with self._lock:
                self._playlists[source.id] = pl
                self._active_source_id = self._active_source_id or source.id

        # Kick off EPG if a guide URL resolved for this source.
        if pl.url_tvg and self.enable_epg:
            self.epg.update_async(pl.url_tvg, headers=headers)

        return published

    @staticmethod
    def _download_m3u(
        source: PlaylistSource,
        headers: Dict[str, str],
        is_cancelled: Optional[Callable[[], bool]],
        attempts: int = 4,
    ) -> Optional[str]:
        """Download the M3U text with retries. Returns None on failure.

        Decoding is forced to UTF-8: most providers omit the charset header,
        which makes requests fall back to ISO-8859-1 and garble non-ASCII
        channel names. The body is STREAMED under a hard cap (2026-11-09
        review, M3): a hostile/broken provider must never buffer an
        unbounded body into the GUI process — this runs at startup for
        every enabled source."""
        for attempt in range(attempts):
            if is_cancelled and is_cancelled():
                return None
            try:
                r = requests.get(source.url, headers=headers or None, timeout=30,
                                 stream=True)
                try:
                    r.raise_for_status()
                    buf = bytearray()
                    over = False
                    try:
                        for chunk in r.iter_content(65536):
                            if not chunk:
                                continue
                            buf += chunk
                            if len(buf) > _M3U_MAX_BYTES:
                                logger.warning(
                                    "M3U download for %s exceeded the %d MiB cap — "
                                    "aborted (hostile or broken provider)",
                                    source.name, _M3U_MAX_BYTES // (1024 * 1024))
                                over = True
                                break
                    except Exception:
                        if buf:
                            raise
                        buf = None  # non-streamed response / test mock below
                    if over:
                        return None  # retrying a cap violation is pointless
                    if buf is None:
                        content = r.content or b""
                        if len(content) > _M3U_MAX_BYTES:
                            return None
                        text = content.decode("utf-8", errors="replace")
                    else:
                        text = bytes(buf).decode("utf-8", errors="replace")
                finally:
                    r.close()
                if not m3u_parser.looks_like_m3u(text):
                    # Not a playlist at all (HTML error page or an XMLTV EPG
                    # endpoint pasted as the playlist URL). Retrying won't
                    # help — fail fast so the GUI shows the check-URL hint.
                    logger.warning(
                        "M3U download for %s did not return a playlist "
                        "(payload looks like XML/HTML) — check the source URL",
                        source.name,
                    )
                    return None
                return text
            except Exception as exc:
                logger.warning(
                    "M3U download failed for %s (attempt %d/%d): %s",
                    source.name, attempt + 1, attempts, exc,
                )
                if attempt + 1 < attempts:
                    # 2s / 5s / 15s — ride out provider rate-limit windows
                    # instead of burning every attempt inside a few seconds.
                    time.sleep((2, 5, 15)[min(attempt, 2)])
        return None

    def load_all_async(
        self,
        on_progress: Optional[Callable[[int, Optional[int]], None]] = None,
        on_done: Optional[Callable[[bool, Playlist], None]] = None,
        use_cache: bool = True,
    ) -> threading.Thread:
        """Load every enabled source, one after another, off the caller's thread.

        ``on_done(ok, playlist)`` fires per source as each finishes, so the UI
        can show the first provider immediately and fill the rest in behind
        it. Sources are loaded sequentially rather than in parallel: each one
        is a large download plus a parse of (frequently) >100k entries, and
        running them together just starves whichever the user is looking at.

        Only one sweep runs at a time. A call made while a sweep is still
        running (e.g. the user saves settings mid-load) does NOT start a
        parallel one — it flags a re-run, and the worker loops once more with
        the latest source list after finishing the current pass.
        """
        with self._lock:
            if self._refresh_thread is not None and self._refresh_thread.is_alive():
                self._reload_requested = True
                logger.info("load already in progress — coalesced into a re-run")
                return self._refresh_thread
            self._reload_requested = False

        def _worker() -> None:
            with _LoadPriorityGuard():
                while True:
                    with self._lock:
                        sources = [s for s in self.sources if s.enabled]
                        self._reload_requested = False
                    for src in sources:
                        try:
                            with cyclic_gc_deferred():
                                self._load_one(src, on_progress, on_done, use_cache)
                        except Exception as exc:
                            logger.exception("load failed for source %s", src.name)
                            # Nothing of this source may be installed — the
                            # cache read or a decode can raise before any copy
                            # is. An EMPTY copy is installed and published all
                            # the same, or the tab counts the source as "still
                            # loading" until the next sweep; it says that the
                            # load FAILED, which is neither an empty source
                            # nor a provider that answered.
                            # The TYPE only: an exception message can hold a
                            # provider URL with its credentials, and nothing
                            # of the kind is shown. The log has the details.
                            failed = Playlist(source_id=src.id)
                            failed.load_error = type(exc).__name__
                            with self._lock:
                                installed = self._playlists.get(src.id)
                                if installed is None or installed.total == 0:
                                    self._playlists[src.id] = failed
                                    installed = failed
                                else:
                                    # A copy is loaded — the cache phase of
                                    # this very sweep may have just installed
                                    # it — and the refresh raised. It stays
                                    # what is served and says that the
                                    # refresh failed, like any other failed
                                    # refresh: publishing the empty one
                                    # instead read "Loaded N entries" with no
                                    # word of it (follow-up review of the
                                    # 10.0 hotfix).
                                    installed.stale = True
                            self._forget_if_gone(src.id)
                            if on_done:
                                on_done(False, installed)
                    # A finished sweep means a burst of fresh artwork on disk —
                    # the right moment to keep the cache inside its size cap.
                    self.enforce_cache_limit_async()
                    with self._lock:
                        if not self._reload_requested:
                            # Clear the thread ref INSIDE the same critical
                            # section as the final flag check: a caller that
                            # arrived between the check and the thread's actual
                            # death saw is_alive()==True, set the flag, and
                            # returned — but the worker had already committed
                            # to exiting, so the requested reload silently
                            # never happened (review 2026-09-15).
                            self._refresh_thread = None
                            break

        t = threading.Thread(target=_worker, daemon=True)
        with self._lock:
            if self._refresh_thread is not None and self._refresh_thread.is_alive():
                # Lost a race with another spawner — fold into their sweep.
                self._reload_requested = True
                return self._refresh_thread
            self._refresh_thread = t
        t.start()
        return t

    def _load_one(self, source: PlaylistSource, on_progress, on_done, use_cache: bool) -> None:
        """Blocking load of a single source (shared by load_all_async)."""
        if use_cache:
            cached = self.cache.load_playlist(source.id)
            if cached:
                playlist = _playlist_from_cache(source.id, cached)
                # The cached copy IS what the cache holds — record its
                # signature so an unchanged fresh parse skips the re-save,
                # and stamp it on the object so the GUI can skip the rebuild.
                playlist.signature = _playlist_signature(playlist)
                self._saved_cache_state[source.id] = (
                    playlist.signature, playlist.url_tvg, playlist.total)
                self._apply_favorites(playlist)
                self._apply_overrides(playlist)
                with self._lock:
                    live = self._playlists.get(source.id)
                    # The cache copy is only for when NOTHING is loaded. A
                    # loaded copy is never older than the cache (the cache is
                    # written from it, or read before it), and it is what the
                    # grid is bound to: installing the cache copy put NEW
                    # objects under the grid — which skips its rebuild for
                    # unchanged content, so a favorite or an Identify pick
                    # landed on objects nothing served any more (review of the
                    # 9.9 hotfix) — and over a live PARTIAL copy it even put
                    # an OLDER list back on show: two grid rebuilds and a
                    # flash-back on every refresh of a source with one request
                    # that keeps failing (follow-up review of the 10.0 hotfix).
                    loaded = live is not None and live.total > 0
                    if not loaded:
                        self._playlists[source.id] = playlist
                        self._active_source_id = self._active_source_id or source.id
                self._forget_if_gone(source.id)
                if on_done:
                    # Publishing at all matters: a reload that removed the
                    # source on show waits for this to hand the pane to a
                    # remaining one — before the refresh starts.
                    on_done(True, live if loaded else playlist)
                # Cache shown; refresh in place so stale data doesn't stick.
                pl = self._refresh_source(source, on_progress, on_done, True)
                self._forget_if_gone(source.id)
                if on_done:
                    on_done(pl.total > 0, pl)
                return
        pl = self._refresh_source(source, on_progress, on_done, False)
        self._forget_if_gone(source.id)
        if on_done:
            on_done(pl.total > 0, pl)

    def cancel_load(self, source_id: str) -> None:
        with self._lock:
            ev = self._cancel_flags.get(source_id)
        if ev:
            ev.set()

    # -- per-source auto refresh ---------------------------------------------
    # ``auto_refresh_minutes`` is each source's own setting (0 = manual only).
    # Honouring it needs nothing new in the load path — only something that
    # asks "is this source due?" from time to time and then runs the SAME
    # refresh the ⟳ button runs. An interval shorter than the floor is
    # honoured at the floor: a refresh is a full playlist download (for
    # Xtream a run of API calls), and asking more often only earns rate
    # limits.
    AUTO_REFRESH_FLOOR_SECONDS = 15 * 60

    def auto_refresh_due(self, now: Optional[float] = None) -> List[PlaylistSource]:
        """Enabled, loaded sources whose own refresh interval has elapsed.

        Nothing is due while a sweep runs (it refreshes every source) or
        while the auto-refresh worker is still busy, and a source whose
        refresh has not finished since start-up is not due either — one is
        on its way or just failed to start."""
        now = time.time() if now is None else now
        with self._lock:
            if self._sweep_is_running() or self._auto_refresh_is_running():
                return []
            loaded = set(self._playlists)
            in_flight = set(self._refresh_events)
            due = []
            for s in self.sources:
                minutes = int(getattr(s, "auto_refresh_minutes", 0) or 0)
                last = self._last_refresh_done.get(s.id)
                if (minutes <= 0 or not s.enabled or s.id not in loaded
                        or s.id in in_flight or last is None):
                    continue
                if now - last >= max(minutes * 60, self.AUTO_REFRESH_FLOOR_SECONDS):
                    due.append(s)
            return due

    def _sweep_is_running(self) -> bool:
        t = self._refresh_thread
        return t is not None and t.is_alive()

    def _auto_refresh_is_running(self) -> bool:
        t = self._auto_refresh_thread
        return t is not None and t.is_alive()

    def auto_refresh_async(
        self,
        sources: List[PlaylistSource],
        on_done: Optional[Callable[[bool, Playlist], None]] = None,
    ) -> bool:
        """Refresh ``sources`` (what ``auto_refresh_due`` named), one after
        another, on one below-normal-priority worker.

        ``on_done(ok, playlist)`` fires per source, off-thread — the same
        publish the sweep makes, so the tab's unchanged-content skip applies.
        Returns False (and starts nothing) when a worker or a sweep is
        already running: a second download of the same playlist beside the
        sweep only trips the provider's rate limit."""
        def _worker() -> None:
            try:
                with _LoadPriorityGuard():
                    for src in todo:
                        with self._lock:
                            # Read as it is NOW, not as it was when the tick
                            # found it due: Settings → IPTV may have replaced
                            # the source meanwhile (another address, other
                            # patterns) — or switched it off.
                            current = next((o for o in self.sources
                                            if o.id == src.id and o.enabled), None)
                            if current is None:
                                continue    # removed or switched off meanwhile
                            src = current  # edited meanwhile: what is in force now is refreshed
                            # A cancel flag of its own: shutdown sets every
                            # flag there is, and the parse stops early.
                            my_cancel = self._cancel_flags.get(src.id)
                            if my_cancel is None:
                                my_cancel = threading.Event()
                                self._cancel_flags[src.id] = my_cancel
                        pl: Optional[Playlist] = None
                        failed_refresh = False
                        try:
                            with cyclic_gc_deferred():
                                pl = self._refresh_source(src, None, on_done, True)
                        except Exception as exc:
                            failed_refresh = True
                            # What the sweep does with a refresh that raises:
                            # a loaded copy stays and says the refresh
                            # failed; nothing loaded gets a copy that says
                            # so and why (the TYPE only — a message can hold
                            # a provider URL with its credentials).
                            logger.exception("auto refresh failed for source %s", src.name)
                            failed = Playlist(source_id=src.id)
                            failed.load_error = type(exc).__name__
                            with self._lock:
                                installed = self._playlists.get(src.id)
                                if installed is None or installed.total == 0:
                                    self._playlists[src.id] = failed
                                    installed = failed
                                else:
                                    installed.stale = True
                            pl = installed
                        finally:
                            with self._lock:
                                if self._cancel_flags.get(src.id) is my_cancel:
                                    del self._cancel_flags[src.id]
                        self._forget_if_gone(src.id)
                        if pl is None:
                            with self._lock:
                                pl = self._playlists.get(src.id) or Playlist(source_id=src.id)
                        if on_done:
                            # A refresh that raised is a failure even when
                            # the copy it left on show has entries.
                            on_done(not failed_refresh and pl.total > 0, pl)
            finally:
                with self._lock:
                    self._auto_refresh_thread = None

        with self._lock:
            if self._auto_refresh_is_running() or self._sweep_is_running():
                return False
            todo = [s for s in sources
                    if any(o.id == s.id and o.enabled for o in self.sources)]
            if not todo:
                return False
            # Claimed under the same lock as the checks above: a second
            # caller arriving before the thread is alive finds it here.
            self._auto_refresh_thread = threading.Thread(
                target=_worker, daemon=True, name="iptv-auto-refresh")
        self._auto_refresh_thread.start()
        return True

    # -- accessors -----------------------------------------------------------
    def current_playlist(self) -> Optional[Playlist]:
        with self._lock:
            sid = self._active_source_id
            return self._playlists.get(sid) if sid else None

    def playlist_for(self, source_id: str) -> Optional[Playlist]:
        """The loaded playlist for one source, or None if it isn't loaded yet."""
        with self._lock:
            return self._playlists.get(source_id)

    def loaded_source_ids(self) -> List[str]:
        """Source ids that currently have a playlist in memory."""
        with self._lock:
            return list(self._playlists.keys())

    @staticmethod
    def source_id_of(item: Any) -> str:
        """Recover an item's owning source from its id.

        :func:`iptv.models.make_id` builds ids as ``<source_id>::<hash>``, so
        an item always knows where it came from. That matters once several
        playlists are loaded at once: favorites and history must be filed
        against the item's real source, not whichever one happens to be
        active."""
        iid = getattr(item, "id", "") or ""
        return iid.split("::", 1)[0] if "::" in iid else ""

    def _playlist_of(self, item: Any) -> Optional[Playlist]:
        sid = self.source_id_of(item)
        if sid:
            with self._lock:
                pl = self._playlists.get(sid)
            if pl is not None:
                return pl
        return self.current_playlist()

    def items_for(self, section: str, category: str = "",
                  source_id: Optional[str] = None, year: str = "") -> List[Any]:
        """Return the items for a section, optionally filtered.

        ``source_id`` selects a specific loaded playlist; the active one is
        used when it is None. ``year`` filters Movies/Series by release year;
        pass ``YEAR_OTHERS`` for entries whose year is unknown.

        ``category`` matches the WHOLE SUBTREE, not the exact string: groups
        are hierarchies (provider titles like "VOD|Movies|Action", local
        disk paths like "MOVIES\\Comedy"), so a click on a parent folder
        shows everything nested beneath it (owner rule 2026-11-03 — the old
        exact match hid sub-folder content and its posters)."""
        pl = self.playlist_for(source_id) if source_id else self.current_playlist()
        if pl is None:
            return []
        view = self._view_of(pl)
        if section not in (SECTION_LIVE, SECTION_MOVIES, SECTION_SERIES):
            return []
        items = view.ordered(section)
        if category:
            # Normalize like the sidebar does: groupless items live in the
            # "Uncategorized" folder, so clicking that node must find them
            # (the old `(i.group or "") == category` compared against a name
            # no item ever had — the folder showed nothing; owner report
            # 2026-11-03).
            items = [i for i in items
                     if _group_at_or_under(i.group or "Uncategorized", category)]
        if year:
            items = [i for i in items
                     if (getattr(i, "year", "") or YEAR_OTHERS) == year]
        if (category or year) and view.position.get(section):
            # A folder of a sorted section keeps that order — by the place
            # each entry has in it, not by sorting the slice again.
            place = view.position[section]
            items.sort(key=lambda i: place.get(getattr(i, "id", ""), len(place)))
        return items

    def years_for(self, section: str, source_id: Optional[str] = None,
                  category: str = "") -> List[Category]:
        """Release-year buckets for a VOD section, newest first.

        The group-by-year counterpart of :meth:`categories_for`. ``category``
        scopes the buckets to one provider group so year mode keeps the
        provider's own separation (e.g. "Movie VOD" vs "XXX VOD"). Entries
        with no known year land in a trailing "Others" category."""
        if section not in (SECTION_MOVIES, SECTION_SERIES):
            return []
        counts: Dict[str, int] = {}
        for it in self.items_for(section, category, source_id=source_id):
            y = getattr(it, "year", "") or YEAR_OTHERS
            counts[y] = counts.get(y, 0) + 1
        return _year_counts_to_categories(counts, section)

    def years_by_category(self, section: str,
                          source_id: Optional[str] = None
                          ) -> Dict[str, List[Category]]:
        """{category: year buckets} for a whole VOD section in ONE pass.

        The sidebar rebuild needs buckets for every category at once; calling
        :meth:`years_for` per category would re-scan the section each time
        (thousands of categories x tens of thousands of items)."""
        if section not in (SECTION_MOVIES, SECTION_SERIES):
            return {}
        per_cat: Dict[str, Dict[str, int]] = {}
        for it in self.items_for(section, source_id=source_id):
            y = getattr(it, "year", "") or YEAR_OTHERS
            # Credit every ancestor too, so a synthesized parent category's
            # year labels match what clicking it (subtree + year) returns.
            for g in _group_path_parts(getattr(it, "group", "") or "Uncategorized"):
                counts = per_cat.setdefault(g, {})
                counts[y] = counts.get(y, 0) + 1
        return {g: _year_counts_to_categories(c, section)
                for g, c in per_cat.items()}

    def search(self, query: str) -> Dict[str, List[Any]]:
        """Search names + groups across the sections; every word of ``query``
        must appear, in any order ("news fox" finds "Fox News"). Entries the
        source's hide patterns remove are not offered. Returns per-section lists,
        each in playlist order — whatever order the lists are shown in."""
        pl = self.current_playlist()
        tokens = visibility.search_tokens(query)
        if pl is None or not tokens:
            return {}
        hidden = self._view_of(pl).hidden
        out: Dict[str, List[Any]] = {}
        for section, items in (
            (SECTION_LIVE, pl.channels),
            (SECTION_MOVIES, pl.movies),
            (SECTION_SERIES, pl.series),
        ):
            hits = [
                i for i in items
                if (not hidden or getattr(i, "id", "") not in hidden)
                and visibility.matches_query(i, tokens)
            ]
            if hits:
                out[section] = hits
        return out

    def search_async(
        self, query: str,
        on_done: Callable[[Dict[str, List[Any]]], None],
    ) -> None:
        """search() off the caller's thread; ``on_done(result)`` fires off-thread.

        A 74k-entry linear name scan runs 100-300 ms — on the GUI thread that
        was a visible stutter on every debounced keystroke. The caller is
        responsible for marshalling on_done to the GUI thread.
        """
        def _work() -> None:
            try:
                result = self.search(query)
            except Exception:
                logger.exception("search failed for %r", query)
                result = {}
            try:
                on_done(result)
            except Exception:
                logger.exception("search on_done raised")

        threading.Thread(target=_work, daemon=True).start()

    def categories_for(self, section: str,
                       source_id: Optional[str] = None) -> List[Category]:
        pl = self.playlist_for(source_id) if source_id else self.current_playlist()
        if pl is None:
            return []
        view = self._view_of(pl)
        if view.cats:
            # Hide patterns at work: the same folder tree, counted without
            # the hidden entries (a folder they empty is not listed).
            return list(view.cats.get(section, ()))
        return [c for c in pl.categories if c.section == section]

    # -- favorites & recent --------------------------------------------------
    def toggle_favorite(self, item: Any) -> bool:
        # File against the item's OWN source: with several playlists loaded,
        # the active one is often not the one this item came from.
        sid = self.source_id_of(item)
        if not sid:
            pl = self.current_playlist()
            sid = pl.source_id if pl else ""
        if not sid:
            return False
        section = getattr(item, "section", SECTION_LIVE)
        fav = not getattr(item, "favorite", False)
        if fav:
            self.cache.add_favorite(sid, item.id, section)
        else:
            self.cache.remove_favorite(sid, item.id)
        item.favorite = fav
        if self.pattern_hides(item):
            # A favorite is never hidden: what the patterns remove changed.
            self._view_stamp += 1
        return fav

    def pattern_hides(self, item: Any) -> bool:
        """True when a hide pattern of the item's source matches it — so that
        its being a favorite (or ceasing to be one) changes what the lists
        leave out. An entry no pattern matches moves nothing when it is
        toggled: the lists are not rebuilt for it."""
        rules = self._rules.get(self.source_id_of(item))
        return rules is not None and rules.matches_entry(item)

    def _apply_favorites(self, pl: Playlist) -> None:
        favs = {iid: True for iid, _s in self.cache.favorites(pl.source_id)}
        for i in pl.channels + pl.movies + pl.series:
            i.favorite = i.id in favs

    # -- manual metadata overrides (Identify picker / AI translation) --------
    def missav_search_async(
        self, query: str,
        on_done: Callable[[List[Dict[str, Any]]], None],
    ) -> None:
        """Live missav catalogue search for the Identify picker (off-thread)."""
        self.metadata.missav_search_async(query, on_done)

    def set_entry_override(self, item: Any, payload: Dict[str, Any]) -> None:
        """Persist and immediately apply a manual metadata override.

        Payload keys (all optional): ``poster``, ``backdrop``, ``year``,
        ``title``, ``original_title``, ``code``, ``display_title`` — and,
        for live channels, ``epg_channel_id`` (set_epg_override) and
        ``logo`` (set_logo_override). MERGES into any existing override — a
        later AI translation must not drop an earlier Identify match's
        poster. Survives playlist refreshes: reapplied from the override
        table on every load.
        """
        item = self._live_entry(item)
        sid = self.source_id_of(item)
        iid = getattr(item, "id", "")
        if not sid or not iid:
            return
        merged = dict(self.cache.get_override(sid, iid) or {})
        merged.update(payload)
        self.cache.add_override(sid, iid, merged)
        self._apply_override_payload(item, merged)

    def _live_entry(self, item: Any) -> Any:
        """The entry as its source's loaded playlist holds it NOW. An override
        is stored by id and applied to the entry it is given — which must be
        the one the lists serve, not a copy an open info view still holds
        from before a refresh (the tile the user looks at would not change
        until the next load). An entry the playlist no longer has, or one
        without an id, is given back as it is."""
        if not getattr(item, "id", "") or not self.source_id_of(item):
            return item
        return entry_in(self.playlist_for(self.source_id_of(item)), item) or item

    def clear_entry_override(self, item: Any) -> None:
        """Drop a manual override; auto-resolution may re-populate fields."""
        item = self._live_entry(item)
        sid = self.source_id_of(item)
        iid = getattr(item, "id", "")
        if not sid or not iid:
            return
        self.cache.remove_override(sid, iid)
        item.poster = ""
        item.backdrop = ""
        if getattr(item, "_override_year", ""):
            item.year = ""
            item._override_year = ""
        item.display_title = ""
        item.original_title = ""
        item.override_code = ""
        item.manual_match = False
        item.epg_channel = ""
        self._drop_logo_override(item)

    # Payload keys that mean "the user matched this entry to a title"
    # (Identify / Translate). A guide mapping alone is not one: the info
    # view's "Clear match" must neither appear for it nor wipe it.
    _OVERRIDE_MATCH_KEYS = ("poster", "backdrop", "year", "title", "display_title", "code")

    def _apply_override_payload(self, item: Any, payload: Dict[str, Any]) -> None:
        if payload.get("poster"):
            item.poster = str(payload["poster"])
        if payload.get("backdrop"):
            item.backdrop = str(payload["backdrop"])
        # Remember the override-sourced year so clear can restore the
        # parse-derived one instead of blanking it (review LOW finding).
        if payload.get("year"):
            item.year = str(payload["year"])
            item._override_year = str(payload["year"])
        # display_title / original_title / code are RUNTIME attrs, not model
        # fields: the override table is the source of truth and re-stamps
        # them on every load (the playlist cache payload stays parse-time
        # state only). The guide mapping of a live channel (epg_channel,
        # set_epg_override) is stored and stamped the same way.
        item.display_title = str(payload.get("display_title") or "")
        item.original_title = str(payload.get("original_title") or
                                  payload.get("title") or "")
        item.override_code = str(payload.get("code") or "")
        item.manual_match = any(payload.get(k) for k in self._OVERRIDE_MATCH_KEYS)
        item.epg_channel = str(payload.get("epg_channel_id") or "")
        # A logo chosen by hand wins over the playlist's and over the ones
        # the grid resolves by name (gui.iptv_tab leaves an entry with a
        # logo_override alone). The logo it replaces is remembered for the
        # day the choice is taken back.
        logo = str(payload.get("logo") or "").strip()
        if logo:
            if not hasattr(item, "_logo_before_override"):
                item._logo_before_override = getattr(item, "logo", "") or ""
            item.logo_override = logo
            item.logo = logo

    def _apply_overrides(self, pl: Playlist) -> None:
        """Stamp manual overrides onto freshly loaded items (by entry id):
        VOD metadata, and the guide mapping of live channels."""
        overrides = self.cache.overrides(pl.source_id)
        if not overrides:
            return
        for i in pl.channels + pl.movies + pl.series:
            payload = overrides.get(getattr(i, "id", ""))
            if payload:
                self._apply_override_payload(i, payload)

    def favorites(self, source_id: Optional[str] = None) -> List[Any]:
        pl = self.playlist_for(source_id) if source_id else self.current_playlist()
        if pl is None:
            return []
        return [i for i in (pl.channels + pl.movies + pl.series) if i.favorite]

    def record_recent(self, item: Any) -> None:
        sid = self.source_id_of(item)
        if not sid:
            pl = self.current_playlist()
            sid = pl.source_id if pl else ""
        if sid:
            # Episode objects have no `id` or `section` — use getattr so
            # local-folder series episodes don't crash the play path.
            iid = getattr(item, "id", "") or getattr(item, "name", "")
            self.cache.add_recent(sid, iid,
                                  getattr(item, "section", SECTION_LIVE),
                                  getattr(item, "name", ""),
                                  getattr(item, "url", ""))

    def recent(self, source_id: Optional[str] = None) -> List[Dict[str, Any]]:
        if source_id:
            return self.cache.recent(source_id)
        pl = self.current_playlist()
        if pl is None:
            return []
        return self.cache.recent(pl.source_id)

    def recent_visible(self, source_id: Optional[str] = None) -> List[Dict[str, Any]]:
        """The recent rows the lists may show: what the source's hide
        patterns remove is left out here as in every other list (a favorite
        is never among them). An episode is recorded under its own name and
        has no entry to hide, so it stays."""
        pl = self.playlist_for(source_id) if source_id else self.current_playlist()
        rows = self.recent(source_id)
        if pl is None:
            return rows
        hidden = self._view_of(pl).hidden
        if hidden:
            rows = [r for r in rows if r.get("item_id") not in hidden]
        return rows

    # -- durable watch progress ---------------------------------------------
    WATCH_MIN_POSITION = 30.0
    WATCHED_RATIO = 0.90
    WATCHED_REMAINING_SECONDS = 120.0

    def _watch_identity(self, item: Any) -> tuple[str, str]:
        """Return a stable ``(source_id, item_id)`` for movies and episodes."""
        sid = self.source_id_of(item)
        if not sid:
            pl = self.current_playlist()
            sid = pl.source_id if pl else ""
        iid = getattr(item, "id", "") or ""
        if not iid:
            # Episode has no model id. Its provider URL plus season/episode is
            # stable across cache refreshes and distinct within its source.
            raw = "|".join((
                str(getattr(item, "url", "") or ""),
                str(getattr(item, "season", "") or ""),
                str(getattr(item, "episode", "") or ""),
                str(getattr(item, "name", "") or ""),
            ))
            iid = "episode::" + hashlib.sha1(
                raw.encode("utf-8", "replace")).hexdigest()[:20]
        return sid, iid

    @staticmethod
    def is_live_item(item: Any) -> bool:
        return getattr(item, "section", "") == SECTION_LIVE

    @classmethod
    def is_near_completion(cls, position: float, duration: float) -> bool:
        position = max(0.0, float(position or 0.0))
        duration = max(0.0, float(duration or 0.0))
        if position < cls.WATCH_MIN_POSITION or duration <= 0.0:
            return False
        ratio = min(1.0, position / duration)
        remaining = max(0.0, duration - position)
        return ratio >= cls.WATCHED_RATIO or (
            ratio >= 0.5 and remaining <= cls.WATCHED_REMAINING_SECONDS
        )

    @classmethod
    def is_meaningful_resume(
        cls, position: float, duration: float, watched: bool = False
    ) -> bool:
        if watched:
            return False
        position = max(0.0, float(position or 0.0))
        duration = max(0.0, float(duration or 0.0))
        return (
            position >= cls.WATCH_MIN_POSITION
            and duration > position
            and not cls.is_near_completion(position, duration)
        )

    def update_watch_progress(self, item: Any, position: float, duration: float) -> None:
        """Checkpoint VOD/episode playback; live channels are never persisted."""
        if item is None or self.is_live_item(item):
            return
        sid, iid = self._watch_identity(item)
        if not sid or not iid:
            return
        watched = True if self.is_near_completion(position, duration) else None
        self.cache.save_watch_progress(sid, iid, position, duration, watched=watched)

    def watch_progress(self, item: Any) -> Optional[Dict[str, Any]]:
        if item is None or self.is_live_item(item):
            return None
        sid, iid = self._watch_identity(item)
        return self.cache.watch_progress(sid, iid) if sid and iid else None

    def resume_position(self, item: Any) -> float:
        progress = self.watch_progress(item)
        if progress and self.is_meaningful_resume(
            progress["position"], progress["duration"], progress["watched"]
        ):
            return float(progress["position"])
        return 0.0

    def set_watched(self, item: Any, watched: bool = True) -> None:
        if item is None or self.is_live_item(item):
            return
        sid, iid = self._watch_identity(item)
        if sid and iid:
            self.cache.set_watched(sid, iid, watched)

    # -- cache maintenance ---------------------------------------------------
    def cache_stats(self) -> Dict[str, Any]:
        """On-disk footprint of the artwork cache + metadata database.

        Walks ~25k files, so call it off the GUI thread."""
        s: Dict[str, Any] = self.artwork.stats()
        db_bytes = 0
        for suffix in ("", "-wal", "-shm"):
            try:
                db_bytes += os.path.getsize(self.cache.db_path + suffix)
            except OSError:
                pass
        s["db_bytes"] = db_bytes
        s["metadata_rows"] = self.cache.metadata_count()
        s["total_bytes"] += db_bytes
        return s

    def clear_caches_async(
        self, on_done: Optional[Callable[[Dict[str, Any]], None]] = None
    ) -> threading.Thread:
        """Wipe the artwork cache (files) + metadata table (SQLite), off-thread.

        Playlists, EPG, favorites and watch history deliberately survive — the
        clear is scoped to derived data that re-downloads on demand.
        ``on_done(summary)`` runs on the worker thread; the caller marshals to
        the GUI thread. In-flight downloads may re-add a file after the wipe —
        harmless, it's just re-cached."""
        def _work() -> None:
            summary: Dict[str, Any] = {}
            try:
                art_files, art_bytes = self.artwork.clear()
                meta_rows = self.cache.clear_metadata()
                self.cache.vacuum()
                if self.framegrab:
                    self.framegrab.reset()
                summary = {"artwork_files": art_files, "artwork_bytes": art_bytes,
                           "metadata_rows": meta_rows}
            except Exception:
                logger.exception("cache clear failed")
            if on_done:
                try:
                    on_done(summary)
                except Exception:
                    logger.exception("clear_caches on_done raised")

        t = threading.Thread(target=_work, daemon=True)
        t.start()
        return t

    def enforce_cache_limit_async(self) -> threading.Thread:
        """Evict LRU artwork until the disk cache fits ``cache_limit_mb``.

        Runs off-thread (a full stat() walk of the cache); a no-op when the
        cache is already under the limit. Called once per load sweep and when
        the settings dialog changes the limit."""
        def _work() -> None:
            try:
                freed = self.artwork.enforce_size_limit(self.cache_limit_mb * 1024 * 1024)
                if freed:
                    logger.info("Artwork cache over %d MB — evicted %.1f MB (LRU)",
                                self.cache_limit_mb, freed / 1e6)
            except Exception:
                logger.exception("artwork size-limit enforcement failed")

        t = threading.Thread(target=_work, daemon=True)
        t.start()
        return t

    # -- metadata / artwork delegation --------------------------------------
    def resolve_metadata(self, section: str, name: str, year: str, on_done,
                         group: str = "") -> None:
        self.metadata.resolve_async(section, name, year, on_done, group=group)

    def fetch_artwork(self, url: str, on_done, headers: Optional[dict] = None,
                      priority: Optional[int] = None) -> None:
        kwargs = {} if priority is None else {"priority": priority}
        self.artwork.fetch_async(url, on_done, headers=headers, **kwargs)

    def channel_logo(self, name: str, tvg_logo: str) -> str:
        """Return the best logo URL for a channel: tvg-logo, else iptv-org."""
        if tvg_logo:
            return tvg_logo
        return self.metadata.channel_logo_fallback(name)

    def resolve_channel_logo_async(self, channel: Any, on_done: Callable[[Any, str], None]) -> None:
        """Resolve a channel logo off the caller's thread.

        The iptv-org fallback may download a multi-MB index on first use —
        that must never run on the GUI thread. ``on_done(channel, url)`` is
        invoked from a worker thread (url may be '' when nothing matches)."""
        if channel.logo:
            on_done(channel, channel.logo)
            return

        def _work() -> None:
            try:
                on_done(channel, self.metadata.channel_logo_fallback(channel.name))
            except Exception:
                logger.debug("logo resolve failed for %s", channel.name, exc_info=True)

        self.artwork.submit_task(_work)

    def resolve_poster_async(self, item: Any, on_done: Callable[[Any, str], None],
                             allow_framegrab: bool = False) -> None:
        """Resolve missing movie/series artwork via TMDb/TVmaze/TPDB.

        The VOD equivalent of :meth:`resolve_channel_logo_async`: playlists
        ship a few percent of entries with no ``tvg-logo``, and those tiles
        would otherwise never get a poster. ``on_done(item, url)`` is invoked
        from a worker thread (url may be '').

        ``allow_framegrab`` opts into the FFmpeg last resort when no provider
        matched. It must only be set for tiles the user is actually looking
        at — each grab opens a video connection to their IPTV provider, so
        letting the background sweep do it would mean tens of thousands of
        stream opens.
        """
        poster = getattr(item, "poster", "") or getattr(item, "logo", "")
        if poster:
            on_done(item, poster)
            return
        section = getattr(item, "section", SECTION_MOVIES)
        name = getattr(item, "name", "")
        year = getattr(item, "year", "")
        group = getattr(item, "group", "")

        def _fallback() -> None:
            """No provider matched — grab a frame from the stream itself."""
            grabber = self.framegrab
            stream_url = getattr(item, "url", "")
            if not (allow_framegrab and grabber and stream_url):
                on_done(item, "")
                return
            grabber.grab_async(stream_url, lambda url: on_done(item, url))

        def _done(_key: str, meta: Dict[str, Any]) -> None:
            meta = meta or {}
            # Enrich the group-by-year view as a side effect: series names
            # often carry no year, so the provider's release/first-air date
            # is the only source. Counts refresh on the next sidebar rebuild.
            if meta.get("year") and not getattr(item, "year", ""):
                item.year = meta["year"]
            url = meta.get("poster", "") or meta.get("backdrop", "")
            if url:
                on_done(item, url)
            else:
                _fallback()

        def _work() -> None:
            try:
                self.metadata.resolve_async(section, name, year, _done, group=group)
            except Exception:
                logger.debug("poster resolve failed for %s", name, exc_info=True)
                _fallback()

        # Kept off the caller's thread: resolve_async hits SQLite (and may call
        # back synchronously) before queueing the network lookup.
        self.artwork.submit_task(_work)

    def epg_now_next(self, tvg_id: str) -> Dict[str, Any]:
        if not self._epg_reads_ready():
            return {"now": "", "next": ""}
        return self.epg.now_next(tvg_id)

    # -- EPG channel-id resolution -------------------------------------------
    def _epg_name_map(self) -> Dict[str, str]:
        """normalized display name -> guide channel id (rebuilt per guide save)."""
        v = self.epg.channels_version
        if self._epg_map_version != v:
            from .epg_match import GuideIndex
            # Primaries first, then every other name guides give a channel:
            # a primary name keeps winning a key it always won (same rows,
            # same order as before the other names were stored).
            guide = GuideIndex(self.cache.epg_channel_names())
            self._epg_guide = guide
            self._epg_map = {key: ids[0] for key, ids in guide.by_key.items()}
            self._epg_map_version = v
            self._epg_id_cache.clear()
        return self._epg_map

    def _epg_guide_index(self) -> Any:
        """The :class:`iptv.epg_match.GuideIndex` for the loaded guides."""
        self._epg_name_map()
        return self._epg_guide

    def _epg_reads_ready(self) -> bool:
        """False only during the one-time background build of the guide index
        on a database predating it (cache._build_epg_index_async). Reads made
        before it lands would be full table scans — 65 ms per query on a real
        278k-programme guide, times two per visible tile on the GUI thread —
        so callers get "no guide data" instead for those few seconds."""
        return bool(getattr(self.cache, "epg_index_ready", True))

    def epg_channel_id(self, tvg_id: str, name: str = "", item: Any = None) -> str:
        """Resolve a playlist channel to a guide channel id.

        A manual mapping on ``item`` (``item.epg_channel``, set by
        :meth:`set_epg_override`) wins when the guide carries it. Then the
        tvg-id wins when the guide actually carries it; otherwise the
        channel name is normalized (country prefixes, quality tags and
        decorations stripped — the same matcher as channel logos) and
        matched against the guide's own display names, so playlists without
        usable tvg-ids still get EPG; a name that matches no guide channel
        exactly gets the unambiguous tiers of :mod:`iptv.epg_match`.
        Results without a manual mapping are memoized; '' means no match.
        """
        manual = str(getattr(item, "epg_channel", "") or "") if item is not None else ""
        key = tvg_id or name
        if not manual:
            if not key:
                return ""
            # The memo is only trusted while it belongs to the current guide:
            # consulted first, it kept a channel's old answer after a guide
            # update until an unrelated miss happened to clear it.
            if self._epg_map_version == self.epg.channels_version:
                cached = self._epg_id_cache.get(key)
                if cached is not None:
                    return cached
        if not self._epg_reads_ready():
            return ""  # deliberately not memoized — re-resolved once indexed
        cid, _how = self._epg_resolve(tvg_id, name, item)
        if not manual:
            # The memo is keyed by tvg-id/name and shared between every copy
            # of a channel — a manual mapping on one copy must never leak
            # into it, so a mapped channel is resolved on every call.
            self._epg_id_cache[key] = cid
        return cid

    def _epg_resolve(self, tvg_id: str, name: str, item: Any = None) -> tuple:
        """(guide channel id, how it was found) — the order epg_channel_id
        documents. ``how`` is 'manual' | 'id' | 'exact' | 'prefix' | 'name'
        | '' (no guide channel)."""
        from . import epg_match
        manual = str(getattr(item, "epg_channel", "") or "") if item is not None else ""
        if manual and self.cache.epg_has_channel(manual):
            return manual, epg_match.METHOD_MANUAL
        if tvg_id and self.cache.epg_has_channel(tvg_id):
            return tvg_id, epg_match.METHOD_ID
        if name:
            return self._epg_guide_index().resolve(name)
        return "", ""

    def epg_match_method(self, item: Any) -> str:
        """How ``item``'s guide channel is found — see :meth:`_epg_resolve`
        ('' until the guide index is ready or when nothing matches)."""
        if item is None or not self._epg_reads_ready():
            return ""
        return self._epg_resolve(getattr(item, "tvg_id", ""), getattr(item, "name", ""),
                                 item)[1]

    def epg_now_next_for(self, tvg_id: str, name: str = "",
                         item: Any = None) -> Dict[str, Any]:
        """now/next for a channel, resolving tvg-id or falling back to name."""
        cid = self.epg_channel_id(tvg_id, name, item)
        if not cid:
            return {"now": "", "next": ""}
        return self.cache.epg_now_next(cid)

    def epg_guide_for(self, tvg_id: str, name: str = "", hours: int = 24,
                      limit: int = 30, item: Any = None) -> Dict[str, Any]:
        """Now/next + the next ``hours`` of programmes — the detail-panel guide."""
        cid = self.epg_channel_id(tvg_id, name, item)
        if not cid:
            return {"channel_id": "",
                    "now_next": {"now": "", "next": ""}, "programmes": []}
        now = time.time()
        return {
            "channel_id": cid,
            "now_next": self.cache.epg_now_next(cid, now),
            "programmes": self.cache.epg_programmes(cid, now, now + hours * 3600, limit),
        }

    # -- guide mapping (manual + the Guide Mapping page) ----------------------
    def set_epg_override(self, item: Any, channel_id: str) -> None:
        """Map a channel to a guide channel by hand. Stored with the entry's
        other user overrides (survives refreshes and cache clears — never
        written into the playlist cache, which stays parse-time state)."""
        self.set_entry_override(item, {"epg_channel_id": str(channel_id or "")})

    def clear_epg_override(self, item: Any) -> None:
        """Drop only the manual guide mapping; a poster, a logo or a
        translation the same entry may have stays."""
        item = self._live_entry(item)
        self._clear_override_key(item, "epg_channel_id")
        item.epg_channel = ""

    def _clear_override_key(self, item: Any, key: str) -> None:
        """Drop one key of an entry's override; the rest of it stays and is
        re-applied as it was."""
        item = self._live_entry(item)
        sid = self.source_id_of(item)
        iid = getattr(item, "id", "")
        merged = dict(self.cache.get_override(sid, iid) or {}) if sid and iid else {}
        merged.pop(key, None)
        if sid and iid:
            if merged:
                self.cache.add_override(sid, iid, merged)
            else:
                self.cache.remove_override(sid, iid)
        if merged:
            self._apply_override_payload(item, merged)

    def set_logo_override(self, item: Any, url: str) -> None:
        """Give a channel the logo the user chose (a picture address). It
        wins over the playlist's logo and over the logos the grid resolves
        by name, and survives refreshes like every user override. An empty
        address takes the choice back."""
        url = str(url or "").strip()
        if url:
            self.set_entry_override(item, {"logo": url})
        else:
            self.clear_logo_override(item)

    def clear_logo_override(self, item: Any) -> None:
        """Back to the playlist's own logo (the grid may then resolve one
        by name again)."""
        item = self._live_entry(item)
        self._clear_override_key(item, "logo")
        self._drop_logo_override(item)

    @staticmethod
    def _drop_logo_override(item: Any) -> None:
        if getattr(item, "logo_override", ""):
            item.logo = getattr(item, "_logo_before_override", "") or ""
        item.logo_override = ""
        if hasattr(item, "_logo_before_override"):
            del item._logo_before_override

    def epg_guide_name(self, channel_id: str) -> str:
        """The name the guide lists a channel under ('' when unknown)."""
        if not channel_id:
            return ""
        return self._epg_guide_index().names.get(channel_id, "")

    def epg_guide_has(self, channel_id: str) -> bool:
        """True when a loaded guide declares this channel (its directory,
        not its listings — a channel may be listed with nothing on yet)."""
        return bool(channel_id) and self._epg_guide_index().has(channel_id)

    def epg_candidates(self, name: str, limit: int = 8) -> List[tuple]:
        """Guide channels plausibly meant by ``name``: (channel id, name)."""
        return self._epg_guide_index().candidates(name, limit)

    def epg_guide_search(self, query: str, limit: int = 50) -> List[tuple]:
        """Guide channels whose name contains every word of ``query``."""
        return self._epg_guide_index().search(query, limit)

    def epg_channel_report(self, pl: Playlist) -> List[tuple]:
        """``(channel, guide channel id, how)`` for every live channel of a
        playlist — what the Guide Mapping page lists. Runs where the caller
        runs it (a worker thread: one indexed guide lookup per channel)."""
        with _LoadPriorityGuard():
            out = []
            for it in pl.channels:
                cid, how = self._epg_resolve(getattr(it, "tvg_id", ""),
                                             getattr(it, "name", ""), it)
                out.append((it, cid, how))
            return out

    def epg_channel_report_async(self, source_id: str,
                                 on_done: Callable[[List[tuple]], None]) -> bool:
        """Build :meth:`epg_channel_report` off the GUI thread; ``False``
        when the source has no loaded playlist to report on."""
        pl = self.playlist_for(source_id)
        if pl is None:
            return False

        def _worker() -> None:
            try:
                rows = self.epg_channel_report(pl)
            except Exception:
                logger.exception("guide mapping report failed")
                rows = []
            on_done(rows)

        threading.Thread(target=_worker, daemon=True,
                         name="iptv-epg-report").start()
        return True

    def maybe_refresh_epg(self, max_age_hours: float = 6.0) -> None:
        """Re-fetch stale guides: every loaded playlist's url_tvg + the global URL.

        Guides otherwise only refresh with the playlist — a stale guide shows
        yesterday's programmes forever."""
        if not self.enable_epg:
            return
        urls = {self.epg_url} if self.epg_url else set()
        with self._lock:
            urls |= {pl.url_tvg for pl in self._playlists.values() if pl.url_tvg}
        cutoff = time.time() - max_age_hours * 3600
        for url in sorted(urls):
            age = self.cache.epg_age(url)
            if age is None or age < cutoff:
                self.epg.update_async(url)

    # -- stream and source health (iptv.health) ------------------------------
    # One check never looks at more entries than this, whatever the limits say.
    STREAM_CHECK_MAX_ITEMS = 100_000
    AGENT_CHECK_COOLDOWN = 60.0    # s between two checks the AGENT asked for (they use the provider's quota)

    def _ensure_stream_health_loaded(self) -> None:
        """Caller holds ``self._lock``."""
        if self._stream_health_loaded:
            return
        self._stream_health_loaded = True
        try:
            for r in self.cache.load_stream_health():
                self._stream_health.setdefault(r["source_id"], {})[r["item_id"]] = {
                    "status": r["status"], "http": r["http"],
                    "latency_ms": r["latency_ms"], "detail": r["detail"],
                    "checked_at": r["checked_at"]}
        except Exception:
            logger.exception("stream health cache could not be read")

    def item_health(self, item: Any) -> Optional[Dict[str, Any]]:
        """The last verdict for one entry, or None.

        Called for every tile and row on the GUI thread: two dict lookups
        once the verdicts are loaded — no database read per row."""
        iid = getattr(item, "id", "") or ""
        if not iid:
            return None
        with self._lock:
            self._ensure_stream_health_loaded()
            return self._stream_health.get(self.source_id_of(item), {}).get(iid)

    def stream_health(self, source_id: str) -> Dict[str, Dict[str, Any]]:
        """item id -> last verdict, for one source."""
        with self._lock:
            self._ensure_stream_health_loaded()
            return dict(self._stream_health.get(source_id, {}))

    def stream_health_summary(self, source_id: str) -> Dict[str, Any]:
        """Counts by status, how many entries were checked and when the
        latest check of the source was."""
        with self._lock:
            self._ensure_stream_health_loaded()
            rows = self._stream_health.get(source_id, {})
            counts: Dict[str, int] = {}
            last = 0.0
            for row in rows.values():
                counts[row["status"]] = counts.get(row["status"], 0) + 1
                last = max(last, row.get("checked_at") or 0.0)
        return {"counts": counts, "checked": len(rows), "last_checked": last or None}

    def clear_stream_health(self, source_id: Optional[str] = None) -> int:
        """Forget the verdicts of one source, or of every source."""
        with self._lock:
            self._ensure_stream_health_loaded()
            if source_id is None:
                self._stream_health = {}
            else:
                self._stream_health.pop(source_id, None)
        try:
            return self.cache.clear_stream_health(source_id)
        except Exception:
            logger.exception("stream health clear failed")
            return 0

    def account_status(self, source_id: str) -> Optional[Dict[str, str]]:
        """The Xtream account facts of the last load (expiry, status,
        connections) — None for other kinds and until the source loaded."""
        with self._lock:
            acct = self._accounts.get(source_id)
            return dict(acct) if acct else None

    def check_streams_async(
        self,
        source_id: str,
        live_limit: int = 100,
        vod_limit: int = 20,
        deep: bool = False,
        only_problems: bool = False,
        on_result: Optional[Callable[[Any, "health.Verdict"], None]] = None,
        on_done: Optional[Callable[[Dict[str, Any]], None]] = None,
        allow_private: Optional[bool] = None,
        by_agent: bool = False,
    ) -> bool:
        """Check a sample of a loaded source's streams, off-thread.

        ``on_result(item, verdict)`` fires per entry and ``on_done(summary)``
        once at the end, both on worker threads — the GUI marshals. One
        check runs at a time. Returns False (and starts nothing) when a
        check is running, the source is not loaded or is switched off; when
        there is nothing to check ``on_done`` still reports a total of 0.

        Only what the Play tab LISTS is checked (the hide patterns hold).
        ``allow_private`` False never follows a link into the user's network
        (the agent's runs: they can be triggered by text the agent read);
        None keeps the rule of the playlist's own origin. ``by_agent`` runs
        have a cooldown between them."""
        with self._lock:
            if by_agent and time.time() - self._agent_check_at < self.AGENT_CHECK_COOLDOWN:
                return False
            if self._health_cancel is not None:
                return False
            source = next((s for s in self.sources if s.id == source_id and s.enabled), None)
            pl = self._playlists.get(source_id)
            if source is None or pl is None:
                return False
            self._ensure_stream_health_loaded()
            known = self._stream_health.get(source_id, {})
            live_items = self.items_for(SECTION_LIVE, source_id=source_id)
            vod_items = self.items_for(SECTION_MOVIES, source_id=source_id)
            if only_problems:
                chosen = [i for i in live_items + vod_items
                          if (known.get(i.id) or {}).get("status") in health.PROBLEM_STATUSES]
            else:
                # The same sample all day: a re-run covers the same entries.
                day = f"{source_id}:{int(time.time()) // 86400}"
                chosen = (health.sample_items(
                              live_items, max(0, int(live_limit)), day + ":live")
                          + health.sample_items(
                              vod_items, max(0, int(vod_limit)), day + ":vod"))
            chosen = chosen[:self.STREAM_CHECK_MAX_ITEMS]
            if by_agent:
                self._agent_check_at = time.time()
            cancel = threading.Event()
            self._health_cancel = cancel
            total = len(chosen)
            state: Dict[str, Any] = {"done": 0, "rows": [], "counts": {}, "unchecked": 0}

        def _summary() -> Dict[str, Any]:
            with self._lock:
                return {"source_id": source_id, "total": total,
                        "counts": dict(state["counts"]),
                        "unchecked": state["unchecked"],
                        "cancelled": cancel.is_set()}

        def _flush() -> None:
            with self._lock:
                rows, state["rows"] = state["rows"], []
            if rows:
                try:
                    self.cache.save_stream_health(rows)
                except Exception:
                    logger.exception("stream health save failed")

        def _counted(item: Any, verdict: Optional["health.Verdict"]) -> None:
            """Record one entry's answer (None = not checked, the check was
            cancelled) and finish the run when it was the last."""
            now = time.time()
            with self._lock:
                if verdict is None:
                    state["unchecked"] += 1
                else:
                    self._stream_health.setdefault(source_id, {})[item.id] = {
                        "status": verdict.status, "http": verdict.http,
                        "latency_ms": verdict.latency_ms, "detail": verdict.detail,
                        "checked_at": now}
                    state["counts"][verdict.status] = state["counts"].get(verdict.status, 0) + 1
                    state["rows"].append((source_id, item.id, verdict.status, verdict.http,
                                          verdict.latency_ms, verdict.detail, now))
                done = state["done"] + 1
                state["done"] = done
            if verdict is not None and on_result:
                try:
                    on_result(item, verdict)
                except Exception:
                    logger.exception("stream check on_result raised")
            if done % 25 == 0:
                _flush()
            if done >= total:
                _flush()
                summary = _summary()
                with self._lock:
                    self._health_cancel = None
                if on_done:
                    try:
                        on_done(summary)
                    except Exception:
                        logger.exception("stream check on_done raised")

        def _one(item: Any) -> None:
            verdict: Optional["health.Verdict"] = None
            try:
                if not cancel.is_set():
                    verdict = health.check_item(item, source, deep=deep,
                                                allow_private=allow_private,
                                                is_cancelled=cancel.is_set)
            except Exception:
                logger.exception("stream check raised")
                verdict = health.Verdict(health.SKIPPED, detail="check failed")
            # A check cut short says nothing about the entry: the verdict it
            # had before stays.
            if verdict is not None and verdict.status == health.SKIPPED \
                    and verdict.detail == "cancelled":
                verdict = None
            _counted(item, verdict)

        if not total:
            with self._lock:
                self._health_cancel = None
            if on_done:
                on_done(_summary())
            return False
        for item in chosen:
            self._health_pool.submit(_one, item)
        return True

    def cancel_stream_check(self) -> None:
        """Stop the running check: queued entries are left as they were and
        the two or three in flight end at their own timeouts."""
        with self._lock:
            ev = self._health_cancel
        if ev is not None:
            ev.set()

    def stream_check_running(self) -> bool:
        with self._lock:
            return self._health_cancel is not None

    def agent_check_blocked(self) -> bool:
        """Whether a check the AGENT asked for ran too recently for another."""
        with self._lock:
            return time.time() - self._agent_check_at < self.AGENT_CHECK_COOLDOWN

    def host_report_async(self, source_id: str,
                          on_done: Optional[Callable[[Dict[str, Any]], None]] = None) -> bool:
        """Connect times to the server a source is fetched from, off-thread.
        ``on_done(report)`` on a worker thread; False when there is no such
        server (a file or a folder) or no such source."""
        with self._lock:
            source = next((s for s in self.sources if s.id == source_id), None)
        url = health.source_server_url(source) if source is not None else ""
        if not url:
            return False

        def _work() -> None:
            try:
                report = health.host_report(url)
            except Exception:
                logger.exception("host report failed")
                report = health.HostReport()
            if on_done:
                try:
                    on_done(report.as_dict())
                except Exception:
                    logger.exception("host report on_done raised")

        threading.Thread(target=_work, daemon=True, name="iptv-host-report").start()
        return True

    # -- lifecycle -----------------------------------------------------------
    def shutdown(self) -> None:
        for ev in list(self._cancel_flags.values()):
            ev.set()
        self.cancel_stream_check()
        try:
            self._health_pool.shutdown()
        except Exception:
            pass
        try:
            self.artwork.shutdown()
        except Exception:
            pass
        try:
            self.metadata.shutdown()
        except Exception:
            pass
        if self.framegrab:
            try:
                self.framegrab.shutdown()
            except Exception:
                pass
        try:
            self.cache.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# (de)serialization helpers for the SQLite playlist cache
# ---------------------------------------------------------------------------


def _playlist_signature(pl: Playlist) -> str:
    """Content identity for a playlist: sha1 over EVERYTHING a load can bring.

    Every item's full content — the dataclass repr, i.e. all fields: names,
    urls, logos, groups, extras, a series' episodes — in list order (so a
    moved section or a changed order counts too), then the categories and
    url_tvg. Computed on worker threads only (the load path).

    It gates three skips — the cache re-save, the grid rebuild and keeping
    the live copy on a refresh — so it has to change whenever ANYTHING the
    user can see changed. Its first version hashed only the entry ids: ids
    derive from name+url (M3U) or the server's own id (Xtream), so a
    per-source Content override on a loaded source, a provider changing a
    logo or group-title, and a series gaining an episode all looked
    "unchanged" and were silently dropped (post-release review of 9.9,
    2026-12-12). Cost, measured on the largest real source (78k entries):
    0.35 s of worker time where the id hash took 0.02 s, with the GUI
    thread's worst lateness still under 5 ms — pure-Python work under the
    1 ms switch interval. Do not "optimize" it back to a subset of fields.
    """
    h = hashlib.sha1()
    h.update((pl.url_tvg or "").encode("utf-8", "replace"))
    h.update(b"\x00")
    update = h.update
    for items in (pl.channels, pl.movies, pl.series, pl.categories):
        for item in items:
            update(repr(item).encode("utf-8", "replace"))
            update(b"\x00")
    return h.hexdigest()[:16]


def _entry_ids(pl: Any) -> Dict[str, frozenset]:
    """What a playlist holds — to tell a partial load that LOST something
    from one that only adds: every ENTRY id, pooled across the sections
    (the section is a classification — the Content setting and the
    provider's group names decide it — so an entry that only moved must not
    read as lost), and the episodes by their place in the series (series
    id, season, number)."""
    series = list(getattr(pl, "series", None) or [])
    held: Dict[str, frozenset] = {
        "entries": frozenset(
            e.id for field in ("channels", "movies", "series")
            for e in getattr(pl, field, None) or ()),
    }
    held["episodes"] = frozenset(
        (s.id, e.season, e.episode) for s in series
        for e in (getattr(s, "episodes", None) or ()))
    return held


def _keeps_everything(held: Dict[str, frozenset], before: Dict[str, frozenset]) -> bool:
    """True when nothing of ``before`` is missing from ``held``."""
    return all(before[key] <= held[key] for key in before)


def _playlist_to_cache(pl: Playlist) -> Dict[str, Any]:
    import dataclasses

    def _asdict_list(items):
        return [dataclasses.asdict(i) for i in items]

    return {
        "channels": _asdict_list(pl.channels),
        "movies": _asdict_list(pl.movies),
        "series": _asdict_list(pl.series),
        "categories": _asdict_list(pl.categories),
        "url_tvg": pl.url_tvg,
    }


def _playlist_from_cache(source_id: str, data: Dict[str, Any]) -> Playlist:
    pl = Playlist(source_id=source_id, url_tvg=data.get("url_tvg", ""))
    for c in data.get("channels", []):
        pl.channels.append(Channel(**_filter_fields(Channel, c)))
    for m in data.get("movies", []):
        pl.movies.append(Movie(**_filter_fields(Movie, m)))
    # Migration (post-3.5.3): cached playlists from before the JAV-split
    # removal carry synthetic "<group> JAV" folders — merge them back into
    # the base group so all adult content shares one folder structure.
    for m in pl.movies:
        if m.group and m.group.lower().endswith(" jav") and len(m.group) > 4:
            m.group = m.group[:-4].rstrip()
    for s in data.get("series", []):
        eps = s.pop("episodes", [])
        series = Series(**_filter_fields(Series, s))
        from .models import Episode
        for e in eps:
            series.episodes.append(Episode(**_filter_fields(Episode, e)))
        pl.series.append(series)
    for cat in data.get("categories", []):
        pl.categories.append(Category(**cat))
    # Playlists cached before years were populated get them backfilled from
    # names here — no cache invalidation needed for the upgrade.
    classify.populate_years(pl)
    _rebuild_categories(pl)
    return pl


def _filter_fields(cls, data: Dict[str, Any]) -> Dict[str, Any]:
    """Keep only keys that are valid fields of ``cls``."""
    import dataclasses

    fields = {f.name for f in dataclasses.fields(cls)}
    return {k: v for k, v in data.items() if k in fields}


def _year_counts_to_categories(counts: Dict[str, int], section: str) -> List[Category]:
    """Year -> count map as Category rows, newest first, "Others" trailing.

    4-digit years sort lexically, so a plain reverse sort is numeric order."""
    years = sorted((y for y in counts if y != YEAR_OTHERS), reverse=True)
    cats = [Category(name=y, section=section, count=counts[y]) for y in years]
    if YEAR_OTHERS in counts:
        cats.append(Category(name=YEAR_OTHERS, section=section,
                             count=counts[YEAR_OTHERS]))
    return cats


def _rebuild_categories(pl: Playlist) -> None:
    """Recompute the Category list (with counts) from the classified items.

    Hierarchical groups synthesize their ANCESTOR categories ("A|B|C" also
    creates "A" and "A|B"), each with SUBTREE counts — so every folder level
    appears in the sidebar and its count matches what clicking it shows
    (items_for's subtree match)."""
    cats: Dict[tuple, Category] = {}
    for section, items in (
        (SECTION_LIVE, pl.channels),
        (SECTION_MOVIES, pl.movies),
        (SECTION_SERIES, pl.series),
    ):
        for it in items:
            for name in _group_path_parts(it.group or "Uncategorized"):
                key = (section, name)
                c = cats.get(key)
                if c is None:
                    c = Category(name=name, section=section)
                    cats[key] = c
                c.count += 1
    pl.categories = list(cats.values())


# -- view rules (iptv.visibility) ----------------------------------------------
_NO_RULES = visibility.HideRules()


def entry_in(pl: Optional[Playlist], item: Any) -> Optional[Any]:
    """The entry with ``item``'s id in ``pl`` — live, a film or a series —
    or None when ``pl`` (or no playlist at all) no longer has it. An episode
    has no id and comes back as it is."""
    if item is None:
        return None
    iid = getattr(item, "id", "")
    if not iid:
        return item
    if pl is None:
        return None
    for entries in (pl.channels, pl.movies, pl.series):
        for entry in entries:
            if getattr(entry, "id", "") == iid:
                return entry
    return None


class _PlaylistView:
    """What the view rules make of ONE loaded playlist: the entries its
    source's hide patterns remove, the folder tree that remains (with its
    counts) and the order of each section. Built once per playlist object
    and rule change (``IPTVManager._view_of``); never written into the
    playlist, so the cache, its signature, favorites and history keep every
    entry."""

    __slots__ = ("playlist", "stamp", "sizes", "hidden", "managed", "cats",
                 "order", "position", "counts")

    def __init__(self, pl: Playlist, rules: "visibility.HideRules",
                 sort: str, stamp: int) -> None:
        self.playlist = pl
        self.stamp = stamp
        sections = {
            SECTION_LIVE: pl.channels,
            SECTION_MOVIES: pl.movies,
            SECTION_SERIES: pl.series,
        }
        self.sizes = tuple(len(items) for items in sections.values())
        if rules.active:
            self.hidden = frozenset(
                getattr(i, "id", "") for items in sections.values()
                for i in items if rules.hides(i))
        else:
            self.hidden = frozenset()
        # While no rule touches the playlist, the tab gets the playlist's own
        # lists exactly as before; otherwise copies of ours (sorted, filtered).
        self.managed = bool(self.hidden) or bool(sort)
        self.cats = _visible_categories(sections, self.hidden) if self.hidden else {}
        self.order: Dict[str, List[Any]] = {}
        self.position: Dict[str, Dict[str, int]] = {}
        self.counts: Dict[str, int] = {}
        for section, items in sections.items():
            if self.hidden:
                items = [i for i in items if getattr(i, "id", "") not in self.hidden]
            ordered = visibility.sort_items(items, sort, section) if sort else items
            self.order[section] = ordered
            self.position[section] = (
                {getattr(i, "id", ""): n for n, i in enumerate(ordered)} if sort else {})
            self.counts[section] = len(ordered)

    def ordered(self, section: str) -> List[Any]:
        """The section as the tab lists it."""
        items = self.order.get(section, [])
        return list(items) if self.managed else items


def _visible_categories(sections: Dict[str, List[Any]],
                        hidden: frozenset) -> Dict[str, List[Category]]:
    """:func:`_rebuild_categories` over what the hide patterns leave: the
    same folder names in the same order with SUBTREE counts — minus the
    folders the patterns empty. Grouped by section; ``pl.categories`` is
    not touched."""
    cats: Dict[tuple, Category] = {}
    for section, items in sections.items():
        for it in items:
            if getattr(it, "id", "") in hidden:
                continue
            for name in _group_path_parts(it.group or "Uncategorized"):
                c = cats.get((section, name))
                if c is None:
                    c = Category(name=name, section=section)
                    cats[(section, name)] = c
                c.count += 1
    out: Dict[str, List[Category]] = {}
    for (section, _name), c in cats.items():
        out.setdefault(section, []).append(c)
    return out


# Group hierarchies: provider group-titles ("VOD|Movies|Action") and local
# disk paths ("MOVIES\Comedy" — local_folder joins with os.sep). A tree click
# on a parent must show everything beneath it, so category matching is
# SUBTREE-based everywhere (items_for, counts, year buckets). A separator
# must follow the prefix: "MOVIES" never matches "MOVIES 2". ":" is
# deliberately NOT a separator (providers use it as punctuation).
_GROUP_SEPARATORS = ("|", "/", "\\", ">")


def _group_at_or_under(group: str, category: str) -> bool:
    """True when ``group`` IS ``category`` or a descendant of it."""
    if group == category:
        return True
    return (len(group) > len(category)
            and group.startswith(category)
            and group[len(category)] in _GROUP_SEPARATORS)


def _group_path_parts(group: str) -> List[str]:
    """"A|B|C" -> ["A", "A|B", "A|B|C"] — ancestors first, deduped.

    Empty heads (leading/doubled separators) are skipped."""
    parts: List[str] = []
    for idx, ch in enumerate(group):
        if ch in _GROUP_SEPARATORS:
            head = group[:idx]
            if head and head not in parts:
                parts.append(head)
    if group and group not in parts:
        parts.append(group)
    return parts
