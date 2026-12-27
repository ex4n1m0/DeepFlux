"""Matching playlist channels to guide (XMLTV) channels by name.

The manager resolves a channel in this order:

1. a manual mapping (the Guide Mapping page / the channel info view's
   "Fix guide") — stored with the entry's other user overrides;
2. the channel's own ``tvg-id``, when the guide carries it;
3. its exact name, normalised the way channel logos are matched
   (``IptvOrgLogos._split_country``: country prefixes, quality tags and
   decorations dropped) — the behaviour DeepFlux always had;
4. what this module adds, and only when it is UNAMBIGUOUS:
   a pack prefix the exact key keeps (``SLING: ESPN HD`` is ``espn``), or
   one guide channel that shares the identifying words
   (``Fox News`` / ``FOX News Channel`` / ``Nat Geo Wild FHD``).

Why unambiguous only: the reference app's matcher returns the first hit in
iteration order, which silently gives a channel another channel's schedule.
A wrong guide reads worse than none here — the same rule the poster
matchers follow — so a tier that finds two guide channels finds none, and
the channel is left for the user to map by hand.

Loop channels (``24/7: …``) are never matched by name: a loop's schedule
never lines up with a broadcast guide.
"""
from __future__ import annotations

import re
from typing import Dict, List, Optional, Sequence, Tuple

from .metadata import IptvOrgLogos

# Words that say what a thing is, not which one it is.
FILLER = frozenset({"channel", "network", "tv", "television", "the"})

# A pack name in capitals in front of the real name: "SLING: ESPN", "VIP | CNN".
# Capitals only — "NatGeo: Wild" is a name, not a pack.
_PREFIX_RE = re.compile(r"^\s*[A-Z][A-Z0-9&.]{1,11}\s*[:|]\s*(?=\S)")

# "24/7: The Office", "24/7 | MASH" — loop / replay channels.
_LOOP_RE = re.compile(r"^\s*\d{1,3}\s*/\s*\d{1,3}\s*(?:[:|-]|\s|$)")

# An identifying word is at least this long ("be", "tv", "go" identify nothing).
_MIN_IDENTIFYING = 3

METHOD_MANUAL = "manual"
METHOD_ID = "id"
METHOD_EXACT = "exact"
METHOD_PREFIX = "prefix"
METHOD_NAME = "name"


def is_loop_channel(name: str) -> bool:
    return bool(_LOOP_RE.match(name or ""))


def strip_pack_prefix(name: str) -> Optional[str]:
    """The name without its pack prefix, or None when it has none."""
    m = _PREFIX_RE.match(name or "")
    return name[m.end():] if m else None


def _words(tokens: Sequence[str]) -> str:
    """The identifying words joined — '' when they identify nothing."""
    words = [t for t in tokens if t not in FILLER]
    if not words or max(len(w) for w in words) < _MIN_IDENTIFYING:
        return ""
    return "".join(words)


class GuideIndex:
    """Every guide channel, keyed for exact and unambiguous name matching.

    ``rows`` are ``(channel_id, display_name)`` pairs in the order matching
    consults them: each channel's FIRST (primary) name for every channel
    first, then the other names guides give the same channel. So a primary
    name always beats an alternate one for the same key."""

    def __init__(self, rows: Sequence[tuple]) -> None:
        # Normalised key -> guide channel ids in that order (the first wins,
        # exactly as the manager's name map always did).
        self.by_key: Dict[str, List[str]] = {}
        # Identifying words joined -> the guide channels that have them.
        self.by_core: Dict[str, set] = {}
        # channel id -> the name it is listed under (its primary name).
        self.names: Dict[str, str] = {}
        # Every (alternate) name, lowercased, for the picker's search box.
        self._texts: Dict[str, List[str]] = {}
        for cid, name in rows:
            if not cid:
                continue
            name = name or ""
            self.names.setdefault(cid, name)
            self._texts.setdefault(cid, []).append(name.lower())
            tokens = IptvOrgLogos._split_country_tokens(name)
            key = "".join(tokens)
            if key:
                ids = self.by_key.setdefault(key, [])
                if cid not in ids:
                    ids.append(cid)
            core = _words(tokens)
            if core:
                self.by_core.setdefault(core, set()).add(cid)

    def has(self, channel_id: str) -> bool:
        """True when some guide declares this channel (directory, not data)."""
        return channel_id in self.names

    # -- matching ----------------------------------------------------------------
    def exact(self, name: str) -> Optional[str]:
        """The first guide channel whose normalised name equals this one's."""
        key, _country = IptvOrgLogos._split_country(name)
        ids = self.by_key.get(key) if key else None
        return ids[0] if ids else None

    def fuzzy(self, name: str) -> Tuple[Optional[str], str]:
        """(channel id, how) for a name ``exact`` does not resolve — or
        (None, '') when nothing unambiguous is found."""
        name = name or ""
        if is_loop_channel(name):
            return None, ""
        stripped = strip_pack_prefix(name)
        if stripped is not None:
            key, _country = IptvOrgLogos._split_country(stripped)
            ids = self.by_key.get(key) if key else None
            if ids:
                return ids[0], METHOD_PREFIX
        tokens = IptvOrgLogos._split_country_tokens(name)
        cids = self.by_core.get(_words(tokens))
        if cids and len(cids) == 1:
            return next(iter(cids)), METHOD_NAME
        return None, ""

    def resolve(self, name: str) -> Tuple[str, str]:
        """(channel id, 'exact' | 'prefix' | 'name' | '') by name alone."""
        cid, how = self.exact(name), METHOD_EXACT
        if cid:
            return cid, how
        cid, how = self.fuzzy(name)
        return cid or "", how

    # -- for the mapping page --------------------------------------------------------
    def candidates(self, name: str, limit: int = 8) -> List[Tuple[str, str]]:
        """Guide channels plausibly meant by ``name``, best first:
        (channel id, the name it is listed under)."""
        tokens = IptvOrgLogos._split_country_tokens(name)
        wanted = {t for t in tokens if t not in FILLER}
        full = "".join(tokens)
        scored: List[Tuple[int, int, str]] = []      # (-score, name length, channel id)
        for cid, texts in self._texts.items():
            best = 0
            for text in texts:
                if full and IptvOrgLogos._normalize(text) == full:
                    best = max(best, 100)
                    continue
                words = {t for t in re.findall(r"[a-z0-9]+", text) if t not in FILLER}
                if not wanted or not words:
                    continue
                hit = len(wanted & words)
                if hit:
                    score = 60 * hit // len(wanted) - 5 * (len(words) - hit)
                    best = max(best, score)
            if best > 0:
                scored.append((-best, len(self.names.get(cid, "")), cid))
        scored.sort()
        return [(cid, self.names.get(cid, "")) for _s, _len, cid in scored[:max(1, int(limit))]]

    def search(self, query: str, limit: int = 50) -> List[Tuple[str, str]]:
        """Guide channels whose any name contains every word of ``query``
        (case-insensitive), shortest primary name first."""
        words = [w for w in re.findall(r"[a-z0-9]+", (query or "").lower()) if w]
        if not words:
            return []
        hits = []
        for cid, texts in self._texts.items():
            if any(all(w in text for w in words) for text in texts):
                hits.append((len(self.names.get(cid, "")), cid))
        hits.sort()
        return [(cid, self.names.get(cid, "")) for _len, cid in hits[:max(1, int(limit))]]
