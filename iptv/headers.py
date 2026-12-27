"""Playback HTTP headers for a playlist entry — Qt-free.

The rules used to live in ``gui/multiview.py``; the stream checker
(``iptv.health``) runs inside the Qt-free manager and needs the very same
headers the player sends, so the logic moved here and the GUI function is a
thin wrapper around it. One place decides the precedence.
"""
from __future__ import annotations

from typing import Any, Dict


def playback_headers(item: Any, source: Any = None) -> Dict[str, str]:
    """Playback HTTP headers for an item (source UA/Referer → #EXTVLCOPT →
    ``extra["headers"]``).

    Source-level headers come first; a per-entry ``#EXTVLCOPT`` overrides
    them (some streams require a specific UA/Referer); arbitrary headers a
    web-stream playback passed (cookies, origin...) override everything."""
    headers: Dict[str, str] = {}
    if source is not None:
        if getattr(source, "user_agent", ""):
            headers["User-Agent"] = str(source.user_agent)
        if getattr(source, "referer", ""):
            headers["Referer"] = str(source.referer)
    # Per-entry #EXTVLCOPT headers from the playlist override source-level
    # ones (some streams require a specific UA/Referer).
    opts = (getattr(item, "extra", None) or {}).get("extvlcopt", [])
    if isinstance(opts, str):
        opts = [opts]
    for opt in opts if isinstance(opts, (list, tuple)) else ():
        k, _, v = str(opt).partition("=")
        k = k.strip().lower()
        if k == "http-user-agent" and v.strip():
            headers["User-Agent"] = v.strip()
        elif k == "http-referrer" and v.strip():
            headers["Referer"] = v.strip()
    # Arbitrary headers passed by web-stream playback (cookies, origin...).
    extra_headers = (getattr(item, "extra", None) or {}).get("headers")
    if isinstance(extra_headers, dict):
        headers.update({str(k): str(v) for k, v in extra_headers.items() if v})
    return headers
