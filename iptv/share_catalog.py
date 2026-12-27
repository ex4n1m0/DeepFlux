"""What the sharing server hands a player on the local network: the lineup,
the Xtream Codes documents and the XMLTV guide — all built from the Play
tab's lists, so a TV sees what the user sees (their order, without what the
hide patterns remove).

Pure functions over the manager. No sockets here — those live in
:mod:`iptv.sharing`. Nothing in this module reads or writes a file.
"""
from __future__ import annotations

import json
import re
import time
import zlib
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import SplitResult, parse_qs, unquote, urlsplit
from xml.sax.saxutils import escape, quoteattr

from . import visibility
from .headers import playback_headers
from .models import SECTION_LIVE, SECTION_MOVIES, SECTION_SERIES

PROXY_MODES = ("auto", "always", "never")
KIND_LIVE = "live"
KIND_MOVIE = "movie"
KIND_EPISODE = "episode"
KIND_SERIES = "series"          # a show's folder — listed, never played

# Extensions a player picks a demuxer by; anything else is served as mp4.
KNOWN_EXTENSIONS = ("ts", "mp4", "mkv", "avi", "mov", "m3u8", "webm", "flv", "aac",
                    "m4a", "mp3", "key")
_SID_MASK = 0x3FFFFFFF
# Programmes in the whole guide, however many channels there are (on a
# line-up of tens of thousands of guided channels it would otherwise be
# hundreds of megabytes). The server's bound and the builder's are this one.
XMLTV_MAX_ROWS = 100000
# The shapes an address takes when it carries an account: a paid list's
# ``/live/<user>/<pass>/<id>`` (Xtream's, also in its M3U form) and a query
# parameter named like a secret.
_ACCOUNT_PATH = re.compile(r"^/(live|movie|series)/[^/?#]+/[^/?#]+/", re.IGNORECASE)
_ACCOUNT_PARAMS = frozenset((
    "password", "passwd", "pwd", "pass", "passkey", "token", "access_token", "auth",
    "authorization", "api_key", "apikey", "key", "secret", "sig", "signature", "jwt", "hash"))


def compact_json(obj: Any) -> str:
    """The documents are fetched by players, not read by people."""
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def _parts(url: Any) -> Optional[SplitResult]:
    """``urlsplit`` of anything, or ``None`` for an address it cannot read
    (an unclosed bracket): one malformed line of a playlist is no reason to
    take the whole line-up down."""
    try:
        return urlsplit(str(url or ""))
    except ValueError:
        return None


def extension_of(url: str) -> str:
    """The file extension of an address (``ts``, ``m3u8``, ``mp4``…) or ``''``."""
    parts = _parts(url)
    last = (parts.path if parts is not None else "").rsplit("/", 1)[-1]
    ext = last.rsplit(".", 1)[-1].lower() if "." in last else ""
    return ext if ext.isalnum() and len(ext) <= 8 else ""


def muxed_extension(url: str, default: str = "mp4") -> str:
    ext = extension_of(url)
    return ext if ext in KNOWN_EXTENSIONS else default


def format_number(value: float) -> str:
    """A channel number the way playlists write it: ``12``, ``2.1``."""
    return f"{value:.10g}"


class Entry:
    """One thing a player can play (or, for ``series``, one show), with the
    ids the protocols ask for."""
    __slots__ = ("key", "sid", "kind", "item", "source", "number", "name", "group",
                 "logo", "tvg_id", "epg_id", "url", "ext", "headers", "proxied",
                 "series", "season", "episode", "episodes")

    def __init__(self, key: str, kind: str, item: Any, source: Any) -> None:
        self.key = key
        self.sid = 0
        self.kind = kind
        self.item = item
        self.source = source
        self.number = ""            # GuideNumber (live only)
        self.name = str(getattr(item, "name", "") or "")
        self.group = str(getattr(item, "group", "") or "")
        self.logo = str(getattr(item, "logo", "") or "")
        self.tvg_id = str(getattr(item, "tvg_id", "") or "")
        self.epg_id = ""
        self.url = str(getattr(item, "url", "") or "")
        self.ext = extension_of(self.url)
        self.headers: Dict[str, str] = {}
        self.proxied = False
        self.series: Any = None     # the show an episode belongs to
        self.season = 0
        self.episode = 0
        self.episodes: List[Entry] = []     # a show's playable episodes


class Catalog:
    """The Play tab's lists, indexed every way the protocols look things up."""

    def __init__(self) -> None:
        self.stamp: Any = None
        self.proxy_mode = "auto"
        self.live: List[Entry] = []
        self.movies: List[Entry] = []
        self.shows: List[Entry] = []
        self.episodes: List[Entry] = []
        self.by_sid: Dict[int, Entry] = {}
        self.by_number: Dict[str, Entry] = {}
        self.documents: Dict[str, bytes] = {}     # ready-made answers, per catalog
        self.lineups: Dict[str, bytes] = {}        # the line-up per address it is served on

    def _add(self, entry: Entry) -> None:
        """A stable stream id (the entry's key hashed), unique in this catalog."""
        sid = zlib.crc32(entry.key.encode("utf-8", "replace")) & _SID_MASK or 1
        while sid in self.by_sid:
            sid = sid % _SID_MASK + 1
        entry.sid = sid
        self.by_sid[sid] = entry

    @property
    def total(self) -> int:
        return len(self.live) + len(self.movies) + len(self.episodes)


def _account_of(source: Any) -> Tuple[str, str]:
    """The login a source goes by: an Xtream source's own, or the one in the
    address its playlist is fetched from (``…get.php?username=…&password=…``
    — how a paid list is handed out)."""
    user = str(getattr(source, "username", "") or "")
    password = str(getattr(source, "password", "") or "")
    if not (user and password):
        parts = _parts(getattr(source, "url", ""))
        query = parse_qs(parts.query if parts is not None else "")
        user = user or (query.get("username") or query.get("user") or [""])[0]
        password = password or (query.get("password") or query.get("pass")
                                or query.get("pwd") or [""])[0]
    return user, password


def _seems_embedded(url: str, source: Any) -> bool:
    """The address carries an account — a redirect would hand it to whoever
    asks (and the line-up is open to the network). Seen by the source's own
    login (in the address however it is written: encoded or as typed) and by
    the shapes paid lists use."""
    user, password = _account_of(source)
    decoded = unquote(str(url or ""))
    if user and password and user in decoded and password in decoded:
        return True
    parts = _parts(url)
    if parts is None:
        return True             # cannot be looked into: sent through this PC, never handed out
    if _ACCOUNT_PATH.match(parts.path):
        return True
    names = {name.lower() for name in parse_qs(parts.query, keep_blank_values=True)}
    return bool(names & _ACCOUNT_PARAMS)


def _loaded_sources(manager: Any) -> List[Any]:
    return [s for s in list(manager.sources)
            if s.enabled and (getattr(s, "kind", "") or "") != "local_folder"
            and manager.playlist_for(s.id) is not None]     # a media folder's paths are no TV's to play


def _stamp(manager: Any, mode: str) -> Tuple[Any, ...]:
    """What a catalog depends on: the proxy mode, each loaded source's
    content signature and size, the view rules, the guide's version."""
    return (
        mode,
        tuple((s.id, getattr(manager.playlist_for(s.id), "signature", ""),
               manager.playlist_for(s.id).total)
              for s in _loaded_sources(manager)),
        getattr(manager, "view_version", 0),
        getattr(manager.epg, "channels_version", 0),
    )


def build(manager: Any, proxy_mode: str = "auto") -> Catalog:
    """Index what the Play tab lists right now. ``proxy_mode`` decides which
    entries the server relays instead of redirecting: ``always``,
    ``never``, or ``auto`` — only what a TV could not play by itself (a
    stream that needs headers, an address that carries the account)."""
    mode = proxy_mode if proxy_mode in PROXY_MODES else "auto"
    cat = Catalog()
    cat.proxy_mode = mode
    claimed = set()                 # GuideNumbers, lowercase
    unnumbered: List[Entry] = []

    def _finish(entry: Entry) -> None:
        entry.headers = playback_headers(entry.item, entry.source)   # a relay always sends them
        if mode == "always":
            entry.proxied = True
        elif mode == "auto":
            entry.proxied = bool(entry.headers) or _seems_embedded(entry.url, entry.source)
        cat._add(entry)

    for src in _loaded_sources(manager):
        for ch in manager.items_for(SECTION_LIVE, source_id=src.id):
            if not getattr(ch, "url", ""):
                continue
            entry = Entry(str(ch.id), KIND_LIVE, ch, src)
            entry.epg_id = str(manager.epg_channel_id(entry.tvg_id, entry.name, ch) or "")
            number = visibility.channel_number(ch)
            text = format_number(number) if number is not None else ""
            if text and text.lower() not in claimed:
                entry.number = text
                claimed.add(text.lower())
            else:
                unnumbered.append(entry)
            _finish(entry)
            cat.live.append(entry)
        for mv in manager.items_for(SECTION_MOVIES, source_id=src.id):
            if not getattr(mv, "url", ""):
                continue
            entry = Entry(str(mv.id), KIND_MOVIE, mv, src)
            _finish(entry)
            cat.movies.append(entry)
        for show in manager.items_for(SECTION_SERIES, source_id=src.id):
            folder = Entry(f"series:{show.id}", KIND_SERIES, show, src)
            episodes: List[Entry] = []
            for idx, ep in enumerate(getattr(show, "episodes", None) or ()):
                url = str(getattr(ep, "url", "") or "")
                if not url:
                    continue
                entry = Entry(f"{show.id}#{idx}", KIND_EPISODE, ep, src)
                entry.series = show
                entry.season = int(getattr(ep, "season", 0) or 0)
                entry.episode = int(getattr(ep, "episode", 0) or 0)
                entry.group = str(getattr(show, "group", "") or "")
                entry.logo = str(getattr(show, "logo", "") or "")
                title = str(getattr(ep, "title", "") or getattr(ep, "name", "") or "").strip()
                entry.name = title or f"S{entry.season:02d}E{entry.episode:02d}"
                _finish(entry)
                episodes.append(entry)
                cat.episodes.append(entry)
            folder.episodes = episodes
            cat._add(folder)
            cat.shows.append(folder)

    # A channel without a usable number gets the next free one — a TV needs
    # a GuideNumber on every line of the lineup.
    nxt = 1
    for entry in unnumbered:
        while str(nxt) in claimed:
            nxt += 1
        entry.number = str(nxt)
        claimed.add(entry.number)
        nxt += 1
    cat.by_number = {entry.number: entry for entry in cat.live}
    cat.stamp = _stamp(manager, mode)
    return cat


def same_stamp(manager: Any, cat: Catalog) -> bool:
    """Whether the lists a catalog was built from are still the ones on show
    (cheap: no walk of the entries)."""
    return cat.stamp == _stamp(manager, cat.proxy_mode)


# -- HDHomeRun ------------------------------------------------------------------

def hdhr_lineup(cat: Catalog, base: str) -> List[Dict[str, Any]]:
    """``lineup.json``: one line per live channel, each pointing at this
    server's ``/auto/v<number>``."""
    out: List[Dict[str, Any]] = []
    for entry in cat.live:
        row: Dict[str, Any] = {
            "GuideNumber": entry.number,
            "GuideName": entry.name,
            "GuideSourceID": entry.epg_id or entry.tvg_id,
            "HD": 1,
            "URL": f"{base}/auto/v{entry.number}",
            "Favorite": 0,
            "DRM": 0,
            "VideoCodec": "H264",
            "AudioCodec": "AAC",
        }
        if entry.logo:
            row["ImageURL"] = entry.logo
        if entry.group:
            row["NetworkName"] = entry.group
            row["NetworkAffiliate"] = entry.group
        out.append(row)
    return out


def device_uuid(device_id: str) -> str:
    """A standards-shaped UUID (8-4-4-4-12) that stays the same for the same
    device id."""
    tail = zlib.crc32(device_id.lower().encode("utf-8")) & 0xFFFFFFFF
    return (f"{device_id.lower()[:8].lower()}-4dee-4f00-8000-"
            f"{tail:08x}{tail >> 16 & 0xFFFF:04x}")


def device_xml(friendly: str, base: str, device_id: str) -> str:
    """The UPnP device description a media server reads at ``device.xml``
    (what SSDP's LOCATION points at)."""
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<root xmlns="urn:schemas-upnp-org:device-1-0">\n'
        "  <specVersion><major>1</major><minor>0</minor></specVersion>\n"
        f"  <URLBase>{escape(base)}/</URLBase>\n"
        "  <device>\n"
        "    <deviceType>urn:schemas-upnp-org:device:MediaServer:1</deviceType>\n"
        f"    <friendlyName>{escape(friendly)}</friendlyName>\n"
        "    <manufacturer>Silicondust</manufacturer>\n"
        "    <manufacturerURL>https://www.silicondust.com</manufacturerURL>\n"
        "    <modelDescription>DeepFlux</modelDescription>\n"
        "    <modelName>HDHomeRun</modelName>\n"
        "    <modelNumber>HDHR5-4K</modelNumber>\n"
        "    <modelURL>https://deepflux.space</modelURL>\n"
        f"    <serialNumber>{escape(device_id)}</serialNumber>\n"
        f"    <UDN>uuid:{device_uuid(device_id)}</UDN>\n"
        "  </device>\n"
        "</root>\n"
    )


def discover_json(friendly: str, base: str, device_id: str, tuners: int) -> Dict[str, Any]:
    """``discover.json`` — the HDHomeRun's own discovery document."""
    return {
        "FriendlyName": friendly,
        "Manufacturer": "Silicondust",
        "ModelNumber": "HDHR5-4K",
        "FirmwareName": "hdhomerun_atsc",
        "FirmwareVersion": "20261227",
        "DeviceID": device_id,
        "DeviceAuth": device_id.lower(),
        "IsLegacy": False,
        "BaseURL": base,
        "LineupURL": f"{base}/lineup.json",
        "TunerCount": tuners,
        "HTTPPort": int(urlsplit(base).port or 80),
    }


def lineup_status(found: int) -> Dict[str, Any]:
    return {"ScanInProgress": "false", "ScanPossible": "false", "Source": "Cable",
            "SourceList": ["Cable"], "Found": found}


# -- Xtream Codes ----------------------------------------------------------------

def _category_id(name: str) -> str:
    return str(zlib.crc32((name or "").encode("utf-8", "replace")) & 0xFFFFFFF or 1)


def xtream_categories(entries: List[Entry]) -> List[Dict[str, Any]]:
    groups = sorted({entry.group for entry in entries if entry.group}, key=str.lower)
    return [{"category_id": _category_id(g), "category_name": g, "parent_id": 0}
            for g in groups]


def xtream_live(cat: Catalog) -> List[Dict[str, Any]]:
    return [{
        "num": str(i + 1),
        "name": entry.name,
        "stream_type": "live",
        "stream_id": entry.sid,
        "stream_icon": entry.logo,
        "epg_channel_id": entry.epg_id,
        "added": "0",
        "category_id": _category_id(entry.group),
        "category_name": entry.group,
        "custom_sid": "",
        "tv_archive": 0,
        "direct_source": "",
    } for i, entry in enumerate(cat.live)]


def _vod_row(entry: Entry, num: int) -> Dict[str, Any]:
    return {
        "num": str(num),
        "name": entry.name,
        "stream_type": "movie",
        "stream_id": entry.sid,
        "stream_icon": str(getattr(entry.item, "poster", "") or entry.logo),
        "rating": str(getattr(entry.item, "rating", "") or ""),
        "added": "0",
        "category_id": _category_id(entry.group),
        "category_name": entry.group,
        "container_extension": muxed_extension(entry.url),
        "custom_sid": "",
        "direct_source": "",
    }


def xtream_vod(cat: Catalog) -> List[Dict[str, Any]]:
    return [_vod_row(entry, i + 1) for i, entry in enumerate(cat.movies)]


def xtream_vod_info(entry: Entry) -> Dict[str, Any]:
    row = _vod_row(entry, 1)
    return {"info": {
        "name": entry.name,
        "o_name": entry.name,
        "cover_big": row["stream_icon"],
        "movie_image": row["stream_icon"],
        "release_date": str(getattr(entry.item, "year", "") or ""),
        "episode_run_time": "",
        "rating": row["rating"],
        "description": str(getattr(entry.item, "synopsis", "") or ""),
        "genre": ", ".join(getattr(entry.item, "genres", None) or []),
        "cast": "",
        "director": "",
        "youtube_trailer": "",
    }, "movie_data": {k: row[k] for k in ("stream_id", "name", "added", "category_id",
                                           "container_extension", "custom_sid", "direct_source")}}


def _show_info(show: Any) -> Dict[str, Any]:
    return {
        "name": str(getattr(show, "name", "") or ""),
        "cover": str(getattr(show, "logo", "") or getattr(show, "poster", "") or ""),
        "plot": str(getattr(show, "synopsis", "") or ""),
        "cast": "",
        "director": "",
        "genre": ", ".join(getattr(show, "genres", None) or []),
        "release_date": str(getattr(show, "year", "") or ""),
        "rating": str(getattr(show, "rating", "") or ""),
        "youtube_trailer": "",
        "episode_run_time": "",
        "category_id": _category_id(str(getattr(show, "group", "") or "")),
        "category_name": str(getattr(show, "group", "") or ""),
    }


def xtream_series(cat: Catalog) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for num, folder in enumerate(cat.shows, 1):
        if not folder.episodes:
            continue
        info = _show_info(folder.item)
        out.append({
            "num": str(num),
            "name": info["name"],
            "series_id": folder.sid,
            "stream_icon": info["cover"],
            "rating": info["rating"],
            "added": "0",
            "category_id": info["category_id"],
            "category_name": info["category_name"],
            "cover": info["cover"],
            "plot": info["plot"],
            "cast": "",
            "director": "",
            "genre": info["genre"],
            "release_date": info["release_date"],
            "last_modified": "0",
            "episode_run_time": "",
            "youtube_trailer": "",
        })
    return out


def xtream_series_info(folder: Entry) -> Dict[str, Any]:
    """``get_series_info``: the show's details and its episodes per season,
    each with the id its ``/series`` address is played by."""
    info = _show_info(folder.item)
    seasons: Dict[str, List[Dict[str, Any]]] = {}
    for entry in folder.episodes:
        seasons.setdefault(str(entry.season), []).append({
            "id": str(entry.sid),
            "episode_num": str(entry.episode),
            "name": entry.name,
            "title": entry.name,
            "container_extension": muxed_extension(entry.url),
            "info": {
                "release_date": info["release_date"],
                "plot": info["plot"],
                "duration_secs": "0",
                "cast": "",
                "director": "",
                "genre": info["genre"],
                "country": "",
                "backdrop_path": [],
            },
            "direct_source": "",
        })
    return {"info": info,
            "seasons": [{"season_num": s, "season": s, "cover": info["cover"], "plot": ""}
                        for s in sorted(seasons, key=int)],
            "episodes": seasons}


def xtream_m3u(cat: Catalog, base: str, username: str, password: str,
               output: str = "ts") -> str:
    """``get.php`` — the live and movie lists as one M3U playlist whose
    addresses point at this server."""
    ext = output if output in ("ts", "m3u8") else "ts"
    creds = f"{username}/{password}"

    def _line(entry: Entry, kind: str, path_ext: str) -> str:
        name = entry.name.replace('"', "").replace("\n", " ")
        group = entry.group.replace('"', "").replace("\n", " ")
        logo = entry.logo.replace('"', "")
        return (f'#EXTINF:-1 tvg-id="{entry.epg_id}" tvg-name="{name}" group-title="{group}" '
                f'tvg-logo="{logo}",{name}\n{base}/{kind}/{creds}/{entry.sid}.{path_ext}')

    out = ["#EXTM3U"]
    out.extend(_line(entry, "live", ext) for entry in cat.live)
    out.extend(_line(entry, "movie", muxed_extension(entry.url)) for entry in cat.movies)
    return "\n".join(out) + "\n"


def player_api_document(host: str, port: int, username: str, password: str,
                        max_streams: int, timezone: str) -> Dict[str, Any]:
    """What ``player_api.php`` answers to a correct login."""
    now = time.time()
    clock = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now))
    return {
        "user_info": {
            "username": username,
            "password": password,
            "message": "",
            "auth": 1,
            "status": "Active",
            "exp_date": "0",
            "created_at": 0,
            "is_trial": "0",
            "active_cons": "0",
            "max_connections": str(max_streams),
            "allowed_output_formats": ["ts", "m3u8", "rtmp"],
        },
        "server_info": {
            "url": host,
            "port": str(port),
            "https_port": "443",
            "server_protocol": "http",
            "rtmp_port": "1935",
            "timezone": timezone,
            "timezone_now": clock,
            "timestamp_now": int(now),
            "time_now": clock,
        },
    }


def epg_listings(rows: List[Dict[str, Any]], channel_id: str) -> Dict[str, Any]:
    """``get_short_epg`` / ``get_simple_data_table`` from the EPG cache's
    programme rows."""
    now = int(time.time())
    out = []
    for row in rows:
        start, end = int(row["start"]), int(row["end"])
        out.append({
            "id": f"{channel_id}-{start}",
            "epg_id": channel_id,
            "title": str(row.get("title", "") or ""),
            "lang": "",
            "start": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(start)),
            "end": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(end)),
            "description": str(row.get("desc", "") or ""),
            "channel_id": channel_id,
            "start_timestamp": start,
            "stop_timestamp": end,
            "now": 1 if start <= now < end else 0,
            "shift": 0,
        })
    return {"epg_listings": out}


# -- XMLTV ------------------------------------------------------------------------

def xmltv_time(ts: float) -> str:
    """``YYYYMMDDHHMMSS +HHMM`` in this PC's timezone."""
    t = time.localtime(ts)
    offset = -time.altzone if t.tm_isdst else -time.timezone
    sign = "+" if offset >= 0 else "-"
    offset = abs(offset)
    return (f"{t.tm_year:04d}{t.tm_mon:02d}{t.tm_mday:02d}{t.tm_hour:02d}"
            f"{t.tm_min:02d}{t.tm_sec:02d} {sign}{offset // 3600:02d}{offset % 3600 // 60:02d}")


def xmltv(catalog: Catalog, lookup: Callable[[Entry], List[Dict[str, Any]]],
          max_rows: int = XMLTV_MAX_ROWS) -> str:
    """The guide of the live channels as XMLTV. ``lookup(entry)`` returns the
    EPG cache's programme rows for the entry's guide channel. A channel the
    guides have nothing for is left out — no placeholders. ``max_rows``
    bounds the whole guide however many channels there are (on a line-up of
    tens of thousands of guided channels it would otherwise be hundreds of
    megabytes): once it is used up, the channels after are left out too."""
    guided: List[Entry] = []
    seen = set()
    for entry in catalog.live:
        if entry.epg_id and entry.epg_id not in seen:
            seen.add(entry.epg_id)
            guided.append(entry)
    listings: List[Tuple[Entry, List[Dict[str, Any]]]] = []
    budget = max(0, int(max_rows))
    for entry in guided:
        if budget <= 0:
            break
        rows = list(lookup(entry))
        if len(rows) > budget:
            rows = rows[:budget]
        budget -= len(rows)
        listings.append((entry, rows))
        if budget <= 0:
            break
    out = ['<?xml version="1.0" encoding="UTF-8"?>',
           '<tv generator-info-name="DeepFlux" generator-info-url="https://deepflux.space">']
    for entry, _rows in listings:
        label = f"{entry.number} {entry.name}" if entry.number else entry.name
        out.append(f"  <channel id={quoteattr(entry.epg_id)}>")
        out.append(f"    <display-name>{escape(label)}</display-name>")
        out.append(f"    <display-name>{escape(entry.name)}</display-name>")
        if entry.number:
            out.append(f"    <lcn>{escape(entry.number)}</lcn>")
        if entry.logo:
            out.append(f"    <icon src={quoteattr(entry.logo)}/>")
        out.append("  </channel>")
    for entry, rows in listings:
        for row in rows:
            out.append(f'  <programme start="{xmltv_time(int(row["start"]))}" '
                       f'stop="{xmltv_time(int(row["end"]))}" channel={quoteattr(entry.epg_id)}>')
            out.append(f"    <title>{escape(str(row.get('title', '') or ''))}</title>")
            if row.get("desc"):
                out.append(f"    <desc>{escape(str(row['desc']))}</desc>")
            out.append("  </programme>")
    out.append("</tv>")
    return "\n".join(out) + "\n"
