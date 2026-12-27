"""Lineup and favorites exports.

* :func:`m3u_text` — one M3U playlist of what the Play tab lists: every
  live channel and movie of the loaded sources, in the lists' own order and
  without what the sources' hide patterns remove.
* :func:`strm_files` / :func:`write_strm` — one ``.strm`` file per favorite
  (a series becomes a folder with one file per episode) for players that
  read them (Kodi and the like).

Both carry stream addresses. For an Xtream source an address holds the
account's username and password — the dialogs that write these files say
so before anything is saved. Nothing here writes anything but the files it
is asked for, inside the folder it is given: every file name is made safe
first (no path separators, no reserved device names, a bounded length).
"""
from __future__ import annotations

import os
import re
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from .headers import playback_headers
from .models import SECTION_LIVE, SECTION_MOVIES

NAME_MAX = 120
PATH_MAX = 240                 # a whole path stays under Windows' limit of 260
_BAD_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f\x7f]')
# Windows also refuses COM1 written with a superscript digit (COM¹, LPT²…).
_RESERVED = re.compile(r"^(CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])(\..*)?$", re.IGNORECASE)
_NEWLINES = re.compile(r"[\r\n]+")
_TRAILING = " ."
# The header names players know as #EXTVLCOPT options (VLC's spelling —
# "http-referrer", not "referer"); any other header keeps its own name.
_VLC_OPT = {"user-agent": "http-user-agent", "referer": "http-referrer"}


def safe_name(name: str, max_len: int = NAME_MAX) -> str:
    """A file/folder name that is safe on Windows: path separators, forbidden
    characters and control characters removed, leading and trailing dots
    and spaces cut, reserved device names prefixed, bounded in length."""
    s = _BAD_CHARS.sub("", str(name or "")).strip(_TRAILING)
    if not s:
        return "Untitled"
    if _RESERVED.match(s):
        s = "_" + s
    if len(s) > max_len:
        s = s[:max_len].rstrip(_TRAILING) or "Untitled"
    return s


def _unique(name: str, ext: str, used: Set[str]) -> str:
    """``name.ext``, made unique in one folder by a counting suffix."""
    candidate = f"{name}{ext}"
    n = 2
    while candidate.lower() in used:
        candidate = f"{name} ({n}){ext}"
        n += 1
    used.add(candidate.lower())
    return candidate


def _attr(value: Any) -> str:
    return _NEWLINES.sub(" ", str(value or "")).replace('"', "'")


def _display(item: Any) -> str:
    """The name the Play tab's lists show for an entry: its own."""
    return str(getattr(item, "name", "") or getattr(item, "display_name", "") or "")


def _sources(manager: Any, source_id: Optional[str]) -> Iterable[Any]:
    """The loaded sources asked for (every one when ``source_id`` is None)."""
    for src in manager.sources:
        if src.enabled and (not source_id or src.id == source_id):
            if manager.playlist_for(src.id) is not None:
                yield src


def m3u_text(manager: Any, source_id: Optional[str] = None,
             sections: Tuple[str, ...] = (SECTION_LIVE, SECTION_MOVIES)) -> str:
    """The lineup as an M3U playlist: what the Play tab lists (its order,
    without the entries hidden by patterns). Each entry keeps its name,
    group, channel id/name/logo, and the headers its source needs."""
    out: List[str] = ["#EXTM3U"]
    for src in _sources(manager, source_id):
        for section in sections:
            for it in manager.items_for(section, source_id=src.id):
                url = str(getattr(it, "url", "") or "").strip()
                if not url:
                    continue
                attrs = [f'group-title="{_attr(getattr(it, "group", ""))}"',
                         f'tvg-logo="{_attr(getattr(it, "logo", ""))}"']
                if getattr(it, "tvg_id", ""):
                    attrs.append(f'tvg-id="{_attr(it.tvg_id)}"')
                if getattr(it, "tvg_name", ""):
                    attrs.append(f'tvg-name="{_attr(it.tvg_name)}"')
                out.append(f"#EXTINF:-1 {' '.join(attrs)},{_attr(_display(it))}")
                headers: Dict[str, str] = playback_headers(it, src)
                for key, value in headers.items():
                    opt = _VLC_OPT.get(key.lower(), f"http-{key.lower()}")
                    out.append(f"#EXTVLCOPT:{opt}={_attr(value)}")
                out.append(url)
    return "\n".join(out) + "\n"


def strm_files(manager: Any, source_id: Optional[str] = None) -> List[Tuple[str, str]]:
    """``(relative path, address)`` of one .strm file per favorite: a
    channel or movie is a file, a series a folder with one file per episode
    that has an address. Paths use ``/``. Names are made unique across every
    source — two favorites that share a name never overwrite each other."""
    files: List[Tuple[str, str]] = []
    used: Set[str] = set()
    folders: Set[str] = set()
    for src in _sources(manager, source_id):
        for it in manager.favorites(src.id):
            base = safe_name(_display(it))
            episodes = getattr(it, "episodes", None) or []
            if episodes:
                folder = _unique(base, "", folders)
                inner: Set[str] = set()
                for ep in episodes:
                    url = str(getattr(ep, "url", "") or "").strip()
                    if not url:
                        continue
                    label = f"S{int(getattr(ep, 'season', 0) or 0):02d}E{int(getattr(ep, 'episode', 0) or 0):02d}"
                    title = str(getattr(ep, "title", "") or getattr(ep, "name", "") or "").strip()
                    stem = f"{label} - {safe_name(title)}" if title else label
                    files.append((f"{folder}/{_unique(stem, '.strm', inner)}", url))
            else:
                url = str(getattr(it, "url", "") or "").strip()
                if url:
                    files.append((_unique(base, ".strm", used), url))
    return files


def _split_ext(name: str) -> Tuple[str, str]:
    """A file name as ``(stem, extension)``, the extension WITH its dot."""
    stem, dot, tail = name.rpartition(".")
    return (name, "") if not dot else (stem, dot + tail)


def _fit_under(folder: str, rel: str, used: Set[str]) -> str:
    """``rel`` under ``folder``, its names shortened from the file back
    until the whole path fits ``PATH_MAX`` (a series title and an episode
    title of 120 characters each do not fit on their own — that used to
    stop an export half-way), and unique there."""
    parts = rel.split("/")
    path = os.path.join(folder, *parts)
    while len(path) > PATH_MAX:
        for i in range(len(parts) - 1, -1, -1):       # the last name that still has something to give
            if i < len(parts) - 1:
                stem, ext = parts[i], ""              # a folder's dots are part of its name
            else:
                stem, ext = _split_ext(parts[i])
            room = len(stem) - 12                     # every name keeps a dozen characters
            if room <= 0:
                continue
            cut = min(len(path) - PATH_MAX, room)
            parts[i] = stem[:len(stem) - cut].rstrip(_TRAILING) + ext
            break
        else:
            break                                     # the folder chosen is too deep itself
        path = os.path.join(folder, *parts)
    stem, ext = _split_ext(parts[-1])
    n = 2
    while path.lower() in used:                         # two names cut to the same beginning
        tag = f" ({n})"
        parts[-1] = stem[:max(8, len(stem) - len(tag))] + tag + ext
        path = os.path.join(folder, *parts)
        n += 1
    used.add(path.lower())
    return path


def write_strm(manager: Any, folder: str, source_id: Optional[str] = None,
               failures: Optional[List[str]] = None) -> List[str]:
    """Write the favorites' .strm files under ``folder`` (created when
    missing). Returns the paths written.

    A file that could not be written is left out of them and described in
    ``failures`` when the caller passed a list; without one, any failure is
    raised once the rest is written (nothing is left half-reported)."""
    written: List[str] = []
    failed: List[str] = [] if failures is None else failures
    used: Set[str] = set()
    os.makedirs(folder, exist_ok=True)
    for rel, url in strm_files(manager, source_id):
        path = _fit_under(folder, rel, used)
        try:
            parent = os.path.dirname(path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            with open(path, "w", encoding="utf-8", newline="\n") as f:
                f.write(url + "\n")
        except OSError as exc:
            failed.append(f"{os.path.basename(path)} ({exc.strerror or exc})")
            continue
        written.append(path)
    if failed and failures is None:
        raise OSError("; ".join(failed[:3]))
    return written
