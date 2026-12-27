"""What the Play tab shows of a playlist: hide patterns, order, search words.

A hide pattern is a VIEW rule. The playlist itself keeps every entry — the
cache, its change signature, favorites and history are untouched — and the
manager (:class:`iptv.manager.IPTVManager`) leaves the matching entries out
of the lists, the sidebar counts and the search it hands to the tab and to
the agent. A favorite is never hidden: the user asked for it explicitly.

Patterns are case-insensitive. Each one is a part of the group (or of the
name); ``*`` and ``?`` are wildcards (then the whole group / name must
match). Several patterns are separated by commas, semicolons or new lines.
"""
from __future__ import annotations

import re
from fnmatch import translate as _glob
from typing import Any, Dict, Iterable, List, Optional, Tuple

# Hide patterns per field (groups, names). The settings page refuses more
# and the agent's tool refuses more; whatever arrives another way is cut to
# this — applying them costs a pass over every entry, on the GUI thread.
MAX_PATTERNS = 200
# … and characters per field: the same two refuse more, each for its reason.
MAX_PATTERN_CHARS = 2000

# Playlist order (as the provider lists them), by channel number (tvg-chno),
# or by name.
SORT_PLAYLIST = ""
SORT_CHNO = "chno"
SORT_NAME = "name"
SORT_MODES = (SORT_PLAYLIST, SORT_CHNO, SORT_NAME)

_SPLIT_RE = re.compile(r"[\n,;]+")
_NUM_SPLIT_RE = re.compile(r"(\d+)")
_CHNO_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)")


def pattern_text(value: Any) -> str:
    """A pattern field as text, whatever a hand-edited config put there: a
    list is its entries, one pattern each; anything else is its text. Never
    an exception — the field is read while the Play tab is built."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, (list, tuple, set, frozenset)):
        return "\n".join(pattern_text(v) for v in value)
    return str(value)


def parse_patterns(text: str) -> List[str]:
    """The patterns in a settings field, in order, blanks dropped."""
    return [p.strip() for p in _SPLIT_RE.split(pattern_text(text)) if p and p.strip()]


class _Merged:
    """Every pattern of one field, lowercased, as compiled expressions — the
    plain parts of a name as ONE alternation searched anywhere in the entry,
    the wildcards as ONE anchored alternation that the WHOLE entry must
    match. A list of 80,000 names costs a pass over each name whatever the
    number of patterns (a Python call per pattern per entry was seconds on
    the GUI thread). Takes text already lowercased. Beyond ``MAX_PATTERNS``
    the patterns are left out: the settings page and the agent's tool refuse
    them earlier, this only bounds what arrives another way."""

    __slots__ = ("_parts", "_globs")

    def __init__(self, text: str) -> None:
        parts: List[str] = []
        globs: List[str] = []
        for pattern in parse_patterns(text)[:MAX_PATTERNS]:
            lowered = pattern.lower()
            if "*" in lowered or "?" in lowered:
                globs.append(f"(?={_glob(lowered)})")      # then the WHOLE name must match
            else:
                parts.append(re.escape(lowered))           # a part of the name
        self._parts = re.compile("|".join(parts)) if parts else None
        self._globs = re.compile("|".join(globs)) if globs else None

    def __bool__(self) -> bool:
        return self._parts is not None or self._globs is not None

    def __call__(self, lowered: str) -> bool:
        if self._parts is not None and self._parts.search(lowered):
            return True
        return self._globs is not None and self._globs.match(lowered) is not None


class HideRules:
    """The hide patterns of one source, compiled."""

    def __init__(self, groups: str = "", names: str = "") -> None:
        self._g = _Merged(groups)
        self._n = _Merged(names)
        self._by_group: Dict[str, bool] = {}     # groups repeat far more than names

    @property
    def active(self) -> bool:
        return bool(self._g or self._n)

    def hides(self, item: Any) -> bool:
        """True when a pattern removes this entry (a favorite stays)."""
        if not self.active or getattr(item, "favorite", False):
            return False
        return self._matches_entry(item)

    def matches_entry(self, item: Any) -> bool:
        """True when a pattern matches this entry, favorite or not: what
        decides whether its being a favorite (or ceasing to be one) changes
        what the patterns remove — a toggle of an entry no pattern matches
        moves nothing."""
        return self.active and self._matches_entry(item)

    def _matches_entry(self, item: Any) -> bool:
        group = getattr(item, "group", "") or "Uncategorized"
        hit = self._by_group.get(group)
        if hit is None:
            hit = self._g(group.lower())
            self._by_group[group] = hit
        if hit:
            return True
        if self._n:
            return self._n((getattr(item, "name", "") or "").lower())
        return False


# -- order ----------------------------------------------------------------------

def channel_number(item: Any) -> Optional[float]:
    """The channel's number (the playlist's ``tvg-chno``), None when it has
    none or it does not start with a number."""
    raw = (getattr(item, "extra", None) or {}).get("tvg-chno")
    if raw is None or raw == "":
        return None
    m = _CHNO_RE.match(str(raw))
    return float(m.group(1)) if m else None


def natural_key(text: str) -> tuple:
    """Sort key that orders numbers by value: BBC 2 comes before BBC 10."""
    parts = _NUM_SPLIT_RE.split((text or "").lower())
    # A decimal run is a number to order by value — unless it is far too
    # long to be one (Python refuses to read thousands of digits at once).
    return tuple((1, int(p)) if p.isdecimal() and len(p) <= 18 else (0, p) for p in parts)


def _chno_key(item: Any) -> Tuple[int, float]:
    # A channel without a number keeps its playlist place after the numbered
    # ones; Python's sort is stable, so equals stay in order.
    n = channel_number(item)
    return (1, 0.0) if n is None else (0, n)


def sort_items(items: Iterable[Any], mode: str, section: str = "live") -> List[Any]:
    """``items`` in the order ``mode`` asks for (a new list; the playlist
    order when the mode is empty or does not apply to the section)."""
    items = list(items)
    if mode == SORT_NAME:
        return sorted(items, key=lambda i: natural_key(getattr(i, "name", "")))
    if mode == SORT_CHNO and section == "live":
        return sorted(items, key=_chno_key)
    return items


# -- search ---------------------------------------------------------------------

def search_tokens(query: str) -> List[str]:
    """The words of a search, lowercased — every one of them must appear."""
    return [t for t in re.split(r"\s+", (query or "").strip().lower()) if t]


def matches_query(item: Any, tokens: List[str],
                  fields: Tuple[str, ...] = ("name", "group")) -> bool:
    """True when EVERY word of the search appears somewhere in the item's
    fields — in any order ("news fox" finds "Fox News"). A single word is
    the plain substring match there always was."""
    if not tokens:
        return False
    haystacks = [(getattr(item, f, "") or "").lower() for f in fields]
    return all(any(t in h for h in haystacks) for t in tokens)
