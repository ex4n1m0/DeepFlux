"""SQLite cache for the IPTV subsystem.

Stores parsed playlists, metadata, EPG, favorites, and recently-watched so
restarts are instant and network failures degrade gracefully. Reuses the
app's data directory (``~/.deeptorrent``).

The cache is thread-safe via a per-thread connection backed by a single file.
Write-heavy operations use a single transaction to keep things fast.
"""
from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

# --- per-channel guide reads -------------------------------------------------
# Every "what is on now" read filters on channel_id alone. The epg primary key
# is (url, channel_id, start), and with url unconstrained SQLite cannot use it
# — so each lookup was a FULL TABLE SCAN. Measured 2026-12-12 on a real
# 278,328-programme guide: 65 ms per query, two per visible live tile, all on
# the GUI thread (the grid: a 2-4 s freeze per scroll/section switch and per
# minute; the list view: per ROW, 2 min 15 s frozen for one 5,351-channel
# source). With this index the same query takes 6 us.
_EPG_CHANNEL_INDEX = "idx_epg_channel_start"
_EPG_CHANNEL_INDEX_SQL = (
    f"CREATE INDEX IF NOT EXISTS {_EPG_CHANNEL_INDEX} ON epg(channel_id, start)")
# The one-time background build waits this long before asking for the write
# lock, so the startup sweep's first reads are never queued behind it.
_EPG_INDEX_BUILD_DELAY = 1.0
_EPG_INDEX_FAST_ATTEMPTS = 6   # the failed attempt that gets logged at WARNING

# --- playlist payload codec --------------------------------------------------
# A big provider's cached payload is tens of MB. Decoding or encoding it in
# ONE json call is ONE C call that holds the GIL for its whole duration
# (measured 2026-12-12 on a real 51.9 MB / 78k-entry payload: json.loads
# 0.64 s, json.dumps 0.44 s) — every other thread, the GUI included, is frozen
# for that long and no switch interval can interrupt a C call. Both directions
# therefore work in small pieces: a list is encoded one element per call and a
# stored object is decoded one list element per call. What remains whole is
# the final string assembly and SQLite's own UTF-8 conversion on bind and
# fetch — plain copies of ~10-30 ms each, against 440-640 ms for the one-shot
# calls. The on-disk format is unchanged (exactly json.dumps output), so
# existing caches need no migration.
_sleep = time.sleep           # module-level seam for the retry-loop tests
_json_encoder = json.JSONEncoder(ensure_ascii=False)
_json_scanner = getattr(json.JSONDecoder(), "scan_once", None)
_JSON_WS = re.compile(r"[ \t\n\r]*")


_SCHEMA = """
CREATE TABLE IF NOT EXISTS playlists (
    source_id TEXT PRIMARY KEY,
    updated_at REAL NOT NULL,
    url_tvg TEXT,
    payload TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS metadata (
    key TEXT PRIMARY KEY,           -- "<section>:<clean_title>:<year>"
    section TEXT,
    title TEXT,
    year TEXT,
    provider TEXT,
    updated_at REAL,
    payload TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS epg (
    channel_id TEXT,                -- tvg-id
    start INTEGER,
    "end" INTEGER,
    title TEXT,
    "desc" TEXT,
    url TEXT DEFAULT '',            -- which XMLTV source this row came from
    PRIMARY KEY (url, channel_id, start)
);

CREATE TABLE IF NOT EXISTS epg_meta (
    url TEXT PRIMARY KEY,
    updated_at REAL,
    channel_count INTEGER
);

-- The guide's own <channel> directory (id + display name). Needed for
-- name-based matching: playlists without matching tvg-ids still get EPG by
-- normalizing their channel names against these display names.
CREATE TABLE IF NOT EXISTS epg_channels (
    url TEXT,
    channel_id TEXT,
    name TEXT,
    PRIMARY KEY (url, channel_id)
);

-- Every name the guides give a channel (a <channel> may list several
-- <display-name>s). epg_channels keeps the FIRST one per channel — the
-- name matching asks first; this table keeps them all, so a playlist
-- channel named after another spelling still finds its guide.
CREATE TABLE IF NOT EXISTS epg_channel_names (
    url TEXT,
    channel_id TEXT,
    name TEXT,
    PRIMARY KEY (url, channel_id, name)
);

CREATE TABLE IF NOT EXISTS favorites (
    source_id TEXT,
    item_id TEXT,
    section TEXT,
    PRIMARY KEY (source_id, item_id)
);

CREATE TABLE IF NOT EXISTS recent (
    source_id TEXT,
    item_id TEXT,
    section TEXT,
    name TEXT,
    url TEXT,
    watched_at REAL,
    PRIMARY KEY (source_id, item_id)
);

CREATE INDEX IF NOT EXISTS idx_recent_time ON recent(watched_at DESC);

-- Durable VOD/episode playback state. Kept separate from ``recent`` because
-- opening an item and actually watching it are different events.
CREATE TABLE IF NOT EXISTS watch_progress (
    source_id TEXT NOT NULL,
    item_id TEXT NOT NULL,
    position_seconds REAL NOT NULL DEFAULT 0,
    duration_seconds REAL NOT NULL DEFAULT 0,
    watched INTEGER NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (source_id, item_id)
);

-- Per-entry manual metadata overrides (the DetailPanel "Identify" picker and
-- the on-demand AI translation write here). USER DATA, like favorites: a
-- metadata cache clear must never wipe a human-picked match. Keyed by the
-- entry id (models.make_id = "<source_id>::<sha1[:16]>"), NOT by title —
-- the same title in two sources can be different videos.
CREATE TABLE IF NOT EXISTS metadata_overrides (
    source_id TEXT NOT NULL,
    item_id TEXT NOT NULL,
    payload TEXT NOT NULL,
    updated_at REAL NOT NULL,
    PRIMARY KEY (source_id, item_id)
);

-- Stream check results (iptv.health): the last verdict per entry. Derived
-- data — a check re-creates it — so "clear everything" takes it too.
CREATE TABLE IF NOT EXISTS stream_health (
    source_id TEXT NOT NULL,
    item_id TEXT NOT NULL,
    status TEXT NOT NULL,
    http INTEGER,
    latency_ms INTEGER NOT NULL DEFAULT 0,
    detail TEXT NOT NULL DEFAULT '',
    checked_at REAL NOT NULL,
    PRIMARY KEY (source_id, item_id)
);

CREATE INDEX IF NOT EXISTS idx_stream_health_source ON stream_health(source_id);
"""


def _encode_list(value: list) -> str:
    """``json.dumps(value, ensure_ascii=False)`` for a top-level list, with
    ONE encoder call per element.

    One C call holds the GIL for its whole duration, so no encoder call may
    cover more than one element — the bound has to be on SIZE, not on the
    element count: the big provider's ``series`` list is 6,654 entries of up
    to 258 KB each, and fixed 2,000-entry chunks were up to 10.5 MB and
    102 ms per call (measured 2026-12-12). One element is ~2 ms. The join is
    a single C call as well, but between its elements it runs the encoder
    (Python code), where another thread can take the GIL; only the final
    copy is uninterruptible. The brackets are spliced into that same join —
    ``"[" + body + "]"`` would copy the whole list twice more."""
    return "".join(("[", ", ".join(map(_json_encoder.encode, value)), "]"))


def _dumps_payload(payload: Dict[str, Any]) -> str:
    """``json.dumps(payload, ensure_ascii=False)``, encoded in small pieces.

    Byte-identical to the one-shot call for the payloads we write (string
    keys, list/scalar values). Lists go through :func:`_encode_list`, and the
    top level is assembled from the pieces without copying them again."""
    if not all(isinstance(k, str) for k in payload):
        return json.dumps(payload, ensure_ascii=False)  # non-string keys: let json coerce
    enc = _json_encoder.encode
    parts: List[str] = ["{"]
    for n, (key, value) in enumerate(payload.items()):
        parts.append(f"{enc(key)}: " if n == 0 else f", {enc(key)}: ")
        parts.append(_encode_list(value) if isinstance(value, list) else enc(value))
    parts.append("}")
    return "".join(parts)


def _loads_payload(text: str) -> Dict[str, Any]:
    """``json.loads(text)`` for a playlist payload, decoded in small pieces.

    Only the top level is walked by hand; each list element is handed to the
    stdlib scanner whole. ``scan_once`` returns ``(value, end)`` for the JSON
    value starting at ``end`` and — unlike ``raw_decode`` — tolerates more
    text after it. Raises ValueError on anything that is not a well-formed
    JSON object (the caller treats that as no cache, same as a corrupt dump).
    """
    if _json_scanner is None:  # pragma: no cover - stdlib always exposes it
        return json.loads(text)
    n = len(text)
    ws = _JSON_WS.match

    def bad(what: str) -> ValueError:
        return ValueError(f"playlist payload is not valid JSON ({what})")

    i = ws(text, 0).end()
    if i >= n or text[i] != "{":
        raise bad("not an object")
    i = ws(text, i + 1).end()
    out: Dict[str, Any] = {}
    after_comma = False
    while True:
        if i < n and text[i] == "}" and not after_comma:
            if ws(text, i + 1).end() != n:
                raise bad("trailing data after the object")
            return out
        try:
            key, i = _json_scanner(text, i)
        except StopIteration as exc:
            raise bad("expected a key") from None
        if not isinstance(key, str):  # json.loads only accepts string keys
            raise bad("key is not a string")
        after_comma = False  # a member followed the comma, as required
        i = ws(text, i).end()
        if i >= n or text[i] != ":":
            raise bad("expected ':'")
        i = ws(text, i + 1).end()
        if i < n and text[i] == "[":
            i = ws(text, i + 1).end()
            items: List[Any] = []
            while True:
                if i >= n:
                    raise bad("unterminated list")
                if text[i] == "]":
                    i += 1
                    break
                try:
                    obj, i = _json_scanner(text, i)
                except StopIteration:
                    raise bad("expected a list element")
                items.append(obj)
                i = ws(text, i).end()
                if i < n and text[i] == ",":
                    i = ws(text, i + 1).end()
                    if i < n and text[i] == "]":
                        raise bad("trailing comma in a list")  # json rejects [1,]
                elif not (i < n and text[i] == "]"):
                    raise bad("expected ',' or ']'")
            out[key] = items
        else:
            try:
                out[key], i = _json_scanner(text, i)
            except StopIteration:
                raise bad("expected a value")
        i = ws(text, i).end()
        if i < n and text[i] == ",":
            i = ws(text, i + 1).end()
            after_comma = True  # a member MUST follow: json rejects {"a":1,}
        elif not (i < n and text[i] == "}"):
            raise bad("expected ',' or '}'")


class IPTVCache:
    """Thin SQLite wrapper used across the IPTV subsystem."""

    def __init__(self, data_dir: str) -> None:
        self.data_dir = data_dir
        os.makedirs(self.data_dir, exist_ok=True)
        self.db_path = os.path.join(self.data_dir, "iptv_cache.sqlite3")
        self._local = threading.local()
        self._init_lock = threading.Lock()
        # False only while a one-time background build of the guide index is
        # still pending on an existing database (see _init_schema).
        self._epg_index_ready = True
        self._init_schema()

    @property
    def epg_index_ready(self) -> bool:
        """True once per-channel guide reads are indexed (cheap). While this is
        False the manager answers "no guide data" instead of scanning the whole
        table per tile — see :attr:`IPTVManager.epg_now_next_for`."""
        return self._epg_index_ready

    # -- connection handling -------------------------------------------------
    def _conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self.db_path, timeout=30, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            self._local.conn = conn
        return conn

    def _init_schema(self) -> None:
        with self._init_lock:
            conn = self._conn()
            conn.executescript(_SCHEMA)
            # Migration: older databases lack the epg.url column.
            cols = {r[1] for r in conn.execute("PRAGMA table_info(epg)").fetchall()}
            if "url" not in cols:
                conn.execute("ALTER TABLE epg ADD COLUMN url TEXT DEFAULT ''")
            # Migration: the original PK (channel_id, start) made concurrent
            # guides OVERWRITE each other's rows for shared tvg-ids (global
            # epg_url + per-source url_tvg is a supported configuration) —
            # rebuild the table with url in the key (review 2026-09-15).
            row = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name='epg'"
            ).fetchone()
            if row and "PRIMARY KEY (channel_id, start)" in (row[0] or ""):
                conn.executescript("""
                    ALTER TABLE epg RENAME TO epg_old_pk;
                    CREATE TABLE epg (
                        channel_id TEXT,
                        start INTEGER,
                        "end" INTEGER,
                        title TEXT,
                        "desc" TEXT,
                        url TEXT DEFAULT '',
                        PRIMARY KEY (url, channel_id, start)
                    );
                    INSERT OR REPLACE INTO epg SELECT * FROM epg_old_pk;
                    DROP TABLE epg_old_pk;
                """)

            # ``CREATE TABLE IF NOT EXISTS`` handles databases predating watch
            # progress. These additive checks also make upgrades safe from
            # short-lived development schemas that had only some columns.
            progress_cols = {
                r[1] for r in conn.execute(
                    "PRAGMA table_info(watch_progress)").fetchall()
            }
            progress_migrations = {
                "position_seconds": "REAL NOT NULL DEFAULT 0",
                "duration_seconds": "REAL NOT NULL DEFAULT 0",
                "watched": "INTEGER NOT NULL DEFAULT 0",
                "updated_at": "REAL NOT NULL DEFAULT 0",
            }
            for name, declaration in progress_migrations.items():
                if name not in progress_cols:
                    conn.execute(
                        f"ALTER TABLE watch_progress ADD COLUMN {name} {declaration}"
                    )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_watch_progress_updated "
                "ON watch_progress(updated_at DESC)"
            )
            # Guide index (see _EPG_CHANNEL_INDEX_SQL). Instant on an empty
            # table — every fresh database. On an existing guide it is a
            # one-time sort of the whole table (0.3 s per 278k rows), which
            # must NOT run here: this runs on the GUI thread that constructs
            # the manager. A background thread builds it instead, and until it
            # lands the manager skips the per-tile reads rather than scan.
            if not self._epg_index_exists(conn):
                if conn.execute("SELECT 1 FROM epg LIMIT 1").fetchone() is None:
                    conn.execute(_EPG_CHANNEL_INDEX_SQL)
                else:
                    self._epg_index_ready = False
            conn.commit()
        if not self._epg_index_ready:
            self._build_epg_index_async()

    @staticmethod
    def _epg_index_exists(conn: sqlite3.Connection) -> bool:
        return conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='index' AND name=?",
            (_EPG_CHANNEL_INDEX,)).fetchone() is not None

    def ensure_epg_index(self) -> None:
        """Create the guide index if it is missing (idempotent). Worker threads
        only — on a populated table this is a whole-table sort under the write
        lock. Called after every guide save, which is the natural moment: the
        rows were just rewritten anyway."""
        conn = self._conn()
        if not self._epg_index_exists(conn):
            conn.execute(_EPG_CHANNEL_INDEX_SQL)
            conn.commit()
        self._epg_index_ready = True

    def _build_epg_index_async(self) -> None:
        """One-time migration for databases created before the guide index: a
        daemon thread runs :meth:`_build_epg_index_loop`."""
        try:
            threading.Thread(target=self._build_epg_index_loop,
                             name="iptv-epg-index", daemon=True).start()
        except RuntimeError:
            # "can't start new thread". This runs from the GUI thread that
            # builds the Play tab: constructing the cache must not fail —
            # build inline, once (0.3 s per 278k rows), instead.
            try:
                self.ensure_epg_index()
            except sqlite3.Error:
                logger.debug("EPG index build failed inline (database busy)",
                             exc_info=True)

    def _build_epg_index_loop(self) -> None:
        """Try until the guide index exists. Never gives up.

        Without the index the manager answers "no guide data" (see
        IPTVManager._epg_reads_ready), and nothing else retries: a concurrent
        writer (guide/playlist save) can hold the lock longer than SQLite's
        busy timeout, and a full or read-only database fails on every launch
        — the guide would stay hidden for the whole session (independent
        reviews 2026-12-12). The delay grows 5, 10, 15 ... s up to a minute
        for the rest of the session, so once the disk has room again the
        guide comes back without a restart; one WARNING at attempt
        ``_EPG_INDEX_FAST_ATTEMPTS``, DEBUG before and after it. The first
        delay lets the startup sweep finish reading before the build takes
        the write lock."""
        _sleep(_EPG_INDEX_BUILD_DELAY)
        attempt = 0
        while True:
            if self._epg_index_ready:  # a guide save may have got there first
                return
            attempt += 1
            try:
                self.ensure_epg_index()
                logger.info("EPG guide index ready")
                return
            except Exception as exc:  # sqlite errors, and anything else:
                # this thread has no caller to report to
                delay = min(5.0 * attempt, 60.0)
                log = logger.warning if attempt == _EPG_INDEX_FAST_ATTEMPTS else logger.debug
                log("EPG guide index build attempt %d failed: %s — guide data stays "
                    "hidden until it succeeds; retrying in %.0f s", attempt, exc, delay)
                _sleep(delay)

    def close(self) -> None:
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            conn.close()
            self._local.conn = None

    # -- playlists -----------------------------------------------------------
    def save_playlist(self, source_id: str, payload: Dict[str, Any], url_tvg: str = "") -> None:
        conn = self._conn()
        conn.execute(
            "INSERT OR REPLACE INTO playlists(source_id, updated_at, url_tvg, payload) VALUES(?,?,?,?)",
            (source_id, time.time(), url_tvg, _dumps_payload(payload)),
        )
        conn.commit()

    def load_playlist(self, source_id: str) -> Optional[Dict[str, Any]]:
        row = self._conn().execute(
            "SELECT payload FROM playlists WHERE source_id=?", (source_id,)
        ).fetchone()
        if row is None:
            return None
        try:
            return _loads_payload(row["payload"])
        except Exception:
            # Treated as no cache (the source is reloaded); a multi-MB cache
            # that is silently discarded on every launch would be invisible
            # without this line.
            logger.debug("Cached playlist payload for %s is unreadable",
                         source_id, exc_info=True)
            return None

    def playlist_age(self, source_id: str) -> Optional[float]:
        row = self._conn().execute(
            "SELECT updated_at FROM playlists WHERE source_id=?", (source_id,)
        ).fetchone()
        return row["updated_at"] if row else None

    # -- metadata ------------------------------------------------------------
    def save_metadata(self, key: str, section: str, title: str, year: str, provider: str, payload: Dict[str, Any]) -> None:
        conn = self._conn()
        conn.execute(
            "INSERT OR REPLACE INTO metadata(key, section, title, year, provider, updated_at, payload) "
            "VALUES(?,?,?,?,?,?,?)",
            (key, section, title, year, provider, time.time(), json.dumps(payload, ensure_ascii=False)),
        )
        conn.commit()

    def load_metadata(self, key: str) -> Optional[Dict[str, Any]]:
        row = self._conn().execute("SELECT payload FROM metadata WHERE key=?", (key,)).fetchone()
        if row is None:
            return None
        try:
            return json.loads(row["payload"])
        except Exception:
            return None

    def metadata_count(self) -> int:
        row = self._conn().execute("SELECT COUNT(*) AS n FROM metadata").fetchone()
        return int(row["n"]) if row else 0

    def clear_metadata(self) -> int:
        """Delete every metadata row (lookups AND negative-cache entries).

        Scoped to the metadata table only — playlists, EPG, favorites and
        watch history are user data and survive a cache clear."""
        cur = self._conn().execute("DELETE FROM metadata")
        self._conn().commit()
        return cur.rowcount

    def vacuum(self) -> None:
        """Reclaim freed pages. Big deletes (clear_metadata) otherwise leave
        the .sqlite3 file at its high-water mark forever."""
        try:
            self._conn().execute("VACUUM")
        except sqlite3.Error as exc:
            logger.debug("VACUUM failed: %s", exc)

    # -- EPG -----------------------------------------------------------------
    def save_epg(self, url: str, programs: List[Dict[str, Any]],
                 channels: Optional[List[tuple]] = None) -> None:
        conn = self._conn()
        # Only replace rows belonging to this EPG source — other sources'
        # programs must survive an update.
        conn.execute("DELETE FROM epg WHERE url=?", (url,))
        rows = [
            (p["channel_id"], int(p["start"]), int(p["end"]), p.get("title", ""), p.get("desc", ""), url)
            for p in programs
        ]
        conn.executemany(
            "INSERT OR REPLACE INTO epg(channel_id, start, \"end\", title, \"desc\", url) VALUES(?,?,?,?,?,?)",
            rows,
        )
        if channels is not None:
            # `channels` lists each channel's primary (first) name first and
            # its other names after it: the primary lands in epg_channels
            # (what name matching asks first), every name in epg_channel_names.
            primary: Dict[str, str] = {}
            named: List[tuple] = []
            for cid, name in channels:
                name = name or ""
                primary.setdefault(cid, name)
                if name:
                    named.append((url, cid, name))
            conn.execute("DELETE FROM epg_channels WHERE url=?", (url,))
            conn.execute("DELETE FROM epg_channel_names WHERE url=?", (url,))
            conn.executemany(
                "INSERT OR REPLACE INTO epg_channels(url, channel_id, name) VALUES(?,?,?)",
                [(url, cid, nm) for cid, nm in primary.items()],
            )
            conn.executemany(
                "INSERT OR IGNORE INTO epg_channel_names(url, channel_id, name) VALUES(?,?,?)",
                named,
            )
        conn.execute(
            "INSERT OR REPLACE INTO epg_meta(url, updated_at, channel_count) VALUES(?,?,?)",
            (url, time.time(), len({r[0] for r in rows})),
        )
        conn.commit()
        # Idempotent no-op once the index exists; the retry path for a database
        # whose one-time background build (see _build_epg_index_async) lost
        # against the write lock. The guide itself is already committed, so a
        # failure here must not turn the update into a reported failure.
        try:
            self.ensure_epg_index()
        except sqlite3.Error:
            logger.debug("EPG index ensure deferred (database busy)", exc_info=True)

    def epg_has_channel(self, channel_id: str) -> bool:
        row = self._conn().execute(
            "SELECT 1 FROM epg WHERE channel_id=? LIMIT 1", (channel_id,)
        ).fetchone()
        return row is not None

    def epg_channels(self) -> List[tuple]:
        """Every (channel_id, display_name) the guides declare, all sources."""
        return [
            (r["channel_id"], r["name"])
            for r in self._conn().execute(
                "SELECT channel_id, name FROM epg_channels"
            ).fetchall()
        ]

    def epg_channel_names(self) -> List[tuple]:
        """(channel_id, name) for EVERY name the guides give a channel,
        primaries first: all rows of ``epg_channels`` in their stored order,
        then each channel's other names. A guide cached before the names
        table existed contributes its one name — as before."""
        conn = self._conn()
        out = [
            (r["channel_id"], r["name"])
            for r in conn.execute("SELECT channel_id, name FROM epg_channels").fetchall()
        ]
        seen = set(out)
        for r in conn.execute(
            "SELECT channel_id, name FROM epg_channel_names ORDER BY rowid"
        ).fetchall():
            pair = (r["channel_id"], r["name"])
            if pair not in seen:
                seen.add(pair)
                out.append(pair)
        return out

    def epg_programmes(self, channel_id: str, from_ts: float, to_ts: float,
                       limit: int = 30) -> List[Dict[str, Any]]:
        """Programmes overlapping [from_ts, to_ts), start order — the guide view."""
        return [
            {"start": r["start"], "end": r["end"], "title": r["title"],
             "desc": r["desc"]}
            for r in self._conn().execute(
                "SELECT start, \"end\", title, \"desc\" FROM epg "
                "WHERE channel_id=? AND \"end\">? AND start<? "
                "ORDER BY start LIMIT ?",
                (channel_id, from_ts, to_ts, limit),
            ).fetchall()
        ]

    def epg_age(self, url: str) -> Optional[float]:
        """updated_at of the last successful fetch for ``url``, else None."""
        row = self._conn().execute(
            "SELECT updated_at FROM epg_meta WHERE url=?", (url,)
        ).fetchone()
        return row["updated_at"] if row else None

    def epg_now_next(self, channel_id: str, now: Optional[float] = None) -> Dict[str, Any]:
        """Now/next titles plus their epoch times.

        The epoch fields let the UI render programme times in the SYSTEM local
        timezone (``time.localtime``) — the XMLTV offsets are already baked in
        at parse time, so the display always matches the user's clock."""
        now = now or time.time()
        row = self._conn().execute(
            "SELECT title, start, \"end\" FROM epg WHERE channel_id=? AND start<=? AND \"end\">? "
            "ORDER BY start LIMIT 1",
            (channel_id, now, now),
        ).fetchone()
        nxt = self._conn().execute(
            "SELECT title, start, \"end\" FROM epg WHERE channel_id=? AND start>? ORDER BY start LIMIT 1",
            (channel_id, now),
        ).fetchone()
        return {
            "now": row["title"] if row else "",
            "next": nxt["title"] if nxt else "",
            "now_start": row["start"] if row else 0,
            "now_end": row["end"] if row else 0,
            "next_start": nxt["start"] if nxt else 0,
            "next_end": nxt["end"] if nxt else 0,
        }

    # -- favorites -----------------------------------------------------------
    def add_favorite(self, source_id: str, item_id: str, section: str) -> None:
        self._conn().execute(
            "INSERT OR IGNORE INTO favorites(source_id, item_id, section) VALUES(?,?,?)",
            (source_id, item_id, section),
        )
        self._conn().commit()

    def remove_favorite(self, source_id: str, item_id: str) -> None:
        self._conn().execute(
            "DELETE FROM favorites WHERE source_id=? AND item_id=?", (source_id, item_id)
        )
        self._conn().commit()

    def favorites(self, source_id: str) -> List[tuple]:
        return [
            (r["item_id"], r["section"])
            for r in self._conn().execute(
                "SELECT item_id, section FROM favorites WHERE source_id=?", (source_id,)
            ).fetchall()
        ]

    def is_favorite(self, source_id: str, item_id: str) -> bool:
        row = self._conn().execute(
            "SELECT 1 FROM favorites WHERE source_id=? AND item_id=?", (source_id, item_id)
        ).fetchone()
        return row is not None

    # -- manual metadata overrides (Identify picker / AI translation) --------
    def add_override(self, source_id: str, item_id: str, payload: Dict[str, Any]) -> None:
        """Upsert the manual override payload for one entry (user data)."""
        self._conn().execute(
            "INSERT OR REPLACE INTO metadata_overrides"
            "(source_id, item_id, payload, updated_at) VALUES(?,?,?,?)",
            (source_id, item_id, json.dumps(payload, ensure_ascii=False), time.time()),
        )
        self._conn().commit()

    def remove_override(self, source_id: str, item_id: str) -> None:
        self._conn().execute(
            "DELETE FROM metadata_overrides WHERE source_id=? AND item_id=?",
            (source_id, item_id),
        )
        self._conn().commit()

    def get_override(self, source_id: str, item_id: str) -> Optional[Dict[str, Any]]:
        row = self._conn().execute(
            "SELECT payload FROM metadata_overrides WHERE source_id=? AND item_id=?",
            (source_id, item_id),
        ).fetchone()
        if row is None:
            return None
        try:
            data = json.loads(row["payload"])
            return data if isinstance(data, dict) else None
        except Exception:
            return None

    def overrides(self, source_id: str) -> Dict[str, Dict[str, Any]]:
        """All overrides for a source: {item_id: payload} — applied on load."""
        out: Dict[str, Dict[str, Any]] = {}
        for row in self._conn().execute(
            "SELECT item_id, payload FROM metadata_overrides WHERE source_id=?",
            (source_id,),
        ).fetchall():
            try:
                data = json.loads(row["payload"])
            except Exception:
                continue
            if isinstance(data, dict):
                out[row["item_id"]] = data
        return out

    # -- recent --------------------------------------------------------------
    def add_recent(self, source_id: str, item_id: str, section: str, name: str, url: str) -> None:
        conn = self._conn()
        conn.execute(
            "INSERT OR REPLACE INTO recent(source_id, item_id, section, name, url, watched_at) "
            "VALUES(?,?,?,?,?,?)",
            (source_id, item_id, section, name, url, time.time()),
        )
        conn.commit()

    def recent(self, source_id: str, limit: int = 50) -> List[Dict[str, Any]]:
        return [
            {
                "item_id": r["item_id"],
                "section": r["section"],
                "name": r["name"],
                "url": r["url"],
                "watched_at": r["watched_at"],
            }
            for r in self._conn().execute(
                "SELECT item_id, section, name, url, watched_at FROM recent "
                "WHERE source_id=? ORDER BY watched_at DESC LIMIT ?",
                (source_id, limit),
            ).fetchall()
        ]

    # -- watch progress ------------------------------------------------------
    def save_watch_progress(
        self,
        source_id: str,
        item_id: str,
        position_seconds: float,
        duration_seconds: float,
        watched: Optional[bool] = None,
    ) -> None:
        """Upsert a VOD/episode checkpoint.

        ``watched=None`` preserves an existing explicit watched state. This is
        important when somebody replays the first few minutes of an item they
        already completed; periodic checkpoints must not silently unwatch it.
        """
        if not source_id or not item_id:
            return
        conn = self._conn()
        previous = conn.execute(
            "SELECT watched FROM watch_progress WHERE source_id=? AND item_id=?",
            (source_id, item_id),
        ).fetchone()
        watched_value = (
            int(bool(watched)) if watched is not None
            else int(previous["watched"]) if previous is not None else 0
        )
        conn.execute(
            "INSERT OR REPLACE INTO watch_progress("
            "source_id, item_id, position_seconds, duration_seconds, watched, updated_at"
            ") VALUES(?,?,?,?,?,?)",
            (
                source_id,
                item_id,
                max(0.0, float(position_seconds or 0.0)),
                max(0.0, float(duration_seconds or 0.0)),
                watched_value,
                time.time(),
            ),
        )
        conn.commit()

    def watch_progress(self, source_id: str, item_id: str) -> Optional[Dict[str, Any]]:
        row = self._conn().execute(
            "SELECT position_seconds, duration_seconds, watched, updated_at "
            "FROM watch_progress WHERE source_id=? AND item_id=?",
            (source_id, item_id),
        ).fetchone()
        if row is None:
            return None
        return {
            "position": float(row["position_seconds"] or 0.0),
            "duration": float(row["duration_seconds"] or 0.0),
            "watched": bool(row["watched"]),
            "updated_at": float(row["updated_at"] or 0.0),
        }

    def set_watched(self, source_id: str, item_id: str, watched: bool) -> None:
        existing = self.watch_progress(source_id, item_id) or {}
        self.save_watch_progress(
            source_id,
            item_id,
            existing.get("position", 0.0),
            existing.get("duration", 0.0),
            watched=watched,
        )

    # -- stream health -------------------------------------------------------
    def load_stream_health(self) -> List[Dict[str, Any]]:
        """Every stored verdict (see iptv.health) — rows of a small fixed size."""
        return [dict(r) for r in self._conn().execute(
            "SELECT source_id, item_id, status, http, latency_ms, detail, checked_at "
            "FROM stream_health").fetchall()]

    def save_stream_health(self, rows: List[tuple]) -> None:
        """Store verdicts; a row is (source_id, item_id, status, http,
        latency_ms, detail, checked_at) and replaces the entry's last one."""
        if not rows:
            return
        conn = self._conn()
        conn.executemany(
            "INSERT OR REPLACE INTO stream_health"
            "(source_id, item_id, status, http, latency_ms, detail, checked_at) "
            "VALUES(?,?,?,?,?,?,?)", rows)
        conn.commit()

    def clear_stream_health(self, source_id: Optional[str] = None) -> int:
        conn = self._conn()
        if source_id is None:
            cur = conn.execute("DELETE FROM stream_health")
        else:
            cur = conn.execute("DELETE FROM stream_health WHERE source_id=?", (source_id,))
        conn.commit()
        return cur.rowcount

    # -- maintenance ---------------------------------------------------------
    def prune_metadata(self, max_age_days: int = 30) -> int:
        cutoff = time.time() - max_age_days * 86400
        cur = self._conn().execute("DELETE FROM metadata WHERE updated_at < ?", (cutoff,))
        self._conn().commit()
        return cur.rowcount

    def clear_all(self) -> None:
        conn = self._conn()
        for t in (
            "playlists", "metadata", "epg", "epg_meta", "favorites", "recent",
            "watch_progress", "metadata_overrides", "stream_health",
        ):
            conn.execute(f"DELETE FROM {t}")
        conn.commit()


def default_data_dir() -> str:
    """~/.deeptorrent/iptv. ``DF_IPTV_DATA_DIR`` overrides it — the test suite
    points it at a temp dir (tests/conftest.py), because several tests build a
    manager/tab without a data_dir and used to open, migrate and extend the
    user's REAL cache database on every run (found 2026-12-12)."""
    return os.environ.get("DF_IPTV_DATA_DIR") or str(
        Path.home() / ".deeptorrent" / "iptv")
