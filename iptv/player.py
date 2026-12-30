"""Embedded media player backends.

A small abstraction (:class:`PlayerBackend`) so the playback engine can be
swapped. Two implementations:

- :class:`MpvBackend` — libmpv via ``python-mpv``, rendered into a Qt widget
  using mpv's ``wid`` embedding. Preferred for rendering quality and low
  overhead. Hardware decoding defaults to ``auto-safe`` with a software
  fallback.
- :class:`LibVLCBackend` — libVLC via ``python-vlc``, the documented fallback.

The mpv DLL (``mpv-2.dll`` / ``libmpv-2.dll``) and the FFmpeg libraries it
depends on are *bundled* in the app folder by the installer (see
``packaging/app.spec``). At runtime we prepend the bundled ``mpv`` directory
to ``PATH`` before importing ``mpv`` so the binding finds the DLL on a clean
machine with no external installs.

All backends emit state changes through Qt signals defined on the host widget
(:class:`PlayerWidget` in :mod:`gui.iptv_tab`) via callbacks; the backends
themselves are Qt-light so they can be unit-tested without a display.
"""
from __future__ import annotations

import ctypes
import ctypes.util
import glob
import logging
import math
import os
import sys
from typing import Any, Callable, Dict, List, Optional

from .health import DEFAULT_USER_AGENT

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Bundled player-library discovery
# ---------------------------------------------------------------------------

def _bundled_dll_dir() -> str:
    """Return the directory that ships mpv + ffmpeg DLLs, or '' if not found."""
    candidates = []
    if hasattr(sys, "_MEIPASS"):
        candidates.append(os.path.join(sys._MEIPASS, "mpv"))
    here = os.path.dirname(os.path.abspath(__file__))
    candidates.append(os.path.join(here, "..", "packaging", "mpv"))
    candidates.append(os.path.join(here, "..", "mpv"))
    for c in candidates:
        if c and os.path.isdir(c):
            return os.path.abspath(c)
    return ""


def ensure_mpv_dll_on_path() -> None:
    """Prepend the bundled mpv/ffmpeg DLL directory to PATH (idempotent)."""
    d = _bundled_dll_dir()
    if d and d not in os.environ.get("PATH", ""):
        os.environ["PATH"] = d + os.pathsep + os.environ.get("PATH", "")
    if os.name == "posix":
        _ensure_bundled_so_findable()


# ---------------------------------------------------------------------------
# Linux: bundled .so loading
# ---------------------------------------------------------------------------

_orig_find_library = None


def _bundled_so_base() -> str:
    """Directory holding the AppImage-bundled player libraries, or ''.

    The Linux workflow drops libmpv.so.2 + its dependency closure (each
    rpath-patched to $ORIGIN) into ``_internal/mpvlibs`` — ``sys._MEIPASS``
    is the onedir ``_internal`` when frozen."""
    base = getattr(sys, "_MEIPASS", "")
    if base and glob.glob(os.path.join(base, "mpvlibs", "libmpv.so*")):
        return os.path.join(base, "mpvlibs")
    return ""


def _ensure_bundled_so_findable() -> None:
    """Make ctypes' find_library resolve AppImage-bundled player libraries.

    python-mpv loads libmpv via ``ctypes.util.find_library('mpv')``, which
    on Linux consults the ldconfig cache and gcc — neither knows about
    libraries inside an AppImage, so the import would fail on a clean
    machine even though libmpv.so.2 sits right there in _internal. We wrap
    find_library to return the bundled file's ABSOLUTE path for the player
    libraries (an absolute path short-circuits the search entirely);
    everything else falls through to the original lookup. Also preload the
    library with RTLD_GLOBAL so a later CDLL by SONAME reuses it."""
    global _orig_find_library
    if sys.platform == "darwin" or not hasattr(ctypes.util, "find_library"):
        return
    base = _bundled_so_base()
    if not base:
        return
    if _orig_find_library is None:
        _orig_find_library = ctypes.util.find_library

    def _find_with_bundle(name: str):
        try:
            if name:
                # Shortest basename wins: libmpv.so.2 (the SONAME) sorts
                # before libmpv.so.2.0.0 in the same glob.
                hits = sorted(glob.glob(os.path.join(base, f"lib{name}.so*")),
                              key=lambda p: len(os.path.basename(p)))
                if hits:
                    return hits[0]
        except Exception:
            pass
        return _orig_find_library(name)

    ctypes.util.find_library = _find_with_bundle
    # Preload so python-mpv's CDLL(soname) hits the already-mapped object
    # even if its own lookup path differs.
    try:
        sofile = _find_with_bundle("mpv")
        if sofile:
            ctypes.CDLL(sofile, mode=ctypes.RTLD_GLOBAL)
    except OSError as exc:
        logger.warning("bundled libmpv preload failed: %s", exc)


# ---------------------------------------------------------------------------
# Backend interface
# ---------------------------------------------------------------------------

class PlayerBackend:
    """Abstract playback backend."""

    name = "base"
    # True when the backend relies on the tab to hold playback paused until
    # the startup buffer is full (poll demuxer-cache-duration, then resume).
    # VLC buffers natively via network-caching and must stay False.
    waits_for_cache = False

    def __init__(self, parent_widget: Any) -> None:
        self.parent = parent_widget
        # Callbacks set by the host widget:
        self.on_state: Optional[Callable[[str], None]] = None  # "playing"|"paused"|"stopped"|"error"
        self.on_position: Optional[Callable[[float, float], None]] = None  # (pos, duration) seconds
        self.on_buffer: Optional[Callable[[float], None]] = None  # 0..1
        self.on_meta: Optional[Callable[[dict], None]] = None
        self.on_tracks: Optional[Callable[[List[dict]], None]] = None
        self.on_error: Optional[Callable[[str], None]] = None

    # lifecycle
    def create(self) -> bool:
        raise NotImplementedError
    def destroy(self) -> None:
        raise NotImplementedError

    # transport
    def play(self, url: str, headers: Optional[dict] = None) -> None:
        raise NotImplementedError
    def pause(self) -> None:
        raise NotImplementedError
    def resume(self) -> None:
        raise NotImplementedError
    def stop(self) -> None:
        raise NotImplementedError
    def seek(self, seconds: float) -> None:
        raise NotImplementedError
    def seek_by(self, delta: float) -> None:
        """Relative seek in seconds (negative = rewind)."""
        raise NotImplementedError

    # settings
    def set_volume(self, pct: int) -> None:
        raise NotImplementedError
    def set_mute(self, muted: bool) -> None:
        raise NotImplementedError
    def set_loop_file(self, enabled: bool) -> None:
        """Loop the current file forever (mini-player logo loop). Native on
        mpv (loop-file=inf); backends without native looping should no-op and
        let the caller's end-of-file restart fallback handle it."""
        return
    def set_hwdec(self, mode: str) -> None:
        raise NotImplementedError
    def set_cache(self, seconds: int, max_bytes: Optional[int] = None) -> None:
        raise NotImplementedError
    def set_cache_pause_wait(self, seconds: int) -> None:
        """Configure startup/underrun buffering: wait until this many seconds
        are buffered before playback starts, and keep at least this much
        buffered while playing. ``0`` restores the backend default."""
        pass
    def set_live_pause_buffer(self, seconds: int) -> None:
        """Configure a bounded in-memory live pause/rewind buffer if supported.

        This is deliberately not called durable timeshift: it disappears when
        playback stops and actual retained time varies with stream bitrate.
        """
        pass
    def set_aspect(self, mode: str) -> None:
        raise NotImplementedError
    def set_deinterlace(self, on: bool) -> None:
        raise NotImplementedError
    def set_overscan(self, pct: float) -> None:
        raise NotImplementedError
    def set_audio_delay(self, seconds: float) -> None:
        """Shift audio timing relative to video (seconds).

        Positive values delay the audio (play it later), negative values play
        it earlier. Used to compensate for video-path latency such as SVP 4
        motion interpolation, which renders frames behind the audio clock."""
        pass
    def audio_delay(self) -> float:
        """Current audio delay in seconds (0.0 if unsupported/unknown)."""
        return 0.0
    def set_interpolation(self, on: bool) -> None:
        pass
    def set_smooth_video(self, on: bool) -> None:
        """Enable display-locked presentation (files) or plain audio-clock
        sync (live streams)."""
        pass

    # tracks
    def audio_tracks(self) -> List[dict]:
        return []
    def subtitle_tracks(self) -> List[dict]:
        return []
    def set_audio_track(self, track_id: Any) -> None:
        """Select by track id; 'auto'/'no' where the backend supports them."""
        pass
    def set_subtitle_track(self, track_id: Any) -> None:
        """Select by track id; 'no'/−1 disables subtitles."""
        pass
    def current_audio_track(self) -> Any:
        return None
    def current_subtitle_track(self) -> Any:
        return None
    def cycle_audio_track(self) -> None:
        pass
    def cycle_subtitle_track(self) -> None:
        pass

    def set_playback_end(self, seconds: Optional[float]) -> None:
        """Cap playback at a position (seconds), None clears the cap.

        Used when playing a still-downloading file: the cap keeps the player
        inside the verified contiguous prefix so it never reads the zeroed /
        unverified region past the download frontier."""
        pass

    def buffer_status(self) -> Dict[str, Any]:
        """Return a snapshot of the playback startup/buffer state.

        Expected keys (all optional):
          - state: one of 'opening'/'buffering'/'playing'/'stopped'
          - percent: 0..100 cache/buffer fill, or -1 if unknown
          - time_pos: current playback position in seconds
          - paused_for_cache: True when the player is paused waiting for data
          - demuxer_cache_duration: seconds of media buffered ahead
        """
        return {}

    def add_subtitle_file(self, path: str) -> None:
        """Load an external subtitle file and select it immediately."""
        pass

    # fullscreen handled by the host widget (window), not the backend.

    @property
    def is_playing(self) -> bool:
        return False


# ---------------------------------------------------------------------------
# libmpv backend
# ---------------------------------------------------------------------------

class MpvBackend(PlayerBackend):
    """libmpv via python-mpv, embedded into a Qt widget via ``wid``."""

    name = "mpv"
    waits_for_cache = True

    def __init__(self, parent_widget: Any) -> None:
        super().__init__(parent_widget)
        self._mpv: Any = None
        self._created = False
        self._want_interpolation = False  # user setting; gated by smooth mode
        self._smooth = True               # False for live streams
        # Pause state as seen by the "pause" observer. Observers run on
        # mpv's own event thread — re-entering libmpv from inside one
        # (reading self._mpv.pause, a native mpv_get_property) races
        # backend teardown and has produced a real AV (faulthandler.log
        # 2026-11: _cache_stall -> _get_property). Read this instead.
        self._paused_state = False
        # Duration as seen by the "duration" observer — same rule: the
        # time-pos observer used to read self._mpv.duration natively on
        # EVERY position tick, the identical re-entry hazard (2026-11-09
        # review, H4). None until mpv reports a duration.
        self._duration_state: Optional[float] = None

    def _creation_kwargs(self, wid: str, vo: str) -> dict:
        """mpv.MPV constructor kwargs.

        NB: SVP cannot be driven from here. Its VapourSynth chain embeds a
        CPython runtime that will not initialize inside our own Python
        process (VSScript deadlocks), so SVP mode uses the separate
        :class:`iptv.mpv_process.MpvProcessBackend` instead."""
        return dict(
            wid=wid,
            vo=vo,
            hwdec="auto-safe",
            video_sync="display-resample",
            keep_open="always",
            input_default_bindings=True,
            input_vo_keyboard=False,
            input_cursor=False,
            osc=False,
        )

    def create(self) -> bool:
        ensure_mpv_dll_on_path()
        try:
            import mpv  # noqa: E402  (import after PATH tweak)
        except OSError as exc:
            logger.warning("libmpv unavailable: %s", exc)
            return False
        try:
            # Embed into the host widget's native window handle.
            wid = int(self.parent.winId())

            def _make(vo: str) -> Any:
                return mpv.MPV(**self._creation_kwargs(str(wid), vo))

            try:
                # gpu-next (libplacebo) is what renders Dolby Vision / HDR
                # tone mapping correctly — legacy vo=gpu plays DV P5 with
                # wrong colors (verified against Dolby's official P5 sample).
                self._mpv = _make("gpu-next")
            except Exception:
                # Ancient GPU/driver without libplacebo-capable backends:
                # fall back to the legacy vo so playback still works.
                logger.warning("vo=gpu-next failed to init; falling back to vo=gpu")
                self._mpv = _make("gpu")

            @self._mpv.property_observer("duration")
            def _dur(_name, value):
                # Mirror the observed duration into a Python attr — the
                # time-pos observer must never read it back natively
                # (same re-entry rule as _paused_state; 2026-11-09 H4).
                self._duration_state = float(value) if value is not None else None

            @self._mpv.property_observer("time-pos")
            def _pos(_name, value):
                if value is not None and self.on_position:
                    self.on_position(float(value), float(self._duration_state or 0.0))

            @self._mpv.property_observer("pause")
            def _pause(_name, value):
                self._paused_state = bool(value)
                if self.on_state:
                    self.on_state("paused" if value else "playing")

            @self._mpv.property_observer("paused-for-cache")
            def _cache_stall(_name, value):
                # Cache starvation is mid-playback buffering, not a user
                # pause. On refill, only report "playing" when the user
                # hasn't paused — the pause observer owns that state (in
                # the Python-side _paused_state; NEVER re-read the native
                # mpv property from inside this observer — see __init__).
                if self.on_state:
                    if value:
                        self.on_state("buffering")
                    elif not self._paused_state:
                        self.on_state("playing")

            @self._mpv.property_observer("eof-reached")
            def _eof(_name, value):
                if value and self.on_state:
                    self.on_state("stopped")

            @self._mpv.property_observer("track-list")
            def _tracks(_name, value):
                if value and self.on_tracks:
                    self.on_tracks(value)

            @self._mpv.event_callback("end-file")
            def _end_file(event):
                # The event is a ctypes MpvEvent struct (no .get()). Real
                # errors are signalled via data.reason == ERROR (4); normal
                # EOF and our own stop() arrive with reason EOF/STOP and must
                # not surface as errors.
                data = getattr(event, "data", None)
                reason = getattr(data, "reason", 0) if data is not None else 0
                if reason == 4 and self.on_error:  # 4 = END_FILE ERROR
                    self.on_error("Stream ended unexpectedly")

            self._created = True
            return True
        except Exception as exc:
            logger.exception("mpv create failed: %s", exc)
            self._mpv = None
            return False

    def destroy(self) -> None:
        if self._mpv is not None:
            try:
                self._mpv.terminate()
            except Exception:
                pass
            self._mpv = None
        self._created = False

    def play(self, url: str, headers: Optional[dict] = None) -> None:
        if self._mpv is None and not self.create():
            if self.on_error:
                self.on_error("Playback backend unavailable")
            return
        try:
            # These are runtime OPTIONS that survive loadfile — a UA or a
            # Referer left by the previous stream would go to the next one's
            # CDN (hotlink-protected CDNs then 403 an innocent request). So
            # every play sets all three, "nothing" included (2026-09-15 for
            # a plain stream, 2026-12-27 for one that names other headers only).
            headers = headers or {}
            # Every header goes through http-header-fields; the dedicated
            # UA/referrer options cover mpv's own requests.
            self._mpv["http-header-fields"] = [f"{k}: {v}" for k, v in headers.items() if v]
            self._mpv["user-agent"] = headers.get("User-Agent", "")
            self._mpv["referrer"] = headers.get("Referer", "")
            self._mpv.play(url)
            if self.on_state:
                self.on_state("playing")
        except Exception as exc:
            logger.warning("mpv play failed: %s", exc)
            if self.on_error:
                self.on_error(str(exc))

    def pause(self) -> None:
        if self._mpv is not None:
            self._mpv.pause = True

    def resume(self) -> None:
        if self._mpv is not None:
            self._mpv.pause = False

    def stop(self) -> None:
        if self._mpv is not None:
            try:
                self._mpv.command("stop")
            except Exception:
                pass
            if self.on_state:
                self.on_state("stopped")

    def seek(self, seconds: float) -> None:
        if self._mpv is not None:
            try:
                self._mpv.command("seek", seconds, "absolute")
            except Exception:
                pass

    def seek_by(self, delta: float) -> None:
        if self._mpv is not None:
            try:
                # mpv clamps relative seeks to [0, duration] itself.
                self._mpv.command("seek", delta, "relative")
            except Exception:
                pass

    def set_volume(self, pct: int) -> None:
        if self._mpv is not None:
            self._mpv.volume = max(0, min(100, pct))

    def set_mute(self, muted: bool) -> None:
        if self._mpv is not None:
            self._mpv.mute = bool(muted)

    def set_loop_file(self, enabled: bool) -> None:
        if self._mpv is not None:
            try:
                self._mpv.loop_file = "inf" if enabled else "no"
            except Exception:
                logger.debug("loop_file property failed", exc_info=True)

    def set_hwdec(self, mode: str) -> None:
        if self._mpv is not None:
            try:
                self._mpv.hwdec = mode or "auto-safe"
            except Exception:
                pass

    def set_cache(self, seconds: int, max_bytes: Optional[int] = None) -> None:
        """Set the forward cache target; ``max_bytes`` optionally raises the
        demuxer byte ceiling so a large ``cache-secs`` isn't byte-capped
        below it (the adaptive ramp passes it; normal calls don't)."""
        if self._mpv is not None:
            try:
                self._mpv["cache-secs"] = max(1, int(seconds))
                self._mpv["cache"] = "yes"
                if max_bytes:
                    self._mpv["demuxer-max-bytes"] = int(max_bytes)
            except Exception:
                pass

    def set_cache_pause_wait(self, seconds: int) -> None:
        """mpv's operative buffering target (see the interface docstring).

        ``cache-pause-wait`` is the amount mpv keeps buffered while playing
        AND the fill it waits for before resuming from a stall; with
        ``cache-pause-initial=yes`` the same wait applies before playback
        starts at all, so a stream begins with its buffer already full.
        ``cache-secs`` alone never does this — it only sizes the prefetch
        ceiling, and without these options mpv starts playback immediately
        and resumes from stalls after a single default second (measured on
        libmpv v0.41.0: a 25s cache-secs kept only ~1.7s buffered)."""
        if self._mpv is not None:
            try:
                secs = max(0, int(seconds or 0))
                self._mpv["cache-pause"] = "yes"
                if secs > 0:
                    self._mpv["cache-pause-initial"] = "yes"
                    self._mpv["cache-pause-wait"] = float(secs)
                else:
                    self._mpv["cache-pause-initial"] = "no"
                    self._mpv["cache-pause-wait"] = 1.0
            except Exception:
                pass

    def set_live_pause_buffer(self, seconds: int) -> None:
        """Bound mpv's volatile live rewind cache by both time target and bytes.

        ``cache-secs`` is a target rather than a hard allocation ceiling, so a
        byte ceiling is also required. One MiB per requested second gives the
        common 8-Mbit/s case the configured duration while remaining bounded;
        higher bitrate channels retain proportionally less history.
        """
        if self._mpv is not None:
            try:
                seconds = max(0, int(seconds or 0))
                # Hard memory ceiling: the time setting is an approximate
                # retention target, never permission for unbounded cache RAM.
                back_bytes = min(seconds * 1024 * 1024, 512 * 1024 * 1024)
                self._mpv["cache"] = "yes"
                self._mpv["cache-pause"] = "yes"
                if seconds:
                    self._mpv["cache-secs"] = seconds
                self._mpv["demuxer-max-back-bytes"] = back_bytes
                self._mpv["demuxer-max-bytes"] = (
                    max(16 * 1024 * 1024, back_bytes)
                    if seconds else 150 * 1024 * 1024
                )
            except Exception:
                pass

    def set_aspect(self, mode: str) -> None:
        if self._mpv is not None:
            # video-aspect was removed in modern mpv; video-aspect-override
            # replaces it ("no" = auto). Fall back for very old libmpv builds.
            value = mode if mode and mode != "auto" else "no"
            try:
                self._mpv["video-aspect-override"] = value
            except Exception:
                try:
                    self._mpv["video-aspect"] = value
                except Exception:
                    pass

    def set_deinterlace(self, on: bool) -> None:
        if self._mpv is not None:
            try:
                self._mpv["deinterlace"] = "yes" if on else "no"
            except Exception:
                pass

    def set_overscan(self, pct: float) -> None:
        """Zoom slightly so the outermost pixels land off-screen.

        Broadcast streams often carry dirty edge rows/columns (capture or
        encoding garbage, sometimes asymmetric) that show as a faint bright
        line hugging the frame edge. mpv's video-zoom is log2 of the scale
        factor; 0.5% ≈ 5px per side at 1080p — an imperceptible crop, same
        idea as TV overscan. 0 disables."""
        if self._mpv is not None:
            try:
                self._mpv.video_zoom = math.log2(1 + max(0.0, pct) / 100.0)
            except Exception:
                pass

    def set_interpolation(self, on: bool) -> None:
        """mpv "smoothmotion": blend frames so low-fps content tracks the
        display refresh. Requires video-sync=display-*, so it only takes
        effect in smooth mode (see :meth:`set_smooth_video`)."""
        self._want_interpolation = bool(on)
        self._apply_sync()

    def set_audio_delay(self, seconds: float) -> None:
        # mpv's "audio-delay": positive = audio plays later. SVP's frame
        # synthesis adds video-path latency, so a positive offset realigns
        # the audio with the delayed frames.
        if self._mpv is not None:
            try:
                self._mpv["audio-delay"] = float(seconds)
            except Exception:
                pass

    def audio_delay(self) -> float:
        if self._mpv is None:
            return 0.0
        try:
            return float(self._mpv["audio-delay"] or 0.0)
        except Exception:
            return 0.0

    def set_smooth_video(self, on: bool) -> None:
        """Frame-perfect presentation vs mpv's default audio-clock sync.

        display-resample locks video to the display refresh and resamples
        audio to match — great for files, bad for LIVE streams: their
        timestamps drift and the buffer is not seekable, so the player ends
        up stalling and restarting. Live playback therefore runs with the
        default `audio` sync and no interpolation."""
        self._smooth = bool(on)
        self._apply_sync()

    def _apply_sync(self) -> None:
        if self._mpv is None:
            return
        try:
            self._mpv["video-sync"] = "display-resample" if self._smooth else "audio"
            self._mpv["interpolation"] = "yes" if (self._smooth and self._want_interpolation) else "no"
            self._mpv["tscale"] = "oversample"
        except Exception:
            pass

    @staticmethod
    def is_audio_only(track_list) -> bool:
        """True when the file has audio but no real video.

        Cover art counts as a video track in mpv (``albumart``), but a static
        image doesn't make it a video."""
        has_audio = any(t.get("type") == "audio" for t in track_list)
        has_video = any(t.get("type") == "video" and not t.get("albumart")
                        for t in track_list)
        return has_audio and not has_video

    def audio_tracks(self) -> List[dict]:
        if self._mpv is None:
            return []
        try:
            n = int(self._mpv["track-list/count"])
            out = []
            for i in range(n):
                t = self._mpv[f"track-list/{i}/type"]
                if t == "audio":
                    out.append({
                        "index": i,
                        "id": self._mpv[f"track-list/{i}/id"],
                        "title": self._mpv[f"track-list/{i}/title"] or "",
                        "lang": self._mpv[f"track-list/{i}/lang"] or "",
                    })
            return out
        except Exception:
            return []

    def subtitle_tracks(self) -> List[dict]:
        if self._mpv is None:
            return []
        try:
            n = int(self._mpv["track-list/count"])
            out = []
            for i in range(n):
                t = self._mpv[f"track-list/{i}/type"]
                if t == "sub":
                    out.append({
                        "index": i,
                        "id": self._mpv[f"track-list/{i}/id"],
                        "title": self._mpv[f"track-list/{i}/title"] or "",
                        "lang": self._mpv[f"track-list/{i}/lang"] or "",
                    })
            return out
        except Exception:
            return []

    def set_audio_track(self, track_id: Any) -> None:
        # aid/sid take the track's *id* (or "auto"/"no"), NOT its position in
        # track-list — the two diverge whenever video tracks are interleaved.
        if self._mpv is not None:
            try:
                self._mpv["aid"] = track_id
            except Exception:
                pass

    def set_subtitle_track(self, track_id: Any) -> None:
        if self._mpv is not None:
            try:
                self._mpv["sid"] = track_id
            except Exception:
                pass

    def current_audio_track(self) -> Any:
        if self._mpv is None:
            return None
        try:
            return self._mpv["aid"]
        except Exception:
            return None

    def current_subtitle_track(self) -> Any:
        if self._mpv is None:
            return None
        try:
            return self._mpv["sid"]
        except Exception:
            return None

    def cycle_audio_track(self) -> None:
        if self._mpv is not None:
            try:
                self._mpv.command("cycle", "audio")
            except Exception:
                pass

    def cycle_subtitle_track(self) -> None:
        if self._mpv is not None:
            try:
                self._mpv.command("cycle", "sub")
            except Exception:
                pass

    def set_playback_end(self, seconds: Optional[float]) -> None:
        if self._mpv is not None:
            try:
                self._mpv["end"] = "no" if seconds is None else str(seconds)
            except Exception:
                pass

    def add_subtitle_file(self, path: str) -> None:
        if self._mpv is not None:
            try:
                # "select" makes the new track active right away.
                self._mpv.command("sub-add", path, "select")
            except Exception:
                pass

    def buffer_status(self) -> Dict[str, Any]:
        """Return live mpv cache/playback state for the loading overlay."""
        if self._mpv is None:
            return {}

        def _read(name: str, default: Any) -> Any:
            try:
                # Properties are accessed as attributes; hyphens become underscores.
                return getattr(self._mpv, name.replace("-", "_"))
            except Exception:
                return default

        try:
            pct = _read("cache-buffering-state", None)
            pfc_raw = _read("paused-for-cache", "no")
            dcd = _read("demuxer-cache-duration", 0.0)
            idle = _read("core-idle", "yes")
            tpos = _read("time-pos", None)

            out: Dict[str, Any] = {
                "percent": int(pct) if pct is not None else -1,
                # python-mpv maps mpv flag properties to bool; accept the
                # yes/no strings an older binding may return.
                "paused_for_cache": pfc_raw is True
                or str(pfc_raw).lower() == "yes",
                "demuxer_cache_duration": float(dcd or 0.0),
                "core_idle": idle is True or str(idle).lower() == "yes",
                "time_pos": float(tpos or 0.0),
            }
            tpos_f = float(out["time_pos"])
            # If time-pos is advancing, the core cannot be idle even if the
            # core-idle property is unavailable.
            if tpos_f > 0.0:
                out["core_idle"] = False
            pfc_b = bool(out["paused_for_cache"])
            core_idle_b = bool(out["core_idle"])
            pct_i = int(out["percent"])
            dcd_f = float(out["demuxer_cache_duration"])
            if tpos_f > 0.0 and not pfc_b and not core_idle_b:
                out["state"] = "playing"
            elif pfc_b or (0 <= pct_i < 100) or (dcd_f > 0.0):
                out["state"] = "buffering"
            elif core_idle_b:
                out["state"] = "opening"
            else:
                out["state"] = "buffering"
            return out
        except Exception:
            return {}

    @property
    def is_playing(self) -> bool:
        return self._mpv is not None and not bool(self._mpv.pause)


# ---------------------------------------------------------------------------
# libVLC fallback backend
# ---------------------------------------------------------------------------

class LibVLCBackend(PlayerBackend):
    """libVLC via python-vlc — the documented fallback backend."""

    name = "vlc"

    def __init__(self, parent_widget: Any) -> None:
        super().__init__(parent_widget)
        self._instance: Any = None
        self._player: Any = None
        self._media: Any = None
        # libVLC's buffering knob is per-media ``network-caching`` (ms); it is
        # an instance/stream option, not a live player property, so the
        # configured seconds are stored here and stamped onto every new media
        # in play() (which is also where "start only once buffered" comes
        # from). set_cache is called before play() by the tab.
        self._network_caching_ms = 15 * 1000

    def create(self) -> bool:
        ensure_mpv_dll_on_path()  # also wires the bundled-.so lookup on Linux
        try:
            import vlc  # noqa: E402
        except OSError as exc:
            logger.warning("libVLC unavailable: %s", exc)
            return False
        try:
            self._instance = vlc.Instance("--no-xlib")
            self._player = self._instance.media_player_new()
            # Embed into the host widget.
            wid = int(self.parent.winId())
            if sys.platform == "win32":
                self._player.set_hwnd(wid)
            else:
                self._player.set_xwindow(wid)
            return True
        except Exception as exc:
            logger.exception("libVLC create failed: %s", exc)
            return False

    def destroy(self) -> None:
        if self._player is not None:
            try:
                self._player.stop()
            except Exception:
                pass
        self._player = None
        self._instance = None
        self._media = None

    def play(self, url: str, headers: Optional[dict] = None) -> None:
        if self._player is None and not self.create():
            if self.on_error:
                self.on_error("Playback backend unavailable")
            return
        try:
            # User-Agent is an instance-level option; the Referer must be a
            # per-media option ("http-referrer", VLC 3.x+ — unknown options
            # are ignored). Without it, hotlink-protected CDNs behind
            # Cloudflare 403 the stream (same failure the mpv backend guards
            # against; see MpvBackend.play).
            # The User-Agent is an INSTANCE option: one set for a stream stays
            # for the next — so every play sets it, the default when the
            # stream names none.
            self._instance.set_user_agent(
                "DeepFlux-IPTV", (headers or {}).get("User-Agent") or DEFAULT_USER_AGENT)
            self._media = self._instance.media_new(url)
            ref = (headers or {}).get("Referer", "")
            if ref:
                self._media.add_option(f"http-referrer={ref}")
            # Network streams buffer for this long before playback starts
            # (libVLC resumes from underruns at the same level). Local files
            # ignore the option.
            self._media.add_option(f"network-caching={self._network_caching_ms}")
            self._player.set_media(self._media)
            self._player.play()
            if self.on_state:
                self.on_state("playing")
        except Exception as exc:
            logger.warning("vlc play failed: %s", exc)
            if self.on_error:
                self.on_error(str(exc))

    def pause(self) -> None:
        if self._player is not None:
            self._player.pause()

    def resume(self) -> None:
        if self._player is not None:
            self._player.play()

    def stop(self) -> None:
        if self._player is not None:
            self._player.stop()
            if self.on_state:
                self.on_state("stopped")

    def seek(self, seconds: float) -> None:
        if self._player is not None:
            try:
                self._player.set_time(int(seconds * 1000))
            except Exception:
                pass

    def seek_by(self, delta: float) -> None:
        if self._player is not None:
            try:
                t = self._player.get_time()  # ms, -1 when unknown
                if t >= 0:
                    self._player.set_time(max(0, t + int(delta * 1000)))
            except Exception:
                pass

    def set_volume(self, pct: int) -> None:
        if self._player is not None:
            self._player.audio_set_volume(max(0, min(100, pct)))

    def set_mute(self, muted: bool) -> None:
        if self._player is not None:
            self._player.audio_set_mute(bool(muted))

    # hwdec/aspect/deinterlace/overscan are best-effort no-ops on the
    # VLC backend (cache is handled above via per-media network-caching).

    @staticmethod
    def _vlc_tracks(desc: Any) -> List[dict]:
        """Normalize libvlc track-description tuples [(id, name), ...]."""
        out = []
        for t in desc or []:
            try:
                tid, name = t[0], t[1]
                if isinstance(name, bytes):
                    name = name.decode("utf-8", "replace")
                out.append({"index": len(out), "id": int(tid),
                            "title": str(name), "lang": ""})
            except Exception:
                continue
        return out

    def audio_tracks(self) -> List[dict]:
        if self._player is None:
            return []
        try:
            # Skip libvlc's synthetic "Disable" entry (id -1).
            return [t for t in self._vlc_tracks(self._player.audio_get_track_description())
                    if t["id"] >= 0]
        except Exception:
            return []

    def subtitle_tracks(self) -> List[dict]:
        if self._player is None:
            return []
        try:
            return [t for t in self._vlc_tracks(self._player.video_get_spu_description())
                    if t["id"] >= 0]
        except Exception:
            return []

    def set_audio_track(self, track_id: Any) -> None:
        if self._player is not None:
            try:
                self._player.audio_set_track(int(track_id))
            except Exception:
                pass

    def set_subtitle_track(self, track_id: Any) -> None:
        if self._player is not None:
            try:
                # libvlc disables subtitles with -1.
                self._player.video_set_spu(-1 if track_id in ("no", None) else int(track_id))
            except Exception:
                pass

    def current_audio_track(self) -> Any:
        if self._player is None:
            return None
        try:
            tid = self._player.audio_get_track()
            return tid if tid >= 0 else "no"
        except Exception:
            return None

    def current_subtitle_track(self) -> Any:
        if self._player is None:
            return None
        try:
            tid = self._player.video_get_spu()
            return tid if tid >= 0 else "no"
        except Exception:
            return None

    def cycle_audio_track(self) -> None:
        tracks = self.audio_tracks()
        if not tracks:
            return
        cur = self.current_audio_track()
        ids = [t["id"] for t in tracks]
        nxt = ids[(ids.index(cur) + 1) % len(ids)] if cur in ids else ids[0]
        self.set_audio_track(nxt)

    def cycle_subtitle_track(self) -> None:
        tracks = self.subtitle_tracks()
        ids = [t["id"] for t in tracks] + [-1]  # include "off" in the cycle
        cur = self.current_subtitle_track()
        cur = -1 if cur in ("no", None) else cur
        nxt = ids[(ids.index(cur) + 1) % len(ids)] if cur in ids else ids[0]
        self.set_subtitle_track(nxt)

    def add_subtitle_file(self, path: str) -> None:
        if self._player is not None:
            try:
                self._player.video_set_subtitle_file(path)
            except Exception:
                pass
    def set_hwdec(self, mode: str) -> None:
        pass

    def set_cache(self, seconds: int, max_bytes: Optional[int] = None) -> None:
        # VLC caps network-caching at 60000 ms; config allows up to 120 s.
        self._network_caching_ms = min(
            60_000, max(0, int(seconds or 0)) * 1000)

    def set_cache_pause_wait(self, seconds: int) -> None:
        # libVLC's network-caching IS the wait-before-start + stall-refill
        # level — the same knob the mpv backend splits into two.
        self.set_cache(seconds)

    def set_aspect(self, mode: str) -> None:
        pass

    def set_deinterlace(self, on: bool) -> None:
        pass

    def set_overscan(self, pct: float) -> None:
        pass

    def set_audio_delay(self, seconds: float) -> None:
        # libVLC: audio_set_delay takes microseconds; positive delays audio.
        if self._player is not None:
            try:
                self._player.audio_set_delay(int(float(seconds) * 1_000_000))
            except Exception:
                pass

    def audio_delay(self) -> float:
        if self._player is None:
            return 0.0
        try:
            return float(self._player.audio_get_delay()) / 1_000_000.0
        except Exception:
            return 0.0

    def set_interpolation(self, on: bool) -> None:
        pass

    def set_smooth_video(self, on: bool) -> None:
        pass

    def buffer_status(self) -> Dict[str, Any]:
        """Return libVLC state for the loading overlay (coarse)."""
        if self._player is None:
            return {}
        try:
            import vlc  # noqa: E402  (imported locally in create)
            st = self._player.get_state()
            if st == vlc.State.Playing:
                return {"state": "playing", "percent": 100}
            if st in (vlc.State.Buffering, vlc.State.Opening):
                return {"state": "buffering", "percent": -1}
            if st == vlc.State.Paused:
                return {"state": "paused", "percent": 0}
            return {"state": "stopped", "percent": 0}
        except Exception:
            return {}

    @property
    def is_playing(self) -> bool:
        return self._player is not None and self._player.is_playing()


# ---------------------------------------------------------------------------
# Factory
# ---------------------------------------------------------------------------

def create_svp_backend(parent_widget: Any) -> Optional[PlayerBackend]:
    """The out-of-process mpv backend used for SVP motion interpolation.

    Returns None whenever SVP isn't usable (not installed, mpv component
    missing, process/IPC failure) so the caller can fall back to the normal
    in-process backend — a broken SVP setup must never cost the user
    playback."""
    from . import svp as svp_mod
    inst = svp_mod.find_install()
    if inst is None or not inst.mpv_exe:
        logger.info("SVP requested but no usable SVP mpv.exe found")
        return None
    from .mpv_process import MpvProcessBackend
    b = MpvProcessBackend(parent_widget, mpv_exe=inst.mpv_exe)
    if b.create():
        logger.info("using out-of-process mpv for SVP: %s", inst.mpv_exe)
        return b
    b.destroy()
    return None


def create_backend(parent_widget: Any, preferred: str = "mpv",
                   svp: bool = False) -> Optional[PlayerBackend]:
    """Create the best available backend, falling back as needed.

    ``svp`` asks for SVP 4 motion interpolation, which requires the
    out-of-process mpv backend (VapourSynth cannot initialize inside our
    Python process — see :mod:`iptv.mpv_process`). Any failure there falls
    through to the normal in-process backends.
    """
    if svp and preferred != "vlc":
        b = create_svp_backend(parent_widget)
        if b is not None:
            return b
        logger.info("SVP backend unavailable; using in-process mpv")
    order = [("vlc", LibVLCBackend), ("mpv", MpvBackend)] if preferred == "vlc" else [("mpv", MpvBackend), ("vlc", LibVLCBackend)]
    for name, cls in order:
        b = cls(parent_widget)
        if b.create():
            if name != preferred:
                logger.info("%s backend unavailable; fell back to %s", preferred, name)
            return b
    return None
