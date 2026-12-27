"""Other addresses for the same channel (alternate feeds).

When a stream fails, the same channel often still works from another of
the user's loaded sources, or from a second listing of it in the same one.
:func:`find_alternates` lists those addresses, best first.

Nothing here changes a channel, a playlist or the cache: an alternate is a
:class:`Alternate` the player opens through a per-playback override
(``PlayerWidget._feed``) while the item on show stays the same — history,
favorites, the guide and the recording all keep belonging to the channel.

What counts as "the same channel": the same channel number (``tvg-id``)
first, then the same normalised name (the rule the guide matcher uses).
Other sources come before a second listing in the channel's own source —
a source that just failed usually fails again. Entries the source's hide
patterns remove are skipped, and so are the addresses the stream check
found dead, missing, blocked, refused or empty.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit

from . import health
from .metadata import IptvOrgLogos
from .models import SECTION_LIVE, PlaylistSource

# How many addresses one lookup hands the player.
ALTERNATES_MAX = 8
# A stream-check verdict rules an address out only while it is this young:
# streams come back, and the next check looks again.
VERDICT_FRESH_FOR = 6 * 3600


def _is_web(url: str) -> bool:
    """Only an HTTP(S) address is an alternate: another source's entry that
    happens to carry the channel's number or name must not make the player
    open a file or a network share."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return parts.scheme.lower() in ("http", "https") and bool(parts.hostname)


@dataclass(frozen=True)
class Alternate:
    """One address a channel can be opened from."""
    url: str
    headers: Dict[str, str] = field(default_factory=dict)
    source_id: str = ""
    source_name: str = ""
    name: str = ""           # the channel's name there
    why: str = ""            # "channel number" | "name" | "" (the item itself)

    @property
    def label(self) -> str:
        """What the status line says about it — a source name, never a URL
        (Xtream addresses carry the password)."""
        return self.source_name or self.source_id or "another source"


def source_of(manager: Any, item: Any) -> Optional[PlaylistSource]:
    """The playlist source an entry came from, by the source id in its own
    id (``<source>::<hash>``) — not whichever source happens to be active."""
    sid = manager.source_id_of(item)
    for src in manager.sources:
        if src.id == sid:
            return src
    return None


def target_of(manager: Any, item: Any) -> Alternate:
    """The entry's own address, in the same shape as an alternate."""
    src = source_of(manager, item)
    return Alternate(
        url=getattr(item, "url", "") or "",
        headers=health.playback_headers(item, src) if src is not None else {},
        source_id=src.id if src is not None else "",
        source_name=src.name if src is not None else "",
        name=getattr(item, "name", "") or "",
    )


def _name_key(name: str) -> str:
    key, _country = IptvOrgLogos._split_country(name or "")
    return key


def find_alternates(manager: Any, item: Any, limit: int = ALTERNATES_MAX) -> List[Alternate]:
    """Other addresses of ``item``, best first: by channel number, then by
    name; other sources before the item's own. Empty for anything but a
    live channel, and when nothing matches."""
    if getattr(item, "section", SECTION_LIVE) != SECTION_LIVE:
        return []
    own_url = getattr(item, "url", "") or ""
    own_id = manager.source_id_of(item)
    tvg_id = (getattr(item, "tvg_id", "") or "").strip()
    name_key = _name_key(getattr(item, "name", ""))
    if not tvg_id and not name_key:
        return []
    seen = {own_url}
    by_number: List[tuple] = []
    by_name: List[tuple] = []
    for src in manager.sources:
        if not src.enabled:
            continue
        pl = manager.playlist_for(src.id)
        if pl is None:
            continue                      # only what is loaded can be played now
        try:
            hidden = manager.hidden_ids(src.id)
        except Exception:
            hidden = frozenset()
        for ch in pl.channels:
            url = getattr(ch, "url", "") or ""
            if not url or url in seen or getattr(ch, "id", "") in hidden or not _is_web(url):
                continue
            if tvg_id and (getattr(ch, "tvg_id", "") or "").strip() == tvg_id:
                by_number.append((src, ch))
            elif name_key and _name_key(getattr(ch, "name", "")) == name_key:
                by_name.append((src, ch))
            else:
                continue
            seen.add(url)
    out: List[Alternate] = []
    for why, rows in (("channel number", by_number), ("name", by_name)):
        # A second listing in the channel's own source is the last resort.
        for src, ch in sorted(rows, key=lambda row: row[0].id == own_id):
            if health_problem(manager, ch):
                continue                  # the stream check already found it dead
            out.append(Alternate(
                url=getattr(ch, "url", "") or "",
                headers=health.playback_headers(ch, src),
                source_id=src.id, source_name=src.name,
                name=getattr(ch, "name", "") or "", why=why))
            if len(out) >= max(1, int(limit)):
                return out
    return out


def health_problem(manager: Any, item: Any) -> bool:
    """True when the last stream check found this address dead or refused."""
    try:
        row = manager.item_health(item)
    except Exception:
        return False
    if not row or row.get("status") not in health.PROBLEM_STATUSES:
        return False
    checked = row.get("checked_at") or 0
    try:
        return not checked or time.time() - float(checked) < VERDICT_FRESH_FOR
    except (TypeError, ValueError):
        return True
